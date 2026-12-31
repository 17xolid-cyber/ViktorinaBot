import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import html
import json
import os
import random
import re
from urllib.parse import parse_qsl, urlparse, urlunparse, urlencode
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, WebAppInfo
from dotenv import load_dotenv

try:
  import asyncpg
except ImportError:
  asyncpg = None

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else 0
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
CARD_NUMBER = os.getenv("CARD_NUMBER", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip().rstrip("/")

bot = Bot(token=TOKEN)
dp = Dispatcher()

DATA_DIR = os.getenv("DATA_DIR", "").strip()
if DATA_DIR:
  os.makedirs(DATA_DIR, exist_ok=True)


def _data_path(filename: str) -> str:
  return os.path.join(DATA_DIR, filename) if DATA_DIR else filename


STATE_FILE = _data_path("games_state.json")
TEMP_STATE_FILE = _data_path("games_state.tmp")
ACCESS_FILE = _data_path("chats_access.json")
TEMP_ACCESS_FILE = _data_path("chats_access.tmp")

GLOBAL_EXCLUDED_FILE = _data_path("global_excluded.json")
TEMP_GLOBAL_EXCLUDED_FILE = _data_path("global_excluded.tmp")

BLACKLIST_FILE = _data_path("blacklisted_chats.json")
TEMP_BLACKLIST_FILE = _data_path("blacklisted_chats.tmp")
BLACKLIST_NOTICE_TEXT = (
    "Guruhingiz Diniy Viktorina Bot'ning qora ro'yxatiga kiritildi"
)

BROADCASTS_FILE = _data_path("broadcasts_history.json")
TEMP_BROADCASTS_FILE = _data_path("broadcasts_history.tmp")

TASHKENT_TZ = timezone(timedelta(hours=5))

db_pool = None
games = {}
chat_access = {}
RECEIPTS_FILE = _data_path("receipts_history.json")
TEMP_RECEIPTS_FILE = _data_path("receipts_history.tmp")
pending_receipts = {}
pending_buyers = {}
receipts_history: list[dict] = []
global_excluded_users: set[int] = set()
blacklisted_chats: set[int] = set()
broadcasts_history: list[dict] = []
broadcast_msg_index: dict[tuple[int, int], tuple[int, int | None]] = {}

TARIFFS = {
    "15d": {"label": "15 kunga", "days": 15, "price": "12 000 so'm", "price_num": 12000, "is_monthly": True},
    "1m": {"label": "1 oyga", "days": 30, "price": "20 000 so'm", "price_num": 20000, "is_monthly": True},
    "2m": {"label": "2 oyga", "days": 60, "price": "35 000 so'm", "price_num": 35000, "is_monthly": True},
    "3m": {"label": "3 oyga", "days": 90, "price": "50 000 so'm", "price_num": 50000, "is_monthly": True},
}

FRIDAY_PROMO_TEXT = (
    "🕌✨ <b>JUMA MUBORAK! BUGUN MAXSUS JUMA AKSIYASI!</b> ✨🕌\n\n"
    "🔥 Faqat bugun barcha tariflarga <b>50% CHEGIRMA</b> va ustiga <b>+5 KUN BONUS</b>!\n"
    "📦 (15 kunlik, 1 oylik, 2 oylik, 3 oylik — barchasiga!)\n\n"
    "⚡ <b>Qanday faollashtiriladi?</b>\n"
    "1️⃣ Botni guruhingizga qo'shing va admin huquqini bering ✅\n"
    "2️⃣ Guruhda yoki botda /start buyrug'ini bering 🚀\n"
    "3️⃣ Tarifni <b>50% chegirmada</b> oling va <b>+5 kun bonus</b>ga ega bo'ling 🎁\n\n"
    "⏳🔥 <i>Aksiya faqat bugun Juma kuni amal qiladi — ulgurib qoling!</i>\n"
    "♻️✨ <i>Tariflarni avvalroq sotib olgan guruhlar ham aksiyadan foydalanishi mumkin!</i>"
)


def is_friday_tashkent(now_dt: datetime | None = None) -> bool:
  """Toshkent vaqti bilan hozir Juma kuni (weekday == 4) ekanligini tekshiradi."""
  current = now_dt.astimezone(TASHKENT_TZ) if now_dt else datetime.now(TASHKENT_TZ)
  return current.weekday() == 4


def _format_uzs_amount(amount: int) -> str:
  return f"{amount:,}".replace(",", " ") + " so'm"


def get_effective_tariff(code: str, now_dt: datetime | None = None) -> dict | None:
  """Juma kuni tariflar uchun 50% chegirma va +5 kun bonusni hisoblab beradi."""
  base = TARIFFS.get(code)
  if not base:
    return None
  friday_active = is_friday_tashkent(now_dt) and bool(base.get("is_monthly", False))
  base_days = int(base["days"])
  base_price_num = int(base["price_num"])
  if friday_active:
    eff_days = base_days + 5
    eff_price_num = base_price_num // 2
    eff_price = _format_uzs_amount(eff_price_num)
    return {
        "code": code,
        "label": base["label"],
        "base_days": base_days,
        "days": eff_days,
        "bonus_days": 5,
        "base_price": base["price"],
        "price": eff_price,
        "price_num": eff_price_num,
        "is_monthly": True,
        "is_friday_promo": True,
    }
  return {
      "code": code,
      "label": base["label"],
      "base_days": base_days,
      "days": base_days,
      "bonus_days": 0,
      "base_price": base["price"],
      "price": base["price"],
      "price_num": base_price_num,
      "is_monthly": bool(base.get("is_monthly", False)),
      "is_friday_promo": False,
  }


CYR_TO_LAT = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "yo",
    "ж": "j",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "x",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "shch",
    "ъ": "",
    "ы": "i",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
    "ў": "o'",
    "қ": "q",
    "ғ": "g'",
    "ҳ": "h",
}

NUMBER_ALIASES = {
    "0": "nol",
    "1": "bir",
    "2": "ikki",
    "3": "uch",
    "4": "to'rt",
    "5": "besh",
    "6": "olti",
    "7": "yetti",
    "8": "sakkiz",
    "9": "to'qqiz",
    "10": "o'n",
    "114": "bir yuz o'n to'rt",
}

HONORIFIC_PATTERNS = [
    r"\balayhissalom\b",
    r"\balayhis[\s\-]*salom\b",
    r"\balayhi[\s\-]*as[\s\-]*salom\b",
    r"\ba\.?\s*s\.?\b",
    r"\bpayg'?ambar(?:i)?(?:imiz)?\b",
    r"\broziyallohu[\s\-]*anhu(?:mo)?\b",
    r"\brodiyallohu[\s\-]*anhu(?:mo)?\b",
    r"\broziyallohu[\s\-]*anho\b",
    r"\brodiyallohu[\s\-]*anho\b",
    r"\broziyallohu[\s\-]*anhum\b",
    r"\brodiyallohu[\s\-]*anhum\b",
    r"\br\.?\s*a\.?\b",
    r"\bsahoba(?:si)?\b",
]


def cyrillic_to_latin(text: str) -> str:
  return "".join(CYR_TO_LAT.get(ch, ch) for ch in text)


def strip_honorifics(text: str) -> str:
  cleaned = text
  for pattern in HONORIFIC_PATTERNS:
    cleaned = re.sub(pattern, " ", cleaned, flags=re.IGNORECASE)
  cleaned = re.sub(r"[.,!?()\"«»“”]+", " ", cleaned)
  return " ".join(cleaned.split()).strip()


def normalize_answer(text: str) -> set[str]:
  cleaned = cyrillic_to_latin(text.lower().strip())
  cleaned = (
      cleaned.replace("’", "'")
      .replace("‘", "'")
      .replace("`", "'")
      .replace("ʻ", "'")
  )
  cleaned = " ".join(cleaned.split())

  variants = {cleaned}

  without_honorifics = strip_honorifics(cleaned)
  if without_honorifics:
    variants.add(without_honorifics)

  base_for_suffix = without_honorifics if without_honorifics else cleaned
  words = base_for_suffix.split()
  if len(words) > 1 and words[-1] in {"ta", "tasi", "donasi", "nafar"}:
    no_suffix = " ".join(words[:-1])
    variants.add(no_suffix)
  else:
    no_suffix = base_for_suffix

  for num, word in NUMBER_ALIASES.items():
    if no_suffix == num:
      variants.add(word)
      variants.add(f"{word} ta")
    elif no_suffix == word:
      variants.add(num)
      variants.add(f"{num} ta")

  return {v.strip() for v in variants if v.strip()}


def get_display_name(user: types.User | None) -> str:
  if not user:
    return "O'yinchi"
  for candidate in (user.full_name, user.first_name, user.username):
    if candidate and candidate.strip():
      return candidate.strip()
  return "O'yinchi"


def format_mention_html(user_id: int, data: dict) -> str:
  username = str(data.get("username") or "").strip().lstrip("@")
  name = html.escape(str(data.get("name") or "O'yinchi"))
  if username:
    return f"@{html.escape(username)}"
  if user_id:
    return f'<a href="tg://user?id={user_id}">{name}</a>'
  return name


def format_admin_profile_link_html(user_id: int, data: dict) -> str:
  """Faqat admin (siz) uchun foydalanuvchi profiliga havola qaytaradi."""
  name = html.escape(str(data.get("name") or "Foydalanuvchi"))
  username = str(data.get("username") or "").strip().lstrip("@")
  if user_id:
    label = f"{name} (@{html.escape(username)})" if username else name
    return f'<a href="tg://user?id={user_id}">{label}</a>'
  if username:
    return f"@{html.escape(username)}"
  return name


def build_user_data(user: types.User | None) -> dict:
  if not user:
    return {"id": 0, "name": "O'yinchi", "username": ""}
  return {
      "id": user.id,
      "name": get_display_name(user),
      "username": (user.username or "").strip().lstrip("@"),
  }


def format_scores_text(
    scores: dict,
    title: str = "Ayni vaqtdagi natijalar 📊:",
    mention_all: bool = False,
    winner_id: int | None = None,
) -> str:
  if not scores:
    return "Bu guruhda hozircha hech kim ball to'plagani yo'q."
  visible_items = [
      (uid, data)
      for uid, data in scores.items()
      if isinstance(data, dict) and not data.get("hidden_in_group", False)
  ]
  if not visible_items:
    return "Bu guruhda hozircha hech kim ball to'plagani yo'q."
  sorted_scores = sorted(
      visible_items, key=lambda item: item[1]["score"], reverse=True
  )
  lines = [f"{html.escape(title)}\n"]
  for idx, (uid, data) in enumerate(sorted_scores, start=1):
    medal = (
        "🥇 "
        if idx == 1
        else ("🥈 " if idx == 2 else ("🥉 " if idx == 3 else "🎖️ "))
    )
    if mention_all:
      player_label = format_mention_html(uid, data)
    elif winner_id is not None and uid == winner_id:
      player_label = format_mention_html(uid, data)
    else:
      player_label = html.escape(str(data.get("name") or "O'yinchi"))
    lines.append(f"{medal}{player_label} — {data['score']} ball")
  return "\n".join(lines)


def format_question_text(question_text: str) -> str:
  safe_q = html.escape(str(question_text).strip())
  return (
      "🌸 🌸  𝚂 𝙰 𝚅 𝙾 𝙻  🌸 🌸\n\n"
      f"{safe_q}\n\n"
      "P.s: Agarda savolga javob topa olmasangiz /next buyrug'i yordamida"
      " keyingi savolga o'tishingiz mumkin."
  )


def _clean_db_url_and_ssl(url: str) -> tuple[str, str | bool, str]:
  cleaned = url.strip().strip('"').strip("'")
  parsed = urlparse(cleaned)
  query_pairs = [
      (k, v)
      for k, v in parse_qsl(parsed.query, keep_blank_values=True)
      if k.lower() not in {"channel_binding", "sslmode"}
  ]
  ssl_mode_vals = [
      v.lower()
      for k, v in parse_qsl(parsed.query, keep_blank_values=True)
      if k.lower() == "sslmode"
  ]
  host = (parsed.hostname or "").lower()
  port = parsed.port or 5432
  host_label = f"{host}:{port}" if host else "unknown"

  use_ssl: str | bool = False
  if "aivencloud.com" in host or any(
      m in {"require", "verify-ca", "verify-full"} for m in ssl_mode_vals
  ):
    use_ssl = "require"

  new_query = urlencode(query_pairs)
  dsn = urlunparse(parsed._replace(query=new_query))
  return dsn, use_ssl, host_label


async def _send_with_flood_retry(coro_factory, max_retries: int = 2):
  for attempt in range(max_retries + 1):
    try:
      return await coro_factory()
    except TelegramRetryAfter as exc:
      if attempt >= max_retries:
        raise
      await asyncio.sleep(float(exc.retry_after) + 0.5)



def _rebuild_broadcast_index() -> None:
  broadcast_msg_index.clear()
  for b in broadcasts_history:
    bid = int(b.get("id") or 0)
    if not bid:
      continue
    for t in b.get("targets", []):
      cid = int(t.get("chat_id") or 0)
      mid = int(t.get("message_id") or 0)
      if cid and mid:
        broadcast_msg_index[(cid, mid)] = (bid, None)
    for r in b.get("replies", []):
      cid = int(r.get("chat_id") or 0)
      mid = int(r.get("message_id") or 0)
      rid = int(r.get("id") or 0)
      if cid and mid:
        broadcast_msg_index[(cid, mid)] = (bid, rid)


def load_broadcasts_from_json() -> list[dict]:
  if not os.path.exists(BROADCASTS_FILE):
    return []
  try:
    with open(BROADCASTS_FILE, "r", encoding="utf-8") as f:
      raw = json.load(f)
    return raw if isinstance(raw, list) else []
  except (json.JSONDecodeError, OSError, ValueError):
    return []


def save_broadcasts_to_json() -> None:
  try:
    with open(TEMP_BROADCASTS_FILE, "w", encoding="utf-8") as f:
      json.dump(broadcasts_history[:100], f, ensure_ascii=False, indent=2)
      f.flush()
      os.fsync(f.fileno())
    os.replace(TEMP_BROADCASTS_FILE, BROADCASTS_FILE)
  except OSError:
    pass


async def init_broadcasts_tables() -> None:
  if not db_pool:
    return
  try:
    async with db_pool.acquire() as conn:
      await conn.execute("""
          CREATE TABLE IF NOT EXISTS broadcasts (
              id BIGSERIAL PRIMARY KEY,
              mode TEXT NOT NULL DEFAULT 'all',
              preview_text TEXT NOT NULL DEFAULT '',
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
          );
      """)
      await conn.execute("""
          CREATE TABLE IF NOT EXISTS broadcast_targets (
              id BIGSERIAL PRIMARY KEY,
              broadcast_id BIGINT NOT NULL REFERENCES broadcasts(id) ON DELETE CASCADE,
              chat_id BIGINT NOT NULL,
              message_id BIGINT NOT NULL,
              UNIQUE (chat_id, message_id)
          );
      """)
      await conn.execute("""
          CREATE TABLE IF NOT EXISTS broadcast_replies (
              id BIGSERIAL PRIMARY KEY,
              broadcast_id BIGINT NOT NULL REFERENCES broadcasts(id) ON DELETE CASCADE,
              chat_id BIGINT NOT NULL,
              message_id BIGINT NOT NULL,
              reply_to_message_id BIGINT NULL,
              parent_reply_id BIGINT NULL,
              user_id BIGINT NOT NULL DEFAULT 0,
              user_name TEXT NOT NULL DEFAULT '',
              username TEXT NOT NULL DEFAULT '',
              text TEXT NOT NULL DEFAULT '',
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
          );
      """)
  except Exception as exc:
    print(f"DB ERROR in init_broadcasts_tables: {exc}")


async def load_broadcasts_async() -> list[dict]:
  json_items = load_broadcasts_from_json()
  if not db_pool:
    _rebuild_broadcast_index()
    return json_items
  try:
    async with db_pool.acquire() as conn:
      b_rows = await conn.fetch(
          "SELECT id, mode, preview_text, created_at FROM broadcasts ORDER BY id DESC LIMIT 100"
      )
      if not b_rows:
        _rebuild_broadcast_index()
        return json_items
      bids = [int(r["id"]) for r in b_rows]
      t_rows = await conn.fetch(
          "SELECT broadcast_id, chat_id, message_id FROM broadcast_targets WHERE broadcast_id = ANY($1::bigint[])",
          bids,
      )
      r_rows = await conn.fetch(
          """
          SELECT id, broadcast_id, chat_id, message_id, reply_to_message_id,
                 parent_reply_id, user_id, user_name, username, text, created_at
          FROM broadcast_replies
          WHERE broadcast_id = ANY($1::bigint[])
          ORDER BY id ASC
          """,
          bids,
      )
    targets_map: dict[int, list[dict]] = {bid: [] for bid in bids}
    for t in t_rows:
      targets_map[int(t["broadcast_id"])].append({
          "chat_id": int(t["chat_id"]),
          "message_id": int(t["message_id"]),
      })
    replies_map: dict[int, list[dict]] = {bid: [] for bid in bids}
    for r in r_rows:
      dt = r["created_at"]
      replies_map[int(r["broadcast_id"])].append({
          "id": int(r["id"]),
          "chat_id": int(r["chat_id"]),
          "message_id": int(r["message_id"]),
          "reply_to_message_id": int(r["reply_to_message_id"]) if r["reply_to_message_id"] else None,
          "parent_reply_id": int(r["parent_reply_id"]) if r["parent_reply_id"] else None,
          "user_id": int(r["user_id"]),
          "user_name": str(r["user_name"] or "Foydalanuvchi"),
          "username": str(r["username"] or ""),
          "text": str(r["text"] or ""),
          "created_at": dt.astimezone(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M") if dt else "",
      })
    result = []
    for b in b_rows:
      bid = int(b["id"])
      dt = b["created_at"]
      result.append({
          "id": bid,
          "mode": str(b["mode"] or "all"),
          "preview_text": str(b["preview_text"] or ""),
          "created_at": dt.astimezone(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M") if dt else "",
          "targets": targets_map.get(bid, []),
          "replies": replies_map.get(bid, []),
      })
    return result
  except Exception as exc:
    print(f"DB ERROR in load_broadcasts_async: {exc}")
    return json_items


async def create_broadcast_record(
    mode: str,
    preview_text: str,
    targets: list[tuple[int, int]],
) -> int:
  now_str = datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M")
  bid = int(datetime.now(timezone.utc).timestamp() * 1000)
  target_dicts = [{"chat_id": int(c), "message_id": int(m)} for c, m in targets]

  if db_pool:
    try:
      async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO broadcasts (mode, preview_text) VALUES ($1, $2) RETURNING id, created_at",
            mode,
            preview_text[:500],
        )
        if row:
          bid = int(row["id"])
          now_str = row["created_at"].astimezone(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M")
        for c, m in targets:
          await conn.execute(
              """
              INSERT INTO broadcast_targets (broadcast_id, chat_id, message_id)
              VALUES ($1, $2, $3)
              ON CONFLICT (chat_id, message_id) DO UPDATE SET broadcast_id = EXCLUDED.broadcast_id
              """,
              bid, int(c), int(m),
          )
    except Exception as exc:
      print(f"DB ERROR in create_broadcast_record: {exc}")

  record = {
      "id": bid,
      "mode": mode,
      "preview_text": preview_text[:500],
      "created_at": now_str,
      "targets": target_dicts,
      "replies": [],
  }
  broadcasts_history.insert(0, record)
  del broadcasts_history[100:]
  save_broadcasts_to_json()
  _rebuild_broadcast_index()
  return bid


async def capture_broadcast_reply(message: types.Message) -> None:
  """E'longa yoki uning reply'iga yozilgan xabarlarni (jumladan maxfiy guruhlarda) saqlaydi."""
  if message.chat.type == "private":
    return
  reply_to = message.reply_to_message
  if not reply_to:
    return

  parent_key = (int(message.chat.id), int(reply_to.message_id))
  matched = broadcast_msg_index.get(parent_key)
  if not matched:
    return

  bid, parent_reply_id = matched
  if message.sender_chat and not message.from_user:
    uid = int(message.sender_chat.id)
    uname_disp = (message.sender_chat.title or message.sender_chat.username or "Kanal").strip()
    username = (message.sender_chat.username or "").strip().lstrip("@")
  else:
    uid = int(message.from_user.id) if message.from_user else 0
    uname_disp = get_display_name(message.from_user)
    username = (message.from_user.username or "").strip().lstrip("@") if message.from_user else ""

  text_val = (message.text or message.caption or "[Media xabar]").strip()
  now_str = datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M")
  rid = int(datetime.now(timezone.utc).timestamp() * 1000000)

  if db_pool:
    try:
      async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO broadcast_replies
                (broadcast_id, chat_id, message_id, reply_to_message_id, parent_reply_id,
                 user_id, user_name, username, text)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            RETURNING id, created_at
            """,
            bid,
            int(message.chat.id),
            int(message.message_id),
            int(reply_to.message_id),
            parent_reply_id,
            uid,
            uname_disp,
            username,
            text_val[:1000],
        )
        if row:
          rid = int(row["id"])
          now_str = row["created_at"].astimezone(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M")
    except Exception as exc:
      print(f"DB ERROR in capture_broadcast_reply: {exc}")

  reply_item = {
      "id": rid,
      "chat_id": int(message.chat.id),
      "message_id": int(message.message_id),
      "reply_to_message_id": int(reply_to.message_id),
      "parent_reply_id": parent_reply_id,
      "user_id": uid,
      "user_name": uname_disp,
      "username": username,
      "text": text_val[:1000],
      "created_at": now_str,
  }

  for b in broadcasts_history:
    if int(b.get("id") or 0) == bid:
      b.setdefault("replies", []).append(reply_item)
      break

  broadcast_msg_index[(int(message.chat.id), int(message.message_id))] = (bid, rid)
  save_broadcasts_to_json()


def build_reply_tree(replies: list[dict]) -> list[dict]:
  by_id: dict[int, dict] = {}
  roots: list[dict] = []
  for r in replies:
    node = dict(r)
    node["group_title"] = str(
        chat_access.get(int(r.get("chat_id") or 0), {}).get("title")
        or f"Guruh ({r.get('chat_id')})"
    )
    node["children"] = []
    by_id[int(node["id"])] = node

  for r in replies:
    node = by_id[int(r["id"])]
    pid = r.get("parent_reply_id")
    if pid and int(pid) in by_id:
      by_id[int(pid)]["children"].append(node)
    else:
      roots.append(node)
  return roots


def load_receipts_from_json() -> list[dict]:
  if not os.path.exists(RECEIPTS_FILE):
    return []
  try:
    with open(RECEIPTS_FILE, "r", encoding="utf-8") as f:
      raw = json.load(f)
    return raw if isinstance(raw, list) else []
  except (json.JSONDecodeError, OSError, ValueError):
    return []


def save_receipts_to_json() -> None:
  try:
    with open(TEMP_RECEIPTS_FILE, "w", encoding="utf-8") as f:
      json.dump(receipts_history[-200:], f, ensure_ascii=False, indent=2)
      f.flush()
      os.fsync(f.fileno())
    os.replace(TEMP_RECEIPTS_FILE, RECEIPTS_FILE)
  except OSError:
    pass


async def init_receipts_table() -> None:
  if not db_pool:
    return
  try:
    async with db_pool.acquire() as conn:
      await conn.execute("""
          CREATE TABLE IF NOT EXISTS payment_receipts (
              id BIGSERIAL PRIMARY KEY,
              user_id BIGINT NOT NULL,
              user_name TEXT NOT NULL DEFAULT '',
              username TEXT NOT NULL DEFAULT '',
              chat_id BIGINT NOT NULL DEFAULT 0,
              tariff_text TEXT NOT NULL DEFAULT '',
              days INTEGER NULL,
              expiry_text TEXT NOT NULL DEFAULT '',
              file_id TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'auto_approved',
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
          );
      """)
  except Exception as exc:
    print(f"DB ERROR in init_receipts_table: {exc}")


async def record_payment_receipt(
    user_id: int,
    buyer_data: dict,
    chat_id: int,
    tariff_text: str,
    days: int | None,
    expiry_text: str,
    file_id: str,
    status: str = "auto_approved",
) -> dict:
  now_str = datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M")
  item = {
      "id": int(datetime.now(timezone.utc).timestamp() * 1000),
      "user_id": int(user_id),
      "user_name": str(buyer_data.get("name") or "Foydalanuvchi"),
      "username": str(buyer_data.get("username") or "").strip().lstrip("@"),
      "chat_id": int(chat_id),
      "tariff_text": tariff_text,
      "days": days,
      "expiry_text": expiry_text,
      "file_id": file_id,
      "status": status,
      "created_at": now_str,
  }
  receipts_history.insert(0, item)
  del receipts_history[200:]
  save_receipts_to_json()
  if db_pool:
    try:
      async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO payment_receipts
                (user_id, user_name, username, chat_id, tariff_text, days, expiry_text, file_id, status)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            RETURNING id, created_at
            """,
            item["user_id"],
            item["user_name"],
            item["username"],
            item["chat_id"],
            item["tariff_text"],
            item["days"],
            item["expiry_text"],
            item["file_id"],
            item["status"],
        )
        if row:
          item["id"] = int(row["id"])
          item["created_at"] = row["created_at"].astimezone(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M")
          receipts_history[0] = item
          save_receipts_to_json()
    except Exception as exc:
      print(f"DB ERROR in record_payment_receipt: {exc}")
  return item


async def load_receipts_async() -> list[dict]:
  json_items = load_receipts_from_json()
  if not db_pool:
    return json_items
  try:
    async with db_pool.acquire() as conn:
      rows = await conn.fetch(
          """
          SELECT id, user_id, user_name, username, chat_id, tariff_text, days,
                 expiry_text, file_id, status, created_at
          FROM payment_receipts
          ORDER BY id DESC
          LIMIT 200
          """
      )
    db_items = []
    for r in rows:
      dt = r["created_at"]
      created_str = dt.astimezone(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M") if dt else ""
      db_items.append({
          "id": int(r["id"]),
          "user_id": int(r["user_id"]),
          "user_name": str(r["user_name"] or "Foydalanuvchi"),
          "username": str(r["username"] or "").strip().lstrip("@"),
          "chat_id": int(r["chat_id"]),
          "tariff_text": str(r["tariff_text"] or ""),
          "days": r["days"],
          "expiry_text": str(r["expiry_text"] or ""),
          "file_id": str(r["file_id"] or ""),
          "status": str(r["status"] or "auto_approved"),
          "created_at": created_str,
      })
    return db_items if db_items else json_items
  except Exception as exc:
    print(f"DB ERROR in load_receipts_async: {exc}")
    return json_items


async def init_db(max_retries: int = 5, retry_delay: float = 2.0) -> None:
  global db_pool, DATABASE_URL
  raw_url = (os.getenv("DATABASE_URL") or DATABASE_URL or "").strip()
  DATABASE_URL = raw_url
  if not raw_url:
    print("DB WARNING: DATABASE_URL is empty")
    return
  if asyncpg is None:
    print("DB WARNING: asyncpg is not installed")
    return

  dsn, ssl_param, host_label = _clean_db_url_and_ssl(raw_url)
  print(f"DB TARGET HOST: {host_label} (ssl={bool(ssl_param)})")

  for attempt in range(1, max_retries + 1):
    try:
      pool_kwargs = {"dsn": dsn, "min_size": 1, "max_size": 5}
      if ssl_param:
        pool_kwargs["ssl"] = ssl_param
      db_pool = await asyncpg.create_pool(**pool_kwargs)
      async with db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_access (
                chat_id BIGINT PRIMARY KEY,
                active BOOLEAN NOT NULL DEFAULT FALSE,
                expires_at TIMESTAMPTZ NULL,
                title TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                in_group BOOLEAN NOT NULL DEFAULT TRUE,
                last_tariff_days INTEGER NULL
            );
        """)
        await conn.execute("""
            ALTER TABLE chat_access
            ADD COLUMN IF NOT EXISTS last_tariff_days INTEGER NULL;
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_games (
                chat_id BIGINT PRIMARY KEY,
                current_question JSONB NULL,
                scores JSONB NOT NULL DEFAULT '{}'::jsonb
            );
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS global_opt_in (
                user_id BIGINT PRIMARY KEY
            );
        """)
      print(f"DB CONNECTED -> {host_label} (attempt {attempt}/{max_retries})")
      return
    except Exception as exc:
      db_pool = None
      print(f"DB ERROR in init_db [{host_label}] (attempt {attempt}/{max_retries}): {exc}")
      if attempt < max_retries:
        await asyncio.sleep(retry_delay * attempt)


def _parse_iso_dt(value: str | None) -> datetime | None:
  if not value:
    return None
  try:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
      dt = dt.replace(tzinfo=timezone.utc)
    return dt
  except ValueError:
    return None


def load_access_from_json() -> dict:
  if not os.path.exists(ACCESS_FILE):
    return {}
  try:
    with open(ACCESS_FILE, "r", encoding="utf-8") as f:
      raw = json.load(f)
    if not isinstance(raw, dict):
      return {}
    restored = {}
    for cid_str, info in raw.items():
      if isinstance(info, dict):
        restored[int(cid_str)] = {
            "active": bool(info.get("active", False)),
            "expires_at": info.get("expires_at"),
            "title": str(info.get("title") or ""),
            "username": str(info.get("username") or "").strip().lstrip("@"),
            "in_group": bool(info.get("in_group", True)),
            "last_tariff_days": info.get("last_tariff_days"),
        }
    return restored
  except (json.JSONDecodeError, OSError, ValueError):
    return {}


def save_access_to_json() -> None:
  serializable = {
      str(cid): {
          "active": bool(info.get("active", False)),
          "expires_at": info.get("expires_at"),
          "title": str(info.get("title") or ""),
          "username": str(info.get("username") or "").strip().lstrip("@"),
          "in_group": bool(info.get("in_group", True)),
          "last_tariff_days": info.get("last_tariff_days"),
      }
      for cid, info in chat_access.items()
  }
  try:
    with open(TEMP_ACCESS_FILE, "w", encoding="utf-8") as f:
      json.dump(serializable, f, ensure_ascii=False, indent=2)
      f.flush()
      os.fsync(f.fileno())
    os.replace(TEMP_ACCESS_FILE, ACCESS_FILE)
  except OSError:
    pass


async def load_access_async() -> dict:
  json_data = load_access_from_json()
  if not db_pool:
    return json_data
  try:
    async with db_pool.acquire() as conn:
      rows = await conn.fetch(
          "SELECT chat_id, active, expires_at, title, username, in_group,"
          " last_tariff_days FROM chat_access"
      )
    db_data = {}
    for r in rows:
      exp_dt = r["expires_at"]
      db_data[int(r["chat_id"])] = {
          "active": bool(r["active"]),
          "expires_at": exp_dt.isoformat() if exp_dt else None,
          "title": str(r["title"] or ""),
          "username": str(r["username"] or "").strip().lstrip("@"),
          "in_group": bool(r["in_group"]),
          "last_tariff_days": r["last_tariff_days"],
      }
    for cid, info in json_data.items():
      if cid not in db_data:
        db_data[cid] = info
        await upsert_chat_access_db(cid, info)
      else:
        db_info = db_data[cid]
        j_exp = _parse_iso_dt(info.get("expires_at"))
        d_exp = _parse_iso_dt(db_info.get("expires_at"))
        if info.get("active") and not db_info.get("active"):
          db_info["active"] = True
          if j_exp and (not d_exp or j_exp > d_exp):
            db_info["expires_at"] = info.get("expires_at")
        elif j_exp and d_exp and j_exp > d_exp:
          db_info["expires_at"] = info.get("expires_at")
        if not db_info.get("title") and info.get("title"):
          db_info["title"] = info.get("title")
        if db_info.get("last_tariff_days") is None and info.get("last_tariff_days") is not None:
          db_info["last_tariff_days"] = info.get("last_tariff_days")
        await upsert_chat_access_db(cid, db_info)
    return db_data
  except Exception as exc:
    print(f"DB ERROR in load_access_async: {exc}")
    return json_data


async def upsert_chat_access_db(chat_id: int, info: dict) -> None:
  if not db_pool:
    return
  exp_dt = _parse_iso_dt(info.get("expires_at"))
  try:
    async with db_pool.acquire() as conn:
      last_days_val = info.get("last_tariff_days")
      if last_days_val is not None:
        try:
          last_days_val = int(last_days_val)
        except (TypeError, ValueError):
          last_days_val = None
      await conn.execute(
          """
          INSERT INTO chat_access (chat_id, active, expires_at, title, username, in_group, last_tariff_days)
          VALUES ($1, $2, $3, $4, $5, $6, $7)
          ON CONFLICT (chat_id) DO UPDATE SET
              active = EXCLUDED.active,
              expires_at = EXCLUDED.expires_at,
              title = CASE WHEN EXCLUDED.title <> '' THEN EXCLUDED.title ELSE chat_access.title END,
              username = EXCLUDED.username,
              in_group = EXCLUDED.in_group,
              last_tariff_days = COALESCE(EXCLUDED.last_tariff_days, chat_access.last_tariff_days)
          """,
          chat_id,
          bool(info.get("active", False)),
          exp_dt,
          str(info.get("title") or ""),
          str(info.get("username") or "").strip().lstrip("@"),
          bool(info.get("in_group", True)),
          last_days_val,
      )
  except Exception as exc:
    print(f"DB ERROR in upsert_chat_access_db: {exc}")


async def persist_chat_access(chat_id: int | None = None) -> None:
  save_access_to_json()
  if not db_pool:
    return
  if chat_id is not None and chat_id in chat_access:
    await upsert_chat_access_db(chat_id, chat_access[chat_id])
  else:
    for cid, info in chat_access.items():
      await upsert_chat_access_db(cid, info)


async def delete_chat_access_db(chat_id: int) -> None:
  if not db_pool:
    return
  try:
    async with db_pool.acquire() as conn:
      await conn.execute("DELETE FROM chat_access WHERE chat_id = $1", chat_id)
      await conn.execute("DELETE FROM chat_games WHERE chat_id = $1", chat_id)
  except Exception as exc:
    print(f"DB ERROR in delete_chat_access_db: {exc}")


async def remove_chat_record(chat_id: int, full_delete: bool = False) -> None:
  games.pop(chat_id, None)
  pending_buyers.pop(chat_id, None)
  save_state_to_json()
  if full_delete:
    chat_access.pop(chat_id, None)
    save_access_to_json()
    await delete_chat_access_db(chat_id)
  else:
    existing = chat_access.get(chat_id)
    if existing:
      existing["in_group"] = False
      await persist_chat_access(chat_id)
    if db_pool:
      try:
        async with db_pool.acquire() as conn:
          await conn.execute("DELETE FROM chat_games WHERE chat_id = $1", chat_id)
      except Exception as exc:
        print(f"DB ERROR in remove_chat_record (chat_games): {exc}")


async def record_group_seen(
    chat: types.Chat, in_group: bool | None = None
) -> None:
  if chat.type == "private":
    return
  existing = chat_access.get(
      chat.id,
      {
          "active": False,
          "expires_at": None,
          "title": "",
          "username": "",
          "in_group": True,
      },
  )
  if chat.title:
    existing["title"] = chat.title
  existing["username"] = (
      chat.username.strip().lstrip("@")
      if getattr(chat, "username", None)
      else ""
  )
  if in_group is not None:
    existing["in_group"] = in_group
  chat_access[chat.id] = existing
  await persist_chat_access(chat.id)


async def fetch_live_chat_info(chat_id: int) -> dict | None:
  try:
    chat_obj = await bot.get_chat(chat_id=chat_id)
    if chat_obj.type == "private":
      return None

    title = (chat_obj.title or "").strip()
    username = (chat_obj.username or "").strip().lstrip("@")
    invite_link = (getattr(chat_obj, "invite_link", None) or "").strip()

    if not username and not invite_link:
      try:
        invite_link = (await bot.export_chat_invite_link(chat_id=chat_id)).strip()
      except Exception:
        invite_link = ""

    existing = chat_access.get(
        chat_id,
        {
            "active": False,
            "expires_at": None,
            "title": "",
            "username": "",
            "in_group": True,
        },
    )
    if title:
      existing["title"] = title
    existing["username"] = username
    existing["in_group"] = True
    chat_access[chat_id] = existing
    await persist_chat_access(chat_id)

    return {
        "title": title,
        "username": username,
        "invite_link": invite_link,
    }
  except Exception:
    existing = chat_access.get(chat_id)
    if existing and existing.get("in_group", True):
      existing["in_group"] = False
      await persist_chat_access(chat_id)
    return None


async def is_group_active(chat_id: int) -> bool:
  info = chat_access.get(chat_id)
  if not info or not info.get("active"):
    return False
  expires_at = info.get("expires_at")
  if not expires_at:
    return True
  exp_dt = _parse_iso_dt(expires_at)
  if exp_dt is None:
    return False
  if datetime.now(timezone.utc) >= exp_dt:
    info["active"] = False
    await persist_chat_access(chat_id)
    return False
  return True


def get_expiry_text(chat_id: int) -> str:
  info = chat_access.get(chat_id)
  if not info or not info.get("active"):
    return "Uyg'otilmagan"
  expires_at = info.get("expires_at")
  if not expires_at:
    return "Cheksiz"
  exp_dt = _parse_iso_dt(expires_at)
  if exp_dt is None:
    return str(expires_at)
  return exp_dt.astimezone(TASHKENT_TZ).strftime(
      "%Y-%m-%d %H:%M"
  )


async def get_bot_username() -> str:
  global BOT_USERNAME
  if BOT_USERNAME:
    return BOT_USERNAME
  me = await bot.get_me()
  BOT_USERNAME = (me.username or "").lstrip("@")
  return BOT_USERNAME


async def build_activation_keyboard(chat_id: int) -> InlineKeyboardMarkup:
  username = await get_bot_username()
  url = (
      f"https://t.me/{username}?start=pay_{chat_id}"
      if username
      else "https://t.me"
  )
  return InlineKeyboardMarkup(
      inline_keyboard=[
          [InlineKeyboardButton(text="Uyg'otish", url=url)]
      ]
  )


async def send_sleeping_group_message(message: types.Message) -> None:
  kb = await build_activation_keyboard(message.chat.id)
  await message.reply(
      "Bot uxlayabdi. Uyg'onishi uchun to'lov qilish kerak.",
      reply_markup=kb,
  )


def build_tariffs_keyboard(target_chat_id: int | None) -> InlineKeyboardMarkup:
  cid_part = str(target_chat_id) if target_chat_id is not None else "0"
  friday_now = is_friday_tashkent()
  t_15d = "🔥 15 kunga (50% + 5 kun)" if friday_now else "15 kunga"
  t_1m = "🔥 1 oyga (50% + 5 kun)" if friday_now else "1 oyga"
  t_2m = "🔥 2 oyga (50% + 5 kun)" if friday_now else "2 oyga"
  t_3m = "🔥 3 oyga (50% + 5 kun)" if friday_now else "3 oyga"
  return InlineKeyboardMarkup(
      inline_keyboard=[
          [
              InlineKeyboardButton(
                  text=t_15d, callback_data=f"tar:15d:{cid_part}"
              ),
              InlineKeyboardButton(
                  text=t_1m, callback_data=f"tar:1m:{cid_part}"
              ),
          ],
          [
              InlineKeyboardButton(
                  text=t_2m, callback_data=f"tar:2m:{cid_part}"
              ),
              InlineKeyboardButton(
                  text=t_3m, callback_data=f"tar:3m:{cid_part}"
              ),
          ],
      ]
  )


def build_payment_action_keyboard(
    code: str, target_chat_id: int
) -> InlineKeyboardMarkup:
  return InlineKeyboardMarkup(
      inline_keyboard=[
          [
              InlineKeyboardButton(
                  text="✅ To'lov qildim ✅",
                  callback_data=f"paid:{code}:{target_chat_id}",
              )
          ],
          [
              InlineKeyboardButton(
                  text="⬅️ Ortga ⬅️",
                  callback_data=f"back:{target_chat_id}",
              )
          ],
      ]
  )


def build_admin_approve_keyboard(
    target_cid: int, days: int | None, buyer_id: int
) -> InlineKeyboardMarkup:
  days_part = str(days) if days is not None else "0"
  return InlineKeyboardMarkup(
      inline_keyboard=[
          [
              InlineKeyboardButton(
                  text="✅ Tasdiqlash va uyg'otish",
                  callback_data=f"approve:{target_cid}:{days_part}:{buyer_id}",
              )
          ]
      ]
  )


def format_tariffs_text(target_chat_id: int | None) -> str:
  group_line = (
      f"Guruh ID: <code>{target_chat_id}</code>\n\n"
      if target_chat_id is not None
      else ""
  )
  if is_friday_tashkent():
    return (
        "🕌 <b>JUMA AKSIYASI FAOL!</b> Barcha tariflarga <b>50% CHEGIRMA</b>"
        " va qo'shimcha <b>+5 KUN BONUS</b>!\n"
        f"{group_line}"
        "• 15 kun uchun — <s>12 000</s> <b>6 000 so'm</b> (15 + 5 = <b>20 kun</b>)\n"
        "• 1 oy uchun — <s>20 000</s> <b>10 000 so'm</b> (30 + 5 = <b>35 kun</b>)\n"
        "• 2 oy uchun — <s>35 000</s> <b>17 500 so'm</b> (60 + 5 = <b>65 kun</b>)\n"
        "• 3 oy uchun — <s>50 000</s> <b>25 000 so'm</b> (90 + 5 = <b>95 kun</b>)\n\n"
        "Botni uyg'otmoqchi bo'lgan muddatingizni tanlang 👇"
    )
  return (
      "Botdan foydalanish uchun to'lov qilish zarur! Iltimos, quyidagi"
      f" tariflardan birini tanlang!\n{group_line}"
      "15 kun uchun - 12 000 so'm\n"
      "1 oy uchun - 20 000 so'm\n"
      "2 oy uchun - 35 000 so'm\n"
      "3 oy uchun - 50 000 so'm!\n\n"
      "Botni uyg'otmoqchi bo'lgan muddatingizni tanlang 👇"
  )


def build_activate_command(target_cid: int, days: int | None) -> str:
  cid_str = str(target_cid) if target_cid != 0 else "<guruh_id>"
  if days is not None:
    return f"/faollashtir {cid_str} {days}"
  return f"/faollashtir {cid_str}"


def resolve_payer_data(
    target_cid: int,
    buyer_id: int | None = None,
    fallback_user: types.User | None = None,
) -> tuple[int, dict]:
  """Guruhni uyg'otgan foydalanuvchi ma'lumotini qaytaradi (avval to'lov qilgan foydalanuvchini oladi)."""
  if buyer_id and buyer_id in pending_receipts:
    r = pending_receipts[buyer_id]
    if r.get("buyer_data"):
      return int(buyer_id), r["buyer_data"]

  if target_cid in pending_buyers:
    b = pending_buyers[target_cid]
    if not buyer_id or b.get("id") == buyer_id:
      return int(b.get("id") or 0), b

  if buyer_id:
    return int(buyer_id), {
        "id": int(buyer_id),
        "name": "Foydalanuvchi",
        "username": "",
    }

  u_data = build_user_data(fallback_user)
  return u_data["id"], u_data


async def activate_group_and_notify(
    target_cid: int,
    days: int | None,
    admin_user: types.User | None,
    buyer_id: int | None = None,
) -> str:
  """Guruhni uyg'otadi, guruhga havolasiz xabar yuboradi va pin qiladi."""
  existing = chat_access.get(target_cid, {})
  now_utc = datetime.now(timezone.utc)
  expires_iso = None
  if days is not None and days > 0:
    prev_exp = _parse_iso_dt(existing.get("expires_at")) if existing.get("active") else None
    base_dt = prev_exp if (prev_exp and prev_exp > now_utc) else now_utc
    exp_dt = base_dt + timedelta(days=days)
    expires_iso = exp_dt.isoformat()
  else:
    days = None
  saved_tariff_days = int(days) if days is not None else 0
  chat_access[target_cid] = {
      "active": True,
      "expires_at": expires_iso,
      "title": existing.get("title", ""),
      "username": existing.get("username", ""),
      "in_group": existing.get("in_group", True),
      "last_tariff_days": saved_tariff_days,
  }
  await persist_chat_access(target_cid)

  payer_uid, payer_data = resolve_payer_data(
      target_cid, buyer_id=buyer_id, fallback_user=admin_user
  )
  payer_mention = format_mention_html(payer_uid, payer_data)

  pending_buyers.pop(target_cid, None)

  if days is not None:
    group_notice = (
        f"Botni {payer_mention} {days} kunga uyg'otdi. Bot {days} kun"
        " davomida uxlamasdan xizmatingizda!"
    )
  else:
    group_notice = (
        f"Botni {payer_mention} 1 umrlikka uyg'otdi. Bot bir umr"
        " davomida uxlamasdan xizmatingizda!\n\n"
        "Eslatma: bir umrlik tarif bot yoki ushbu guruh o'chirilguncha amal"
        " qiladi."
    )

  group_sent = False
  group_pinned = False
  try:
    sent_msg = await bot.send_message(
        chat_id=target_cid, text=group_notice, parse_mode=ParseMode.HTML
    )
    group_sent = True
    try:
      await bot.pin_chat_message(
          chat_id=target_cid,
          message_id=sent_msg.message_id,
          disable_notification=True,
      )
      group_pinned = True
    except Exception:
      group_pinned = False
  except Exception:
    group_sent = False

  if group_sent and group_pinned:
    return "\n📩 Guruhga xabar yuborildi va qadab (pin) qo'yildi."
  if group_sent:
    return (
        "\n📩 Guruhga xabar yuborildi, lekin qadab bo'lmadi (botga pin huquqi"
        " berilganini tekshiring)."
    )
  return "\n⚠️ Guruhga xabar yuborib bo'lmadi (bot guruhda bormi tekshiring)."


def _normalize_restored_games(raw: dict) -> dict:
  restored = {}
  for chat_id_str, data in raw.items():
    if not isinstance(data, dict):
      continue
    chat_id = int(chat_id_str)
    raw_scores = data.get("scores", {})
    scores = {}
    if isinstance(raw_scores, dict):
      for uid, info in raw_scores.items():
        if isinstance(info, dict):
          scores[int(uid)] = {
              "name": str(info.get("name") or "O'yinchi"),
              "username": str(info.get("username") or "").strip(),
              "score": int(info.get("score", 0)),
          }

    current_q = data.get("current_question")
    if (
        isinstance(current_q, dict)
        and "question" in current_q
        and "answer" in current_q
    ):
      valid_q = current_q
    else:
      valid_q = None

    restored[chat_id] = {
        "current_question": valid_q,
        "scores": scores,
    }
  return restored


def load_state_from_json() -> dict:
  if not os.path.exists(STATE_FILE):
    return {}
  try:
    with open(STATE_FILE, "r", encoding="utf-8") as f:
      raw = json.load(f)
    if not isinstance(raw, dict):
      return {}
    return _normalize_restored_games(raw)
  except (json.JSONDecodeError, OSError, ValueError):
    return {}


def save_state_to_json() -> None:
  serializable = {}
  for chat_id, data in games.items():
    serializable[str(chat_id)] = {
        "current_question": data.get("current_question"),
        "scores": {
            str(uid): {
                "name": str(info.get("name") or "O'yinchi"),
                "username": str(info.get("username") or "").strip(),
                "score": int(info.get("score", 0)),
            }
            for uid, info in data.get("scores", {}).items()
        },
    }
  try:
    with open(TEMP_STATE_FILE, "w", encoding="utf-8") as f:
      json.dump(serializable, f, ensure_ascii=False, indent=2)
      f.flush()
      os.fsync(f.fileno())
    os.replace(TEMP_STATE_FILE, STATE_FILE)
  except OSError:
    pass


async def upsert_chat_game_db(chat_id: int, data: dict) -> None:
  if not db_pool:
    return
  scores_serializable = {
      str(uid): {
          "name": str(info.get("name") or "O'yinchi"),
          "username": str(info.get("username") or "").strip(),
          "score": int(info.get("score", 0)),
      }
      for uid, info in data.get("scores", {}).items()
  }
  current_q_json = (
      json.dumps(data.get("current_question"), ensure_ascii=False)
      if data.get("current_question") is not None
      else None
  )
  scores_json = json.dumps(scores_serializable, ensure_ascii=False)
  try:
    async with db_pool.acquire() as conn:
      await conn.execute(
          """
          INSERT INTO chat_games (chat_id, current_question, scores)
          VALUES ($1, $2::jsonb, $3::jsonb)
          ON CONFLICT (chat_id) DO UPDATE SET
              current_question = EXCLUDED.current_question,
              scores = EXCLUDED.scores
          """,
          chat_id,
          current_q_json,
          scores_json,
      )
  except Exception as exc:
    print(f"DB ERROR in upsert_chat_game_db: {exc}")


async def load_state_async() -> dict:
  json_data = load_state_from_json()
  if not db_pool:
    return json_data
  try:
    async with db_pool.acquire() as conn:
      rows = await conn.fetch(
          "SELECT chat_id, current_question, scores FROM chat_games"
      )
    raw_map = {}
    for r in rows:
      cq = r["current_question"]
      sc = r["scores"]
      if isinstance(cq, str):
        cq = json.loads(cq)
      if isinstance(sc, str):
        sc = json.loads(sc)
      raw_map[str(r["chat_id"])] = {
          "current_question": cq,
          "scores": sc if isinstance(sc, dict) else {},
      }
    restored = _normalize_restored_games(raw_map)
    for cid, gdata in json_data.items():
      if cid not in restored:
        restored[cid] = gdata
        await upsert_chat_game_db(cid, gdata)
    return restored
  except Exception as exc:
    print(f"DB ERROR in load_state_async: {exc}")
    return json_data


async def persist_state(chat_id: int | None = None) -> None:
  save_state_to_json()
  if not db_pool:
    return
  if chat_id is not None and chat_id in games:
    await upsert_chat_game_db(chat_id, games[chat_id])
  else:
    for cid, gdata in games.items():
      await upsert_chat_game_db(cid, gdata)


async def get_chat_game(chat_id: int) -> dict:
  if chat_id not in games:
    games[chat_id] = {
        "current_question": None,
        "scores": {},
    }
    await persist_state(chat_id)
  return games[chat_id]


def load_global_excluded_from_json() -> set[int]:
  if not os.path.exists(GLOBAL_EXCLUDED_FILE):
    return set()
  try:
    with open(GLOBAL_EXCLUDED_FILE, "r", encoding="utf-8") as f:
      raw = json.load(f)
    if not isinstance(raw, list):
      return set()
    result = set()
    for item in raw:
      try:
        uid = int(item)
        if uid != 0:
          result.add(uid)
      except (TypeError, ValueError):
        continue
    return result
  except (json.JSONDecodeError, OSError, ValueError):
    return set()


def save_global_excluded_to_json() -> None:
  serializable = sorted(int(uid) for uid in global_excluded_users if int(uid) != 0)
  try:
    with open(TEMP_GLOBAL_EXCLUDED_FILE, "w", encoding="utf-8") as f:
      json.dump(serializable, f, ensure_ascii=False, indent=2)
      f.flush()
      os.fsync(f.fileno())
    os.replace(TEMP_GLOBAL_EXCLUDED_FILE, GLOBAL_EXCLUDED_FILE)
  except OSError:
    pass


async def load_global_excluded_async() -> set[int]:
  json_ids = load_global_excluded_from_json()
  if not db_pool:
    return json_ids
  try:
    async with db_pool.acquire() as conn:
      rows = await conn.fetch("SELECT user_id FROM global_opt_in")
    db_ids = {int(r["user_id"]) for r in rows if int(r["user_id"]) != 0}
    for uid in json_ids:
      if uid not in db_ids:
        db_ids.add(uid)
        await set_global_excluded_db(uid, True)
    return db_ids
  except Exception as exc:
    print(f"DB ERROR in load_global_excluded_async: {exc}")
    return json_ids


async def set_global_excluded_db(user_id: int, excluded: bool) -> None:
  if not db_pool or user_id == 0:
    return
  try:
    async with db_pool.acquire() as conn:
      if excluded:
        await conn.execute(
            """
            INSERT INTO global_opt_in (user_id)
            VALUES ($1)
            ON CONFLICT (user_id) DO NOTHING
            """,
            user_id,
        )
      else:
        await conn.execute(
            "DELETE FROM global_opt_in WHERE user_id = $1",
            user_id,
        )
  except Exception as exc:
    print(f"DB ERROR in set_global_excluded_db: {exc}")


async def add_global_excluded_user(user_id: int) -> None:
  if user_id == 0:
    return
  global_excluded_users.add(user_id)
  save_global_excluded_to_json()
  await set_global_excluded_db(user_id, True)


async def remove_global_excluded_user(user_id: int) -> None:
  if user_id == 0:
    return
  global_excluded_users.discard(user_id)
  save_global_excluded_to_json()
  await set_global_excluded_db(user_id, False)


def load_questions():
  try:
    with open("questions.json", "r", encoding="utf-8") as f:
      data = json.load(f)
      return data if isinstance(data, list) else []
  except (FileNotFoundError, json.JSONDecodeError, OSError):
    return []


def pick_next_question(questions: list, current_q: dict | None) -> dict:
  if len(questions) == 1:
    return questions[0]
  candidates = [
      q
      for q in questions
      if not current_q or q.get("question") != current_q.get("question")
  ]
  return random.choice(candidates if candidates else questions)


async def send_question(
    message: types.Message, chat_game: dict, questions: list
) -> None:
  next_q = pick_next_question(questions, chat_game.get("current_question"))
  chat_game["current_question"] = next_q
  await persist_state(message.chat.id)
  await message.answer(
      format_question_text(next_q["question"]),
      parse_mode=ParseMode.HTML,
  )


async def is_user_admin(message: types.Message) -> bool:
  """Foydalanuvchi guruh/superguruhda admin yoki creator ekanligini tekshiradi."""
  if message.chat.type == "private":
    return True
  if not message.from_user:
    return False
  try:
    member = await bot.get_chat_member(
        chat_id=message.chat.id, user_id=message.from_user.id
    )
    return member.status in {"creator", "administrator"}
  except Exception:
    return False


def load_blacklist_from_json() -> set[int]:
  if not os.path.exists(BLACKLIST_FILE):
    return set()
  try:
    with open(BLACKLIST_FILE, "r", encoding="utf-8") as f:
      raw = json.load(f)
    if not isinstance(raw, list):
      return set()
    return {int(x) for x in raw if int(x) != 0}
  except (json.JSONDecodeError, OSError, ValueError, TypeError):
    return set()


def save_blacklist_to_json() -> None:
  serializable = sorted(int(cid) for cid in blacklisted_chats if int(cid) != 0)
  try:
    with open(TEMP_BLACKLIST_FILE, "w", encoding="utf-8") as f:
      json.dump(serializable, f, ensure_ascii=False, indent=2)
      f.flush()
      os.fsync(f.fileno())
    os.replace(TEMP_BLACKLIST_FILE, BLACKLIST_FILE)
  except OSError:
    pass


async def init_blacklist_table() -> None:
  if not db_pool:
    return
  try:
    async with db_pool.acquire() as conn:
      await conn.execute("""
          CREATE TABLE IF NOT EXISTS blacklisted_chats (
              chat_id BIGINT PRIMARY KEY
          );
      """)
  except Exception as exc:
    print(f"DB ERROR in init_blacklist_table: {exc}")


async def load_blacklist_async() -> set[int]:
  json_ids = load_blacklist_from_json()
  if not db_pool:
    return json_ids
  try:
    async with db_pool.acquire() as conn:
      rows = await conn.fetch("SELECT chat_id FROM blacklisted_chats")
    db_ids = {int(r["chat_id"]) for r in rows if int(r["chat_id"]) != 0}
    for cid in json_ids:
      if cid not in db_ids:
        db_ids.add(cid)
        await set_blacklist_db(cid, True)
    return db_ids
  except Exception as exc:
    print(f"DB ERROR in load_blacklist_async: {exc}")
    return json_ids


async def set_blacklist_db(chat_id: int, blocked: bool) -> None:
  if not db_pool or chat_id == 0:
    return
  try:
    async with db_pool.acquire() as conn:
      if blocked:
        await conn.execute(
            """
            INSERT INTO blacklisted_chats (chat_id)
            VALUES ($1)
            ON CONFLICT (chat_id) DO NOTHING
            """,
            chat_id,
        )
      else:
        await conn.execute(
            "DELETE FROM blacklisted_chats WHERE chat_id = $1",
            chat_id,
        )
  except Exception as exc:
    print(f"DB ERROR in set_blacklist_db: {exc}")


async def add_blacklisted_chat(chat_id: int) -> None:
  if chat_id == 0:
    return
  blacklisted_chats.add(chat_id)
  save_blacklist_to_json()
  await set_blacklist_db(chat_id, True)


async def remove_blacklisted_chat(chat_id: int) -> None:
  if chat_id == 0:
    return
  blacklisted_chats.discard(chat_id)
  save_blacklist_to_json()
  await set_blacklist_db(chat_id, False)


async def send_notice_and_leave_blacklist(chat_id: int) -> tuple[bool, bool, str]:
  notice_sent = False
  try:
    await bot.send_message(chat_id=chat_id, text=BLACKLIST_NOTICE_TEXT)
    notice_sent = True
  except Exception:
    notice_sent = False

  left_ok = False
  leave_err = ""
  try:
    left_ok = bool(await bot.leave_chat(chat_id=chat_id))
  except Exception as exc:
    leave_err = str(exc)

  await remove_chat_record(chat_id, full_delete=True)
  return notice_sent, left_ok, leave_err


@dp.my_chat_member()
async def on_my_chat_member(event: types.ChatMemberUpdated):
  """Bot guruhga qo'shilganda, chiqarilganda yoki nomi/username o'zgarganda saqlaydi."""
  if event.chat.type == "private":
    return
  new_status = event.new_chat_member.status
  in_group = new_status in {"member", "administrator", "creator"}
  if event.chat.id in blacklisted_chats and in_group:
    await send_notice_and_leave_blacklist(event.chat.id)
    return
  if not in_group:
    await remove_chat_record(event.chat.id)
    return
  await record_group_seen(event.chat, in_group=True)


@dp.message(Command("start"))
async def cmd_start(message: types.Message, command: CommandObject):
  if message.chat.type != "private":
    await record_group_seen(message.chat, in_group=True)
    if not await is_group_active(message.chat.id):
      await send_sleeping_group_message(message)
      return

  args = (command.args or "").strip()
  if message.chat.type == "private" and args.startswith("pay_"):
    raw_cid = args.replace("pay_", "", 1).strip()
    target_cid = None
    try:
      target_cid = int(raw_cid)
    except ValueError:
      target_cid = None

    if target_cid is not None and message.from_user:
      pending_buyers[target_cid] = build_user_data(message.from_user)

    await message.answer(
        format_tariffs_text(target_cid),
        reply_markup=build_tariffs_keyboard(target_cid),
        parse_mode=ParseMode.HTML,
    )
    return

  await message.answer(
      "Assalomu alaykum! Diniy viktorina botiga xush kelibsiz.\n\n"
      "Buyruqlar:\n"
      "• /next — yangi savol berish yoki keyingi savolga o'tish\n"
      "• /reyting — joriy reytingni ko'rish\n"
      "• /tugatish — reytingni yakunlash (faqat adminlar uchun)"
  )


async def send_long_html_blocks(message: types.Message, blocks: list[str], chunk_size: int = 3500) -> None:
  if not blocks:
    return
  current_chunk = ""
  for block in blocks:
    separator = "\n\n" if current_chunk else ""
    if len(current_chunk) + len(separator) + len(block) > chunk_size:
      if current_chunk:
        await message.answer(current_chunk, parse_mode=ParseMode.HTML)
      current_chunk = block
    else:
      current_chunk += separator + block
  if current_chunk:
    await message.answer(current_chunk, parse_mode=ParseMode.HTML)


@dp.message(Command("guruhlar"), F.chat.type == "private")
async def cmd_guruhlar(message: types.Message):
  """Faqat shaxsiy chatda va faqat ADMIN_ID uchun guruhlar ro'yxatini ko'rsatadi."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  known_ids = set(chat_access.keys()) | set(games.keys())
  if ADMIN_ID:
    known_ids.discard(ADMIN_ID)
  if not known_ids:
    await message.answer("Hozircha hech qanday guruh qayd etilmagan.")
    return

  lines = [f"📋 <b>Guruhlar ro'yxati (Jami: {len(known_ids)} ta):</b>\n"]
  for idx, cid in enumerate(sorted(known_ids), start=1):
    info = chat_access.get(cid, {})
    live = await fetch_live_chat_info(cid)

    if live:
      title = live["title"] or str(info.get("title") or f"Guruh ({cid})")
      group_username = live["username"]
      invite_link = live.get("invite_link", "")
      presence = "Guruhda bor"
    else:
      title = str(info.get("title") or f"Guruh ({cid})")
      group_username = str(info.get("username") or "").strip().lstrip("@") if int(cid) < 0 else ""
      invite_link = ""
      presence = "Chiqarilgan / Kirib bo'lmadi"

    safe_title = html.escape(title)
    if group_username:
      link_line = f"   • Havola: https://t.me/{html.escape(group_username)}\n"
    elif invite_link:
      link_line = f"   • Havola: {html.escape(invite_link)}\n"
    else:
      link_line = "   • Havola: Yopiq guruh (botga admin huquqi berilmagan)\n"

    active = await is_group_active(cid)
    status_label = "Uyg'oq 🟢" if active else "Uxlayabdi 😴"
    expiry_str = get_expiry_text(cid)

    lines.append(
        f"{idx}. <b>{safe_title}</b> (<code>{cid}</code>)\n"
        f"{link_line}"
        f"   • Holat: <b>{status_label}</b> ({presence})\n"
        f"   • Muddat: <b>{html.escape(expiry_str)}</b>"
    )

  await send_long_html_blocks(message, lines)


async def _bot_is_group_admin(chat_id: int) -> bool:
  try:
    me = await bot.get_me()
    member = await bot.get_chat_member(chat_id=chat_id, user_id=me.id)
    return member.status in {"administrator", "creator"}
  except Exception:
    return False


async def broadcast_friday_promo() -> tuple[int, int]:
  """Bot mavjud bo'lgan barcha guruhlarga Juma aksiyasi e'lonini yuboradi."""
  known_ids = set(chat_access.keys()) | set(games.keys())
  if ADMIN_ID:
    known_ids.discard(ADMIN_ID)
  group_ids = [cid for cid in sorted(known_ids) if int(cid) < 0]

  sent_count = 0
  failed_count = 0
  targets: list[tuple[int, int]] = []
  for cid in group_ids:
    info = chat_access.get(cid, {})
    if info and not info.get("in_group", True):
      continue
    try:
      sent_msg = await _send_with_flood_retry(
          lambda cid=cid: bot.send_message(
              chat_id=cid,
              text=FRIDAY_PROMO_TEXT,
              parse_mode=ParseMode.HTML,
          )
      )
      sent_count += 1
      if sent_msg:
        targets.append((cid, int(sent_msg.message_id)))
    except Exception:
      failed_count += 1
    await asyncio.sleep(0.05)
  if targets:
    await create_broadcast_record("friday", "Juma aksiyasi e'loni", targets)
  return sent_count, failed_count


async def friday_promo_scheduler() -> None:
  """Har hafta faqat Juma kuni (Toshkent vaqti bilan) har 3 soatda avtomatik e'lon yuboradi."""
  last_slot_key: str | None = None
  while True:
    try:
      now_tashkent = datetime.now(TASHKENT_TZ)
      if now_tashkent.weekday() == 4 and (now_tashkent.hour % 3 == 0):
        slot_key = now_tashkent.strftime("%Y-%m-%d-%H")
        if slot_key != last_slot_key:
          last_slot_key = slot_key
          sent_cnt, fail_cnt = await broadcast_friday_promo()
          print(
              f"FRIDAY PROMO [{slot_key}]: sent={sent_cnt}, failed={fail_cnt}"
          )
    except Exception as exc:
      print(f"FRIDAY PROMO SCHEDULER ERROR: {exc}")
    await asyncio.sleep(30)


@dp.message(Command("juma_elon", "jumaelon"), F.chat.type == "private")
async def cmd_juma_elon(message: types.Message):
  """Faqat ADMIN_ID uchun: Juma aksiyasi e'lonini istagan vaqtda darhol guruhlarga yuboradi."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  sent_cnt, fail_cnt = await broadcast_friday_promo()
  await message.answer(
      "🕌 <b>Juma aksiyasi e'loni yuborildi!</b>\n\n"
      f"• Yuborildi: <b>{sent_cnt} ta guruhga</b>\n"
      f"• Yuborilmadi: <b>{fail_cnt} ta guruh</b>",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("elon_hammaga"), F.chat.type == "private")
async def cmd_elon_hammaga(message: types.Message, command: CommandObject):
  """Faqat ADMIN_ID uchun: bot mavjud bo'lgan barcha guruhlarga (admin bo'lmasa ham) e'lon yuboradi."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  reply_msg = message.reply_to_message
  text_arg = (command.args or "").strip()

  if not reply_msg and not text_arg:
    await message.answer(
        "📢 <b>Hamma guruhga e'lon yuborish qoidasi:</b>\n\n"
        "• Matn bilan: <code>/elon_hammaga E'lon matni</code>\n"
        "• Yoki xabar/rasm/videoga <b>reply</b> qilib: <code>/elon_hammaga</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  known_ids = set(chat_access.keys()) | set(games.keys())
  if ADMIN_ID:
    known_ids.discard(ADMIN_ID)
  group_ids = [cid for cid in sorted(known_ids) if int(cid) < 0]

  if not group_ids:
    await message.answer("Hozircha bazada hech qanday guruh topilmadi.")
    return

  sent_count = 0
  skipped_left = 0
  failed_count = 0
  targets: list[tuple[int, int]] = []

  for cid in group_ids:
    info = chat_access.get(cid, {})
    if info and not info.get("in_group", True):
      skipped_left += 1
      continue

    try:
      if reply_msg:
        copied = await _send_with_flood_retry(
            lambda cid=cid: bot.copy_message(
                chat_id=cid,
                from_chat_id=reply_msg.chat.id,
                message_id=reply_msg.message_id,
            )
        )
        if copied and getattr(copied, "message_id", None):
          targets.append((cid, int(copied.message_id)))
      else:
        sent_msg = await _send_with_flood_retry(
            lambda cid=cid: bot.send_message(chat_id=cid, text=text_arg)
        )
        if sent_msg:
          targets.append((cid, int(sent_msg.message_id)))
      sent_count += 1
    except Exception:
      failed_count += 1
    await asyncio.sleep(0.05)

  preview = (reply_msg.text or reply_msg.caption or "[Media e'lon]") if reply_msg else text_arg
  bid = await create_broadcast_record("all_force", preview, targets) if targets else 0
  await message.answer(
      f"📢 <b>Hamma guruhga e'lon #{bid} yakunlandi:</b>\n\n"
      f"• Yuborildi: <b>{sent_count} ta guruhga</b>\n"
      f"• Chiqib ketilgan: <b>{skipped_left} ta guruh</b>\n"
      f"• Yuborilmadi (xato): <b>{failed_count} ta guruh</b>",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("elon"), F.chat.type == "private")
async def cmd_elon(message: types.Message, command: CommandObject):
  """Faqat ADMIN_ID uchun: bot admin bo'lgan guruhlarga e'lon yuboradi."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  reply_msg = message.reply_to_message
  text_arg = (command.args or "").strip()

  if not reply_msg and not text_arg:
    await message.answer(
        "📢 <b>E'lon yuborish qoidasi:</b>\n\n"
        "• Matn bilan: <code>/elon E'lon matni</code>\n"
        "• Yoki biror xabar/rasm/videoga <b>reply</b> qilib: <code>/elon</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  known_ids = set(chat_access.keys()) | set(games.keys())
  if ADMIN_ID:
    known_ids.discard(ADMIN_ID)
  group_ids = [cid for cid in sorted(known_ids) if int(cid) < 0]

  if not group_ids:
    await message.answer("Hozircha bazada hech qanday guruh topilmadi.")
    return

  sent_count = 0
  skipped_not_admin = 0
  failed_count = 0
  targets: list[tuple[int, int]] = []

  for cid in group_ids:
    if not await _bot_is_group_admin(cid):
      skipped_not_admin += 1
      continue

    try:
      if reply_msg:
        copied = await _send_with_flood_retry(
            lambda cid=cid: bot.copy_message(
                chat_id=cid,
                from_chat_id=reply_msg.chat.id,
                message_id=reply_msg.message_id,
            )
        )
        if copied and getattr(copied, "message_id", None):
          targets.append((cid, int(copied.message_id)))
      else:
        sent_msg = await _send_with_flood_retry(
            lambda cid=cid: bot.send_message(chat_id=cid, text=text_arg)
        )
        if sent_msg:
          targets.append((cid, int(sent_msg.message_id)))
      sent_count += 1
    except Exception:
      failed_count += 1
    await asyncio.sleep(0.05)

  preview = (reply_msg.text or reply_msg.caption or "[Media e'lon]") if reply_msg else text_arg
  bid = await create_broadcast_record("all", preview, targets) if targets else 0
  await message.answer(
      f"📢 <b>E'lon #{bid} tarqatish yakunlandi:</b>\n\n"
      f"• Yuborildi: <b>{sent_count} ta guruhga</b>\n"
      f"• Bot admin emas: <b>{skipped_not_admin} ta guruh</b>\n"
      f"• Yuborilmadi (xato): <b>{failed_count} ta guruh</b>",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("elon_qada"), F.chat.type == "private")
async def cmd_elon_qada(message: types.Message, command: CommandObject):
  """Faqat ADMIN_ID uchun: e'lon yuboradi va har bir guruhda o'sha xabarni qadaydi (pin)."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  reply_msg = message.reply_to_message
  text_arg = (command.args or "").strip()

  if not reply_msg and not text_arg:
    await message.answer(
        "📌 <b>Qadaladigan e'lon yuborish qoidasi:</b>\n\n"
        "• Matn bilan: <code>/elon_qada E'lon matni</code>\n"
        "• Yoki xabar/rasm/videoga <b>reply</b> qilib: <code>/elon_qada</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  known_ids = set(chat_access.keys()) | set(games.keys())
  if ADMIN_ID:
    known_ids.discard(ADMIN_ID)
  group_ids = [cid for cid in sorted(known_ids) if int(cid) < 0]

  if not group_ids:
    await message.answer("Hozircha bazada hech qanday guruh topilmadi.")
    return

  sent_count = 0
  pinned_count = 0
  skipped_left = 0
  failed_count = 0
  targets: list[tuple[int, int]] = []

  for cid in group_ids:
    info = chat_access.get(cid, {})
    if info and not info.get("in_group", True):
      skipped_left += 1
      continue

    try:
      msg_id = 0
      if reply_msg:
        copied = await _send_with_flood_retry(
            lambda cid=cid: bot.copy_message(
                chat_id=cid,
                from_chat_id=reply_msg.chat.id,
                message_id=reply_msg.message_id,
            )
        )
        msg_id = int(getattr(copied, "message_id", 0) or 0)
      else:
        sent_msg = await _send_with_flood_retry(
            lambda cid=cid: bot.send_message(chat_id=cid, text=text_arg)
        )
        msg_id = int(getattr(sent_msg, "message_id", 0) or 0)

      if msg_id:
        targets.append((cid, msg_id))
        sent_count += 1
        try:
          await bot.pin_chat_message(
              chat_id=cid,
              message_id=msg_id,
              disable_notification=True,
          )
          pinned_count += 1
        except Exception:
          pass
    except Exception:
      failed_count += 1
    await asyncio.sleep(0.05)

  preview = (reply_msg.text or reply_msg.caption or "[Media e'lon]") if reply_msg else text_arg
  bid = await create_broadcast_record("pinned", preview, targets) if targets else 0
  await message.answer(
      f"📌 <b>Qadaladigan e'lon #{bid} yakunlandi:</b>\n\n"
      f"• Yuborildi: <b>{sent_count} ta guruhga</b>\n"
      f"• Qadab qo'yildi (pin): <b>{pinned_count} ta guruhda</b>\n"
      f"• Chiqib ketilgan: <b>{skipped_left} ta guruh</b>\n"
      f"• Yuborilmadi (xato): <b>{failed_count} ta guruh</b>",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("elon_ochir"), F.chat.type == "private")
async def cmd_elon_ochir(message: types.Message, command: CommandObject):
  """Faqat ADMIN_ID uchun: oxirgi (yoki ko'rsatilgan ID li) e'lon xabarlarini guruhlardan o'chiradi."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  if not broadcasts_history:
    await message.answer("O'chirish uchun e'lonlar tarixi bo'sh.")
    return

  arg = (command.args or "").strip().lstrip("#")
  target_record = None
  if arg:
    try:
      bid = int(arg)
      target_record = next(
          (b for b in broadcasts_history if int(b.get("id") or 0) == bid), None
      )
      if not target_record:
        await message.answer(f"<code>#{bid}</code> raqamli e'lon topilmadi.", parse_mode=ParseMode.HTML)
        return
    except ValueError:
      await message.answer("Foydalanish: <code>/elon_ochir</code> yoki <code>/elon_ochir &lt;id&gt;</code>", parse_mode=ParseMode.HTML)
      return
  else:
    target_record = broadcasts_history[0]

  bid = int(target_record.get("id") or 0)
  targets = list(target_record.get("targets") or [])
  if not targets:
    await message.answer(f"E'lon #{bid} da o'chiriladigan xabarlar topilmadi.", parse_mode=ParseMode.HTML)
    return

  deleted_count = 0
  failed_count = 0
  for t in targets:
    cid = int(t.get("chat_id") or 0)
    mid = int(t.get("message_id") or 0)
    if not cid or not mid:
      continue
    try:
      await bot.unpin_chat_message(chat_id=cid, message_id=mid)
    except Exception:
      pass
    try:
      await _send_with_flood_retry(
          lambda cid=cid, mid=mid: bot.delete_message(chat_id=cid, message_id=mid)
      )
      deleted_count += 1
    except Exception:
      failed_count += 1
    await asyncio.sleep(0.05)

  target_record["targets"] = []
  save_broadcasts_to_json()
  _rebuild_broadcast_index()
  if db_pool and bid:
    try:
      async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM broadcast_targets WHERE broadcast_id = $1", bid)
    except Exception as exc:
      print(f"DB ERROR in cmd_elon_ochir: {exc}")

  await message.answer(
      f"🗑 <b>E'lon #{bid} xabarlari o'chirildi:</b>\n\n"
      f"• O'chirildi: <b>{deleted_count} ta guruhdan</b>\n"
      f"• O'chirilmadi (xato/huquq): <b>{failed_count} ta guruh</b>",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("guruh_elon"), F.chat.type == "private")
async def cmd_guruh_elon(message: types.Message, command: CommandObject):
  """Faqat ADMIN_ID uchun: faqat bitta ko'rsatilgan guruhga e'lon yuboradi."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  raw_args = (command.args or "").strip()
  parts = raw_args.split(maxsplit=1)
  if not parts:
    await message.answer(
        "📢 <b>Bitta guruhga e'lon yuborish qoidasi:</b>\n\n"
        "• Matn bilan: <code>/guruh_elon -1001234567890 E'lon matni</code>\n"
        "• Yoki xabar/rasm/videoga <b>reply</b> qilib: <code>/guruh_elon -1001234567890</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  try:
    target_cid = int(parts[0])
  except ValueError:
    await message.answer(
        "Guruh ID noto'g'ri formatda (masalan: <code>-1001234567890</code>).",
        parse_mode=ParseMode.HTML,
    )
    return

  text_arg = parts[1].strip() if len(parts) > 1 else ""
  reply_msg = message.reply_to_message

  if not reply_msg and not text_arg:
    await message.answer(
        "E'lon matnini yozing yoki biror xabar/rasm/videoga <b>reply</b> qiling.",
        parse_mode=ParseMode.HTML,
    )
    return

  try:
    msg_id = 0
    if reply_msg:
      copied = await bot.copy_message(
          chat_id=target_cid,
          from_chat_id=reply_msg.chat.id,
          message_id=reply_msg.message_id,
      )
      msg_id = int(getattr(copied, "message_id", 0) or 0)
    else:
      sent_msg = await bot.send_message(chat_id=target_cid, text=text_arg)
      msg_id = int(sent_msg.message_id)
    preview = (reply_msg.text or reply_msg.caption or "[Media e'lon]") if reply_msg else text_arg
    bid = await create_broadcast_record("single", preview, [(target_cid, msg_id)] if msg_id else [])
    await message.answer(
        f"✅ E'lon #{bid} faqat <code>{target_cid}</code> guruhiga yuborildi.",
        parse_mode=ParseMode.HTML,
    )
  except Exception as exc:
    await message.answer(
        f"❌ Yuborib bo'lmadi: <code>{html.escape(str(exc))}</code>",
        parse_mode=ParseMode.HTML,
    )


@dp.message(Command("chiq"))
async def cmd_chiq(message: types.Message, command: CommandObject):
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  args = (command.args or "").strip().split()
  if not args:
    await message.answer(
        "Foydalanish: <code>/chiq &lt;chat_id&gt;</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  try:
    target_cid = int(args[0])
  except ValueError:
    await message.answer("Chat ID noto'g'ri formatda.")
    return

  left_ok = False
  leave_err = ""
  try:
    left_ok = bool(await bot.leave_chat(chat_id=target_cid))
  except Exception as exc:
    leave_err = str(exc)

  await remove_chat_record(target_cid, full_delete=True)

  if left_ok:
    await message.answer(
        f"🚪 Bot <code>{target_cid}</code> guruhidan chiqdi va"
        " <code>/guruhlar</code> ro'yxatidan o'chirildi.",
        parse_mode=ParseMode.HTML,
    )
  else:
    err_note = f" ({html.escape(leave_err)})" if leave_err else ""
    await message.answer(
        f"⚠️ Guruhdan chiqishda xabar{err_note}, lekin"
        f" <code>{target_cid}</code> bazadan va <code>/guruhlar</code>"
        " ro'yxatidan o'chirildi.",
        parse_mode=ParseMode.HTML,
    )


@dp.message(Command("qora_royxat"))
async def cmd_qora_royxat(message: types.Message, command: CommandObject):
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  args = (command.args or "").strip().split()
  if not args:
    await message.answer(
        "Foydalanish: <code>/qora_royxat &lt;chat_id&gt;</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  try:
    target_cid = int(args[0])
  except ValueError:
    await message.answer("Chat ID noto'g'ri formatda.")
    return

  await add_blacklisted_chat(target_cid)
  notice_sent, left_ok, leave_err = await send_notice_and_leave_blacklist(
      target_cid
  )

  notice_line = (
      "📩 Guruhga xabar qoldirildi."
      if notice_sent
      else "⚠️ Guruhga xabar yuborib bo'lmadi."
  )
  if left_ok:
    leave_line = "🚪 Bot guruhdan chiqdi va qora ro'yxatga kiritildi."
  else:
    err_note = f" ({html.escape(leave_err)})" if leave_err else ""
    leave_line = (
        f"⚠️ Guruhdan chiqishda xabar{err_note}, lekin"
        f" <code>{target_cid}</code> qora ro'yxatga kiritildi."
    )

  await message.answer(
      f"⛔ <code>{target_cid}</code>\n{notice_line}\n{leave_line}",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("qora_royxatdan_chiqar"))
async def cmd_qora_royxatdan_chiqar(
    message: types.Message, command: CommandObject
):
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  args = (command.args or "").strip().split()
  if not args:
    await message.answer(
        "Foydalanish:"
        " <code>/qora_royxatdan_chiqar &lt;chat_id&gt;</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  try:
    target_cid = int(args[0])
  except ValueError:
    await message.answer("Chat ID noto'g'ri formatda.")
    return

  await remove_blacklisted_chat(target_cid)
  await message.answer(
      f"✅ <code>{target_cid}</code> qora ro'yxatdan chiqarildi.",
      parse_mode=ParseMode.HTML,
  )


@dp.callback_query(F.data.startswith("back:"))
async def cb_back_to_tariffs(callback: types.CallbackQuery):
  cid_str = (callback.data or "").split(":", 1)[1]
  try:
    target_cid = int(cid_str)
  except ValueError:
    target_cid = 0

  if callback.from_user:
    pending_receipts.pop(callback.from_user.id, None)

  await callback.message.edit_text(
      format_tariffs_text(target_cid if target_cid != 0 else None),
      reply_markup=build_tariffs_keyboard(
          target_cid if target_cid != 0 else None
      ),
      parse_mode=ParseMode.HTML,
  )
  await callback.answer()


@dp.callback_query(F.data.startswith("paid:"))
async def cb_paid_clicked(callback: types.CallbackQuery):
  parts = (callback.data or "").split(":")
  if len(parts) != 3:
    await callback.answer()
    return

  _, code, cid_str = parts
  tariff = get_effective_tariff(code)
  try:
    target_cid = int(cid_str)
  except ValueError:
    target_cid = 0

  if callback.from_user:
    buyer_data = build_user_data(callback.from_user)
    if target_cid != 0:
      pending_buyers[target_cid] = buyer_data
    if tariff:
      pending_receipts[callback.from_user.id] = {
          "code": code,
          "label": tariff["label"],
          "days": tariff["days"],
          "base_days": tariff["base_days"],
          "bonus_days": tariff["bonus_days"],
          "price": tariff["price"],
          "is_friday_promo": tariff["is_friday_promo"],
          "chat_id": target_cid,
          "buyer_data": buyer_data,
      }

  cid_note = f"\n\nGuruh ID: <code>{target_cid}</code>" if target_cid != 0 else ""
  await callback.message.answer(
      "📸 Iltimos, to'lov qilinganligi to'g'risida rasm yoki chek"
      f" (screenshot) yuboring.{cid_note}",
      parse_mode=ParseMode.HTML,
  )
  await callback.answer()


def format_previous_tariff_text(target_cid: int) -> str:
  if not target_cid:
    return "Avvalgi tarif: <b>Ma'lumot yo'q</b>"
  info = chat_access.get(target_cid)
  if not info or "last_tariff_days" not in info or info.get("last_tariff_days") is None:
    return "Avvalgi tarif: <b>Hali faollashtirilmagan (yangi guruh)</b>"
  prev_days = info.get("last_tariff_days")
  if prev_days == 0:
    return "Avvalgi tarif: <b>Cheksiz (1 umrlik) tarifda ishlagan</b>"
  if prev_days == 1:
    return "Avvalgi tarif: <b>1 kunlik tarifda ishlagan</b>"
  if prev_days == 30:
    return "Avvalgi tarif: <b>1 oylik (30 kun) tarifda ishlagan</b>"
  if prev_days == 60:
    return "Avvalgi tarif: <b>2 oylik (60 kun) tarifda ishlagan</b>"
  if prev_days == 90:
    return "Avvalgi tarif: <b>3 oylik (90 kun) tarifda ishlagan</b>"
  return f"Avvalgi tarif: <b>{prev_days} kunlik tarifda ishlagan</b>"


@dp.callback_query(F.data.startswith("tar:"))
async def cb_select_tariff(callback: types.CallbackQuery):
  parts = (callback.data or "").split(":")
  if len(parts) != 3:
    await callback.answer()
    return

  _, code, cid_str = parts
  tariff = get_effective_tariff(code)
  if not tariff:
    await callback.answer("Noto'g'ri tarif", show_alert=True)
    return

  try:
    target_cid = int(cid_str)
  except ValueError:
    target_cid = 0

  user = callback.from_user
  buyer_data = build_user_data(user)
  if target_cid != 0 and user:
    pending_buyers[target_cid] = buyer_data

  admin_user_link = format_admin_profile_link_html(
      user.id if user else 0,
      buyer_data,
  )

  duration_title = tariff["label"].replace("ga", "lik")
  card_display = (
      html.escape(CARD_NUMBER) if CARD_NUMBER else "<i>Karta kiritilmagan</i>"
  )
  cid_line = f"\nGuruh ID: <code>{target_cid}</code>" if target_cid != 0 else ""

  if tariff["is_friday_promo"]:
    promo_header = (
        f"🕌 <b>JUMA AKSIYASI:</b> {html.escape(duration_title)} obuna"
        f" (<b>{tariff['base_days']} + {tariff['bonus_days']} = {tariff['days']} kun</b>)\n"
        f"50% chegirma bilan: <s>{html.escape(tariff['base_price'])}</s> → <b>{html.escape(tariff['price'])}</b>\n\n"
    )
    text = (
        f"{promo_header}"
        f"<code>{card_display}</code>\n\n"
        f"raqamiga <b>{html.escape(tariff['price'])}</b> o'tkazasiz🙂{cid_line}\n"
        "To'lov qilganingizdan so'ng pastdagi tugmachani bosib 👇 to'lov"
        " qilinganligi to'g'risida biror nimani (screenshot, rasm va h.k)"
        " yuborasiz"
    )
  else:
    text = (
        f"{html.escape(duration_title)} obuna uchun\n\n"
        f"<code>{card_display}</code>\n\n"
        f"raqamiga {html.escape(tariff['price'])} o'tkazasiz🙂{cid_line}\n"
        "To'lov qilganingizdan so'ng pastdagi tugmachani bosib 👇 to'lov"
        " qilinganligi to'g'risida biror nimani (screenshot, rasm va h.k)"
        " yuborasiz"
    )

  await callback.message.answer(
      text,
      reply_markup=build_payment_action_keyboard(code, target_cid),
      parse_mode=ParseMode.HTML,
  )

  if ADMIN_ID:
    days_val = tariff["days"]
    if tariff["is_friday_promo"]:
      days_info = (
          f"{tariff['base_days']} + {tariff['bonus_days']} = {days_val} kun"
          " (Juma 50% chegirma)"
      )
    else:
      days_info = f"{days_val} kun" if days_val is not None else "Cheksiz"
    activate_cmd = build_activate_command(target_cid, days_val)
    prev_tariff_line = format_previous_tariff_text(target_cid)
    try:
      await bot.send_message(
          chat_id=ADMIN_ID,
          text=(
              "💳 <b>Yangi tarif tanlandi!</b>\n\n"
              f"Foydalanuvchi: {admin_user_link}\n"
              f"Guruh ID: <code>{target_cid}</code>\n"
              f"{prev_tariff_line}\n"
              f"Yangi tarif: <b>{html.escape(tariff['label'])}</b>"
              f" ({html.escape(tariff['price'])}, {days_info})\n\n"
              f"Uyg'otish buyrug'i:\n<code>{activate_cmd}</code>"
          ),
          parse_mode=ParseMode.HTML,
      )
    except Exception:
      pass

  await callback.answer()


@dp.callback_query(F.data.startswith("approve:"))
async def cb_admin_approve(callback: types.CallbackQuery):
  if (
      not ADMIN_ID
      or not callback.from_user
      or callback.from_user.id != ADMIN_ID
  ):
    await callback.answer("Siz admin emassiz!", show_alert=True)
    return

  parts = (callback.data or "").split(":")
  if len(parts) != 4:
    await callback.answer("Noto'g'ri ma'lumot", show_alert=True)
    return

  _, cid_str, days_str, buyer_str = parts
  try:
    target_cid = int(cid_str)
    days_raw = int(days_str)
    buyer_id = int(buyer_str)
  except ValueError:
    await callback.answer("ID formatida xatolik", show_alert=True)
    return

  if target_cid == 0:
    await callback.answer(
        "Guruh ID topilmadi! Qo'lda /faollashtir <guruh_id> <kun> yuboring.",
        show_alert=True,
    )
    return

  days = days_raw if days_raw > 0 else None
  extra_status = await activate_group_and_notify(
      target_cid,
      days,
      callback.from_user,
      buyer_id=buyer_id if buyer_id else None,
  )
  expiry_text = get_expiry_text(target_cid)

  try:
    old_caption = callback.message.caption or ""
    await callback.message.edit_caption(
        caption=(
            f"{old_caption}\n\n"
            f"✅ <b>Tasdiqlandi va uyg'otildi!</b>\n"
            f"Muddat: <b>{html.escape(expiry_text)}</b>"
            f"{extra_status}"
        ),
        reply_markup=None,
        parse_mode=ParseMode.HTML,
    )
  except Exception:
    await callback.message.answer(
        f"✅ Bot uyg'otildi!\n"
        f"Chat ID: <code>{target_cid}</code>\n"
        f"Amal qilish muddati: <b>{html.escape(expiry_text)}</b>"
        f"{extra_status}",
        parse_mode=ParseMode.HTML,
    )

  if buyer_id:
    try:
      await bot.send_message(
          chat_id=buyer_id,
          text=(
              "🎉 <b>To'lovingiz tasdiqlandi va bot uyg'otildi!</b>\n"
              f"Amal qilish muddati: <b>{html.escape(expiry_text)}</b>\n\n"
              "Endi guruhda /next buyrug'i bilan viktorinani boshlashingiz"
              " mumkin."
          ),
          parse_mode=ParseMode.HTML,
      )
    except Exception:
      pass

  await callback.answer("✅ Bot uyg'otildi!")


@dp.message(Command("faollashtir"))
async def cmd_faollashtir(message: types.Message, command: CommandObject):
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  args = (command.args or "").strip().split()
  if len(args) < 1:
    await message.answer(
        "Foydalanish: <code>/faollashtir <chat_id> [kun]</code>\n"
        "Masalan: <code>/faollashtir -1001234567890 15</code>\n"
        "Cheksiz muddat uchun kun yozmang: <code>/faollashtir"
        " -1001234567890</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  try:
    target_cid = int(args[0])
  except ValueError:
    await message.answer("Chat ID noto'g'ri formatda.")
    return

  days = None
  if len(args) >= 2:
    try:
      days = int(args[1])
      if days <= 0:
        days = None
    except ValueError:
      days = None

  extra_status = await activate_group_and_notify(
      target_cid, days, message.from_user
  )

  await message.answer(
      f"✅ Bot uyg'otildi!\n"
      f"Chat ID: <code>{target_cid}</code>\n"
      f"Amal qilish muddati: <b>{html.escape(get_expiry_text(target_cid))}</b>"
      f"{extra_status}",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("ochirish"))
async def cmd_ochirish(message: types.Message, command: CommandObject):
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  args = (command.args or "").strip().split()
  if not args:
    await message.answer(
        "Foydalanish: <code>/ochirish &lt;chat_id&gt;</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  try:
    target_cid = int(args[0])
  except ValueError:
    await message.answer("Chat ID noto'g'ri formatda.")
    return

  existing = chat_access.get(
      target_cid,
      {
          "active": False,
          "expires_at": None,
          "title": "",
          "username": "",
          "in_group": True,
      },
  )
  existing["active"] = False
  existing["expires_at"] = None
  chat_access[target_cid] = existing
  await persist_chat_access(target_cid)

  sleep_notice = (
      "To'lov qilish bo'yicha ayyorlik ishlatilinib uyg'otilganini bilgan"
      " bot yana uyquga ketti!"
  )
  group_sent = False
  group_pinned = False
  try:
    sent_msg = await bot.send_message(chat_id=target_cid, text=sleep_notice)
    group_sent = True
    try:
      await bot.pin_chat_message(
          chat_id=target_cid,
          message_id=sent_msg.message_id,
          disable_notification=True,
      )
      group_pinned = True
    except Exception:
      group_pinned = False
  except Exception:
    group_sent = False

  if group_sent and group_pinned:
    extra_status = "\n📩 Guruhga xabar yuborildi va qadab (pin) qo'yildi."
  elif group_sent:
    extra_status = (
        "\n📩 Guruhga xabar yuborildi, lekin qadab bo'lmadi (botga pin huquqi"
        " berilganini tekshiring)."
    )
  else:
    extra_status = (
        "\n⚠️ Guruhga xabar yuborib bo'lmadi (bot guruhda bormi tekshiring)."
    )

  await message.answer(
      f"🔒 Guruh o'chirildi: <code>{target_cid}</code>{extra_status}",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("holat"))
async def cmd_holat(message: types.Message, command: CommandObject):
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  args = (command.args or "").strip().split()
  if not args:
    await message.answer(
        "Foydalanish: <code>/holat <chat_id></code>",
        parse_mode=ParseMode.HTML,
    )
    return

  try:
    target_cid = int(args[0])
  except ValueError:
    await message.answer("Chat ID noto'g'ri formatda.")
    return

  active = await is_group_active(target_cid)
  status_label = "Uyg'oq" if active else "Uxlayabdi"
  await message.answer(
      f"Chat ID: <code>{target_cid}</code>\n"
      f"Holat: <b>{status_label}</b>\n"
      f"Muddat: <b>{html.escape(get_expiry_text(target_cid))}</b>",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("next"))
async def cmd_next(message: types.Message):
  if message.chat.type != "private":
    await record_group_seen(message.chat, in_group=True)
    if not await is_group_active(message.chat.id):
      await send_sleeping_group_message(message)
      return

  questions = load_questions()
  if not questions:
    await message.answer("Hozircha questions.json faylida savollar yo'q!")
    return

  chat_game = await get_chat_game(message.chat.id)
  await send_question(message, chat_game, questions)


@dp.message(Command("reyting"))
async def cmd_reyting(message: types.Message):
  if message.chat.type != "private":
    await record_group_seen(message.chat, in_group=True)
    if not await is_group_active(message.chat.id):
      await send_sleeping_group_message(message)
      return

  chat_game = await get_chat_game(message.chat.id)
  await message.answer(
      format_scores_text(chat_game["scores"]), parse_mode=ParseMode.HTML
  )


def _canonical_entity_key(uid_int: int, info: dict) -> tuple[str, str]:
  """Bir xil kanal yoki foydalanuvchining turli ID/hash yozuvlarini bitta kalitga birlashtiradi."""
  uname = str(info.get("username") or "").strip().lstrip("@").lower()
  if uname:
    return ("username", uname)
  name = str(info.get("name") or "").strip().lower()
  if name and not name.startswith("foydalanuvchi (") and not name.startswith("kanal (-"):
    return ("name", name)
  return ("id", str(uid_int))

def _collect_excluded_entity_keys() -> set[tuple[str, str]]:
  excluded_keys: set[tuple[str, str]] = set()
  if not global_excluded_users:
    return excluded_keys
  for uid_int in global_excluded_users:
    excluded_keys.add(("id", str(uid_int)))
  for gdata in games.values():
    if not isinstance(gdata, dict):
      continue
    scores = gdata.get("scores", {})
    if not isinstance(scores, dict):
      continue
    for uid, info in scores.items():
      if not isinstance(info, dict):
        continue
      try:
        uid_int = int(uid)
      except (TypeError, ValueError):
        continue
      if uid_int in global_excluded_users:
        uname = str(info.get("username") or "").strip().lstrip("@").lower()
        name = str(info.get("name") or "").strip().lower()
        if uname:
          excluded_keys.add(("username", uname))
        if name and not name.startswith("foydalanuvchi (") and not name.startswith("kanal (-"):
          excluded_keys.add(("name", name))
  return excluded_keys


def format_global_top20_text(all_games: dict) -> str:
  totals: dict[tuple[str, str], dict] = {}
  excluded_keys = _collect_excluded_entity_keys()

  for gdata in all_games.values():
    if not isinstance(gdata, dict):
      continue
    scores = gdata.get("scores", {})
    if not isinstance(scores, dict):
      continue
    for uid, info in scores.items():
      if not isinstance(info, dict):
        continue
      try:
        uid_int = int(uid)
      except (TypeError, ValueError):
        continue
      if uid_int in global_excluded_users:
        continue
      ekey = _canonical_entity_key(uid_int, info)
      if ekey in excluded_keys or ("id", str(uid_int)) in excluded_keys:
        continue
      raw_pts = info.get("score", 0)
      try:
        pts = int(float(raw_pts))
      except (TypeError, ValueError):
        pts = 0
      if pts <= 0:
        continue
      name = str(info.get("name") or "O'yinchi").strip() or "O'yinchi"
      if ekey not in totals:
        totals[ekey] = {"name": name, "score": 0}
      else:
        if name and name != "O'yinchi":
          totals[ekey]["name"] = name
      totals[ekey]["score"] += pts

  if not totals:
    return "Hozircha guruhlarda umumiy reyting ballari yo'q."

  top_20 = sorted(
      totals.items(), key=lambda item: item[1]["score"], reverse=True
  )[:20]

  lines = ["🏆 <b>BARCHA GURUHLAR BO'YICHA UMUMIY REYTING (TOP 20):</b>\n"]
  for idx, (_, data) in enumerate(top_20, start=1):
    medal = (
        "🥇 "
        if idx == 1
        else ("🥈 " if idx == 2 else ("🥉 " if idx == 3 else "🎖️ "))
    )
    safe_name = html.escape(str(data.get("name") or "O'yinchi"))
    lines.append(f"{medal}{safe_name} — {data['score']} ball")

  return "\n".join(lines)


@dp.message(Command("umumiyreyting", "umumiyteyting"))
async def cmd_umumiyreyting(message: types.Message):
  if message.chat.type != "private":
    await record_group_seen(message.chat, in_group=True)
    if not await is_group_active(message.chat.id):
      await send_sleeping_group_message(message)
      return

  await message.answer(
      format_global_top20_text(games), parse_mode=ParseMode.HTML
  )


def _find_target_users_in_map(
    users_map: dict[int, dict], query: str, reply_user: types.User | None
) -> list[int]:
  matched_ids: list[int] = []
  if reply_user and reply_user.id in users_map:
    matched_ids.append(reply_user.id)
    return matched_ids

  q_clean = query.strip()
  if not q_clean:
    return matched_ids

  if q_clean.lstrip("-").isdigit():
    uid_target = int(q_clean)
    if uid_target in users_map:
      matched_ids.append(uid_target)
    return matched_ids

  q_lower = q_clean.lstrip("@").lower()
  for uid, info in users_map.items():
    if not isinstance(info, dict):
      continue
    uname = str(info.get("username") or "").strip().lstrip("@").lower()
    name = str(info.get("name") or "").strip().lower()
    if (uname and uname == q_lower) or (name and name == q_lower):
      matched_ids.append(uid)

  if not matched_ids and len(q_lower) >= 2:
    for uid, info in users_map.items():
      if not isinstance(info, dict):
        continue
      uname = str(info.get("username") or "").strip().lstrip("@").lower()
      name = str(info.get("name") or "").strip().lower()
      if (uname and q_lower in uname) or (name and q_lower in name):
        matched_ids.append(uid)

  return matched_ids


def _collect_all_known_users() -> dict[int, dict]:
  all_users_map: dict[int, dict] = {}
  for gdata in games.values():
    if not isinstance(gdata, dict):
      continue
    sc = gdata.get("scores", {})
    if not isinstance(sc, dict):
      continue
    for uid, info in sc.items():
      if isinstance(info, dict):
        try:
          uid_int = int(uid)
        except (TypeError, ValueError):
          continue
        if uid_int not in all_users_map:
          all_users_map[uid_int] = dict(info)
        else:
          if info.get("name") and info.get("name") != "O'yinchi":
            all_users_map[uid_int]["name"] = info["name"]
          if info.get("username"):
            all_users_map[uid_int]["username"] = info["username"]

  for uid_int in global_excluded_users:
    if uid_int not in all_users_map:
      all_users_map[uid_int] = {"name": f"Foydalanuvchi ({uid_int})", "username": ""}
  return all_users_map


@dp.message(Command("reytingdan_ochir"))
async def cmd_reytingdan_ochir(message: types.Message, command: CommandObject):
  """Faqat ADMIN_ID uchun: foydalanuvchini guruh reytingidan olib tashlaydi, BALLARNI O'CHIRMAYDI."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  raw_args = (command.args or "").strip()
  reply_user = (
      message.reply_to_message.from_user
      if message.reply_to_message and message.reply_to_message.from_user
      else None
  )
  if (
      not reply_user
      and message.reply_to_message
      and message.reply_to_message.sender_chat
  ):
    sc = message.reply_to_message.sender_chat
    reply_user = types.User(
        id=int(sc.id),
        is_bot=False,
        first_name=(sc.title or sc.username or "Kanal")[:64],
        username=sc.username,
    )

  target_cid = message.chat.id
  user_query = raw_args

  parts = raw_args.split(maxsplit=1)
  if parts and parts[0].startswith("-") and parts[0][1:].isdigit():
    target_cid = int(parts[0])
    user_query = parts[1].strip() if len(parts) > 1 else ""

  if target_cid not in games or not games[target_cid].get("scores"):
    await message.answer("Bu guruh reytingida hali hech kim yo'q.")
    return

  scores = games[target_cid]["scores"]
  matched_ids = _find_target_users_in_map(scores, user_query, reply_user)

  if not matched_ids:
    await message.answer(
        "❌ Foydalanuvchi topilmadi.\n"
        "Foydalanish:\n"
        "• Guruhda xabariga reply qilib: <code>/reytingdan_ochir</code>\n"
        "• Yoki: <code>/reytingdan_ochir &lt;user_id | @username | ism&gt;</code>\n"
        "• Shaxsiy chatdan: <code>/reytingdan_ochir &lt;guruh_id&gt; &lt;user_id | @username | ism&gt;</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  if len(matched_ids) > 1:
    lines = ["⚠️ Bir nechta mos foydalanuvchi topildi, aniq ID bilan kiriting:\n"]
    for uid in matched_ids:
      u_name = html.escape(str(scores[uid].get("name") or "O'yinchi"))
      lines.append(f"• {u_name} — <code>{uid}</code> ({scores[uid].get('score', 0)} ball)")
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)
    return

  target_uid = matched_ids[0]
  scores[target_uid]["hidden_in_group"] = True
  await persist_state(target_cid)

  u_name = html.escape(str(scores[target_uid].get("name") or "O'yinchi"))
  u_score = int(scores[target_uid].get("score", 0))
  await message.answer(
      f"🚫 <b>{u_name}</b> (<code>{target_uid}</code>) guruh reytingidan"
      f" olib tashlandi (ballari saqlab qolindi: <b>{u_score} ball</b>).",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("umumiydan_ochir"))
async def cmd_umumiydan_ochir(message: types.Message, command: CommandObject):
  """Faqat ADMIN_ID uchun: foydalanuvchini umumiy reytingdan chiqaradi, BALLARNI O'CHIRMAYDI."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  raw_args = (command.args or "").strip()
  reply_user = (
      message.reply_to_message.from_user
      if message.reply_to_message and message.reply_to_message.from_user
      else None
  )
  if (
      not reply_user
      and message.reply_to_message
      and message.reply_to_message.sender_chat
  ):
    sc = message.reply_to_message.sender_chat
    reply_user = types.User(
        id=int(sc.id),
        is_bot=False,
        first_name=(sc.title or sc.username or "Kanal")[:64],
        username=sc.username,
    )

  all_users_map = _collect_all_known_users()
  matched_ids = _find_target_users_in_map(all_users_map, raw_args, reply_user)

  if not matched_ids:
    await message.answer(
        "❌ Umumiy reyting ro'yxatidan foydalanuvchi topilmadi.\n"
        "Foydalanish:\n"
        "• Xabariga reply qilib: <code>/umumiydan_ochir</code>\n"
        "• Yoki: <code>/umumiydan_ochir &lt;user_id | @username | ism&gt;</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  if len(matched_ids) > 1:
    lines = ["⚠️ Bir nechta mos foydalanuvchi topildi, aniq ID bilan kiriting:\n"]
    for uid in matched_ids:
      u_name = html.escape(str(all_users_map[uid].get("name") or "O'yinchi"))
      lines.append(f"• {u_name} — <code>{uid}</code>")
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)
    return

  target_uid = matched_ids[0]
  removed_name = html.escape(str(all_users_map[target_uid].get("name") or "O'yinchi"))
  await add_global_excluded_user(target_uid)

  await message.answer(
      f"🚫 <b>{removed_name}</b> (<code>{target_uid}</code>) umumiy"
      " reytingdan chiqarildi (ballari o'chirilmadi; yana yangi ball olsa"
      " ham umumiy reytingga qo'shilmaydi. Qayta kiritish uchun"
      f" <code>/umumiyga_qosh {target_uid}</code> buyrug'ini bering).",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("reyting_tekshir"), F.chat.type == "private")
async def cmd_reyting_tekshir(message: types.Message, command: CommandObject):
  """Faqat ADMIN_ID uchun: foydalanuvchi yoki kanalning barcha guruhlardagi ballarini va umumiy reyting holatini ko'rsatadi."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  query = (command.args or "").strip()
  if not query:
    await message.answer(
        "Foydalanish: <code>/reyting_tekshir &lt;ism | @username | id | ball&gt;</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  q_low = query.lstrip("@").lower()
  is_num = query.lstrip("-").isdigit()
  num_val = int(query) if is_num else None

  found_rows = []
  total_pts = 0

  for cid, gdata in games.items():
    if not isinstance(gdata, dict):
      continue
    sc = gdata.get("scores", {})
    if not isinstance(sc, dict):
      continue
    g_title = str(chat_access.get(cid, {}).get("title") or f"Guruh ({cid})")
    for uid, info in sc.items():
      if not isinstance(info, dict):
        continue
      try:
        uid_int = int(uid)
      except (TypeError, ValueError):
        continue
      u_name = str(info.get("name") or "")
      u_uname = str(info.get("username") or "").lstrip("@")
      try:
        pts = int(float(info.get("score", 0)))
      except (TypeError, ValueError):
        pts = 0
      match = False
      if is_num and (uid_int == num_val or pts == num_val):
        match = True
      elif q_low and (
          q_low in u_name.lower()
          or (u_uname and q_low in u_uname.lower())
          or (u_uname and q_low in f"@{u_uname.lower()}")
      ):
        match = True
      if match:
        total_pts += pts
        excl = "Ha (chiqarilgan)" if uid_int in global_excluded_users else "Yo'q"
        uname_str = f" (@{html.escape(u_uname)})" if u_uname else ""
        found_rows.append(
            f"• <b>{html.escape(g_title)}</b> (<code>{cid}</code>): "
            f"<b>{html.escape(u_name)}</b>{uname_str} (<code>{uid_int}</code>) — <b>{pts} ball</b> | Chiqarilganmi: <b>{excl}</b>"
        )

  if not found_rows:
    await message.answer(
        f"🔍 <code>{html.escape(query)}</code> bo'yicha hech qanday ball topilmadi.\n"
        f"Agar kanalni qo'lda 39700 ball bilan umumiy reytingga qo'shmoqchi bo'lsangiz:\n"
        f"<code>/umumiyga_qosh {html.escape(query)} | 39700</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  text = (
      f"🔍 <b>Tekshiruv natijasi ({html.escape(query)}):</b>\n"
      f"Jami ball: <b>{total_pts} ball</b>\n\n"
      + "\n".join(found_rows)
  )
  await message.answer(text, parse_mode=ParseMode.HTML)


@dp.message(Command("ochirilganlar"), F.chat.type == "private")
async def cmd_ochirilganlar(message: types.Message):
  """Faqat ADMIN_ID uchun: umumiy reytingdan chiqarilgan foydalanuvchi va kanallar ro'yxatini ID bilan ko'rsatadi."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  if not global_excluded_users:
    await message.answer("Hozircha umumiy reytingdan chiqarilgan hech kim yo'q.")
    return

  all_users_map = _collect_all_known_users()
  lines = [f"📋 <b>Umumiy reytingdan chiqarilganlar ({len(global_excluded_users)} ta):</b>\n"]
  for idx_num, uid in enumerate(sorted(global_excluded_users), start=1):
    info = all_users_map.get(uid, {})
    u_name = html.escape(str(info.get("name") or f"Foydalanuvchi ({uid})"))
    uname = str(info.get("username") or "").strip().lstrip("@")
    uname_part = f" (@{html.escape(uname)})" if uname else ""
    lines.append(
        f"{idx_num}. <b>{u_name}</b>{uname_part} — <code>{uid}</code>\n"
        f"   Qayta qo'shish: <code>/umumiyga_qosh {uid}</code>"
    )

  await send_long_html_blocks(message, lines)


@dp.message(Command("umumiyga_qosh"))
async def cmd_umumiyga_qosh(message: types.Message, command: CommandObject):
  """Faqat ADMIN_ID uchun: foydalanuvchi yoki kanalni umumiy reytingga qo'shadi."""
  if not ADMIN_ID or not message.from_user or message.from_user.id != ADMIN_ID:
    return

  raw_args = (command.args or "").strip()
  reply_user = (
      message.reply_to_message.from_user
      if message.reply_to_message and message.reply_to_message.from_user
      else None
  )
  if (
      not reply_user
      and message.reply_to_message
      and message.reply_to_message.sender_chat
  ):
    sc = message.reply_to_message.sender_chat
    reply_user = types.User(
        id=int(sc.id),
        is_bot=False,
        first_name=(sc.title or sc.username or "Kanal")[:64],
        username=sc.username,
    )

  query_part = raw_args
  explicit_points: int | None = None

  if "|" in raw_args:
    left_side, right_side = raw_args.rsplit("|", 1)
    r_clean = right_side.strip()
    if r_clean.lstrip("-").isdigit():
      explicit_points = int(r_clean)
      query_part = left_side.strip()
  else:
    tokens = raw_args.split()
    if len(tokens) >= 2 and tokens[-1].lstrip("-").isdigit():
      if tokens[0].lstrip("-").isdigit() or reply_user:
        explicit_points = int(tokens[-1])
        query_part = " ".join(tokens[:-1]).strip()

  all_users_map = _collect_all_known_users()
  matched_ids = _find_target_users_in_map(all_users_map, query_part, reply_user)

  target_uid: int | None = None
  display_label = ""
  resolved_username = ""
  found_existing = False

  if matched_ids:
    if len(matched_ids) > 1:
      lines = ["⚠️ Bir nechta mos foydalanuvchi topildi, aniq ID bilan kiriting:\n"]
      for uid in matched_ids:
        u_name = html.escape(str(all_users_map[uid].get("name") or "O'yinchi"))
        lines.append(f"• {u_name} — <code>{uid}</code>")
      await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)
      return
    target_uid = matched_ids[0]
    found_existing = True
    raw_name = str(all_users_map[target_uid].get("name") or "").strip()
    resolved_username = str(all_users_map[target_uid].get("username") or "").strip().lstrip("@")
    display_label = html.escape(raw_name if raw_name else str(target_uid))
  else:
    q_clean = query_part.strip()
    if q_clean.lstrip("-").isdigit():
      target_uid = int(q_clean)
      display_label = f"<code>{target_uid}</code>"
    elif reply_user:
      target_uid = int(reply_user.id)
      raw_name = get_display_name(reply_user)
      resolved_username = (reply_user.username or "").strip().lstrip("@")
      display_label = html.escape(raw_name)
    elif q_clean:
      import hashlib
      resolved_username = q_clean.lstrip("@") if q_clean.startswith("@") else ""
      manual_name = resolved_username or q_clean
      digest_num = int(hashlib.sha256(q_clean.lower().encode("utf-8")).hexdigest()[:10], 16)
      target_uid = -100000000000 - digest_num
      display_label = html.escape(manual_name)

  if not target_uid or target_uid == 0:
    await message.answer(
        "❌ Foydalanuvchi yoki kanal topilmadi.\n"
        "Foydalanish:\n"
        "• Xabariga reply qilib: <code>/umumiyga_qosh</code> yoki <code>/umumiyga_qosh 40000</code>\n"
        "• ID / nom bilan: <code>/umumiyga_qosh -1001234567890 40000</code>\n"
        "• Yoki: <code>/umumiyga_qosh Kanal Nomi | 40000</code>",
        parse_mode=ParseMode.HTML,
    )
    return

  await remove_global_excluded_user(target_uid)

  current_total = 0
  for gdata in games.values():
    if not isinstance(gdata, dict):
      continue
    sc = gdata.get("scores", {})
    if isinstance(sc, dict) and target_uid in sc and isinstance(sc[target_uid], dict):
      try:
        current_total += int(float(sc[target_uid].get("score", 0)))
      except (TypeError, ValueError):
        pass

  points_note = ""
  if explicit_points is not None:
    if not found_existing or current_total == 0:
      score_cid = message.chat.id if message.chat.type != "private" else None
      if score_cid is None:
        active_cids = [cid for cid in games.keys() if int(cid) < 0]
        score_cid = active_cids[0] if active_cids else -1009999999999
      chat_game = await get_chat_game(score_cid)
      sc = chat_game["scores"]
      clean_name_for_score = (
          html.unescape(display_label)
          if not display_label.startswith("<code>")
          else f"Kanal ({target_uid})"
      )
      sc[target_uid] = {
          "name": clean_name_for_score,
          "username": resolved_username,
          "score": explicit_points,
          "hidden_in_group": False,
      }
      await persist_state(score_cid)
      current_total = explicit_points
      points_note = f"\n📊 Umumiy balli: <b>{current_total} ball</b>"
    else:
      updated_any = False
      for g_cid, gdata in games.items():
        if isinstance(gdata, dict) and isinstance(gdata.get("scores"), dict) and target_uid in gdata["scores"]:
          gdata["scores"][target_uid]["score"] = explicit_points
          gdata["scores"][target_uid]["hidden_in_group"] = False
          await persist_state(g_cid)
          updated_any = True
          break
      current_total = explicit_points if updated_any else current_total
      points_note = f"\n📊 Umumiy balli: <b>{current_total} ball</b>"
  else:
    if not found_existing and current_total == 0:
      points_note = (
          "\n⚠️ Bu nom/ID bazadagi guruh ballarida topilmadi (0 ball).\n"
          "Agar guruhdagi 39700 ballini berib qo'shmoqchi bo'lsangiz:\n"
          f"<code>/umumiyga_qosh {html.unescape(display_label)} | 39700</code>"
      )
    else:
      points_note = f"\n📊 Hozirgi umumiy balli: <b>{current_total} ball</b>"

  await message.answer(
      f"✅ <b>{display_label}</b> (<code>{target_uid}</code>) umumiy"
      f" reytingda faol!{points_note}",
      parse_mode=ParseMode.HTML,
  )


@dp.message(Command("tugatish"))
async def cmd_tugatish(message: types.Message):
  if message.chat.type != "private":
    await record_group_seen(message.chat, in_group=True)
    if not await is_group_active(message.chat.id):
      await send_sleeping_group_message(message)
      return

  if not await is_user_admin(message):
    await message.answer(
        "⛔ Reytingni faqat guruh administratorlari yakunlashi mumkin."
    )
    return

  chat_game = await get_chat_game(message.chat.id)
  scores = chat_game["scores"]

  if not scores:
    chat_game["current_question"] = None
    await persist_state(message.chat.id)
    await message.answer(
        "Yakunlash uchun bu guruhda hozircha reyting ballari yo'q."
    )
    return

  text = format_scores_text(
      scores,
      title="🏁 Viktorina reytingi yakunlandi! Yakuniy natijalar:",
      mention_all=True,
  )
  text += (
      "\n\n🔄 Reyting tozalandi. Yangi o'yinni /next orqali boshlashingiz"
      " mumkin!"
  )

  chat_game["scores"] = {}
  chat_game["current_question"] = None
  await persist_state(message.chat.id)

  await message.answer(text, parse_mode=ParseMode.HTML)


@dp.message(F.chat.type == "private", F.photo)
async def handle_payment_photo(message: types.Message):
  if not message.from_user:
    return
  buyer_data = build_user_data(message.from_user)
  info = pending_receipts.pop(message.from_user.id, None)
  target_cid = info["chat_id"] if info else 0
  if target_cid == 0:
    for cid, b in pending_buyers.items():
      if b.get("id") == message.from_user.id:
        target_cid = cid
        break

  if target_cid != 0:
    pending_buyers[target_cid] = buyer_data

  days_val = info["days"] if info else 15
  if info:
    if info.get("is_friday_promo"):
      days_label = (
          f"{info['base_days']} + {info['bonus_days']} = {info['days']} kun"
          " (Juma aksiyasi)"
      )
    else:
      days_label = (
          f"{info['days']} kun" if info["days"] is not None else "Cheksiz"
      )
    tariff_text = f"{info['label']} ({info['price']}, {days_label})"
  else:
    days_label = f"{days_val} kun"
    tariff_text = f"Ko'rsatilmagan ({days_label})"

  auto_status = ""
  expiry_text = ""
  if target_cid != 0:
    days_arg = days_val if (days_val is not None and days_val > 0) else None
    auto_status = await activate_group_and_notify(
        target_cid,
        days_arg,
        message.from_user,
        buyer_id=message.from_user.id,
    )
    expiry_text = get_expiry_text(target_cid)
    await message.answer(
        "✅ Chek/rasm qabul qilindi va guruh avtomatik uyg'otildi!\n"
        f"Guruh ID: <code>{target_cid}</code>\n"
        f"Muddat: <b>{html.escape(expiry_text)}</b>\n\n"
        "Endi guruhda /next buyrug'i bilan o'yinni boshlashingiz mumkin.",
        parse_mode=ParseMode.HTML,
    )
  else:
    await message.answer(
        "✅ Chek/rasm qabul qilindi! Admin tekshiradi."
    )

  if ADMIN_ID and message.photo:
    admin_user_link = format_admin_profile_link_html(
        message.from_user.id, buyer_data
    )
    sleep_cmd = f"/ochirish {target_cid}" if target_cid != 0 else "/ochirish <guruh_id>"
    if target_cid != 0:
      admin_caption = (
          "🧾 <b>Yangi to'lov cheki (avtomatik uyg'otildi)!</b>\n\n"
          f"Foydalanuvchi: {admin_user_link}\n"
          f"Guruh ID: <code>{target_cid}</code>\n"
          f"Tarif: <b>{html.escape(tariff_text)}</b>\n"
          f"Muddat: <b>{html.escape(expiry_text)}</b>"
          f"{auto_status}\n\n"
          f"Soxta chek / muammo bo'lsa uxlatish:\n<code>{sleep_cmd}</code>"
      )
    else:
      admin_caption = (
          "🧾 <b>Yangi to'lov cheki (Guruh ID aniqlanmadi)!</b>\n\n"
          f"Foydalanuvchi: {admin_user_link}\n"
          f"Guruh ID: <code>{target_cid}</code>\n"
          f"Tarif: <b>{html.escape(tariff_text)}</b>\n\n"
          f"Uxlatish buyrug'i:\n<code>{sleep_cmd}</code>"
      )
    photo_file_id = message.photo[-1].file_id
    await record_payment_receipt(
        user_id=message.from_user.id,
        buyer_data=buyer_data,
        chat_id=target_cid,
        tariff_text=tariff_text,
        days=days_val if (days_val is not None and days_val > 0) else None,
        expiry_text=expiry_text,
        file_id=photo_file_id,
        status="auto_approved" if target_cid != 0 else "pending_id",
    )
    try:
      await bot.send_photo(
          chat_id=ADMIN_ID,
          photo=photo_file_id,
          caption=admin_caption,
          parse_mode=ParseMode.HTML,
      )
    except Exception:
      pass


@dp.message()
async def check_answer(message: types.Message):
  if message.chat.type != "private":
    await record_group_seen(message.chat, in_group=True)
    if message.reply_to_message:
      await capture_broadcast_reply(message)

  if not message.text or message.text.startswith("/"):
    return

  if message.chat.type != "private":
    if not await is_group_active(message.chat.id):
      return

  chat_game = await get_chat_game(message.chat.id)
  current_question = chat_game["current_question"]
  if not current_question:
    return

  raw_answer = current_question.get("answer", "")
  if isinstance(raw_answer, list):
    target_texts = [str(item) for item in raw_answer if str(item).strip()]
  else:
    target_texts = [str(raw_answer)] if str(raw_answer).strip() else []

  if not target_texts:
    return

  user_variants = normalize_answer(message.text)
  expected_variants = set()
  for ans in target_texts:
    expected_variants.update(normalize_answer(ans))

  if user_variants & expected_variants:
    if message.sender_chat and not message.from_user:
      user_id = int(message.sender_chat.id)
      user_name = (
          message.sender_chat.title
          or message.sender_chat.username
          or "Kanal"
      ).strip()
      username = (message.sender_chat.username or "").strip().lstrip("@")
    elif message.from_user and message.from_user.id == 777000 and message.sender_chat:
      user_id = int(message.sender_chat.id)
      user_name = (
          message.sender_chat.title
          or message.sender_chat.username
          or get_display_name(message.from_user)
      ).strip()
      username = (message.sender_chat.username or "").strip().lstrip("@")
    else:
      user_id = message.from_user.id if message.from_user else 0
      user_name = get_display_name(message.from_user)
      username = (
          message.from_user.username
          if message.from_user and message.from_user.username
          else ""
      )
    scores = chat_game["scores"]

    u_norm = username.strip().lstrip("@").lower()
    n_norm = user_name.strip().lower()
    migrated_pts = 0
    dup_ids_to_remove = []
    for existing_uid, existing_info in list(scores.items()):
      if int(existing_uid) == int(user_id) or not isinstance(existing_info, dict):
        continue
      e_uname = str(existing_info.get("username") or "").strip().lstrip("@").lower()
      e_name = str(existing_info.get("name") or "").strip().lower()
      same_entity = (u_norm and e_uname == u_norm) or (
          not u_norm and n_norm and e_name == n_norm and not e_name.startswith("kanal (-")
      )
      if same_entity:
        try:
          migrated_pts += int(float(existing_info.get("score", 0)))
        except (TypeError, ValueError):
          pass
        dup_ids_to_remove.append(existing_uid)

    for dup_uid in dup_ids_to_remove:
      scores.pop(dup_uid, None)

    if user_id not in scores:
      scores[user_id] = {"name": user_name, "username": username, "score": migrated_pts}
    else:
      scores[user_id]["name"] = user_name
      if username:
        scores[user_id]["username"] = username
      scores[user_id]["score"] = int(float(scores[user_id].get("score", 0))) + migrated_pts

    scores[user_id]["score"] += 100
    scores[user_id]["hidden_in_group"] = False
    raw_disp = (
        raw_answer[0]
        if isinstance(raw_answer, list) and raw_answer
        else raw_answer
    )
    correct_ans_display = html.escape(str(raw_disp).capitalize())
    winner_mention = format_mention_html(user_id, scores[user_id])

    await message.reply(
        "😇😇 TO'G'RI 😇😇\n"
        f"🕯 {correct_ans_display}\n\n"
        f"{winner_mention} sizga 100 ball berildi\n"
        f"{format_scores_text(scores, title='Ayni vaqtdagi natijalar 📊:', mention_all=False, winner_id=user_id)}",
        parse_mode=ParseMode.HTML,
    )

    await persist_state(message.chat.id)

    questions = load_questions()
    if questions:
      await send_question(message, chat_game, questions)
    else:
      chat_game["current_question"] = None
      await persist_state(message.chat.id)


def verify_telegram_init_data(init_data: str, max_age_seconds: int = 86400) -> dict | None:
  if not init_data or not TOKEN:
    return None
  try:
    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", "")
    if not received_hash:
      return None
    auth_date_raw = parsed.get("auth_date", "")
    try:
      auth_date = int(auth_date_raw)
    except ValueError:
      return None
    now_ts = int(datetime.now(timezone.utc).timestamp())
    if max_age_seconds > 0 and (now_ts - auth_date) > max_age_seconds:
      return None
    data_check_string = "\n".join(
        f"{k}={v}" for k, v in sorted(parsed.items())
    )
    secret_key = hmac.new(
        b"WebAppData", TOKEN.encode("utf-8"), hashlib.sha256
    ).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(computed_hash, received_hash):
      return None
    user_raw = parsed.get("user", "")
    if not user_raw:
      return None
    user_obj = json.loads(user_raw)
    if not isinstance(user_obj, dict):
      return None
    return user_obj
  except Exception:
    return None


def _get_init_data_from_request(request: web.Request) -> str:
  hdr = (request.headers.get("X-Telegram-Init-Data") or "").strip()
  if hdr:
    return hdr
  return (request.query.get("initData") or "").strip()


async def _require_admin_request(request: web.Request) -> tuple[bool, int]:
  if not ADMIN_ID:
    return False, 0
  init_data = _get_init_data_from_request(request)
  user_obj = verify_telegram_init_data(init_data)
  if not user_obj:
    return False, 0
  uid = int(user_obj.get("id") or 0)
  if uid != ADMIN_ID:
    return False, uid
  return True, uid


ADMIN_APP_HTML = r"""<!doctype html>
<html lang="uz">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Diniy Viktorina — Admin Panel</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root { --bg:#0f172a; --card:#1e293b; --text:#f8fafc; --muted:#94a3b8; --accent:#22c55e; --danger:#ef4444; --warn:#f59e0b; --border:#334155; }
    * { box-sizing:border-box; font-family:system-ui,-apple-system,sans-serif; }
    body { margin:0; padding:14px; background:var(--bg); color:var(--text); }
    h1 { font-size:18px; margin:0 0 12px; }
    .tabs { display:flex; gap:6px; overflow-x:auto; margin-bottom:12px; }
    .tab { padding:8px 12px; border:1px solid var(--border); border-radius:10px; background:var(--card); color:var(--text); cursor:pointer; font-size:13px; white-space:nowrap; }
    .tab.active { background:var(--accent); color:#052e16; border-color:var(--accent); font-weight:700; }
    .grid { display:grid; grid-template-columns:repeat(3,1fr); gap:8px; margin-bottom:12px; }
    .stat { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:10px; text-align:center; }
    .stat .n { font-size:20px; font-weight:700; }
    .stat .l { font-size:11px; color:var(--muted); }
    .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:12px; margin-bottom:10px; }
    .row { display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }
    .muted { color:var(--muted); font-size:12px; }
    input, textarea, select { width:100%; padding:9px 10px; border-radius:10px; border:1px solid var(--border); background:#0b1220; color:var(--text); margin-bottom:8px; font-size:14px; }
    button { padding:8px 12px; border-radius:9px; border:none; cursor:pointer; font-size:13px; font-weight:600; }
    .btn-ok { background:var(--accent); color:#052e16; }
    .btn-warn { background:var(--warn); color:#1f1300; }
    .btn-bad { background:var(--danger); color:#fff; }
    .btn-sec { background:#334155; color:#f8fafc; }
    .badge-on { color:#4ade80; font-weight:700; }
    .badge-off { color:#f87171; font-weight:700; }
    .two-btns { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:10px; }
    .settings-box { margin-top:10px; padding-top:10px; border-top:1px solid var(--border); display:flex; flex-direction:column; gap:8px; }
    .modal-backdrop { position:fixed; inset:0; background:rgba(2,6,23,0.78); display:none; align-items:center; justify-content:center; padding:16px; z-index:120; }
    .modal-card { width:100%; max-width:420px; background:var(--card); border:1px solid var(--border); border-radius:14px; padding:14px; }
    .link-box { background:#0b1220; border:1px solid var(--border); border-radius:10px; padding:10px; word-break:break-all; font-size:13px; margin:8px 0 10px; }
    .modal-actions { display:flex; flex-direction:column; gap:8px; }
    #denied { display:none; padding:24px; text-align:center; }
    #app { display:none; }
    .reply-node { margin-top:8px; padding:8px 10px; background:#0b1220; border-left:2px solid var(--accent); border-radius:8px; font-size:13px; }
    .reply-children { margin-left:14px; padding-left:8px; border-left:1px dashed var(--border); }
    .reply-meta { font-size:11px; color:var(--muted); margin-bottom:4px; }
    .reply-text { white-space:pre-wrap; word-break:break-word; }
    .toast { position:fixed; bottom:14px; left:14px; right:14px; background:#020617; border:1px solid var(--accent); padding:10px 12px; border-radius:10px; font-size:13px; display:none; z-index:150; }
  </style>
</head>
<body>
  <div id="denied" class="card">
    <h2>⛔ Ruxsat yo'q</h2>
    <p class="muted">Bu panel faqat admin uchun Telegram ichidan ochiladi.</p>
  </div>

  <div id="app">
    <div class="row" style="margin-bottom:12px;">
      <h1 style="margin:0;">🎛 Diniy Viktorina — Admin Panel</h1>
      <button class="btn-sec" id="restartBtn" onclick="restartPanel()">🔄 Restart</button>
    </div>
    <div class="grid">
      <div class="stat"><div class="n" id="sTotal">-</div><div class="l">Jami guruh</div></div>
      <div class="stat"><div class="n" id="sActive">-</div><div class="l">Uyg'oq</div></div>
      <div class="stat"><div class="n" id="sBlack">-</div><div class="l">Qora ro'yxat</div></div>
    </div>

    <div class="tabs">
      <button class="tab active" onclick="showTab('groups',this)">Guruhlar</button>
      <button class="tab" onclick="showTab('receipts',this)">Cheklar</button>
      <button class="tab" onclick="showTab('broadcast',this)">E'lon</button>
      <button class="tab" onclick="showTab('blacklist',this)">Qora ro'yxat</button>
      <button class="tab" onclick="showTab('ratings',this)">Reyting</button>
    </div>

    <div id="tab-groups">
      <input id="searchInput" placeholder="Guruh nomi yoki ID bo'yicha qidirish..." oninput="renderGroups()" />
      <div id="groupsList"></div>
    </div>

    <div id="tab-receipts" style="display:none;">
      <div id="receiptsList"></div>
    </div>

    <div id="tab-broadcast" style="display:none;">
      <div class="card">
        <div class="muted" style="margin-bottom:6px;">Barcha guruhlarga e'lon (/elon)</div>
        <textarea id="elonText" rows="4" placeholder="E'lon matnini kiriting..."></textarea>
        <div class="row">
          <button class="btn-ok" onclick="sendBroadcast()">Hamma guruhga yuborish</button>
          <button class="btn-warn" onclick="sendFriday()">Juma aksiyasi yuborish</button>
        </div>
      </div>
      <div class="card">
        <div class="muted" style="margin-bottom:6px;">Bitta guruhga e'lon (/guruh_elon)</div>
        <input id="singleCid" placeholder="-1001234567890" />
        <textarea id="singleText" rows="3" placeholder="Xabar matni..."></textarea>
        <button class="btn-sec" onclick="sendSingle()">Guruhga yuborish</button>
      </div>
      <div class="card">
        <div class="row" style="margin-bottom:8px;">
          <b>📨 Yuborilgan e'lonlar va reply'lar</b>
          <button class="btn-sec" onclick="loadBroadcasts()">🔄 Yangilash</button>
        </div>
        <div id="broadcastsList" class="muted">Yuklanmoqda...</div>
      </div>
    </div>

    <div id="tab-blacklist" style="display:none;">
      <div class="card">
        <div class="row">
          <input id="blCid" placeholder="-1001234567890" style="margin:0;flex:1;" />
          <button class="btn-bad" onclick="addBlacklist()">Qo'shish</button>
        </div>
      </div>
      <div id="blacklistList"></div>
    </div>

    <div id="tab-ratings" style="display:none;">
      <div class="card">
        <input id="ratingQuery" placeholder="Ism, @username, ID yoki ball..." />
        <button class="btn-ok" onclick="checkRating()">Tekshirish</button>
        <div id="ratingResult" class="muted" style="margin-top:10px;white-space:pre-wrap;"></div>
      </div>
      <div class="card">
        <div class="row">
          <input id="exclUid" placeholder="User/Kanal ID (umumiydan chiqarish / qaytarish)" style="margin:0;flex:1;" />
          <button class="btn-bad" onclick="excludeGlobal()">Chiqarish</button>
          <button class="btn-ok" onclick="includeGlobal()">Qo'shish</button>
        </div>
        <div class="row" style="margin-top:8px;">
          <button class="btn-sec" onclick="loadExcludedList()">📋 Chiqarilganlar ro'yxati</button>
          <button class="btn-sec" onclick="loadGlobalTop20()">🏆 Umumiy TOP-20</button>
        </div>
        <div id="excludedList" class="muted" style="margin-top:8px;white-space:pre-wrap;"></div>
      </div>
      <div class="card">
        <div class="muted" style="margin-bottom:6px;">Qo'lda faollashtirish / Holat tekshirish (/faollashtir, /holat)</div>
        <div class="row">
          <input id="manualCid" placeholder="Guruh ID (-100...)" style="margin:0;flex:1;" />
          <input id="manualDays" placeholder="Kun (bo'sh = cheksiz)" style="margin:0;width:120px;" />
        </div>
        <div class="two-btns">
          <button class="btn-ok" onclick="manualActivate()">⚡ Faollashtirish</button>
          <button class="btn-sec" onclick="manualStatus()">ℹ️ Holat</button>
        </div>
        <div id="manualStatusResult" class="muted" style="margin-top:8px;"></div>
      </div>
    </div>
  </div>

  <div class="modal-backdrop" id="receiptModal" onclick="if(event.target===this)closeReceiptModal()">
    <div class="modal-card">
      <div class="row">
        <b id="receiptModalTitle">Chek rasmi</b>
        <button class="btn-sec" onclick="closeReceiptModal()">✕</button>
      </div>
      <img id="receiptModalImg" src="" alt="Chek" style="width:100%;max-height:70vh;object-fit:contain;border-radius:10px;margin-top:10px;background:#0b1220;" />
    </div>
  </div>

  <div class="modal-backdrop" id="viewModal" onclick="if(event.target===this)closeViewModal()">
    <div class="modal-card">
      <div class="row">
        <b id="viewTitle">Guruh havolasi</b>
        <button class="btn-sec" onclick="closeViewModal()">✕</button>
      </div>
      <div class="muted" id="viewMeta" style="margin-top:4px;"></div>
      <div class="link-box" id="viewLinkText">Yuklanmoqda...</div>
      <div class="modal-actions">
        <button class="btn-ok" onclick="copyCurrentLink()">📋 Nusxa olish</button>
        <button class="btn-sec" onclick="enterCurrentGroup()">➡️ Kirish</button>
      </div>
    </div>
  </div>

  <div class="modal-backdrop" id="repliesModal" onclick="if(event.target===this)closeRepliesModal()">
    <div class="modal-card" style="max-width:520px;max-height:85vh;overflow-y:auto;">
      <div class="row">
        <b id="repliesModalTitle">E'lon javoblari (Reply)</b>
        <button class="btn-sec" onclick="closeRepliesModal()">✕</button>
      </div>
      <div class="muted" id="repliesModalMeta" style="margin-top:4px;"></div>
      <div id="repliesModalBody" style="margin-top:10px;"></div>
    </div>
  </div>

  <div class="toast" id="toast"></div>

  <script>
    const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
    if (tg) { tg.ready(); tg.expand(); }
    const initData = tg ? (tg.initData || "") : "";
    let GROUPS = [];
    let OPEN_SETTINGS = {};
    let CURRENT_VIEW_LINK = "";

    function showDenied(title, msg) {
      const d = document.getElementById("denied");
      d.innerHTML = `<h2>${escapeHtml(title)}</h2><p class="muted">${escapeHtml(msg)}</p>`;
      d.style.display = "block";
    }

    window.addEventListener("error", (ev) => {
      showDenied("⚠️ JS xatosi", (ev.message || "Noma'lum xato") + (ev.lineno ? ` (qator ${ev.lineno})` : ""));
    });
    window.addEventListener("unhandledrejection", (ev) => {
      const reason = ev.reason && ev.reason.message ? ev.reason.message : String(ev.reason || "Promise xatosi");
      showDenied("⚠️ Tarmoq/JS xatosi", reason);
    });

    function toast(msg) {
      const el = document.getElementById("toast");
      el.textContent = msg;
      el.style.display = "block";
      setTimeout(() => el.style.display = "none", 3000);
    }

    async function api(path, method="GET", body=null) {
      const opts = { method, headers: { "X-Telegram-Init-Data": initData, "Content-Type": "application/json" } };
      if (body) opts.body = JSON.stringify(body);
      const res = await fetch(path, opts);
      return await res.json();
    }

    function showTab(name, btn) {
      ["groups","receipts","broadcast","blacklist","ratings"].forEach(t => {
        document.getElementById("tab-" + t).style.display = (t === name) ? "block" : "none";
      });
      document.querySelectorAll(".tab").forEach(b => b.classList.remove("active"));
      if (btn) btn.classList.add("active");
      if (name === "groups") loadOverview();
      if (name === "receipts") loadReceipts();
      if (name === "broadcast") loadBroadcasts();
      if (name === "blacklist") loadBlacklist();
    }

    async function loadOverview() {
      if (!initData) {
        showDenied("⛔ Ruxsat yo'q", "Telegram initData topilmadi. Panelni faqat admin akkauntidan Open tugmasi orqali oching.");
        return;
      }
      try {
        const res = await fetch("/api/admin/overview", {
          headers: { "X-Telegram-Init-Data": initData, "Content-Type": "application/json" }
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          showDenied(`⛔ Ruxsat yo'q (${res.status})`, data.error || "initData tekshiruvdan o'tmadi");
          return;
        }
        document.getElementById("denied").style.display = "none";
        document.getElementById("app").style.display = "block";
        document.getElementById("sTotal").textContent = data.stats.total;
        document.getElementById("sActive").textContent = data.stats.active;
        document.getElementById("sBlack").textContent = data.stats.blacklisted;
        GROUPS = data.groups || [];
        renderGroups();
      } catch (e) {
        showDenied("⚠️ Yuklash xatosi", e.message || String(e));
      }
    }

    function toggleSettings(chat_id) {
      OPEN_SETTINGS[chat_id] = !OPEN_SETTINGS[chat_id];
      renderGroups();
    }

    function computeDaysFromInput(rawVal) {
      const val = (rawVal || "").trim();
      if (!val) return null;
      if (/^\d{4}-\d{2}-\d{2}$/.test(val)) {
        const target = new Date(val + "T23:59:59");
        const now = new Date();
        const diffDays = Math.ceil((target - now) / (1000 * 60 * 60 * 24));
        return diffDays > 0 ? diffDays : 0;
      }
      const num = Number(val);
      return Number.isFinite(num) && num > 0 ? Math.floor(num) : 0;
    }

    async function applyCustomExpiry(chat_id) {
      const inp = document.getElementById("expInput_" + chat_id);
      const raw = inp ? inp.value : "";
      const days = computeDaysFromInput(raw);
      if (days === null || days <= 0) {
        return toast("Kun soni (masalan 45) yoki sana (YYYY-MM-DD) kiriting");
      }
      await activateGroup(chat_id, days);
    }

    async function openViewModal(chat_id, title) {
      CURRENT_VIEW_LINK = "";
      document.getElementById("viewTitle").textContent = title || ("Guruh " + chat_id);
      document.getElementById("viewMeta").textContent = "ID: " + chat_id;
      document.getElementById("viewLinkText").textContent = "Havola yuklanmoqda...";
      document.getElementById("viewModal").style.display = "flex";
      const r = await api("/api/admin/group-link?chat_id=" + encodeURIComponent(chat_id));
      if (r && r.ok && r.link) {
        CURRENT_VIEW_LINK = r.link;
        document.getElementById("viewLinkText").textContent = r.link;
      } else {
        document.getElementById("viewLinkText").textContent = "Yopiq guruh (havola olish uchun botga admin huquqi bering)";
      }
    }

    function closeViewModal() {
      document.getElementById("viewModal").style.display = "none";
    }

    async function copyCurrentLink() {
      if (!CURRENT_VIEW_LINK) return toast("Nusxalanadigan havola yo'q");
      try {
        await navigator.clipboard.writeText(CURRENT_VIEW_LINK);
        toast("Havola nusxalandi");
      } catch (e) {
        toast("Nusxa olib bo'lmadi");
      }
    }

    function enterCurrentGroup() {
      if (!CURRENT_VIEW_LINK) return toast("Kirish uchun havola yo'q");
      if (tg && tg.openTelegramLink && CURRENT_VIEW_LINK.includes("t.me/")) {
        tg.openTelegramLink(CURRENT_VIEW_LINK);
      } else {
        window.open(CURRENT_VIEW_LINK, "_blank");
      }
    }

    function renderGroups() {
      const q = (document.getElementById("searchInput").value || "").toLowerCase();
      const box = document.getElementById("groupsList");
      const filtered = GROUPS.filter(g => String(g.chat_id).includes(q) || (g.title || "").toLowerCase().includes(q));
      if (!filtered.length) { box.innerHTML = "<div class='card muted'>Guruh topilmadi.</div>"; return; }
      box.innerHTML = filtered.map(g => {
        const isOpen = !!OPEN_SETTINGS[g.chat_id];
        return `
        <div class="card">
          <div>
            <b>${escapeHtml(g.title || ("Guruh " + g.chat_id))}</b>
            <div class="muted">ID: ${g.chat_id} • <span class="${g.active ? 'badge-on' : 'badge-off'}">${g.active ? "Uyg'oq" : "Uxlayabdi"}</span> • ${escapeHtml(g.expiry || "")}</div>
          </div>
          <div class="two-btns">
            <button class="btn-sec" onclick="openViewModal(${g.chat_id}, '${escapeJs(g.title || ("Guruh " + g.chat_id))}')">👁 Ko'rish</button>
            <button class="btn-ok" onclick="toggleSettings(${g.chat_id})">⚙️ Sozlamalar</button>
          </div>
          ${isOpen ? `
            <div class="settings-box">
              <input id="expInput_${g.chat_id}" placeholder="Kun (masalan 45) yoki sana (2026-05-01)" />
              <button class="btn-ok" onclick="applyCustomExpiry(${g.chat_id})">📅 Muddat o'rnatish</button>
              <button class="btn-warn" onclick="sleepGroup(${g.chat_id})">😴 Uxlatish</button>
              <button class="btn-sec" onclick="leaveGroup(${g.chat_id})">🚪 Chiqish</button>
              <button class="btn-bad" onclick="blacklistGroup(${g.chat_id})">⛔ Qora ro'yxat</button>
            </div>
          ` : ""}
        </div>
      `;
      }).join("");
    }

    function escapeHtml(s) {
      return String(s).replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
    }
    function escapeJs(s) {
      return String(s).replace(/\\/g, "\\\\").replace(/'/g, "\\'");
    }

    async function activateGroup(chat_id, days) {
      const r = await api("/api/admin/activate", "POST", { chat_id, days });
      toast(r.ok ? "Muddat o'rnatildi" : (r.error || "Xato"));
      loadOverview();
    }
    async function sleepGroup(chat_id) {
      const r = await api("/api/admin/sleep", "POST", { chat_id });
      toast(r.ok ? "Uxlatildi" : (r.error || "Xato"));
      loadOverview();
    }
    async function leaveGroup(chat_id) {
      const r = await api("/api/admin/leave", "POST", { chat_id });
      toast(r.ok ? "Chiqildi" : (r.error || "Xato"));
      loadOverview();
    }
    async function blacklistGroup(chat_id) {
      const r = await api("/api/admin/blacklist/add", "POST", { chat_id });
      toast(r.ok ? "Qora ro'yxatga qo'shildi" : (r.error || "Xato"));
      loadOverview();
    }
    async function addBlacklist() {
      const chat_id = Number(document.getElementById("blCid").value);
      if (!chat_id) return toast("ID kiriting");
      await blacklistGroup(chat_id);
      loadBlacklist();
    }
    async function loadBlacklist() {
      const r = await api("/api/admin/blacklist");
      const box = document.getElementById("blacklistList");
      const ids = r.items || [];
      if (!ids.length) { box.innerHTML = "<div class='card muted'>Qora ro'yxat bo'sh.</div>"; return; }
      box.innerHTML = ids.map(cid => `
        <div class="card row">
          <div><b>${cid}</b></div>
          <button class="btn-ok" onclick="unblacklist(${cid})">Chiqarish</button>
        </div>
      `).join("");
    }
    async function unblacklist(chat_id) {
      const r = await api("/api/admin/blacklist/remove", "POST", { chat_id });
      toast(r.ok ? "Chiqarildi" : (r.error || "Xato"));
      loadBlacklist();
      loadOverview();
    }
    async function sendBroadcast() {
      const text = document.getElementById("elonText").value.trim();
      if (!text) return toast("Matn kiriting");
      const r = await api("/api/admin/broadcast", "POST", { text });
      toast(r.ok ? `Yuborildi: ${r.sent}, xato: ${r.failed}` : (r.error || "Xato"));
      if (r.ok) loadBroadcasts();
    }
    async function sendFriday() {
      const r = await api("/api/admin/friday-promo", "POST", {});
      toast(r.ok ? `Juma e'loni: ${r.sent} ta` : (r.error || "Xato"));
      if (r.ok) loadBroadcasts();
    }
    async function sendSingle() {
      const chat_id = Number(document.getElementById("singleCid").value);
      const text = document.getElementById("singleText").value.trim();
      if (!chat_id || !text) return toast("ID va matn kiriting");
      const r = await api("/api/admin/broadcast-single", "POST", { chat_id, text });
      toast(r.ok ? "Yuborildi" : (r.error || "Xato"));
      if (r.ok) loadBroadcasts();
    }
    async function checkRating() {
      const q = document.getElementById("ratingQuery").value.trim();
      const r = await api("/api/admin/ratings/check?q=" + encodeURIComponent(q));
      document.getElementById("ratingResult").textContent = r.text || "Topilmadi";
    }
    async function excludeGlobal() {
      const user_id = Number(document.getElementById("exclUid").value);
      if (!user_id) return toast("ID kiriting");
      const r = await api("/api/admin/ratings/exclude", "POST", { user_id });
      toast(r.ok ? "Umumiydan chiqarildi" : (r.error || "Xato"));
    }
    async function includeGlobal() {
      const user_id = Number(document.getElementById("exclUid").value);
      if (!user_id) return toast("ID kiriting");
      const r = await api("/api/admin/ratings/include", "POST", { user_id });
      toast(r.ok ? "Umumiyga qo'shildi" : (r.error || "Xato"));
    }


    let RECEIPTS = [];
    async function loadReceipts() {
      const r = await api("/api/admin/receipts");
      const box = document.getElementById("receiptsList");
      if (!r || !r.ok) { box.innerHTML = "<div class='card muted'>Cheklarni yuklab bo'lmadi.</div>"; return; }
      RECEIPTS = r.items || [];
      if (!RECEIPTS.length) { box.innerHTML = "<div class='card muted'>Hozircha cheklar yo'q.</div>"; return; }
      box.innerHTML = RECEIPTS.map(item => {
        const uname = item.username ? (" @" + item.username) : "";
        const statusText = item.status === "disabled" ? "Uxlatilgan" : (item.status === "pending_id" ? "ID kutilmoqda" : "Faollashtirilgan");
        return `
        <div class="card">
          <div class="row">
            <b>${escapeHtml(item.user_name)}${escapeHtml(uname)}</b>
            <span class="muted">${escapeHtml(item.created_at || "")}</span>
          </div>
          <div class="muted" style="margin-top:4px;">User ID: ${item.user_id} • Guruh ID: ${item.chat_id}</div>
          <div class="muted">Tarif: ${escapeHtml(item.tariff_text || "-")} • Muddat: ${escapeHtml(item.expiry_text || "-")} • Holat: ${statusText}</div>
          <div class="two-btns">
            <button class="btn-sec" onclick="openReceiptPhoto(${item.id})">🖼 Chekni ko'rish</button>
            ${item.chat_id ? `<button class="btn-bad" onclick="disableReceiptGroup(${item.id}, ${item.chat_id})">😴 Uxlatish</button>` : `<button class="btn-ok" onclick="toast('Guruh ID yo\\'q')">ID yo'q</button>`}
          </div>
          ${item.chat_id ? `
          <div class="row" style="margin-top:8px;">
            <input id="recDays_${item.id}" value="${item.days || 30}" placeholder="Kun (0 = cheksiz)" style="margin:0;flex:1;" />
            <button class="btn-ok" onclick="approveReceiptManual(${item.id}, ${item.chat_id}, ${item.user_id})">✅ Tasdiqlash</button>
          </div>` : `
          <div class="row" style="margin-top:8px;">
            <input id="recCid_${item.id}" placeholder="Guruh ID (-100...)" style="margin:0;flex:1;" />
            <input id="recDays_${item.id}" value="${item.days || 30}" placeholder="Kun" style="margin:0;width:88px;" />
            <button class="btn-ok" onclick="approveReceiptManual(${item.id}, 0, ${item.user_id})">✅ Tasdiqlash</button>
          </div>`}
        </div>
      `;
      }).join("");
    }
    async function openReceiptPhoto(receiptId) {
      const r = await api("/api/admin/receipt-photo?id=" + encodeURIComponent(receiptId));
      if (!r || !r.ok || !r.image_url) return toast(r.error || "Rasm topilmadi");
      document.getElementById("receiptModalTitle").textContent = "Chek #" + receiptId;
      document.getElementById("receiptModalImg").src = r.image_url;
      document.getElementById("receiptModal").style.display = "flex";
    }
    function closeReceiptModal() {
      document.getElementById("receiptModal").style.display = "none";
      document.getElementById("receiptModalImg").src = "";
    }
    async function disableReceiptGroup(receiptId, chat_id) {
      const r = await api("/api/admin/receipts/disable", "POST", { id: receiptId, chat_id });
      toast(r.ok ? "Guruh uxlatildi" : (r.error || "Xato"));
      loadReceipts();
      loadOverview();
    }
    async function approveReceiptManual(receiptId, defaultCid, buyerId) {
      let cid = Number(defaultCid || 0);
      if (!cid) {
        const cidInp = document.getElementById("recCid_" + receiptId);
        cid = Number(cidInp ? cidInp.value : 0);
      }
      if (!cid) return toast("Guruh ID kiriting");
      const daysInp = document.getElementById("recDays_" + receiptId);
      const rawDays = (daysInp ? daysInp.value : "0").trim();
      const days = rawDays === "" ? null : Number(rawDays);
      if (days !== null && (!Number.isFinite(days) || days < 0)) {
        return toast("Muddat 0 (cheksiz) yoki musbat son bo'lsin");
      }
      const r = await api("/api/admin/receipts/approve", "POST", {
        id: receiptId,
        chat_id: cid,
        days: days,
        buyer_id: buyerId || 0,
      });
      toast(r.ok ? "Tasdiqlandi va uyg'otildi" : (r.error || "Xato"));
      loadReceipts();
      loadOverview();
    }
    async function loadExcludedList() {
      const r = await api("/api/admin/ratings/excluded");
      const box = document.getElementById("excludedList");
      if (!r || !r.ok) return toast("Yuklab bo'lmadi");
      const items = r.items || [];
      box.textContent = items.length ? items.map(x => `${x.name} (${x.user_id})`).join("\n") : "Chiqarilganlar yo'q.";
    }
    async function loadGlobalTop20() {
      const r = await api("/api/admin/ratings/top20");
      const box = document.getElementById("ratingResult");
      if (!r || !r.ok) return toast("Yuklab bo'lmadi");
      const items = r.items || [];
      box.textContent = items.length ? items.map((x, i) => `${i+1}. ${x.name} — ${x.score} ball`).join("\n") : "Ballar yo'q.";
    }
    async function manualActivate() {
      const chat_id = Number(document.getElementById("manualCid").value);
      const rawDays = (document.getElementById("manualDays").value || "").trim();
      if (!chat_id) return toast("Guruh ID kiriting");
      const days = rawDays === "" ? null : Number(rawDays);
      const r = await api("/api/admin/activate", "POST", { chat_id, days });
      toast(r.ok ? "Faollashtirildi" : (r.error || "Xato"));
      loadOverview();
    }
    async function manualStatus() {
      const chat_id = Number(document.getElementById("manualCid").value);
      if (!chat_id) return toast("Guruh ID kiriting");
      const r = await api("/api/admin/group-status?chat_id=" + encodeURIComponent(chat_id));
      const box = document.getElementById("manualStatusResult");
      if (!r || !r.ok) return toast("Xato");
      box.textContent = `Holat: ${r.active ? "Uyg'oq" : "Uxlayabdi"} • Muddat: ${r.expiry}`;
    }

    async function loadBroadcasts() {
      const box = document.getElementById("broadcastsList");
      if (!box) return;
      const r = await api("/api/admin/broadcasts");
      if (!r || !r.ok) { box.innerHTML = "<div class='muted'>Yuklab bo'lmadi.</div>"; return; }
      const items = r.items || [];
      if (!items.length) { box.innerHTML = "<div class='muted'>Hozircha e'lonlar tarixi yo'q.</div>"; return; }
      const modeLabel = m => m === "friday" ? "Juma" : (m === "single" ? "Bitta guruh" : "Hamma");
      box.innerHTML = items.map(b => `
        <div class="card" style="background:#0b1220;margin-bottom:8px;">
          <div class="row">
            <b>#${b.id} • ${modeLabel(b.mode)}</b>
            <span class="muted">${escapeHtml(b.created_at || "")}</span>
          </div>
          <div class="muted" style="margin:4px 0;">${escapeHtml((b.preview_text || "").slice(0, 140))}</div>
          <div class="row">
            <span class="muted">Guruhlar: ${b.targets_count || 0} ta • Reply: <b>${b.replies_count || 0}</b> ta</span>
            <button class="btn-ok" onclick="openBroadcastReplies(${b.id})">💬 Javoblar (${b.replies_count || 0})</button>
          </div>
        </div>
      `).join("");
    }

    function renderReplyTree(nodes) {
      if (!nodes || !nodes.length) return "<div class='muted'>Hozircha reply yo'q.</div>";
      return nodes.map(n => {
        const uname = n.username ? (" @" + n.username) : "";
        const childrenHtml = (n.children && n.children.length)
          ? `<div class="reply-children">${renderReplyTree(n.children)}</div>`
          : "";
        return `
          <div class="reply-node">
            <div class="reply-meta">
              <b>${escapeHtml(n.user_name || "Foydalanuvchi")}</b>${escapeHtml(uname)} • ${escapeHtml(n.group_title || ("Guruh " + n.chat_id))} • ${escapeHtml(n.created_at || "")}
            </div>
            <div class="reply-text">${escapeHtml(n.text || "")}</div>
            ${childrenHtml}
          </div>
        `;
      }).join("");
    }

    async function openBroadcastReplies(bid) {
      document.getElementById("repliesModalTitle").textContent = "E'lon #" + bid + " javoblari";
      document.getElementById("repliesModalMeta").textContent = "Yuklanmoqda...";
      document.getElementById("repliesModalBody").innerHTML = "";
      document.getElementById("repliesModal").style.display = "flex";
      const r = await api("/api/admin/broadcasts/" + encodeURIComponent(bid) + "/replies");
      if (!r || !r.ok) {
        document.getElementById("repliesModalMeta").textContent = "Xato";
        document.getElementById("repliesModalBody").innerHTML = "<div class='muted'>Ma'lumot olib bo'lmadi.</div>";
        return;
      }
      const b = r.broadcast || {};
      document.getElementById("repliesModalMeta").textContent = (b.created_at ? b.created_at + " • " : "") + (b.preview_text || "");
      document.getElementById("repliesModalBody").innerHTML = renderReplyTree(r.tree || []);
    }

    function closeRepliesModal() {
      document.getElementById("repliesModal").style.display = "none";
    }

    async function restartPanel() {
      const btn = document.getElementById("restartBtn");
      if (btn) { btn.disabled = true; btn.textContent = "⏳..."; }
      try {
        await Promise.all([loadOverview(), loadReceipts(), loadBroadcasts(), loadBlacklist()]);
        const q = (document.getElementById("ratingQuery").value || "").trim();
        if (q) await checkRating();
        toast("Ma'lumotlar yangilandi");
      } catch (e) {
        toast("Yangilashda xato");
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = "🔄 Restart"; }
      }
    }

    loadOverview();
  </script>
</body>
</html>
"""

async def mini_app_page(request: web.Request) -> web.Response:
  return web.Response(text=ADMIN_APP_HTML, content_type="text/html")


async def api_admin_overview(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  known_ids = set(chat_access.keys()) | set(games.keys())
  if ADMIN_ID:
    known_ids.discard(ADMIN_ID)
  group_ids = [cid for cid in sorted(known_ids) if int(cid) < 0]
  groups = []
  active_cnt = 0
  for cid in group_ids:
    info = chat_access.get(cid, {})
    active = await is_group_active(cid)
    if active:
      active_cnt += 1
    uname = str(info.get("username") or "").strip().lstrip("@")
    groups.append({
        "chat_id": cid,
        "title": str(info.get("title") or f"Guruh ({cid})"),
        "username": uname,
        "link": f"https://t.me/{uname}" if uname else "",
        "active": active,
        "in_group": bool(info.get("in_group", True)),
        "expiry": get_expiry_text(cid),
    })
  return web.json_response({
      "ok": True,
      "stats": {
          "total": len(group_ids),
          "active": active_cnt,
          "blacklisted": len(blacklisted_chats),
      },
      "groups": groups,
  })


async def api_admin_activate(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  cid = int(data.get("chat_id") or 0)
  days = data.get("days")
  days_int = int(days) if days is not None and int(days) > 0 else None
  if cid == 0:
    return web.json_response({"ok": False, "error": "Invalid chat_id"}, status=400)
  await activate_group_and_notify(cid, days_int, None)
  return web.json_response({"ok": True})


async def api_admin_sleep(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  cid = int(data.get("chat_id") or 0)
  if cid == 0:
    return web.json_response({"ok": False, "error": "Invalid chat_id"}, status=400)
  existing = chat_access.get(cid, {"title": "", "username": "", "in_group": True})
  existing["active"] = False
  existing["expires_at"] = None
  chat_access[cid] = existing
  await persist_chat_access(cid)
  try:
    await bot.send_message(
        chat_id=cid,
        text="To'lov qilish bo'yicha ayyorlik ishlatilinib uyg'otilganini bilgan bot yana uyquga ketti!",
    )
  except Exception:
    pass
  return web.json_response({"ok": True})


async def api_admin_leave(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  cid = int(data.get("chat_id") or 0)
  if cid == 0:
    return web.json_response({"ok": False, "error": "Invalid chat_id"}, status=400)
  try:
    await bot.leave_chat(chat_id=cid)
  except Exception:
    pass
  await remove_chat_record(cid, full_delete=True)
  return web.json_response({"ok": True})


async def api_admin_blacklist_list(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  return web.json_response({"ok": True, "items": sorted(blacklisted_chats)})


async def api_admin_blacklist_add(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  cid = int(data.get("chat_id") or 0)
  if cid == 0:
    return web.json_response({"ok": False, "error": "Invalid chat_id"}, status=400)
  await add_blacklisted_chat(cid)
  await send_notice_and_leave_blacklist(cid)
  return web.json_response({"ok": True})


async def api_admin_blacklist_remove(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  cid = int(data.get("chat_id") or 0)
  if cid == 0:
    return web.json_response({"ok": False, "error": "Invalid chat_id"}, status=400)
  await remove_blacklisted_chat(cid)
  return web.json_response({"ok": True})


async def api_admin_broadcasts_list(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  items = [
      {
          "id": int(b.get("id") or 0),
          "mode": str(b.get("mode") or "all"),
          "preview_text": str(b.get("preview_text") or ""),
          "created_at": str(b.get("created_at") or ""),
          "targets_count": len(b.get("targets") or []),
          "replies_count": len(b.get("replies") or []),
      }
      for b in broadcasts_history[:50]
  ]
  return web.json_response({"ok": True, "items": items})


async def api_admin_broadcast_replies(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  try:
    bid = int(request.match_info.get("id") or "0")
  except ValueError:
    bid = 0
  found = next((b for b in broadcasts_history if int(b.get("id") or 0) == bid), None)
  if not found:
    return web.json_response({"ok": False, "error": "Not found"}, status=404)
  tree = build_reply_tree(found.get("replies") or [])
  return web.json_response({
      "ok": True,
      "broadcast": {
          "id": bid,
          "preview_text": found.get("preview_text", ""),
          "created_at": found.get("created_at", ""),
      },
      "tree": tree,
  })


async def api_admin_broadcast(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  text = str(data.get("text") or "").strip()
  if not text:
    return web.json_response({"ok": False, "error": "Empty text"}, status=400)
  known_ids = set(chat_access.keys()) | set(games.keys())
  if ADMIN_ID:
    known_ids.discard(ADMIN_ID)
  group_ids = [cid for cid in sorted(known_ids) if int(cid) < 0]
  sent = 0
  failed = 0
  targets: list[tuple[int, int]] = []
  for cid in group_ids:
    try:
      msg = await bot.send_message(chat_id=cid, text=text)
      sent += 1
      targets.append((cid, int(msg.message_id)))
    except Exception:
      failed += 1
    await asyncio.sleep(0.05)
  bid = await create_broadcast_record("all", text, targets) if targets else 0
  return web.json_response({"ok": True, "broadcast_id": bid, "sent": sent, "failed": failed})


async def api_admin_friday_promo(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  sent, failed = await broadcast_friday_promo()
  return web.json_response({"ok": True, "sent": sent, "failed": failed})


async def api_admin_broadcast_single(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  cid = int(data.get("chat_id") or 0)
  text = str(data.get("text") or "").strip()
  if cid == 0 or not text:
    return web.json_response({"ok": False, "error": "Invalid data"}, status=400)
  msg = await bot.send_message(chat_id=cid, text=text)
  bid = await create_broadcast_record("single", text, [(cid, int(msg.message_id))])
  return web.json_response({"ok": True, "broadcast_id": bid})


async def api_admin_ratings_check(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  q = (request.query.get("q") or "").strip().lower()
  if not q:
    return web.json_response({"ok": True, "text": "So'rov kiriting."})
  rows = []
  total = 0
  for cid, gdata in games.items():
    sc = gdata.get("scores", {}) if isinstance(gdata, dict) else {}
    for uid, info in sc.items():
      if not isinstance(info, dict):
        continue
      name = str(info.get("name") or "")
      uname = str(info.get("username") or "").lstrip("@")
      pts = int(info.get("score") or 0)
      if q in name.lower() or (uname and q in uname.lower()) or q == str(uid):
        total += pts
        rows.append(f"{name} ({uid}) — {pts} ball [guruh {cid}]")
  text = f"Jami: {total} ball\n" + ("\n".join(rows) if rows else "Topilmadi")
  return web.json_response({"ok": True, "text": text})


async def api_admin_ratings_exclude(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  uid = int(data.get("user_id") or 0)
  if uid == 0:
    return web.json_response({"ok": False, "error": "Invalid user_id"}, status=400)
  await add_global_excluded_user(uid)
  return web.json_response({"ok": True})


async def api_admin_ratings_include(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  uid = int(data.get("user_id") or 0)
  if uid == 0:
    return web.json_response({"ok": False, "error": "Invalid user_id"}, status=400)
  await remove_global_excluded_user(uid)
  return web.json_response({"ok": True})




async def api_admin_group_link(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  try:
    cid = int(request.query.get("chat_id") or "0")
  except ValueError:
    cid = 0
  if cid == 0:
    return web.json_response({"ok": False, "error": "Invalid chat_id"}, status=400)
  live = await fetch_live_chat_info(cid)
  link = ""
  title = str(chat_access.get(cid, {}).get("title") or f"Guruh ({cid})")
  if live:
    title = live.get("title") or title
    if live.get("username"):
      link = f"https://t.me/{live['username']}"
    elif live.get("invite_link"):
      link = live["invite_link"]
  if not link:
    uname = str(chat_access.get(cid, {}).get("username") or "").strip().lstrip("@")
    if uname:
      link = f"https://t.me/{uname}"
  return web.json_response({"ok": True, "chat_id": cid, "title": title, "link": link})




async def api_admin_receipts(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  items = [
      {k: v for k, v in item.items() if k != "file_id"}
      for item in receipts_history[:100]
  ]
  return web.json_response({"ok": True, "items": items})


async def api_admin_receipt_photo(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  try:
    rid = int(request.query.get("id") or "0")
  except ValueError:
    rid = 0
  found = next((x for x in receipts_history if int(x.get("id") or 0) == rid), None)
  if not found or not found.get("file_id"):
    return web.json_response({"ok": False, "error": "Rasm topilmadi"}, status=404)
  try:
    tg_file = await bot.get_file(found["file_id"])
    file_url = f"https://api.telegram.org/file/bot{TOKEN}/{tg_file.file_path}"
    return web.json_response({"ok": True, "image_url": file_url})
  except Exception as exc:
    return web.json_response({"ok": False, "error": str(exc)}, status=500)


async def api_admin_receipts_disable(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  rid = int(data.get("id") or 0)
  cid = int(data.get("chat_id") or 0)
  if cid != 0:
    existing = chat_access.get(cid, {"title": "", "username": "", "in_group": True})
    existing["active"] = False
    existing["expires_at"] = None
    chat_access[cid] = existing
    await persist_chat_access(cid)
    try:
      await bot.send_message(
          chat_id=cid,
          text="To'lov qilish bo'yicha ayyorlik ishlatilinib uyg'otilganini bilgan bot yana uyquga ketti!",
      )
    except Exception:
      pass
  for item in receipts_history:
    if int(item.get("id") or 0) == rid:
      item["status"] = "disabled"
  save_receipts_to_json()
  if db_pool and rid:
    try:
      async with db_pool.acquire() as conn:
        await conn.execute("UPDATE payment_receipts SET status = 'disabled' WHERE id = $1", rid)
    except Exception:
      pass
  return web.json_response({"ok": True})


async def api_admin_receipts_approve(request: web.Request) -> web.Response:
  ok, uid = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  data = await request.json()
  rid = int(data.get("id") or 0)
  cid = int(data.get("chat_id") or 0)
  buyer_id = int(data.get("buyer_id") or 0)
  raw_days = data.get("days")
  if raw_days is None or str(raw_days).strip() == "":
    days_int = None
  else:
    d_val = int(raw_days)
    days_int = d_val if d_val > 0 else None
  if cid == 0:
    return web.json_response({"ok": False, "error": "Invalid chat_id"}, status=400)
  admin_user = types.User(id=uid, is_bot=False, first_name="Admin")
  await activate_group_and_notify(cid, days_int, admin_user, buyer_id=buyer_id if buyer_id else None)
  expiry_text = get_expiry_text(cid)
  for item in receipts_history:
    if int(item.get("id") or 0) == rid:
      item["chat_id"] = cid
      item["days"] = days_int
      item["expiry_text"] = expiry_text
      item["status"] = "approved"
  save_receipts_to_json()
  if db_pool and rid:
    try:
      async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE payment_receipts SET chat_id = $1, days = $2, expiry_text = $3, status = 'approved' WHERE id = $4",
            cid, days_int, expiry_text, rid,
        )
    except Exception:
      pass
  if buyer_id:
    try:
      await bot.send_message(
          chat_id=buyer_id,
          text=(
              "🎉 <b>To'lovingiz tasdiqlandi va bot uyg'otildi!</b>\n"
              f"Guruh ID: <code>{cid}</code>\n"
              f"Amal qilish muddati: <b>{html.escape(expiry_text)}</b>"
          ),
          parse_mode=ParseMode.HTML,
      )
    except Exception:
      pass
  return web.json_response({"ok": True, "expiry": expiry_text})


async def api_admin_group_status(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  try:
    cid = int(request.query.get("chat_id") or "0")
  except ValueError:
    cid = 0
  if cid == 0:
    return web.json_response({"ok": False, "error": "Invalid chat_id"}, status=400)
  active = await is_group_active(cid)
  return web.json_response({"ok": True, "chat_id": cid, "active": active, "expiry": get_expiry_text(cid)})


async def api_admin_ratings_excluded(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  known = _collect_all_known_users()
  items = [
      {
          "user_id": uid,
          "name": str((known.get(uid) or {}).get("name") or f"Foydalanuvchi ({uid})"),
      }
      for uid in sorted(global_excluded_users)
  ]
  return web.json_response({"ok": True, "items": items})


async def api_admin_ratings_top20(request: web.Request) -> web.Response:
  ok, _ = await _require_admin_request(request)
  if not ok:
    return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
  totals: dict[tuple[str, str], dict] = {}
  excluded_keys = _collect_excluded_entity_keys()
  for gdata in games.values():
    if not isinstance(gdata, dict):
      continue
    scores = gdata.get("scores", {})
    if not isinstance(scores, dict):
      continue
    for uid, info in scores.items():
      if not isinstance(info, dict):
        continue
      try:
        uid_int = int(uid)
      except (TypeError, ValueError):
        continue
      if uid_int in global_excluded_users:
        continue
      ekey = _canonical_entity_key(uid_int, info)
      if ekey in excluded_keys or ("id", str(uid_int)) in excluded_keys:
        continue
      pts = int(float(info.get("score", 0) or 0))
      if pts <= 0:
        continue
      name = str(info.get("name") or "O'yinchi").strip() or "O'yinchi"
      if ekey not in totals:
        totals[ekey] = {"name": name, "score": 0}
      totals[ekey]["score"] += pts
  top20 = [v for _, v in sorted(totals.items(), key=lambda x: x[1]["score"], reverse=True)[:20]]
  return web.json_response({"ok": True, "items": top20})


async def setup_admin_menu_button() -> None:
  if not ADMIN_ID or not PUBLIC_URL:
    print(f"ADMIN MENU BUTTON SKIPPED: ADMIN_ID={ADMIN_ID}, PUBLIC_URL={PUBLIC_URL!r}")
    return
  try:
    await bot.set_chat_menu_button(
        chat_id=ADMIN_ID,
        menu_button=MenuButtonWebApp(
            text="Open",
            web_app=WebAppInfo(url=f"{PUBLIC_URL}/admin-app"),
        ),
    )
    print(f"ADMIN MENU BUTTON SET for {ADMIN_ID} -> {PUBLIC_URL}/admin-app")
  except Exception as exc:
    print(f"ADMIN MENU BUTTON ERROR: {exc}")


async def health_check(request):
  return web.Response(text="Bot is running")


async def start_web_server():
  app = web.Application()
  app.router.add_get("/", health_check)
  app.router.add_get("/admin-app", mini_app_page)
  app.router.add_get("/api/admin/overview", api_admin_overview)
  app.router.add_get("/api/admin/group-link", api_admin_group_link)
  app.router.add_post("/api/admin/activate", api_admin_activate)
  app.router.add_post("/api/admin/sleep", api_admin_sleep)
  app.router.add_post("/api/admin/leave", api_admin_leave)
  app.router.add_get("/api/admin/blacklist", api_admin_blacklist_list)
  app.router.add_post("/api/admin/blacklist/add", api_admin_blacklist_add)
  app.router.add_post("/api/admin/blacklist/remove", api_admin_blacklist_remove)
  app.router.add_get("/api/admin/broadcasts", api_admin_broadcasts_list)
  app.router.add_get("/api/admin/broadcasts/{id}/replies", api_admin_broadcast_replies)
  app.router.add_post("/api/admin/broadcast", api_admin_broadcast)
  app.router.add_post("/api/admin/friday-promo", api_admin_friday_promo)
  app.router.add_post("/api/admin/broadcast-single", api_admin_broadcast_single)
  app.router.add_get("/api/admin/ratings/check", api_admin_ratings_check)
  app.router.add_post("/api/admin/ratings/exclude", api_admin_ratings_exclude)
  app.router.add_post("/api/admin/ratings/include", api_admin_ratings_include)
  app.router.add_get("/api/admin/receipts", api_admin_receipts)
  app.router.add_get("/api/admin/receipt-photo", api_admin_receipt_photo)
  app.router.add_post("/api/admin/receipts/disable", api_admin_receipts_disable)
  app.router.add_post("/api/admin/receipts/approve", api_admin_receipts_approve)
  app.router.add_get("/api/admin/group-status", api_admin_group_status)
  app.router.add_get("/api/admin/ratings/excluded", api_admin_ratings_excluded)
  app.router.add_get("/api/admin/ratings/top20", api_admin_ratings_top20)
  runner = web.AppRunner(app)
  await runner.setup()
  port = int(os.getenv("PORT", 8080))
  site = web.TCPSite(runner, "0.0.0.0", port)
  await site.start()


async def main():
  global games, chat_access, global_excluded_users, blacklisted_chats
  await init_db()
  await init_blacklist_table()
  games = await load_state_async()
  chat_access = await load_access_async()
  global_excluded_users = await load_global_excluded_async()
  blacklisted_chats = await load_blacklist_async()
  await init_receipts_table()
  receipts_history[:] = await load_receipts_async()
  await init_broadcasts_tables()
  broadcasts_history[:] = await load_broadcasts_async()
  _rebuild_broadcast_index()
  await start_web_server()
  await setup_admin_menu_button()
  asyncio.create_task(friday_promo_scheduler())
  await bot.delete_webhook(drop_pending_updates=True)
  await dp.start_polling(bot)


if __name__ == "__main__":
  asyncio.run(main())
