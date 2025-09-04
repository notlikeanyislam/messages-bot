"""
bot.py - Webhook version with explicit /start handling and better logging.
Environment variables required:
  BOT_TOKEN   - Bot token from BotFather
  ADMIN_ID    - Your numeric Telegram user id (e.g. 123456789)
  WEBHOOK_URL - Full webhook URL e.g. https://your-app.onrender.com/<BOT_TOKEN>

Start command on Render: gunicorn --bind 0.0.0.0:$PORT bot:app
"""

import os
import json
import logging
import threading
from typing import Dict

from flask import Flask, request, abort
import telebot
from telebot import types

# ---------- CONFIG (from env) ----------
BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID_ENV = os.environ.get("ADMIN_ID")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL")  # e.g. https://your-app.onrender.com/<BOT_TOKEN>
if not BOT_TOKEN or not ADMIN_ID_ENV or not WEBHOOK_URL:
    raise SystemExit("ERROR: set BOT_TOKEN, ADMIN_ID and WEBHOOK_URL environment variables.")

try:
    ADMIN_ID = int(ADMIN_ID_ENV)
except:
    raise SystemExit("ERROR: ADMIN_ID must be an integer (your Telegram numeric id).")
# ---------------------------------------

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

bot = telebot.TeleBot(BOT_TOKEN, parse_mode='HTML')

STATE_FILE = "state.json"
_state_lock = threading.Lock()

# In-memory structures (mirrors file)
pending_reply: Dict[str, int] = {}
forwarded_map: Dict[str, int] = {}  # key format: "admin_id:forwarded_message_id" -> original_chat_id

# --- Persistence helpers ---
def load_state():
    global pending_reply, forwarded_map
    if not os.path.exists(STATE_FILE):
        logger.info("No state.json found — starting fresh")
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        pending_reply = {k: int(v) for k, v in data.get("pending_reply", {}).items()}
        forwarded_map = {k: int(v) for k, v in data.get("forwarded_map", {}).items()}
        logger.info("Loaded state.json: pending_reply=%d forwarded_map=%d",
                    len(pending_reply), len(forwarded_map))
    except Exception as e:
        logger.exception("Failed to load state.json: %s", e)

def save_state():
    tmp = STATE_FILE + ".tmp"
    with _state_lock:
        data = {
            "pending_reply": pending_reply,
            "forwarded_map": forwarded_map
        }
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            logger.exception("Failed atomic save state.json: %s", e)
            try:
                with open(STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
            except Exception:
                logger.exception("Fallback write also failed.")

load_state()

# --- Helpers ---
def make_fwd_key(admin_id: int, forwarded_msg_id: int) -> str:
    return f"{admin_id}:{forwarded_msg_id}"

def build_sender_header(msg: types.Message) -> str:
    u = msg.from_user
    username = f"@{u.username}" if u.username else "—"
    name = " ".join(filter(None, [u.first_name or "", u.last_name or ""])) or "—"
    user_id = getattr(u, "id", "—")
    chat_id = msg.chat.id
    msg_type = msg.content_type
    header = (
        "📨 <b>New message received</b>\n\n"
        f"🔹 <b>From:</b> {username}\n"
        f"🔹 <b>Name:</b> {name}\n"
        f"🔹 <b>User ID:</b> <code>{user_id}</code>\n"
        f"🔹 <b>Chat ID:</b> <code>{chat_id}</code>\n"
        f"🔹 <b>Message type:</b> {msg_type}"
    )
    return header

def send_header_with_reply_button(admin_chat_id: int, target_chat_id: int, header_text: str):
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("↩ Reply", callback_data=f"reply:{target_chat_id}"))
    kb.add(types.InlineKeyboardButton("🔒 Block (not implemented)", callback_data=f"block:{target_chat_id}"))
    bot.send_message(admin_chat_id, header_text, reply_markup=kb, disable_web_page_preview=True)

# --- Callback handler for inline buttons (Reply) ---
@bot.callback_query_handler(func=lambda call: True)
def on_callback_query(call: types.CallbackQuery):
    data = call.data or ""
    admin_id = call.from_user.id
    if admin_id != ADMIN_ID:
        bot.answer_callback_query(call.id, "Not allowed.")
        return

    if data.startswith("reply:"):
        try:
            _, target = data.split(":", 1)
            target_chat_id = int(target)
        except:
            bot.answer_callback_query(call.id, "Bad target id.")
            return

        with _state_lock:
            pending_reply[str(admin_id)] = target_chat_id
            save_state()
        bot.answer_callback_query(call.id, "You can now type your reply. Send /cancel to cancel.")
        bot.send_message(admin_id,
                         f"✍ Type your reply now — it will be delivered to <code>{target_chat_id}</code>.\nYou can also reply directly to the forwarded message instead.",
                         disable_web_page_preview=True)
        return

    if data.startswith("block:"):
        bot.answer_callback_query(call.id, "Block action not implemented in this template.")
        return

# --- receiving messages from users (not admin) ---
def handle_user_message(message: types.Message):
    """Called for any non-admin message (text, photo, etc.). Sends header + forwards content to admin."""
    try:
        logger.info("handle_user_message: from=%s id=%s type=%s text_preview=%s",
                    getattr(message.from_user, "username", None),
                    getattr(message.from_user, "id", None),
                    message.content_type,
                    (message.text[:60] if message.content_type == 'text' and message.text else ""))
        header = build_sender_header(message)
        # send header to admin
        send_header_with_reply_button(ADMIN_ID, message.chat.id, header)
    except Exception:
        logger.exception("Failed to send header to admin.")

    # attempt to forward original message and store mapping
    try:
        forwarded = bot.forward_message(ADMIN_ID, message.chat.id, message.message_id)
        key = make_fwd_key(ADMIN_ID, forwarded.message_id)
        with _state_lock:
            forwarded_map[key] = message.chat.id
            save_state()
        logger.info("Forwarded message to admin. forwarded_id=%s mapped_to=%s", forwarded.message_id, message.chat.id)
    except Exception as e:
        logger.warning("Forward failed (%s). Trying fallback copy.", e)
        # fallback copy for supported types
        try:
            t = message.content_type
            if t == 'text':
                bot.send_message(ADMIN_ID, message.text or "<empty text>")
            elif t == 'photo':
                bot.send_photo(ADMIN_ID, message.photo[-1].file_id, caption=message.caption or "")
            elif t == 'document':
                bot.send_document(ADMIN_ID, message.document.file_id, caption=message.caption or "")
            elif t == 'video':
                bot.send_video(ADMIN_ID, message.video.file_id, caption=message.caption or "")
            elif t == 'voice':
                bot.send_voice(ADMIN_ID, message.voice.file_id, caption=message.caption or "")
            elif t == 'sticker':
                bot.send_sticker(ADMIN_ID, message.sticker.file_id)
            elif t == 'location':
                bot.send_location(ADMIN_ID, message.location.latitude, message.location.longitude)
            elif t == 'contact':
                c = message.contact
                txt = f"Contact:\nName: {c.first_name} {c.last_name or ''}\nPhone: {c.phone_number}\nUser ID: {c.user_id or '—'}"
                bot.send_message(ADMIN_ID, txt)
            elif t == 'animation':
                bot.send_animation(ADMIN_ID, message.animation.file_id, caption=message.caption or "")
            elif t == 'video_note':
                bot.send_video_note(ADMIN_ID, message.video_note.file_id)
            else:
                bot.send_message(ADMIN_ID, f"Received unsupported type: {t}")
            logger.info("Fallback copy to admin succeeded for type=%s", t)
        except Exception:
            logger.exception("Fallback copy failed.")

    # acknowledge the sender
    try:
        bot.send_message(message.chat.id, "✅ Your message was delivered. Thank you.")
    except Exception:
        pass

# --- deliver admin message to user (when replying) ---
def deliver_message_to_user(from_msg: types.Message, target_chat_id: int):
    t = from_msg.content_type
    try:
        if t == 'text':
            bot.send_message(target_chat_id, from_msg.text or "")
        elif t == 'photo':
            file_id = from_msg.photo[-1].file_id
            bot.send_photo(target_chat_id, file_id, caption=from_msg.caption or "")
        elif t == 'document':
            bot.send_document(target_chat_id, from_msg.document.file_id, caption=from_msg.caption or "")
        elif t == 'video':
            bot.send_video(target_chat_id, from_msg.video.file_id, caption=from_msg.caption or "")
        elif t == 'voice':
            bot.send_voice(target_chat_id, from_msg.voice.file_id, caption=from_msg.caption or "")
        elif t == 'sticker':
            bot.send_sticker(target_chat_id, from_msg.sticker.file_id)
        elif t == 'location':
            bot.send_location(target_chat_id, from_msg.location.latitude, from_msg.location.longitude)
        elif t == 'contact':
            c = from_msg.contact
            bot.send_contact(target_chat_id, c.phone_number, c.first_name, last_name=c.last_name or None)
        elif t == 'animation':
            bot.send_animation(target_chat_id, from_msg.animation.file_id, caption=from_msg.caption or "")
        elif t == 'video_note':
            bot.send_video_note(target_chat_id, from_msg.video_note.file_id)
        else:
            bot.send_message(target_chat_id, "<Unsupported message type from admin>")
        return True, None
    except Exception as e:
        logger.exception("Failed to deliver admin message to user: %s", e)
        return False, str(e)

# --- Admin handlers (cancel and reply) ---
@bot.message_handler(commands=['cancel'])
def cmd_cancel(message: types.Message):
    uid = message.from_user.id
    if uid != ADMIN_ID:
        return
    with _state_lock:
        if str(uid) in pending_reply:
            pending_reply.pop(str(uid), None)
            save_state()
            bot.reply_to(message, "Canceled pending reply.")
        else:
            bot.reply_to(message, "No pending reply to cancel.")

@bot.message_handler(func=lambda m: m.from_user and m.from_user.id == ADMIN_ID, content_types=[
    'text','photo','audio','document','sticker','video','voice',
    'location','contact','video_note','animation'
])
def handle_admin_message(message: types.Message):
    admin_id = message.from_user.id

    # 1) Reply-to-forwarded message mapping
    if message.reply_to_message:
        key = make_fwd_key(admin_id, message.reply_to_message.message_id)
        with _state_lock:
            target_chat_id = forwarded_map.get(key)
        if target_chat_id:
            ok, err = deliver_message_to_user(message, target_chat_id)
            if ok:
                bot.reply_to(message, f"✅ Sent reply to <code>{target_chat_id}</code> (via reply-to-forward).", disable_web_page_preview=True)
            else:
                bot.reply_to(message, f"⚠️ Failed to send: {err}")
            return

    # 2) Pending reply (Reply button)
    with _state_lock:
        target_chat_id = pending_reply.pop(str(admin_id), None)
        if target_chat_id is not None:
            save_state()
    if target_chat_id:
        ok, err = deliver_message_to_user(message, target_chat_id)
        if ok:
            bot.reply_to(message, f"✅ Sent reply to <code>{target_chat_id}</code>.", disable_web_page_preview=True)
        else:
            bot.reply_to(message, f"⚠️ Failed to send: {err}")
        return

    bot.reply_to(message, "No target to send to.\n• Click the <b>Reply</b> button in the header above a user's message, OR\n• Reply to a forwarded message and your message will be sent to that user.", parse_mode='HTML')

# --- NEW: explicit /start handler (user) ---
@bot.message_handler(commands=['start'])
def cmd_start(message: types.Message):
    """Send Arabic welcome, notify admin and forward the /start message to admin."""
    try:
        # build a safe display name (use @username if available, otherwise first name)
        u = message.from_user
        display_name = f"@{u.username}" if u and u.username else (u.first_name or "عزيزي")
        # escape dangerous HTML characters because bot uses parse_mode='HTML'
        import html
        display_name = html.escape(display_name)

        # Your requested message
        welcome_text = (
            f"• أهلاً بك عزيزي. ({display_name}) في بوت التواصل الخاص بي ❤️\n\n"
            "- أرسل رسالتك الآن لكي يتم إرسالها إلى مدير البوت وسوف يرد عليك بأقرب وقت. 📢"
        )

        # send welcome to user
        bot.send_message(message.chat.id, welcome_text)
    except Exception:
        logger.exception("Failed to send welcome to user.")

    # Also notify admin with header + forward (so admin sees new user)
    try:
        logger.info("/start received from user_id=%s username=%s", message.from_user.id, getattr(message.from_user, "username", None))
        header = build_sender_header(message)
        send_header_with_reply_button(ADMIN_ID, message.chat.id, header)
    except Exception:
        logger.exception("Failed to send start header to admin.")

    # forward the /start message to admin and store mapping (so you can reply)
    try:
        forwarded = bot.forward_message(ADMIN_ID, message.chat.id, message.message_id)
        key = make_fwd_key(ADMIN_ID, forwarded.message_id)
        with _state_lock:
            forwarded_map[key] = message.chat.id
            save_state()
        logger.info("Forwarded /start to admin; forwarded_id=%s mapped_to=%s", forwarded.message_id, message.chat.id)
    except Exception as e:
        logger.warning("Forward of /start failed (%s).", e)


# --- Generic handler for other user messages (text, media etc.) ---
@bot.message_handler(func=lambda m: m.from_user and m.from_user.id != ADMIN_ID, content_types=[
    'text','photo','audio','document','sticker','video','voice',
    'location','contact','video_note','animation'
])
def generic_user_handler(message: types.Message):
    # If message is /start, the cmd_start will run instead because of decorator priority.
    handle_user_message(message)

# --- Flask app to accept Telegram updates ---
app = Flask(__name__)

@app.route(f"/{BOT_TOKEN}", methods=['POST'])
def webhook_handler():
    # Telegram sends application/json
    if request.headers.get('content-type') != 'application/json':
        abort(403)
    try:
        json_string = request.get_data().decode('utf-8')
        logger.debug("Incoming raw update: %s", (json_string[:400] + '...') if len(json_string) > 400 else json_string)
        update = telebot.types.Update.de_json(json_string)
        # Let telebot process and call handlers
        bot.process_new_updates([update])
    except Exception as e:
        logger.exception("Failed to process incoming update: %s", e)
        # still return 200 so Telegram stops retrying quickly, but check logs
        return "OK", 200
    return "OK", 200

@app.route("/", methods=['GET'])
def index():
    return "Bot webhook running.", 200

# Set webhook with Telegram (called when module is imported)
def set_webhook():
    try:
        bot.remove_webhook()
        ok = bot.set_webhook(url=WEBHOOK_URL)
        logger.info("set_webhook result: %s (WEBHOOK_URL=%s)", ok, WEBHOOK_URL)
    except Exception:
        logger.exception("Failed to set webhook. Verify WEBHOOK_URL and connectivity.")

# set webhook now
set_webhook()

if __name__ == "__main__":
    # For local testing only - Render uses gunicorn
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))




@bot.message_handler(func=lambda m: True, content_types=['text','photo','audio','document','sticker','video','voice',
    'location','contact','video_note','animation'])
def log_everything(message):
    logger.info("GLOBAL LOGGER: got message from id=%s username=%s type=%s text=%s",
                message.from_user.id,
                message.from_user.username,
                message.content_type,
                (message.text[:80] if message.text else ""))
