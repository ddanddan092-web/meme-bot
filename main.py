import asyncio
import html
import logging
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# === НАСТРОЙКИ ===
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "5378889462"))

MEMES_DIR = Path(__file__).parent / "memes"
DB_PATH = Path(__file__).parent / "bot_data.db"
COOLDOWN_SECONDS = 12 * 60 * 60  # 12 часов
STARTER_FREE_SPINS = 3           # 3 стартовые крутки для новичков
MSK_TZ = timezone(timedelta(hours=3))

# (папка, название, вес_шанса, очки, монеты, эмодзи)
RARITIES = [
    ("common", "Обычная", 60, 1000, 6, "⚪️"),
    ("rare", "Редкая", 25, 2500, 15, "🔵"),
    ("epic", "Эпическая", 12, 5000, 35, "🟣"),
    ("legendary", "Легендарная", 3, 10000, 80, "🟡"),
]

RARITY_BY_KEY = {r[0]: r for r in RARITIES}
SUGGEST_COOLDOWN = {}  # user_id -> last_timestamp

logging.basicConfig(level=logging.INFO)
router = Router()


# === БАЗА ДАННЫХ И АВТОМИГРАЦИЯ ===
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER,
                chat_id INTEGER,
                last_used REAL DEFAULT 0,
                score INTEGER DEFAULT 0,
                coins INTEGER DEFAULT 0,
                free_spins INTEGER DEFAULT 3,
                common_cnt INTEGER DEFAULT 0,
                rare_cnt INTEGER DEFAULT 0,
                epic_cnt INTEGER DEFAULT 0,
                legendary_cnt INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, chat_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS card_owners (
                card_name TEXT,
                user_id INTEGER,
                PRIMARY KEY (card_name, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS referrals (
                invited_id INTEGER PRIMARY KEY,
                inviter_id INTEGER,
                rewarded INTEGER DEFAULT 0,
                created_at REAL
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

        # Автоматическая миграция старых таблиц без потери данных
        cols_owners = [r[1] for r in conn.execute("PRAGMA table_info(card_owners)").fetchall()]
        if cols_owners and "card_name" not in cols_owners:
            conn.execute("DROP TABLE card_owners")
            conn.execute("""
                CREATE TABLE card_owners (
                    card_name TEXT,
                    user_id INTEGER,
                    PRIMARY KEY (card_name, user_id)
                )
            """)

        cols_users = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if cols_users and "coins" not in cols_users:
            conn.execute("ALTER TABLE users ADD COLUMN coins INTEGER DEFAULT 0")
        if cols_users and "free_spins" not in cols_users:
            conn.execute(f"ALTER TABLE users ADD COLUMN free_spins INTEGER DEFAULT {STARTER_FREE_SPINS}")
                cols_users = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if cols_users and "coins" not in cols_users:
            conn.execute("ALTER TABLE users ADD COLUMN coins INTEGER DEFAULT 0")
        if cols_users and "free_spins" not in cols_users:
            conn.execute(f"ALTER TABLE users ADD COLUMN free_spins INTEGER DEFAULT {STARTER_FREE_SPINS}")
        if cols_users and "last_bonus" not in cols_users:
            conn.execute("ALTER TABLE users ADD COLUMN last_bonus REAL DEFAULT 0")
                cols_users = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if cols_users and "coins" not in cols_users:
            conn.execute("ALTER TABLE users ADD COLUMN coins INTEGER DEFAULT 0")
        if cols_users and "free_spins" not in cols_users:
            conn.execute(f"ALTER TABLE users ADD COLUMN free_spins INTEGER DEFAULT {STARTER_FREE_SPINS}")

        # Автомиграция для таблицы referrals (исправляет ошибку no such column: rewarded)
        cols_refs = [r[1] for r in conn.execute("PRAGMA table_info(referrals)").fetchall()]
        if cols_refs and "rewarded" not in cols_refs:
            conn.execute("ALTER TABLE referrals ADD COLUMN rewarded INTEGER DEFAULT 0")
        if cols_refs and "created_at" not in cols_refs:
            conn.execute("ALTER TABLE referrals ADD COLUMN created_at REAL DEFAULT 0")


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


def ensure_user_row(user_id: int, chat_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, chat_id, last_used, score, coins, free_spins)
            VALUES (?, ?, 0, 0, 0, ?)
            """,
            (user_id, chat_id, STARTER_FREE_SPINS),
        )


def get_user_stats(user_id: int, chat_id: int) -> dict:
    ensure_user_row(user_id, chat_id)
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT last_used, score, coins, free_spins, common_cnt, rare_cnt, epic_cnt, legendary_cnt
            FROM users WHERE user_id = ? AND chat_id = ?
            """,
            (user_id, chat_id),
        ).fetchone()
    return {
        "last_used": row[0],
        "score": row[1],
        "coins": row[2],
        "free_spins": row[3],
        "common": row[4],
        "rare": row[5],
        "epic": row[6],
        "legendary": row[7],
    }


def record_card_drop(
    user_id: int,
    chat_id: int,
    timestamp: float,
    rarity_key: str,
    points: int,
    coins: int,
    card_name: str,
    used_free_spin: bool,
) -> tuple[int, int, float]:
    ensure_user_row(user_id, chat_id)
    col_name = f"{rarity_key}_cnt"
    with sqlite3.connect(DB_PATH) as conn:
        if used_free_spin:
            conn.execute(
                f"""
                UPDATE users
                SET score = score + ?,
                    coins = coins + ?,
                    free_spins = MAX(0, free_spins - 1),
                    {col_name} = {col_name} + 1
                WHERE user_id = ? AND chat_id = ?
                """,
                (points, coins, user_id, chat_id),
            )
        else:
            conn.execute(
                f"""
                UPDATE users
                SET last_used = ?,
                    score = score + ?,
                    coins = coins + ?,
                    {col_name} = {col_name} + 1
                WHERE user_id = ? AND chat_id = ?
                """,
                (timestamp, points, coins, user_id, chat_id),
            )

        conn.execute(
            "INSERT OR IGNORE INTO card_owners (card_name, user_id) VALUES (?, ?)",
            (card_name, user_id),
        )

        total_players = conn.execute("SELECT COUNT(DISTINCT user_id) FROM users").fetchone()[0] or 1
        card_holders = conn.execute(
            "SELECT COUNT(DISTINCT user_id) FROM card_owners WHERE card_name = ?",
            (card_name,),
        ).fetchone()[0] or 1
        owners_pct = round((card_holders / total_players) * 100, 2)

        row = conn.execute(
            "SELECT score, coins FROM users WHERE user_id = ? AND chat_id = ?",
            (user_id, chat_id),
        ).fetchone()

    return row[0], row[1], owners_pct


def register_referral(invited_id: int, inviter_id: int) -> bool:
    if invited_id == inviter_id:
        return False
    with sqlite3.connect(DB_PATH) as conn:
        exists = conn.execute(
            "SELECT 1 FROM referrals WHERE invited_id = ?", (invited_id,)
        ).fetchone()
        if exists:
            return False
        conn.execute(
            "INSERT INTO referrals (invited_id, inviter_id, rewarded, created_at) VALUES (?, ?, 0, ?)",
            (invited_id, inviter_id, time.time()),
        )
    return True


def check_and_reward_referral(invited_id: int) -> int | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT inviter_id, rewarded FROM referrals WHERE invited_id = ?",
            (invited_id,),
        ).fetchone()
        if not row or row[1] == 1:
            return None

        inviter_id = row[0]
        conn.execute("UPDATE referrals SET rewarded = 1 WHERE invited_id = ?", (invited_id,))
        ensure_user_row(inviter_id, inviter_id)
        conn.execute(
            """
            UPDATE users
            SET score = score + 1500,
                free_spins = free_spins + 1
            WHERE user_id = ?
            """,
            (inviter_id,),
        )
    return inviter_id


def get_referral_count(user_id: int) -> tuple[int, int]:
    with sqlite3.connect(DB_PATH) as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_id = ?", (user_id,)
        ).fetchone()[0]
        active = conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE inviter_id = ? AND rewarded = 1", (user_id,)
        ).fetchone()[0]
    return total, active


def get_top_users(chat_id: int) -> list[tuple[int, int, int]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            """
            SELECT user_id, score, (common_cnt + rare_cnt + epic_cnt + legendary_cnt) AS total_cards
            FROM users
            WHERE chat_id = ?
            ORDER BY score DESC, total_cards DESC
            LIMIT 10
            """,
            (chat_id,),
        ).fetchall()


# === ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ===
def setup_folders():
    MEMES_DIR.mkdir(exist_ok=True)
    for folder, _, _, _, _, _ in RARITIES:
        (MEMES_DIR / folder).mkdir(exist_ok=True)


def format_remaining_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    return f"{hours} ч. {minutes} мин."


def clean_card_title(stem: str) -> str:
    name = re.sub(r"_[0-9a-f]{6,}$", "", stem)
    name = re.sub(r"\d+$", "", name).strip()
    return name or stem


def get_random_card() -> tuple[Path, str, str, int, int, str] | None:
    allowed_ext = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".jfif", ".avif"}
    available = []

    for key, title, weight, points, coins, emoji in RARITIES:
        folder_path = MEMES_DIR / key
        if folder_path.exists():
            files = [f for f in folder_path.iterdir() if f.is_file() and f.suffix.lower() in allowed_ext]
            if files:
                available.append((files, key, title, weight, points, coins, emoji))

    if not available and MEMES_DIR.exists():
        root_files = [f for f in MEMES_DIR.iterdir() if f.is_file() and f.suffix.lower() in allowed_ext]
        if root_files:
            _, key, title, weight, points, coins, emoji = RARITIES[0]
            available.append((root_files, key, title, weight, points, coins, emoji))

    if not available:
        return None

    weights = [item[3] for item in available]
    chosen_files, key, title, _, points, coins, emoji = random.choices(available, weights=weights, k=1)[0]
    return random.choice(chosen_files), key, title, points, coins, emoji


# === /START И РЕФЕРАЛКА ===
@router.message(Command("start"))
async def start_handler(message: Message, command: CommandObject, bot: Bot):
    log_action(message, "Команда /start")
    bot_info = await bot.get_me()

    ref_notice = ""
    if message.from_user and command.args and command.args.startswith("ref_"):
        try:
            inviter_id = int(command.args.replace("ref_", ""))
            if register_referral(message.from_user.id, inviter_id):
                ensure_user_row(message.from_user.id, message.chat.id)
                with sqlite3.connect(DB_PATH) as conn:
                    conn.execute(
                        "UPDATE users SET score = score + 1000, coins = coins + 10 WHERE user_id = ?",
                        (message.from_user.id,),
                    )
                ref_notice = "🎁 <b>Бонус по приглашению:</b> тебе начислено +1,000 очков и +10 монет!\n\n"
        except ValueError:
            pass

    add_to_group_url = "https://t.me/" + f"{bot_info.username}?startgroup=true"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить бота в группу", url=add_to_group_url)],
            [
                InlineKeyboardButton(text="👥 Пригласить друга", callback_data="open_ref"),
                InlineKeyboardButton(text="📩 Предложить мем", callback_data="open_suggest"),
            ],
        ]
    )

    text = (
        f"{ref_notice}"
        "👋 <b>Привет! Я карточный мем-бот для чатов и бесед.</b>\n\n"
        "🎲 <b>Как играть:</b>\n"
        "Пиши в группе <code>/meme</code>, <code>/bonus</code> или слово <b>мем</b> и собирай карточки разной редкости:\n"
        "⚪️ Обычная — <b>+1,000 очков</b>\n"
        "🔵 Редкая — <b>+2,500 очков</b>\n"
        "🟣 Эпическая — <b>+5,000 очков</b>\n"
        "🟡 Легендарная — <b>+10,000 очков</b>\n"
        f"<i>Новичкам доступны {STARTER_FREE_SPINS} стартовые крутки подряд, далее — 1 карта раз в 12 часов.</i>\n\n"
        "👥 <b>Реферальная программа (<code>/ref</code>):</b>\n"
        "Приглашай друзей по своей ссылке: когда друг откроет первую карту, "
        "ты получишь <b>+1 внеочередную крутку</b> и <b>+1,500 очков</b>, а друг — <b>+1,000 очков</b>!\n\n"
        "📊 <b>Команды:</b>\n"
        "• <b>мем</b> или <code>/meme</code> — открыть карточку\n"
        "• <b>профиль</b> или <code>/profile</code> — твои очки, монеты и карты\n"
        "• <b>топ</b> или <code>/top</code> — таблица лидеров чата\n"
        "• <code>/ref</code> — твоя реферальная ссылка\n"
        "• <code>/suggest</code> — предложить свой мем в игру"
    )
    await message.answer(text, reply_markup=keyboard, parse_mode="HTML")


@router.message(Command("ref"))
@router.message(F.text.lower().in_({"реф", "рефералка", "пригласить"}))
async def ref_handler(message: Message, bot: Bot):
    if not message.from_user:
        return
    log_action(message, "Просмотр реферальной ссылки")
    bot_info = await bot.get_me()
    ref_link = f"https://t.me/{bot_info.username}?start=ref_{message.from_user.id}"
    total_refs, active_refs = get_referral_count(message.from_user.id)

    text = (
        "👥 <b>Твоя реферальная программа</b>\n\n"
        "Делись этой ссылкой с друзьями или кидай в чаты:\n"
        f"<code>{ref_link}</code>\n\n"
        "🎁 <b>Награды:</b>\n"
        "• Друг переходит по ссылке и получает <b>+1,000 очков</b> и <b>+10 монет</b>.\n"
        "• Как только друг откроет первую карточку, ты получишь <b>+1 бесплатную крутку</b> без ожидания и <b>+1,500 очков</b>!\n\n"
        f"📊 Перешли по ссылке: <b>{total_refs}</b> чел.\n"
        f"✅ Активировали бонус: <b>{active_refs}</b> чел."
    )
    await message.reply(text, parse_mode="HTML")


@router.callback_query(F.data == "open_ref")
async def cb_open_ref(callback: CallbackQuery, bot: Bot):
    bot_info = await bot.get_me()
    ref_link = f"https://t.me/{bot_info.username}?start=ref_{callback.from_user.id}"
    total_refs, active_refs = get_referral_count(callback.from_user.id)
    text = (
        "👥 <b>Твоя реферальная ссылка:</b>\n"
        f"<code>{ref_link}</code>\n\n"
        "За каждого друга, открывшего первую карту, ты получаешь <b>+1 внеочередную крутку</b> и <b>+1,500 очков</b>!\n"
        f"Приглашено: <b>{total_refs}</b> | Засчитано: <b>{active_refs}</b>"
    )
    await callback.message.answer(text, parse_mode="HTML")
    await callback.answer()


# === ВЫДАЧА КАРТОЧКИ ===
@router.message(Command("meme"))
async def send_meme_handler(message: Message, bot: Bot):
    if not message.from_user:
        return

    user_id = message.from_user.id
    chat_id = message.chat.id
    now = time.time()

    stats = get_user_stats(user_id, chat_id)
    passed = now - stats["last_used"]
    has_free_spin = stats["free_spins"] > 0

    if not has_free_spin and passed < COOLDOWN_SECONDS:
        left = format_remaining_time(COOLDOWN_SECONDS - passed)
        log_action(message, f"Запрос карты (отказ: кулдаун {left})")
        await message.reply(
            f"⏳ Следующая карточка будет доступна через <b>{left}</b>.\n"
            "💡 <i>Хочешь крутку без ожидания? Пригласи друга через /ref!</i>",
            parse_mode="HTML",
        )
        return

    card = get_random_card()
    if not card:
        log_action(message, "Запрос карты (ошибка: папки пусты)")
        await message.reply("😢 Карточки временно закончились! Загляни чуть позже.")
        return

    meme_path, rarity_key, rarity_title, points, coins, emoji = card
    card_title = clean_card_title(meme_path.stem)

    total_score, total_coins, owners_pct = record_card_drop(
        user_id=user_id,
        chat_id=chat_id,
        timestamp=now,
        rarity_key=rarity_key,
        points=points,
        coins=coins,
        card_name=card_title,
        used_free_spin=has_free_spin,
    )

    inviter_id = check_and_reward_referral(user_id)
    if inviter_id:
        try:
            await bot.send_message(
                inviter_id,
                "🎉 Твой приглашённый друг открыл первую карточку!\n"
                "Тебе начислено <b>+1 бесплатная крутка</b> и <b>+1,500 очков</b>!",
                parse_mode="HTML",
            )
        except Exception:
            pass

    log_action(message, f"Выбил карту «{card_title}» [{rarity_title} +{points}]")

    bot_info = await bot.get_me()
    add_url = "https://t.me/" + f"{bot_info.username}?startgroup=true"
    card_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить бота в свой чат", url=add_url)]
        ]
    )

    spin_note = ""
    if has_free_spin:
        rem_spins = max(0, stats["free_spins"] - 1)
        spin_note = f"\n🎟 Осталось бонусных круток: <b>{rem_spins}</b>"

    safe_card_title = html.escape(card_title)
    caption = (
        f"Карточка «<b>{safe_card_title}</b>» теперь у тебя!\n\n"
        f"{emoji} Редкость • <b>{rarity_title}</b>\n"
        f"👥 Есть у <b>{owners_pct}%</b> игроков\n"
        f"✨ Очки • <b>+{points:,}</b> [{total_score:,}]\n"
        f"💰 Монеты • <b>+{coins:,}</b> [{total_coins:,}]"
        f"{spin_note}\n\n"
        "🎉 Бонусная карточка каждые 12 часов с командой /bonus"
    )

    media = FSInputFile(meme_path)
    if meme_path.suffix.lower() == ".gif":
        await message.reply_animation(media, caption=caption, reply_markup=card_kb, parse_mode="HTML")
    else:
        await message.reply_photo(media, caption=caption, reply_markup=card_kb, parse_mode="HTML")


# === ПРОФИЛЬ И ТОП ===
@router.message(Command("profile", "profil"))
@router.message(F.text.lower().in_({"профиль", "мои карты", "очки"}))
async def profile_handler(message: Message):
    if not message.from_user:
        return

    log_action(message, "Просмотр профиля")
    stats = get_user_stats(message.from_user.id, message.chat.id)
    total = stats["common"] + stats["rare"] + stats["epic"] + stats["legendary"]
    safe_name = html.escape(message.from_user.first_name)

    text = (
        f"👤 <b>Профиль игрока {safe_name}</b>\n\n"
        f"✨ Очки рейтинга: <b>{stats['score']:,}</b>\n"
        f"💰 Монеты: <b>{stats['coins']:,}</b>\n"
        f"🎟 Бонусных круток: <b>{stats['free_spins']}</b>\n"
        f"🃏 Всего открыто карт: <b>{total}</b>\n\n"
        f"⚪️ Обычных: <b>{stats['common']}</b>\n"
        f"🔵 Редких: <b>{stats['rare']}</b>\n"
        f"🟣 Эпических: <b>{stats['epic']}</b>\n"
        f"🟡 Легендарных: <b>{stats['legendary']}</b>"
    )
    await message.reply(text, parse_mode="HTML")


@router.message(Command("top"))
@router.message(F.text.lower().in_({"топ", "топ мемов", "рейтинг"}))
async def top_handler(message: Message, bot: Bot):
    log_action(message, "Просмотр топа чата")
    top = get_top_users(message.chat.id)
    if not top:
        await message.reply("В этом чате еще никто не открывал карточки.")
        return

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = ["🏆 <b>Рейтинг игроков в этом чате:</b>\n"]

    for idx, (uid, score, total_cards) in enumerate(top, start=1):
        try:
            member = await bot.get_chat_member(message.chat.id, uid)
            name = html.escape(member.user.first_name)
        except Exception:
            name = f"Игрок ({uid})"
        prefix = medals.get(idx, f"{idx}.")
        lines.append(f"{prefix} {name} — <b>{score:,}</b> очк. ({total_cards} карт)")

    await message.reply("\n".join(lines), parse_mode="HTML")


# === ПРЕДЛОЖКА МЕМОВ ОТ ИГРОКОВ ===
@router.message(Command("suggest"))
@router.message(F.text.lower().in_({"предложить мем", "предложка"}))
async def suggest_info_handler(message: Message):
    await message.reply(
        "📩 <b>Как предложить свой мем в игру:</b>\n\n"
        "Просто отправь мне в личные сообщения картинку или GIF и в подписи к ней напиши <b>название карточки</b> "
        "(например: <code>Кот за компом</code>).\n\n"
        "Если админ одобрит твой мем, ты получишь <b>+2,500 очков</b> и <b>+25 монет</b>!",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "open_suggest")
async def cb_open_suggest(callback: CallbackQuery):
    await callback.message.answer(
        "📩 Отправь мне в личку фото или GIF с подписью названия карточки (например: <code>Кот за компом</code>)!",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(F.chat.type == "private", F.photo | F.animation)
async def incoming_meme_suggestion(message: Message, bot: Bot):
    if not message.from_user:
        return

    user = message.from_user
    now = time.time()
    last_sub = SUGGEST_COOLDOWN.get(user.id, 0)
    if user.id != ADMIN_ID and (now - last_sub) < 60:
        await message.reply("⏳ Подожди минуту перед отправкой следующего мема.")
        return
    SUGGEST_COOLDOWN[user.id] = now

    raw_caption = (message.caption or "").strip()
    if not raw_caption:
        raw_caption = f"Мем от {user.first_name}"
    safe_title = re.sub(r'[\\/*?:"<>|]', "", raw_caption)[:45].strip() or "Без названия"

    log_action(message, f"Предложил мем: «{safe_title}»")

    mod_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚪️ Обычная", callback_data=f"mod:common:{user.id}"),
                InlineKeyboardButton(text="🔵 Редкая", callback_data=f"mod:rare:{user.id}"),
            ],
            [
                InlineKeyboardButton(text="🟣 Эпическая", callback_data=f"mod:epic:{user.id}"),
                InlineKeyboardButton(text="🟡 Легендарная", callback_data=f"mod:legendary:{user.id}"),
            ],
            [
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"mod:reject:{user.id}"),
            ],
        ]
    )

    user_tag = f"@{user.username}" if user.username else f"id:{user.id}"
    admin_caption = (
        f"📩 <b>Новый мем в предложке!</b>\n"
        f"👤 Автор: {html.escape(user.full_name)} ({user_tag})\n"
        f"🏷 Название: <b>{html.escape(safe_title)}</b>"
    )

    try:
        if message.photo:
            await bot.send_photo(
                ADMIN_ID,
                photo=message.photo[-1].file_id,
                caption=admin_caption,
                reply_markup=mod_kb,
                parse_mode="HTML",
            )
        elif message.animation:
            await bot.send_animation(
                ADMIN_ID,
                animation=message.animation.file_id,
                caption=admin_caption,
                reply_markup=mod_kb,
                parse_mode="HTML",
            )
        await message.reply("✅ Твой мем отправлен на модерацию! Если его примут, ты получишь награду.")
    except Exception as e:
        logging.error(f"Ошибка отправки предложки админу: {e}")
        await message.reply("⚠️ Не удалось отправить заявку, попробуй чуть позже.")


@router.callback_query(F.data.startswith("mod:"))
async def moderate_meme_callback(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступно только админу", show_alert=True)
        return

    parts = callback.data.split(":")
    action = parts[1]
    author_id = int(parts[2])

    msg = callback.message
    caption_text = msg.caption or ""
    title_match = re.search(r"Название:\s*(.+)", caption_text)
    card_title = title_match.group(1).strip() if title_match else "Новый мем"
    clean_filename_base = re.sub(r'[\\/*?:"<>|]', "", card_title)[:45].strip() or "meme"

    if action == "reject":
        await msg.edit_caption(caption=f"{caption_text}\n\n❌ <b>Отклонено</b>", parse_mode="HTML")
        try:
            await bot.send_message(
                author_id,
                f"😔 Твой предложенный мем «<b>{html.escape(card_title)}</b>» не прошёл модерацию.",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await callback.answer("Отклонено")
        return

    rarity_info = RARITY_BY_KEY.get(action, RARITIES[0])
    folder_key, rarity_title, _, _, _, emoji = rarity_info
    target_dir = MEMES_DIR / folder_key
    target_dir.mkdir(parents=True, exist_ok=True)

    unique_suffix = hex(int(time.time()))[2:]
    if msg.photo:
        file_id = msg.photo[-1].file_id
        dest_path = target_dir / f"{clean_filename_base}_{unique_suffix}.jpg"
    elif msg.animation:
        file_id = msg.animation.file_id
        dest_path = target_dir / f"{clean_filename_base}_{unique_suffix}.gif"
    else:
        await callback.answer("Файл не найден", show_alert=True)
        return

    file_obj = await bot.get_file(file_id)
    await bot.download_file(file_obj.file_path, destination=dest_path)

    ensure_user_row(author_id, author_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET score = score + 2500, coins = coins + 25 WHERE user_id = ?",
            (author_id,),
        )

    await msg.edit_caption(
        caption=f"{caption_text}\n\n✅ <b>Одобрено!</b> ({emoji} {rarity_title})",
        parse_mode="HTML",
    )
    try:
        await bot.send_message(
            author_id,
            f"🎉 Твой мем «<b>{html.escape(card_title)}</b>» добавлен в игру как {emoji} <b>{rarity_title}</b>!\n"
            "Тебе начислено <b>+2,500 очков</b> и <b>+25 монет</b>!",
            parse_mode="HTML",
        )
    except Exception:
        pass
    await callback.answer("Мем добавлен в игру!")


# === ОТЧЁТЫ, БЭКАПЫ И СТАТИСТИКА РАЗРАБОТЧИКА ===
def build_full_report() -> tuple[str, Path]:
    now_msk = datetime.now(MSK_TZ)
    with sqlite3.connect(DB_PATH) as conn:
        total_logs = conn.execute("SELECT COUNT(*) FROM action_logs").fetchone()[0]
        total_users = conn.execute("SELECT COUNT(DISTINCT user_id) FROM users").fetchone()[0]
        total_chats = conn.execute("SELECT COUNT(DISTINCT chat_id) FROM users").fetchone()[0]
        total_cards = conn.execute(
            "SELECT SUM(common_cnt + rare_cnt + epic_cnt + legendary_cnt) FROM users"
        ).fetchone()[0] or 0

        top_players = conn.execute(
            """
            SELECT user_id, SUM(score) as s, SUM(coins) as c,
                   SUM(common_cnt + rare_cnt + epic_cnt + legendary_cnt) as cards
            FROM users
            GROUP BY user_id
            ORDER BY s DESC
            LIMIT 25
            """
        ).fetchall()

        all_logs = conn.execute(
            """
            SELECT timestamp, full_name, username, user_id, chat_title, action
            FROM action_logs
            ORDER BY id DESC
            """
        ).fetchall()

    hour_counts = {}
    for ts, *_ in all_logs:
        h = datetime.fromtimestamp(ts, MSK_TZ).hour
        hour_counts[h] = hour_counts.get(h, 0) + 1
    peak_hours = sorted(hour_counts.items(), key=lambda x: x[1], reverse=True)[:5]
    peak_str = ", ".join(f"{h:02d}:00 ({cnt})" for h, cnt in peak_hours) or "нет данных"

    summary = (
        f"📊 <b>Отчёт бота на {now_msk.strftime('%d.%m.%Y %H:%M')} (МСК)</b>\n\n"
        f"👥 Уникальных игроков: <b>{total_users}</b>\n"
        f"💬 Активных чатов: <b>{total_chats}</b>\n"
        f"🃏 Всего открыто карт: <b>{total_cards}</b>\n"
        f"📝 Всего нажатий/действий: <b>{total_logs}</b>\n"
        f"🔥 Пиковые часы активности (МСК): <b>{peak_str}</b>"
    )

    report_lines = [
        f"=== ПОЛНЫЙ ОТЧЁТ БОТА ({now_msk.strftime('%d.%m.%Y %H:%M')} МСК) ===",
        f"Игроков: {total_users} | Чатов: {total_chats} | Карт: {total_cards} | Действий: {total_logs}",
        f"Пиковые часы (МСК): {peak_str}",
        "",
        "--- ТОП ИГРОКОВ ПО ОЧКАМ ---",
    ]
    for idx, (uid, s, c, cards) in enumerate(top_players, start=1):
        report_lines.append(f"{idx}. ID {uid} — {s} очк. | {c} монет | {cards} карт")

    report_lines.append("")
    report_lines.append("--- ПОЛНАЯ ИСТОРИЯ ВСЕХ ДЕЙСТВИЙ ---")
    for ts, full_name, username, uid, chat_title, action in all_logs:
        dt_str = datetime.fromtimestamp(ts, MSK_TZ).strftime("%d.%m.%Y %H:%M:%S")
        report_lines.append(f"[{dt_str}] {full_name} (@{username}, id:{uid}) | {chat_title} -> {action}")

    report_path = Path(__file__).parent / "full_report.txt"
    report_path.write_text("\n".join(report_lines), encoding="utf-8")
    return summary, report_path


@router.message(Command("stats"))
@router.message(F.text.lower() == "статистика")
async def dev_stats_handler(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    summary, report_path = build_full_report()
    await message.answer(summary, parse_mode="HTML")
    await message.answer_document(FSInputFile(report_path), caption="📄 Полная статистика за всё время")


@router.message(Command("backup"))
@router.message(F.text.lower() == "бэкап")
async def dev_backup_handler(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    if DB_PATH.exists():
        await message.answer_document(FSInputFile(DB_PATH), caption="💾 Резервная копия базы данных (bot_data.db)")


@router.message(Command("restore"))
@router.message(F.caption == "/restore")
async def dev_restore_handler(message: Message, bot: Bot):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    doc = message.document or (message.reply_to_message.document if message.reply_to_message else None)
    if not doc:
        await message.reply("📎 Прикрепи файл <code>bot_data.db</code> с подписью <code>/restore</code>.", parse_mode="HTML")
        return
    file_obj = await bot.get_file(doc.file_id)
    await bot.download_file(file_obj.file_path, destination=DB_PATH)
    init_db()
    await message.reply("✅ База данных успешно восстановлена!")


async def daily_report_scheduler(bot: Bot):
    while True:
        now_msk = datetime.now(MSK_TZ)
        target = now_msk.replace(hour=20, minute=0, second=0, microsecond=0)
        if now_msk >= target:
            target += timedelta(days=1)
        wait_sec = (target - now_msk).total_seconds()
        await asyncio.sleep(wait_sec)
        try:
            summary, report_path = build_full_report()
            await bot.send_message(ADMIN_ID, summary, parse_mode="HTML")
            await bot.send_document(ADMIN_ID, FSInputFile(report_path), caption="📄 Ежедневный отчёт за всё время")
            if DB_PATH.exists():
                await bot.send_document(ADMIN_ID, FSInputFile(DB_PATH), caption="💾 Автобэкап базы данных")
        except Exception as e:
            logging.error(f"Ошибка ежедневного отчёта: {e}")


# === ЗАПУСК ===
async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения!")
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
