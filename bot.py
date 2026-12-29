import asyncio
from datetime import datetime, timedelta
import base64
import html
import io
import json
import logging
import os
import re
import random
import sqlite3
import time
import unicodedata
from pathlib import Path
from difflib import SequenceMatcher

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, ReactionTypeEmoji
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, ChatMemberHandler, CommandHandler, MessageHandler, ContextTypes, filters
from telegram.error import RetryAfter
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)


# Use the user's selected 27 reactions; unsupported reactions fall back to ❤️.
REACTIONS = [
    "😇", "🤗", "😍", "💯", "🍿", "👌", "👍", "🎅", "🥰", "🤩", "😱", "🤣",
    "😘", "👏", "😛", "😈", "🎉", "⚡️", "🫡", "🤓", "😎", "🏆", "🔥", "🤭",
    "🆒", "👻", "😁",
]


async def _apply_message_reaction(bot, chat_id, message_id):
    selected_reaction = random.choice(REACTIONS)
    try:
        await bot.set_message_reaction(
            chat_id=chat_id,
            message_id=message_id,
            reaction=[ReactionTypeEmoji(selected_reaction)],
            is_big=True,
        )
        log.info(
            "Message reaction set: chat_id=%s message_id=%s reaction=%s",
            chat_id, message_id, selected_reaction,
        )
        return
    except Exception:
        log.warning(
            "Random reaction %s was rejected; trying heart: chat_id=%s message_id=%s",
            selected_reaction, chat_id, message_id,
        )

    try:
        await bot.set_message_reaction(
            chat_id=chat_id,
            message_id=message_id,
            reaction=[ReactionTypeEmoji("❤️")],
            is_big=True,
        )
        log.info("Fallback heart reaction set: chat_id=%s message_id=%s", chat_id, message_id)
    except Exception:
        log.exception(
            "Both random and heart reactions failed: chat_id=%s message_id=%s",
            chat_id, message_id,
        )


async def react_to_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Schedule reactions in the background so replies never wait for Telegram's reaction API."""
    message = update.effective_message
    if not message:
        return

    # Text messages use .text; media messages may carry their text in .caption.
    message_text = (message.text or message.caption or "").strip()
    first_token = message_text.split(maxsplit=1)[0] if message_text else ""
    command = first_token.split("@", 1)[0].lower()

    # Keep /start reactive while skipping other slash commands for faster command replies.
    if message_text.startswith("/") and command != "/start":
        return
    context.application.create_task(
        _apply_message_reaction(context.bot, message.chat_id, message.message_id),
        update=update,
        name="message-reaction",
    )
TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = 1315244338
MOVIE_DATABASE_CHANNEL_ID = -1004402999657
SUGGESTION_DATABASE_CHANNEL_ID = -1004319588685
DELETE_CHANNEL_ID = -1004392593374
PM_LOG_CHANNEL_DEFAULT_ID = -1004324692421
LIVE_FORWARD_SOURCE_CHANNEL_ID = -1004301848913
LIVE_FORWARD_DESTINATION_CHANNEL_ID = -1003760289310

# Default Source Channel from Nathasha's /fs settings.
DEFAULT_DUMP_SOURCE_CHANNEL_ID = -1004404504180

# Default Source -> Dumps channels copied from Nathasha's db_settings.py.
DEFAULT_DUMP_CHANNEL_IDS = [
    -1002638576408,
    -1002768484256,
    -1002327754723,
    -1001987788841,
    -1003294686985,
    -1003168185513,
    -1002850867487,
]
# TMDB Read Access Token from Ironman poster plugin.
TMDB_BEARER_TOKEN = os.getenv("TMDB_BEARER_TOKEN", "").strip()
MOVIE_BOT = "Samp_yu5bot"
TMDB_BASE = "https://api.themoviedb.org/3"
OMDB_API_KEY = os.getenv("OMDB_API_KEY", "").strip()
OMDB_BASE = "https://www.omdbapi.com/"
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "").strip()
LANGUAGE = "en-US"

_HTTP_CLIENT = None
_API_CACHE = {}
_API_CACHE_TTL = 180
_SUGGESTION_CACHE = {}
_SUGGESTION_CACHE_TTL = 45
COUNTRY = "IN"


def format_tmdb_date(value):
    """Format TMDb ISO dates as DD-MM-YYYY."""
    if not value:
        return "Not Announced Yet"
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").strftime("%d-%m-%Y")
    except (TypeError, ValueError):
        return value

# Use PostgreSQL when DATABASE_URL is configured (recommended for Render).
# SQLite remains available for local testing, but its data is not durable on Render Free.
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()
MONGODB_NAME = "personal_clone"
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DATA_DIR = Path(os.getenv("DATA_DIR", "."))
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    DATA_DIR = Path(".")
DB_PATH = DATA_DIR / "personal_clone.db"


class MongoCursor:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        if not self.row:
            return None
        if "value" in self.row:
            return (self.row["value"],)
        if "user_id" in self.row:
            return (self.row["user_id"],)
        return None


class MongoDatabaseConnection:
    """Small adapter retaining the existing SQL-style calls over MongoDB."""
    def __init__(self):
        from pymongo import MongoClient
        self.client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=10000)
        self.db = self.client[MONGODB_NAME]
        # Fail fast if the URI is invalid or MongoDB is unreachable.
        self.client.admin.command("ping")
        self.settings = self.db["settings"]
        self.relay_map = self.db["relay_map"]
        self.movies = self.db["movie_posts"]
        self.movies.create_index([("title_base", 1), ("updated_at", -1)])
        # Internet-discovered suggestion titles and channel-managed suggestion titles
        # remain separate from the photo/details movie database.
        self.title_index = self.db["title_index"]
        self.title_index.create_index([("title_base", 1), ("year", 1)], unique=True)
        self.title_index.create_index([("title_base", 1), ("updated_at", -1)])
        self.suggestions = self.db["suggestion_titles"]
        self.suggestions.create_index([("title_base", 1), ("year", 1)], unique=True)
        self.suggestions.create_index([("title_base", 1), ("updated_at", -1)])
        self.users = self.db["bot_users"]
        self.users.create_index("user_id", unique=True)
        self.broadcast_deliveries = self.db["broadcast_deliveries"]
        self.broadcast_deliveries.create_index([("source_chat_id", 1), ("source_message_id", 1)])
        self.groups = self.db["bot_groups"]
        self.groups.create_index("chat_id", unique=True)
        self.premium_users = self.db["premium_users"]
        self.premium_users.create_index("user_id", unique=True)
        self.payment_requests = self.db["payment_requests"]
        self.payment_requests.create_index([("user_id", 1), ("status", 1), ("created_at", -1)])

    def execute(self, sql, params=()):
        normalized = " ".join(sql.lower().split())
        if normalized.startswith("create table"):
            return MongoCursor()
        if normalized.startswith("select value from settings"):
            # Support both parameterized queries and SQL with a literal key.
            key = params[0] if params else None
            if key is None:
                match = re.search(r"\bkey\s*=\s*'([^']*)'", sql, re.IGNORECASE)
                if match:
                    key = match.group(1)
            if key is None:
                raise ValueError("Settings SELECT query is missing its key")
            return MongoCursor(self.settings.find_one({"key": str(key)}))
        if normalized.startswith("insert into settings"):
            self.settings.update_one(
                {"key": params[0]},
                {"$set": {"value": str(params[1])}},
                upsert=True,
            )
            return MongoCursor()
        if normalized.startswith("delete from settings"):
            self.settings.delete_one({"key": params[0]})
            return MongoCursor()
        if normalized.startswith("insert or replace into relay_map"):
            self.relay_map.replace_one(
                {"source_message_id": int(params[0])},
                {"source_message_id": int(params[0]), "user_id": int(params[1])},
                upsert=True,
            )
            return MongoCursor()
        if normalized.startswith("select user_id from relay_map"):
            return MongoCursor(self.relay_map.find_one({"source_message_id": int(params[0])}))
        raise NotImplementedError("Unsupported database query")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.client.close()


class DatabaseConnection:
    def __init__(self, connection, postgres=False):
        self.connection = connection
        self.postgres = postgres

    def execute(self, sql, params=()):
        if self.postgres:
            sql = sql.replace("?", "%s")
        return self.connection.execute(sql, params)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type:
                self.connection.rollback()
            else:
                self.connection.commit()
        finally:
            self.connection.close()


def db_connect():
    if MONGODB_URI:
        return MongoDatabaseConnection()
    if DATABASE_URL:
        import psycopg
        database_url = DATABASE_URL
        if database_url.startswith("postgres://"):
            database_url = "postgresql://" + database_url[len("postgres://"):]
        raw = psycopg.connect(database_url)
        conn = DatabaseConnection(raw, postgres=True)
    else:
        conn = DatabaseConnection(sqlite3.connect(DB_PATH))

    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS relay_map (source_message_id BIGINT PRIMARY KEY, user_id BIGINT NOT NULL)")
    return conn


def get_pm_log_channel():
    """Read the PM log channel from persistent database settings."""
    with db_connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='pm_log_channel_id'").fetchone()
        if row:
            return int(row[0])
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?)",
            ("pm_log_channel_id", str(PM_LOG_CHANNEL_DEFAULT_ID)),
        )
    return PM_LOG_CHANNEL_DEFAULT_ID


def get_source_channel():
    with db_connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='source_channel_id'").fetchone()
    return int(row[0]) if row else None


# Separate Source -> Dumps settings. Keep source_channel_id reserved for the existing PM relay.
def get_dump_source_channel():
    with db_connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='dump_source_channel_id'").fetchone()
        if not row:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?)",
                ("dump_source_channel_id", str(DEFAULT_DUMP_SOURCE_CHANNEL_ID)),
            )
            return DEFAULT_DUMP_SOURCE_CHANNEL_ID
    return int(row[0])


def set_dump_source_channel(chat_id):
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("dump_source_channel_id", str(chat_id)),
        )


def remove_dump_source_channel():
    with db_connect() as conn:
        conn.execute("DELETE FROM settings WHERE key='dump_source_channel_id'")


def get_dump_channels():
    with db_connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='dump_channel_ids'").fetchone()
        if not row:
            # Seed the seven Nathasha default dump channels on first use.
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?)",
                ("dump_channel_ids", json.dumps(DEFAULT_DUMP_CHANNEL_IDS)),
            )
            return list(DEFAULT_DUMP_CHANNEL_IDS)
    try:
        values = json.loads(row[0])
        return list(dict.fromkeys(int(value) for value in values))
    except (TypeError, ValueError, json.JSONDecodeError):
        log.warning("Invalid dump_channel_ids setting; treating it as empty")
        return []


def save_dump_channels(channel_ids):
    unique_ids = list(dict.fromkeys(int(value) for value in channel_ids))
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("dump_channel_ids", json.dumps(unique_ids)),
        )


def add_dump_channel(chat_id):
    channels = get_dump_channels()
    if chat_id not in channels:
        channels.append(chat_id)
        save_dump_channels(channels)
        return True
    return False


def remove_dump_channel(chat_id):
    channels = get_dump_channels()
    if chat_id not in channels:
        return False
    channels.remove(chat_id)
    save_dump_channels(channels)
    return True


def get_database_channel():
    return MOVIE_DATABASE_CHANNEL_ID


def set_database_channel(chat_id):
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('movie_database_channel_id', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(chat_id),),
        )


def normalize_movie_key(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").casefold())


def movie_name_script_reply(value):
    """Return a language-specific prompt when a movie query uses a non-Latin script."""
    value = value or ""
    if re.search(r"[\u0C80-\u0CFF]", value):
        return (
            "<b>ದಯವಿಟ್ಟು ಮೂವೀ ಹೆಸರನ್ನು ಇಂಗ್ಲಿಷ್‌ನಲ್ಲಿ ಮಾತ್ರ ಟೈಪ್ ಮಾಡಿ ಕಳುಹಿಸಿ.</b>\n\n"
            "<b>Example:</b>\n"
            "<b>RRR (2022)</b>\n"
            "<b>Preamada Oorali (2026)</b>\n"
            "<b>KGF Chapter 2 (2022)</b>"
        )
    for char in value:
        if char.isalpha() and "LATIN" not in unicodedata.name(char, ""):
            return (
                "<b>Please type and send the movie name in English only.</b>\n\n"
                "<b>Example:</b>\n"
                "<b>RRR (2022)</b>\n"
                "<b>Preamada Oorali (2026)</b>\n"
                "<b>KGF Chapter 2 (2022)</b>"
            )
    return None


def extract_ott_info(caption):
    """Read India OTT platform and release date manually supplied in a database post."""
    text = re.sub(r"<[^>]+>", "", caption or "")
    platform = None
    release_date = None
    for line in text.splitlines():
        line = line.strip()
        platform_match = re.match(r"^India\s+OTT\s+Platform\s*:\s*(.+)$", line, re.IGNORECASE)
        date_match = re.match(r"^(?:India\s+OTT\s+(?:Release\s+)?Date|Date)\s*:\s*(.+)$", line, re.IGNORECASE)
        # Also accept compact title lines such as:
        # Lovely Runner (2024) – India OTT Date: 08-09-2025
        # Lovely Runner (2024) Date: 08-09-2025
        if not date_match:
            date_match = re.search(r"(?:[–—-]\s*India\s+OTT\s+|\b)Date\s*:\s*(.+)$", line, re.IGNORECASE)
        if platform_match:
            value = platform_match.group(1).strip()
            if value and value.casefold() not in {"not announced yet", "not available", "n/a"}:
                platform = value
        if date_match:
            value = date_match.group(1).strip()
            if value and value.casefold() not in {"not announced yet", "not available", "n/a", "ಬಂದಿಲ್ಲ"}:
                release_date = value
    return platform, release_date


def apply_saved_ott_info(provider_lines, saved):
    """Prefer provider OTT details; use only the saved MongoDB OTT date as a final fallback."""
    lines = list(provider_lines or [])
    saved = saved or {}

    def is_missing(value):
        return not value or str(value).strip().casefold() in {
            "not announced yet",
            "not available",
            "not available from imdb",
            "n/a",
            "not announced",
            "ಬಂದಿಲ್ಲ",
        }

    current_date = next(
        (line.split(":", 1)[1].strip() for line in lines if line.startswith("First OTT Release Date:")),
        "",
    )
    # Use the database date only when TMDB/IMDb has no OTT release date.
    fallback_date = ""
    if is_missing(current_date) and not is_missing(saved.get("ott_release_date")):
        fallback_date = str(saved["ott_release_date"]).strip()

    output = []
    date_line_added = False
    for line in lines:
        if line.startswith("First OTT Release Date:"):
            if not date_line_added and not fallback_date:
                output.append(line)
            date_line_added = True
        elif line.startswith("📌 ಟೆಲಿಗ್ರಾಂಗೆ ಬರುವ ಸಾಧ್ಯತೆ:"):
            value = fallback_date or (current_date if not is_missing(current_date) else "ಬಂದಿಲ್ಲ")
            output.append("📌 ಟೆಲಿಗ್ರಾಂಗೆ ಬರುವ ಸಾಧ್ಯತೆ: " + value)
        else:
            output.append(line)

    # Add the MongoDB OTT date at the end, without replacing provider platform data.
    if fallback_date:
        output.append("First OTT Release Date: " + fallback_date)
    elif not date_line_added:
        output.append("First OTT Release Date: " + (current_date or "Not Announced Yet"))

    if not any(line.startswith("📌 ಟೆಲಿಗ್ರಾಂಗೆ ಬರುವ ಸಾಧ್ಯತೆ:") for line in output):
        value = fallback_date or (current_date if not is_missing(current_date) else "ಬಂದಿಲ್ಲ")
        output.append("📌 ಟೆಲಿಗ್ರಾಂಗೆ ಬರುವ ಸಾಧ್ಯತೆ: " + value)

    return output

def apply_saved_theatrical_date(release_lines, saved):
    """Use the manually saved RDATE for a missing theatrical date or series first-air date."""
    lines = list(release_lines or [])
    saved_date = (saved or {}).get("theatrical_release_date")
    if not saved_date:
        return lines

    missing_values = {"", "not announced yet", "not available", "n/a", "not announced", "ಬಂದಿಲ್ಲ"}
    date_labels = (
        "India Theatrical Release Date:",
        "🇮🇳 India Theatrical Release Date:",
        "India First Air Date:",
        "🇮🇳 India First Air Date:",
        "Release Date:",
    )
    for index, line in enumerate(lines):
        if line.startswith(date_labels):
            current = line.split(":", 1)[1].strip() if ":" in line else ""
            if current.casefold() in missing_values:
                label = line.split(":", 1)[0]
                lines[index] = label + ": " + saved_date
            return lines

    lines.append("Theatrical Release Date: " + saved_date)
    return lines


def save_suggestion_post(message):
    """Save each non-empty title/year line as a separate suggestion record."""
    caption = (message.caption or message.text or "").strip()
    if not caption:
        return 0

    entries = []
    for raw_line in caption.splitlines():
        line = re.sub(r"<[^>]+>", "", raw_line).strip()
        line = re.sub(r"^[^\w(]+", "", line).strip()
        line = re.sub(r"\s+", " ", line)
        if not line:
            continue

        year_match = re.search(r"\b((?:19|20)\d{2})\b", line)
        if not year_match:
            continue
        year = year_match.group(1)
        title = re.sub(
            r"\s*[-–—:]?\s*\(?\b(?:19|20)\d{2}\)?\s*$",
            "",
            line,
        ).strip(" -–—:()")
        title_base = normalize_movie_key(clean_search_title(title))
        if not title_base:
            continue
        entries.append((title, title_base, year))

    if not entries:
        return 0

    with db_connect() as conn:
        if not hasattr(conn, "suggestions"):
            raise RuntimeError("Suggestion Channel storage requires the configured MongoDB connection.")
        for title, title_base, year in entries:
            conn.suggestions.update_one(
                {"title_base": title_base, "year": year},
                {"$set": {
                    "title": title,
                    "title_base": title_base,
                    "year": year,
                    "channel_id": int(message.chat_id),
                    "message_id": int(message.message_id),
                    "updated_at": datetime.utcnow(),
                }},
                upsert=True,
            )
    return len(entries)


def save_movie_post(message):
    caption = (message.caption or message.text or "").strip()
    if not caption:
        return False
    first_line = next((line.strip() for line in caption.splitlines() if line.strip()), "")
    first_line = re.sub(r"<[^>]+>", "", first_line)
    first_line = re.sub(r"^[^\w(]+", "", first_line).strip()
    # Keep the movie title clean when OTT date is appended to the same line.
    first_line = re.sub(
        r"\s*[–—-]\s*India\s+OTT\s+(?:Release\s+)?Date\s*:\s*.+$",
        "",
        first_line,
        flags=re.IGNORECASE,
    ).strip()
    title = first_line
    title_base = normalize_movie_key(clean_search_title(title))
    if not title_base:
        return False
    year_match = re.search(r"\b((?:19|20)\d{2})\b", title)
    year = year_match.group(1) if year_match else ""
    photo_file_id = message.photo[-1].file_id if message.photo else None
    ott_platform, ott_release_date = extract_ott_info(caption)
    record = {
        "title": title,
        "title_base": title_base,
        "year": year,
        "caption": caption,
        "ott_platform": ott_platform,
        "ott_release_date": ott_release_date,
        "photo_file_id": photo_file_id,
        "channel_id": int(message.chat_id),
        "message_id": int(message.message_id),
        "updated_at": datetime.utcnow(),
    }
    with db_connect() as conn:
        if not hasattr(conn, "movies"):
            raise RuntimeError("Movie Channel storage requires the configured MongoDB connection.")
        conn.movies.update_one(
            {"title_base": title_base, "year": year},
            {"$set": record},
            upsert=True,
        )
    return True


def update_saved_ott_date(message):
    """Update OTT Date or theatrical RDATE from a Delete Channel message."""
    caption = (message.caption or message.text or "").strip()
    if not caption:
        return False

    first_line = next((line.strip() for line in caption.splitlines() if line.strip()), "")
    first_line = re.sub(r"<[^>]+>", "", first_line)
    first_line = re.sub(r"^[^\w(]+", "", first_line).strip()

    rdate_match = re.search(r"\bRDATE\s*:\s*(.+)$", first_line, re.IGNORECASE)
    ott_date_match = re.search(r"\bDate\s*:\s*(.+)$", first_line, re.IGNORECASE) if not rdate_match else None
    if rdate_match:
        field_name = "theatrical_release_date"
        release_date = rdate_match.group(1).strip()
    elif ott_date_match:
        field_name = "ott_release_date"
        release_date = ott_date_match.group(1).strip()
    else:
        return False

    title = first_line[:rdate_match.start() if rdate_match else ott_date_match.start()].strip()
    title = re.sub(r"[–—-]\s*$", "", title).strip()
    year_match = re.search(r"\b((?:19|20)\d{2})\b", title)
    if not year_match:
        return False

    title_base = normalize_movie_key(clean_search_title(title))
    if not title_base or not release_date:
        return False

    year = year_match.group(1)
    with db_connect() as conn:
        if not hasattr(conn, "movies"):
            raise RuntimeError("Date updates require the configured MongoDB connection.")
        result = conn.movies.update_one(
            {"title_base": title_base, "year": year},
            {"$set": {field_name: release_date, "updated_at": datetime.utcnow()}},
        )
    return result.matched_count > 0



def delete_saved_movie_record(message):
    """Delete matching movie and suggestion-name records from MongoDB."""
    caption = (message.caption or message.text or "").strip()
    if not caption:
        return False

    first_line = next((line.strip() for line in caption.splitlines() if line.strip()), "")
    first_line = re.sub(r"<[^>]+>", "", first_line).strip()
    first_line = re.sub(r"^[^\w(]+", "", first_line).strip()

    with db_connect() as conn:
        if not hasattr(conn, "movies"):
            raise RuntimeError("Movie deletion requires the configured MongoDB connection.")

        def delete_by_title_year(title_base, year):
            # First delete by the indexed key, then compare normalized stored titles
            # as a fallback for older records saved with a different title format.
            total_deleted = 0
            collections = [conn.movies]
            if hasattr(conn, "title_index"):
                collections.append(conn.title_index)
            if hasattr(conn, "suggestions"):
                collections.append(conn.suggestions)

            for collection in collections:
                result = collection.delete_many({"title_base": title_base, "year": year})
                total_deleted += result.deleted_count

                # Legacy/variant records may have a missing or differently normalized key.
                for saved in collection.find({}):
                    saved_year = str(saved.get("year") or "")
                    saved_title = saved.get("title") or saved.get("name") or saved.get("title_base") or ""
                    saved_key = normalize_movie_key(clean_search_title(str(saved_title)))
                    if saved_year == str(year) and saved_key == title_base:
                        result = collection.delete_one({"_id": saved["_id"]})
                        total_deleted += result.deleted_count

            log.info(
                "Delete title/year result: title_key=%s year=%s deleted=%s",
                title_base, year, total_deleted,
            )
            return total_deleted > 0

        # Forwarded posts can be deleted by their exact original channel/message IDs.
        origin = getattr(message, "forward_origin", None)
        origin_chat = getattr(origin, "chat", None)
        origin_chat_id = getattr(origin_chat, "id", None)
        origin_message_id = getattr(origin, "message_id", None)
        if origin_chat_id == MOVIE_DATABASE_CHANNEL_ID and origin_message_id:
            saved = conn.movies.find_one({
                "channel_id": int(origin_chat_id),
                "message_id": int(origin_message_id),
            })
            if saved:
                title_base = saved.get("title_base", "")
                year = saved.get("year", "")
                conn.movies.delete_one({"_id": saved["_id"]})
                if title_base and year:
                    if hasattr(conn, "title_index"):
                        conn.title_index.delete_many({"title_base": title_base, "year": year})
                    if hasattr(conn, "suggestions"):
                        conn.suggestions.delete_many({"title_base": title_base, "year": year})
                return True

        # A copied title/year line deletes it from all three MongoDB title collections.
        explicit = re.match(r"^DELETE\s*:\s*(.+)$", first_line, re.IGNORECASE)
        title = explicit.group(1).strip() if explicit else first_line
        if re.search(r"\b(?:RDATE|Date)\s*:", title, re.IGNORECASE):
            return False

        year_match = re.search(r"\b((?:19|20)\d{2})\b", title)
        if not year_match:
            return False
        title_base = normalize_movie_key(clean_search_title(title))
        year = year_match.group(1)
        if not title_base:
            return False

        return delete_by_title_year(title_base, year)

def find_saved_movie(query):
    query_title = clean_search_title(query)
    title_base = normalize_movie_key(query_title)
    if not title_base:
        return None
    year_match = re.search(r"\b((?:19|20)\d{2})\b", query)
    year = year_match.group(1) if year_match else ""
    with db_connect() as conn:
        if not hasattr(conn, "movies"):
            return None
        if year:
            found = conn.movies.find_one({"title_base": title_base, "year": year})
            if found:
                return found
        return conn.movies.find_one(
            {"title_base": title_base},
            sort=[("updated_at", -1)],
        )


def is_ai_enabled():
    """AI switch is stored in the existing persistent settings database."""
    with db_connect() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key=?",
            ("ai_enabled",),
        ).fetchone()
    return bool(row and str(row[0]).strip().lower() in {"1", "true", "yes", "on"})


def set_ai_enabled(enabled):
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("ai_enabled", "true" if enabled else "false"),
        )


def set_source_channel(chat_id):
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('source_channel_id', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(chat_id),),
        )


def remove_source_channel():
    with db_connect() as conn:
        conn.execute("DELETE FROM settings WHERE key='source_channel_id'")


def save_relay_mapping(source_message_id, user_id):
    with db_connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO relay_map(source_message_id, user_id) VALUES(?, ?)",
            (source_message_id, user_id),
        )


def get_relay_user(source_message_id):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT user_id FROM relay_map WHERE source_message_id=?",
            (source_message_id,),
        ).fetchone()
    return int(row[0]) if row else None


def source_settings_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Set Source" if not get_source_channel() else "🔄 Change Source", callback_data="fs:set")],
        [InlineKeyboardButton("🗑 Remove Source", callback_data="fs:remove")],
    ])


def start_keyboard(is_owner=False):
    rows = [
        [
            InlineKeyboardButton("🎬 Free Plan", callback_data="plan:free"),
            InlineKeyboardButton("⭐ Premium Plan", callback_data="plan:premium", style="primary"),
        ],
        [
            InlineKeyboardButton("👑 VIP Plan", callback_data="plan:vip", style="success"),
            InlineKeyboardButton("📢 UPDATES", url="https://t.me/SKR_updates", style="danger"),
        ],
    ]
    if is_owner:
        rows.append([InlineKeyboardButton("⚙️ Source & Dumps Settings", callback_data="sd:open")])
    return InlineKeyboardMarkup(rows)


def plan_keyboard(plan):
    rows = []
    if plan in {"premium", "vip"}:
        rows.append([InlineKeyboardButton("💳 Payment QR", callback_data=f"plan:qr:{plan}", style="primary")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="plan:home", style="danger")])
    return InlineKeyboardMarkup(rows)


def source_dump_settings_keyboard():
    source_id = get_dump_source_channel()
    dumps = get_dump_channels()
    rows = [
        [InlineKeyboardButton(
            "➕ Set Source Channel" if not source_id else "🔄 Change Source Channel",
            callback_data="sd:set_source",
        )],
        [InlineKeyboardButton("➕ Add Dump Channel", callback_data="sd:add_dump")],
    ]
    if source_id:
        rows.append([InlineKeyboardButton("🗑 Remove Source Channel", callback_data="sd:remove_source")])
    if dumps:
        rows.append([InlineKeyboardButton(f"📋 View / Remove Dumps ({len(dumps)})", callback_data="sd:list_dumps")])
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="sd:open")])
    return InlineKeyboardMarkup(rows)


def dump_channels_keyboard():
    rows = [
        [InlineKeyboardButton(f"🗑 Remove {channel_id}", callback_data=f"sd:remove_dump:{channel_id}")]
        for channel_id in get_dump_channels()
    ]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="sd:open")])
    return InlineKeyboardMarkup(rows)


def auto_delete_delay(chat_type):
    return 600 if chat_type == "private" else 60


AUTO_DELETE_TASKS = set()


async def delete_later(bot, chat_id, message_id, delay):
    try:
        await asyncio.sleep(delay)
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except asyncio.CancelledError:
        # Expected during a Render restart or graceful application shutdown.
        raise
    except Exception as exc:
        log.info("Auto-delete skipped (%s)", type(exc).__name__)


def schedule_auto_delete(message, bot):
    delay = auto_delete_delay(message.chat.type)
    task = asyncio.create_task(delete_later(bot, message.chat_id, message.message_id, delay))
    AUTO_DELETE_TASKS.add(task)
    task.add_done_callback(AUTO_DELETE_TASKS.discard)
    return task


async def reply_text_auto(message, *args, **kwargs):
    sent = await message.reply_text(*args, **kwargs)
    schedule_auto_delete(sent, message.get_bot())
    return sent


async def reply_photo_auto(message, *args, **kwargs):
    sent = await message.reply_photo(*args, **kwargs)
    schedule_auto_delete(sent, message.get_bot())
    return sent


async def get_http_client():
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=5.0),
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
        )
    return _HTTP_CLIENT


async def close_http_client(app):
    global _HTTP_CLIENT

    # Cancel and await scheduled auto-delete jobs to avoid pending-task warnings.
    pending_auto_deletes = list(AUTO_DELETE_TASKS)
    for task in pending_auto_deletes:
        task.cancel()
    if pending_auto_deletes:
        await asyncio.gather(*pending_auto_deletes, return_exceptions=True)
    AUTO_DELETE_TASKS.clear()

    # Stop the optional Render health server cleanly before the event loop exits.
    health_server = app.bot_data.pop("health_server", None)
    if health_server is not None:
        health_server.close()
        await health_server.wait_closed()

    health_task = app.bot_data.pop("health_server_task", None)
    if health_task is not None and not health_task.done():
        health_task.cancel()
        try:
            await health_task
        except asyncio.CancelledError:
            pass

    if _HTTP_CLIENT is not None and not _HTTP_CLIENT.is_closed:
        await _HTTP_CLIENT.aclose()
    _HTTP_CLIENT = None


async def cached_api_json(cache_key, request_factory):
    now = time.monotonic()
    cached = _API_CACHE.get(cache_key)
    if cached and now - cached[0] < _API_CACHE_TTL:
        return cached[1]
    response = await request_factory()
    data = response.json()
    _API_CACHE[cache_key] = (now, data)
    if len(_API_CACHE) > 500:
        cutoff = now - _API_CACHE_TTL
        for key in [key for key, value in _API_CACHE.items() if value[0] < cutoff]:
            _API_CACHE.pop(key, None)
    return data


async def tmdb_get(path, params=None):
    query = dict(params or {})
    query.setdefault("language", LANGUAGE)
    headers = {"Authorization": f"Bearer {TMDB_BEARER_TOKEN}", "accept": "application/json"}
    cache_key = ("tmdb", path, tuple(sorted((str(k), str(v)) for k, v in query.items())))
    async def request():
        client = await get_http_client()
        response = await client.get(TMDB_BASE + path, params=query, headers=headers)
        response.raise_for_status()
        return response
    return await cached_api_json(cache_key, request)


async def omdb_get(params):
    if not OMDB_API_KEY:
        return None
    query = {"apikey": OMDB_API_KEY, **params}
    cache_key = ("omdb", tuple(sorted((str(k), str(v)) for k, v in query.items())))
    async def request():
        client = await get_http_client()
        response = await client.get(OMDB_BASE, params=query)
        response.raise_for_status()
        return response
    data = await cached_api_json(cache_key, request)
    if data.get("Response") != "True":
        return None
    return data


async def find_external_suggestion_titles(query):
    """Search OMDb for additional movie/TV title suggestions. Web search is reserved for OTT research."""
    search_title = clean_search_title(query)
    results = []

    # OMDb is IMDb-linked and requires the optional OMDB_API_KEY.
    try:
        data = await omdb_get({"s": search_title, "page": 1})
        for item in (data or {}).get("Search", []):
            kind = (item.get("Type") or "").lower()
            if kind not in {"movie", "series"}:
                continue
            year_match = re.search(r"\b((?:19|20)\\d{2})\\b", item.get("Year") or "")
            results.append({
                "title": (item.get("Title") or "").strip(),
                "year": year_match.group(1) if year_match else "",
                "source": "omdb",
            })
    except Exception as exc:
        log.warning("OMDb suggestion search unavailable (%s)", type(exc).__name__)



    return results


def save_indexed_suggestion_titles(records):
    """Persist only title/year suggestion records in a separate MongoDB collection."""
    if not records:
        return
    with db_connect() as conn:
        if not hasattr(conn, "title_index"):
            return
        for item in records:
            title = (item.get("title") or "").strip()
            if not title:
                continue
            year = str(item.get("year") or "")
            title_base = normalize_movie_key(clean_search_title(title))
            if not title_base:
                continue
            conn.title_index.update_one(
                {"title_base": title_base, "year": year},
                {"$set": {
                    "title": title,
                    "title_base": title_base,
                    "year": year,
                    "source": item.get("source") or "internet",
                    "updated_at": datetime.utcnow(),
                }},
                upsert=True,
            )


async def find_imdb_details(query):
    """Use OMDb's IMDb-linked catalogue only when TMDB has no exact title match."""
    search_title = clean_search_title(query)
    requested_year = re.search(r"\b((?:19|20)\d{2})\b", query)
    params = {"s": search_title, "page": 1}
    results = await omdb_get(params)
    if not results:
        return None
    normalized_query = re.sub(r"[^a-z0-9]+", "", search_title.casefold())
    candidates = []
    for item in results.get("Search", []):
        title = item.get("Title") or ""
        normalized_title = re.sub(r"[^a-z0-9]+", "", title.casefold())
        if normalized_title == normalized_query and item.get("imdbID"):
            year = (item.get("Year") or "")[:4]
            year_score = 1 if requested_year and year == requested_year.group(1) else 0
            candidates.append((year_score, item))
    if not candidates:
        return None
    candidates.sort(key=lambda row: row[0], reverse=True)
    full = await omdb_get({"i": candidates[0][1]["imdbID"], "plot": "full"})
    if not full:
        return None
    poster = full.get("Poster")
    if poster == "N/A":
        poster = None
    return {
        "title": full.get("Title") or candidates[0][1].get("Title") or search_title,
        "year": (full.get("Year") or "N/A")[:4],
        "date": full.get("Released") or "Not announced",
        "poster": poster,
        "poster_url": poster,
        "overview": full.get("Plot") if full.get("Plot") != "N/A" else "Synopsis not available.",
        "rating": (full.get("imdbRating") + "/10") if full.get("imdbRating") not in (None, "N/A") else "N/A",
        "rating_label": "IMDb Rating",
        "genres": full.get("Genre") if full.get("Genre") != "N/A" else "N/A",
        "cast": full.get("Actors") if full.get("Actors") != "N/A" else "N/A",
        "languages": full.get("Language") if full.get("Language") != "N/A" else "Not Available",
        "imdb_id": full.get("imdbID"),
        "kind": "Web Series" if full.get("Type") == "series" else "Movie",
    }


def movie_link(title):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", title.strip()).strip("-") or "movie"
    return f"https://t.me/{MOVIE_BOT}?start=" + ("getfile-" + slug)[:64].strip("-")


def title_similarity(query, title):
    """Compare titles while ignoring punctuation, spaces and common subtitles."""
    clean_query = re.sub(r"[^a-z0-9]+", "", query.casefold())
    clean_title = re.sub(r"[^a-z0-9]+", "", title.casefold())
    if not clean_query or not clean_title:
        return 0.0
    if clean_query == clean_title or clean_title.startswith(clean_query):
        return 1.0
    if clean_query in clean_title:
        return 0.95
    return SequenceMatcher(None, clean_query, clean_title).ratio()


def clean_search_title(query):
    """Remove a trailing release year such as (2026) before title matching."""
    return re.sub(r"\s*\(?\b(?:19|20)\d{2}\)?\s*$", "", query).strip()


async def find_title(query):
    """Search movies and TV shows; treat a year in brackets as a hint, not part of the title."""
    search_title = clean_search_title(query)
    year_match = re.search(r"\b((?:19|20)\d{2})\b", query)
    requested_year = year_match.group(1) if year_match else None
    found = []
    async def search_kind(kind, endpoint):
        data = await tmdb_get(endpoint, {"query": search_title, "include_adult": "false", "page": 1})
        results = []
        for item in data.get("results", [])[:20]:
            name = item.get("title") if kind == "movie" else item.get("name")
            if not name:
                continue
            ratio = title_similarity(search_title, name)
            date = item.get("release_date") if kind == "movie" else item.get("first_air_date")
            year_match_score = 1 if requested_year and date and date[:4] == requested_year else 0
            results.append((ratio, year_match_score, kind, item))
        return results

    movie_results, tv_results = await asyncio.gather(
        search_kind("movie", "/search/movie"),
        search_kind("tv", "/search/tv"),
    )
    found.extend(movie_results)
    found.extend(tv_results)
    if not found:
        return None
    found.sort(key=lambda row: (row[0], row[1], float(row[3].get("popularity") or 0)), reverse=True)
    return found[0][2], found[0][3], found[0][0]


def movie_search_queries(query):
    """Remove language labels and conversational filler before searching the title."""
    original = clean_search_title(query)
    cleaned = original.casefold()

    # These words describe language/type or are request filler, not part of the title.
    removable_phrases = (
        "send me", "send madi", "send maadi", "kalsi", "kalisi",
        "kalsi kodi", "please send", "show me", "find me",
        "kannada", "malayalam", "hindi", "telugu", "tamil", "english",
        "marathi", "bengali", "punjabi", "gujarati", "urdu",
        "movie", "movies", "film", "films", "cinema", "web series", "series",
        "dub", "dubbed", "dubbing", "dual audio", "multi audio", "original audio",
    )
    for phrase in sorted(removable_phrases, key=len, reverse=True):
        cleaned = re.sub(
            rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])",
            " ",
            cleaned,
            flags=re.IGNORECASE,
        )

    core = re.sub(r"\s+", " ", cleaned).strip(" -_.,:;")

    # Common title spelling corrections; keep the user's original query as a fallback.
    corrected = re.sub(r"\boddessy\b", "odyssey", core, flags=re.IGNORECASE)
    corrected = re.sub(r"\boddesy\b", "odyssey", corrected, flags=re.IGNORECASE)

    queries = []
    def add_query(value):
        value = re.sub(r"\s+", " ", value).strip()
        key = normalize_movie_key(value)
        if value and key and key not in {normalize_movie_key(item) for item in queries}:
            queries.append(value)

    add_query(corrected)
    add_query(core)
    add_query(original)

    # Generate a small number of typo-tolerant variants for longer title words.
    # TMDb searches these variants; title_similarity then ranks the real title.
    words = corrected.split()
    for index, word in sorted(
        enumerate(words), key=lambda pair: len(pair[1]), reverse=True
    ):
        if len(word) < 6:
            continue
        for position in range(1, len(word) - 1):
            variant = word[:position] + word[position + 1:]
            if variant != word:
                changed = list(words)
                changed[index] = variant
                add_query(" ".join(changed))
                if len(queries) >= 7:
                    return queries
        # Adjacent transposition variants catch common typing slips.
        for position in range(1, len(word) - 1):
            if word[position] == word[position + 1]:
                continue
            variant = (
                word[:position] + word[position + 1] + word[position]
                + word[position + 2:]
            )
            changed = list(words)
            changed[index] = variant
            add_query(" ".join(changed))
            if len(queries) >= 7:
                return queries
    return queries or [original]


async def find_matching_titles(query):
    """Combine TMDb, indexed local titles and OMDb suggestions with a short cache."""
    cache_key = normalize_movie_key(query)
    cached = _SUGGESTION_CACHE.get(cache_key)
    now = time.monotonic()
    if cached and now - cached[0] < _SUGGESTION_CACHE_TTL:
        return list(cached[1])

    matches = {}
    search_queries = movie_search_queries(query)
    search_title = search_queries[0]
    requested_year_match = re.search(r"\b((?:19|20)\d{2})\b", query)
    requested_year = requested_year_match.group(1) if requested_year_match else None
    requested_key = normalize_movie_key(search_title)

    blocked_phrases = (
        "wikipedia", "rotten tomatoes", "the movie database", "tmdb", "imdb",
        "tv guide", "where to watch", "watch and stream", "full movie",
        "blockbuster", "official trailer", "film series", "movie series",
        "review", "explained", "cast:", "streaming", "prime video",
        "amazon prime", "netflix", "hotstar", "jiohotstar", "zee5",
        "sony liv", "download", "watch online", "ott platform", "trailer",
    )

    def clean_candidate(value):
        name = re.sub(r"\s+", " ", str(value or "")).strip()
        name = re.sub(
            r"\s*(?:[-|–—:]\s*)?(?:where to watch(?: and stream)?|watch and stream|"
            r"streaming guide|movie review|official trailer|full movie).*$",
            "", name, flags=re.IGNORECASE,
        ).strip(" \t-–—|:")
        return name

    def valid_title(value):
        name = clean_candidate(value)
        lowered = name.casefold()
        if not name or len(name) > 85 or any(term in lowered for term in blocked_phrases):
            return False
        if any(ch in name for ch in ("|", "\n", "\r", "http://", "https://")):
            return False
        if len(name.split()) > 9 or re.search(
            r"\b(is an|are the|movie review|release date|where to watch)\b", lowered
        ):
            return False
        return True

    def add_match(name, year="", popularity=0.0, source_rank=0, force_exact=False):
        name = clean_candidate(name)
        if not valid_title(name):
            return
        key = normalize_movie_key(name)
        if not key:
            return
        ratio = title_similarity(search_title, name)
        exact_score = 1 if requested_key == key else 0
        if ratio < 0.42 and not force_exact:
            return
        year = str(year or "")
        year_number = int(year) if re.fullmatch(r"\d{4}", year) else 0
        year_score = 1 if requested_year and year == requested_year else 0
        display = f"{name} ({year})" if year else name
        candidate = (exact_score, year_number, source_rank, ratio, year_score, float(popularity or 0), display)
        old = matches.get(key)
        if old is None or candidate[:6] > old[:6]:
            matches[key] = candidate

    # 1) TMDb first: search both movies and TV series.
    if TMDB_BEARER_TOKEN:
        for kind, endpoint in (("movie", "/search/movie"), ("tv", "/search/tv")):
            for search_query in search_queries:
                try:
                    data = await tmdb_get(endpoint, {
                        "query": search_query, "include_adult": "false", "page": 1,
                    })
                    for item in data.get("results", [])[:20]:
                        name = item.get("title") if kind == "movie" else item.get("name")
                        date = item.get("release_date") if kind == "movie" else item.get("first_air_date")
                        add_match(name, date[:4] if date else "", item.get("popularity") or 0, source_rank=3)
                except Exception as exc:
                    log.warning("TMDb suggestion search unavailable for %s (%s)", kind, type(exc).__name__)

    # 2) MongoDB records: use the indexed title prefix and cap each collection.
    # The previous unfiltered find({}) walked every saved title on every query.
    try:
        with db_connect() as conn:
            prefix = re.escape(requested_key[:2]) if len(requested_key) >= 2 else ""
            local_filter = {"title_base": {"$regex": "^" + prefix}} if prefix else {}
            collections = []
            if hasattr(conn, "movies"):
                collections.append((conn.movies, {"title": 1, "title_base": 1, "year": 1, "caption": 1}))
            if hasattr(conn, "suggestions"):
                collections.append((conn.suggestions, {"title": 1, "year": 1}))
            if hasattr(conn, "title_index"):
                collections.append((conn.title_index, {"title": 1, "year": 1, "source": 1}))

            for collection, projection in collections:
                cursor = collection.find(local_filter, projection).sort("updated_at", -1).limit(250)
                for item in cursor:
                    if item.get("source") and str(item.get("source")).lower() in {"wikidata", "tavily", "internet"}:
                        continue
                    saved_title = (item.get("title") or "").strip()
                    if not saved_title and item.get("caption"):
                        saved_title = next(
                            (line.strip() for line in str(item["caption"]).splitlines() if line.strip()), ""
                        )
                        saved_title = re.sub(r"<[^>]+>", "", saved_title).strip()
                    saved_year = str(item.get("year") or "")
                    if not saved_year:
                        year_match = re.search(r"\b((?:19|20)\d{2})\b", saved_title)
                        saved_year = year_match.group(1) if year_match else ""
                    saved_key = str(item.get("title_base") or normalize_movie_key(clean_search_title(saved_title)))
                    add_match(
                        clean_search_title(saved_title), saved_year, source_rank=2,
                        force_exact=bool(requested_key and saved_key == requested_key),
                    )
    except Exception as exc:
        log.warning("MongoDB title suggestions unavailable (%s)", type(exc).__name__)

    # 3) OMDb last: merge its results with the TMDb and MongoDB results.
    try:
        external_titles = await find_external_suggestion_titles(search_title)
        for item in external_titles:
            add_match(item.get("title"), item.get("year"), source_rank=1)
        save_indexed_suggestion_titles(external_titles)
    except Exception as exc:
        log.warning("OMDb suggestion search unavailable (%s)", type(exc).__name__)

    ordered = sorted(
        matches.values(),
        key=lambda row: (row[0], row[1], row[2], row[3], row[4], row[5]),
        reverse=True,
    )
    result = [row[6] for row in ordered[:10]]
    _SUGGESTION_CACHE[cache_key] = (time.monotonic(), result)
    if len(_SUGGESTION_CACHE) > 500:
        cutoff = time.monotonic() - _SUGGESTION_CACHE_TTL
        for key, value in list(_SUGGESTION_CACHE.items()):
            if value[0] < cutoff:
                _SUGGESTION_CACHE.pop(key, None)
    return list(result)


async def title_details(kind, item):
    item_id = item["id"]
    append = "credits,external_ids"
    details = await tmdb_get(f"/{kind}/{item_id}", {"append_to_response": append})
    title = details.get("title") if kind == "movie" else details.get("name")
    title = title or (item.get("title") if kind == "movie" else item.get("name")) or "Unknown"
    date = details.get("release_date") if kind == "movie" else details.get("first_air_date")
    year = date[:4] if date else "N/A"
    overview = details.get("overview") or "Synopsis not available."
    rating = details.get("vote_average")
    genres = ", ".join(g.get("name", "") for g in details.get("genres", []) if g.get("name")) or "N/A"
    cast = ", ".join(p.get("name", "") for p in details.get("credits", {}).get("cast", [])[:5] if p.get("name")) or "N/A"
    imdb_id = details.get("imdb_id") or details.get("external_ids", {}).get("imdb_id")
    return {
        "title": title, "year": year, "date": date or "Not announced",
        "poster": details.get("poster_path") or item.get("poster_path"),
        "overview": overview, "rating": f"{float(rating):.1f}/10" if rating is not None else "N/A",
        "genres": genres, "cast": cast,
        "languages": ", ".join(lang.get("english_name") or lang.get("name", "") for lang in details.get("spoken_languages", []) if lang.get("english_name") or lang.get("name")) or "Not Available",
        "imdb_id": imdb_id,
        "kind": "Movie" if kind == "movie" else "Web Series",
    }


async def release_and_ott(kind, item_id):
    """Return India theatrical/first-air date, India platforms, and earliest worldwide digital release."""
    release_lines, provider_lines = [], []
    first_ott_date = "Not Announced Yet"
    if kind == "movie":
        try:
            data = await tmdb_get(f"/movie/{item_id}/release_dates")
            all_digital_dates = []
            for country in data.get("results", []):
                for entry in country.get("release_dates", []):
                    value = entry.get("release_date", "")
                    if entry.get("type") == 4 and value:
                        try:
                            parsed = datetime.strptime(value[:10], "%Y-%m-%d")
                            all_digital_dates.append(parsed)
                        except ValueError:
                            continue
            if all_digital_dates:
                first_ott_date = min(all_digital_dates).strftime("%Y-%m-%d")

            india = next((row for row in data.get("results", []) if row.get("iso_3166_1") == "IN"), {})
            theatrical = sorted({
                x.get("release_date", "")[:10]
                for x in india.get("release_dates", [])
                if x.get("type") == 3 and x.get("release_date")
            })
            release_lines.append(
                "India Theatrical Release Date: " +
                (format_tmdb_date(theatrical[0]) if theatrical else "Not Announced Yet")
            )
        except Exception as exc:
            log.warning("Release-date lookup unavailable (%s)", type(exc).__name__)
            release_lines.append("🇮🇳 India Theatrical Release Date: Not Announced Yet")
    else:
        # Content ratings do not provide the TV first-air date; avoid an extra API call.
        release_lines.append("🇮🇳 India First Air Date: Not Announced Yet")

    try:
        data = await tmdb_get(f"/{kind}/{item_id}/watch/providers")
        india = (data.get("results") or {}).get("IN") or {}
        names = []
        for group in ("flatrate", "free", "ads"):
            for entry in india.get(group, []):
                name = entry.get("provider_name")
                if name and name not in names:
                    names.append(name)
        provider_lines.append("India OTT Platform: " + (", ".join(names) if names else "Not Announced Yet"))
    except Exception as exc:
        log.warning("India OTT platform lookup unavailable (%s)", type(exc).__name__)
        provider_lines.append("India OTT Platform: Not Announced Yet")

    display_ott_date = format_tmdb_date(first_ott_date) if first_ott_date != "Not Announced Yet" else "ಬಂದಿಲ್ಲ"
    provider_lines.append("📌 ಟೆಲಿಗ್ರಾಂಗೆ ಬರುವ ಸಾಧ್ಯತೆ: " + display_ott_date)
    provider_lines.append("First OTT Release Date: " + (
        format_tmdb_date(first_ott_date) if first_ott_date != "Not Announced Yet" else "Not Announced Yet"
    ))
    return release_lines, provider_lines


async def find_tavily_worldwide_ott_date(title, year=""):
    """Research the earliest worldwide OTT/digital release date only."""
    if not TAVILY_API_KEY:
        return None
    query = f'"{title}" {year} first worldwide OTT streaming digital release date'.strip()
    payload = {
        "api_key": TAVILY_API_KEY,
        "query": query,
        "topic": "general",
        "search_depth": "advanced",
        "max_results": 8,
        "include_answer": True,
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post("https://api.tavily.com/search", json=payload)
            response.raise_for_status()
            data = response.json()
    except Exception as exc:
        log.warning("Tavily worldwide OTT date research unavailable (%s)", type(exc).__name__)
        return None

    texts = []
    if data.get("answer"):
        texts.append(str(data["answer"]))
    for result in data.get("results", []):
        content = result.get("content") or ""
        title_text = result.get("title") or ""
        if content:
            texts.append(str(title_text) + ". " + str(content))

    date_patterns = (
        r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b",
        r"\b(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\b",
        r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})\b",
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
    )
    month_map = {name.lower(): index for index, name in enumerate(
        ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"), 1
    )}
    candidates = []
    for text in texts:
        for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
            lowered = sentence.casefold()
            if not any(term in lowered for term in ("ott", "stream", "digital", "premiere", "available on", "released on")):
                continue
            if any(term in lowered for term in ("theatrical release", "in theatres", "in theaters", "cinema release", "world premiere at")):
                continue
            for pattern in date_patterns:
                match = re.search(pattern, sentence, re.IGNORECASE)
                if not match:
                    continue
                try:
                    if pattern == date_patterns[0]:
                        date_value = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
                    elif pattern == date_patterns[1]:
                        day, month, year_value = match.groups()
                        date_value = datetime(int(year_value), int(month), int(day))
                    elif pattern == date_patterns[2]:
                        day, month_name, year_value = match.groups()
                        date_value = datetime(int(year_value), month_map[month_name.lower()], int(day))
                    else:
                        month_name, day, year_value = match.groups()
                        date_value = datetime(int(year_value), month_map[month_name.lower()], int(day))
                    if year and date_value.year < int(year):
                        continue
                    candidates.append(date_value)
                except (ValueError, TypeError):
                    continue
    return min(candidates).strftime("%d-%m-%Y") if candidates else None

async def apply_tavily_ott_date(details, provider_lines):
    """Fill only the worldwide first OTT release date when TMDb has no date."""
    current = next(
        (line.split(":", 1)[1].strip() for line in (provider_lines or [])
         if line.startswith("First OTT Release Date:")),
        "Not Announced Yet",
    )
    missing = {"", "not announced yet", "not available", "n/a", "ಬಂದಿಲ್ಲ"}
    if current.casefold() not in missing:
        return provider_lines
    try:
        # Tavily is supplementary OTT research; cap its wait so it cannot hold up movie delivery.
        found = await asyncio.wait_for(
            find_tavily_worldwide_ott_date(details.get("title", ""), details.get("year", "")),
            timeout=1.5,
        )
    except asyncio.TimeoutError:
        log.info("Tavily OTT lookup timed out; sending the available TMDb details")
        found = None
    if not found:
        return provider_lines
    updated = []
    for line in provider_lines or []:
        if line.startswith("First OTT Release Date:"):
            updated.append("First OTT Release Date: " + found)
        elif line.startswith("📌 ಟೆಲಿಗ್ರಾಂಗೆ ಬರುವ ಸಾಧ್ಯತೆ:"):
            updated.append("📌 ಟೆಲಿಗ್ರಾಂಗೆ ಬರುವ ಸಾಧ್ಯತೆ: " + found)
        else:
            updated.append(line)
    return updated

def format_suggestion_title(name):
    """Show a trailing release year without parentheses, preserving title punctuation."""
    match = re.search(r"\s*\(((?:19|20)\d{2})\)$", name)
    if match:
        return name[:match.start()] + " " + match.group(1)
    return name


async def show_title_suggestions(message, query, matches=None):
    if matches is None:
        matches = await find_matching_titles(query)
    if not matches:
        return False
    suggestions = "\n".join(
        f"{index}. <code>{html.escape(format_suggestion_title(name))}</code>"
        for index, name in enumerate(matches, start=1)
    )
    await reply_text_auto(
        message,
        "<b>ನೀವು ಹುಡುಕುತ್ತಿರುವ Movie / Web Series ಇದರಲ್ಲಿ ಇರಬಹುದೇ?\n"
        "ಹೊಂದಾಣಿಕೆಯ ಹೆಸರುಗಳು:</b>\n"
        f"{suggestions}\n\n"
        "ಇದರಲ್ಲಿ ಇದ್ದರೆ, ಹೆಸರಿನ ಮೇಲೆ ಕ್ಲಿಕ್ ಮಾಡಿ Copy ಮಾಡಿ ಕಳುಹಿಸಿ.",
        parse_mode="HTML",
        reply_to_message_id=message.message_id,
    )
    return True
async def show_movie(message, query, group_check=False, confirmed=False):
    if group_check:
        await show_title_suggestions(message, query)
        return

    # User-managed Telegram Movie Database is checked before online APIs.
    try:
        saved = await asyncio.to_thread(find_saved_movie, query)
        if saved:
            bot = message.get_bot()
            # Re-send the saved poster and make every user-provided caption line bold.
            bold_caption = "<b>" + html.escape(saved.get("caption") or saved.get("title") or "") + "</b>"
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("⬇️ Download", url=movie_link(clean_search_title(saved.get("title") or query)))
            ]])
            photo_id = saved.get("photo_file_id")
            if photo_id:
                if len(bold_caption) <= 1024:
                    sent = await bot.send_photo(
                        chat_id=message.chat_id,
                        photo=photo_id,
                        caption=bold_caption,
                        parse_mode="HTML",
                        reply_markup=keyboard,
                    )
                    schedule_auto_delete(sent, bot)
                else:
                    sent = await bot.send_photo(
                        chat_id=message.chat_id,
                        photo=photo_id,
                        reply_markup=keyboard,
                    )
                    schedule_auto_delete(sent, bot)
                    sent_text = await bot.send_message(
                        chat_id=message.chat_id,
                        text=bold_caption[:4000],
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    schedule_auto_delete(sent_text, bot)
            else:
                sent = await bot.send_message(
                    chat_id=message.chat_id,
                    text=bold_caption[:4000],
                    parse_mode="HTML",
                    reply_markup=keyboard,
                    disable_web_page_preview=True,
                )
                schedule_auto_delete(sent, bot)
            return True
    except Exception as exc:
        log.warning("Movie database lookup/copy failed; falling back to APIs (%s)", type(exc).__name__)

    result = None
    try:
        result = await find_title(query)
    except Exception as exc:
        log.warning("TMDB search unavailable; trying IMDb fallback (%s)", type(exc).__name__)

    details = None
    release_lines, provider_lines = [], []
    if result:
        # Accept TMDB only when the title matches exactly (ignoring punctuation/year).
        kind, item, similarity = result
        matched_title = item.get("title") if kind == "movie" else item.get("name")
        clean_query = re.sub(r"[^a-z0-9]+", "", clean_search_title(query).casefold())
        clean_title = re.sub(r"[^a-z0-9]+", "", (matched_title or "").casefold())
        if clean_query and clean_query == clean_title:
            try:
                details, (release_lines, provider_lines) = await asyncio.gather(
                    title_details(kind, item),
                    release_and_ott(kind, item["id"]),
                )
                release_lines = apply_saved_theatrical_date(release_lines, saved)
                provider_lines = await apply_tavily_ott_date(details, provider_lines)
                provider_lines = apply_saved_ott_info(provider_lines, saved)
            except Exception as exc:
                log.warning("TMDB details unavailable; trying IMDb fallback (%s)", type(exc).__name__)
                details = None

    # If TMDB has no exact match (or is unavailable), search IMDb via OMDb.
    if details is None:
        try:
            details = await find_imdb_details(query)
        except Exception as exc:
            log.warning("IMDb fallback unavailable (%s)", type(exc).__name__)
        if details is None:
            return False
        release_lines = apply_saved_theatrical_date([f"Release Date: {details['date']}"], saved)
        provider_lines = await apply_tavily_ott_date(details, [
            "India OTT Platform: Not Available from IMDb",
            "📌 ಟೆಲಿಗ್ರಾಂಗೆ ಬರುವ ಸಾಧ್ಯತೆ: ಬಂದಿಲ್ಲ",
            "First OTT Release Date: Not Announced Yet",
        ])
        provider_lines = apply_saved_ott_info(provider_lines, saved)
    lines = [
        f"🎬 <b>{html.escape(details['title'])} ({html.escape(details['year'])})</b>",
        f"📌 <b>Type:</b> {details['kind']}",
        f"⭐ <b>{html.escape(details.get('rating_label', 'TMDb Rating'))}:</b> {html.escape(details['rating'])}",
        f"🎭 <b>Genre:</b> {html.escape(details['genres'])}",
        f"🌐 Available Languages: {html.escape(details['languages'])}",
        f"👥 <b>Cast:</b> {html.escape(details['cast'])}",
        *[html.escape(x) for x in (release_lines or ["India release-date details not available."])],
        "",
        "<b>📺 India OTT Information:</b>",
        *[html.escape(x) for x in (provider_lines or ["🇮🇳 India OTT Platform: Not Announced Yet"])],
        "",
        html.escape(details["overview"]),
    ]
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("⬇️ Download", url=movie_link(details["title"]))
    ]])
    caption = "<b>" + "\n".join(lines) + "</b>"
    if len(caption) > 3900:
        overview = details["overview"]
        fixed = "\n".join(lines[:-1]) + "\n"
        remaining = max(0, 3700 - len("<b>" + fixed + "</b>"))
        lines[-1] = html.escape(overview[:remaining].rstrip() + ("…" if len(overview) > remaining else ""))
        caption = "<b>" + "\n".join(lines) + "</b>"
    poster = details.get("poster")
    poster_url = details.get("poster_url") or (f"https://image.tmdb.org/t/p/w500{poster}" if poster else None)
    if poster_url and len(caption) <= 1024:
        await reply_photo_auto(message, photo=poster_url, caption=caption, parse_mode="HTML", reply_markup=keyboard)
    elif poster_url:
        await reply_photo_auto(message, photo=poster_url, reply_markup=keyboard)
        await reply_text_auto(message, caption, parse_mode="HTML", disable_web_page_preview=True)
    else:
        await reply_text_auto(message, caption, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True)
    return True
    return True



async def source_dump_settings_message(message):
    source_id = get_dump_source_channel()
    dumps = get_dump_channels()
    source_text = f"<code>{source_id}</code>" if source_id else "Not set"
    dump_text = "\n".join(f"• <code>{channel_id}</code>" for channel_id in dumps) if dumps else "No dump channels added"
    await message.reply_text(
        "<b>Source → Dumps Settings</b>\n\n"
        f"<b>Source:</b> {source_text}\n"
        f"<b>Dumps ({len(dumps)}):</b>\n{dump_text}\n\n"
        "Source channelಗೆ ಬರುವ ಪ್ರತಿಯೊಂದು post ಎಲ್ಲಾ Dump channelsಗೆ copy ಆಗುತ್ತದೆ. "
        "Bot ಎಲ್ಲಾ channelsನಲ್ಲಿ Admin ಆಗಿರಬೇಕು.",
        parse_mode="HTML",
        reply_markup=source_dump_settings_keyboard(),
    )


async def source_dump_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.from_user.id != OWNER_ID:
        await query.answer("Owner ಮಾತ್ರ ಬಳಸಬಹುದು.", show_alert=True)
        return
    await query.answer()
    action = query.data.split(":")
    if action[1] == "open":
        source_id = get_dump_source_channel()
        dumps = get_dump_channels()
        source_text = f"<code>{source_id}</code>" if source_id else "Not set"
        dump_text = "\n".join(f"• <code>{channel_id}</code>" for channel_id in dumps) if dumps else "No dump channels added"
        await query.edit_message_text(
            "<b>Source → Dumps Settings</b>\n\n"
            f"<b>Source:</b> {source_text}\n"
            f"<b>Dumps ({len(dumps)}):</b>\n{dump_text}\n\n"
            "Source channelಗೆ ಬರುವ ಪ್ರತಿಯೊಂದು post ಎಲ್ಲಾ Dump channelsಗೆ copy ಆಗುತ್ತದೆ. "
            "Bot ಎಲ್ಲಾ channelsನಲ್ಲಿ Admin ಆಗಿರಬೇಕು.",
            parse_mode="HTML",
            reply_markup=source_dump_settings_keyboard(),
        )
    elif action[1] == "set_source":
        context.user_data["waiting_for_dump_source"] = True
        await query.message.reply_text("ಹೊಸ Source Channel‌ನ ಒಂದು original post ಅನ್ನು forward ಮಾಡಿ.")
    elif action[1] == "add_dump":
        context.user_data["waiting_for_dump_add"] = True
        await query.message.reply_text("Dump ಆಗಿ ಸೇರಿಸಬೇಕಾದ Channel‌ನ ಒಂದು original post ಅನ್ನು forward ಮಾಡಿ.")
    elif action[1] == "remove_source":
        remove_dump_source_channel()
        context.user_data.pop("waiting_for_dump_source", None)
        await query.edit_message_text(
            "✅ Source Channel remove ಆಯಿತು.",
            reply_markup=source_dump_settings_keyboard(),
        )
    elif action[1] == "list_dumps":
        await query.edit_message_text(
            "<b>Configured Dump Channels</b>\nಕೆಳಗಿನ button ಒತ್ತಿ ಬೇಕಾದ channel remove ಮಾಡಿ.",
            parse_mode="HTML",
            reply_markup=dump_channels_keyboard(),
        )
    elif action[1] == "remove_dump" and len(action) == 3:
        try:
            channel_id = int(action[2])
        except ValueError:
            await query.answer("Invalid channel ID.", show_alert=True)
            return
        removed = remove_dump_channel(channel_id)
        await query.edit_message_text(
            ("✅ Dump channel remove ಆಯಿತು." if removed else "ಈ channel listನಲ್ಲಿ ಇಲ್ಲ."),
            reply_markup=dump_channels_keyboard() if get_dump_channels() else source_dump_settings_keyboard(),
        )


async def fs_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    channel_id = get_source_channel()
    status = f"Current Source Channel ID: {channel_id}" if channel_id else "Source Channel ಇನ್ನೂ set ಆಗಿಲ್ಲ."
    await reply_text_auto(
        update.effective_message,
        f"<b>Source Channel Settings</b>\n{status}\n\nಕೆಳಗಿನ buttons ಬಳಸಿ:",
        parse_mode="HTML",
        reply_markup=source_settings_keyboard(),
    )


async def fs_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.from_user.id != OWNER_ID:
        await query.answer("Owner ಮಾತ್ರ ಬಳಸಬಹುದು.", show_alert=True)
        return
    await query.answer()
    action = query.data.split(":", 1)[1]
    if action == "set":
        context.user_data["waiting_for_source_channel"] = True
        await query.message.reply_text(
            "Source Channel‌ನ ಯಾವುದಾದರೂ ಒಂದು post ಅನ್ನು ಇಲ್ಲಿ Forward ಮಾಡಿ.\n"
            "Bot ಆ Channel ಅನ್ನು Source ಆಗಿ save ಮಾಡುತ್ತದೆ."
        )
    elif action == "remove":
        remove_source_channel()
        context.user_data.pop("waiting_for_source_channel", None)
        await query.edit_message_text(
            "Source Channel ತೆಗೆದುಹಾಕಲಾಗಿದೆ.",
            reply_markup=source_settings_keyboard(),
        )


async def accept_source_forward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or update.effective_user.id != OWNER_ID:
        return
    origin = message.forward_origin
    source_chat = getattr(origin, "chat", None) if origin else None
    if context.user_data.get("waiting_for_dump_source"):
        if not source_chat or source_chat.type != "channel":
            await reply_text_auto(message, "ದಯವಿಟ್ಟು Source Channel‌ನ original post ಅನ್ನು forward ಮಾಡಿ.")
            return
        set_dump_source_channel(source_chat.id)
        context.user_data.pop("waiting_for_dump_source", None)
        await reply_text_auto(
            message,
            f"✅ Source Channel set ಆಯಿತು.\nChannel ID: <code>{source_chat.id}</code>",
            parse_mode="HTML",
        )
        return
    if context.user_data.get("waiting_for_dump_add"):
        if not source_chat or source_chat.type != "channel":
            await reply_text_auto(message, "ದಯವಿಟ್ಟು Dump Channel‌ನ original post ಅನ್ನು forward ಮಾಡಿ.")
            return
        added = add_dump_channel(source_chat.id)
        context.user_data.pop("waiting_for_dump_add", None)
        await reply_text_auto(
            message,
            (f"✅ Dump Channel add ಆಯಿತು: <code>{source_chat.id}</code>" if added
             else f"ಈ Dump Channel ಈಗಾಗಲೇ add ಆಗಿದೆ: <code>{source_chat.id}</code>"),
            parse_mode="HTML",
        )
        return
    if context.user_data.get("waiting_for_database_channel"):
        if not source_chat or source_chat.type != "channel":
            await reply_text_auto(message, "ದಯವಿಟ್ಟು Movie Database Channel‌ನ original post ಅನ್ನು Forward ಮಾಡಿ.")
            return
        set_database_channel(source_chat.id)
        context.user_data.pop("waiting_for_database_channel", None)
        await reply_text_auto(
            message,
            f"✅ Movie Database Channel set ಆಯಿತು.\nChannel ID: <code>{source_chat.id}</code>\nBotಗೆ ಆ Channelನಲ್ಲಿ Admin permission ಕೊಡು.",
            parse_mode="HTML",
        )
        return
    if not context.user_data.get("waiting_for_source_channel"):
        return
    if not source_chat or source_chat.type != "channel":
        await reply_text_auto(message, "ದಯವಿಟ್ಟು Channel‌ನ original post ಅನ್ನು Forward ಮಾಡಿ.")
        return
    set_source_channel(source_chat.id)
    context.user_data.pop("waiting_for_source_channel", None)
    await reply_text_auto(
        message,
        f"✅ Source Channel set ಆಯಿತು.\nChannel ID: <code>{source_chat.id}</code>",
        parse_mode="HTML",
    )


def save_broadcast_user(update: Update):
    """Persist every private-chat user so owner broadcasts can reach them."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.is_bot or message.chat.type != "private":
        return
    try:
        with db_connect() as conn:
            if not hasattr(conn, "users"):
                raise RuntimeError("Broadcast user storage requires MongoDB")
            conn.users.update_one(
                {"user_id": int(user.id)},
                {"$set": {
                    "user_id": int(user.id),
                    "chat_id": int(message.chat_id),
                    "updated_at": datetime.utcnow(),
                }},
                upsert=True,
            )
    except Exception:
        log.exception("Could not save broadcast user_id=%s", user.id)


async def _log_private_message_background(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Persist and log a PM without blocking the user's reply handler."""
    message = update.effective_message
    user = update.effective_user
    try:
        await asyncio.to_thread(save_broadcast_user, update)
        name = user.full_name or "Unknown"
        username = f"@{user.username}" if user.username else "Not set"
        user_chat = message.text or message.caption or "[Media / attachment]"
        header = (
            f"👤 User Name: {name}\n"
            f"🔗 Username: {username}\n"
            f"🆔 User ID: {user.id}\n"
            "💬 User Chat:\n"
        )
        log_channel = await asyncio.to_thread(get_pm_log_channel)
        if message.text:
            logged = await context.bot.send_message(
                chat_id=log_channel,
                text=(header + user_chat)[:4000],
                disable_web_page_preview=True,
            )
            await asyncio.to_thread(save_relay_mapping, logged.message_id, user.id)
        else:
            logged = await context.bot.send_message(
                chat_id=log_channel,
                text=header + user_chat[:500],
            )
            await asyncio.to_thread(save_relay_mapping, logged.message_id, user.id)
            copied = await context.bot.copy_message(
                chat_id=log_channel,
                from_chat_id=message.chat_id,
                message_id=message.message_id,
            )
            await asyncio.to_thread(save_relay_mapping, copied.message_id, user.id)
    except Exception as exc:
        log.exception("Could not log private message to PM log channel (%s)", type(exc).__name__)


async def log_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Queue PM persistence/logging so normal replies start immediately."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.is_bot or message.chat.type != "private":
        return
    if message.text and message.text.startswith("/"):
        return
    context.application.create_task(
        _log_private_message_background(update, context),
        update=update,
        name="private-message-logging",
    )

async def pm_log_channel_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send an owner's reply to a logged PM message back to its original user."""
    message = update.channel_post
    if not message or message.chat_id != get_pm_log_channel() or not message.reply_to_message:
        return
    # Channel posts sent "as the channel" may have no from_user.
    # The channel ID is already restricted above; enforce OWNER_ID only when Telegram provides a sender.
    if message.from_user and message.from_user.id != OWNER_ID:
        return
    user_id = get_relay_user(message.reply_to_message.message_id)
    if not user_id:
        return
    try:
        await send_owner_reply_to_user(message, user_id, context)
    except Exception as exc:
        log.warning("Could not deliver PM log-channel reply (%s)", type(exc).__name__)


async def relay_private_message(message, context: ContextTypes.DEFAULT_TYPE):
    source_id = get_source_channel()
    if not source_id:
        return False
    user = message.from_user
    if not user:
        return False
    name = user.full_name or "Unknown"
    username = f"@{user.username}" if user.username else "Not set"
    header = (
        "📩 New PM\n"
        f"Name: {name}\n"
        f"Username: {username}\n"
        f"User ID: {user.id}\n"
        "━━━━━━━━━━━━━━"
    )
    if message.text:
        sent = await context.bot.send_message(
            chat_id=source_id,
            text=(header + "\n" + message.text)[:4000],
            disable_web_page_preview=True,
        )
        save_relay_mapping(sent.message_id, user.id)
    else:
        header_msg = await context.bot.send_message(chat_id=source_id, text=header)
        save_relay_mapping(header_msg.message_id, user.id)
        copied = await context.bot.copy_message(
            chat_id=source_id,
            from_chat_id=message.chat_id,
            message_id=message.message_id,
        )
        save_relay_mapping(copied.message_id, user.id)
    return True


def airbrother_text_link(title):
    """Build an AirbrotherBot compose link, separating uppercase acronyms."""
    words = re.findall(r"[A-Za-z0-9]+", title.strip())
    parts = []
    for word in words:
        if word.isalpha() and word.isupper() and len(word) > 1:
            parts.extend(list(word))
        else:
            parts.append(word.capitalize())
    slug = "-".join(parts) or "movie"
    return f"https://t.me/AirbrotherBot?text={slug}"


async def send_owner_reply_to_user(message, user_id, context):
    """Deliver owner shortcuts and links to the original user's PM."""
    text = message.text or message.caption
    shortcut = re.match(r"^\s*s\s*-\s*(.+?)\s*$", text or "", flags=re.IGNORECASE)
    if shortcut:
        title = shortcut.group(1)
        url = airbrother_text_link(title)
        sent = await context.bot.send_message(
            chat_id=user_id,
            text=f'<a href="{html.escape(url, quote=True)}">{html.escape(title)}</a>',
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        asyncio.create_task(delete_later(context.bot, user_id, sent.message_id, 600))
        return
    if text and text.strip().startswith("https://t.me/") and "?start=getfile-" in text:
        match = re.search(r"getfile-([A-Za-z0-9-]+)", text)
        if match:
            title = match.group(1).replace("-", " ")
            sent = await context.bot.send_message(
                chat_id=user_id,
                text=f'<a href="{html.escape(text.strip(), quote=True)}">{html.escape(title)}</a>',
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            asyncio.create_task(delete_later(context.bot, user_id, sent.message_id, 600))
            return
    copied = await context.bot.copy_message(
        chat_id=user_id,
        from_chat_id=message.chat_id,
        message_id=message.message_id,
    )
    asyncio.create_task(delete_later(context.bot, user_id, copied.message_id, 600))


async def movie_database_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message or message.chat_id != get_database_channel():
        return
    try:
        saved = save_movie_post(message)
        if saved:
            log.info("Movie database entry saved/updated: channel=%s message=%s", message.chat_id, message.message_id)
    except Exception as exc:
        log.exception("Could not save movie database post (%s)", type(exc).__name__)


async def suggestion_database_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message or message.chat_id != SUGGESTION_DATABASE_CHANNEL_ID:
        return
    try:
        saved_count = save_suggestion_post(message)
        if saved_count:
            log.info("Suggestion titles saved: count=%s channel=%s message=%s", saved_count, message.chat_id, message.message_id)
            await context.bot.send_message(
                chat_id=message.chat_id,
                text=f"✅ {saved_count} Movies Successfully Saved to Suggestion Database!",
            )
    except Exception as exc:
        log.exception("Could not save suggestion channel post (%s)", type(exc).__name__)


async def movie_ott_update_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message or message.chat_id != DELETE_CHANNEL_ID:
        return
    try:
        caption = (message.caption or message.text or "").strip()
        first_line = next((line.strip() for line in caption.splitlines() if line.strip()), "")
        # Date and RDATE commands update fields; full movie posts delete the saved record.
        if re.search(r"\b(?:RDATE|Date)\s*:", first_line, re.IGNORECASE):
            updated = update_saved_ott_date(message)
            if updated:
                log.info("Movie date updated from Delete Channel: message=%s", message.message_id)
            else:
                log.warning("Movie date update did not match a saved record (message=%s)", message.message_id)
            return

        deleted = delete_saved_movie_record(message)
        if deleted:
            log.info("Movie database record deleted from Delete Channel: message=%s", message.message_id)
        else:
            log.warning("Delete Channel post did not match a saved movie record (message=%s)", message.message_id)
    except Exception as exc:
        log.exception("Could not process Delete Channel post (%s)", type(exc).__name__)


async def mdb_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or update.effective_user.id != OWNER_ID:
        return
    current = get_database_channel()
    await reply_text_auto(
        message,
        f"<b>Movie Database Channel</b>\nChannel ID: <code>{current}</code>\n\nಈ Channel ID ಅನ್ನು bot codeನಲ್ಲಿ fixed ಆಗಿ ಇಟ್ಟಿದ್ದೇವೆ. ಮತ್ತೆ /mdb ಮೂಲಕ set ಮಾಡುವ ಅಗತ್ಯವಿಲ್ಲ. Botಗೆ ಆ Channelನಲ್ಲಿ Admin permission ಇರಬೇಕು.",
        parse_mode="HTML",
    )


async def source_channel_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message or message.chat_id != get_source_channel():
        return
    if not message.reply_to_message:
        return
    if message.from_user and message.from_user.id != OWNER_ID:
        return
    user_id = get_relay_user(message.reply_to_message.message_id)
    if not user_id:
        return
    try:
        await send_owner_reply_to_user(message, user_id, context)
    except Exception as exc:
        log.warning("Could not deliver source-channel reply (%s)", type(exc).__name__)


async def source_discussion_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle replies in linked discussion groups for both source and PM log channels."""
    message = update.effective_message
    if not message or not message.reply_to_message:
        return
    if not message.from_user or message.from_user.id != OWNER_ID:
        return

    original = message.reply_to_message
    origin = original.forward_origin
    origin_chat = getattr(origin, "chat", None) if origin else None
    origin_chat_id = getattr(origin_chat, "id", None)
    origin_message_id = getattr(origin, "message_id", None)
    allowed_channels = {get_source_channel(), get_pm_log_channel()}
    allowed_channels.discard(None)

    # A comment in a linked discussion group is a reply to the auto-forwarded
    # channel post. Resolve that original channel post to its user mapping.
    if origin_chat_id not in allowed_channels or not origin_message_id:
        return
    user_id = get_relay_user(origin_message_id)
    if not user_id:
        log.warning(
            "Discussion reply has no relay mapping: origin_channel=%s origin_message=%s",
            origin_chat_id, origin_message_id,
        )
        return
    try:
        await send_owner_reply_to_user(message, user_id, context)
        log.info(
            "Discussion reply delivered: channel=%s message=%s user_id=%s",
            origin_chat_id, origin_message_id, user_id,
        )
    except Exception as exc:
        log.exception("Discussion reply delivery failed (%s)", type(exc).__name__)


async def private_non_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or update.effective_user.id != message.from_user.id:
        return

    # Nathasha-style Photo + Caption -> ask for a link and place it on line 2.
    if message.chat.type == "private" and message.photo:
        caption_lines = [
            line.strip() for line in (message.caption or "").splitlines() if line.strip()
        ]
        if not caption_lines:
            await reply_text_auto(message, "ಮೊದಲು Photo ಜೊತೆಗೆ Movie title ಕಳುಹಿಸಿ.")
            return
        context.user_data["pending_photo_link"] = {
            "photo_id": message.photo[-1].file_id,
            "title": caption_lines[0],
        }
        await reply_text_auto(message, "2ನೇ ಸಾಲಿಗೆ ಸೇರಿಸಬೇಕಾದ Link ಕಳುಹಿಸಿ.")
        return

    try:
        sent = await relay_private_message(message, context)
        if not sent:
            await reply_text_auto(message, "Source Channel set ಮಾಡಲು /fs ಬಳಸಿ.")
    except Exception:
        log.exception("Private message relay failed")
        await reply_text_auto(message, "Message Source Channel‌ಗೆ ಕಳುಹಿಸಲು ಸಾಧ್ಯವಾಗಲಿಲ್ಲ.")


async def ai_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Private-message OpenRouter AI command; enable state persists in MongoDB settings."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or message.chat.type != "private":
        return

    args = context.args or []
    action = args[0].lower() if args else ""

    if action in {"on", "off"}:
        if user.id != OWNER_ID:
            await message.reply_text("ಈ setting Owner ಮಾತ್ರ ಬದಲಾಯಿಸಬಹುದು.")
            return
        if action == "on":
            if not os.getenv("OPENROUTER_API_KEY", "").strip():
                await message.reply_text(
                    "OpenRouter API key configure ಆಗಿಲ್ಲ. Render-ನಲ್ಲಿ OPENROUTER_API_KEY secret ಸೇರಿಸಿ."
                )
                return
            set_ai_enabled(True)
            await message.reply_text("✅ OpenRouter AI ON ಆಯಿತು. ಇದು restart ಆದರೂ ON ಆಗಿಯೇ ಇರುತ್ತದೆ.")
        else:
            set_ai_enabled(False)
            await message.reply_text("⛔ OpenRouter AI OFF ಆಯಿತು.")
        return

    if action == "status":
        state = "ON" if is_ai_enabled() else "OFF"
        await message.reply_text(f"OpenRouter AI Status: {state}")
        return

    if not args:
        await message.reply_text(
            "ಬಳಕೆ:\n/ai on - AI ON (Owner ಮಾತ್ರ)\n/ai off - AI OFF (Owner ಮಾತ್ರ)\n"
            "/ai status - Status\n/ai ನಿಮ್ಮ ಪ್ರಶ್ನೆ - AI ಜೊತೆ chat"
        )
        return

    if not is_ai_enabled():
        await message.reply_text("OpenRouter AI ಈಗ OFF ಇದೆ.")
        return

    prompt = " ".join(args).strip()
    if len(prompt) > 3500:
        await message.reply_text("ಪ್ರಶ್ನೆ ತುಂಬಾ ಉದ್ದವಾಗಿದೆ. ದಯವಿಟ್ಟು ಚಿಕ್ಕದಾಗಿ ಕಳುಹಿಸಿ.")
        return

    status = await message.reply_text("🤖 ಉತ್ತರ ಸಿದ್ಧಪಡಿಸಲಾಗುತ್ತಿದೆ...")
    try:
        from openrouter_ai import generate_answer
        answer = await generate_answer(prompt)
        await status.edit_text((answer or "ಕ್ಷಮಿಸಿ, ಉತ್ತರ ಸಿಗಲಿಲ್ಲ.")[:3900])
    except Exception as exc:
        error_code = getattr(exc, "code", None) or getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        error_text = str(exc).lower()
        log.exception("OpenRouter request failed (code=%s)", error_code)

        if error_code == 429 or "quota" in error_text or "resource_exhausted" in error_text:
            user_error = "OpenRouter Free request limit ಅಥವಾ model quota ತಲುಪಿದೆ. ಸ್ವಲ್ಪ ಸಮಯದ ನಂತರ ಮತ್ತೆ ಪ್ರಯತ್ನಿಸಿ."
        elif error_code in (401, 403) or "api key" in error_text or "permission_denied" in error_text:
            user_error = "OpenRouter API key ತಪ್ಪಾಗಿದೆ ಅಥವಾ API access ಇಲ್ಲ. Render‌ನ OPENROUTER_API_KEY ಪರಿಶೀಲಿಸಿ."
        elif error_code == 404 or "not_found" in error_text:
            user_error = "OpenRouter Free model ಲಭ್ಯವಿಲ್ಲ. ಸ್ವಲ್ಪ ಸಮಯದ ನಂತರ ಮತ್ತೆ ಪ್ರಯತ್ನಿಸಿ."
        elif error_code in (408, 500, 502, 503, 504) or any(
            term in error_text for term in ("unavailable", "overloaded", "timeout")
        ):
            user_error = "OpenRouter Free AI model ಈಗ busy ಇದೆ. ಸ್ವಲ್ಪ ಸಮಯದ ನಂತರ ಮತ್ತೆ ಪ್ರಯತ್ನಿಸಿ."
        elif error_code == 402:
            user_error = "OpenRouter account balance ಸಮಸ್ಯೆಯಿಂದ Free model ಬಳಸಲು ಆಗುತ್ತಿಲ್ಲ. OpenRouter account ಪರಿಶೀಲಿಸಿ."
        else:
            user_error = "OpenRouter API ಸಂಪರ್ಕದಲ್ಲಿ ಸಮಸ್ಯೆಯಾಗಿದೆ. Render Logs ನೋಡಿ."
        await status.edit_text(user_error)



async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Broadcast a replied-to message to all users who have contacted the bot."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.id != OWNER_ID:
        return
    if not message.reply_to_message:
        await reply_text_auto(
            message,
            "Broadcast ಮಾಡಲು ಕಳುಹಿಸಬೇಕಾದ Message‌ಗೆ Reply ಮಾಡಿ ನಂತರ /broadcast ಕಳುಹಿಸಿ.",
        )
        return

    source = message.reply_to_message
    if source.from_user and source.from_user.is_bot:
        await reply_text_auto(message, "Bot ಕಳುಹಿಸಿದ Message ಅನ್ನು Broadcast ಮಾಡಲು ಸಾಧ್ಯವಿಲ್ಲ.")
        return

    with db_connect() as conn:
        if not hasattr(conn, "users") or not hasattr(conn, "broadcast_deliveries"):
            await reply_text_auto(message, "Broadcast database ಲಭ್ಯವಿಲ್ಲ. MongoDB connection ಪರಿಶೀಲಿಸಿ.")
            return
        # Include both newly registered users and users recorded by the older PM logger.
        known_ids = set(conn.users.distinct("user_id"))
        known_ids.update(conn.relay_map.distinct("user_id"))
        user_ids = sorted(
            int(user_id) for user_id in known_ids
            if user_id and int(user_id) != OWNER_ID
        )

    started_at = asyncio.get_running_loop().time()
    status = await reply_text_auto(message, "📢 Broadcast ಕಳುಹಿಸಲಾಗುತ್ತಿದೆ...")
    sent_count = 0
    blocked_count = 0
    deleted_count = 0
    failed_count = 0
    delivery_records = []
    for index, user_id in enumerate(user_ids, start=1):
        try:
            try:
                copied = await context.bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=source.chat_id,
                    message_id=source.message_id,
                )
            except RetryAfter as retry_error:
                # Telegram explicitly tells us how long to wait; retry this recipient once.
                await asyncio.sleep(float(retry_error.retry_after) + 0.5)
                copied = await context.bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=source.chat_id,
                    message_id=source.message_id,
                )
            delivery_records.append({
                "source_chat_id": int(source.chat_id),
                "source_message_id": int(source.message_id),
                "user_id": int(user_id),
                "delivered_message_id": int(copied.message_id),
                "created_at": datetime.utcnow(),
            })
            sent_count += 1
            if len(delivery_records) >= 50:
                with db_connect() as conn:
                    conn.broadcast_deliveries.insert_many(delivery_records, ordered=False)
                delivery_records.clear()
        except Exception as exc:
            error_text = str(exc).casefold()
            if "blocked" in error_text and "bot" in error_text:
                blocked_count += 1
            elif "user is deactivated" in error_text or "user_deactivated" in error_text:
                deleted_count += 1
            else:
                failed_count += 1
            log.warning(
                "Broadcast delivery failed: user_id=%s error=%s details=%s",
                user_id, type(exc).__name__, str(exc)[:200],
            )

        if index % 25 == 0:
            try:
                await status.edit_text(
                    f"📢 Broadcast running...\n\n"
                    f"Progress: {index}/{len(user_ids)}\n"
                    f"Success: {sent_count} | Failed: {failed_count}"
                )
            except Exception:
                pass

    if delivery_records:
        try:
            with db_connect() as conn:
                conn.broadcast_deliveries.insert_many(delivery_records, ordered=False)
        except Exception:
            log.exception("Could not save final broadcast delivery batch")
            failed_count += len(delivery_records)

    elapsed = int(asyncio.get_running_loop().time() - started_at)
    elapsed_text = f"{elapsed // 60}m {elapsed % 60}s"
    await status.edit_text(
        "✅ <b>Broadcast Completed.</b>\n\n"
        f"🕒 <b>Time:</b> {elapsed_text}\n"
        f"👥 <b>Total:</b> {len(user_ids)}\n"
        f"📬 <b>Success:</b> {sent_count}\n"
        f"⛔ <b>Blocked:</b> {blocked_count}\n"
        f"🗑️ <b>Deleted:</b> {deleted_count}\n"
        f"❌ <b>Failed:</b> {failed_count}\n\n"
        "ಈ Broadcast ಅನ್ನು Delete ಮಾಡಲು, ಇದೇ Original Message‌ಗೆ Reply ಮಾಡಿ /delbroadcast ಕಳುಹಿಸಿ.",
        parse_mode="HTML",
    )


async def delbroadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Delete copies of the exact broadcast message replied to by the owner."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.id != OWNER_ID:
        return
    if not message.reply_to_message:
        await reply_text_auto(
            message,
            "Delete ಮಾಡಬೇಕಾದ Broadcast‌ನ Original Message‌ಗೆ Reply ಮಾಡಿ /delbroadcast ಕಳುಹಿಸಿ.",
        )
        return

    source = message.reply_to_message
    with db_connect() as conn:
        if not hasattr(conn, "broadcast_deliveries"):
            await reply_text_auto(message, "Broadcast database ಲಭ್ಯವಿಲ್ಲ. MongoDB connection ಪರಿಶೀಲಿಸಿ.")
            return
        deliveries = list(conn.broadcast_deliveries.find({
            "source_chat_id": int(source.chat_id),
            "source_message_id": int(source.message_id),
        }))

    if not deliveries:
        await reply_text_auto(message, "ಈ Message‌ಗೆ ಸಂಬಂಧಿಸಿದ Broadcast ದಾಖಲೆ ಸಿಗಲಿಲ್ಲ.")
        return

    deleted_count = 0
    failed_count = 0
    for delivery in deliveries:
        try:
            await context.bot.delete_message(
                chat_id=int(delivery["user_id"]),
                message_id=int(delivery["delivered_message_id"]),
            )
            deleted_count += 1
            with db_connect() as conn:
                conn.broadcast_deliveries.delete_one({"_id": delivery["_id"]})
        except Exception as exc:
            failed_count += 1
            log.warning(
                "Broadcast delete failed: user_id=%s message_id=%s error=%s",
                delivery.get("user_id"), delivery.get("delivered_message_id"), type(exc).__name__,
            )

    await reply_text_auto(
        message,
        "🗑 <b>Broadcast Delete ಪ್ರಕ್ರಿಯೆ ಮುಗಿದಿದೆ.</b>\n\n"
        f"✅ Deleted: <b>{deleted_count}</b>\n"
        f"❌ Failed: <b>{failed_count}</b>",
        parse_mode="HTML",
    )


def _save_group_for_stats(chat_id, chat_title):
    try:
        with db_connect() as conn:
            if hasattr(conn, "groups"):
                now = datetime.utcnow()
                conn.groups.update_one(
                    {"chat_id": int(chat_id)},
                    {"$set": {
                        "chat_id": int(chat_id),
                        "title": chat_title or "Unknown",
                        "updated_at": now,
                    }, "$setOnInsert": {"added_at": now}},
                    upsert=True,
                )
    except Exception:
        log.exception("Could not save group for stats: chat_id=%s", chat_id)


async def track_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Queue group stats persistence outside the Telegram update handler."""
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        return
    context.application.create_task(
        asyncio.to_thread(_save_group_for_stats, chat.id, chat.title),
        update=update,
        name="group-stats-save",
    )

async def track_bot_membership(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Add/remove a group from stats when Telegram reports bot membership changes."""
    change = update.my_chat_member
    if not change or change.chat.type not in ("group", "supergroup"):
        return
    chat = change.chat
    status = change.new_chat_member.status
    try:
        with db_connect() as conn:
            if not hasattr(conn, "groups"):
                return
            if status in ("member", "administrator", "creator"):
                conn.groups.update_one(
                    {"chat_id": int(chat.id)},
                    {"$set": {
                        "chat_id": int(chat.id),
                        "title": chat.title or "Unknown",
                        "updated_at": datetime.utcnow(),
                    }, "$setOnInsert": {"added_at": datetime.utcnow()}},
                    upsert=True,
                )
            elif status in ("left", "kicked"):
                conn.groups.delete_one({"chat_id": int(chat.id)})
    except Exception:
        log.exception("Could not update group membership stats: chat_id=%s", chat.id)


# Keep a short-lived stats snapshot so repeated /stats calls avoid repeated DB queries.
# Run synchronous database work in a worker thread so the Telegram event loop stays responsive.
_STATS_CACHE_TTL = 20
_stats_cache = {"created_at": 0.0, "data": None}


def _load_stats_snapshot():
    now = time.monotonic()
    cached = _stats_cache["data"]
    if cached is not None and now - _stats_cache["created_at"] < _STATS_CACHE_TTL:
        return cached

    with db_connect() as conn:
        total_users = conn.users.count_documents({})
        total_groups = conn.groups.count_documents({}) if hasattr(conn, "groups") else 0
        premium_users = conn.premium_users.count_documents({"status": "active", "expires_at": {"$gt": datetime.utcnow()}}) if hasattr(conn, "premium_users") else 0

    snapshot = (total_users, total_groups, premium_users)
    _stats_cache["data"] = snapshot
    _stats_cache["created_at"] = now
    return snapshot


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reply immediately, then edit with the database statistics like Ironman."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.id != OWNER_ID:
        return

    # Send a quick first response; database calls must not block other bot updates.
    status_message = await reply_text_auto(
        message, "⏳ <b>Stats ಲೋಡ್ ಆಗುತ್ತಿದೆ...</b>", parse_mode="HTML"
    )
    try:
        total_users, total_groups, premium_users = await asyncio.to_thread(
            _load_stats_snapshot
        )
        await status_message.edit_text(
            "📊 <b>BOT STATISTICS</b>\n\n"
            f"» ᴛᴏᴛᴀʟ ᴜsᴇʀs - <b>{total_users}</b>\n"
            f"» ᴛᴏᴛᴀʟ ɢʀᴏᴜᴘs - <b>{total_groups}</b>\n"
            f"» ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs - <b>{premium_users}</b>",
            parse_mode="HTML",
        )
    except Exception:
        log.exception("Stats command failed")
        await status_message.edit_text(
            "Stats ಪಡೆಯಲು ಸಾಧ್ಯವಾಗಲಿಲ್ಲ. Database ಪರಿಶೀಲಿಸಿ."
        )


async def payments_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show recent payment screenshots waiting for owner review."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.id != OWNER_ID:
        return
    with db_connect() as conn:
        requests = list(conn.payment_requests.find({"status": "pending"}).sort("created_at", -1).limit(25))
    if not requests:
        await reply_text_auto(message, "ಯಾವುದೇ pending payment ಇಲ್ಲ.")
        return
    lines = ["<b>💳 PENDING PAYMENTS</b>"]
    for item in requests:
        lines.append(
            f"\nUser: <code>{int(item['user_id'])}</code> | "
            f"Plan: <b>{html.escape(str(item.get('plan', 'unknown')).upper())}</b> | "
            f"Request: <code>{str(item.get('_id'))}</code>"
        )
    lines.append("\nApprove: <code>/approve USER_ID</code>\nReject: <code>/reject USER_ID</code>")
    await reply_text_auto(message, "\n".join(lines), parse_mode="HTML")


async def payment_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Attach a user's payment screenshot to their latest selected plan."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.photo:
        return
    with db_connect() as conn:
        request = conn.payment_requests.find_one(
            {"user_id": int(user.id), "status": "awaiting_screenshot"},
            sort=[("created_at", -1)],
        )
        if request:
            conn.payment_requests.update_one(
                {"_id": request["_id"]},
                {"$set": {
                    "status": "pending",
                    "screenshot_file_id": message.photo[-1].file_id,
                    "submitted_at": datetime.utcnow(),
                }},
            )
    if not request:
        await private_non_text(update, context)
        return
    await reply_text_auto(
        message,
        "✅ Payment screenshot ಸ್ವೀಕರಿಸಲಾಗಿದೆ. Admin ಪರಿಶೀಲಿಸಿದ ನಂತರ plan activate ಆಗುತ್ತದೆ."
    )
    try:
        await context.bot.send_message(
            chat_id=OWNER_ID,
            text=(
                "💳 New payment screenshot received.\n"
                f"User ID: <code>{user.id}</code>\n"
                f"Plan: <b>{html.escape(str(request.get('plan', 'unknown')).upper())}</b>\n"
                f"Approve: <code>/approve {user.id}</code>\n"
                f"Reject: <code>/reject {user.id}</code>"
            ),
            parse_mode="HTML",
        )
        await context.bot.send_photo(
            chat_id=OWNER_ID,
            photo=message.photo[-1].file_id,
            caption=f"Payment screenshot | User: {user.id}",
        )
    except Exception:
        log.exception("Could not notify owner about payment screenshot user_id=%s", user.id)


async def approve_payment_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.id != OWNER_ID:
        return
    if not context.args:
        await reply_text_auto(message, "ಬಳಕೆ: <code>/approve USER_ID</code>", parse_mode="HTML")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await reply_text_auto(message, "ಸರಿಯಾದ Telegram User ID ನೀಡಿ.")
        return
    now = datetime.utcnow()
    with db_connect() as conn:
        request = conn.payment_requests.find_one(
            {"user_id": target_id, "status": "pending"},
            sort=[("submitted_at", -1)],
        )
        if not request:
            await reply_text_auto(message, "ಈ User‌ಗೆ pending payment screenshot ಸಿಗಲಿಲ್ಲ.")
            return
        plan = request.get("plan", "premium")
        current = conn.premium_users.find_one({"user_id": target_id}) or {}
        current_expiry = current.get("expires_at")
        base_time = current_expiry if current.get("status") == "active" and current_expiry and current_expiry > now else now
        expires_at = base_time + timedelta(days=30)
        conn.premium_users.update_one(
            {"user_id": target_id},
            {"$set": {
                "user_id": target_id,
                "plan": plan,
                "activated_at": now,
                "expires_at": expires_at,
                "status": "active",
            }},
            upsert=True,
        )
        conn.payment_requests.update_one(
            {"_id": request["_id"]},
            {"$set": {"status": "approved", "reviewed_at": now, "reviewed_by": int(user.id)}},
        )
    await reply_text_auto(
        message,
        f"✅ {target_id} user‌ಗೆ {str(plan).upper()} 30 ದಿನಗಳವರೆಗೆ activate ಮಾಡಲಾಗಿದೆ."
    )
    try:
        await context.bot.send_message(
            chat_id=target_id,
            text=f"✅ ನಿಮ್ಮ {str(plan).upper()} plan activate ಆಗಿದೆ. Validity: 30 days."
        )
    except Exception:
        log.warning("Could not notify approved premium user_id=%s", target_id)


async def reject_payment_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.id != OWNER_ID:
        return
    if not context.args:
        await reply_text_auto(message, "ಬಳಕೆ: <code>/reject USER_ID</code>", parse_mode="HTML")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await reply_text_auto(message, "ಸರಿಯಾದ Telegram User ID ನೀಡಿ.")
        return
    with db_connect() as conn:
        request = conn.payment_requests.find_one(
            {"user_id": target_id, "status": "pending"},
            sort=[("submitted_at", -1)],
        )
        if not request:
            await reply_text_auto(message, "ಈ User‌ಗೆ pending payment screenshot ಸಿಗಲಿಲ್ಲ.")
            return
        conn.payment_requests.update_one(
            {"_id": request["_id"]},
            {"$set": {"status": "rejected", "reviewed_at": datetime.utcnow(), "reviewed_by": int(user.id)}},
        )
    await reply_text_auto(message, f"Payment request for {target_id} rejected.")
    try:
        await context.bot.send_message(
            chat_id=target_id,
            text="ನಿಮ್ಮ payment screenshot approve ಆಗಿಲ್ಲ. ದಯವಿಟ್ಟು admin ಅನ್ನು ಸಂಪರ್ಕಿಸಿ."
        )
    except Exception:
        log.warning("Could not notify rejected payment user_id=%s", target_id)


async def premium_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.id != OWNER_ID:
        return
    if not context.args:
        await reply_text_auto(message, "ಬಳಕೆ: <code>/premium USER_ID</code>", parse_mode="HTML")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await reply_text_auto(message, "ಸರಿಯಾದ Telegram User ID ನೀಡಿ.")
        return
    with db_connect() as conn:
        record = conn.premium_users.find_one({"user_id": target_id})
    if not record:
        await reply_text_auto(message, "ಈ User‌ಗೆ premium record ಇಲ್ಲ.")
        return
    expires = record.get("expires_at")
    active = bool(record.get("status") == "active" and expires and expires > datetime.utcnow())
    await reply_text_auto(
        message,
        f"User: <code>{target_id}</code>\nPlan: <b>{html.escape(str(record.get('plan', 'unknown')).upper())}</b>\n"
        f"Status: <b>{'ACTIVE' if active else 'EXPIRED'}</b>\nExpires: <code>{expires or 'Unknown'}</code>",
        parse_mode="HTML",
    )


async def revoke_premium_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or user.id != OWNER_ID:
        return
    if not context.args:
        await reply_text_auto(message, "ಬಳಕೆ: <code>/revoke USER_ID</code>", parse_mode="HTML")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await reply_text_auto(message, "ಸರಿಯಾದ Telegram User ID ನೀಡಿ.")
        return
    with db_connect() as conn:
        result = conn.premium_users.delete_one({"user_id": target_id})
    await reply_text_auto(message, "Premium access record ತೆಗೆದುಹಾಕಲಾಗಿದೆ." if result.deleted_count else "Premium record ಸಿಗಲಿಲ್ಲ.")


async def invite_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Create and send an invite link for a target chat where this bot is an admin."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    if user.id != OWNER_ID:
        await reply_text_auto(message, "ಈ command Owner ಮಾತ್ರ ಬಳಸಬಹುದು.")
        return

    if not context.args:
        await reply_text_auto(message, "ಬಳಕೆ: <code>/invite -1001234567890</code>", parse_mode="HTML")
        return

    try:
        target_chat_id = int(context.args[0])
    except (TypeError, ValueError):
        await reply_text_auto(message, "ಸರಿಯಾದ Chat ID ನೀಡಿ. ಉದಾಹರಣೆ: <code>/invite -1001234567890</code>", parse_mode="HTML")
        return

    try:
        bot_user = await context.bot.get_me()
        bot_member = await context.bot.get_chat_member(
            chat_id=target_chat_id,
            user_id=bot_user.id,
        )
        if bot_member.status not in ("administrator", "creator"):
            await reply_text_auto(message, "ಈ Chatನಲ್ಲಿ Bot Admin ಅಲ್ಲ. ಮೊದಲು Botಗೆ Admin permission ನೀಡಿ.")
            return

        invite = await context.bot.create_chat_invite_link(
            chat_id=target_chat_id,
            name="Personal-clone invite",
        )
        await reply_text_auto(
            message,
            "✅ <b>Invite Link Created</b>\n\n"
            f"<code>{html.escape(invite.invite_link)}</code>",
            parse_mode="HTML",
        )
    except Exception as exc:
        log.exception("Invite link creation failed for chat %s", target_chat_id)
        await reply_text_auto(
            message,
            "Invite link create ಮಾಡಲು ಆಗಲಿಲ್ಲ. Botಗೆ <b>Invite Users</b> permission ಇದೆಯೇ ಎಂದು ಪರಿಶೀಲಿಸಿ.\n"
            f"<code>{html.escape(str(exc)[:300])}</code>",
            parse_mode="HTML",
        )


async def source_dump_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Copy every post from the configured source channel to every configured dump."""
    message = update.channel_post
    if not message or message.chat_id != get_dump_source_channel():
        return
    dump_ids = get_dump_channels()
    if not dump_ids:
        log.info("Source post received but no dump channels are configured: message=%s", message.message_id)
        return
    for dump_id in dump_ids:
        try:
            await context.bot.copy_message(
                chat_id=dump_id,
                from_chat_id=message.chat_id,
                message_id=message.message_id,
            )
            log.info(
                "Source-to-dump copy succeeded: source=%s message=%s dump=%s",
                message.chat_id, message.message_id, dump_id,
            )
        except Exception:
            log.exception(
                "Source-to-dump copy failed: source=%s message=%s dump=%s",
                message.chat_id, message.message_id, dump_id,
            )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    # Persist the user in the background; never block the welcome reply on MongoDB.
    asyncio.create_task(asyncio.to_thread(save_broadcast_user, update))
    payload = context.args[0] if context.args else ""
    if payload.startswith("getfile-"):
        title = payload[len("getfile-"):].strip()
        try:
            await message.delete()
        except Exception:
            pass
        if title:
            await context.bot.send_message(chat_id=message.chat_id, text=title)
        return
    is_owner = bool(update.effective_user and update.effective_user.id == OWNER_ID)
    await reply_text_auto(
        message,
        "<b>🎬 PERSONAL MOVIE BOT</b>\n\n"
        "<b>ನಿಮಗೆ ಯಾವುದೇ Movie ಬೇಕಿದ್ದರೂ ನಮಗೆ Message ಮಾಡಿ. ಅಥವಾ ಯಾವುದೇ ನನ್ನ ಚಾನಲ್ "
        "Doubts / ಸಮಸ್ಯೆಗಳಿದ್ದರೂ ಮುಕ್ತವಾಗಿ ಕೇಳಿ.</b>\n\n"
        "<b>ನಿಮಗೆ ಮೂವೀಸ್ ಕೊಡಲು ನಾವು ಯಾವಾಗಲೂ ಸಿದ್ಧರಿದ್ದೇವೆ! 😊</b>\n\n"
        "<b>@AirbrotherBot ❤️</b>",
        parse_mode="HTML",
        reply_markup=start_keyboard(is_owner=is_owner),
    )


async def plan_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]

    if action.startswith("qr"):
        parts = action.split(":")
        plan = parts[1] if len(parts) > 1 else ""
        if plan not in {"premium", "vip"}:
            await context.bot.send_message(chat_id=query.message.chat_id, text="ಮೊದಲು Premium ಅಥವಾ VIP plan ಆಯ್ಕೆಮಾಡಿ.")
            return
        with db_connect() as conn:
            conn.payment_requests.insert_one({
                "user_id": int(query.from_user.id),
                "plan": plan,
                "status": "awaiting_screenshot",
                "created_at": datetime.utcnow(),
            })
        qr_data = Path(__file__).with_name("payment_qr.png").read_bytes()
        qr_file = io.BytesIO(qr_data)
        qr_file.name = "payment_qr.png"
        await context.bot.send_photo(
                chat_id=query.message.chat_id,
                photo=qr_file,
                caption=(
                    "<b>💳 PAYMENT QR CODE | ಪೇಮೆಂಟ್ QR ಕೋಡ್</b>\n\n"
                    "Scan the QR code to pay. – ಪಾವತಿಸಲು QR ಕೋಡ್ ಸ್ಕ್ಯಾನ್ ಮಾಡಿ.\n"
                    "<b>UPI ID:</b> <code>BHARATPE2L0Q0H1M2C59243@unitype</code>\n\n"
                    "After payment, send the screenshot to this bot. The admin will verify it and activate your plan for 30 days.\n"
                    "ಪೇಮೆಂಟ್ ಮಾಡಿದ ನಂತರ ಸ್ಕ್ರೀನ್‌ಶಾಟ್ ಅನ್ನು ಬಾಟ್‌ಗೆ ಕಳುಹಿಸಿ. ಅಡ್ಮಿನ್ ಪರಿಶೀಲಿಸಿದ ನಂತರ ನಿಮ್ಮ ಪ್ಲಾನ್ 30 ದಿನಗಳವರೆಗೆ ಆಕ್ಟಿವೇಟ್ ಆಗುತ್ತದೆ."
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⬅️ Back", callback_data="plan:home", style="danger")]
                ]),
            )
        return

    if action == "home":
        is_owner = query.from_user.id == OWNER_ID
        await query.edit_message_text(
            "<b>🎬 PERSONAL MOVIE BOT</b>\n\n"
            "<b>ನಿಮಗೆ ಯಾವುದೇ Movie ಬೇಕಿದ್ದರೂ ನಮಗೆ Message ಮಾಡಿ. ಅಥವಾ ಯಾವುದೇ ನನ್ನ ಚಾನಲ್ "
            "Doubts / ಸಮಸ್ಯೆಗಳಿದ್ದರೂ ಮುಕ್ತವಾಗಿ ಕೇಳಿ.</b>\n\n"
            "<b>ನಿಮಗೆ ಮೂವೀಸ್ ಕೊಡಲು ನಾವು ಯಾವಾಗಲೂ ಸಿದ್ಧರಿದ್ದೇವೆ! 😊</b>\n\n"
            "<b>@AirbrotherBot ❤️</b>",
            parse_mode="HTML",
            reply_markup=start_keyboard(is_owner=is_owner),
        )
        return

    plans = {
        "free": (
            "<b>🎬 FREE PLAN | ಉಚಿತ ಪ್ಲಾನ್</b>\n\n"
            "<b>• Movie Search – ಸಿನಿಮಾ ಹುಡುಕಾಟ\n"
            "• Movie Suggestions – ಸಿನಿಮಾ ಸಲಹೆಗಳು\n"
            "• Movie Details – ಸಿನಿಮಾ ವಿವರಗಳು\n"
            "• Existing Shortlink Download Service – ಈಗಿರುವ ಶಾರ್ಟ್‌ಲಿಂಕ್ ಡೌನ್‌ಲೋಡ್ ಸೇವೆ\n\n"
            "Price: FREE – ಬೆಲೆ: ಉಚಿತ</b>"
        ),
        "premium": (
            "<b>⭐ PREMIUM PLAN | ಪ್ರೀಮಿಯಂ ಪ್ಲಾನ್</b>\n\n"
            "<b>• Direct Files From Bot – ಬಾಟ್‌ನಿಂದ ನೇರವಾಗಿ ಫೈಲ್ಸ್\n"
            "• No Shortlink – ಶಾರ್ಟ್‌ಲಿಂಕ್ ಇರುವುದಿಲ್ಲ\n\n"
            "Validity: 30 Days – ಅವಧಿ: 30 ದಿನಗಳು\n"
            "Price: ₹30 – ಬೆಲೆ: ₹30</b>\n\n"
            "<b>UPI ID:</b> <code>BHARATPE2L0Q0H1M2C59243@unitype</code>\n\n"
            "<b>Click Payment QR to scan and pay. – QR ಸ್ಕ್ಯಾನ್ ಮಾಡಿ ಪಾವತಿಸಿ.\n"
            "Payment ಮಾಡಿದ ನಂತರ Screenshot ಅನ್ನು Bot‌ಗೆ ಕಳುಹಿಸಿ.\n"
            "ಪಾವತಿ ಮಾಡಿದ ನಂತರ ಸ್ಕ್ರೀನ್‌ಶಾಟ್ ಅನ್ನು ಬಾಟ್‌ಗೆ ಕಳುಹಿಸಿ.</b>"
        ),
        "vip": (
            "<b>👑 VIP PLAN | ವಿಐಪಿ ಪ್ಲಾನ್</b>\n\n"
            "<b>• Direct Files From Admin – ಅಡ್ಮಿನ್‌ನಿಂದ ನೇರವಾಗಿ ಫೈಲ್ಸ್\n"
            "• Priority Movie Requests – ಮೂವಿ ರಿಕ್ವೆಸ್ಟ್‌ಗಳಿಗೆ ಮೊದಲ ಆದ್ಯತೆ\n\n"
            "Validity: 30 Days – ಅವಧಿ: 30 ದಿನಗಳು\n"
            "Price: ₹50 – ಬೆಲೆ: ₹50</b>\n\n"
            "<b>UPI ID:</b> <code>BHARATPE2L0Q0H1M2C59243@unitype</code>\n\n"
            "<b>Click Payment QR to scan and pay. – QR ಸ್ಕ್ಯಾನ್ ಮಾಡಿ ಪಾವತಿಸಿ.\n"
            "Payment ಮಾಡಿದ ನಂತರ Screenshot ಅನ್ನು Bot‌ಗೆ ಕಳುಹಿಸಿ.\n"
            "ಪಾವತಿ ಮಾಡಿದ ನಂತರ ಸ್ಕ್ರೀನ್‌ಶಾಟ್ ಅನ್ನು ಬಾಟ್‌ಗೆ ಕಳುಹಿಸಿ.</b>"
        ),
    }
    if action not in plans:
        return
    await query.edit_message_text(
        plans[action],
        parse_mode="HTML",
        reply_markup=plan_keyboard(action),
    )


async def _send_movie_suggestions_background(message, query, context, movie_found):
    """Load supplementary suggestions after the primary movie result has been delivered."""
    pending_key = f"movie_suggestions:{message.chat_id}"
    try:
        matches = await find_matching_titles(query)
        if matches:
            context.user_data[pending_key] = matches
            await show_title_suggestions(message, query, matches=matches)
            return
        context.user_data.pop(pending_key, None)
        if not movie_found:
            sent = await relay_private_message(message, context)
            if not sent:
                await reply_text_auto(
                    message,
                    "ಹತ್ತಿರದ Movie / Web Series ಹೆಸರು ಸಿಗಲಿಲ್ಲ.\nNo close matching titles found.",
                )
    except Exception:
        log.exception("Background movie suggestions failed for query=%r", query)
        if not movie_found:
            await reply_text_auto(message, "Movie search ಈಗ ಲಭ್ಯವಿಲ್ಲ. ಸ್ವಲ್ಪ ಸಮಯದ ನಂತರ ಪ್ರಯತ್ನಿಸಿ.")


async def process_movie_query(message, query, context):
    """Send the movie result first and queue suggestions without holding up later updates."""
    # The direct title search is much smaller than the full suggestions catalogue.
    movie_found = await show_movie(message, query, confirmed=True)
    context.application.create_task(
        _send_movie_suggestions_background(message, query, context, bool(movie_found)),
        update=None,
        name="movie-suggestions",
    )
    return True


async def private_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or not message.text:
        return

    pending_photo = context.user_data.get("pending_photo_link")
    if pending_photo:
        link = message.text.strip()
        if not link.startswith(("https://", "http://", "t.me/")):
            await reply_text_auto(message, "ಸರಿಯಾದ Link ಕಳುಹಿಸಿ.")
            return
        caption = f'{pending_photo["title"]}\n\n{link}'
        try:
            await context.bot.send_photo(
                chat_id=message.chat_id,
                photo=pending_photo["photo_id"],
                caption=caption,
            )
        except Exception:
            log.exception("Photo + caption link delivery failed")
            await reply_text_auto(message, "Photo ಅನ್ನು ಹೊಸ Caption ಜೊತೆ ಕಳುಹಿಸಲು ಸಾಧ್ಯವಾಗಲಿಲ್ಲ.")
            return
        finally:
            context.user_data.pop("pending_photo_link", None)
        return

    query = message.text.strip()
    language_reply = movie_name_script_reply(query)
    if language_reply:
        await reply_text_auto(message, language_reply, parse_mode="HTML")
        return
    if len(query) < 2 or len(query) > 100:
        return
    try:
        handled = await process_movie_query(message, query, context)
        if not handled:
            sent = await relay_private_message(message, context)
            if not sent:
                await reply_text_auto(message, "ಹತ್ತಿರದ Movie / Web Series ಹೆಸರು ಸಿಗಲಿಲ್ಲ.\nNo close matching titles found.")
    except httpx.HTTPStatusError as exc:
        log.warning("TMDB request failed with HTTP %s", exc.response.status_code)
        await reply_text_auto(message, "TMDB search ಈಗ ಲಭ್ಯವಿಲ್ಲ. ಸ್ವಲ್ಪ ಸಮಯದ ನಂತರ ಪ್ರಯತ್ನಿಸಿ.")
    except Exception as exc:
        log.exception("Movie lookup failed")
        await reply_text_auto(message, "ಕ್ಷಮಿಸಿ, Movie details ಹುಡುಕಲು ಸಾಧ್ಯವಾಗಲಿಲ್ಲ.")


async def group_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Groups are suggestion-only: never reveal poster or full movie details."""
    message = update.effective_message
    if not message or not message.text:
        return
    query = message.text.strip()
    if len(query) < 3 or len(query) > 90 or len(query.split()) > 8 or query.startswith("/"):
        return
    try:
        matches = await find_matching_titles(query)
        if matches:
            await show_title_suggestions(message, query)
    except Exception:
        log.exception("Group TMDB title suggestion failed")


async def group_suggestion_list_save(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Save multi-line title/year lists posted in groups into the suggestion database."""
    message = update.effective_message
    if not message or not message.text or "\n" not in message.text:
        return
    try:
        saved_count = save_suggestion_post(message)
        if saved_count:
            log.info(
                "Group suggestion titles saved: count=%s chat=%s message=%s",
                saved_count, message.chat_id, message.message_id,
            )
            await reply_text_auto(
                message,
                f"✅ {saved_count} Movie names Suggestion Databaseಗೆ save ಆಗಿವೆ.",
                reply_to_message_id=message.message_id,
            )
        else:
            log.info(
                "No title/year entries found in group list: chat=%s message=%s",
                message.chat_id, message.message_id,
            )
    except Exception:
        log.exception("Could not save group suggestion list")


async def health_check(reader, writer):
    try:
        await reader.readuntil(b"\r\n\r\n")
        body = b"Personal-clone Telegram bot is running"
        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"Connection: close\r\n\r\n"
            + body
        )
        writer.write(response)
        await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError, BrokenPipeError):
        # Render health probes may disconnect before sending a complete HTTP request.
        # This is a normal client disconnect, not an application failure.
        pass
    except Exception:
        log.exception("Health check failed")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, BrokenPipeError):
            pass


async def start_health_server(app):
    port = int(os.getenv("PORT", "10000"))
    server = await asyncio.start_server(health_check, "0.0.0.0", port)
    app.bot_data["health_server"] = server
    app.bot_data["health_server_task"] = asyncio.create_task(server.serve_forever())
    log.info("Health server listening on 0.0.0.0:%s", port)


async def live_forward_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Copy source-channel files to destination with only the original filename as caption."""
    message = update.channel_post
    if not message or message.chat_id != LIVE_FORWARD_SOURCE_CHANNEL_ID:
        return

    media = message.document or message.video or message.audio or message.animation
    if not media or not getattr(media, "file_name", None):
        log.info(
            "Live channel relay skipped: no filename source=%s message=%s",
            LIVE_FORWARD_SOURCE_CHANNEL_ID,
            message.message_id,
        )
        return

    file_name = media.file_name
    try:
        copied = await context.bot.copy_message(
            chat_id=LIVE_FORWARD_DESTINATION_CHANNEL_ID,
            from_chat_id=LIVE_FORWARD_SOURCE_CHANNEL_ID,
            message_id=message.message_id,
            caption=file_name,
            parse_mode=None,
        )
        log.info(
            "Live channel file copy succeeded: filename=%s source=%s message=%s destination=%s copied_message=%s",
            file_name,
            LIVE_FORWARD_SOURCE_CHANNEL_ID,
            message.message_id,
            LIVE_FORWARD_DESTINATION_CHANNEL_ID,
            copied.message_id,
        )
    except Exception:
        log.exception(
            "Live channel file copy failed: source=%s message=%s destination=%s",
            LIVE_FORWARD_SOURCE_CHANNEL_ID,
            message.message_id,
            LIVE_FORWARD_DESTINATION_CHANNEL_ID,
        )


async def application_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Log update-processing failures without leaving them unhandled."""
    log.error("Unhandled Telegram update exception", exc_info=context.error)


async def startup_notify(app):
    await start_health_server(app)
    try:
        sent = await app.bot.send_message(chat_id=OWNER_ID, text="I'm.alive sir 🤓")
        schedule_auto_delete(sent, app.bot)
        log.info("Startup notification sent to owner")
    except Exception as exc:
        log.warning("Startup notification failed (%s)", type(exc).__name__)


def main():
    missing = []
    if not TOKEN:
        missing.append("BOT_TOKEN")
    if not MONGODB_URI:
        missing.append("MONGODB_URI")
    if missing:
        raise SystemExit("Missing configuration: " + ", ".join(missing))
    app = ApplicationBuilder().token(TOKEN).post_init(startup_notify).post_shutdown(close_http_client).build()
    app.add_error_handler(application_error_handler)
    # React to every new PM, group/supergroup message and channel post.
    # Keep these in a separate early handler group so later bot handlers still run.
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, live_forward_channel_post), group=-4)
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, source_dump_channel_post), group=-5)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, log_private_message), group=-3)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, react_to_message), group=-2)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, react_to_message), group=-2)
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, react_to_message), group=-2)
    app.add_handler(CommandHandler("ai", ai_command))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("fs", fs_command))
    app.add_handler(CommandHandler("mdb", mdb_command))
    app.add_handler(CommandHandler("invite", invite_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("payments", payments_command))
    app.add_handler(CommandHandler("approve", approve_payment_command))
    app.add_handler(CommandHandler("reject", reject_payment_command))
    app.add_handler(CommandHandler("premium", premium_status_command))
    app.add_handler(CommandHandler("revoke", revoke_premium_command))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, track_group), group=-6)
    app.add_handler(ChatMemberHandler(track_bot_membership, ChatMemberHandler.MY_CHAT_MEMBER), group=-6)
    app.add_handler(CommandHandler("broadcast", broadcast_command))
    app.add_handler(CommandHandler("delbroadcast", delbroadcast_command))
    app.add_handler(CallbackQueryHandler(plan_callback, pattern=r"^plan:"))
    app.add_handler(CallbackQueryHandler(fs_callback, pattern=r"^fs:"))
    app.add_handler(CallbackQueryHandler(source_dump_callback, pattern=r"^sd:"))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.FORWARDED, accept_source_forward), group=-1)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, private_reply))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.PHOTO, payment_screenshot), group=0)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.TEXT & ~filters.COMMAND, private_non_text))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.REPLY, source_discussion_reply), group=-1)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, group_check), group=0)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, group_suggestion_list_save), group=1)
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, source_channel_reply))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, pm_log_channel_reply), group=-1)
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, movie_database_channel_post), group=1)
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, suggestion_database_channel_post), group=2)
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, movie_ott_update_channel_post), group=3)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()