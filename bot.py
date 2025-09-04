
import os
import json
import logging
import threading
import time
from typing import Dict, Tuple

import telebot
from telebot import types

# ---------- CONFIG (from env) ----------
BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID_ENV = os.environ.get("ADMIN_ID")
if not BOT_TOKEN or not ADMIN_ID_ENV:
    raise SystemExit("ERROR: set BOT_TOKEN and ADMIN_ID environment variables.")

try:
    ADMIN_ID = int(ADMIN_ID_ENV)
except:
    raise SystemExit("ERROR: ADMIN_ID must be an integer (your Telegram numeric id).")
# ---------------------------------------

logging.basicConfig(level=logging.INFO)
bot = telebot.TeleBot(BOT_TOKEN, parse_mode='HTML')

STATE_FILE = "state.json"
_state_lock = threading.Lock()

# In-memory structures (mirrors file)
# pending_reply: { str(admin_id) : int(target_chat_id) }
pending_reply: Dict[str, int] = {}
# forwarded_map: { "admin_id:forwarded_message_id" : original_chat_id }
forwarded_map: Dict[str, int] = {}

# --- Persistence helpers ---
def load_state():
    global pending_reply, forwarded_map
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        # load pending_reply
        pr = data.get("pending_reply", {})
        # ensure ints
        pending_reply = {k: int(v) for k, v in pr.items()}
        # load forwarded_map
        fm = data.get("forwarded_map", {})
        forwarded_map = {k: int(v) for k, v in fm.items()}
        logging.info("Loaded state: pending_reply=%d forwarded_map=%d",
                     len(pending_reply), len(forwarded_map))
    except Exception as e:
        logging.exception("Failed to load state.json: %s", e)

def save_state():
    # atomic write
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
            logging.exception("Failed to save state.json: %s", e)
            # try best-effort write without atomic
            try:
                with open(STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
            except Exception:
                logging.exception("Fallback write also failed.")

# load state at startup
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

        # set pending reply so the next message admin sends will go to target_chat_id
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

# --- Receiving messages from users (not admin) ---
@bot.message_handler(func=lambda m: m.from_user and m.from_user.id != ADMIN_ID, content_types=[
    'text','photo','audio','document','sticker','video','voice',
    'location','contact','video_note','animation'
])
def handle_user_message(message: types.Message):
    # send header
    try:
        header = build_sender_header(message)
        send_header_with_reply_button(ADMIN_ID, message.chat.id, header)
    except Exception:
        logging.exception("Failed to send header to admin.")

    # forward the original message to admin and store mapping
    try:
        forwarded = bot.forward_message(ADMIN_ID, message.chat.id, message.message_id)
        key = make_fwd_key(ADMIN_ID, forwarded.message_id)
        with _state_lock:
            forwarded_map[key] = message.chat.id
            save_state()
    except Exception as e:
        logging.warning("Forward failed (%s). Trying fallback copy.", e)
        # fallback copy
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
        except Exception:
            logging.exception("Fallback copy failed.")

    # acknowledge the sender
    try:
        bot.send_message(message.chat.id, "✅ Your message was delivered. Thank you.")
    except Exception:
        pass

# --- Admin command to cancel pending reply ---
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
        logging.exception("Failed to deliver admin message to user: %s", e)
        return False, str(e)

# --- Admin message handler (to send replies) ---
@bot.message_handler(func=lambda m: m.from_user and m.from_user.id == ADMIN_ID, content_types=[
    'text','photo','audio','document','sticker','video','voice',
    'location','contact','video_note','animation'
])
def handle_admin_message(message: types.Message):
    admin_id = message.from_user.id

    # 1) If admin replied to a forwarded message, use mapping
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

    # 2) Else if there's a pending reply (from Reply button)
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

    # 3) No target: show help
    bot.reply_to(message, "No target to send to.\n• Click the <b>Reply</b> button in the header above a user's message, OR\n• Reply to a forwarded message and your message will be sent to that user.", parse_mode='HTML')

# --- graceful shutdown handler (optional) ---
def save_on_exit():
    try:
        logging.info("Saving state.json before exit...")
        save_state()
    except Exception:
        pass

if __name__ == "__main__":
    logging.info("Bot started. ADMIN_ID: %s", ADMIN_ID)
    try:
        bot.infinity_polling(timeout=60, long_polling_timeout=60)
    except KeyboardInterrupt:
        save_on_exit()
        logging.info("Exited by user")
    except Exception:
        logging.exception("Unexpected error; saving state and exiting.")
        save_on_exit()
        raise
