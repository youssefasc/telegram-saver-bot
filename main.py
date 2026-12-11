import os, re, asyncio, logging, base64, hashlib, subprocess
from cryptography.fernet import Fernet
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import (ChatForwardsRestrictedError, FloodWaitError,
                             SessionPasswordNeededError)
import segno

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
    r"(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?(c/)?([\w\d_]+)/(?:\d+/)?(\d+)")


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
    try:
        await user.forward_messages(TARGET, msgs)
        return len(msgs)
    except ChatForwardsRestrictedError:
        pass
    # protected: download on the server, then re-upload
    for m in msgs:
        if m.media:
            path = await user.download_media(m, file=DL_DIR + "/")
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
        job = (entity, int(m.group(3)))
        if job not in jobs:
            jobs.append(job)
    return jobs


def bar(done, total, w=12):
    f = int(w * done / total) if total else w
    return "▰" * f + "▱" * (w - f)


def fmt_time(sec):
    sec = int(sec)
    return f"{sec // 60}د {sec % 60}ث" if sec >= 60 else f"{sec}ث"


async def run_jobs(event, jobs):
    import time
    t0 = time.time()
    total = len(jobs)
    status = await event.reply(f"⏳ استلمت {total} رابط... ببدأ")
    st = {"done": 0, "saved": 0}
    failed = []                      # (link, reason)
    sem = asyncio.Semaphore(4)       # 4 files at the same time

    def link_of(entity, mid):
        return (f"t.me/c/{str(entity)[4:]}/{mid}" if isinstance(entity, int)
                else f"t.me/{entity}/{mid}")

    async def one(entity, mid):
        async with sem:
            reason = "فشل بعد محاولتين"
            for _ in range(2):
                try:
                    n = await save_one(entity, mid, status)
                    if n:
                        st["saved"] += n; reason = None
                    else:
                        reason = "الرسالة مش موجودة أو حسابك مش عضو"
                    break
                except FloodWaitError as e:
                    await asyncio.sleep(e.seconds + 1)
                except Exception as e:
                    logging.exception(e); reason = str(e)[:80]
                    break
            if reason:
                failed.append((link_of(entity, mid), reason))
            st["done"] += 1

    def render(final=False):
        el = time.time() - t0
        head = "✅ خلصت" if final else "📥 جاري الحفظ"
        lines = [f"{head}",
                 f"{bar(st['done'], total)}  {st['done']}/{total}",
                 "",
                 f"✔️ اتحفظ: {st['saved']}",
                 f"❌ فشل: {len(failed)}",
                 f"⏱ الوقت: {fmt_time(el)}"]
        if not final and st["done"]:
            left = el / st["done"] * (total - st["done"])
            lines.append(f"⌛ المتبقي تقريباً: {fmt_time(left)}")
        if final and failed:
            lines += ["", "الروابط اللي فشلت:"]
            lines += [f"• {l}\n   ↳ {r}" for l, r in failed[:20]]
            if len(failed) > 20: lines.append(f"... و{len(failed) - 20} كمان")
        return "\n".join(lines)

    async def progress():
        last = -1
        while st["done"] < total:
            await asyncio.sleep(4)
            if st["done"] != last:
                last = st["done"]
                try: await status.edit(render())
                except Exception: pass

    p = asyncio.create_task(progress())
    await asyncio.gather(*(one(e, m) for e, m in jobs))
    p.cancel()
    await status.edit(render(final=True))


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
            "👋 أهلاً! أنا بحفظلك أي ملف أو صورة أو فويس من تليجرام\n\n"
            "📌 الاستخدام:\n"
            "ابعت رابط رسالة، أو كذا رابط (كل واحد في سطر)\n"
            "مثال: t.me/channel/123\n\n"
            "⚙️ الأوامر:\n"
            "/qr — تسجيل دخول من غير كود (الأسهل)\n"
            "/login — تسجيل دخول برقمك وكود\n"
            "/logout — تسجيل خروج")

    if text.startswith("/logout"):
        if os.path.exists(SESSION_FILE):
            os.remove(SESSION_FILE); git_push("logout")
        if user: await user.log_out()
        return await event.reply("اتعمل خروج ✅")

    if text.startswith("/qr"):
        old = login.pop("qr_task", None)
        if old: old.cancel()
        login.clear()
        login["qr_task"] = asyncio.create_task(qr_flow(event))
        return

    if text.startswith("/login"):
        old = login.pop("qr_task", None)
        if old: old.cancel()
        c = TelegramClient(StringSession(), API_ID, API_HASH)
        await c.connect()
        login.clear(); login.update(client=c, step="phone")
        return await event.reply("ابعت رقمك بالصيغة الدولية: +2010xxxxxxxx")

    if login.get("step") == "phone":
        login["phone"] = text.replace(" ", "")
        r = await login["client"].send_code_request(login["phone"])
        login.update(hash=r.phone_code_hash, step="code")
        kind = type(r.type).__name__
        return await event.reply(
            f"📨 الكود هيوصلك: {CODE_PLACES.get(kind, kind)}\n"
            "لو ماوصلش خلال دقيقتين ابعت /qr بدل كده (من غير كود)\n"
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
        return await event.reply("⚠️ مالقيتش أي رابط في رسالتك\nابعت رابط زي: t.me/channel/123")
    if len(jobs) > 1000:
        return await event.reply("أقصى حاجة 1000 رسالة في المرة")
    asyncio.create_task(run_jobs(event, jobs))


def git_push(msg):
    cmds = [["git", "add", "-A", SESSION_FILE], ["git", "commit", "-m", msg],
            ["git", "push"]]
    for c in cmds:
        r = subprocess.run(c, capture_output=True, text=True)
        logging.info("%s -> %s %s", c, r.returncode, r.stderr[-300:])


CODE_PLACES = {
    "SentCodeTypeApp": "في تطبيق تليجرام، في شات اسمه Telegram (رقم 42777)",
    "SentCodeTypeSms": "رسالة SMS على موبايلك",
    "SentCodeTypeCall": "مكالمة على موبايلك",
    "SentCodeTypeFlashCall": "مكالمة سريعة على موبايلك",
    "SentCodeTypeMissedCall": "مكالمة فايتة، الكود آخر أرقام الرقم اللي رن",
    "SentCodeTypeEmailCode": "على الإيميل المربوط بحساب تليجرام",
    "SentCodeTypeFragmentSms": "على رقم Fragment",
    "SentCodeTypeSetUpEmailRequired": "تليجرام عايز تربط إيميل الأول، جرّب /qr",
}


async def qr_flow(event):
    try:
        await _qr_flow(event)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logging.exception(e)
        login.clear()
        await event.reply(f"❌ خطأ: {e}\nابعت /qr تاني")


async def _qr_flow(event):
    """Log in by QR: no code needed. Scan from Telegram > Settings > Devices > Link Desktop Device,
    or open the link on a phone that's logged in."""
    c = TelegramClient(StringSession(), API_ID, API_HASH)
    await c.connect()
    qr = await c.qr_login()
    msg = None
    for _ in range(10):  # each QR lives ~30s; try for ~5 minutes
        path = os.path.join(DATA_DIR, "qr.png")
        segno.make(qr.url, error="m").save(path, scale=10, border=4)
        cap = ("📲 تسجيل دخول من غير كود:\n"
               "1. افتح الصورة دي على شاشة تانية (كمبيوتر أو موبايل تاني)\n"
               "2. من تليجرام على موبايلك: الإعدادات ← الأجهزة (Devices) ← "
               "ربط جهاز (Link Desktop Device)\n"
               "3. صوّر الكود\n\n"
               "⏳ الكود بيتغير كل 30 ثانية لوحده")
        if msg:
            await msg.delete()
        msg = await bot.send_file(OWNER_ID, path, caption=cap)
        os.remove(path)
        try:
            await qr.wait(timeout=30)
            break
        except asyncio.TimeoutError:
            await qr.recreate()
        except SessionPasswordNeededError:
            login.clear(); login.update(client=c, step="2fa")
            if msg: await msg.delete()
            return await event.reply("حسابك عليه باسورد (التحقق بخطوتين) — ابعته")
    else:
        if msg: await msg.delete()
        await c.disconnect()
        return await event.reply("⌛ الوقت خلص — ابعت /qr تاني")
    if msg: await msg.delete()
    login.update(client=c)
    await finish_login(event)


async def finish_login(event):
    global user
    c = login.pop("client"); login.pop("qr_task", None); login.clear()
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
