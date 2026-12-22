import html
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, ChatJoinRequestHandler, CommandHandler,
    ContextTypes, Defaults, MessageHandler, filters,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMINS = {int(x) for x in os.getenv("ADMIN_ID", "").replace(" ", "").split(",") if x.isdigit()}
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
TZ = timezone(timedelta(hours=3))  # توقيت سوريا

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)

db = sqlite3.connect(os.getenv("DB_PATH", "bot.db"))
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY, title TEXT,
  sign TEXT DEFAULT '', buttons TEXT DEFAULT '', autojoin INTEGER DEFAULT 0, welcome TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY AUTOINCREMENT, channel INTEGER,
  admin INTEGER, msg INTEGER, text TEXT, run_at INTEGER);
CREATE TABLE IF NOT EXISTS force(grp INTEGER PRIMARY KEY, channel TEXT);
""")


def q(sql, *args):
    with db:
        return db.execute(sql, args).fetchall()


HELP = """🛠 <b>بوت إدارة القنوات</b>

<b>ربط قناة:</b> ضيف البوت مشرف فيها، وبعدين حوّل منها رسالة لهون.

<b>النشر:</b> ابعت أي رسالة (نص، صورة، فيديو، ملف) واختار: نشر هلأ أو جدولة.

/channels اختيار القناة
/sign النص — توقيع تحت كل منشور (بدون نص = حذف)
/buttons — أزرار تحت المنشورات، كل زر بسطر:
<code>/buttons
موقعنا - https://example.com</code>
/autojoin — تشغيل/إيقاف قبول طلبات الانضمام
/welcome النص — رسالة ترحيب للمقبولين
/queue المنشورات المجدولة
/del رقم — حذف منشور مجدول
/stats عدد المشتركين

<b>الاشتراك الإجباري (بالمجموعة):</b>
ضيف البوت مشرف بالمجموعة وبالقناة، واكتب بالمجموعة:
/force @channel
وللإيقاف: /unforce"""


def admin_only(fn):
    async def wrap(update: Update, ctx):
        if update.effective_user and update.effective_user.id in ADMINS:
            return await fn(update, ctx)
    return wrap


def current(ctx):
    cid = ctx.user_data.get("channel")
    rows = q("SELECT * FROM channels WHERE id=?", cid) if cid else q("SELECT * FROM channels LIMIT 1")
    return rows[0] if rows else None


def arg(update):
    parts = update.message.text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def keyboard(raw):
    rows = []
    for line in raw.splitlines():
        name, sep, url = line.rpartition(" - ")
        if sep and re.match(r"(https?|tg)://", url.strip()):
            rows.append([Btn(name.strip(), url=url.strip())])
    return Kb(rows) if rows else None


@admin_only
async def start(update, ctx):
    ctx.user_data.pop("waiting", None)
    await update.message.reply_text(HELP)


@admin_only
async def channels(update, ctx):
    rows = q("SELECT * FROM channels")
    if not rows:
        return await update.message.reply_text("ما في قنوات. حوّل رسالة من قناتك لهون.")
    await update.message.reply_text(
        "اختار القناة:", reply_markup=Kb([[Btn(r["title"], callback_data=f"ch:{r['id']}")] for r in rows]))


async def set_field(update, ctx, field, value):
    ch = current(ctx)
    if not ch:
        return await update.message.reply_text("اربط قناة أولاً.")
    q(f"UPDATE channels SET {field}=? WHERE id=?", value, ch["id"])
    await update.message.reply_text(f"✅ تم الحفظ لقناة {html.escape(ch['title'])}")


@admin_only
async def sign(update, ctx):
    await set_field(update, ctx, "sign", html.escape(arg(update)))


@admin_only
async def buttons(update, ctx):
    raw = arg(update)
    if raw and not keyboard(raw):
        return await update.message.reply_text("الصيغة: اسم الزر - https://...")
    await set_field(update, ctx, "buttons", raw)


@admin_only
async def welcome(update, ctx):
    await set_field(update, ctx, "welcome", html.escape(arg(update)))


@admin_only
async def autojoin(update, ctx):
    ch = current(ctx)
    if not ch:
        return await update.message.reply_text("اربط قناة أولاً.")
    new = 0 if ch["autojoin"] else 1
    q("UPDATE channels SET autojoin=? WHERE id=?", new, ch["id"])
    await update.message.reply_text("✅ القبول التلقائي شغال" if new else "⛔ القبول التلقائي متوقف")


@admin_only
async def queue(update, ctx):
    rows = q("SELECT p.id, p.run_at, c.title FROM posts p JOIN channels c ON c.id=p.channel "
             "ORDER BY run_at LIMIT 30")
    lines = [f"#{r['id']} • {html.escape(r['title'])} • "
             f"{datetime.fromtimestamp(r['run_at'], TZ):%Y-%m-%d %H:%M}" for r in rows]
    await update.message.reply_text("\n".join(lines) or "ما في منشورات مجدولة.")


@admin_only
async def delete(update, ctx):
    num = arg(update).lstrip("#")
    if not num.isdecimal():
        return await update.message.reply_text("الصيغة: /del 3")
    q("DELETE FROM posts WHERE id=?", int(num))
    await update.message.reply_text("🗑 تم")


@admin_only
async def stats(update, ctx):
    lines = []
    for r in q("SELECT * FROM channels"):
        try:
            n = await ctx.bot.get_chat_member_count(r["id"])
        except TelegramError:
            n = "؟"
        lines.append(f"{html.escape(r['title'])}: {n}")
    await update.message.reply_text("\n".join(lines) or "ما في قنوات.")


async def publish(bot, channel_id, admin_id, msg_id, text):
    rows = q("SELECT * FROM channels WHERE id=?", channel_id)
    if not rows:
        raise TelegramError("القناة غير مربوطة")
    ch = rows[0]
    markup = keyboard(ch["buttons"])
    tail = f"\n\n{ch['sign']}" if ch["sign"] else ""
    if text is not None and text.startswith("T:"):  # رسالة نصية
        await bot.send_message(channel_id, text[2:] + tail, reply_markup=markup)
    elif text is not None and tail:  # وسائط مع توقيع
        await bot.copy_message(channel_id, admin_id, msg_id,
                               caption=(text[2:] + tail).strip(), reply_markup=markup)
    else:  # ملصق أو بدون توقيع
        await bot.copy_message(channel_id, admin_id, msg_id, reply_markup=markup)


@admin_only
async def private_message(update, ctx):
    m = update.message
    origin = m.forward_origin
    if origin and origin.type == "channel":
        chat = origin.chat
        if not q("SELECT 1 FROM channels WHERE id=?", chat.id):
            try:
                me = await ctx.bot.get_chat_member(chat.id, ctx.bot.id)
                assert me.status == "administrator"
            except (TelegramError, AssertionError):
                return await m.reply_text("⚠️ ضيف البوت مشرف بالقناة أولاً.")
            q("INSERT INTO channels(id,title) VALUES(?,?)", chat.id, chat.title)
            ctx.user_data["channel"] = chat.id
            return await m.reply_text(f"✅ تم ربط {html.escape(chat.title)}")

    waiting = ctx.user_data.get("waiting")
    if waiting and m.text:
        value = m.text.strip()
        now = datetime.now(TZ)
        try:
            if len(value) <= 5:
                t = datetime.strptime(value, "%H:%M")
                when = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
                if when <= now:
                    when += timedelta(days=1)
            else:
                when = datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
            assert when > now
        except (ValueError, AssertionError):
            return await m.reply_text("وقت غير صالح. مثال: 18:30 أو 2027-01-05 18:30\n/start للإلغاء")
        q("INSERT INTO posts(channel,admin,msg,text,run_at) VALUES(?,?,?,?,?)",
          *waiting, int(when.timestamp()))
        ctx.user_data.pop("waiting")
        return await m.reply_text(f"⏰ انجدول: {when:%Y-%m-%d %H:%M}")

    if m.media_group_id:
        return await m.reply_text("ابعت الصور وحدة وحدة، الألبومات غير مدعومة.")
    ch = current(ctx)
    if not ch:
        return await m.reply_text("اربط قناة أولاً: حوّل منها رسالة لهون.")
    if m.text:
        text = "T:" + m.text_html
    elif m.photo or m.video or m.document or m.audio or m.voice or m.animation:
        text = "C:" + (m.caption_html or "")
    else:
        text = None
    ctx.user_data.setdefault("drafts", {})[m.message_id] = (ch["id"], m.chat_id, m.message_id, text)
    await m.reply_text(
        f"القناة: <b>{html.escape(ch['title'])}</b>",
        reply_markup=Kb([[Btn("🚀 نشر هلأ", callback_data=f"now:{m.message_id}"),
                          Btn("⏰ جدولة", callback_data=f"later:{m.message_id}")],
                         [Btn("❌ إلغاء", callback_data=f"no:{m.message_id}")]]))


@admin_only
async def on_button(update, ctx):
    query = update.callback_query
    await query.answer()
    action, value = query.data.split(":")
    if action == "ch":
        ctx.user_data["channel"] = int(value)
        return await query.edit_message_text("✅ تم اختيار القناة")
    draft = ctx.user_data.get("drafts", {}).pop(int(value), None)
    if not draft:
        return await query.edit_message_text("انتهت الجلسة، ابعت المنشور من جديد.")
    if action == "no":
        return await query.edit_message_text("تم الإلغاء")
    if action == "later":
        ctx.user_data["waiting"] = draft
        return await query.edit_message_text("ابعت الوقت: 18:30 أو 2027-01-05 18:30 (توقيت سوريا)")
    try:
        await publish(ctx.bot, *draft)
        await query.edit_message_text("✅ تم النشر")
    except TelegramError as e:
        await query.edit_message_text(f"❌ فشل النشر: {html.escape(str(e))}")


async def run_due(ctx: ContextTypes.DEFAULT_TYPE):
    for p in q("SELECT * FROM posts WHERE run_at<=?", int(datetime.now(TZ).timestamp())):
        q("DELETE FROM posts WHERE id=?", p["id"])
        try:
            await publish(ctx.bot, p["channel"], p["admin"], p["msg"], p["text"])
            note = f"✅ انتشر المنشور المجدول #{p['id']}"
        except TelegramError as e:
            note = f"❌ فشل المنشور #{p['id']}: {html.escape(str(e))}"
        try:
            await ctx.bot.send_message(p["admin"], note)
        except TelegramError:
            logging.warning(note)


async def join_request(update, ctx):
    req = update.chat_join_request
    rows = q("SELECT * FROM channels WHERE id=? AND autojoin=1", req.chat.id)
    if not rows:
        return
    await req.approve()
    if rows[0]["welcome"]:
        try:
            await ctx.bot.send_message(req.user_chat_id, rows[0]["welcome"])
        except TelegramError:
            pass


@admin_only
async def force(update, ctx):
    name = arg(update)
    if update.effective_chat.type == "private" or not name.startswith("@"):
        return await update.message.reply_text("اكتبها بالمجموعة: /force @channel")
    try:
        await ctx.bot.get_chat_member(name, ctx.bot.id)
    except TelegramError:
        return await update.message.reply_text("⚠️ ضيف البوت مشرف بالقناة أولاً.")
    q("INSERT OR REPLACE INTO force VALUES(?,?)", update.effective_chat.id, name)
    await update.message.reply_text("✅ الاشتراك الإجباري شغال")


@admin_only
async def unforce(update, ctx):
    q("DELETE FROM force WHERE grp=?", update.effective_chat.id)
    await update.message.reply_text("⛔ توقف الاشتراك الإجباري")


async def guard(update, ctx):
    m, user = update.effective_message, update.effective_user
    rows = q("SELECT channel FROM force WHERE grp=?", update.effective_chat.id)
    # رسائل القنوات والمشرفين المجهولين ما بتنفحص
    if not rows or not user or user.is_bot or m.sender_chat or user.id in ADMINS:
        return
    channel = rows[0]["channel"]
    try:
        member = await ctx.bot.get_chat_member(update.effective_chat.id, user.id)
        if member.status in ("creator", "administrator"):
            return
        sub = await ctx.bot.get_chat_member(channel, user.id)
        if sub.status not in ("left", "kicked"):
            return
        await m.delete()
        warn = await ctx.bot.send_message(
            update.effective_chat.id,
            f"{user.mention_html()} اشترك بالقناة لتقدر تكتب 👇",
            reply_markup=Kb([[Btn("📢 اشترك", url=f"https://t.me/{channel[1:]}")]]))
        ctx.job_queue.run_once(lambda c: warn.delete(), 30)
    except TelegramError as e:
        logging.warning("guard: %s", e)


def main():
    if not BOT_TOKEN or not ADMINS:
        raise RuntimeError("لازم BOT_TOKEN و ADMIN_ID")
    app = (Application.builder().token(BOT_TOKEN)
           .defaults(Defaults(parse_mode=ParseMode.HTML)).build())
    private = filters.ChatType.PRIVATE
    for name, fn in {"start": start, "channels": channels, "sign": sign, "buttons": buttons,
                     "welcome": welcome, "autojoin": autojoin, "queue": queue,
                     "del": delete, "stats": stats}.items():
        app.add_handler(CommandHandler(name, fn, filters=private))
    app.add_handler(CommandHandler("force", force))
    app.add_handler(CommandHandler("unforce", unforce))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(ChatJoinRequestHandler(join_request))
    app.add_handler(MessageHandler(private & ~filters.COMMAND & filters.UpdateType.MESSAGE, private_message))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL, guard))
    app.job_queue.run_repeating(run_due, interval=30, first=5)

    if RENDER_URL:
        app.run_webhook(listen="0.0.0.0", port=PORT, url_path=BOT_TOKEN,
                        webhook_url=f"{RENDER_URL}/{BOT_TOKEN}", allowed_updates=Update.ALL_TYPES)
    else:
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
