"""Telegram bot: turns photos and videos into WhatsApp-ready sticker packs.

Flow
  user sends photos / videos  ->  converted to WhatsApp-spec WebP
  /done                       ->  packed into a .wastickers file and sent back
  /tg                         ->  same stickers also published as a Telegram sticker set

Runs either as a webhook service (production, e.g. Render) or with long polling
(`python bot.py --poll`) for local testing.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time

from flask import Flask, jsonify, request

from stickers import (
    MAX_STICKERS,
    MIN_STICKERS,
    StickerError,
    build_wastickers,
    clean_title,
    convert_animated,
    convert_static,
)
from tg import TelegramAPI, TelegramError

def _load_dotenv(path: str = ".env") -> None:
    """Tiny .env reader so a local run needs no extra tooling."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("stickerbot")

BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
PACK_AUTHOR = (os.environ.get("PACK_AUTHOR") or "Sticker Bot").strip()
PUBLIC_URL = (os.environ.get("WEBHOOK_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
SECRET = (os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:24]).strip()
STICKER_APP_URL = "https://play.google.com/store/apps/details?id=com.marsvard.stickermakerforwhatsapp"

api = TelegramAPI(BOT_TOKEN) if BOT_TOKEN else None
app = Flask(__name__)

# --------------------------------------------------------------------------- copy

WELCOME = (
    "أهلًا 👋\n"
    "ابعتلي صور، أو فيديو/جيف، وأنا أعملك منهم باكدج ستيكرز واتساب جاهز.\n\n"
    "• من ٣ لـ ٣٠ ستيكر في الباكدج.\n"
    "• الفيديو والجيف بيتحولوا لستيكر متحرك (أول ١٠ ثواني).\n"
    "• الصور بتتقص مربع وتتظبط على مقاس واتساب ٥١٢×٥١٢.\n\n"
    "لما تخلص ابعت /done وهبعتلك ملف واحد تفتحه بتطبيق Sticker maker وتضيفه لواتساب.\n"
    "/pack اسم الباكدج — تسمية الباكدج\n"
    "/clear — تمسح اللي جمعته\n"
    "/tg — نفس الستيكرات تتحول لباكدج تليجرام كمان"
)

UNKNOWN_TEXT = "ابعتلي صور أو فيديو، أو اكتب /help لو محتاج الشرح."

NO_TOKEN = "البوت مش متظبط: التوكن ناقص على السيرفر."


# --------------------------------------------------------------------------- state


MAX_SESSIONS = 200  # keeps the free instance's memory bounded on a public bot


class Session:
    def __init__(self) -> None:
        self.stickers: list[bytes] = []
        self.kind: str | None = None  # "static" or "animated"
        self.title: str = "ستيكرات"
        self.timer: threading.Timer | None = None
        self.last_used: float = time.time()


SESSIONS: dict[int, Session] = {}
SESSIONS_LOCK = threading.Lock()


def session_for(chat_id: int) -> Session:
    with SESSIONS_LOCK:
        if chat_id not in SESSIONS:
            if len(SESSIONS) >= MAX_SESSIONS:  # evict the least recently used chat
                oldest = min(SESSIONS, key=lambda cid: SESSIONS[cid].last_used)
                SESSIONS.pop(oldest, None)
            SESSIONS[chat_id] = Session()
        SESSIONS[chat_id].last_used = time.time()
        return SESSIONS[chat_id]


def schedule_count_message(chat_id: int, sess: Session) -> None:
    """One short confirmation per batch instead of one per photo."""
    if sess.timer:
        sess.timer.cancel()

    def fire() -> None:
        try:
            n = len(sess.stickers)
            if n == 0:
                return
            if n < MIN_STICKERS:
                left = MIN_STICKERS - n
                text = f"استلمت {n} ✅ — محتاج {left} كمان على الأقل، أو /done لما تخلص."
            else:
                text = f"استلمت {n} ✅ — ابعت كمان، أو /done وأنا أجهز الباكدج."
            api.send_message(chat_id, text)
        except Exception:  # pragma: no cover - network hiccup
            log.exception("count message failed")

    sess.timer = threading.Timer(2.0, fire)
    sess.timer.daemon = True
    sess.timer.start()


# --------------------------------------------------------------------------- helpers


def add_media(chat_id: int, media: dict, kind: str, suffix: str = ".mp4") -> None:
    sess = session_for(chat_id)
    if len(sess.stickers) >= MAX_STICKERS:
        api.send_message(chat_id, f"الباكدج بياخد {MAX_STICKERS} ستيكر بالكتير. ابعت /done وأجهزه، وبعدها /clear لباكدج جديد.")
        return
    try:
        if kind == "animated":
            blob = convert_animated(api.download_file(media["file_id"]), suffix=suffix)
        else:
            blob = convert_static(api.download_file(media["file_id"]))
    except StickerError as exc:
        api.send_message(chat_id, f"الملف ده مش عارف أحوله: {exc}")
        return
    except TelegramError as exc:
        api.send_message(chat_id, f"مشكلة في تنزيل الملف من تليجرام: {exc}")
        return

    if sess.kind and sess.kind != kind:
        api.send_message(
            chat_id,
            "الباكدج الواحد يا إما ستيكرات ثابتة يا إما متحركة، مش الاتنين مع بعض. "
            "ابعت /done للأول وبعدها /clear وابدأ بالنوع التاني.",
        )
        return

    sess.kind = kind
    sess.stickers.append(blob)
    schedule_count_message(chat_id, sess)


def build_and_send_pack(chat_id: int) -> None:
    sess = session_for(chat_id)
    n = len(sess.stickers)
    if n == 0:
        api.send_message(chat_id, "مفيش ستيكرات لسه. ابعت صور أو فيديو الأول.")
        return
    if n < MIN_STICKERS:
        api.send_message(chat_id, f"الباكدج محتاج {MIN_STICKERS} ستيكرات على الأقل، ومعاك {n}. ابعت {MIN_STICKERS - n} كمان.")
        return
    try:
        blob = build_wastickers(sess.stickers, clean_title(sess.title), author=PACK_AUTHOR)
    except StickerError as exc:
        api.send_message(chat_id, f"مش قادر أجهز الباكدج: {exc}")
        return

    caption = (
        f"الباكدج جاهز: {n} ستيكر ✅\n\n"
        "طريقة الإضافة (مرة واحدة):\n"
        "١) نزّل الملف، وبعدين اضغط عليه واختار Share / مشاركة → Sticker maker.\n"
        "٢) من جوه Sticker maker اضغط Add to WhatsApp.\n"
        "٣) الستيكرات هتظهر في لوحة الستيكرات في واتساب.\n\n"
        f"لو التطبيق مش عندك: {STICKER_APP_URL}"
    )
    api.send_document(chat_id, "stickers.wastickers", blob, caption=caption,
                      mime="application/zip")


def publish_telegram_set(chat_id: int) -> None:
    """Bonus: the same stickers as a native Telegram sticker set."""
    sess = session_for(chat_id)
    if len(sess.stickers) < 1:
        api.send_message(chat_id, "مفيش ستيكرات لسه. ابعت صور أو فيديو الأول.")
        return
    try:
        me = api.get_me()
        bot_username = me.get("username") or ""
        name = f"pack{chat_id}_{int(time.time())}_by_{bot_username}".lower()
        name = "".join(ch for ch in name if ch.isalnum() or ch == "_")
        while "__" in name:
            name = name.replace("__", "_")
        sticker_format = "animated" if sess.kind == "animated" else "static"
        uploaded = []
        for blob in sess.stickers[:MAX_STICKERS]:
            file_id = api.upload_sticker(chat_id, blob, sticker_format)
            uploaded.append({"sticker": file_id, "format": sticker_format, "emoji_list": ["🙂"]})
        api.create_sticker_set(chat_id, name, clean_title(sess.title), uploaded)
        api.send_message(chat_id, f"كمان باكدج تليجرام: https://t.me/addstickers/{name}")
    except (TelegramError, StickerError) as exc:
        api.send_message(chat_id, f"مش قادر أعمل باكدج تليجرام: {exc}")


# --------------------------------------------------------------------------- routing


def handle_message(msg: dict) -> None:
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/"):
        command = text.split()[0].split("@")[0].lower()
        argument = text[len(command):].strip()
        if command in ("/start", "/help"):
            api.send_message(chat_id, WELCOME)
        elif command == "/done":
            build_and_send_pack(chat_id)
        elif command == "/clear":
            sess = session_for(chat_id)
            sess.stickers.clear()
            sess.kind = None
            api.send_message(chat_id, "مسحت اللي جمعته. ابعت صور جديدة.")
        elif command == "/pack":
            if not argument:
                api.send_message(chat_id, "اكتب الاسم بعد الأمر، مثال: /pack ستيكرات الشغل")
            else:
                sess = session_for(chat_id)
                sess.title = argument[:64]
                api.send_message(chat_id, f"تمام، اسم الباكدج: {sess.title}")
        elif command == "/tg":
            publish_telegram_set(chat_id)
        else:
            api.send_message(chat_id, UNKNOWN_TEXT)
        return

    if msg.get("photo"):
        add_media(chat_id, msg["photo"][-1], "static")
        return
    if msg.get("video"):
        add_media(chat_id, msg["video"], "animated", suffix=".mp4")
        return
    if msg.get("animation"):
        add_media(chat_id, msg["animation"], "animated", suffix=".mp4")
        return
    if msg.get("sticker"):
        add_media(chat_id, msg["sticker"], "static")
        return
    if msg.get("document"):
        doc = msg["document"]
        mime = (doc.get("mime_type") or "").lower()
        if mime.startswith("image/"):
            add_media(chat_id, doc, "static")
        elif mime.startswith("video/"):
            suffix = os.path.splitext(doc.get("file_name") or "")[1] or ".mp4"
            add_media(chat_id, doc, "animated", suffix=suffix)
        else:
            api.send_message(chat_id, "ابعت صورة أو فيديو (أو ملف webp/png).")
        return

    api.send_message(chat_id, UNKNOWN_TEXT)


def dispatch(update: dict) -> None:
    try:
        message = update.get("message") or update.get("edited_message")
        if message:
            handle_message(message)
    except Exception:
        log.exception("failed to handle update")
        try:
            chat_id = (update.get("message") or {}).get("chat", {}).get("id")
            if chat_id:
                api.send_message(chat_id, "حصل خطأ غير متوقع، جرب تاني.")
        except Exception:
            pass


# --------------------------------------------------------------------------- web


@app.get("/")
def health():
    return jsonify(status="ok", bot=bool(BOT_TOKEN))


@app.post("/webhook/<secret>")
def webhook(secret: str):
    if secret != SECRET:
        return jsonify(ok=False), 403
    header = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
    if header and header != SECRET:
        return jsonify(ok=False), 403
    update = request.get_json(silent=True) or {}
    threading.Thread(target=dispatch, args=(update,), daemon=True).start()
    return jsonify(ok=True)


def ensure_webhook() -> None:
    if not (api and PUBLIC_URL):
        log.warning("webhook not registered (missing BOT_TOKEN or public URL); use --poll locally")
        return
    url = f"{PUBLIC_URL}/webhook/{SECRET}"
    try:
        api.set_webhook(url, secret_token=SECRET)
        log.info("webhook set to %s", url)
    except TelegramError as exc:
        log.error("setWebhook failed: %s", exc)


# --------------------------------------------------------------------------- local run


def poll_forever() -> None:
    if not api:
        raise SystemExit(NO_TOKEN)
    api.delete_webhook()
    offset = None
    log.info("polling for updates")
    while True:
        try:
            for update in api.get_updates(offset=offset, timeout=30):
                offset = update["update_id"] + 1
                dispatch(update)
        except TelegramError as exc:
            log.error("polling error: %s", exc)
            time.sleep(3)


if __name__ == "__main__":
    import sys

    if "--poll" in sys.argv or not PUBLIC_URL:
        poll_forever()
    else:
        ensure_webhook()
        app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
else:  # imported by gunicorn
    threading.Thread(target=ensure_webhook, daemon=True).start()
