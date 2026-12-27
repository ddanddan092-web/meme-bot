import asyncio
import html
import hashlib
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
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# === НАСТРОЙКИ ===
BOT_TOKEN = os.getenv("8845548736:AAHob_F3I7rgVPoaVBD7JdksqsCAvZMVNVg", "8845548736:AAHob_F3I7rgVPoaVBD7JdksqsCAvZMVNVg")
ADMIN_ID = int(os.getenv("5378889462", "5378889462"))

MEMES_DIR = Path(__file__).parent / "memes"
DB_PATH = Path(__file__).parent / "bot_data.db"
COOLDOWN_SECONDS = 12 * 60 * 60  # 12 часов в секундах
MSK_TZ = timezone(timedelta(hours=3))

# Настройки редкостей: (папка, название, шанс_веса, очки, монеты)
RARITIES = [
    ("common", "Обычная", 60, 1000, 6),
    ("rare", "Редкая", 25, 2500, 15),
    ("epic", "Эпическая", 12, 5000, 35),
    ("legendary", "Легендарная", 3, 10000, 80),
]

RARITY_ALIASES = {
    "обычная": "common",
    "common": "common",
    "редкая": "rare",
    "rare": "rare",
    "эпическая": "epic",
    "epic": "epic",
    "легендарная": "legendary",
    "legendary": "legendary",
}

RARITY_TITLES = {r[0]: r[1] for r in RARITIES}

# Настройки рефералки и наград
REF_INVITEE_POINTS = 1000
REF_INVITEE_COINS = 10
REF_INVITER_POINTS = 1500
GROUP_ADD_MIN_MEMBERS = 10
GROUP_ADD_POINTS = 3000
GROUP_ADD_COINS = 30
SUGGEST_REWARD_POINTS = 500
SUGGEST_REWARD_COINS = 25

logging.basicConfig(level=logging.INFO)
router = Router()

# Кэш заявок на модерацию и кулдаун предложки
PENDING_SUGGESTIONS: dict[str, dict] = {}
SUGGEST_COOLDOWN: dict[int, float] = {}


# === БАЗА ДАННЫХ ===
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
                card_name TEXT,
                user_id INTEGER,
                PRIMARY KEY (card_name, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS referrals (
                invitee_id INTEGER PRIMARY KEY,
                inviter_id INTEGER,
                activated INTEGER DEFAULT 0,
                created_at REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rewarded_groups (
                chat_id INTEGER PRIMARY KEY,
                adder_id INTEGER,
                rewarded_at REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS global_bonuses (
                user_id INTEGER PRIMARY KEY,
                bonus_score INTEGER DEFAULT 0,
                bonus_coins INTEGER DEFAULT 0,
                free_rolls INTEGER DEFAULT 0,
                refs_count INTEGER DEFAULT 0,
                groups_count INTEGER DEFAULT 0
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
            # Автоматическая миграция старой базы без потери данных
        cols_card_owners = [
            row[1] for row in conn.execute("PRAGMA table_info(card_owners)").fetchall()
        ]
        if cols_card_owners and "card_name" not in cols_card_owners:
            conn.execute("ALTER TABLE card_owners ADD COLUMN card_name TEXT")

        cols_users = [
            row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        ]
        if cols_users and "coins" not in cols_users:
            conn.execute("ALTER TABLE users ADD COLUMN coins INTEGER DEFAULT 0")
        if cols_users and "free_spins" not in cols_users:
            conn.execute("ALTER TABLE users ADD COLUMN free_spins INTEGER DEFAULT 0")


def log_action(user_id: int, username: str | None, full_name: str, chat_id: int, chat_title: str, action_name: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO action_logs (timestamp, user_id, username, full_name, chat_id, chat_title, action)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                user_id,
                username or "нет_юзернейма",
                full_name,
                chat_id,
                chat_title,
                action_name,
            ),
        )


def log_msg(message: Message, action_name: str):
    if not message.from_user:
        return
    chat_title = message.chat.title if message.chat.title else "Личные сообщения"
    log_action(
        message.from_user.id,
        message.from_user.username,
        message.from_user.full_name,
        message.chat.id,
        chat_title,
        action_name,
    )


def ensure_global_user(conn: sqlite3.Connection, user_id: int):
    conn.execute(
        "INSERT OR IGNORE INTO global_bonuses (user_id) VALUES (?)",
        (user_id,),
    )


def add_global_reward(user_id: int, points: int = 0, coins: int = 0, free_rolls: int = 0, refs_inc: int = 0, groups_inc: int = 0):
    with sqlite3.connect(DB_PATH) as conn:
        ensure_global_user(conn, user_id)
        conn.execute(
            """
            UPDATE global_bonuses SET
                bonus_score = bonus_score + ?,
                bonus_coins = bonus_coins + ?,
                free_rolls = free_rolls + ?,
                refs_count = refs_count + ?,
                groups_count = groups_count + ?
            WHERE user_id = ?
            """,
            (points, coins, free_rolls, refs_inc, groups_inc, user_id),
        )
        if points or coins:
            conn.execute(
                """
                UPDATE users SET
                    score = score + ?,
                    coins = coins + ?
                WHERE user_id = ?
                """,
                (points, coins, user_id),
            )


def reset_user_cooldowns(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE users SET last_used = 0 WHERE user_id = ?", (user_id,))


def get_global_bonus(user_id: int) -> dict:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT bonus_score, bonus_coins, free_rolls, refs_count, groups_count FROM global_bonuses WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return {"bonus_score": 0, "bonus_coins": 0, "free_rolls": 0, "refs_count": 0, "groups_count": 0}
        return {
            "bonus_score": row[0],
            "bonus_coins": row[1],
            "free_rolls": row[2],
            "refs_count": row[3],
            "groups_count": row[4],
        }


def get_user_stats(user_id: int, chat_id: int) -> dict:
    gb = get_global_bonus(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT last_used, score, coins, common_cnt, rare_cnt, epic_cnt, legendary_cnt
            FROM users WHERE user_id = ? AND chat_id = ?
            """,
            (user_id, chat_id),
        ).fetchone()
        if not row:
            return {
                "last_used": 0.0,
                "score": gb["bonus_score"],
                "coins": gb["bonus_coins"],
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


def record_card_drop(user_id: int, chat_id: int, timestamp: float, rarity_key: str, points: int, coins: int, card_name: str, use_free_roll: bool = False) -> tuple[int, int, float]:
    col_name = f"{rarity_key}_cnt"
    gb = get_global_bonus(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        existing = conn.execute(
            "SELECT score, coins, last_used FROM users WHERE user_id = ? AND chat_id = ?",
            (user_id, chat_id),
        ).fetchone()

        new_last_used = existing[2] if (existing and use_free_roll) else timestamp

        if not existing:
            start_score = gb["bonus_score"] + points
            start_coins = gb["bonus_coins"] + coins
            conn.execute(
                f"""
                INSERT INTO users (user_id, chat_id, last_used, score, coins, {col_name})
                VALUES (?, ?, ?, ?, ?, 1)
                """,
                (user_id, chat_id, new_last_used, start_score, start_coins),
            )
            total_score, total_coins = start_score, start_coins
        else:
            total_score = existing[0] + points
            total_coins = existing[1] + coins
            conn.execute(
                f"""
                UPDATE users SET
                    last_used = ?,
                    score = ?,
                    coins = ?,
                    {col_name} = {col_name} + 1
                WHERE user_id = ? AND chat_id = ?
                """,
                (new_last_used, total_score, total_coins, user_id, chat_id),
            )

        if use_free_roll:
            conn.execute(
                "UPDATE global_bonuses SET free_rolls = MAX(0, free_rolls - 1) WHERE user_id = ?",
                (user_id,),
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

        pct = round((card_holders / total_players) * 100, 2)
        return total_score, total_coins, pct


async def check_and_activate_referral(invitee_id: int, invitee_name: str, bot: Bot):
    """Активирует рефералку при первом реальном действии (открытии карты в группе или добавлении группы)."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT inviter_id, activated FROM referrals WHERE invitee_id = ?",
            (invitee_id,),
        ).fetchone()
        if not row or row[1] == 1:
            return
        inviter_id = row[0]
        conn.execute("UPDATE referrals SET activated = 1 WHERE invitee_id = ?", (invitee_id,))

    reset_user_cooldowns(inviter_id)
    add_global_reward(inviter_id, points=REF_INVITER_POINTS, free_rolls=1, refs_inc=1)

    msg_text = "\n".join([
        f"🎉 Твой друг **{invitee_name}** активировал рефералку!\n",
        "Тебе начислено:",
        f"✨ **+{REF_INVITER_POINTS:,} очков**",
        "🎲 **Сброшен 12-часовой таймер** (+1 бесплатная крутка в любом чате)!",
    ])
    try:
        await bot.send_message(inviter_id, msg_text, parse_mode="Markdown")
    except Exception:
        pass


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


def clean_card_title(stem: str) -> str:
    cleaned = re.sub(r"[_-]+", " ", stem).strip()
    cleaned = re.sub(r"\d+$", "", cleaned).strip()
    return cleaned if cleaned else stem


def sanitize_filename(name: str) -> str:
    safe = re.sub(r'[\\/*?:"<>|]', "", name).strip()
    return safe[:60] if safe else f"card_{int(time.time())}"


def get_random_card() -> tuple[Path, str, str, int, int] | None:
    allowed_ext = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".jfif", ".avif"}
    available = []

    for key, title, weight, points, coins in RARITIES:
        folder_path = MEMES_DIR / key
        if folder_path.exists():
            files = [f for f in folder_path.iterdir() if f.is_file() and f.suffix.lower() in allowed_ext]
            if files:
                available.append((files, key, title, weight, points, coins))

    if not available and MEMES_DIR.exists():
        root_files = [f for f in MEMES_DIR.iterdir() if f.is_file() and f.suffix.lower() in allowed_ext]
        if root_files:
            available.append((root_files, "common", "Обычная", 100, 1000, 6))

    if not available:
        return None

    weights = [item[3] for item in available]
    chosen_files, key, title, _, points, coins = random.choices(available, weights=weights, k=1)[0]
    return random.choice(chosen_files), key, title, points, coins


# === ОТСЛЕЖИВАНИЕ ДОБАВЛЕНИЯ БОТА В НОВУЮ ГРУППУ ===
@router.my_chat_member()
async def bot_added_to_group(event: ChatMemberUpdated, bot: Bot):
    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status

    if old_status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED} and new_status in {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
    }:
        chat = event.chat
        adder = event.from_user
        if chat.type not in {"group", "supergroup"} or not adder:
            return

        log_action(adder.id, adder.username, adder.full_name, chat.id, chat.title or "Группа", "Добавил бота в группу")

        try:
            members_count = await bot.get_chat_member_count(chat.id)
        except Exception:
            members_count = 0

        with sqlite3.connect(DB_PATH) as conn:
            already = conn.execute("SELECT 1 FROM rewarded_groups WHERE chat_id = ?", (chat.id,)).fetchone()
            if not already and members_count >= GROUP_ADD_MIN_MEMBERS:
                conn.execute(
                    "INSERT INTO rewarded_groups (chat_id, adder_id, rewarded_at) VALUES (?, ?, ?)",
                    (chat.id, adder.id, time.time()),
                )
                give_reward = True
            else:
                give_reward = False

        if give_reward:
            add_global_reward(adder.id, points=GROUP_ADD_POINTS, coins=GROUP_ADD_COINS, groups_inc=1)
            await check_and_activate_referral(adder.id, adder.first_name, bot)
            reward_text = "\n".join([
                f"🚀 Спасибо за добавление бота в группу **«{chat.title}»** ({members_count} уч.)!\n",
                "Тебе начислена награда:",
                f"✨ **+{GROUP_ADD_POINTS:,} очков**",
                f"💰 **+{GROUP_ADD_COINS} монет**",
            ])
            try:
                await bot.send_message(adder.id, reward_text, parse_mode="Markdown")
            except Exception:
                pass

        bot_info = await bot.get_me()
        welcome_text = "\n".join([
            f"👋 Привет, чат! Я карточный мем-бот @{bot_info.username}.",
            "Пишите **мем** или `/bonus` каждые 12 часов, чтобы выбивать карточки и соревноваться в `/top`!",
        ])
        await bot.send_message(chat.id, welcome_text, parse_mode="Markdown")


# === КОМАНДА /START И РЕФЕРАЛЬНЫЙ ВХОД ===
@router.message(Command("start"))
async def start_handler(message: Message, command: CommandObject, bot: Bot):
    log_msg(message, "Команда /start")
    bot_info = await bot.get_me()

    ref_notice = ""
    if message.from_user and command.args and command.args.startswith("ref_"):
        try:
            inviter_id = int(command.args.replace("ref_", ""))
            invitee_id = message.from_user.id
            if inviter_id != invitee_id:
                with sqlite3.connect(DB_PATH) as conn:
                    exists_ref = conn.execute(
                        "SELECT 1 FROM referrals WHERE invitee_id = ?", (invitee_id,)
                    ).fetchone()
                    exists_user = conn.execute(
                        "SELECT 1 FROM users WHERE user_id = ?", (invitee_id,)
                    ).fetchone()
                    if not exists_ref and not exists_user:
                        conn.execute(
                            "INSERT INTO referrals (invitee_id, inviter_id, activated, created_at) VALUES (?, ?, 0, ?)",
                            (invitee_id, inviter_id, time.time()),
                        )
                        add_global_reward(invitee_id, points=REF_INVITEE_POINTS, coins=REF_INVITEE_COINS)
                        ref_notice = "\n".join([
                            "",
                            "🎁 **Реферальный бонус активирован!**",
                            f"Тебе начислено **+{REF_INVITEE_POINTS:,} очков** и **+{REF_INVITEE_COINS} монет** на старт. Открой первую карточку в любой группе, чтобы твой друг тоже получил награду!",
                            "",
                        ])
        except ValueError:
            pass

    add_to_group_url = "https://t.me" + chr(47) + f"{bot_info.username}?startgroup=true"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить бота в группу", url=add_to_group_url)],
            [InlineKeyboardButton(text="👥 Пригласить друга (Бонус)", callback_data="open_ref")],
            [InlineKeyboardButton(text="📩 Предложить свой мем", callback_data="how_to_suggest")],
        ]
    )

    text = "\n".join([
        "👋 **Привет! Я карточный мем-бот для чатов.**",
        ref_notice,
        "🎲 **Как играть:**",
        "Добавь меня в группу и пиши `/bonus`, `/meme` или слово **мем** раз в **12 часов**, чтобы выбивать карточки и копить очки.\n",
        "📊 **Команды в чате:**",
        "• `/bonus` или **мем** — получить карточку",
        "• `/profile` или **профиль** — твои очки, монеты и коллекция",
        "• `/top` или **топ** — таблица лидеров чата",
        "• `/ref` — реферальная ссылка и бонусы за друзей",
        "• `/suggest` — предложить свой мем в игру",
    ])
    await message.answer(text, reply_markup=keyboard, parse_mode="Markdown")


# === РЕФЕРАЛЬНАЯ ПРОГРАММА (/ref) ===
async def build_ref_message(user_id: int, bot: Bot) -> tuple[str, InlineKeyboardMarkup]:
    bot_info = await bot.get_me()
    ref_link = "https://t.me" + chr(47) + f"{bot_info.username}?start=ref_{user_id}"
    add_group_url = "https://t.me" + chr(47) + f"{bot_info.username}?startgroup=true"
    gb = get_global_bonus(user_id)

    text = "\n".join([
        "👥 **Реферальная программа и бонусы**\n",
        "🔗 **Твоя личная ссылка для друзей:**",
        f"`{ref_link}`\n",
        "🎁 **Награда за каждого друга:**",
        f"• Другу на старт: **+{REF_INVITEE_POINTS:,} очков** и **+{REF_INVITEE_COINS} монет**",
        f"• Тебе (как только друг откроет 1-ю карту в любой группе): **сброс 12-часового таймера** (+1 крутка) и **+{REF_INVITER_POINTS:,} очков**!\n",
        "🚀 **Награда за добавление бота в группу:**",
        f"• Закинь бота в любой чат от **{GROUP_ADD_MIN_MEMBERS} участников** и получи **+{GROUP_ADD_POINTS:,} очков** и **+{GROUP_ADD_COINS} монет**!\n",
        f"📊 Приглашено друзей: **{gb['refs_count']}** | Добавлено групп: **{gb['groups_count']}**",
    ])
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить бота в группу", url=add_group_url)]
        ]
    )
    return text, kb


@router.message(Command("ref"))
@router.message(F.text.lower().in_({"реф", "рефералка", "пригласить"}))
async def ref_command_handler(message: Message, bot: Bot):
    if not message.from_user:
        return
    log_msg(message, "Просмотр реферальной ссылки")
    text, kb = await build_ref_message(message.from_user.id, bot)
    await message.answer(text, reply_markup=kb, parse_mode="Markdown")


@router.callback_query(F.data == "open_ref")
async def ref_callback_handler(callback: CallbackQuery, bot: Bot):
    log_action(
        callback.from_user.id,
        callback.from_user.username,
        callback.from_user.full_name,
        callback.message.chat.id if callback.message else callback.from_user.id,
        "Кнопка рефералки",
        "Нажал кнопку Бонус за друзей",
    )
    text, kb = await build_ref_message(callback.from_user.id, bot)
    await callback.message.answer(text, reply_markup=kb, parse_mode="Markdown")
    await callback.answer()


# === ВЫДАЧА КАРТОЧКИ ===
@router.message(Command("bonus", "meme"))
@router.message(F.text.lower().in_({"мем", "мемасик", "дай мем", "карта", "бонус"}))
async def send_meme_handler(message: Message, bot: Bot):
    if not message.from_user:
        return

    user_id = message.from_user.id
    chat_id = message.chat.id
    now = time.time()

    stats = get_user_stats(user_id, chat_id)
    gb = get_global_bonus(user_id)
    passed = now - stats["last_used"]

    use_free_roll = False
    if passed < COOLDOWN_SECONDS:
        if gb["free_rolls"] > 0:
            use_free_roll = True
        else:
            left = format_remaining_time(COOLDOWN_SECONDS - passed)
            log_msg(message, f"Запрос карты (отказ: кулдаун {left})")
            wait_text = "\n".join([
                f"⏳ Бонусная карточка будет доступна через **{left}**.",
                "💡 Хочешь открыть прямо сейчас? Пригласи друга через `/ref` и получи внеочередную крутку!",
            ])
            await message.reply(wait_text, parse_mode="Markdown")
            return

    card = get_random_card()
    if not card:
        log_msg(message, "Запрос карты (ошибка: нет картинок)")
        await message.reply("😢 Карточки временно закончились! Загляни чуть позже.")
        return

    meme_path, _, rarity_title, points, coins = card
    card_title = clean_card_title(meme_path.stem)

    total_score, total_coins, owners_pct = record_card_drop(
        user_id, chat_id, now, card[1], points, coins, card_title, use_free_roll=use_free_roll
    )

    if message.chat.type in {"group", "supergroup"}:
        await check_and_activate_referral(user_id, message.from_user.first_name, bot)

    roll_note = " (использована бонусная крутка!)" if use_free_roll else ""
    log_msg(message, f"Выбил карту «{card_title}» [{rarity_title} +{points}]{roll_note}")

    caption = "\n".join([
        f"Карточка «{card_title}» теперь у тебя!\n",
        f"💎 Редкость • {rarity_title}",
        f"👥 Есть у {str(owners_pct).replace('.', ',')}% игроков",
        f"✨ Очки • +{points:,} [{total_score:,}]",
        f"💰 Монеты • +{coins:,} [{total_coins:,}]\n",
        "🎉 Бонусная карточка каждые 12 часов с командой /bonus",
    ])

    bot_info = await bot.get_me()
    add_group_url = "https://t.me" + chr(47) + f"{bot_info.username}?startgroup=true"
    card_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ В свой чат", url=add_group_url),
                InlineKeyboardButton(text="🎁 Бонус за друзей", callback_data="open_ref"),
            ]
        ]
    )

    media = FSInputFile(meme_path)
    if meme_path.suffix.lower() == ".gif":
        await message.reply_animation(media, caption=caption, reply_markup=card_kb)
    else:
        await message.reply_photo(media, caption=caption, reply_markup=card_kb)


# === ПРОФИЛЬ ИГРОКА ===
@router.message(Command("profile"))
@router.message(F.text.lower().in_({"профиль", "мои карты", "очки"}))
async def profile_handler(message: Message):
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
        f"🃏 Всего открыто карт: <b>{total}</b>\n\n"
        f"⚪️ Обычных: <b>{stats['common']}</b>\n"
        f"🔵 Редких: <b>{stats['rare']}</b>\n"
        f"🟣 Эпических: <b>{stats['epic']}</b>\n"
        f"🟡 Легендарных: <b>{stats['legendary']}</b>"
    )
    await message.reply(text, parse_mode="HTML")

async def top_handler(message: Message, bot: Bot):
    log_msg(message, "Просмотр топа чата")
    with sqlite3.connect(DB_PATH) as conn:
        top = conn.execute(
            """
            SELECT user_id, score, (common_cnt + rare_cnt + epic_cnt + legendary_cnt) AS total_cards
            FROM users
            WHERE chat_id = ?
            ORDER BY score DESC, total_cards DESC
            LIMIT 10
            """,
            (message.chat.id,),
        ).fetchall()

    if not top:
        await message.reply("В этом чате еще никто не открывал карточки.")
        return

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = ["🏆 **Рейтинг игроков в этом чате:**\n"]

    for idx, (uid, score, total_cards) in enumerate(top, start=1):
        try:
            member = await bot.get_chat_member(message.chat.id, uid)
            name = member.user.first_name
        except Exception:
            name = f"Игрок ({uid})"
        prefix = medals.get(idx, f"{idx}.")
        lines.append(f"{prefix} {name} — **{score:,}** очк. ({total_cards} карт)")

    await message.reply("\n".join(lines), parse_mode="Markdown")


# === ПРЕДЛОЖКА МЕМОВ ОТ ИГРОКОВ ===
@router.callback_query(F.data == "how_to_suggest")
async def how_to_suggest_cb(callback: CallbackQuery):
    text = "\n".join([
        "📩 **Как предложить свой мем в игру:**\n",
        "Просто отправь мне в личку **картинку (или GIF)** и в подписи к ней напиши **название карточки** (например: `Кот за компом`).\n",
        f"Если админ одобрит твой мем, он появится в общей колоде, а ты получишь **+{SUGGEST_REWARD_POINTS:,} очков** и **+{SUGGEST_REWARD_COINS} монет**!",
    ])
    await callback.message.answer(text, parse_mode="Markdown")
    await callback.answer()


@router.message(Command("suggest"))
async def suggest_cmd(message: Message):
    text = "\n".join([
        "📩 Отправь мне в личные сообщения **фото или GIF** с подписью названия карточки.",
        f"За каждый принятый мем ты получишь **+{SUGGEST_REWARD_POINTS:,} очков** и **+{SUGGEST_REWARD_COINS} монет**!",
    ])
    await message.answer(text, parse_mode="Markdown")


@router.message(F.chat.type == "private", F.photo | F.animation)
async def incoming_meme_submission(message: Message, bot: Bot):
    if not message.from_user:
        return

    user = message.from_user
    caption = (message.caption or "").strip()

    if user.id == ADMIN_ID and caption:
        parts = caption.split(maxsplit=1)
        if len(parts) == 2 and parts[0].lower() in RARITY_ALIASES:
            rarity_key = RARITY_ALIASES[parts[0].lower()]
            card_title = sanitize_filename(parts[1])
            file_id = message.animation.file_id if message.animation else message.photo[-1].file_id
            ext = ".gif" if message.animation else ".jpg"
            dest = MEMES_DIR / rarity_key / f"{card_title}{ext}"
            await bot.download(file_id, destination=dest)
            log_msg(message, f"Админ добавил карту «{card_title}» в {rarity_key}")
            await message.reply(f"✅ Карточка **«{card_title}»** добавлена в **{RARITY_TITLES[rarity_key]}**!", parse_mode="Markdown")
            return

    now = time.time()
    if user.id != ADMIN_ID and now - SUGGEST_COOLDOWN.get(user.id, 0) < 60:
        await message.reply("⏳ Подожди минуту перед отправкой следующего мема.")
        return

    if not caption:
        await message.reply(
            "✍️ Добавь **название карточки** в подпись к картинке!\nПример: `Кот программист`",
            parse_mode="Markdown",
        )
        return

    SUGGEST_COOLDOWN[user.id] = now
    card_title = sanitize_filename(caption)
    file_id = message.animation.file_id if message.animation else message.photo[-1].file_id
    is_gif = bool(message.animation)

    sub_id = hashlib.md5(f"{user.id}_{now}".encode()).hexdigest()[:10]
    PENDING_SUGGESTIONS[sub_id] = {
        "user_id": user.id,
        "user_name": user.first_name,
        "file_id": file_id,
        "is_gif": is_gif,
        "title": card_title,
    }

    log_msg(message, f"Предложил мем «{card_title}» на модерацию")

    mod_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚪️ Обычная", callback_data=f"mod:common:{sub_id}"),
                InlineKeyboardButton(text="🔵 Редкая", callback_data=f"mod:rare:{sub_id}"),
            ],
            [
                InlineKeyboardButton(text="🟣 Эпическая", callback_data=f"mod:epic:{sub_id}"),
                InlineKeyboardButton(text="🟡 Легендарная", callback_data=f"mod:legendary:{sub_id}"),
            ],
            [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"mod:reject:{sub_id}")],
        ]
    )

    user_tag = f"@{user.username}" if user.username else f"id:{user.id}"
    admin_caption = "\n".join([
        "📩 **Новый мем в предложке!**",
        f"👤 Автор: **{user.first_name}** ({user_tag})",
        f"🏷 Название: **«{card_title}»**\n",
        "Выбери редкость для добавления или отклони:",
    ])

    if is_gif:
        await bot.send_animation(ADMIN_ID, file_id, caption=admin_caption, reply_markup=mod_kb, parse_mode="Markdown")
    else:
        await bot.send_photo(ADMIN_ID, file_id, caption=admin_caption, reply_markup=mod_kb, parse_mode="Markdown")

    await message.reply("✅ Твой мем отправлен на проверку! Если его одобрят, ты получишь награду.")


@router.callback_query(F.data.startswith("mod:"))
async def moderate_meme_callback(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    _, decision, sub_id = callback.data.split(":", 2)
    item = PENDING_SUGGESTIONS.pop(sub_id, None)

    if not item:
        await callback.answer("Заявка уже обработана или устарела.", show_alert=True)
        return

    if decision == "reject":
        log_action(ADMIN_ID, callback.from_user.username, callback.from_user.full_name, ADMIN_ID, "Модерация", f"Отклонил мем «{item['title']}»")
        await callback.message.edit_caption(
            caption=f"❌ Мем **«{item['title']}»** от {item['user_name']} отклонён.",
            parse_mode="Markdown",
        )
        try:
            await bot.send_message(
                item["user_id"],
                f"😔 К сожалению, твой мем **«{item['title']}»** не прошёл модерацию. Попробуй предложить другой!",
                parse_mode="Markdown",
            )
        except Exception:
            pass
        await callback.answer("Отклонено")
        return

    rarity_key = decision
    ext = ".gif" if item["is_gif"] else ".jpg"
    dest = MEMES_DIR / rarity_key / f"{item['title']}{ext}"
    if dest.exists():
        dest = MEMES_DIR / rarity_key / f"{item['title']}_{sub_id[:4]}{ext}"

    await bot.download(item["file_id"], destination=dest)
    add_global_reward(item["user_id"], points=SUGGEST_REWARD_POINTS, coins=SUGGEST_REWARD_COINS)

    log_action(
        ADMIN_ID,
        callback.from_user.username,
        callback.from_user.full_name,
        ADMIN_ID,
        "Модерация",
        f"Одобрил мем «{item['title']}» [{RARITY_TITLES[rarity_key]}]",
    )

    await callback.message.edit_caption(
        caption=f"✅ Мем **«{item['title']}»** добавлен в **{RARITY_TITLES[rarity_key]}**!",
        parse_mode="Markdown",
    )
    user_notify = "\n".join([
        f"🎉 Твой мем **«{item['title']}»** одобрен и добавлен в игру (редкость: **{RARITY_TITLES[rarity_key]}**)!",
        f"Награда: **+{SUGGEST_REWARD_POINTS:,} очков** и **+{SUGGEST_REWARD_COINS} монет**.",
    ])
    try:
        await bot.send_message(item["user_id"], user_notify, parse_mode="Markdown")
    except Exception:
        pass
    await callback.answer("Добавлено в игру!")


# === БЭКАП И ВОССТАНОВЛЕНИЕ БАЗЫ ===
@router.message(Command("backup"))
@router.message(F.text.lower() == "бэкап")
async def backup_db_handler(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    if DB_PATH.exists():
        await message.answer_document(FSInputFile(DB_PATH), caption="💾 Резервная копия базы данных `bot_data.db`", parse_mode="Markdown")


@router.message(F.chat.type == "private", F.document)
async def restore_db_handler(message: Message, bot: Bot):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    caption = (message.caption or "").strip().lower()
    if caption == "/restore" or message.document.file_name == "bot_data.db":
        await bot.download(message.document.file_id, destination=DB_PATH)
        await message.reply("✅ База данных `bot_data.db` успешно восстановлена!", parse_mode="Markdown")


# === ОТЛАДКА И ОТЧЁТ ДЛЯ РАЗРАБОТЧИКА ===
def build_full_report() -> tuple[str, bytes, str]:
    now_msk = datetime.now(MSK_TZ)
    with sqlite3.connect(DB_PATH) as conn:
        all_logs = conn.execute(
            "SELECT timestamp, user_id, username, full_name, chat_id, chat_title, action FROM action_logs ORDER BY id ASC"
        ).fetchall()

        players = conn.execute(
            """
            SELECT user_id, SUM(score) as total_score, SUM(coins) as total_coins,
                   SUM(common_cnt), SUM(rare_cnt), SUM(epic_cnt), SUM(legendary_cnt)
            FROM users GROUP BY user_id ORDER BY total_score DESC
            """
        ).fetchall()

        top_refs = conn.execute(
            "SELECT user_id, refs_count, groups_count FROM global_bonuses WHERE refs_count > 0 OR groups_count > 0 ORDER BY refs_count DESC, groups_count DESC LIMIT 10"
        ).fetchall()

        chats = conn.execute(
            """
            SELECT chat_id, COUNT(DISTINCT user_id), SUM(common_cnt + rare_cnt + epic_cnt + legendary_cnt), SUM(score)
            FROM users GROUP BY chat_id ORDER BY SUM(score) DESC
            """
        ).fetchall()

    total_logs = len(all_logs)
    unique_users = len({row[1] for row in all_logs})
    unique_chats = len({row[4] for row in all_logs})
    total_cards = sum((p[3] + p[4] + p[5] + p[6]) for p in players)

    hours_counter = Counter()
    names_map = {}
    chat_names_map = {}
    cards_counter = Counter()

    for ts, uid, uname, fname, cid, ctitle, action in all_logs:
        dt = datetime.fromtimestamp(ts, MSK_TZ)
        hours_counter[dt.hour] += 1
        names_map[uid] = f"{fname} (@{uname})" if uname != "нет_юзернейма" else f"{fname} (id:{uid})"
        chat_names_map[cid] = ctitle
        if action.startswith("Выбил карту "):
            cards_counter[action.replace("Выбил карту ", "")] += 1

    peak_hours_str = ", ".join(f"{h:02d}:00 ({cnt})" for h, cnt in hours_counter.most_common(5)) or "нет данных"

    summary = "\n".join([
        f"📊 **Отчёт бота на {now_msk.strftime('%d.%m.%Y %H:%M')} (МСК)**\n",
        f"👥 Уникальных игроков: **{unique_users}**",
        f"💬 Активных чатов: **{unique_chats}**",
        f"🃏 Всего открыто карт: **{total_cards}**",
        f"📝 Всего нажатий: **{total_logs}**",
        f"🔥 Пиковые часы (МСК): **{peak_hours_str}**\n",
        "📎 Полный лог за всё время, рейтинг игроков и рефоводов — во вложенном файле.",
    ])

    report_lines = [
        f"ПОЛНЫЙ ОТЧЁТ БОТА — {now_msk.strftime('%d.%m.%Y %H:%M:%S')} (МСК)",
        "=" * 65,
        f"Уникальных игроков: {unique_users}",
        f"Активных чатов: {unique_chats}",
        f"Всего выдано карточек: {total_cards}",
        f"Всего зафиксировано действий: {total_logs}",
        "",
        "1. АКТИВНОСТЬ ПО ЧАСАМ (МСК):",
    ]
    for h in range(24):
        report_lines.append(f"  {h:02d}:00 - {h:02d}:59 -> {hours_counter[h]} действий")

    report_lines.extend(["", "2. ТОП РЕФОВОДОВ И ПРИГЛАШЕНИЙ ГРУПП:"])
    if not top_refs:
        report_lines.append("  Пока нет активированных рефералов.")
    for idx, (uid, r_cnt, g_cnt) in enumerate(top_refs, 1):
        report_lines.append(f"  {idx}. {names_map.get(uid, uid)} -> Друзей: {r_cnt} | Групп: {g_cnt}")

    report_lines.extend(["", "3. РЕЙТИНГ ИГРОКОВ ПО ОЧКАМ:"])
    for idx, (uid, sc, cn, c1, c2, c3, c4) in enumerate(players, 1):
        report_lines.append(
            f"  {idx}. {names_map.get(uid, uid)} -> {sc:,} очк. | {cn:,} монет | Карт: {c1+c2+c3+c4} (О:{c1}, Р:{c2}, Э:{c3}, Л:{c4})"
        )

    report_lines.extend(["", "4. СТАТИСТИКА ПО ГРУППАМ:"])
    for cid, u_cnt, crd_cnt, sc_sum in chats:
        report_lines.append(f"  • {chat_names_map.get(cid, cid)} (id:{cid}): игроков {u_cnt}, карт {crd_cnt}, очков {sc_sum:,}")

    report_lines.extend(["", "5. ТОП ВЫПАДАЮЩИХ КАРТОЧЕК:"])
    for card_lbl, cnt in cards_counter.most_common(20):
        report_lines.append(f"  • {card_lbl} — {cnt} раз(а)")

    report_lines.extend(["", "6. ПОЛНАЯ ХРОНОЛОГИЯ ВСЕХ ДЕЙСТВИЙ ЗА ВСЁ ВРЕМЯ:"])
    for ts, uid, uname, fname, cid, ctitle, action in all_logs:
        dt_str = datetime.fromtimestamp(ts, MSK_TZ).strftime("%d.%m.%Y %H:%M:%S")
        utag = f"@{uname}" if uname != "нет_юзернейма" else f"id:{uid}"
        report_lines.append(f"[{dt_str}] {fname} ({utag}) | Чат: «{ctitle}» -> {action}")

    file_bytes = "\n".join(report_lines).encode("utf-8")
    filename = f"report_{now_msk.strftime('%Y-%m-%d_%H-%M')}.txt"
    return summary, file_bytes, filename


@router.message(Command("stats"))
@router.message(F.text.lower() == "статистика")
async def manual_stats_handler(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    summary, file_bytes, filename = build_full_report()
    doc = BufferedInputFile(file_bytes, filename=filename)
    await message.answer_document(doc, caption=summary, parse_mode="Markdown")


async def daily_report_scheduler(bot: Bot):
    while True:
        now_msk = datetime.now(MSK_TZ)
        target = now_msk.replace(hour=20, minute=0, second=0, microsecond=0)
        if now_msk >= target:
            target += timedelta(days=1)
        await asyncio.sleep((target - now_msk).total_seconds())
        try:
            summary, file_bytes, filename = build_full_report()
            doc = BufferedInputFile(file_bytes, filename=filename)
            await bot.send_document(ADMIN_ID, doc, caption=summary, parse_mode="Markdown")
            if DB_PATH.exists():
                await bot.send_document(ADMIN_ID, FSInputFile(DB_PATH), caption="💾 Автобэкап базы данных")
        except Exception as e:
            logging.error(f"Ошибка ежедневного отчёта: {e}")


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
