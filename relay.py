"""Strict Sureshot message recognition and crash-safe relay state."""
import re
import secrets
import math
import sqlite3
import unicodedata
from pathlib import Path

ENTRY = re.compile(r"^([A-Z]{6}|GOLD)\s+(BUY|SELL)(?:\s+(LIMIT))?\s+(\d+(?:\.\d+)?|\.\d+)$", re.I)
SL = re.compile(r"^SL\s*:\s*(\d+(?:\.\d+)?|\.\d+)$", re.I)
TP = re.compile(r"^TP\s*\d*\s*:", re.I)
SIGNATURE = re.compile(r"^[\-\u2013\u2014]?\s*TRADE BY\s+.+$", re.I)


def is_entry(text):
    """Accept only complete new signals. Never treat comments as new orders."""
    lines = [line.strip() for line in text.replace("\u00a0", " ").splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    match = ENTRY.fullmatch(lines[0])
    if not match:
        return False
    sl = None
    for line in lines[1:]:
        stop = SL.fullmatch(line)
        if stop:
            if sl is not None:
                return False
            sl = float(stop.group(1))
        elif TP.match(line) or SIGNATURE.fullmatch(line):
            continue
        else:
            return False
    price = float(match.group(4))
    if sl is None or sl <= 0 or price <= 0 or not math.isfinite(sl) or not math.isfinite(price):
        return False
    return (price > sl) if match.group(2).upper() == "BUY" else (price < sl)


def is_breakeven(text):
    """Match only an explicit instruction; the reply link is checked separately."""
    words = " " + " ".join(re.findall(r"[A-Z0-9]+", unicodedata.normalize("NFKC", text).upper())) + " "
    if any(x in words for x in (" DO NOT ", " DON T ", " DONT ", " NOT YET ", " NO NEED ")):
        return False
    for a, b in ((" STOP LOSS ", " SL "), (" STOPLOSS ", " SL "),
                 (" MOVE YOUR SL ", " MOVE SL "), (" MOVE THE SL ", " MOVE SL "),
                 (" BREAK EVEN ", " BREAKEVEN "), (" B E ", " BE "), (" TO BE ", " TO BREAKEVEN ")):
        words = words.replace(a, b)
    phrases = (" MOVE SL TO ENTRY ", " MOVE SL TO BREAKEVEN ", " MOVE SL TO OPEN PRICE ",
               " MOVE SL NOW TO ENTRY ", " SET SL TO ENTRY ", " SET SL TO BREAKEVEN ")
    return any(x in words for x in phrases) or words.strip() in {
        "SL TO ENTRY", "SL TO ENTRY PRICE", "SL TO BREAKEVEN", "SL TO ENTRY NOW", "SL TO BREAKEVEN NOW"
    }


class RelayDB:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path), isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS messages (
          source INTEGER NOT NULL, message INTEGER NOT NULL, destination INTEGER NOT NULL,
          kind TEXT NOT NULL, status TEXT NOT NULL, dest_msg INTEGER, random_id INTEGER NOT NULL,
          PRIMARY KEY(source,message,destination)
        );
        CREATE TABLE IF NOT EXISTS cursor (
          source INTEGER NOT NULL, destination INTEGER NOT NULL, last_id INTEGER NOT NULL,
          PRIMARY KEY(source,destination)
        );""")

    def reserve(self, source, message, destination, kind):
        # Telegram accepts a persistent random_id to deduplicate retransmissions.
        return self.db.execute(
            "INSERT OR IGNORE INTO messages VALUES(?,?,?,?, 'pending', NULL, ?)",
            (source, message, destination, kind, secrets.randbelow(2**63 - 1) + 1)).rowcount == 1

    def random_id(self, source, message, destination):
        row = self.db.execute("SELECT random_id FROM messages WHERE source=? AND message=? AND destination=?",
                              (source, message, destination)).fetchone()
        return row[0] if row else None

    def finish(self, source, message, destination, status, dest_msg=None):
        self.db.execute(
            "UPDATE messages SET status=?,dest_msg=? WHERE source=? AND message=? AND destination=?",
            (status, dest_msg, source, message, destination))

    def status(self, source, message, destination):
        row = self.db.execute("SELECT status FROM messages WHERE source=? AND message=? AND destination=?",
                              (source, message, destination)).fetchone()
        return row[0] if row else None

    def original(self, source, message, destination):
        row = self.db.execute(
            "SELECT dest_msg FROM messages WHERE source=? AND message=? AND destination=? AND kind='entry' AND status='sent'",
            (source, message, destination)).fetchone()
        return row[0] if row else None

    def cursor(self, source, destination):
        row = self.db.execute("SELECT last_id FROM cursor WHERE source=? AND destination=?",
                              (source, destination)).fetchone()
        return row[0] if row else None

    def advance(self, source, destination, last_id):
        self.db.execute("""INSERT INTO cursor VALUES(?,?,?) ON CONFLICT(source,destination)
                         DO UPDATE SET last_id=MAX(last_id,excluded.last_id)""",
                        (source, destination, last_id))

    def ambiguous_count(self):
        return self.db.execute("SELECT COUNT(*) FROM messages WHERE status='pending'").fetchone()[0]

    def close(self):
        self.db.close()
