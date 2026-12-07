import asyncio
import logging
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path

import yt_dlp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("bot")

# ----------------------------- SOZLAMALAR -----------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN")
MAX_SIZE = 49 * 1024 * 1024  # Telegram bot uchun fayl limiti ~50 MB
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", "3"))
URL_RE = re.compile(r"https?://[^\s<>\"']+")
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
AUDIO_EXTS = {".mp3", ".m4a", ".opus", ".ogg", ".aac", ".wav"}
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Video sifat zinapoyasi: katta bo'lsa keyingisiga o'tadi
VIDEO_FORMATS = [
    "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/bv*[height<=720]+ba/b[height<=720]/b",
    "bv*[height<=480]+ba/b[height<=480]/b",
    "bv*[height<=360]+ba/b[height<=360]/worst",
]

DL_SEM = asyncio.Semaphore(MAX_PARALLEL)

# Ixtiyoriy: YouTube/Instagram "login talab qiladi" desa, cookies kerak bo'ladi.
# Railway Variables ichiga COOKIES_TXT nomi bilan cookies.txt matnini qo'ying.
COOKIES_PATH = None
if os.environ.get("COOKIES_TXT"):
    COOKIES_PATH = Path(tempfile.gettempdir()) / "cookies_src.txt"
    COOKIES_PATH.write_text(os.environ["COOKIES_TXT"], encoding="utf-8")


class TooBig(Exception):
    pass


class NoFile(Exception):
    pass


# ----------------------------- YORDAMCHI -----------------------------
def fmt_duration(sec) -> str:
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return "?:??"
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def base_opts(outdir: str) -> dict:
    opts = {
        "outtmpl": os.path.join(outdir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        "restrictfilenames": True,
        "merge_output_format": "mp4",
        "geo_bypass": True,
        "http_headers": {"User-Agent": UA},
    }
    if COOKIES_PATH and COOKIES_PATH.exists():
        dst = os.path.join(outdir, "cookies.txt")
        shutil.copy(COOKIES_PATH, dst)
        opts["cookiefile"] = dst
    return opts


def find_file(outdir: str, exts: set):
    best = None
    for p in Path(outdir).iterdir():
        if p.is_file() and p.suffix.lower() in exts:
            if best is None or p.stat().st_size > best.stat().st_size:
                best = p
    return best


def clear_media(outdir: str):
    for p in Path(outdir).iterdir():
        if p.is_file() and p.name != "cookies.txt":
            try:
                p.unlink()
            except OSError:
                pass


def first_entry(info):
    if info and info.get("entries"):
        for e in info["entries"]:
            if e:
                return e
        return None
    return info


# ----------------------------- YUKLASH (sync) -----------------------------
def download_video(url: str, outdir: str):
    last_err = None
    too_big = False
    for fmt in VIDEO_FORMATS:
        opts = base_opts(outdir)
        opts["format"] = fmt
        opts["max_filesize"] = MAX_SIZE
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = first_entry(ydl.extract_info(url, download=True))
        except yt_dlp.utils.DownloadError as e:
            last_err = e
            clear_media(outdir)
            continue
        if not info:
            clear_media(outdir)
            continue
        f = find_file(outdir, VIDEO_EXTS)
        if f and f.stat().st_size <= MAX_SIZE:
            return f, info
        if f:
            too_big = True
        else:
            too_big = True if info else too_big
        clear_media(outdir)
    if too_big:
        raise TooBig()
    if last_err:
        raise last_err
    raise NoFile()


def download_audio(url: str, outdir: str):
    opts = base_opts(outdir)
    opts.update(
        {
            "format": "bestaudio/best",
            "max_filesize": MAX_SIZE * 2,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = first_entry(ydl.extract_info(url, download=True))
    f = find_file(outdir, AUDIO_EXTS)
    if not f:
        raise NoFile()
    if f.stat().st_size > MAX_SIZE:
        raise TooBig()
    return f, info or {}


def search_songs(query: str, limit: int = 10):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "socket_timeout": 30,
        "http_headers": {"User-Agent": UA},
    }
    if COOKIES_PATH and COOKIES_PATH.exists():
        opts["cookiefile"] = str(COOKIES_PATH)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch20:{query} official audio", download=False)
    entries = [e for e in (info or {}).get("entries", []) if e and e.get("id")]
    # Qo'shiq uzunligiga mos (1-10 daqiqa) natijalarni oldinga chiqaramiz
    good = [e for e in entries if 60 <= (e.get("duration") or 0) <= 600]
    rest = [e for e in entries if e not in good]
    return (good + rest)[:limit]


# ----------------------------- XATO MATNLARI -----------------------------
def friendly_error(e: Exception) -> str:
    if isinstance(e, TooBig):
        return "⚠️ Fayl juda katta (Telegram botlar uchun limit ~50 MB). Qisqaroq video yuboring."
    s = str(e).lower()
    if any(k in s for k in ("private", "login", "sign in", "cookies", "log in", "authentication")):
        return "🔒 Bu video yopiq yoki kirish (login) talab qiladi. Ochiq havola yuboring."
    if "unsupported url" in s:
        return "❓ Bu havola qo'llab-quvvatlanmaydi. Video havolasini to'g'ridan-to'g'ri yuboring."
    if any(k in s for k in ("not available", "unavailable", "removed", "deleted", "does not exist", "404")):
        return "🚫 Video topilmadi yoki o'chirib tashlangan."
    if "age" in s and "restrict" in s:
        return "🔞 Bu video yosh cheklovi tufayli yuklanmaydi."
    if "ffmpeg" in s or "ffprobe" in s:
        return "⚙️ Serverda ffmpeg topilmadi. Administratorga xabar bering."
    return "❌ Yuklab bo'lmadi. Birozdan keyin qayta urinib ko'ring."


# ----------------------------- TOKEN SAQLASH -----------------------------
def remember(context: ContextTypes.DEFAULT_TYPE, url: str) -> str:
    store = context.bot_data.setdefault("urls", {})
    token = uuid.uuid4().hex[:10]
    store[token] = url
    while len(store) > 1000:
        store.pop(next(iter(store)))
    return token


# ----------------------------- HANDLERLAR -----------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Salom! Men video va musiqa yuklovchi botman.\n\n"
        "📥 Video: YouTube, Instagram, TikTok, Facebook, Twitter/X, Pinterest va boshqa "
        "tarmoqlardan havolani yuboring.\n"
        "🎵 Qo'shiq: qo'shiq nomini yoki xonanda ismini yozing — men topib beraman.\n"
        "🎧 Videodan musiqa: video ostidagi «Musiqasini yuklash» tugmasini bosing."
    )


async def process_link(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str):
    msg = update.message
    status = await msg.reply_text("⏳ Yuklanmoqda, biroz kuting...")
    tmp = tempfile.mkdtemp(prefix="dl_")
    try:
        async with DL_SEM:
            await msg.chat.send_action(ChatAction.UPLOAD_VIDEO)
            file, info = await asyncio.to_thread(download_video, url, tmp)
        token = remember(context, url)
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🎵 Musiqasini yuklash", callback_data=f"a:{token}")]]
        )
        title = (info.get("title") or "").strip()
        with open(file, "rb") as f:
            await msg.reply_video(
                video=f,
                caption=title[:900],
                supports_streaming=True,
                reply_markup=kb,
                read_timeout=300,
                write_timeout=300,
                connect_timeout=30,
                pool_timeout=30,
            )
    except Exception as e:
        log.exception("Video xatosi: %s", url)
        await msg.reply_text(friendly_error(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            await status.delete()
        except Exception:
            pass


async def process_search(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str):
    msg = update.message
    status = await msg.reply_text("🔎 Qidirilmoqda...")
    try:
        async with DL_SEM:
            results = await asyncio.to_thread(search_songs, query)
        if not results:
            await msg.reply_text("😕 Hech narsa topilmadi. Boshqacha yozib ko'ring.")
            return
        lines = []
        buttons = []
        for i, e in enumerate(results, 1):
            title = (e.get("title") or "Nomsiz")[:60]
            lines.append(f"{i}. {title} — {fmt_duration(e.get('duration'))}")
            buttons.append(InlineKeyboardButton(str(i), callback_data=f"y:{e['id']}"))
        rows = [buttons[i : i + 5] for i in range(0, len(buttons), 5)]
        await msg.reply_text(
            "🎶 Natijalar:\n\n" + "\n".join(lines) + "\n\nYuklash uchun raqamni bosing 👇",
            reply_markup=InlineKeyboardMarkup(rows),
        )
    except Exception:
        log.exception("Qidiruv xatosi: %s", query)
        await msg.reply_text("❌ Qidiruvda xatolik. Birozdan keyin qayta urinib ko'ring.")
    finally:
        try:
            await status.delete()
        except Exception:
            pass


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    m = URL_RE.search(text)
    if m:
        await process_link(update, context, m.group(0).rstrip(".,)"))
    else:
        await process_search(update, context, text[:100])


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        kind, val = q.data.split(":", 1)
    except ValueError:
        return
    if kind == "y":
        url = f"https://www.youtube.com/watch?v={val}"
    else:
        url = context.bot_data.get("urls", {}).get(val)
    if not url:
        await q.message.reply_text("⌛ Tugma eskirgan. Havolani qaytadan yuboring.")
        return

    status = await q.message.reply_text("⏳ Musiqa tayyorlanmoqda...")
    tmp = tempfile.mkdtemp(prefix="au_")
    try:
        async with DL_SEM:
            await q.message.chat.send_action(ChatAction.UPLOAD_VOICE)
            file, info = await asyncio.to_thread(download_audio, url, tmp)
        with open(file, "rb") as f:
            await q.message.reply_audio(
                audio=f,
                title=(info.get("track") or info.get("title") or "Musiqa")[:100],
                performer=(info.get("artist") or info.get("uploader") or "")[:100] or None,
                duration=int(info["duration"]) if info.get("duration") else None,
                read_timeout=300,
                write_timeout=300,
                connect_timeout=30,
                pool_timeout=30,
            )
    except Exception as e:
        log.exception("Audio xatosi: %s", url)
        await q.message.reply_text(friendly_error(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            await status.delete()
        except Exception:
            pass


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Kutilmagan xatolik", exc_info=context.error)


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN o'zgaruvchisi topilmadi!")
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    log.info("Bot ishga tushdi")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
