import os, re, asyncio, logging, base64, hashlib, subprocess
from cryptography.fernet import Fernet
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import (ChatForwardsRestrictedError, FloodWaitError,
                             SessionPasswordNeededError)

logging.basicConfig(level=logging.INFO)
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
DATA_DIR = os.environ.get("DATA_DIR", "data")
SESSION_FILE = "session.enc"  # encrypted, committed to the repo
FERNET = Fernet(base64.urlsafe_b64encode(hashlib.sha256((BOT_TOKEN + API_HASH).encode()).digest()))
DL_DIR = os.path.join(DATA_DIR, "downloads")

bot = TelegramClient(StringSession(), API_ID, API_HASH)
user = None          # logged-in account client
TARGET = "me"        # replaced at startup with the bot's own chat
login = {}           # login state while /login is running

# t.me/user/123 | t.me/c/123/789 | topics t.me/c/123/55/789 | ranges .../100-150
LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?(c/)?([\w\d_]+)/(?:\d+/)?(\d+)(?:-(\d+))?")


def load_session():
    if os.environ.get("SESSION_STRING"):
        return os.environ["SESSION_STRING"]
    if os.path.exists(SESSION_FILE):
        try:
            return FERNET.decrypt(open(SESSION_FILE, "rb").read()).decode()
        except Exception:
            return None
    return None


async def start_user(session):
    global user
    c = TelegramClient(StringSession(session), API_ID, API_HASH)
    await c.connect()
    if not await c.is_user_authorized():
        return False
    user = c
    return True


# ---------------- saving ----------------
async def save_one(entity, msg_id, status):
    msg = await user.get_messages(entity, ids=msg_id)
    if not msg:
        return 0
    msgs = [msg]
    if msg.grouped_id:  # album
        around = await user.get_messages(entity, ids=list(range(msg_id - 10, msg_id + 11)))
        msgs = [m for m in around if m and m.grouped_id == msg.grouped_id]
    try:
        await user.forward_messages(TARGET, msgs)
        return len(msgs)
    except ChatForwardsRestrictedError:
        pass
    # protected: download on the server, then re-upload
    for m in msgs:
        if m.media:
            await status.edit(f"⬇️ بنزّل رسالة {m.id} (على السيرفر)...")
            path = await user.download_media(m, file=DL_DIR + "/")
            await status.edit(f"⬆️ برفع رسالة {m.id}...")
            doc = getattr(m, "document", None)
            try:
                await user.send_file(TARGET, path, caption=m.message or "",
                                     voice_note=bool(m.voice), video_note=bool(m.video_note),
                                     attributes=doc.attributes if doc else None,
                                     supports_streaming=bool(m.video))
            finally:
                if path and os.path.exists(path):
                    os.remove(path)
        elif m.message:
            await user.send_message(TARGET, "📝\n" + m.message)
    return len(msgs)


def parse_jobs(text):
    jobs = []
    for m in LINK_RE.finditer(text):
        entity = int(f"-100{m.group(2)}") if m.group(1) else m.group(2)
        a = int(m.group(3)); b = int(m.group(4) or a)
        for i in range(min(a, b), max(a, b) + 1):
            jobs.append((entity, i))
    return jobs


async def run_jobs(event, jobs):
    status = await event.reply(f"⏳ هبدأ في {len(jobs)} رسالة...")
    done = fail = saved = 0
    seen_albums = set()
    for entity, mid in jobs:
        try:
            n = await save_one(entity, mid, status)
            saved += n
            fail += (n == 0)
        except FloodWaitError as e:
            await status.edit(f"⏸ تليجرام طالب أستنى {e.seconds} ثانية...")
            await asyncio.sleep(e.seconds + 2)
            try: saved += await save_one(entity, mid, status)
            except Exception: fail += 1
        except Exception as e:
            logging.exception(e); fail += 1
        done += 1
        if done % 5 == 0 or done == len(jobs):
            await status.edit(f"📥 {done}/{len(jobs)} — اتحفظ {saved} | فشل {fail}")
        await asyncio.sleep(1.5)  # avoid flood limits
    await status.edit(f"✅ خلصت: اتحفظ {saved} رسالة هنا | فشل {fail}")


# ---------------- bot ----------------
@bot.on(events.NewMessage(func=lambda e: e.is_private))
async def handler(event):
    try:
        await _handler(event)
    except Exception as e:
        logging.exception(e)
        login.clear()
        await event.reply(f"❌ خطأ: {e}\nابعت /login تاني")


async def _handler(event):
    if event.sender_id != OWNER_ID:
        return
    text = (event.raw_text or "").strip()
    # ignore what the account itself drops here (saved files / forwarded posts)
    if event.fwd_from or event.message.media or text.startswith("📝"):
        return

    if text.startswith("/start"):
        return await event.reply(
            "📥 ابعت رابط أو كذا رابط (كل واحد في سطر)\n"
            "أو مدى: t.me/channel/100-150\n\n"
            "/login تسجيل دخول حسابك\n/logout خروج")

    if text.startswith("/logout"):
        if os.path.exists(SESSION_FILE):
            os.remove(SESSION_FILE); git_push("logout")
        if user: await user.log_out()
        return await event.reply("اتعمل خروج ✅")

    if text.startswith("/login"):
        c = TelegramClient(StringSession(), API_ID, API_HASH)
        await c.connect()
        login.clear(); login.update(client=c, step="phone")
        return await event.reply("ابعت رقمك بالصيغة الدولية: +2010xxxxxxxx")

    if login.get("step") == "phone":
        login["phone"] = text.replace(" ", "")
        r = await login["client"].send_code_request(login["phone"])
        login.update(hash=r.phone_code_hash, step="code")
        return await event.reply(
            f"📨 طريقة إرسال الكود: {type(r.type).__name__}\n"
            "دوّر في البحث على شات اسمه Telegram (رقم 42777)\n"
            "ابعت الكود اللي وصلك **بمسافات بين الأرقام** زي: 1 2 3 4 5\n"
            "(لازم المسافات، وإلا تليجرام هيلغي الكود)")

    if login.get("step") == "code":
        c = login["client"]
        try:
            await c.sign_in(login["phone"], re.sub(r"\D", "", text), phone_code_hash=login["hash"])
        except SessionPasswordNeededError:
            login["step"] = "2fa"
            await event.delete()
            return await event.reply("حسابك عليه باسورد (التحقق بخطوتين) — ابعته")
        return await finish_login(event)

    if login.get("step") == "2fa":
        await event.delete()  # don't keep the password in chat
        await login["client"].sign_in(password=text)
        return await finish_login(event)

    if not user:
        return await event.reply("لسه ماسجلتش دخول — ابعت /login")

    jobs = parse_jobs(text)
    if not jobs:
        return await event.reply("ابعت رابط رسالة زي t.me/channel/123")
    if len(jobs) > 1000:
        return await event.reply("أقصى حاجة 1000 رسالة في المرة")
    asyncio.create_task(run_jobs(event, jobs))


def git_push(msg):
    cmds = [["git", "add", "-A", SESSION_FILE], ["git", "commit", "-m", msg],
            ["git", "push"]]
    for c in cmds:
        r = subprocess.run(c, capture_output=True, text=True)
        logging.info("%s -> %s %s", c, r.returncode, r.stderr[-300:])


async def finish_login(event):
    global user
    c = login.pop("client"); login.clear()
    open(SESSION_FILE, "wb").write(FERNET.encrypt(c.session.save().encode()))
    git_push("save session")
    user = c
    me = await c.get_me()
    await event.reply(f"✅ اتسجل دخول باسم {me.first_name} — ابعت الروابط")


async def main():
    os.makedirs(DL_DIR, exist_ok=True)
    await bot.start(bot_token=BOT_TOKEN)
    global TARGET
    TARGET = (await bot.get_me()).username
    s = load_session()
    ok = s and await start_user(s)
    try:
        await bot.send_message(OWNER_ID, "🟢 البوت شغال" + ("" if ok else " — ابعت /login"))
    except Exception:
        logging.info("owner hasn't started the bot yet")
    await bot.run_until_disconnected()

asyncio.run(main())
