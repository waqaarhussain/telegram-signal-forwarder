"""Windows tray app: authorized user session -> configured private Telegram destination."""
import asyncio
import base64
import concurrent.futures
import ctypes
import datetime as dt
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import sys
import threading
import tkinter as tk
from tkinter import ttk, simpledialog, messagebox

from telethon import TelegramClient, events, utils, errors, functions, types
from relay import RelayDB, is_entry, is_breakeven

VERSION = "1.0.0"
DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "TelegramSignalForwarder"
DATA.mkdir(parents=True, exist_ok=True)
CONFIG = DATA / "settings.json"
LOG = logging.getLogger("relay")
LOG.setLevel(logging.INFO)
handler = RotatingFileHandler(DATA / "forwarder.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
LOG.addHandler(handler)
logging.getLogger("telethon").setLevel(logging.CRITICAL)


def protect(secret, decrypt=False):
    """Windows DPAPI: API hash stays encrypted for this Windows user."""
    if not secret:
        return ""
    if sys.platform != "win32":
        raise RuntimeError("Credential storage is Windows-only.")
    class Blob(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]
    data = base64.b64decode(secret) if decrypt else secret.encode("utf-8")
    raw = ctypes.create_string_buffer(data)
    inp = Blob(len(data), ctypes.cast(raw, ctypes.POINTER(ctypes.c_ubyte)))
    out = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        ok = crypt.CryptUnprotectData(ctypes.byref(inp), None, None, None, None, 1, ctypes.byref(out))
    else:
        ok = crypt.CryptProtectData(ctypes.byref(inp), None, None, None, None, 1, ctypes.byref(out))
    if not ok:
        raise OSError("Windows could not protect or decrypt local credentials.")
    try:
        result = ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel.LocalFree(out.pbData)
    return result.decode("utf-8") if decrypt else base64.b64encode(result).decode("ascii")


def load_settings():
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG)


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


class Worker:
    def __init__(self, ui_queue):
        self.ui = ui_queue
        self.loop = None
        self.client = None
        self.enabled = False
        self.sources = {}
        self.destination = None
        self.dest_id = None
        self.max_age = 300
        self.ready = threading.Event()
        threading.Thread(target=self._run, daemon=True, name="Telegram relay").start()

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.lock = asyncio.Lock()
        self.reconcile_lock = asyncio.Lock()
        self.db = RelayDB(DATA / "relay.sqlite")
        if self.db.ambiguous_count():
            self.log("An earlier delivery is pending. It will be retried using the same Telegram deduplication ID.")
        self.ready.set()
        self.loop.create_task(self.watchdog())
        self.loop.run_forever()

    def submit(self, coroutine):
        if not self.ready.wait(2):
            coroutine.close()
            self.ui.put(("error", "Relay worker did not start."))
            return
        f = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        def done(future):
            try:
                future.result()
            except Exception as exc:
                self.log("Operation failed: " + type(exc).__name__)
                self.ui.put(("error", self.friendly(exc)))
        f.add_done_callback(done)

    def friendly(self, exc):
        # Avoid printing arbitrary exception payloads containing secrets.
        names = {
            "ApiIdInvalidError": "Telegram rejected the API ID/hash. Check them at my.telegram.org.",
            "PhoneNumberInvalidError": "Enter the phone number in international format.",
            "PhoneCodeInvalidError": "Incorrect login code. Connect again to retry.",
            "PhoneCodeExpiredError": "The login code expired. Connect again.",
            "PasswordHashInvalidError": "Incorrect Telegram two-step verification password.",
            "FloodWaitError": "Telegram is rate-limiting requests. Wait before trying again.",
            "SessionRevokedError": "Telegram revoked this session. Log in again.",
            "ChatWriteForbiddenError": "Your account cannot post to that destination.",
            "ChannelPrivateError": "A selected channel is no longer accessible.",
            "ChatForwardsRestrictedError": "Source has protected forwarding. No message was relayed.",
            "TimeoutError": "Telegram connection attempt timed out. Check network and retry.",
        }
        if isinstance(exc, ValueError):
            return str(exc)  # only our explicitly composed validation errors
        return names.get(type(exc).__name__, "Telegram operation failed: " + type(exc).__name__)

    def log(self, text):
        LOG.info(text)
        self.ui.put(("log", text))

    def status(self, text):
        self.ui.put(("status", text))

    async def prompt(self, title, hint, secret=False):
        response = concurrent.futures.Future()
        self.ui.put(("prompt", (title, hint, secret, response)))
        result = await asyncio.wrap_future(response)
        if not result:
            raise ValueError("Login cancelled.")
        return result.strip()

    async def connect(self, api_id, api_hash, phone):
        if self.enabled:
            raise ValueError("Pause forwarding before changing the Telegram connection.")
        self.status("Connecting to Telegram…")
        self.ui.put(("connecting", True))
        try:
            if self.client:
                await self.client.disconnect()
            self.client = TelegramClient(str(DATA / "telegram"), api_id, api_hash,
                                         sequential_updates=True, auto_reconnect=True,
                                         connection_retries=5, retry_delay=2,
                                         request_retries=2, timeout=15,
                                         flood_sleep_threshold=10, catch_up=False)
            await asyncio.wait_for(self.client.connect(), timeout=45)
            if not await self.client.is_user_authorized():
                if not phone:
                    phone = await self.prompt("Telegram sign-in", "Phone number with country code")
                sent = await self.client.send_code_request(phone)
                code = await self.prompt("Telegram sign-in", "Enter the login code sent by Telegram")
                try:
                    await self.client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
                except errors.SessionPasswordNeededError:
                    password = await self.prompt("Two-step verification", "Telegram password", True)
                    await self.client.sign_in(password=password)
            if not await self.client.is_user_authorized():
                raise ValueError("Telegram login is not authorized.")
            self.client.add_event_handler(self.on_message, events.NewMessage())
            self.status("Connected. Select channels and start forwarding.")
            self.log("Telegram user session connected.")
            self.ui.put(("credentials", (api_id, api_hash, phone)))
            await self.refresh()
        except Exception:
            if self.client:
                await self.client.disconnect()
            self.client = None
            self.status("Not connected")
            raise
        finally:
            self.ui.put(("connecting", False))

    async def refresh(self):
        if not self.client or not self.client.is_connected():
            raise ValueError("Connect to Telegram first.")
        dialogs = []
        async for dialog in self.client.iter_dialogs():
            if not (dialog.is_channel or dialog.is_group):
                continue
            entity = dialog.entity
            protected = bool(getattr(entity, "noforwards", False))
            rights = getattr(entity, "admin_rights", None)
            broadcast = bool(getattr(entity, "broadcast", False))
            can_post = not broadcast or bool(getattr(entity, "creator", False) or getattr(rights, "post_messages", False))
            dialogs.append(dict(id=int(dialog.id), title=dialog.name or "Untitled",
                                protected=protected, can_post=can_post))
        dialogs.sort(key=lambda d: (d["title"].casefold(), d["id"]))
        self.ui.put(("dialogs", dialogs))
        self.log(f"Found {len(dialogs)} subscribed channels/groups.")

    async def start(self, source_ids, dest_id, max_age):
        if self.enabled:
            raise ValueError("Already forwarding. Pause before changing the selection.")
        if not self.client or not self.client.is_connected():
            raise ValueError("Connect to Telegram first.")
        if not source_ids or dest_id in source_ids:
            raise ValueError("Select at least one source and a different destination.")
        new_sources = {}
        destination = await self.client.get_input_entity(dest_id)
        dest_entity = await self.client.get_entity(destination)
        if getattr(dest_entity, "broadcast", False):
            rights = getattr(dest_entity, "admin_rights", None)
            if not (getattr(dest_entity, "creator", False) or getattr(rights, "post_messages", False)):
                raise ValueError("You cannot post in the selected destination channel.")
        for source in source_ids:
            peer = await self.client.get_input_entity(source)
            entity = await self.client.get_entity(peer)
            if getattr(entity, "noforwards", False):
                raise ValueError("A selected source has protected forwarding. Deselect it; the app does not bypass protection.")
            new_sources[source] = peer
            if self.db.cursor(source, dest_id) is None:
                latest = await self.client.get_messages(peer, limit=1)
                self.db.advance(source, dest_id, latest[0].id if latest else 0)
        self.sources = new_sources
        self.destination = destination
        self.dest_id = dest_id
        self.max_age = max_age
        self.enabled = True
        self.ui.put(("running", True))
        self.status(f"Forwarding live · {len(new_sources)} source(s)")
        self.log("Forwarding started. First-time sources begin at their newest message.")
        # Reconcile a persisted cursor after a restart. New sources were seeded above.
        await self.reconcile()

    async def pause(self):
        self.enabled = False
        self.ui.put(("running", False))
        self.status("Paused")
        self.log("Forwarding paused.")

    async def on_message(self, event):
        if self.enabled and event.chat_id in self.sources:
            try:
                await self.process_message(event.chat_id, event.message)
            except Exception as exc:
                self.log("Live message handler error: " + type(exc).__name__)

    def reply_target(self, message, source):
        reply = getattr(message, "reply_to", None)
        if not reply:
            return None
        peer = getattr(reply, "reply_to_peer_id", None)
        if peer is not None and utils.get_peer_id(peer) != source:
            return -1
        return getattr(reply, "reply_to_msg_id", None) or -1

    async def recover_delivery(self, source, message, kind, target):
        # A random-ID duplicate response may omit the destination message ID.
        # Resolve the already-delivered message rather than generating a second ID.
        async for candidate in self.client.iter_messages(self.destination, limit=200):
            if kind == "entry":
                header = getattr(candidate, "fwd_from", None)
                peer = getattr(header, "from_id", None)
                if peer is not None and utils.get_peer_id(peer) == source and getattr(header, "channel_post", None) == message.id:
                    return candidate
            else:
                if (getattr(candidate, "reply_to_msg_id", None) == target and
                    (candidate.message or "") == (message.message or "") and candidate.date >= message.date):
                    return candidate
        return None

    async def process_message(self, source, message):
        """Return False when delivery must be retried; do not advance catch-up cursor."""
        async with self.lock:
            if not self.enabled or source not in self.sources:
                return True
            dest_id = self.dest_id
            if getattr(message, "noforwards", False) or getattr(message, "media", None):
                return True
            text = getattr(message, "message", None) or ""
            if not text:
                return True
            reply_id = self.reply_target(message, source)
            if reply_id is None:
                if not is_entry(text):
                    return True
                kind = "entry"
                target = None
            else:
                if reply_id <= 0 or not is_breakeven(text):
                    return True
                kind = "breakeven"
                target = self.db.original(source, reply_id, dest_id)
                if not target:
                    # An earlier message may still be awaiting confirmed delivery.
                    return self.db.status(source, reply_id, dest_id) != "pending"

            status = self.db.status(source, message.id, dest_id)
            if status not in (None, "pending"):
                return True
            age = (utcnow() - message.date.astimezone(dt.timezone.utc)).total_seconds()
            if status is None:
                self.db.reserve(source, message.id, dest_id, kind)
            if kind == "entry" and self.max_age > 0 and age > self.max_age:
                if status == "pending":
                    try:
                        forwarded = await asyncio.wait_for(self.recover_delivery(source, message, kind, target), 30)
                    except (Exception, asyncio.TimeoutError):
                        return False
                    if forwarded:
                        self.db.finish(source, message.id, dest_id, "sent", int(forwarded.id))
                        self.log(f"Recovered confirmed delivery {source}/{message.id}.")
                        return True
                self.db.finish(source, message.id, dest_id, "stale")
                self.log(f"Skipped stale entry {source}/{message.id} ({int(age)} seconds old).")
                return True

            random_id = self.db.random_id(source, message.id, dest_id)
            try:
                if kind == "entry":
                    # Native forward honors Telegram's content-protection setting.
                    request = functions.messages.ForwardMessagesRequest(
                        from_peer=self.sources[source], id=[message.id],
                        to_peer=self.destination, random_id=[random_id])
                else:
                    # Ordinary group/channel forwards can't supply an ordinary reply-to.
                    # Recreate the permitted BE instruction as an exact destination reply.
                    entity = await asyncio.wait_for(self.client.get_entity(self.sources[source]), 30)
                    if getattr(entity, "noforwards", False):
                        self.db.finish(source, message.id, dest_id, "protected")
                        self.log("Breakeven relay blocked: source forwarding is protected.")
                        return True
                    request = functions.messages.SendMessageRequest(
                        peer=self.destination, message=text, no_webpage=True,
                        reply_to=types.InputReplyToMessage(reply_to_msg_id=target),
                        random_id=random_id)
                result = await asyncio.wait_for(self.client(request), 45)
                # This pinned Telethon method maps server-generated IDs using random_id.
                if isinstance(result, types.UpdateShortSentMessage):
                    forwarded = await self.client.get_messages(self.destination, ids=result.id)
                else:
                    forwarded = self.client._get_response_message(request, result, self.destination)
                    if isinstance(forwarded, list):
                        forwarded = forwarded[0] if forwarded else None
                if not forwarded or not forwarded.id:
                    forwarded = await asyncio.wait_for(self.recover_delivery(source, message, kind, target), 30)
                if not forwarded or not forwarded.id:
                    self.log(f"Delivery awaiting confirmation {source}/{message.id}; retrying same deduplication ID.")
                    return False
                self.db.finish(source, message.id, dest_id, "sent", int(forwarded.id))
                self.log(f"{kind.upper()} forwarded {source}/{message.id} → {dest_id}/{forwarded.id}")
                if kind == "breakeven" and getattr(forwarded, "reply_to_msg_id", None) != target:
                    self.log("WARNING: destination did not preserve reply metadata. EA may ignore this command.")
                return True
            except errors.RandomIdDuplicateError:
                try:
                    forwarded = await asyncio.wait_for(self.recover_delivery(source, message, kind, target), 30)
                except Exception:
                    return False
                if forwarded:
                    self.db.finish(source, message.id, dest_id, "sent", int(forwarded.id))
                    self.log(f"Recovered already-delivered message {source}/{message.id}.")
                else:
                    self.db.finish(source, message.id, dest_id, "uncertain")
                    self.log(f"Telegram reports prior delivery {source}/{message.id}, but its ID is unknown. Not duplicating.")
                return True
            except (errors.ChatForwardsRestrictedError, errors.ChatWriteForbiddenError,
                    errors.ChannelPrivateError, errors.MessageIdInvalidError) as exc:
                self.db.finish(source, message.id, dest_id, "blocked")
                self.log(f"Telegram blocked {source}/{message.id}: {type(exc).__name__}.")
                return True
            except errors.FloodWaitError as exc:
                self.log(f"Telegram limits delivery; waiting {exc.seconds} seconds before retry.")
                await asyncio.sleep(max(1, exc.seconds))
                return False
            except Exception as exc:
                self.log(f"Delivery interrupted {source}/{message.id}: {type(exc).__name__}. Will retry same ID.")
                return False

    async def reconcile(self):
        if not self.enabled or not self.client or not self.client.is_connected():
            return
        if self.reconcile_lock.locked():
            return
        async with self.reconcile_lock:
            for source, peer in list(self.sources.items()):
                if not self.enabled:
                    return
                dest = self.dest_id
                cursor = self.db.cursor(source, dest)
                if cursor is None:
                    continue
                try:
                    async for message in self.client.iter_messages(peer, min_id=cursor, reverse=True, limit=200):
                        if not self.enabled or dest != self.dest_id or source not in self.sources:
                            return
                        if not await self.process_message(source, message):
                            break   # retry the same message from the durable cursor
                        self.db.advance(source, dest, message.id)
                except errors.FloodWaitError as exc:
                    self.log(f"Telegram rate limit: retry in {exc.seconds} seconds.")
                    await asyncio.sleep(max(1, exc.seconds))
                except Exception as exc:
                    self.log("Missed-message check will retry: " + type(exc).__name__)

    async def watchdog(self):
        backoff = 2
        while True:
            try:
                if self.enabled and self.client:
                    if not self.client.is_connected():
                        self.status("Reconnecting…")
                        self.log("Connection lost. Automatically reconnecting.")
                        try:
                            await asyncio.wait_for(self.client.connect(), timeout=45)
                            if not await self.client.is_user_authorized():
                                self.status("Session expired. Pause and sign in again.")
                                self.log("Telegram authorization was revoked; interactive login is required.")
                                self.enabled = False
                                self.ui.put(("running", False))
                            else:
                                self.status(f"Forwarding live · {len(self.sources)} source(s)")
                                self.log("Reconnected. Checking for missed messages.")
                                backoff = 2
                        except Exception as exc:
                            self.log("Reconnect will retry: " + type(exc).__name__)
                            await asyncio.sleep(backoff)
                            backoff = min(backoff * 2, 30)
                            continue
                    if self.enabled:
                        await self.reconcile()
                await asyncio.sleep(15)
            except Exception as exc:
                self.log("Background check recovered: " + type(exc).__name__)
                await asyncio.sleep(5)

    async def shutdown(self):
        self.enabled = False
        if self.client:
            await self.client.disconnect()
        self.db.close()


class App:
    def __init__(self, root):
        self.root = root
        self.settings = load_settings()
        self.events = queue.Queue()
        self.worker = Worker(self.events)
        self.dialogs = []
        self.destinations = []
        self.tray = None
        self.running = False
        self.connected = False
        self.closing = False
        self.auto_connect_pending = False

        root.title(f"Telegram Signal Forwarder  v{VERSION}")
        root.geometry("760x700")
        root.minsize(660, 590)
        root.configure(bg="#f1f4f8")
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f1f4f8")
        style.configure("TLabel", background="#f1f4f8", foreground="#26364a", font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI", 19, "bold"), foreground="#162339")
        style.configure("Status.TLabel", font=("Segoe UI", 10, "bold"), foreground="#087b64")
        style.configure("TButton", font=("Segoe UI", 10), padding=7)
        style.configure("TCheckbutton", background="#f1f4f8", font=("Segoe UI", 10))

        self.api_id = tk.StringVar(value=str(self.settings.get("api_id", "")))
        try:
            stored_hash = protect(self.settings.get("api_hash_dpapi", ""), True)
        except Exception:
            stored_hash = ""
        self.api_hash = tk.StringVar(value=stored_hash)
        self.phone = tk.StringVar(value=self.settings.get("phone", ""))
        self.status = tk.StringVar(value="Not connected")
        self.dest = tk.StringVar()
        self.max_age = tk.StringVar(value=str(self.settings.get("max_age_minutes", 5)))
        self.resume = tk.BooleanVar(value=self.settings.get("resume", True))
        self.autostart = tk.BooleanVar(value=self.settings.get("autostart", False))

        frame = ttk.Frame(root, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Telegram Signal Forwarder", style="Title.TLabel").pack(anchor="w")
        ttk.Label(frame, textvariable=self.status, style="Status.TLabel").pack(anchor="w", pady=(3, 12))
        connect = ttk.Frame(frame)
        connect.pack(fill="x")
        connect.columnconfigure(1, weight=1)
        for row, (label, var, show) in enumerate((
            ("API ID", self.api_id, ""), ("API hash", self.api_hash, "•"), ("Phone (+44…)", self.phone, ""))):
            ttk.Label(connect, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
            ttk.Entry(connect, textvariable=var, show=show).grid(row=row, column=1, sticky="ew", pady=3)
        self.connect_btn = ttk.Button(connect, text="Connect / Sign in", command=self.connect)
        self.connect_btn.grid(row=0, column=2, rowspan=2, padx=(10, 0))
        self.refresh_btn = ttk.Button(connect, text="Refresh channels", command=lambda:self.worker.submit(self.worker.refresh()), state="disabled")
        self.refresh_btn.grid(row=2, column=2, padx=(10, 0))
        ttk.Label(frame, text="Get API credentials at my.telegram.org • All credentials stay on this Windows account.").pack(anchor="w", pady=(5, 12))

        ttk.Label(frame, text="Source channels (Ctrl-click for multiple)").pack(anchor="w")
        listframe = ttk.Frame(frame)
        listframe.pack(fill="both", expand=True, pady=(5, 8))
        self.sources = tk.Listbox(listframe, selectmode="extended", exportselection=False, font=("Segoe UI", 10),
                                  bg="white", fg="#26364a", selectbackground="#2463a6", height=8, relief="flat")
        scroll = ttk.Scrollbar(listframe, orient="vertical", command=self.sources.yview)
        self.sources.configure(yscrollcommand=scroll.set)
        self.sources.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        ttk.Label(frame, text="Your destination channel/group (the existing EA reader)").pack(anchor="w")
        self.dest_combo = ttk.Combobox(frame, textvariable=self.dest, state="readonly")
        self.dest_combo.pack(fill="x", pady=(4, 8))
        opts = ttk.Frame(frame)
        opts.pack(fill="x")
        ttk.Label(opts, text="Missed entry max age (minutes; 0 = unlimited)").pack(side="left")
        ttk.Entry(opts, textvariable=self.max_age, width=6).pack(side="left", padx=6)
        ttk.Checkbutton(frame, text="Reconnect and resume configured forwarding when the app opens",
                        variable=self.resume, command=self.save_options).pack(anchor="w")
        ttk.Checkbutton(frame, text="Start automatically when I sign in to Windows", variable=self.autostart,
                        command=self.toggle_autostart).pack(anchor="w", pady=(2, 7))
        controls = ttk.Frame(frame)
        controls.pack(fill="x")
        self.start_btn = ttk.Button(controls, text="Start forwarding", command=self.start, state="disabled")
        self.start_btn.pack(side="left", padx=(0, 6))
        self.pause_btn = ttk.Button(controls, text="Pause", command=lambda:self.worker.submit(self.worker.pause()), state="disabled")
        self.pause_btn.pack(side="left")
        ttk.Button(controls, text="Minimise to tray", command=self.hide).pack(side="right")
        ttk.Button(controls, text="Exit", command=self.exit).pack(side="right", padx=6)
        ttk.Label(frame, text="Activity log").pack(anchor="w", pady=(9, 3))
        self.logbox = tk.Text(frame, height=6, font=("Consolas", 9), bg="#172335", fg="#d5e3f1", relief="flat", state="disabled", wrap="word")
        self.logbox.pack(fill="both", expand=True)
        root.protocol("WM_DELETE_WINDOW", self.hide)
        root.after(100, self.drain)
        self.setup_tray()
        if self.resume.get() and self.api_id.get() and self.api_hash.get() and (DATA/"telegram.session").exists():
            self.auto_connect_pending = True
            root.after(400, self.connect)
        if "--minimized" in sys.argv:
            root.after(500, self.hide)

    def save_options(self):
        self.settings["resume"] = self.resume.get()
        self.settings["autostart"] = self.autostart.get()
        save_settings(self.settings)

    def toggle_autostart(self):
        try:
            if sys.platform != "win32" or not getattr(sys, "frozen", False):
                raise ValueError("Autostart is available in the packaged Windows EXE.")
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
            with key:
                if self.autostart.get():
                    winreg.SetValueEx(key, "TelegramSignalForwarder", 0, winreg.REG_SZ, f'"{sys.executable}" --minimized')
                else:
                    try: winreg.DeleteValue(key, "TelegramSignalForwarder")
                    except FileNotFoundError: pass
            self.save_options()
        except Exception as exc:
            self.autostart.set(not self.autostart.get())
            messagebox.showerror("Autostart", str(exc), parent=self.root)

    def setup_tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw
            image = Image.new("RGBA", (64,64), "#1765aa")
            d = ImageDraw.Draw(image)
            d.polygon([(11,34),(53,14),(44,51),(32,40),(24,47),(25,35)], fill="white")
            def show(icon=None, item=None): self.events.put(("show", None))
            def pause(icon=None, item=None): self.events.put(("tray_pause", None))
            def quit_app(icon=None, item=None): self.events.put(("exit", None))
            self.tray = pystray.Icon("TelegramSignalForwarder", image, "Telegram Signal Forwarder",
                                    menu=pystray.Menu(pystray.MenuItem("Open", show, default=True),
                                                      pystray.MenuItem("Pause forwarding", pause),
                                                      pystray.MenuItem("Exit", quit_app)))
            self.tray.run_detached()
        except Exception:
            self.tray = None

    def hide(self):
        if self.tray:
            self.root.withdraw()
        else:
            self.root.iconify()

    def connect(self):
        try:
            api_id = int(self.api_id.get().strip())
            api_hash = self.api_hash.get().strip()
            if api_id <= 0 or not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
                raise ValueError
        except ValueError:
            messagebox.showerror("Telegram", "Enter a valid API ID and 32-character API hash from my.telegram.org.", parent=self.root)
            return
        self.connect_btn.config(state="disabled")
        self.worker.submit(self.worker.connect(api_id, api_hash, self.phone.get().strip()))

    def start(self):
        try:
            selected = [self.dialogs[i] for i in self.sources.curselection()]
            if not selected or any(d["protected"] for d in selected):
                raise ValueError("Select one or more non-protected source channels.")
            idx = self.dest_combo.current()
            if idx < 0:
                raise ValueError("Select a destination channel.")
            dest = self.destinations[idx]["id"]
            ids = [d["id"] for d in selected]
            if dest in ids:
                raise ValueError("Destination must not be one of your sources.")
            minutes = int(self.max_age.get())
            if not 0 <= minutes <= 10080:
                raise ValueError("Entry max age must be 0–10080 minutes.")
            self.settings.update(sources=ids, destination=dest, max_age_minutes=minutes, resume=self.resume.get())
            save_settings(self.settings)
            self.start_btn.config(state="disabled")
            self.worker.submit(self.worker.start(ids, dest, minutes * 60))
        except ValueError as exc:
            messagebox.showerror("Forwarding", str(exc), parent=self.root)

    def fill_dialogs(self, dialogs):
        self.dialogs = dialogs
        self.destinations = [d for d in dialogs if d["can_post"]]
        self.sources.delete(0, "end")
        selected = self.settings.get("sources", [])
        for i, d in enumerate(dialogs):
            self.sources.insert("end", f'{d["title"]}  ({d["id"]})' + (" [protected]" if d["protected"] else ""))
            if d["id"] in selected:
                self.sources.selection_set(i)
        self.dest_combo["values"] = [f'{d["title"]}  ({d["id"]})' for d in self.destinations]
        self.dest_combo.set("")
        for i, d in enumerate(self.destinations):
            if d["id"] == self.settings.get("destination"):
                self.dest_combo.current(i)
                break
        self.connected = True
        self.start_btn.config(state="normal")
        self.refresh_btn.config(state="normal")
        if self.auto_connect_pending:
            self.auto_connect_pending = False
            if self.resume.get() and self.sources.curselection() and self.dest_combo.current() >= 0:
                self.root.after(250, self.start)

    def append_log(self, line):
        self.logbox.config(state="normal")
        self.logbox.insert("end", dt.datetime.now().strftime("%H:%M:%S") + "  " + line + "\n")
        if int(self.logbox.index("end-1c").split(".")[0]) > 500:
            self.logbox.delete("1.0", "101.0")
        self.logbox.see("end")
        self.logbox.config(state="disabled")

    def drain(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "status": self.status.set(data)
                elif kind == "log": self.append_log(data)
                elif kind == "dialogs": self.fill_dialogs(data)
                elif kind == "credentials":
                    api_id, api_hash, phone = data
                    try:
                        self.settings.update(api_id=api_id, api_hash_dpapi=protect(api_hash), phone=phone)
                        save_settings(self.settings)
                    except Exception:
                        self.append_log("Credentials could not be saved securely; enter them on next launch.")
                elif kind == "prompt":
                    title, hint, secret, future = data
                    self.root.deiconify()
                    value = simpledialog.askstring(title, hint, show="*" if secret else None, parent=self.root)
                    if not future.done(): future.set_result(value)
                elif kind == "connecting":
                    self.connect_btn.config(state="disabled" if data else "normal")
                elif kind == "running":
                    self.running = data
                    self.start_btn.config(state="disabled" if data else "normal")
                    self.pause_btn.config(state="normal" if data else "disabled")
                    self.connect_btn.config(state="disabled" if data else "normal")
                    self.refresh_btn.config(state="disabled" if data else "normal")
                    self.sources.config(state="disabled" if data else "normal")
                    self.dest_combo.config(state="disabled" if data else "readonly")
                elif kind == "error":
                    if self.connected and not self.running: self.start_btn.config(state="normal")
                    self.connect_btn.config(state="disabled" if self.running else "normal")
                    self.root.deiconify()
                    messagebox.showerror("Telegram Signal Forwarder", data, parent=self.root)
                elif kind == "show":
                    self.root.deiconify()
                    self.root.lift()
                elif kind == "tray_pause":
                    self.worker.submit(self.worker.pause())
                elif kind == "exit": self.exit()
        except queue.Empty:
            pass
        if not self.closing:
            self.root.after(100, self.drain)

    def exit(self):
        if self.closing:
            return
        if not messagebox.askyesno("Exit", "Stop Telegram forwarding and close the application?", parent=self.root):
            return
        self.closing = True
        self.status.set("Disconnecting…")
        if self.tray:
            self.tray.stop()
        try:
            future = asyncio.run_coroutine_threadsafe(self.worker.shutdown(), self.worker.loop)
            future.result(timeout=5)
        except Exception:
            pass
        self.root.destroy()


def main():
    root = tk.Tk()
    if sys.platform == "win32":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.restype = ctypes.c_void_p
        mutex = kernel.CreateMutexW(None, False, "Local\\TelegramSignalForwarder.Singleton")
        if ctypes.get_last_error() == 183:
            root.withdraw()
            messagebox.showinfo("Telegram Signal Forwarder", "Already running. Open it from the Windows notification area.")
            root.destroy()
            return
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
