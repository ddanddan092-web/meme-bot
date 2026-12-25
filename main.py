import asyncio
import logging
import os
import random
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# === НАСТРОЙКИ ===
# Bothost умеет передавать токен через переменную окружения BOT_TOKEN,
# но если запускаешь локально или не задал её в панели — сработает значение после запятой:
BOT_TOKEN = os.getenv("8845548736:AAHob_F3I7rgVPoaVBD7JdksqsCAvZMVNVg", "8845548736:AAHob_F3I7rgVPoaVBD7JdksqsCAvZMVNVg")
ADMIN_ID = int(os.getenv("5378889462", "5378889462"))

BASE_DIR = Path(__file__).parent
MEMES_DIR = BASE_DIR / "memes"
DB_PATH = BASE_DIR / "bot_data.db"
COOLDOWN_SECONDS = 12 * 60 * 60  # 12 часов в секундах
MSK_TZ = timezone(timedelta(hours=3))  # Московское время (UTC+3)

# Настройки редкостей: (папка, название, шанс_веса, очки, монеты)
RARITIES = [
    ("common", "Обычная", 60, 1000, 6),
    ("rare", "Редкая", 25, 2500, 15),
    ("epic", "Эпическая", 12, 5000, 35),
    ("legendary", "Легендарная", 3, 10000, 80),
]

logging.basicConfig(level=logging.INFO)
router = Router()


# === РАБОТА С БАЗОЙ ДАННЫХ (SQLite) ===
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER,
                chat_id INTEGER,
                last_used REAL DEFAULT 0,
                score INTEGER DEFAULT 0,
                coins INTEGER DEFAULT 0,
                common_cnt INTEGER DEFAULT 0,
                rare_cnt INTEGER DEFAULT 0,
                epic_cnt INTEGER DEFAULT 0,
                legendary_cnt INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, chat_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS card_owners (
                card_id TEXT,
                user_id INTEGER,
                PRIMARY KEY (card_id, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS action_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL,
                user_id INTEGER,
                username TEXT,
                full_name TEXT,
                chat_id INTEGER,
                chat_title TEXT,
                action TEXT
            )
        """)


def log_action(message: Message, action_name: str):
    if not message.from_user:
        return
    user = message.from_user
    chat_title = message.chat.title if message.chat.title else "Личные сообщения"
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO action_logs (timestamp, user_id, username, full_name, chat_id, chat_title, action)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                user.id,
                user.username or "нет_юзернейма",
                user.full_name,
                message.chat.id,
                chat_title,
                action_name,
            ),
        )


def get_user_stats(user_id: int, chat_id: int) -> dict:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            SELECT last_used, score, coins, common_cnt, rare_cnt, epic_cnt, legendary_cnt
            FROM users WHERE user_id = ? AND chat_id = ?
            """,
            (user_id, chat_id),
        )
        row = cur.fetchone()
        if not row:
            return {
                "last_used": 0.0,
                "score": 0,
                "coins": 0,
                "common": 0,
                "rare": 0,
                "epic": 0,
                "legendary": 0,
            }
        return {
            "last_used": row[0],
            "score": row[1],
            "coins": row[2],
            "common": row[3],
            "rare": row[4],
            "epic": row[5],
            "legendary": row[6],
        }


def add_card_and_get_ownership(
    user_id: int,
    chat_id: int,
    timestamp: float,
    rarity_key: str,
    card_id: str,
    points: int,
    coins_reward: int,
) -> float:
    col_name = f"{rarity_key}_cnt"
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            f"""
            INSERT INTO users (user_id, chat_id, last_used, score, coins, {col_name})
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(user_id, chat_id) DO UPDATE SET
                last_used = excluded.last_used,
                score = users.score + excluded.score,
                coins = users.coins + excluded.coins,
                {col_name} = users.{col_name} + 1
            """,
            (user_id, chat_id, timestamp, points, coins_reward),
        )
        conn.execute(
            "INSERT OR IGNORE INTO card_owners (card_id, user_id) VALUES (?, ?)",
            (card_id, user_id),
        )

        total_players = conn.execute("SELECT COUNT(DISTINCT user_id) FROM users").fetchone()[0]
        card_holders = conn.execute(
            "SELECT COUNT(DISTINCT user_id) FROM card_owners WHERE card_id = ?",
            (card_id,),
        ).fetchone()[0]

    if total_players <= 0:
        return 100.0
    return (card_holders / total_players) * 100.0


def get_top_users(chat_id: int) -> list[tuple[int, int, int, int]]:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            SELECT user_id, score, coins, (common_cnt + rare_cnt + epic_cnt + legendary_cnt) AS total_cards
            FROM users
            WHERE chat_id = ?
            ORDER BY score DESC, total_cards DESC
            LIMIT 10
            """,
            (chat_id,),
        )
        return cur.fetchall()


# === ГЕНЕРАЦИЯ ПОЛНОЙ АНАЛИТИКИ И ОТЧЁТА ДЛЯ АДМИНА ===
def build_full_analytics_report() -> tuple[str, str]:
    now_msk = datetime.now(MSK_TZ)
    day_ago_ts = time.time() - 86400

    with sqlite3.connect(DB_PATH) as conn:
        all_logs = conn.execute(
            """
            SELECT id, timestamp, user_id, username, full_name, chat_id, chat_title, action
            FROM action_logs
            ORDER BY id ASC
            """
        ).fetchall()

        user_scores = conn.execute(
            """
            SELECT
                u.user_id,
                COALESCE(
                    (SELECT full_name FROM action_logs WHERE user_id = u.user_id ORDER BY id DESC LIMIT 1),
                    'Неизвестный'
                ) AS name,
                COALESCE(
                    (SELECT username FROM action_logs WHERE user_id = u.user_id ORDER BY id DESC LIMIT 1),
                    'нет_юзернейма'
                ) AS uname,
                SUM(u.score) AS total_score,
                SUM(u.coins) AS total_coins,
                SUM(u.common_cnt) AS c_cnt,
                SUM(u.rare_cnt) AS r_cnt,
                SUM(u.epic_cnt) AS e_cnt,
                SUM(u.legendary_cnt) AS l_cnt,
                COUNT(DISTINCT u.chat_id) AS chats_cnt
            FROM users u
            GROUP BY u.user_id
            ORDER BY total_score DESC
            """
        ).fetchall()

        chat_stats = conn.execute(
            """
            SELECT chat_id, chat_title, COUNT(*) AS actions_cnt, COUNT(DISTINCT user_id) AS uniq_users
            FROM action_logs
            GROUP BY chat_id
            ORDER BY actions_cnt DESC
            """
        ).fetchall()

    total_actions = len(all_logs)
    actions_24h = sum(1 for row in all_logs if row[1] >= day_ago_ts)
    unique_users_all = len({row[2] for row in all_logs})
    unique_chats_all = len({row[5] for row in all_logs})

    hours_counter = Counter()
    weekdays_counter = Counter()
    meme_counter = Counter()
    user_actions_counter = Counter()
    cooldown_hits = 0

    weekdays_names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

    for _, ts, uid, _, full_name, _, _, action in all_logs:
        dt_msk = datetime.fromtimestamp(ts, tz=MSK_TZ)
        hours_counter[dt_msk.hour] += 1
        weekdays_counter[weekdays_names[dt_msk.weekday()]] += 1
        user_actions_counter[(uid, full_name)] += 1

        if "отказ: кулдаун" in action:
            cooldown_hits += 1
        if action.startswith("Выбил карту") and "(" in action and action.endswith(")"):
            meme_file = action.split("(")[-1][:-1]
            meme_counter[meme_file] += 1

    if hours_counter:
        top_hours_str = ", ".join(
            f"{h:02d}:00–{h:02d}:59 ({cnt} раз)" for h, cnt in hours_counter.most_common(3)
        )
    else:
        top_hours_str = "нет данных"

    if weekdays_counter:
        top_days_str = ", ".join(f"{d} ({cnt})" for d, cnt in weekdays_counter.most_common(3))
    else:
        top_days_str = "нет данных"

    top_memes_str = (
        ", ".join(f"{name} ({cnt}x)" for name, cnt in meme_counter.most_common(3))
        if meme_counter
        else "нет данных"
    )

    total_common = sum(r[5] for r in user_scores)
    total_rare = sum(r[6] for r in user_scores)
    total_epic = sum(r[7] for r in user_scores)
    total_legendary = sum(r[8] for r in user_scores)
    total_cards_all = total_common + total_rare + total_epic + total_legendary

    summary_lines = [
        f"📊 **Полный отчёт бота на {now_msk.strftime('%d.%m.%Y %H:%M')} (МСК)**\n",
        "📈 **Общая активность:**",
        f"• Всего нажатий/команд за всё время: **{total_actions}** (за 24ч: **+{actions_24h}**)",
        f"• Уникальных игроков: **{unique_users_all}** | Чатов: **{unique_chats_all}**",
        f"• Попыток нажать во время кулдауна (азарт): **{cooldown_hits}**\n",
        "⏰ **Когда чаще всего жмут (по МСК):**",
        f"• Пиковые часы: **{top_hours_str}**",
        f"• Активные дни: **{top_days_str}**\n",
        f"🃏 **Выбито карточек всего: {total_cards_all}**",
        f"⚪️ Обычных: **{total_common}** | 🔵 Редких: **{total_rare}**",
        f"🟣 Эпических: **{total_epic}** | 🟡 Легендарных: **{total_legendary}**",
        f"🔥 Топ мемов: {top_memes_str}\n",
        "📎 *Полный лог всех действий за всё время и таблица очков/монет каждого игрока — в прикреплённом файле.*",
    ]
    summary_text = "\n".join(summary_lines)

    file_lines = [
        "====================================================================",
        f"ПОЛНЫЙ ОТЧЁТ ПО РАБОТЕ БОТА (СФОРМИРОВАНО: {now_msk.strftime('%d.%m.%Y %H:%M:%S')} МСК)",
        "====================================================================\n",
        "1. ОБЩАЯ СВОДКА ЗА ВСЁ ВРЕМЯ",
        f"- Всего зафиксировано действий: {total_actions} (за последние 24 часа: {actions_24h})",
        f"- Уникальных пользователей: {unique_users_all}",
        f"- Активных чатов/групп: {unique_chats_all}",
        f"- Всего открыто карточек: {total_cards_all} (Обычных: {total_common}, Редких: {total_rare}, Эпических: {total_epic}, Легендарных: {total_legendary})",
        f"- Попыток нажать до окончания 12ч таймера: {cooldown_hits}",
        f"- Самые популярные мемы: {top_memes_str}\n",
        "2. АКТИВНОСТЬ ПО ЧАСАМ СУТОК (МСК)",
    ]

    for hour in range(24):
        cnt = hours_counter.get(hour, 0)
        bar = "#" * min(cnt, 40)
        file_lines.append(f"  {hour:02d}:00 - {hour:02d}:59 | {cnt:4d} нажатий {bar}")

    file_lines.append("\n3. РЕЙТИНГ, ОЧКИ И МОНЕТЫ ВСЕХ ИГРОКОВ (СУММАРНО ПО ВСЕМ ЧАТАМ)")
    if not user_scores:
        file_lines.append("  Пока нет игроков с очками.")
    else:
        for idx, (uid, name, uname, t_score, t_coins, c_cnt, r_cnt, e_cnt, l_cnt, ch_cnt) in enumerate(
            user_scores, start=1
        ):
            tag = f"@{uname}" if uname != "нет_юзернейма" else "без_юзернейма"
            tot_c = c_cnt + r_cnt + e_cnt + l_cnt
            act_cnt = user_actions_counter.get((uid, name), 0)
            file_lines.append(
                f"  {idx}. {name} ({tag}, ID: {uid}) — {t_score:,} очк. | {t_coins:,} монет | "
                f"Карт: {tot_c} [Обыч:{c_cnt} Редк:{r_cnt} Эпик:{e_cnt} Лег:{l_cnt}] | "
                f"Чатов: {ch_cnt} | Нажатий: {act_cnt}"
            )

    file_lines.append("\n4. СТАТИСТИКА ПО ГРУППАМ И ЧАТАМ")
    for ch_id, ch_title, act_cnt, u_cnt in chat_stats:
        file_lines.append(f"  - «{ch_title}» (ID: {ch_id}): {act_cnt} действий, {u_cnt} игроков")

    file_lines.append("\n5. ПОЛНАЯ ХРОНОЛОГИЯ ВСЕХ НАЖАТИЙ ЗА ВСЁ ВРЕМЯ (ВРЕМЯ МСК)")
    file_lines.append("--------------------------------------------------------------------")
    for log_id, ts, uid, uname, full_name, ch_id, ch_title, action in all_logs:
        dt_str = datetime.fromtimestamp(ts, tz=MSK_TZ).strftime("%d.%m.%Y %H:%M:%S")
        tag = f"@{uname}" if uname != "нет_юзернейма" else f"id:{uid}"
        file_lines.append(
            f"#{log_id:04d} | [{dt_str}] | {full_name} ({tag}) | Чат: «{ch_title}» | {action}"
        )

    return summary_text, "\n".join(file_lines)


async def send_admin_report(bot: Bot):
    summary_text, full_file_text = build_full_analytics_report()
    now_str = datetime.now(MSK_TZ).strftime("%Y-%m-%d_%H-%M")
    doc = BufferedInputFile(
        full_file_text.encode("utf-8"),
        filename=f"full_stats_{now_str}_MSK.txt",
    )
    await bot.send_message(ADMIN_ID, summary_text, parse_mode="Markdown")
    await bot.send_document(
        ADMIN_ID,
        doc,
        caption="📄 Полная история всех нажатий, почасовая активность и очки игроков за всё время.",
    )


async def daily_report_scheduler(bot: Bot):
    while True:
        now_msk = datetime.now(MSK_TZ)
        target_msk = now_msk.replace(hour=20, minute=0, second=0, microsecond=0)
        if now_msk >= target_msk:
            target_msk += timedelta(days=1)

        wait_seconds = (target_msk - now_msk).total_seconds()
        logging.info(
            f"Следующий автоотчёт запланирован на {target_msk.strftime('%d.%m.%Y %H:%M:%S')} МСК "
            f"(через {int(wait_seconds)} сек.)"
        )
        await asyncio.sleep(wait_seconds)

        try:
            await send_admin_report(bot)
            logging.info("Ежедневный отчёт успешно отправлен администратору.")
        except Exception as e:
            logging.error(f"Ошибка при отправке ежедневного отчёта: {e}")

        await asyncio.sleep(2)


# === ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ===
def setup_folders():
    MEMES_DIR.mkdir(exist_ok=True)
    for folder, _, _, _, _ in RARITIES:
        (MEMES_DIR / folder).mkdir(exist_ok=True)


def format_remaining_time(seconds: float) -> str:
    seconds = int(seconds)
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    return f"{hours} ч. {minutes} мин."


def format_card_title(file_path: Path) -> str:
    raw_name = file_path.stem.replace("_", " ").strip()
    cleaned = re.sub(r"(?<=\D)\d+$", "", raw_name).strip()
    return cleaned if cleaned else raw_name


def get_random_card() -> tuple[Path, str, str, int, int] | None:
    allowed_ext = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".jfif", ".avif"}
    available = []

    for key, title, weight, points, coins_reward in RARITIES:
        folder_path = MEMES_DIR / key
        if folder_path.exists():
            files = [
                f for f in folder_path.iterdir()
                if f.is_file() and f.suffix.lower() in allowed_ext
            ]
            if files:
                available.append((files, key, title, weight, points, coins_reward))

    if not available and MEMES_DIR.exists():
        root_files = [
            f for f in MEMES_DIR.iterdir()
            if f.is_file() and f.suffix.lower() in allowed_ext
        ]
        if root_files:
            return random.choice(root_files), "common", "Обычная", 1000, 6

    if not available:
        return None

    weights = [item[3] for item in available]
    chosen_files, key, title, _, points, coins_reward = random.choices(
        available, weights=weights, k=1
    )[0]
    return random.choice(chosen_files), key, title, points, coins_reward


# === КОМАНДА /START ===
@router.message(Command("start"))
async def start_handler(message: Message, bot: Bot):
    log_action(message, "Команда /start")
    bot_info = await bot.get_me()

    add_to_group_url = "https://t.me" + chr(47) + f"{bot_info.username}?startgroup=true"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить бота в группу", url=add_to_group_url)]
        ]
    )

    text = "\n".join([
        "👋 **Привет! Я карточный мем-бот для чатов.**\n",
        "🎲 **Как играть:**",
        "Пиши в группе `/bonus`, `/meme` или слово **мем** раз в **12 часов** и собирай карточки:",
        "⚪️ Обычная — **+1,000 очков** | **+6 монет**",
        "🔵 Редкая — **+2,500 очков** | **+15 монет**",
        "🟣 Эпическая — **+5,000 очков** | **+35 монет**",
        "🟡 Легендарная — **+10,000 очков** | **+80 монет**\n",
        "📊 **Команды в чате:**",
        "• `/bonus`, `/meme` или **мем** — получить карточку",
        "• `/profile` или **профиль** — твои очки, монеты и коллекция",
        "• `/top` или **топ** — таблица лидеров чата",
    ])
    await message.answer(text, reply_markup=keyboard, parse_mode="Markdown")


# === ВЫДАЧА КАРТОЧКИ ===
@router.message(Command("meme", "bonus"))
@router.message(F.text.lower().in_({"мем", "мемасик", "дай мем", "карта", "бонус"}))
async def send_meme_handler(message: Message):
    if not message.from_user:
        return

    user_id = message.from_user.id
    chat_id = message.chat.id
    now = time.time()

    stats = get_user_stats(user_id, chat_id)
    passed = now - stats["last_used"]

    if passed < COOLDOWN_SECONDS:
        left = format_remaining_time(COOLDOWN_SECONDS - passed)
        log_action(message, f"Запрос карты (отказ: кулдаун {left})")
        await message.reply(
            f"⏳ Следующая карточка будет доступна через **{left}**.",
            parse_mode="Markdown",
        )
        return

    card = get_random_card()
    if not card:
        log_action(message, "Запрос карты (ошибка: нет доступных картинок)")
        await message.reply("😢 Карточки временно закончились! Загляни чуть позже.")
        return

    meme_path, rarity_key, rarity_title, points, coins_reward = card
    card_title = format_card_title(meme_path)
    card_id = f"{rarity_key}/{meme_path.name}"

    ownership_pct = add_card_and_get_ownership(
        user_id=user_id,
        chat_id=chat_id,
        timestamp=now,
        rarity_key=rarity_key,
        card_id=card_id,
        points=points,
        coins_reward=coins_reward,
    )

    new_score = stats["score"] + points
    new_coins = stats["coins"] + coins_reward
    pct_str = f"{ownership_pct:.2f}".replace(".", ",")

    log_action(message, f"Выбил карту «{card_title}» [{rarity_title} +{points}] ({meme_path.name})")

    caption = "\n".join([
        f"Карточка «{card_title}» теперь у тебя!\n",
        f"💎 Редкость • {rarity_title}",
        f"👥 Есть у {pct_str}% игроков",
        f"✨ Очки • +{points:,} [{new_score:,}]",
        f"💰 Монеты • +{coins_reward:,} [{new_coins:,}]\n",
        "🎉 Бонусная карточка каждые 12 часов с командой /bonus",
    ])

    media = FSInputFile(meme_path)
    if meme_path.suffix.lower() == ".gif":
        await message.reply_animation(media, caption=caption)
    else:
        await message.reply_photo(media, caption=caption)


# === ПРОФИЛЬ ИГРОКА ===
@router.message(Command("profile"))
@router.message(F.text.lower().in_({"профиль", "мои карты", "очки"}))
async def profile_handler(message: Message):
    if not message.from_user:
        return

    log_action(message, "Просмотр профиля")
    stats = get_user_stats(message.from_user.id, message.chat.id)
    total = stats["common"] + stats["rare"] + stats["epic"] + stats["legendary"]

    text = "\n".join([
        f"👤 **Профиль игрока {message.from_user.first_name}**\n",
        f"✨ Очки: **{stats['score']:,}**",
        f"💰 Монеты: **{stats['coins']:,}**",
        f"🃏 Всего открыто карт: **{total}**\n",
        f"⚪️ Обычных: **{stats['common']}**",
        f"🔵 Редких: **{stats['rare']}**",
        f"🟣 Эпических: **{stats['epic']}**",
        f"🟡 Легендарных: **{stats['legendary']}**",
    ])
    await message.reply(text, parse_mode="Markdown")


# === ТОП ЧАТА ПО ОЧКАМ ===
@router.message(Command("top"))
@router.message(F.text.lower().in_({"топ", "топ мемов", "рейтинг"}))
async def top_handler(message: Message, bot: Bot):
    log_action(message, "Просмотр топа чата")
    top = get_top_users(message.chat.id)
    if not top:
        await message.reply("В этом чате еще никто не открывал карточки.")
        return

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = ["🏆 **Рейтинг игроков в этом чате:**\n"]

    for idx, (uid, score, coins, total_cards) in enumerate(top, start=1):
        try:
            member = await bot.get_chat_member(message.chat.id, uid)
            name = member.user.first_name
        except Exception:
            name = f"Игрок ({uid})"
        prefix = medals.get(idx, f"{idx}.")
        lines.append(f"{prefix} {name} — **{score:,}** очк. | 💰 {coins:,} ({total_cards} карт)")

    await message.reply("\n".join(lines), parse_mode="Markdown")


# === АДМИН-ЗАГРУЗКА КАРТОЧЕК ПРЯМО В TELEGRAM ===
@router.message(F.photo & F.caption)
async def admin_upload_card_handler(message: Message, bot: Bot):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    caption = message.caption.strip()
    rarity_map = {
        "обычная": "common",
        "common": "common",
        "редкая": "rare",
        "rare": "rare",
        "эпическая": "epic",
        "epic": "epic",
        "легендарная": "legendary",
        "legendary": "legendary",
    }

    parts = caption.split(maxsplit=1)
    first_word = parts[0].lower()
    if first_word not in rarity_map or len(parts) < 2:
        return

    rarity_key = rarity_map[first_word]
    card_name = re.sub(r'[\\/:*?"<>|]', "", parts[1]).strip()
    if not card_name:
        return

    photo = message.photo[-1]
    file_info = await bot.get_file(photo.file_id)
    save_path = MEMES_DIR / rarity_key / f"{card_name}.jpg"
    await bot.download_file(file_info.file_path, destination=save_path)

    await message.reply(f"✅ Карточка «{card_name}» сохранена в папку **{rarity_key}**!", parse_mode="Markdown")


# === ОТЛАДКА ДЛЯ РАЗРАБОТЧИКА ("статистика" — вручную в любой момент) ===
@router.message(Command("stats"))
@router.message(F.text.lower() == "статистика")
async def dev_stats_handler(message: Message, bot: Bot):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    await send_admin_report(bot)


# === ЗАПУСК ===
async def main():
    setup_folders()
    init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    asyncio.create_task(daily_report_scheduler(bot))

    print("Бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
