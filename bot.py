# -*- coding: utf-8 -*-
import os
import json
from flask import Flask, request, abort
import telebot

# --- Config from env ---
BOT_TOKEN = os.environ.get('BOT_TOKEN')
ADMIN_ID_ENV = os.environ.get('ADMIN_ID', '').strip()
WEBHOOK_URL = os.environ.get('WEBHOOK_URL')

if not BOT_TOKEN or not ADMIN_ID_ENV or not WEBHOOK_URL:
    raise SystemExit("Set BOT_TOKEN, ADMIN_ID, WEBHOOK_URL environment variables.")

try:
    ADMIN_ID = int(ADMIN_ID_ENV)
except ValueError:
    raise SystemExit("ADMIN_ID must be a numeric Telegram user id.")

# --- Bot init ---
bot = telebot.TeleBot(BOT_TOKEN, threaded=False)

# Use WEBHOOK_URL as-is. It should ALREADY end with '/<BOT_TOKEN>'
# Example: https://messages-bot.onrender.com/<BOT_TOKEN>
bot.remove_webhook()
bot.set_webhook(url=WEBHOOK_URL)

# --- Simple tiny state for reply mode ---
STATE_FILE = 'state.json'

def _load_state():
    try:
        with open(STATE_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def _save_state(state):
    with open(STATE_FILE, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False)

# --- Flask app (webhook endpoint) ---
app = Flask(__name__)

@app.route('/')
def index():
    return "Bot is running", 200

@app.route('/' + BOT_TOKEN, methods=['POST'])
def telegram_webhook():
    if request.headers.get('content-type') == 'application/json':
        json_str = request.get_data().decode('utf-8')
        update = telebot.types.Update.de_json(json_str)
        bot.process_new_updates([update])
        return '', 200
    abort(403)

# --- /start: show a simple welcome message to the user ---
@bot.message_handler(commands=['start'])
def send_welcome(message):
    text = (
        "• أهلاً بك عزيزي في بوت التواصل الخاص بي ❤️\n\n"
        "- أرسل رسالتك الآن لكي يتم إرسالها إلى مدير البوت وسوف يرد عليك بأقرب وقت. 📢"
    )
    bot.send_message(message.chat.id, text)

# --- User messages (forward to admin) ---
@bot.message_handler(
    func=lambda m: m.from_user and m.from_user.id != ADMIN_ID,
    content_types=[
        'text','photo','video','voice','document','sticker',
        'location','contact','animation','video_note'
    ]
)
def handle_user_message(message):
    u = message.from_user
    name = f"{(u.first_name or '').strip()} {(u.last_name or '' ).strip()}".strip() or "—"
    username = f"@{u.username}" if u.username else "—"

    header = (
        "📨 رسالة جديدة\n\n"
        f"👤 الاسم: {name}\n"
        f"🔹 اليوزر: {username}\n"
        f"🆔 معرف المستخدم: {u.id}\n"
        f"✉️ النوع: {message.content_type}"
    )

    # Inline controls for admin
    kb = telebot.types.InlineKeyboardMarkup()
    kb.add(
        telebot.types.InlineKeyboardButton("↩️ Reply", callback_data=f"reply_{u.id}"),
        telebot.types.InlineKeyboardButton("🔒 Block", callback_data=f"block_{u.id}")
    )

    bot.send_message(ADMIN_ID, header, reply_markup=kb)
    bot.forward_message(ADMIN_ID, message.chat.id, message.message_id)

    bot.send_message(message.chat.id, "✅ تم إرسال رسالتك إلى المسؤول. شكراً لك!")

# --- Admin messages (deliver to selected user) ---
@bot.message_handler(
    func=lambda m: m.from_user and m.from_user.id == ADMIN_ID,
    content_types=[
        'text','photo','video','voice','document','sticker',
        'location','contact','animation','video_note'
    ]
)
def handle_admin_message(message):
    state = _load_state()
    target_id = None

    # If admin replies directly to a forwarded message (works if forward_from is available)
    if message.reply_to_message and getattr(message.reply_to_message, "forward_from", None):
        target_id = message.reply_to_message.forward_from.id
        state.pop('reply_to', None)
    # Or if admin clicked Reply button before (reply mode)
    elif state.get('reply_to'):
        target_id = int(state.pop('reply_to'))
    else:
        bot.send_message(ADMIN_ID, "⚠️ لا يوجد مستخدم محدد. اضغط زر ↩️ Reply أو قم بالرد على الرسالة المُحوّلة.")
        return

    # Deliver the admin message
    try:
        bot.copy_message(target_id, message.chat.id, message.message_id)
    except Exception:
        if message.content_type == 'text':
            bot.send_message(target_id, message.text or "")
        else:
            bot.send_message(ADMIN_ID, "⚠️ تعذّر إرسال هذه الرسالة للمستخدم.")
            _save_state(state)
            return

    bot.send_message(ADMIN_ID, "✅ تم إرسال الرد إلى المستخدم.")
    _save_state(state)

# --- Inline buttons ---
@bot.callback_query_handler(func=lambda call: True)
def on_callback(call):
    data = call.data or ""
    if data.startswith("reply_"):
        # Put admin in reply mode to that user id
        target_id = int(data.split('_', 1)[1])
        state = _load_state()
        state['reply_to'] = target_id
        _save_state(state)
        bot.answer_callback_query(call.id, "تم تفعيل وضع الرد. أرسل رسالتك الآن.")
        bot.send_message(ADMIN_ID, f"✍️ سيتم إرسال الرسالة القادمة إلى المستخدم: {target_id}")
    elif data.startswith("block_"):
        # Placeholder only
        bot.answer_callback_query(call.id, "ميزة الحظر غير مفعلة حالياً.")
    else:
        bot.answer_callback_query(call.id)

if __name__ == "__main__":
    # Local run only; on Render use Gunicorn start command shown above
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
