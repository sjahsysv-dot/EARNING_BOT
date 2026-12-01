#!/usr/bin/env python3
"""
TOP NUMBER style Telegram bot
- Force join (channel + group) on first /start, checked by admin-set chats
- Main menu: GET NUMBER, BULK, PROFILE, STATUS, LIVE TRAFFIC
- Profile: balance / referral / leaderboard / OTP history + download
- Number provider API is set from the ADMIN PANEL (SMS-Activate compatible API:
  getNumber / getStatus / setStatus / getBalance / getNumbersStatus)
- Admin panel is HIDDEN: only user IDs in ADMIN_IDS can see or open it.
  Non-admins never see the button and /admin gives them nothing.
Config (.env):
  BOT_TOKEN=123456:ABC...
  ADMIN_IDS=111111111,222222222
Run:  python bot.py
"""
import io
import json
import os
import sqlite3
import time
from datetime import datetime

import requests
from telegram import (InlineKeyboardButton, InlineKeyboardMarkup,
                      KeyboardButton, ReplyKeyboardMarkup, Update)
from telegram.constants import ChatMemberStatus
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

DB_PATH = os.environ.get("DB_PATH", "bot.db")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(";", ",").split(",") if x.strip().isdigit()}

DEFAULT_SETTINGS = {
    "api_base": "https://api.sms-activate.ae/stubs/handler_api.php",
    "api_key": "",
    "price_per_number": "0.10",
    "ref_reward": "0.15",
    "ref_otp_needed": "10",
    "min_withdraw": "1.00",
    "withdrawals_open": "0",
    "required_channel": "",   # e.g. @MyChannel  ("" = off)
    "required_group": "",     # e.g. @MyGroup or -1001234567890 ("" = off)
    "otp_expiry_min": "60",
    "services": json.dumps({"Facebook": "fb", "WhatsApp": "wa", "Telegram": "tg",
                            "Instagram": "ig", "Google": "go", "TikTok": "lf"}),
    # provider country id -> display name (must match YOUR provider's country IDs)
    "countries": json.dumps({"0": "Russia", "6": "Indonesia", "16": "UK", "22": "India",
                             "43": "Germany", "60": "Malaysia", "73": "Brazil",
                             "151": "Chile", "187": "USA"}),
}

# ---------------------------------------------------------------- DB layer
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
        user_id INTEGER PRIMARY KEY, username TEXT, name TEXT,
        balance REAL DEFAULT 0, earned REAL DEFAULT 0, pending REAL DEFAULT 0,
        otp_count INTEGER DEFAULT 0, referrer INTEGER, ref_qualified INTEGER DEFAULT 0,
        joined TEXT);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS orders(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, activation_id TEXT,
        number TEXT, service TEXT, country TEXT, status TEXT DEFAULT 'waiting',
        otp TEXT, created INTEGER);
    CREATE TABLE IF NOT EXISTS traffic(
        id INTEGER PRIMARY KEY AUTOINCREMENT, service TEXT, country TEXT,
        number_masked TEXT, ts INTEGER);
    """)
    for k, v in DEFAULT_SETTINGS.items():
        c.execute("INSERT OR IGNORE INTO settings(k,v) VALUES(?,?)", (k, v))
    c.commit(); c.close()

def get_setting(k):
    c = db(); row = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone(); c.close()
    return row["v"] if row else DEFAULT_SETTINGS.get(k, "")

def set_setting(k, v):
    c = db(); c.execute("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
    c.commit(); c.close()

def get_user(uid):
    c = db(); row = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone(); c.close()
    return row

def ensure_user(u, referrer=None):
    if get_user(u.id) is None:
        c = db()
        c.execute("INSERT INTO users(user_id,username,name,referrer,joined) VALUES(?,?,?,?,?)",
                  (u.id, u.username or "", u.first_name or "", referrer, datetime.now().strftime("%Y-%m-%d")))
        c.commit(); c.close()
    return get_user(u.id)

def add_balance(uid, amount, earned=False):
    c = db()
    c.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amount, uid))
    if earned:
        c.execute("UPDATE users SET earned=earned+? WHERE user_id=?", (amount, uid))
    c.commit(); c.close()

def is_admin(uid):
    return uid in ADMIN_IDS

# ---------------------------------------------------------------- provider API
def provider_call(params):
    """SMS-Activate compatible handler call. Returns text response."""
    base = get_setting("api_base"); key = get_setting("api_key")
    if not key:
        return None, "API key set kora nai — admin panel theke set korte hobe."
    try:
        r = requests.get(base, params={"api_key": key, **params}, timeout=25)
        return r.text.strip(), None
    except Exception as e:
        return None, f"API error: {e}"

def provider_get_number(service_code, country_id):
    text, err = provider_call({"action": "getNumberV2", "service": service_code, "country": country_id})
    if err:
        return None, err
    try:
        data = json.loads(text)
        return {"activation_id": str(data["activationId"]), "number": "+" + str(data["phoneNumber"])}, None
    except Exception:
        return None, f"Provider response: {text[:200]}"

def provider_status(activation_id):
    text, err = provider_call({"action": "getStatus", "id": activation_id})
    if err or not text:
        return "wait", None
    if text.startswith("STATUS_OK:"):
        return "ok", text.split(":", 1)[1]
    if text in ("STATUS_CANCEL",):
        return "cancel", None
    return "wait", None

def provider_set_status(activation_id, status):
    provider_call({"action": "setStatus", "id": activation_id, "status": status})

# ---------------------------------------------------------------- force join
async def joined_all(update, context):
    """Returns (ok, missing_list). Empty required chats = always ok."""
    uid = update.effective_user.id
    missing = []
    for key in ("required_channel", "required_group"):
        chat = get_setting(key).strip()
        if not chat:
            continue
        try:
            m = await context.bot.get_chat_member(chat, uid)
            if m.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
                missing.append(chat)
        except Exception:
            missing.append(chat)
    return (len(missing) == 0), missing

def join_keyboard(missing):
    btns = []
    for chat in missing:
        name = chat.lstrip("@")
        btns.append([InlineKeyboardButton(f"➡️ Join {chat}", url=f"https://t.me/{name}")])
    btns.append([InlineKeyboardButton("✅ Joined — Check", callback_data="check_join")])
    return InlineKeyboardMarkup(btns)

async def require_join(update, context):
    ok, missing = await joined_all(update, context)
    if ok:
        return True
    text = "🔒 Age channel/group e join koro, tarpor bot use korte parba:"
    if update.callback_query:
        await update.callback_query.message.reply_text(text, reply_markup=join_keyboard(missing))
    else:
        await update.message.reply_text(text, reply_markup=join_keyboard(missing))
    return False

# ---------------------------------------------------------------- keyboards
def main_keyboard(uid):
    rows = [[KeyboardButton("📲 GET NUMBER"), KeyboardButton("📦 BULK")],
            [KeyboardButton("👤 PROFILE"), KeyboardButton("📊 STATUS")],
            [KeyboardButton("🔴 LIVE TRAFFIC")]]
    if is_admin(uid):
        rows.append([KeyboardButton("🛠 ADMIN PANEL")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)

def profile_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 BALANCE", callback_data="p_balance"),
         InlineKeyboardButton("👥 REFERRAL", callback_data="p_referral")],
        [InlineKeyboardButton("🏆 LEADERBOARD", callback_data="p_leaderboard"),
         InlineKeyboardButton("⬇️ DOWNLOAD OTP", callback_data="p_download")]])

# ---------------------------------------------------------------- handlers
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    referrer = None
    if context.args and context.args[0].startswith("ref_"):
        try:
            r = int(context.args[0][4:])
            if r != u.id:
                referrer = r
        except ValueError:
            pass
    ensure_user(u, referrer)
    if not await require_join(update, context):
        return
    me = await context.bot.get_me()
    await update.message.reply_text(
        f"✅ ACCESS GRANTED — Welcome!\n\n✨ TOP NUMBER BOT 🌟\n"
        f"👋 {u.first_name} • 💰 ${get_user(u.id)['balance']:.4f} USDT\n\n"
        f"Use the menu below to get started.\n@{me.username}",
        reply_markup=main_keyboard(u.id))

async def check_join_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    ok, missing = await joined_all(update, context)
    if ok:
        await q.answer("✅ Join confirm hoyeche!")
        await q.message.reply_text("✅ ACCESS GRANTED — menu theke shuru koro 👇",
                                   reply_markup=main_keyboard(update.effective_user.id))
    else:
        await q.answer("❌ Ekhono join hoy ni — age join koro.", show_alert=True)

async def get_number_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_join(update, context):
        return
    services = json.loads(get_setting("services"))
    btns = [[InlineKeyboardButton(name, callback_data=f"svc|{code}")] for name, code in services.items()]
    await update.message.reply_text("📲 Kon service er number lagbe?", reply_markup=InlineKeyboardMarkup(btns))

async def service_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    _, code = q.data.split("|", 1)
    context.user_data["service"] = code
    countries = json.loads(get_setting("countries"))
    btns = [[InlineKeyboardButton(name, callback_data=f"cty|{cid}")] for cid, name in countries.items()]
    await q.message.reply_text("🌍 Kon desh er number lagbe?", reply_markup=InlineKeyboardMarkup(btns))

async def country_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = q.from_user.id
    _, cid = q.data.split("|", 1)
    service = context.user_data.get("service", "fb")
    price = float(get_setting("price_per_number"))
    user = ensure_user(q.from_user)
    if user["balance"] < price:
        await q.message.reply_text(f"❌ Balance kom. Lagbe ${price:.2f}, ache ${user['balance']:.4f} USDT.\nDeposit er jonno admin er sathe jogajog koro.")
        return
    res, err = provider_get_number(service, cid)
    if err:
        await q.message.reply_text(f"❌ Number neya jay ni.\n{err}")
        return
    add_balance(uid, -price)
    countries = json.loads(get_setting("countries"))
    cname = countries.get(cid, cid)
    c = db()
    c.execute("INSERT INTO orders(user_id,activation_id,number,service,country,created) VALUES(?,?,?,?,?,?)",
              (uid, res["activation_id"], res["number"], service, cname, int(time.time())))
    c.commit(); c.close()
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Change Number", callback_data=f"chg|{res['activation_id']}"),
                                InlineKeyboardButton("👥 OTP Group", url="https://t.me/")]])
    await q.message.reply_text(
        f"📲 Number: {res['number']}\nService: {service} • Country: {cname}\n"
        f"⏳ Waiting for OTP... (expiry {get_setting('otp_expiry_min')} min)\nOTP ashle ekhanei pathiye dibo.",
        reply_markup=kb)
    context.application.job_queue.run_repeating(poll_otp, interval=20, first=20,
                                                data={"activation_id": res["activation_id"], "user_id": uid},
                                                name=f"otp_{res['activation_id']}")

async def change_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    _, aid = q.data.split("|", 1)
    provider_set_status(aid, 8)
    c = db(); c.execute("UPDATE orders SET status='cancelled' WHERE activation_id=?", (aid,)); c.commit(); c.close()
    for job in context.application.job_queue.get_jobs_by_name(f"otp_{aid}"):
        job.schedule_removal()
    await q.message.reply_text("🔄 Number cancel kora hoyeche. GET NUMBER theke notun nao.")

async def poll_otp(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    aid, uid = data["activation_id"], data["user_id"]
    c = db(); row = c.execute("SELECT * FROM orders WHERE activation_id=?", (aid,)).fetchone()
    if not row or row["status"] != "waiting":
        context.job.schedule_removal(); c.close(); return
    if int(time.time()) - row["created"] > int(get_setting("otp_expiry_min")) * 60:
        provider_set_status(aid, 8)
        c.execute("UPDATE orders SET status='expired' WHERE id=?", (row["id"],)); c.commit(); c.close()
        context.job.schedule_removal()
        await context.bot.send_message(uid, f"⌛ OTP ashe ni, number expire hoye geche: {row['number']}")
        return
    status, code = provider_status(aid)
    if status == "ok":
        c.execute("UPDATE orders SET status='done', otp=? WHERE id=?", (code, row["id"]))
        c.execute("UPDATE users SET otp_count=otp_count+1 WHERE user_id=?", (uid,))
        masked = row["number"][:5] + "****" + row["number"][-2:]
        c.execute("INSERT INTO traffic(service,country,number_masked,ts) VALUES(?,?,?,?)",
                  (row["service"], row["country"], masked, int(time.time())))
        c.commit()
        user = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        # referral qualification
        if user["referrer"] and not user["ref_qualified"] and user["otp_count"] >= int(get_setting("ref_otp_needed")):
            c.execute("UPDATE users SET ref_qualified=1 WHERE user_id=?", (uid,)); c.commit()
            reward = float(get_setting("ref_reward"))
            add_balance(user["referrer"], reward, earned=True)
            try:
                await context.bot.send_message(user["referrer"], f"🎉 Referral qualified! +${reward:.2f} USDT credit hoyeche.")
            except Exception:
                pass
        c.close()
        provider_set_status(aid, 6)
        context.job.schedule_removal()
        await context.bot.send_message(uid, f"✅ OTP esheche!\nNumber: {row['number']}\n🔑 OTP: {code}")
    elif status == "cancel":
        c.execute("UPDATE orders SET status='cancelled' WHERE id=?", (row["id"],)); c.commit(); c.close()
        context.job.schedule_removal()

async def bulk_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_join(update, context):
        return
    await update.message.reply_text("📦 BULK: koyta number lagbe, service ar country shoho admin er deya format e GET NUMBER theke ek ek kore neya jabe.\nBulk export er jonno PROFILE > DOWNLOAD OTP theke tomar sob number/OTP file paba.")

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_join(update, context):
        return
    c = db()
    active = c.execute("SELECT COUNT(*) n FROM orders WHERE status='waiting'").fetchone()["n"]
    done = c.execute("SELECT COUNT(*) n FROM orders WHERE status='done'").fetchone()["n"]
    users_n = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
    c.close()
    text, err = provider_call({"action": "getNumbersStatus"})
    stock = "provider API set kora nai" if err else "provider online ✅"
    await update.message.reply_text(f"📊 STATUS\nUsers: {users_n}\nActive orders (waiting OTP): {active}\nCompleted OTPs: {done}\nProvider: {stock}\nPrice: ${get_setting('price_per_number')} / number")

async def traffic_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_join(update, context):
        return
    c = db(); rows = c.execute("SELECT * FROM traffic ORDER BY id DESC LIMIT 10").fetchall(); c.close()
    if not rows:
        await update.message.reply_text("🔴 LIVE TRAFFIC\nEkhono kono OTP event nai.")
        return
    lines = ["🔴 LIVE TRAFFIC (last OTPs)"]
    for r in rows:
        lines.append(f"• {r['service']} • {r['country']} • {r['number_masked']} • {datetime.fromtimestamp(r['ts']).strftime('%H:%M:%S')}")
    await update.message.reply_text("\n".join(lines))

async def profile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_join(update, context):
        return
    u = ensure_user(update.effective_user)
    c = db(); refs = c.execute("SELECT COUNT(*) n FROM users WHERE referrer=?", (u["user_id"],)).fetchone()["n"]; c.close()
    await update.message.reply_text(
        f"👤 PROFILE\nName: {update.effective_user.first_name}\nID: {u['user_id']}\nJoined: {u['joined']}\n\n"
        f"💰 Balance: ${u['balance']:.4f} USDT\n🏆 Earned: ${u['earned']:.4f} USDT\n"
        f"📩 OTPs: {u['otp_count']}\n👥 Refs: {refs}",
        reply_markup=profile_keyboard())

async def profile_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = q.from_user.id; u = ensure_user(q.from_user)
    me = await context.bot.get_me()
    if q.data == "p_balance":
        txt = (f"💰 BALANCE\nAvailable: ${u['balance']:.4f} USDT\nPending: ${u['pending']:.4f}\nEarned: ${u['earned']:.4f}\n"
               f"Minimum withdrawal: ${get_setting('min_withdraw')}\nWithdrawals: {'OPEN' if get_setting('withdrawals_open')=='1' else 'paused by admin'}")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("💸 WITHDRAW", callback_data="p_withdraw"),
                                    InlineKeyboardButton("📩 OTP HISTORY", callback_data="p_history")]])
        await q.message.reply_text(txt, reply_markup=kb)
    elif q.data == "p_withdraw":
        if get_setting("withdrawals_open") != "1":
            await q.message.reply_text("⏸ Withdrawals are paused by admin.")
        elif u["balance"] < float(get_setting("min_withdraw")):
            await q.message.reply_text(f"❌ Minimum withdrawal ${get_setting('min_withdraw')} — tomar balance kom.")
        else:
            await q.message.reply_text("✅ Withdraw request admin ke pathano hoyeche. Admin approve korle payment paba.")
            for a in ADMIN_IDS:
                try: await context.bot.send_message(a, f"💸 Withdraw request: user {uid} (${u['balance']:.2f})")
                except Exception: pass
    elif q.data == "p_referral":
        c = db()
        total = c.execute("SELECT COUNT(*) n FROM users WHERE referrer=?", (uid,)).fetchone()["n"]
        qual = c.execute("SELECT COUNT(*) n FROM users WHERE referrer=? AND ref_qualified=1", (uid,)).fetchone()["n"]
        c.close()
        link = f"https://t.me/{me.username}?start=ref_{uid}"
        txt = (f"👥 REFERRAL\nProti successful referral: ${get_setting('ref_reward')} USDT\n"
               f"Credit hoy referred user {get_setting('ref_otp_needed')} ta OTP pawar por (anti-fake protection).\n\n"
               f"🔗 Tomar link: {link}\nTotal Invited: {total}\nQualified: {qual}\nEarnings: ${u['earned']:.4f}")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Share Link", url=f"https://t.me/share/url?url={link}")]])
        await q.message.reply_text(txt, reply_markup=kb)
    elif q.data == "p_leaderboard":
        c = db(); rows = c.execute("SELECT name, otp_count FROM users ORDER BY otp_count DESC LIMIT 10").fetchall(); c.close()
        lines = ["🏆 LEADERBOARD (OTP)"] + [f"{i+1}. {r['name'] or 'User'} — {r['otp_count']} OTP" for i, r in enumerate(rows)]
        await q.message.reply_text("\n".join(lines))
    elif q.data in ("p_history", "p_download"):
        c = db(); rows = c.execute("SELECT number, service, country, otp, created FROM orders WHERE user_id=? AND status='done' ORDER BY id DESC LIMIT 500", (uid,)).fetchall(); c.close()
        if not rows:
            await q.message.reply_text("📩 OTP HISTORY\nNo OTPs received yet.")
            return
        buf = io.StringIO()
        for r in rows:
            buf.write(f"{r['number']} | {r['service']} | {r['country']} | OTP: {r['otp']} | {datetime.fromtimestamp(r['created'])}\n")
        buf.seek(0)
        await q.message.reply_document(document=io.BytesIO(buf.getvalue().encode()),
                                       filename="my_otps.txt", caption="⬇️ Tomar OTP history file")

# ---------------------------------------------------------------- admin
async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        return  # hidden: non-admin der kichui show hobe na
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 Set Number API Key", callback_data="a_apikey"),
         InlineKeyboardButton("🌐 Set API Base URL", callback_data="a_apibase")],
        [InlineKeyboardButton("💲 Set Price", callback_data="a_price"),
         InlineKeyboardButton("👥 Set Referral Reward", callback_data="a_refreward")],
        [InlineKeyboardButton("📢 Set Required Channel", callback_data="a_channel"),
         InlineKeyboardButton("👥 Set Required Group", callback_data="a_group")],
        [InlineKeyboardButton("💰 Add Balance (user)", callback_data="a_addbal"),
         InlineKeyboardButton("📣 Broadcast", callback_data="a_broadcast")],
        [InlineKeyboardButton("💸 Toggle Withdrawals", callback_data="a_withdraw"),
         InlineKeyboardButton("📊 Bot Stats", callback_data="a_stats")],
        [InlineKeyboardButton("💳 Provider Balance", callback_data="a_provbal")]])
    await update.message.reply_text("🛠 ADMIN PANEL (shudhu admin dekhte pay)", reply_markup=kb)

ADMIN_PROMPTS = {
    "a_apikey": ("api_key", "🔑 Number provider er API key ta pathao:"),
    "a_apibase": ("api_base", "🌐 API base URL ta pathao (SMS-Activate compatible handler URL):"),
    "a_price": ("price_per_number", "💲 Proti number er price (USDT, jemon 0.10) pathao:"),
    "a_refreward": ("ref_reward", "👥 Referral reward (USDT, jemon 0.15) pathao:"),
    "a_channel": ("required_channel", "📢 Force-join channel (@username) pathao — off korte chaile 'off' lekho:"),
    "a_group": ("required_group", "👥 Force-join group (@username ba -100... id) pathao — off korte chaile 'off' lekho:"),
    "a_addbal": ("__addbal__", "💰 Format: USERID AMOUNT  (jemon: 6824073728 5.00)"),
    "a_broadcast": ("__broadcast__", "📣 Broadcast message ta pathao — sob user pabe:"),
}

async def admin_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer(); return  # hidden for non-admins
    await q.answer()
    if q.data in ADMIN_PROMPTS:
        key, prompt = ADMIN_PROMPTS[q.data]
        context.user_data["admin_wait"] = key
        await q.message.reply_text(prompt)
    elif q.data == "a_withdraw":
        cur = get_setting("withdrawals_open")
        set_setting("withdrawals_open", "0" if cur == "1" else "1")
        await q.message.reply_text(f"💸 Withdrawals ekhon: {'OPEN' if cur != '1' else 'PAUSED'}")
    elif q.data == "a_stats":
        c = db()
        n = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        o = c.execute("SELECT COUNT(*) n FROM orders WHERE status='done'").fetchone()["n"]
        b = c.execute("SELECT COALESCE(SUM(balance),0) s FROM users").fetchone()["s"]
        c.close()
        await q.message.reply_text(f"📊 Bot Stats\nUsers: {n}\nCompleted OTPs: {o}\nTotal user balances: ${b:.2f}")
    elif q.data == "a_provbal":
        text, err = provider_call({"action": "getBalance"})
        await q.message.reply_text(f"💳 Provider balance: {err or text}")

async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    key = context.user_data.get("admin_wait")
    if not key or not is_admin(uid):
        return False
    context.user_data["admin_wait"] = None
    val = update.message.text.strip()
    if key == "__addbal__":
        try:
            tid, amt = val.split()
            ensure = get_user(int(tid))
            if not ensure:
                await update.message.reply_text("❌ Oi user bot e nai (age start dite hobe)."); return True
            add_balance(int(tid), float(amt))
            await update.message.reply_text(f"✅ User {tid} ke ${float(amt):.2f} add kora hoyeche.")
        except Exception:
            await update.message.reply_text("❌ Format thik nai. USERID AMOUNT dao.")
        return True
    if key == "__broadcast__":
        c = db(); ids = [r["user_id"] for r in c.execute("SELECT user_id FROM users").fetchall()]; c.close()
        sent = 0
        for tid in ids:
            try:
                await context.bot.send_message(tid, f"📣 {val}"); sent += 1
            except Exception:
                pass
        await update.message.reply_text(f"📣 Broadcast sesh: {sent}/{len(ids)} user peyece.")
        return True
    if val.lower() == "off" and key in ("required_channel", "required_group"):
        val = ""
    set_setting(key, val)
    shown = "********" if key == "api_key" else (val or "(off)")
    await update.message.reply_text(f"✅ Set hoyeche: {key} = {shown}")
    return True

async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await admin_text(update, context):
        return
    t = update.message.text
    if t == "📲 GET NUMBER": await get_number_menu(update, context)
    elif t == "📦 BULK": await bulk_cmd(update, context)
    elif t == "👤 PROFILE": await profile_cmd(update, context)
    elif t == "📊 STATUS": await status_cmd(update, context)
    elif t == "🔴 LIVE TRAFFIC": await traffic_cmd(update, context)
    elif t == "🛠 ADMIN PANEL": await admin_cmd(update, context)

def start_health_server():
    """Tiny HTTP server so free Web Service hosts (Render / HF Spaces) keep the bot alive."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"OK - bot running")
        def log_message(self, *a):
            pass

    port = int(os.environ.get("PORT", "7860"))
    threading.Thread(target=HTTPServer(("0.0.0.0", port), H).serve_forever, daemon=True).start()

def main():
    init_db()
    start_health_server()
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN set kora nai (.env ba server env e dao)")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("profile", profile_cmd))
    app.add_handler(CallbackQueryHandler(check_join_cb, pattern="^check_join$"))
    app.add_handler(CallbackQueryHandler(service_cb, pattern="^svc\\|"))
    app.add_handler(CallbackQueryHandler(country_cb, pattern="^cty\\|"))
    app.add_handler(CallbackQueryHandler(change_cb, pattern="^chg\\|"))
    app.add_handler(CallbackQueryHandler(profile_cb, pattern="^p_"))
    app.add_handler(CallbackQueryHandler(admin_cb, pattern="^a_"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    print("Bot running...")
    import asyncio
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling()

if __name__ == "__main__":
    main()
