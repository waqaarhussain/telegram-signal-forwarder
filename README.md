# Telegram Signal Forwarder for Windows

A lightweight, local-only tray application for forwarding valid Sureshot-style Forex and gold entries to your own Telegram group/channel, plus explicit breakeven replies to the corresponding forwarded original message. The app is a user-session Telegram client: it never needs administrator access to the signal source. It does need regular access as a subscriber, permission to forward the source content, and permission to post to your chosen destination.

## Download

[Download the Windows x64 EXE](https://github.com/waqaarhussain/telegram-signal-forwarder/releases/latest/download/TelegramSignalForwarder.exe)

The EXE is built on a Windows GitHub Actions runner. No separate Python installation is required. The executable is unsigned; verify its GitHub release before running it and do not bypass organizational security restrictions.

## Setup

1. In your own browser, open [my.telegram.org](https://my.telegram.org), sign in, and create an API application under API development tools. Keep the API ID, API hash, Telegram login codes and two-step verification password private.
2. Run the EXE directly on the Windows VPS hosting MT5. Enter the API ID/hash and phone number. Use **Connect / Sign in**, then enter the login code in the local app. If you use Telegram two-step verification, enter that password locally when asked.
3. Select the FX and gold provider channels using Ctrl-click. Select your own existing destination channel/group. It must be different from all sources and allow your account to post. The EA reader bot must have access to that destination (if a group, add the bot with the appropriate permissions or disable bot privacy mode).
4. Press **Start forwarding**. Configure the EA's Telegram chat filter with the destination ID displayed in the app. The default five-minute replay age prevents very old market entries being replayed. Set it to 0 only if you deliberately want unlimited missed-entry replay.
5. Use **Minimise to tray** or close the window to hide it. Right-click the tray icon and select **Open**, **Pause forwarding**, or **Exit**. Enable **Start automatically when I sign in to Windows** if desired; the EXE must remain in its original location. This is a per-user sign-in startup, not a Windows service.

## Reliability and limitations

Live Telegram events are supplemented by checks for unseen messages approximately every 15 seconds. The app automatically reconnects after connection failures and retries until you stop it. A persistent per-source/destination cursor and Telegram random IDs make retransmissions idempotent; unresolved confirmations are not blindly sent with a new ID. The first connection to a new source/destination starts at its latest message rather than trading old posts. Profiles persist between restarts so short outages can be recovered.

No system can guarantee 100% delivery during Telegram outages, revoked sessions, rate limits, deleted messages or VPS shutdown. Old entries beyond the selected age are logged and skipped. Protected source content is not forwarded. Photos, commentary, ordinary replies, partial closes, full TP reports, edits and malformed entries are ignored. An exact direct reply to an original signal is required for a breakeven instruction. Native forward operations honor Telegram forwarding restrictions; when the source allows forwarding, the BE instruction is relayed as a reply to the mapped destination original because ordinary forwards do not guarantee that reply relationship.

The destination channel may reject a reply or omit its reply metadata. Check the activity log and MT5 Experts log; verify both entry and BE behavior on a demo account before enabling any live execution.

The user Telegram session, encrypted API hash, relay state and bounded activity logs are stored in the current Windows user's local app data folder, `%LOCALAPPDATA%\TelegramSignalForwarder`. Do not share this directory or its session file. The app doesn't transmit credentials to any third party other than Telegram during authentication. No Telegram tokens, source IDs or session data are shipped in the repo.

## Build from source

Windows, Python 3.12:
```powershell
python -m pip install -r requirements.txt
python -m unittest -v
python -m PyInstaller --clean --noconfirm --onefile --windowed --name TelegramSignalForwarder --hidden-import pystray._win32 app.py
```

The executable is in `dist\TelegramSignalForwarder.exe`.
