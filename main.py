import asyncio
import importlib.metadata
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import psutil
from telegram import InlineKeyboardButton as Button
from telegram import InlineKeyboardMarkup as Keyboard
from telegram import Update
from telegram.ext import (ApplicationBuilder, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

BASE = Path(__file__).resolve().parent


def load_env():
    env_file = BASE / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


load_env()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("deploy")


MAX_CRASHES = 5
CRASH_WINDOW = 600
MAX_LOG_SIZE = 5 * 1024 * 1024
INSTALL_TIMEOUT = 900
SECRET_ENV = ("BOT_TOKEN", "ADMIN_IDS")
TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")
REQ_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,-]+\])?"
    r"(\s*(==|>=|<=|~=|!=|>|<)\s*[A-Za-z0-9.*+!_-]+"
    r"(\s*,\s*(==|>=|<=|~=|!=|>|<)\s*[A-Za-z0-9.*+!_-]+)*)?$"
)


def parse_requirements(text):
    libs = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line == "-" or line.startswith("#"):
            continue
        parts = [line] if re.search(r"[<>=!~\[]", line) else re.split(r"[\s,]+", line)
        for part in filter(None, parts):
            if not REQ_RE.match(part):
                raise ValueError(part)
            libs.append(part)
    return libs


ENTRY_NAMES = ("main.py", "bot.py", "app.py", "run.py", "start.py")
MAX_UNZIPPED = 200 * 1024 * 1024
MAX_FILES = 2000
JUNK = ("__MACOSX", "__pycache__", "venv", ".venv", ".git", "libs")
SKIP_FILE = BASE / "skip_libs.txt"


def normalize(requirement):
    name = re.match(r"\s*([A-Za-z0-9._-]+)", requirement).group(1)
    return re.sub(r"[-_.]+", "-", name).lower()


def is_preinstalled(requirement):
    if not SKIP_FILE.exists():
        return False
    lines = SKIP_FILE.read_text(encoding="utf-8-sig").splitlines()
    name = normalize(requirement)
    if name not in {normalize(x) for x in lines if re.match(r"\s*[A-Za-z0-9]", x)}:
        return False
    try:
        importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return False
    return True


def read_requirements(path):
    if not path.exists():
        return []
    lines = []
    for line in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        line = line.split("#")[0].split(";")[0].strip()
        if line and not line.startswith("-"):
            lines.append(line)
    return parse_requirements("\n".join(lines))


def read_env_file(path):
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("\"'")
    return values


def find_entry(folder):
    for name in ENTRY_NAMES:
        if (folder / name).is_file():
            return name
    scripts = [p.name for p in folder.glob("*.py")]
    return scripts[0] if len(scripts) == 1 else None


def unpack_zip(archive, folder):
    temp = folder / "_unzip"
    with zipfile.ZipFile(archive) as z:
        items = z.infolist()
        if len(items) > MAX_FILES or sum(i.file_size for i in items) > MAX_UNZIPPED:
            raise ValueError("The zip is too large")
        z.extractall(temp)
    root = temp
    extras = {}
    while True:
        entries = [p for p in root.iterdir() if p.name not in JUNK]
        folders = [p for p in entries if p.is_dir()]
        if len(folders) != 1 or any(p.suffix == ".py" for p in entries):
            break
        for name in (".env", "requirements.txt"):
            if (root / name).is_file():
                extras[name] = root / name
        root = folders[0]
    for name, source in extras.items():
        if not (root / name).exists():
            shutil.copy(source, root / name)
    for item in root.iterdir():
        if item.name not in JUNK and item.name not in ("_unzip", "bot.log", archive.name):
            shutil.move(str(item), str(folder / item.name))
    shutil.rmtree(temp)
    archive.unlink()
    entry = find_entry(folder)
    if not entry:
        raise ValueError("No start file found. Name it main.py or bot.py")
    return entry


class BotManager:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir).resolve()
        self.bots_dir = self.data_dir / "bots"
        self.db_file = self.data_dir / "bots.json"
        self.bots_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.procs = {}
        self.crashes = {}
        self.failed = set()
        self.installing = set()
        self.closing = False
        self.bots = self._load()

    def _load(self):
        if not self.db_file.exists():
            return {}
        try:
            return json.loads(self.db_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            backup = self.db_file.with_suffix(f".broken-{int(time.time())}")
            self.db_file.replace(backup)
            log.error("Data file is corrupted, moved to %s", backup)
            return {}

    def _save(self):
        tmp = self.db_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.bots, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.db_file)

    def bot_dir(self, bot_id):
        return self.bots_dir / bot_id

    def installed(self, bot_id):
        req = self.bot_dir(bot_id) / "requirements.txt"
        needs = req.exists() and req.read_text(encoding="utf-8").strip()
        return self.bots[bot_id]["ready"] and (not needs or (self.bot_dir(bot_id) / "libs").is_dir())

    def entry_of(self, bot_id):
        return self.bots[bot_id].get("entry", "main.py")

    def add(self, name, owner):
        with self.lock:
            bot_id = secrets.token_hex(4)
            self.bot_dir(bot_id).mkdir(parents=True)
            self.bots[bot_id] = {"name": name, "owner": owner, "enabled": False,
                                 "ready": False, "pid": None, "created": None}
            self._save()
            return bot_id

    async def _run(self, cmd, log_file):
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=log_file, stderr=subprocess.STDOUT, env=self._child_env())
        try:
            code = await asyncio.wait_for(proc.wait(), INSTALL_TIMEOUT)
        finally:
            if proc.returncode is None:
                proc.kill()
        if code != 0:
            raise RuntimeError(f"Installation failed (code {code}), check the logs")

    async def install(self, bot_id, libs=None):
        if bot_id in self.installing:
            raise RuntimeError("Installation is already running")
        self.installing.add(bot_id)
        try:
            await asyncio.to_thread(self._kill, bot_id)
            folder = self.bot_dir(bot_id)
            req = folder / "requirements.txt"
            if libs is None:
                libs = read_requirements(req)
            code = (folder / self.entry_of(bot_id)).read_text(encoding="utf-8", errors="ignore")
            has_ptb = any(normalize(x) == "python-telegram-bot" for x in libs)
            if not has_ptb and re.search(r"^\s*(from|import)\s+telegram\b", code, re.M):
                libs = ["python-telegram-bot", *libs]
            libs = [x for x in libs if not is_preinstalled(x)]
            req.write_text("".join(f"{x}\n" for x in libs), encoding="utf-8")
            await asyncio.to_thread(shutil.rmtree, folder / "libs", True)
            with self.lock:
                self.bots[bot_id]["ready"] = False
                self._save()
            with open(folder / "bot.log", "ab") as out:
                if req.exists() and req.read_text(encoding="utf-8").strip():
                    await self._run([sys.executable, "-m", "pip", "install", "--upgrade",
                                     "--no-cache-dir", "--target", str(folder / "libs"),
                                     "-r", str(req)], out)
            with self.lock:
                self.bots[bot_id]["ready"] = True
                self._save()
        finally:
            self.installing.discard(bot_id)

    def _child_env(self):
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PIP_USER"] = "0"
        return env

    def _find_process(self, bot_id):
        info = self.bots.get(bot_id, {})
        if not info.get("pid"):
            return None
        try:
            proc = psutil.Process(info["pid"])
            if abs(proc.create_time() - info["created"]) < 1:
                return proc
        except (psutil.Error, TypeError):
            pass
        return None

    def _kill(self, bot_id):
        with self.lock:
            proc = self._find_process(bot_id)
            if proc:
                try:
                    family = proc.children(recursive=True) + [proc]
                except psutil.Error:
                    family = [proc]
                for p in family:
                    try:
                        p.terminate()
                    except psutil.Error:
                        pass
                _, alive = psutil.wait_procs(family, timeout=5)
                for p in alive:
                    try:
                        p.kill()
                    except psutil.Error:
                        pass
            popen = self.procs.pop(bot_id, None)
            if popen:
                try:
                    popen.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    popen.kill()
            if bot_id in self.bots:
                self.bots[bot_id].update(pid=None, created=None)
                self._save()

    def _spawn(self, bot_id):
        folder = self.bot_dir(bot_id)
        with open(folder / "bot.log", "ab") as out:
            popen = subprocess.Popen(
                [sys.executable, self.entry_of(bot_id)], cwd=folder,
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                env={**self._child_env(), **read_env_file(folder / ".env"),
                     "PYTHONPATH": str(folder / "libs")})
        self.procs[bot_id] = popen
        self.bots[bot_id].update(pid=popen.pid, created=psutil.Process(popen.pid).create_time())
        self._save()

    def start(self, bot_id):
        with self.lock:
            if self.closing or bot_id in self.installing:
                raise RuntimeError("The bot is busy, try again shortly")
            if not self.bots[bot_id]["ready"]:
                raise RuntimeError("Libraries are not installed yet")
            self._kill(bot_id)
            self.failed.discard(bot_id)
            self.crashes.pop(bot_id, None)
            self.bots[bot_id]["enabled"] = True
            self._spawn(bot_id)

    def stop(self, bot_id):
        with self.lock:
            self.bots[bot_id]["enabled"] = False
            self.failed.discard(bot_id)
            self._kill(bot_id)

    def delete(self, bot_id):
        with self.lock:
            if bot_id in self.installing:
                raise RuntimeError("Wait for the installation to finish first")
            self.stop(bot_id)
            shutil.rmtree(self.bot_dir(bot_id), ignore_errors=True)
            del self.bots[bot_id]
            self._save()

    def status(self, bot_id):
        if bot_id in self.installing:
            return "⏳ Installing"
        popen = self.procs.get(bot_id)
        if popen and popen.poll() is None:
            return "🟢 Running"
        if bot_id in self.failed:
            return "⚠️ Keeps crashing"
        if not self.bots[bot_id]["ready"]:
            return "📦 Needs install"
        return "🔁 Restarting" if self.bots[bot_id]["enabled"] else "🔴 Stopped"

    def logs(self, bot_id, chars=3000):
        path = self.bot_dir(bot_id) / "bot.log"
        if not path.exists():
            return ""
        with open(path, "rb") as f:
            f.seek(max(0, path.stat().st_size - chars * 4))
            text = f.read().decode("utf-8", errors="replace")
        return TOKEN_RE.sub("***TOKEN***", text)[-chars:]

    def start_all(self):
        need_install = []
        with self.lock:
            self.closing = False
            for bot_id, info in list(self.bots.items()):
                if not info["enabled"]:
                    self._kill(bot_id)
                elif not self.installed(bot_id):
                    need_install.append(bot_id)
                else:
                    try:
                        self.start(bot_id)
                        log.info("Started %s (%s)", info["name"], bot_id)
                    except Exception:
                        log.exception("Could not start %s", bot_id)
        return need_install

    def check(self):
        gave_up = []
        with self.lock:
            if self.closing:
                return gave_up
            for bot_id, info in list(self.bots.items()):
                path = self.bot_dir(bot_id) / "bot.log"
                if path.exists() and path.stat().st_size > MAX_LOG_SIZE:
                    os.truncate(path, 0)
                if not info["enabled"] or not info["ready"] \
                        or bot_id in self.installing or bot_id in self.failed:
                    continue
                popen = self.procs.get(bot_id)
                if popen and popen.poll() is None:
                    continue
                now = time.time()
                recent = [t for t in self.crashes.get(bot_id, []) if now - t < CRASH_WINDOW]
                recent.append(now)
                self.crashes[bot_id] = recent
                self._kill(bot_id)
                if len(recent) >= MAX_CRASHES:
                    self.failed.add(bot_id)
                    gave_up.append(bot_id)
                    continue
                try:
                    self._spawn(bot_id)
                except Exception:
                    log.exception("Failed to restart %s", bot_id)
        return gave_up

    def shutdown(self):
        with self.lock:
            self.closing = True
            for bot_id in list(self.bots):
                self._kill(bot_id)


ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
manager = BotManager(BASE / "data")
MAX_BOTS = int(os.getenv("MAX_BOTS") or 5)
HELP = ("📁 Send your bot as a .py file, or a .zip for several files. Each upload is a separate bot.\n"
        "📝 Then send the libraries or a requirements.txt file (or - if none).\n"
        "🤖 /bots to start, stop, view logs or delete.\n"
        "🔑 Each bot needs its own token.")


def allowed(user_id):
    return not ADMINS or user_id in ADMINS


def can_manage(user_id, bot_id):
    info = manager.bots.get(bot_id)
    return bool(info) and (user_id in ADMINS or info["owner"] == user_id)


def admin_only(handler):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if user and allowed(user.id):
            return await handler(update, context)
        if update.callback_query:
            await update.callback_query.answer("⛔ Not allowed", show_alert=True)
        elif update.effective_message and user:
            await update.effective_message.reply_text(f"⛔ This bot is private. Your ID is: {user.id}")
    return wrapper


def list_view(user_id):
    rows = [[Button(f"{manager.status(i)} | {b['name']} ({i[:4]})", callback_data=f"open:{i}")]
            for i, b in list(manager.bots.items()) if can_manage(user_id, i)]
    text = "🤖 Your bots:" if rows else "No bots yet. Send a .py or .zip file"
    rows.append([Button("🔄 Refresh", callback_data="list:")])
    return text, Keyboard(rows)


def bot_view(bot_id):
    text = f"🤖 {manager.bots[bot_id]['name']}\nID: {bot_id}\nStatus: {manager.status(bot_id)}"

    def b(label, action):
        return Button(label, callback_data=f"{action}:{bot_id}")

    return text, Keyboard([
        [b("▶️ Start", "start"), b("⏹ Stop", "stop"), b("🔁 Restart", "start")],
        [b("📜 Logs", "logs"), b("📦 Libraries", "libs"), b("🗑 Delete", "ask")],
        [b("🔄 Refresh", "open"), Button("⬅️ Back", callback_data="list:")],
    ])


@admin_only
async def start(update, context):
    await update.message.reply_text(HELP)


@admin_only
async def bots(update, context):
    text, keyboard = list_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=keyboard)


@admin_only
async def get_file(update, context):
    document = update.message.document
    if MAX_BOTS and len(manager.bots) >= MAX_BOTS:
        await update.message.reply_text(
            f"❌ Bot limit reached ({MAX_BOTS}). Delete a bot or increase MAX_BOTS")
        return
    name = Path(document.file_name or "bot.py").name[-40:]
    is_zip = name.lower().endswith(".zip")
    bot_id = manager.add(name, update.effective_user.id)
    folder = manager.bot_dir(bot_id)
    target = folder / ("_upload.zip" if is_zip else "main.py")
    try:
        file = await document.get_file()
        await file.download_to_drive(target)
        if is_zip:
            manager.bots[bot_id]["entry"] = await asyncio.to_thread(unpack_zip, target, folder)
        found = read_requirements(folder / "requirements.txt")
    except Exception as e:
        manager.delete(bot_id)
        await update.message.reply_text(f"❌ Could not use this file: {e}")
        return
    if is_zip and (folder / "requirements.txt").is_file():
        context.user_data.pop("awaiting_libs", None)
        manager.bots[bot_id]["enabled"] = True
        await update.message.reply_text(
            f"✅ Received {name}\nStart file: {manager.entry_of(bot_id)}\n"
            f"⏳ Found requirements.txt ({len(found)} libraries), installing...")
        context.application.create_task(deploy(context, update.effective_chat.id, bot_id))
        return
    context.user_data["awaiting_libs"] = bot_id
    context.user_data["merge"] = True
    await update.message.reply_text(
        f"✅ Received {name}\n📝 Send the required libraries, one per line, "
        "or upload a requirements.txt file.\nIf none, send -")


async def deploy(context, chat_id, bot_id, libs=None):
    name = manager.bots[bot_id]["name"]
    try:
        await manager.install(bot_id, libs)
        if not manager.bots[bot_id]["enabled"]:
            await context.bot.send_message(chat_id, f"✅ {name} is installed and stopped")
            return
        await asyncio.to_thread(manager.start, bot_id)
        await asyncio.sleep(3)
        popen = manager.procs.get(bot_id)
        if popen and popen.poll() is None:
            message = f"🚀 {name} is running"
        else:
            message = f"⚠️ {name} crashed after starting, check the logs"
    except Exception as e:
        log.exception("deploy %s", bot_id)
        message = f"❌ {name}: {e}"
    markup = bot_view(bot_id)[1] if bot_id in manager.bots else None
    await context.bot.send_message(chat_id, message, reply_markup=markup)


async def submit_libs(update, context, bot_id, libs):
    context.user_data.pop("awaiting_libs")
    if context.user_data.pop("merge", False):
        typed = {normalize(x) for x in libs}
        saved = read_requirements(manager.bot_dir(bot_id) / "requirements.txt")
        libs = [x for x in saved if normalize(x) not in typed] + libs
    manager.bots[bot_id]["enabled"] = True
    await update.message.reply_text("⏳ Installing libraries...")
    context.application.create_task(deploy(context, update.effective_chat.id, bot_id, libs))


@admin_only
async def get_libs(update, context):
    bot_id = context.user_data.get("awaiting_libs")
    if bot_id not in manager.bots:
        await update.message.reply_text("Send a .py or .zip file first, or use /bots")
        return
    try:
        libs = parse_requirements(update.message.text)
    except ValueError as bad:
        await update.message.reply_text(f"❌ Invalid library name: {bad}\nSend the list again")
        return
    await submit_libs(update, context, bot_id, libs)


@admin_only
async def get_libs_file(update, context):
    bot_id = context.user_data.get("awaiting_libs")
    if bot_id not in manager.bots:
        await update.message.reply_text("Send a .py or .zip file first, or use /bots")
        return
    upload = manager.bot_dir(bot_id) / "_requirements_upload.txt"
    try:
        file = await update.message.document.get_file()
        await file.download_to_drive(upload)
        libs = read_requirements(upload)
    except ValueError as bad:
        await update.message.reply_text(f"❌ Invalid line in file: {bad}\nSend it again")
        return
    except Exception as e:
        await update.message.reply_text(f"❌ Could not read the file: {e}")
        return
    finally:
        upload.unlink(missing_ok=True)
    await submit_libs(update, context, bot_id, libs)


@admin_only
async def buttons(update, context):
    query = update.callback_query
    action, _, bot_id = query.data.partition(":")
    await query.answer()
    chat_id = update.effective_chat.id

    async def show(view):
        try:
            await query.edit_message_text(view[0], reply_markup=view[1])
        except Exception as e:
            if "not modified" not in str(e).lower():
                raise

    if action == "list":
        return await show(list_view(update.effective_user.id))
    if not can_manage(update.effective_user.id, bot_id):
        return await show(list_view(update.effective_user.id))
    try:
        if action == "start":
            if manager.bots[bot_id]["ready"]:
                await asyncio.to_thread(manager.start, bot_id)
                await asyncio.sleep(2)
            elif bot_id not in manager.installing:
                manager.bots[bot_id]["enabled"] = True
                context.application.create_task(deploy(context, chat_id, bot_id))
                await context.bot.send_message(chat_id, "⏳ Installing libraries...")
        elif action == "stop":
            await asyncio.to_thread(manager.stop, bot_id)
        elif action == "logs":
            text = manager.logs(bot_id).strip() or "The log is empty"
            return await context.bot.send_message(chat_id, text)
        elif action == "libs":
            context.user_data["awaiting_libs"] = bot_id
            context.user_data["merge"] = False
            return await context.bot.send_message(
                chat_id, "📝 Send the full library list or a requirements.txt file (or - if none)")
        elif action == "ask":
            return await show(("Are you sure you want to delete this bot?", Keyboard([[
                Button("✅ Yes, delete", callback_data=f"delete:{bot_id}"),
                Button("❌ No", callback_data=f"open:{bot_id}")]])))
        elif action == "delete":
            await asyncio.to_thread(manager.delete, bot_id)
            return await show(list_view(update.effective_user.id))
    except Exception as e:
        return await context.bot.send_message(chat_id, f"❌ {e}")
    await show(bot_view(bot_id))


async def monitor(app):
    while True:
        await asyncio.sleep(5)
        try:
            for bot_id in await asyncio.to_thread(manager.check):
                info = manager.bots.get(bot_id)
                if info:
                    await app.bot.send_message(
                        info["owner"], f"⚠️ {info['name']} crashed several times, auto-restart stopped",
                        reply_markup=bot_view(bot_id)[1])
        except Exception:
            log.exception("monitor")


class Ctx:
    def __init__(self, bot):
        self.bot = bot


tasks = set()


def background(coro):
    task = asyncio.create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def on_startup(app):
    for bot_id in await asyncio.to_thread(manager.start_all):
        background(deploy(Ctx(app.bot), manager.bots[bot_id]["owner"], bot_id))
    background(monitor(app))


async def on_stop(app):
    for task in list(tasks):
        task.cancel()
    await asyncio.to_thread(manager.shutdown)


def main():
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("BOT_TOKEN is missing. Add it to Environment variables or to the .env file")
    if not ADMINS:
        log.warning("ADMIN_IDS is empty: the bot is PUBLIC, anyone can upload and run code")
    app = (ApplicationBuilder().token(token)
           .post_init(on_startup).post_stop(on_stop).build())
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler(["start", "help"], start, filters=private))
    app.add_handler(CommandHandler("bots", bots, filters=private))
    app.add_handler(MessageHandler(private & (filters.Document.FileExtension("py")
                                             | filters.Document.FileExtension("zip")), get_file))
    app.add_handler(MessageHandler(private & filters.Document.FileExtension("txt"), get_libs_file))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, get_libs))
    app.add_handler(CallbackQueryHandler(buttons))
    try:
        app.run_polling()
    finally:
        manager.shutdown()


if __name__ == "__main__":
    main()
