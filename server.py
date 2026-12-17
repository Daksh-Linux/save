#!/usr/bin/env python3
"""save - an anti-impulse-spending tool (standard library only).

save is not an expense tracker. It does not want to know what you spent on
groceries, and it will never ask you to categorise a receipt. tab already does
budgets and splitting; duplicating that here would bury the one thing this app
is for.

The premise is narrow and behavioural:

    Spending gives you instant feedback - you walk out holding the thing.
    Not spending gives you nothing at all. The money just quietly stays put,
    and nothing marks the moment. So the habit that costs you money is the
    only one wired to a reward.

Everything here exists to put a reward on the other side of that choice.

  * The Vault is a cooling-off queue. When you want to buy something you put
    it here instead of buying it. It sits for a fixed wait, and only when the
    wait is over do you decide. By then the urge is usually gone, which makes
    saying no easy - and save harvests that easy no as a scored event, with
    XP, a running "skipped" total and a streak.

  * A wait can always be made longer and never shorter. You set the rule when
    you are calm; you don't get to renegotiate it when you are not. That is
    the whole point of a commitment device.

  * Skipping something is a *score*, banking money is a *transfer*. They are
    deliberately two different numbers - see "Two kinds of money" below.

  * Streaks use loss aversion, and freezes stop one bad day from ending the
    run. A person who breaks a 40-day streak and sees it reset to zero stops
    opening the app, and an app you don't open saves you nothing.

  * Logging a slip *earns XP*. Honesty has to be cheaper than hiding, or the
    numbers drift into fiction and stop meaning anything.

Run:
    python3 server.py

Configure with environment variables:
    PORT       port to listen on   (default: 8771)
    SAVE_HOST  bind address        (default: 127.0.0.1)
    SAVE_DB    database file       (default: save.db next to this file)
    SAVE_USERS accounts file       (default: users.json next to this file)
    SAVE_TZ    local timezone      (default: America/New_York)

Storage layout (both next to this file):
    users.json   {username: {salt, hash}}  - same format as wire/glyph/tab
    save.db      SQLite - goals, wants, deposits, days, state

Each standalone installation has one account and a single SQLite database.
"""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = os.path.dirname(os.path.abspath(__file__))
HOST = os.environ.get("SAVE_HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8771"))
DB_FILE = os.environ.get("SAVE_DB", os.path.join(HERE, "save.db"))

# The day boundary is a local-time question ("did I spend anything today?"),
# so every date in this app is computed in this zone, never in UTC. A server
# running in UTC would roll the streak over mid-evening local and file a
# clean night under the next day.
try:
    LOCAL_TZ = ZoneInfo(os.environ.get("SAVE_TZ", "America/New_York"))
except (ZoneInfoNotFoundError, ValueError):
    LOCAL_TZ = timezone.utc

# --- accounts ---------------------------------------------------------
# Same scheme as the neighbouring apps (wire, glyph, tab): PBKDF2 hashes in a
# JSON file, sessions in memory. A restart logs you out, which is a fine trade
# for having no external session store.
USERS_FILE = os.environ.get("SAVE_USERS", os.path.join(HERE, "users.json"))
USERS_LOCK = threading.Lock()
USERNAME_RE = re.compile(r"^[a-z0-9_-]{3,20}$")
RESERVED_USERNAMES = {"api", "login", "signup", "static", "index", "assets"}

SESSION_COOKIE = "save_session"
SESSION_TTL = 60 * 60 * 24 * 30  # 30 days
PBKDF2_ITERATIONS = 200_000
MIN_PASSWORD = 8
MAX_BODY_SIZE = 256 * 1024
LOCKOUT_THRESHOLD = 8       # failed logins from one IP before it's locked out
LOCKOUT_SECONDS = 300
# Signup is a one-shot claim, not an open door - see the module docstring. The
# env var exists because the test suite has to make an account on a fresh file
# more than once across runs.
OPEN_SIGNUP = False

SESSIONS = {}
SESSIONS_LOCK = threading.Lock()
FAILED = {}
FAILED_LOCK = threading.Lock()
SIGNUPS = {}
SIGNUPS_LOCK = threading.Lock()


def signup_allowed(ip):
    with SIGNUPS_LOCK:
        now = time.time()
        recent = [stamp for stamp in SIGNUPS.get(ip, ()) if now - stamp < 3600]
        if len(recent) >= 5:
            SIGNUPS[ip] = recent
            return False
        recent.append(now)
        SIGNUPS[ip] = recent
        return True

# --- money ------------------------------------------------------------
# Every amount in save is an integer number of cents, end to end. Nothing
# anywhere holds money in a float. This app's whole credibility is that its
# totals are exactly what you skipped and exactly what you banked, so a
# rounding drift of a dollar over a year is not cosmetic - it is the product
# failing at the only claim it makes.
CURRENCY_SYMBOL = "$"               # US dollars, and there is no picker
MAX_AMOUNT = 10 ** 11               # ~1 billion dollars, a sanity ceiling

# --- the cooling-off ladder -------------------------------------------
# Bigger purchases get longer waits. The tiers are deliberately coarse: the
# point is that the wait is decided by a rule you agreed to in advance, not
# negotiated per item while you are standing in the shop wanting the thing.
COOL_TIERS = (
    (2_500, 12),           # under $25    -> 12 hours
    (10_000, 24),          # under $100   -> 1 day
    (50_000, 72),          # under $500   -> 3 days
    (None, 168),           # $500 and up  -> 7 days
)
# Longer waits you can choose for yourself. A want may always be moved up this
# ladder and never down; see api_extend_want.
EXTEND_CHOICES = (12, 24, 72, 168, 336, 720)
# A ripe want left undecided this long decides itself, as a skip. Forgetting
# that you wanted something for a fortnight *is* the answer, and it stops the
# vault silently filling with decisions the app keeps nagging about.
AUTO_SKIP_DAYS = 14

# --- scoring ----------------------------------------------------------
# XP from a skip grows with the square root of the amount, not linearly. A
# linear rule would mean one imaginary $50,000 skip outscored a year of real
# restraint, and the honest small skips are the habit actually worth building.
# Everything is capped for the same reason.
#
# The multipliers below are tuned so a skip feels worth roughly what it cost
# you: a $10 skip beats a clean day, a $500 skip is a good week. Change the
# currency and these need retuning, or the whole economy goes flat.
SKIP_XP_PER_ROOT = 4
DEPOSIT_XP_PER_ROOT = 2
SKIP_XP_BASE = 10
SKIP_XP_CAP = 200
CLEAN_DAY_XP = 15
SLIP_XP = 3                 # logging a slip beats hiding one - pay for honesty
DEPOSIT_XP_CAP = 100
GOAL_DONE_XP = 250

# Freezes: earned one per this many clean days, never holding more than the cap.
FREEZE_EVERY = 10
FREEZE_MAX = 3

LEVEL_TITLES = (
    "Leaky Bucket", "Loose Change", "Penny Dropper", "Budget Rookie",
    "Urge Surfer", "Cool Head", "Patient Hand", "Vault Keeper",
    "Quiet Wealth", "Compound Effect", "Untouchable",
)

CATEGORIES = [
    "general", "clothes", "tech", "food", "subscriptions",
    "games", "home", "beauty", "hobby", "travel",
    # Added with the budget tracker. A vault of impulses only ever needed the
    # discretionary kinds; money you actually spend has to account for rent and
    # the bus too, or a monthly total is missing the half that isn't optional.
    "transport", "health", "bills",
]

# --- the budget side ---------------------------------------------------
# How a commitment repeats. `once` is a planned one-off - a flight in March -
# and is the reason this isn't called `recurring`: the forecast cares about
# money leaving on a date, not about whether it will do so again.
CADENCES = ("once", "weekly", "monthly", "yearly")
COMMITMENT_KINDS = ("bill", "income")
# How far ahead the forecast will look. Beyond about a quarter a projection
# built from this month's habits is fiction, and presenting it as a number
# invites planning against it.
FORECAST_MAX_DAYS = 92
FORECAST_DEFAULT_DAYS = 30

DEFAULT_GOAL_NAME = "Rainy day"


# --- accounts ---------------------------------------------------------
def valid_username(name):
    return bool(USERNAME_RE.match(name or "")) and name not in RESERVED_USERNAMES


def _hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return salt, digest


def load_users():
    if not os.path.exists(USERS_FILE):
        return {}
    try:
        with open(USERS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_users(users):
    # write-then-rename so a crash mid-write can't truncate the one file
    # holding the only account's credentials - os.replace is atomic on POSIX
    tmp = USERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(users, f)
    os.replace(tmp, USERS_FILE)


def create_user(username, password):
    """Returns an error string, or None if the account was created."""
    salt, digest = _hash_password(password)
    with USERS_LOCK:
        users = load_users()
        if users and not OPEN_SIGNUP:
            # The claim already happened. Not "username taken" - there is no
            # second account to be had under any name.
            return "This save is already claimed"
        if username in users:
            return "That username is taken"
        users[username] = {"salt": salt.hex(), "hash": digest.hex()}
        save_users(users)
    return None


def check_password(username, password):
    user = load_users().get(username)
    if not user:
        # Hash anyway so a missing account doesn't answer faster than a wrong
        # password and turn login timing into a username oracle.
        _hash_password(password)
        return False
    salt = bytes.fromhex(user["salt"])
    _, digest = _hash_password(password, salt)
    return hmac.compare_digest(digest.hex(), user["hash"])


def new_session(username):
    token = secrets.token_urlsafe(32)
    with SESSIONS_LOCK:
        SESSIONS[token] = (username, time.time() + SESSION_TTL)
    return token


def session_user(token):
    if not token:
        return None
    with SESSIONS_LOCK:
        entry = SESSIONS.get(token)
        if not entry:
            return None
        username, expires = entry
        if expires < time.time():
            del SESSIONS[token]
            return None
    return username


def drop_session(token):
    with SESSIONS_LOCK:
        SESSIONS.pop(token, None)


def note_failure(ip):
    with FAILED_LOCK:
        count, _ = FAILED.get(ip, (0, 0))
        FAILED[ip] = (count + 1, time.time() + LOCKOUT_SECONDS)


def locked_out(ip):
    with FAILED_LOCK:
        count, until = FAILED.get(ip, (0, 0))
        if until < time.time():
            FAILED.pop(ip, None)
            return False
        return count >= LOCKOUT_THRESHOLD


def clear_failures(ip):
    with FAILED_LOCK:
        FAILED.pop(ip, None)


# --- errors and validation --------------------------------------------
class ApiError(Exception):
    """Something the caller got wrong - turns into a 4xx with this message."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def as_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ApiError("Expected a number, got %r" % (value,))
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ApiError("%r isn't a number" % (value,))
    if n != n or n in (float("inf"), float("-inf")):
        raise ApiError("That isn't a usable number")
    return n


def to_minor(value):
    """Dollars in (12.34), cents out (1234)."""
    n = as_number(value)
    if abs(n) > MAX_AMOUNT / 100:
        raise ApiError("That amount is too large")
    return int(round(n * 100))


def fmt_minor(cents):
    return "%.2f" % (cents / 100)


def want_amount(data, key="amount"):
    cents = to_minor(data.get(key))
    if cents <= 0:
        raise ApiError("Amount has to be more than zero")
    return cents


def want_str(data, key, max_len=200, required=True, default=""):
    value = data.get(key, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        raise ApiError("%s must be text" % key)
    value = value.strip()
    if required and not value:
        raise ApiError("%s can't be empty" % key)
    if len(value) > max_len:
        raise ApiError("%s is too long (max %d characters)" % (key, max_len))
    # A lone surrogate (\ud800) survives JSON parsing but can't be encoded to
    # UTF-8, so SQLite raises halfway through the INSERT and a bad request
    # comes back as a 500. Catch it here, where it's still just bad input.
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError("%s contains characters that aren't valid text" % key)
    if any(ch < " " and ch not in "\n\t" or ch == "\x7f" for ch in value):
        raise ApiError("%s contains control characters" % key)
    return value


def want_int_id(data, key, required=True):
    value = data.get(key)
    if value is None or value == "":
        if required:
            raise ApiError("%s is missing" % key)
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ApiError("%s must be an id" % key)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError("%s must be an id" % key)


def want_url(data, key="url"):
    """A link back to the thing you wanted, for when the wait is over.

    Only http(s) - a stored javascript: or data: URL becomes a script the app
    itself hands to the browser when the card renders it as a link.
    """
    value = want_str(data, key, max_len=500, required=False)
    if not value:
        return ""
    if not re.match(r"^https?://[^\s]+$", value, re.IGNORECASE):
        raise ApiError("A link has to start with http:// or https://")
    return value


def want_date(data, key):
    raw = data.get(key)
    if not raw or not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw.strip()).isoformat()
    except ValueError:
        raise ApiError("%s must be a date like 2026-08-30" % key)


# --- time -------------------------------------------------------------
def now_ts():
    return int(time.time())


def today_str():
    return datetime.now(LOCAL_TZ).date().isoformat()


def day_before(day_iso, days=1):
    return (date.fromisoformat(day_iso) - timedelta(days=days)).isoformat()


def days_in_month(year, month):
    if month == 12:
        return 31
    return (date(year, month + 1, 1) - date(year, month, 1)).days


def add_months(d, n):
    """`d` plus n calendar months, clamped to the end of the target month.

    The 31st plus one month is the 30th where there is no 31st. Always applied
    to a commitment's anchor rather than to the last occurrence, so the clamp
    never accumulates - see the `anchor` column.
    """
    total = (d.year * 12 + d.month - 1) + n
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(d.day, days_in_month(year, month)))


def month_key(day_iso):
    return day_iso[:7]


def month_bounds(key):
    """'2026-08' -> ('2026-08-01', '2026-08-31'). Raises on anything else."""
    try:
        year, month = int(key[:4]), int(key[5:7])
        first = date(year, month, 1)
    except (ValueError, IndexError):
        raise ApiError("month must look like 2026-08")
    return first.isoformat(), date(year, month, days_in_month(year, month)).isoformat()


def occurrence(anchor_iso, cadence, n):
    """The nth occurrence of a commitment, counting the anchor as n=0."""
    anchor = date.fromisoformat(anchor_iso)
    if cadence == "once":
        return anchor if n == 0 else None
    if cadence == "weekly":
        return anchor + timedelta(days=7 * n)
    if cadence == "monthly":
        return add_months(anchor, n)
    if cadence == "yearly":
        return add_months(anchor, 12 * n)
    raise ApiError("Unknown cadence %r" % (cadence,))


def occurrences_between(anchor_iso, cadence, start_iso, end_iso, limit=400):
    """Every occurrence landing in [start, end], inclusive.

    Walks forward from the anchor rather than solving for n, because the
    monthly clamp makes the sequence non-uniform. `limit` is a guard: the
    window is capped at FORECAST_MAX_DAYS, so a weekly bill can only produce
    about fourteen of these and anything near the limit is a bug.
    """
    start, end = date.fromisoformat(start_iso), date.fromisoformat(end_iso)
    out = []
    for n in range(limit):
        when = occurrence(anchor_iso, cadence, n)
        if when is None or when > end:
            break
        if when >= start:
            out.append(when.isoformat())
    return out


def advance_due(anchor_iso, cadence, after_iso):
    """The first occurrence strictly after `after_iso`, or None for a one-off."""
    if cadence == "once":
        return None
    after = date.fromisoformat(after_iso)
    for n in range(1200):           # 100 years of monthly, then give up
        when = occurrence(anchor_iso, cadence, n)
        if when is None:
            return None
        if when > after:
            return when.isoformat()
    return None


# --- database ---------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS goals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    target      INTEGER NOT NULL DEFAULT 0,   -- cents, 0 = no target
    deadline    TEXT,                          -- ISO date or NULL
    created_at  INTEGER NOT NULL,
    archived    INTEGER NOT NULL DEFAULT 0,
    done_at     INTEGER                        -- set once when target is reached
);

CREATE TABLE IF NOT EXISTS wants (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    amount      INTEGER NOT NULL,              -- cents
    url         TEXT    NOT NULL DEFAULT '',
    note        TEXT    NOT NULL DEFAULT '',
    category    TEXT    NOT NULL DEFAULT 'general',
    goal_id     INTEGER REFERENCES goals(id) ON DELETE SET NULL,
    created_at  INTEGER NOT NULL,
    ripe_at     INTEGER NOT NULL,              -- when the wait is over
    wait_hours  INTEGER NOT NULL,
    decided_at  INTEGER,
    decision    TEXT,                          -- skip | buy | removed | NULL
    auto        INTEGER NOT NULL DEFAULT 0     -- 1 if the app decided it
);

CREATE TABLE IF NOT EXISTS deposits (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id     INTEGER REFERENCES goals(id) ON DELETE CASCADE,
    amount      INTEGER NOT NULL,              -- cents, may be negative
    source      TEXT    NOT NULL,              -- skip | manual
    want_id     INTEGER REFERENCES wants(id) ON DELETE SET NULL,
    note        TEXT    NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS days (
    day         TEXT    PRIMARY KEY,           -- ISO date, local zone
    status      TEXT    NOT NULL,              -- clean | slip | frozen | missed
    amount      INTEGER NOT NULL DEFAULT 0,    -- cents, what a slip cost
    note        TEXT    NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS state (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);

-- A monthly cap for one category. The category is the key: two caps on
-- 'food' is a contradiction, not a history worth keeping.
CREATE TABLE IF NOT EXISTS budgets (
    category    TEXT    PRIMARY KEY,
    amount      INTEGER NOT NULL,              -- cents per month, 0 = no cap
    created_at  INTEGER NOT NULL
);

-- Money you have already committed to, in or out, on a date. Declared before
-- `expenses` because that table points at this one.
CREATE TABLE IF NOT EXISTS commitments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    amount      INTEGER NOT NULL,              -- cents, always positive
    kind        TEXT    NOT NULL DEFAULT 'bill',    -- bill | income
    cadence     TEXT    NOT NULL DEFAULT 'monthly', -- once | weekly | monthly | yearly
    category    TEXT    NOT NULL DEFAULT 'bills',
    -- The first due date, kept forever. Every later occurrence is counted from
    -- here rather than from the previous one, so rent on the 31st lands on the
    -- 31st again after a short month instead of walking backwards to the 28th.
    anchor      TEXT    NOT NULL,              -- ISO date, local zone
    next_due    TEXT    NOT NULL,              -- ISO date, local zone
    note        TEXT    NOT NULL DEFAULT '',
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  INTEGER NOT NULL
);

-- Money that actually left. Separate from `days.amount` (what a slip cost)
-- on purpose: a slip is a confession, an expense is a record, and adding the
-- two together would double-count the days you were honest about both.
CREATE TABLE IF NOT EXISTS expenses (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    amount        INTEGER NOT NULL,            -- cents, always positive
    category      TEXT    NOT NULL DEFAULT 'general',
    note          TEXT    NOT NULL DEFAULT '',
    spent_on      TEXT    NOT NULL,            -- ISO date, local zone
    want_id       INTEGER REFERENCES wants(id) ON DELETE SET NULL,
    commitment_id INTEGER REFERENCES commitments(id) ON DELETE SET NULL,
    created_at    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_wants_open ON wants(decision, ripe_at);
CREATE INDEX IF NOT EXISTS idx_deposits_goal ON deposits(goal_id);
-- Every budget read is "this category, this month", so the index carries both.
CREATE INDEX IF NOT EXISTS idx_expenses_month ON expenses(spent_on, category);
CREATE INDEX IF NOT EXISTS idx_commitments_due ON commitments(active, next_due);
"""


def connect(user=None):
    path = DB_FILE
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = connect()
    try:
        # WAL so a read of the vault never blocks the write that banks a skip.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        migrate(conn)
        conn.commit()
    finally:
        conn.close()


def migrate(conn):
    """Schema changes need a line here.

    CREATE TABLE IF NOT EXISTS silently does nothing for a table that already
    exists, so a column added only to SCHEMA is missing on the live database
    and blows up at query time. save runs with real data.

    A brand new *table* needs nothing here - executescript creates it on the
    next start. It is only new columns on tables that already exist that this
    function is for.
    """
    for table, column, decl in (
        # (nothing yet - the first schema change goes here)
    ):
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
        if column not in cols:
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))


def get_state(conn, key, default=None):
    row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(conn, key, value):
    conn.execute(
        "INSERT INTO state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def get_state_int(conn, key, default=0):
    try:
        return int(get_state(conn, key, default))
    except (TypeError, ValueError):
        return default


# --- scoring ----------------------------------------------------------
def skip_xp(cents):
    """Sublinear in the amount, and capped. See the note by SKIP_XP_PER_ROOT."""
    return min(SKIP_XP_CAP,
               SKIP_XP_BASE + SKIP_XP_PER_ROOT * math.isqrt(max(0, cents) // 100))


def deposit_xp(cents):
    return min(DEPOSIT_XP_CAP,
               5 + DEPOSIT_XP_PER_ROOT * math.isqrt(max(0, cents) // 100))


def xp_for_level(level):
    """Cumulative XP needed to reach `level`. Triangular: 0, 100, 300, 600..."""
    return 50 * level * (level - 1)


def level_for_xp(xp):
    level = 1
    while xp >= xp_for_level(level + 1):
        level += 1
    return level


def level_title(level):
    return LEVEL_TITLES[min(level, len(LEVEL_TITLES)) - 1]


def award_xp(conn, amount):
    if amount <= 0:
        return
    set_state(conn, "xp", get_state_int(conn, "xp") + int(amount))


def level_block(conn):
    xp = get_state_int(conn, "xp")
    level = level_for_xp(xp)
    floor_xp = xp_for_level(level)
    next_xp = xp_for_level(level + 1)
    return {
        "xp": xp,
        "level": level,
        "title": level_title(level),
        "level_floor": floor_xp,
        "level_next": next_xp,
        "progress": round((xp - floor_xp) / max(1, next_xp - floor_xp), 4),
    }


# --- the cooling-off rule ---------------------------------------------
def wait_hours_for(cents):
    for ceiling, hours in COOL_TIERS:
        if ceiling is None or cents < ceiling:
            return hours
    return COOL_TIERS[-1][1]


def want_row(row, now=None):
    now = now or now_ts()
    ripe = row["ripe_at"] <= now
    return {
        "id": row["id"],
        "name": row["name"],
        "amount": row["amount"],
        "amount_str": fmt_minor(row["amount"]),
        "url": row["url"],
        "note": row["note"],
        "category": row["category"],
        "goal_id": row["goal_id"],
        "created_at": row["created_at"],
        "ripe_at": row["ripe_at"],
        "wait_hours": row["wait_hours"],
        "decided_at": row["decided_at"],
        "decision": row["decision"],
        "auto": bool(row["auto"]),
        "ripe": ripe,
        "seconds_left": max(0, row["ripe_at"] - now),
    }


def open_want(conn, want_id):
    row = conn.execute("SELECT * FROM wants WHERE id = ?", (want_id,)).fetchone()
    if not row:
        raise ApiError("That item isn't in your vault", 404)
    if row["decision"]:
        raise ApiError("You already decided that one")
    return row


# --- streak -----------------------------------------------------------
def freezes_earned(conn):
    clean = conn.execute(
        "SELECT COUNT(*) AS n FROM days WHERE status = 'clean'"
    ).fetchone()["n"]
    return clean // FREEZE_EVERY


def freezes_held(conn):
    """Earned minus spent, capped. Derived, so the two can never drift apart."""
    held = freezes_earned(conn) - get_state_int(conn, "freezes_spent")
    return max(0, min(FREEZE_MAX, held))


def streak_length(conn, today=None):
    """Consecutive non-broken days ending today or yesterday.

    A frozen day continues a streak; a slip or a missed day ends it. Today
    not being checked in yet does *not* end it - the run is still alive, it
    just needs today's answer.
    """
    today = today or today_str()
    rows = {r["day"]: r["status"] for r in conn.execute(
        "SELECT day, status FROM days ORDER BY day DESC LIMIT 4000")}
    cursor = today
    if rows.get(today) is None:
        cursor = day_before(today)
    length = 0
    while rows.get(cursor) in ("clean", "frozen"):
        if rows[cursor] == "clean":
            length += 1
        cursor = day_before(cursor)
    return length


def reconcile(conn):
    """Bring the database up to date with the passage of time.

    Runs at the start of every API request. Two jobs, both of which have to be
    idempotent because this happens on every single call:

      1. Decide ripe wants that have been sitting undecided too long.
      2. Fill in days nobody checked in on, spending a freeze where one is
         available so a single missed day doesn't wipe a long run.

    Filling the gaps in the table rather than inferring them at read time is
    what makes a spent freeze stable: once a day is written as 'frozen' it
    stays frozen, and the same freeze can't be spent twice on later reads.
    """
    changed = False
    now = now_ts()

    cutoff = now - AUTO_SKIP_DAYS * 86400
    for row in conn.execute(
        "SELECT * FROM wants WHERE decision IS NULL AND ripe_at <= ?", (cutoff,)
    ).fetchall():
        conn.execute(
            "UPDATE wants SET decision = 'skip', decided_at = ?, auto = 1 WHERE id = ?",
            (now, row["id"]),
        )
        award_xp(conn, skip_xp(row["amount"]))
        changed = True

    # Only fill gaps *between* check-ins. Before the first one there is no
    # history to have missed, and an empty database shouldn't retroactively
    # invent a year of failures the moment you open the app.
    first = conn.execute("SELECT MIN(day) AS d FROM days").fetchone()["d"]
    if first:
        yesterday = day_before(today_str())
        known = {r["day"] for r in conn.execute("SELECT day FROM days")}
        cursor = first
        gaps = []
        while cursor <= yesterday:
            if cursor not in known:
                gaps.append(cursor)
            cursor = day_before(cursor, -1)
        for day in gaps:
            if freezes_held(conn) > 0:
                status = "frozen"
                set_state(conn, "freezes_spent", get_state_int(conn, "freezes_spent") + 1)
            else:
                status = "missed"
            conn.execute(
                "INSERT INTO days (day, status, created_at) VALUES (?, ?, ?)",
                (day, status, now),
            )
            changed = True

    if changed:
        conn.commit()


# --- goals ------------------------------------------------------------
def goal_saved(conn, goal_id):
    row = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS n FROM deposits WHERE goal_id = ?", (goal_id,)
    ).fetchone()
    return row["n"]


def goal_row(conn, row):
    saved = goal_saved(conn, row["id"])
    target = row["target"]
    return {
        "id": row["id"],
        "name": row["name"],
        "target": target,
        "target_str": fmt_minor(target),
        "deadline": row["deadline"],
        "archived": bool(row["archived"]),
        "done_at": row["done_at"],
        "saved": saved,
        "saved_str": fmt_minor(saved),
        "remaining": max(0, target - saved) if target else 0,
        "progress": round(min(1.0, saved / target), 4) if target > 0 else 0,
        "created_at": row["created_at"],
    }


def find_goal(conn, goal_id):
    row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if not row:
        raise ApiError("That goal doesn't exist", 404)
    return row


def default_goal(conn):
    """The jar a deposit lands in when none was named.

    Skipping something should never fail because you haven't set up a goal
    yet - the first skip creates the jar it needs.
    """
    row = conn.execute(
        "SELECT * FROM goals WHERE archived = 0 ORDER BY id LIMIT 1"
    ).fetchone()
    if row:
        return row["id"]
    now = now_ts()
    cur = conn.execute(
        "INSERT INTO goals (name, target, created_at) VALUES (?, 0, ?)",
        (DEFAULT_GOAL_NAME, now),
    )
    return cur.lastrowid


def check_goal_done(conn, goal_id):
    """Award the completion bonus once, the first time a target is reached."""
    row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if not row or row["target"] <= 0 or row["done_at"]:
        return False
    if goal_saved(conn, goal_id) >= row["target"]:
        conn.execute("UPDATE goals SET done_at = ? WHERE id = ?", (now_ts(), goal_id))
        award_xp(conn, GOAL_DONE_XP)
        return True
    return False


def add_deposit(conn, goal_id, amount, source, want_id=None, note=""):
    conn.execute(
        "INSERT INTO deposits (goal_id, amount, source, want_id, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (goal_id, amount, source, want_id, note, now_ts()),
    )
    return check_goal_done(conn, goal_id)


# --- stats ------------------------------------------------------------
def hourly_rate(conn):
    """Paise earned per hour, or 0 if the profile doesn't say.

    Used to price a want in hours of your life, which is the reframing that
    actually lands: "$400" is abstract, "most of a working day" is not.
    """
    income = get_state_int(conn, "monthly_income")     # cents per month
    hours = get_state_int(conn, "hours_per_week")
    if income <= 0 or hours <= 0:
        return 0
    return int(income * 12 / (hours * 52))


def totals(conn):
    skipped = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS n, COUNT(*) AS c "
        "FROM wants WHERE decision = 'skip'"
    ).fetchone()
    bought = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS n, COUNT(*) AS c "
        "FROM wants WHERE decision = 'buy'"
    ).fetchone()
    banked = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS n FROM deposits"
    ).fetchone()["n"]
    return {
        "skipped": skipped["n"],
        "skipped_str": fmt_minor(skipped["n"]),
        "skipped_count": skipped["c"],
        "bought": bought["n"],
        "bought_str": fmt_minor(bought["n"]),
        "bought_count": bought["c"],
        "banked": banked,
        "banked_str": fmt_minor(banked),
        # What share of the things you queued did you end up letting go? This
        # is the number that says whether the vault is working.
        "resist_rate": round(skipped["c"] / (skipped["c"] + bought["c"]), 4)
        if (skipped["c"] + bought["c"]) else None,
    }


# --- the budget -------------------------------------------------------
def want_category(data, key="category", default="general"):
    value = want_str(data, key, max_len=40, required=False, default=default) or default
    if value not in CATEGORIES:
        raise ApiError("%r isn't one of the categories" % (value,))
    return value


def want_choice(data, key, choices, default):
    value = want_str(data, key, max_len=20, required=False, default=default) or default
    if value not in choices:
        raise ApiError("%s must be one of: %s" % (key, ", ".join(choices)))
    return value


def want_days(data, key="days", default=FORECAST_DEFAULT_DAYS):
    raw = data.get(key)
    if raw in (None, ""):
        return default
    days = int(as_number(raw))
    if not 1 <= days <= FORECAST_MAX_DAYS:
        raise ApiError("days has to be between 1 and %d" % FORECAST_MAX_DAYS)
    return days


def expense_row(row):
    return {
        "id": row["id"], "name": row["name"], "amount": row["amount"],
        "amount_str": fmt_minor(row["amount"]), "category": row["category"],
        "note": row["note"], "spent_on": row["spent_on"],
        "want_id": row["want_id"], "commitment_id": row["commitment_id"],
    }


def commitment_row(row, today=None):
    today = today or today_str()
    return {
        "id": row["id"], "name": row["name"], "amount": row["amount"],
        "amount_str": fmt_minor(row["amount"]), "kind": row["kind"],
        "cadence": row["cadence"], "category": row["category"],
        "anchor": row["anchor"], "next_due": row["next_due"], "note": row["note"],
        "active": bool(row["active"]),
        "overdue": bool(row["active"]) and row["next_due"] < today,
        "days_away": (date.fromisoformat(row["next_due"])
                      - date.fromisoformat(today)).days,
    }


def month_spend(conn, key):
    """{category: cents} actually spent in one month."""
    first, last = month_bounds(key)
    return {r["category"]: r["n"] for r in conn.execute(
        "SELECT category, COALESCE(SUM(amount), 0) AS n FROM expenses "
        "WHERE spent_on BETWEEN ? AND ? GROUP BY category", (first, last))}


def budget_summary(conn, key):
    """Caps against actual spending for one month.

    Only categories with a cap or with spending are returned - listing every
    category in CATEGORIES would bury the four you actually use under nine
    empty rows.
    """
    spent = month_spend(conn, key)
    caps = {r["category"]: r["amount"] for r in
            conn.execute("SELECT category, amount FROM budgets")}
    rows = []
    for category in sorted(set(spent) | set(caps)):
        cap = caps.get(category, 0)
        used = spent.get(category, 0)
        rows.append({
            "category": category,
            "cap": cap, "cap_str": fmt_minor(cap),
            "spent": used, "spent_str": fmt_minor(used),
            "left": cap - used if cap else 0,
            "left_str": fmt_minor(cap - used) if cap else "",
            "over": bool(cap) and used > cap,
            # Only meaningful against a cap; the client uses it for the bar.
            "pct": round(min(used / cap, 2.0), 4) if cap else None,
        })
    rows.sort(key=lambda r: (-r["spent"], r["category"]))
    total_cap = sum(caps.values())
    total_spent = sum(spent.values())
    return {
        "month": key,
        "rows": rows,
        "total_cap": total_cap, "total_cap_str": fmt_minor(total_cap),
        "total_spent": total_spent, "total_spent_str": fmt_minor(total_spent),
        "total_left": total_cap - total_spent,
        "total_left_str": fmt_minor(total_cap - total_spent),
        "uncapped_spend": fmt_minor(
            sum(v for k, v in spent.items() if not caps.get(k))),
    }


def daily_run_rate(conn, today=None, window=60):
    """Average daily spend on things that were nobody's plan, over `window` days.

    Expenses linked to a commitment are excluded: those are already counted
    exactly, on their own dates, by the forecast. Counting them here as well
    would charge every bill twice.
    """
    today = today or today_str()
    start = day_before(today, window - 1)
    row = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS n FROM expenses "
        "WHERE commitment_id IS NULL AND spent_on BETWEEN ? AND ?",
        (start, today),
    ).fetchone()
    return int(row["n"] / window)


def forecast(conn, days=None, today=None):
    """What the balance does over the next `days`, day by day.

    Three inputs: the balance you last told it, the commitments that fall in
    the window, and a flat run-rate for everything else. The run-rate is the
    weak one and is reported separately so it can be disbelieved on its own.
    """
    days = FORECAST_DEFAULT_DAYS if days is None else days
    today = today or today_str()
    end = (date.fromisoformat(today) + timedelta(days=days)).isoformat()

    events = []
    for row in conn.execute(
            "SELECT * FROM commitments WHERE active = 1 ORDER BY next_due"):
        # An overdue bill is still money that has to leave, so the window
        # starts at the earlier of today and what it is still waiting on.
        start = min(today, row["next_due"])
        for when in occurrences_between(row["anchor"], row["cadence"], start, end):
            if when < row["next_due"]:
                continue          # already paid; next_due is the receipt
            events.append({
                "date": when, "name": row["name"], "amount": row["amount"],
                "amount_str": fmt_minor(row["amount"]), "kind": row["kind"],
                "category": row["category"], "commitment_id": row["id"],
                "overdue": when < today,
            })
    events.sort(key=lambda e: (e["date"], e["name"]))

    income = sum(e["amount"] for e in events if e["kind"] == "income")
    bills = sum(e["amount"] for e in events if e["kind"] == "bill")
    rate = daily_run_rate(conn, today)
    discretionary = rate * days

    balance = get_state_int(conn, "balance")
    # Walk the window so the low point is a real date and not an end-of-window
    # guess. Running out on the 23rd and recovering on the 28th is exactly the
    # thing a single end balance hides.
    running = balance
    by_date = {}
    for event in events:
        by_date.setdefault(event["date"], []).append(event)
    low = {"date": today, "balance": balance}
    curve = []
    for offset in range(days + 1):
        when = (date.fromisoformat(today) + timedelta(days=offset)).isoformat()
        for event in by_date.get(when, ()):
            running += event["amount"] if event["kind"] == "income" else -event["amount"]
        running -= rate
        if running < low["balance"]:
            low = {"date": when, "balance": running}
        curve.append({"date": when, "balance": running})

    projected = balance + income - bills - discretionary
    return {
        "days": days,
        "today": today,
        "balance": balance, "balance_str": fmt_minor(balance),
        "balance_at": get_state(conn, "balance_at", ""),
        "income": income, "income_str": fmt_minor(income),
        "bills": bills, "bills_str": fmt_minor(bills),
        "run_rate": rate, "run_rate_str": fmt_minor(rate),
        "discretionary": discretionary, "discretionary_str": fmt_minor(discretionary),
        "projected": projected, "projected_str": fmt_minor(projected),
        "low": {**low, "balance_str": fmt_minor(low["balance"])},
        "goes_negative": low["balance"] < 0,
        "events": events[:80],
        "curve": curve,
    }


def safe_to_spend(conn, today=None):
    """What is genuinely free between now and the end of the month.

    Balance, plus income still coming, minus bills still due, minus what the
    capped categories still have room to absorb. That last term is why this is
    not just "balance minus bills": a food budget with $200 left in it is money
    already spoken for, even though nothing has taken it yet.
    """
    today = today or today_str()
    _, last = month_bounds(month_key(today))
    days_left = (date.fromisoformat(last) - date.fromisoformat(today)).days + 1

    income = bills = 0
    for row in conn.execute("SELECT * FROM commitments WHERE active = 1"):
        start = min(today, row["next_due"])
        for when in occurrences_between(row["anchor"], row["cadence"], start, last):
            if when < row["next_due"]:
                continue
            if row["kind"] == "income":
                income += row["amount"]
            else:
                bills += row["amount"]

    summary = budget_summary(conn, month_key(today))
    committed_budget = sum(max(0, r["left"]) for r in summary["rows"] if r["cap"])
    balance = get_state_int(conn, "balance")
    free = balance + income - bills - committed_budget
    return {
        "amount": free, "amount_str": fmt_minor(free),
        "days_left": days_left,
        "per_day": int(free / days_left) if days_left > 0 else 0,
        "per_day_str": fmt_minor(int(free / days_left)) if days_left > 0 else "0.00",
        "balance": balance, "balance_str": fmt_minor(balance),
        "income_due": income, "income_due_str": fmt_minor(income),
        "bills_due": bills, "bills_due_str": fmt_minor(bills),
        "budget_reserved": committed_budget,
        "budget_reserved_str": fmt_minor(committed_budget),
        "has_balance": bool(get_state(conn, "balance_at")),
    }


# --- API: auth --------------------------------------------------------
def api_signup(handler, data):
    if locked_out(handler.client_ip()):
        raise ApiError("Too many attempts. Try again in a few minutes.", 429)
    username = want_str(data, "username", max_len=20).lower()
    password = data.get("password") or ""
    if not valid_username(username):
        raise ApiError("Username must be 3-20 characters: a-z, 0-9, - and _")
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise ApiError("Password must be at least %d characters" % MIN_PASSWORD)
    error = create_user(username, password)
    if error:
        raise ApiError(error, 403)
    handler.set_session(username)
    return {"username": username}


def api_login(handler, data):
    ip = handler.client_ip()
    if locked_out(ip):
        raise ApiError("Too many attempts. Try again in a few minutes.", 429)
    username = want_str(data, "username", max_len=20).lower()
    password = data.get("password") or ""
    if not isinstance(password, str) or not check_password(username, password):
        note_failure(ip)
        raise ApiError("Wrong username or password", 401)
    clear_failures(ip)
    handler.set_session(username)
    return {"username": username}


def api_logout(handler, data):
    drop_session(handler.token)
    handler.clear_session()
    return {"ok": True}


def api_claimed(handler, data):
    """Does an account exist yet? The login page needs to know which form to show."""
    return {"claimed": bool(load_users()) and not OPEN_SIGNUP}


# --- API: the dashboard -----------------------------------------------
def api_me(handler, data):
    conn = handler.conn
    today = today_str()
    row = conn.execute("SELECT * FROM days WHERE day = ?", (today,)).fetchone()
    ripe_count = conn.execute(
        "SELECT COUNT(*) AS n FROM wants WHERE decision IS NULL AND ripe_at <= ?",
        (now_ts(),),
    ).fetchone()["n"]
    waiting_count = conn.execute(
        "SELECT COUNT(*) AS n FROM wants WHERE decision IS NULL AND ripe_at > ?",
        (now_ts(),),
    ).fetchone()["n"]
    return {
        "username": handler.user,
        "symbol": CURRENCY_SYMBOL,
        "today": today,
        "checked_in": row["status"] if row else None,
        "streak": streak_length(conn, today),
        "freezes": freezes_held(conn),
        "freeze_every": FREEZE_EVERY,
        "ripe_count": ripe_count,
        "waiting_count": waiting_count,
        "hourly_rate": hourly_rate(conn),
        "monthly_income": get_state_int(conn, "monthly_income"),
        "hours_per_week": get_state_int(conn, "hours_per_week"),
        "categories": CATEGORIES,
        "extend_choices": list(EXTEND_CHOICES),
        "auto_skip_days": AUTO_SKIP_DAYS,
        "totals": totals(conn),
        "cadences": list(CADENCES),
        "commitment_kinds": list(COMMITMENT_KINDS),
        # Drives the dot on the Money tab: a bill you have not paid is the one
        # thing in here with a deadline attached.
        "due_soon": conn.execute(
            "SELECT COUNT(*) AS n FROM commitments WHERE active = 1 AND kind = 'bill' "
            "AND next_due <= ?", ((date.fromisoformat(today) + timedelta(days=3))
                                  .isoformat(),)).fetchone()["n"],
        **level_block(conn),
    }


# --- API: the vault ---------------------------------------------------
def api_list_wants(handler, data):
    conn = handler.conn
    now = now_ts()
    open_rows = conn.execute(
        "SELECT * FROM wants WHERE decision IS NULL ORDER BY ripe_at"
    ).fetchall()
    decided = conn.execute(
        "SELECT * FROM wants WHERE decision IS NOT NULL "
        "ORDER BY decided_at DESC LIMIT 100"
    ).fetchall()
    return {
        "ripe": [want_row(r, now) for r in open_rows if r["ripe_at"] <= now],
        "waiting": [want_row(r, now) for r in open_rows if r["ripe_at"] > now],
        "decided": [want_row(r, now) for r in decided],
    }


def api_add_want(handler, data):
    conn = handler.conn
    name = want_str(data, "name", max_len=120)
    amount = want_amount(data)
    url = want_url(data)
    note = want_str(data, "note", max_len=500, required=False)
    category = want_str(data, "category", max_len=30, required=False) or "general"
    if category not in CATEGORIES:
        category = "general"
    goal_id = want_int_id(data, "goal_id", required=False)
    if goal_id is not None:
        find_goal(conn, goal_id)

    hours = wait_hours_for(amount)
    # A caller may ask for a longer wait up front, never a shorter one.
    asked = data.get("wait_hours")
    if asked is not None:
        asked = want_int_id(data, "wait_hours")
        if asked in EXTEND_CHOICES and asked > hours:
            hours = asked

    now = now_ts()
    cur = conn.execute(
        "INSERT INTO wants (name, amount, url, note, category, goal_id, "
        "created_at, ripe_at, wait_hours) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, amount, url, note, category, goal_id, now, now + hours * 3600, hours),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM wants WHERE id = ?", (cur.lastrowid,)).fetchone()
    return {"want": want_row(row), "rate": hourly_rate(conn)}


def api_extend_want(handler, data, want_id):
    """Make a wait longer. There is deliberately no way to make one shorter."""
    conn = handler.conn
    row = open_want(conn, want_id)
    hours = want_int_id(data, "wait_hours")
    if hours not in EXTEND_CHOICES:
        raise ApiError("That isn't one of the wait lengths")
    if hours <= row["wait_hours"]:
        raise ApiError("A wait can only be made longer, never shorter")
    ripe_at = row["created_at"] + hours * 3600
    conn.execute(
        "UPDATE wants SET wait_hours = ?, ripe_at = ? WHERE id = ?",
        (hours, ripe_at, want_id),
    )
    conn.commit()
    return {"want": want_row(conn.execute(
        "SELECT * FROM wants WHERE id = ?", (want_id,)).fetchone())}


def api_decide_want(handler, data, want_id):
    """Skip it, buy it, or take it back out of the vault.

    Skipping is the only one that scores, and it is refused while the item is
    still cooling - claiming the reward early would hollow out the whole
    mechanism. Buying is always allowed: the app is not a lock, and pretending
    otherwise just gets it worked around.
    """
    conn = handler.conn
    row = open_want(conn, want_id)
    decision = want_str(data, "decision", max_len=10)
    if decision not in ("skip", "buy", "removed"):
        raise ApiError("Unknown decision %r" % decision)
    now = now_ts()
    if decision == "skip" and row["ripe_at"] > now:
        raise ApiError("That one is still cooling off - the wait is the point")

    conn.execute(
        "UPDATE wants SET decision = ?, decided_at = ? WHERE id = ?",
        (decision, now, want_id),
    )

    result = {"decision": decision, "xp_gained": 0, "banked": False,
              "goal_done": False, "logged": False}
    if decision == "buy":
        # Buying is the one decision that moves real money, so it is also the
        # only one the tracker needs to hear about. Logged by default and
        # opted out of with log=false: a purchase you have to remember to
        # record twice is a purchase that quietly goes missing from the month.
        #
        # Dated today rather than when the want was created - the wait can be a
        # week long, and the month it belongs to is the month you paid.
        if data.get("log", True):
            conn.execute(
                "INSERT INTO expenses (name, amount, category, note, spent_on, "
                "want_id, commitment_id, created_at) VALUES (?, ?, ?, '', ?, ?, NULL, ?)",
                (row["name"], row["amount"], row["category"], today_str(),
                 want_id, now),
            )
            result["logged"] = True
    if decision == "skip":
        gained = skip_xp(row["amount"])
        award_xp(conn, gained)
        result["xp_gained"] = gained
        # Skipping scores immediately; moving the money is a separate, opt-in
        # act. See "Two kinds of money" in the README - conflating them would
        # make the goal bars a wish list rather than a balance.
        if data.get("bank"):
            goal_id = row["goal_id"] or want_int_id(data, "goal_id", required=False) \
                or default_goal(conn)
            find_goal(conn, goal_id)
            result["goal_done"] = add_deposit(
                conn, goal_id, row["amount"], "skip", want_id, row["name"])
            award_xp(conn, deposit_xp(row["amount"]))
            result["banked"] = True
            result["goal_id"] = goal_id
    conn.commit()
    result.update(level_block(conn))
    result["totals"] = totals(conn)
    return result


def api_delete_want(handler, data, want_id):
    """Only for a decision you already made - an open want has to be decided."""
    conn = handler.conn
    row = conn.execute("SELECT * FROM wants WHERE id = ?", (want_id,)).fetchone()
    if not row:
        raise ApiError("That item isn't in your vault", 404)
    if row["decision"] is None:
        raise ApiError("Decide it first - skip it, buy it, or take it out")
    if row["decision"] == "skip":
        raise ApiError("Skips stay on the record. That total is the point.")
    conn.execute("DELETE FROM wants WHERE id = ?", (want_id,))
    conn.commit()
    return {"ok": True}


# --- API: goals -------------------------------------------------------
def api_list_goals(handler, data):
    conn = handler.conn
    rows = conn.execute(
        "SELECT * FROM goals ORDER BY archived, id"
    ).fetchall()
    return {"goals": [goal_row(conn, r) for r in rows]}


def api_add_goal(handler, data):
    conn = handler.conn
    name = want_str(data, "name", max_len=80)
    target = to_minor(data.get("target") or 0)
    if target < 0:
        raise ApiError("A target can't be negative")
    deadline = want_date(data, "deadline")
    cur = conn.execute(
        "INSERT INTO goals (name, target, deadline, created_at) VALUES (?, ?, ?, ?)",
        (name, target, deadline, now_ts()),
    )
    conn.commit()
    return {"goal": goal_row(conn, find_goal(conn, cur.lastrowid))}


def api_update_goal(handler, data, goal_id):
    conn = handler.conn
    row = find_goal(conn, goal_id)
    name = want_str(data, "name", max_len=80, required=False) or row["name"]
    target = to_minor(data["target"]) if "target" in data else row["target"]
    if target < 0:
        raise ApiError("A target can't be negative")
    deadline = want_date(data, "deadline") if "deadline" in data else row["deadline"]
    archived = 1 if data.get("archived") else 0 if "archived" in data else row["archived"]
    conn.execute(
        "UPDATE goals SET name = ?, target = ?, deadline = ?, archived = ? WHERE id = ?",
        (name, target, deadline, archived, goal_id),
    )
    check_goal_done(conn, goal_id)
    conn.commit()
    return {"goal": goal_row(conn, find_goal(conn, goal_id))}


def api_delete_goal(handler, data, goal_id):
    conn = handler.conn
    find_goal(conn, goal_id)
    conn.execute("DELETE FROM goals WHERE id = ?", (goal_id,))
    conn.commit()
    return {"ok": True}


def api_goal_deposits(handler, data, goal_id):
    conn = handler.conn
    find_goal(conn, goal_id)
    rows = conn.execute(
        "SELECT d.*, w.name AS want_name FROM deposits d "
        "LEFT JOIN wants w ON w.id = d.want_id "
        "WHERE d.goal_id = ? ORDER BY d.created_at DESC, d.id DESC LIMIT 200",
        (goal_id,),
    ).fetchall()
    return {"deposits": [
        {"id": r["id"], "amount": r["amount"], "amount_str": fmt_minor(r["amount"]),
         "source": r["source"], "note": r["note"] or r["want_name"] or "",
         "created_at": r["created_at"]}
        for r in rows
    ]}


def api_add_deposit(handler, data, goal_id):
    """Money you actually moved. Negative is allowed - you can raid a jar."""
    conn = handler.conn
    find_goal(conn, goal_id)
    amount = to_minor(data.get("amount"))
    if amount == 0:
        raise ApiError("Amount has to be more than zero")
    if abs(amount) > MAX_AMOUNT:
        raise ApiError("That amount is too large")
    note = want_str(data, "note", max_len=200, required=False)
    done = add_deposit(conn, goal_id, amount, "manual", None, note)
    if amount > 0:
        award_xp(conn, deposit_xp(amount))
    conn.commit()
    return {"goal": goal_row(conn, find_goal(conn, goal_id)),
            "goal_done": done, **level_block(conn)}


# --- API: the daily check-in ------------------------------------------
def api_check_in(handler, data):
    """Today's answer: did you spend on anything you didn't need?

    Only today can be answered. Backfilling yesterday would make the streak a
    thing you edit rather than a thing you did, and the number would stop
    meaning anything the first time it was convenient.
    """
    conn = handler.conn
    status = want_str(data, "status", max_len=10)
    if status not in ("clean", "slip"):
        raise ApiError("Unknown status %r" % status)
    today = today_str()
    existing = conn.execute("SELECT * FROM days WHERE day = ?", (today,)).fetchone()
    if existing:
        raise ApiError("You already checked in today")

    amount = to_minor(data.get("amount") or 0) if status == "slip" else 0
    if amount < 0:
        raise ApiError("Amount can't be negative")
    note = want_str(data, "note", max_len=300, required=False)
    conn.execute(
        "INSERT INTO days (day, status, amount, note, created_at) VALUES (?, ?, ?, ?, ?)",
        (today, status, amount, note, now_ts()),
    )
    award_xp(conn, CLEAN_DAY_XP if status == "clean" else SLIP_XP)
    conn.commit()
    return {
        "day": today,
        "status": status,
        "streak": streak_length(conn, today),
        "freezes": freezes_held(conn),
        "xp_gained": CLEAN_DAY_XP if status == "clean" else SLIP_XP,
        **level_block(conn),
    }


def api_history(handler, data):
    conn = handler.conn
    rows = conn.execute(
        "SELECT * FROM days ORDER BY day DESC LIMIT 120"
    ).fetchall()
    return {
        "days": [
            {"day": r["day"], "status": r["status"], "amount": r["amount"],
             "amount_str": fmt_minor(r["amount"]), "note": r["note"]}
            for r in rows
        ],
        "streak": streak_length(conn),
        "freezes": freezes_held(conn),
    }


# --- API: profile -----------------------------------------------------
def api_profile(handler, data):
    """Monthly income and working hours, used only to price wants in hours."""
    conn = handler.conn
    if "monthly_income" in data:
        income = to_minor(data.get("monthly_income") or 0)
        if income < 0:
            raise ApiError("Income can't be negative")
        set_state(conn, "monthly_income", income)
    if "hours_per_week" in data:
        hours = int(as_number(data.get("hours_per_week") or 0))
        if not 0 <= hours <= 168:
            raise ApiError("Hours a week has to be between 0 and 168")
        set_state(conn, "hours_per_week", hours)
    conn.commit()
    return {"hourly_rate": hourly_rate(conn),
            "monthly_income": get_state_int(conn, "monthly_income"),
            "hours_per_week": get_state_int(conn, "hours_per_week")}


def api_stats(handler, data):
    """The numbers the "You" tab shows. Read-only, all derived."""
    conn = handler.conn
    by_category = conn.execute(
        "SELECT category, decision, COUNT(*) AS c, SUM(amount) AS n FROM wants "
        "WHERE decision IN ('skip', 'buy') GROUP BY category, decision"
    ).fetchall()
    cats = {}
    for r in by_category:
        entry = cats.setdefault(r["category"], {"category": r["category"],
                                                "skipped": 0, "bought": 0})
        entry["skipped" if r["decision"] == "skip" else "bought"] += r["n"]

    day_counts = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM days GROUP BY status")}
    best = 0
    run = 0
    for r in conn.execute("SELECT status FROM days ORDER BY day"):
        if r["status"] in ("clean", "frozen"):
            run += 1 if r["status"] == "clean" else 0
            best = max(best, run)
        else:
            run = 0

    return {
        "totals": totals(conn),
        "streak": streak_length(conn),
        "best_streak": best,
        "freezes": freezes_held(conn),
        "clean_days": day_counts.get("clean", 0),
        "slip_days": day_counts.get("slip", 0),
        "missed_days": day_counts.get("missed", 0),
        "frozen_days": day_counts.get("frozen", 0),
        "categories": sorted(cats.values(), key=lambda c: -(c["skipped"] + c["bought"])),
        "hourly_rate": hourly_rate(conn),
        **level_block(conn),
    }


# --- API: the budget --------------------------------------------------
def want_spent_on(data, key="spent_on", today=None):
    """The date an expense happened. Never in the future.

    Money you have not spent yet is a commitment, not an expense. Keeping the
    boundary at the date means a monthly total is answerable - "what did August
    cost" cannot include a purchase pencilled in for September.
    """
    today = today or today_str()
    when = want_date(data, key) or today
    if when > today:
        raise ApiError("An expense can't be in the future - add it as a bill instead")
    if when < "2000-01-01":
        raise ApiError("That date is too far back")
    return when


def api_list_expenses(handler, data):
    conn = handler.conn
    key = want_str(data, "month", max_len=7, required=False) or month_key(today_str())
    first, last = month_bounds(key)
    rows = conn.execute(
        "SELECT * FROM expenses WHERE spent_on BETWEEN ? AND ? "
        "ORDER BY spent_on DESC, id DESC LIMIT 500", (first, last)).fetchall()
    total = sum(r["amount"] for r in rows)
    return {
        "month": key,
        "expenses": [expense_row(r) for r in rows],
        "total": total, "total_str": fmt_minor(total),
        "count": len(rows),
    }


def api_add_expense(handler, data):
    conn = handler.conn
    name = want_str(data, "name", max_len=120)
    amount = want_amount(data)
    category = want_category(data)
    note = want_str(data, "note", max_len=500, required=False)
    spent_on = want_spent_on(data)
    want_id = want_int_id(data, "want_id", required=False)
    if want_id is not None and not conn.execute(
            "SELECT 1 FROM wants WHERE id = ?", (want_id,)).fetchone():
        raise ApiError("No such want", 404)
    cur = conn.execute(
        "INSERT INTO expenses (name, amount, category, note, spent_on, want_id, "
        "commitment_id, created_at) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
        (name, amount, category, note, spent_on, want_id, now_ts()))
    conn.commit()
    row = conn.execute("SELECT * FROM expenses WHERE id = ?", (cur.lastrowid,)).fetchone()
    return {"expense": expense_row(row), "budget": budget_summary(conn, month_key(spent_on))}


def api_update_expense(handler, data, expense_id):
    conn = handler.conn
    row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if not row:
        raise ApiError("No such expense", 404)
    name = want_str(data, "name", max_len=120, required=False, default=row["name"])
    amount = want_amount(data) if "amount" in data else row["amount"]
    category = want_category(data, default=row["category"]) if "category" in data else row["category"]
    note = want_str(data, "note", max_len=500, required=False, default=row["note"])
    spent_on = want_spent_on(data) if data.get("spent_on") else row["spent_on"]
    conn.execute(
        "UPDATE expenses SET name = ?, amount = ?, category = ?, note = ?, spent_on = ? "
        "WHERE id = ?", (name, amount, category, note, spent_on, expense_id))
    conn.commit()
    row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    return {"expense": expense_row(row), "budget": budget_summary(conn, month_key(spent_on))}


def api_delete_expense(handler, data, expense_id):
    conn = handler.conn
    row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if not row:
        raise ApiError("No such expense", 404)
    conn.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))
    conn.commit()
    return {"ok": True, "budget": budget_summary(conn, month_key(row["spent_on"]))}


def api_budget(handler, data):
    conn = handler.conn
    key = want_str(data, "month", max_len=7, required=False) or month_key(today_str())
    month_bounds(key)                      # validates the shape before anything else
    return {
        "budget": budget_summary(conn, key),
        "safe": safe_to_spend(conn),
        "categories": CATEGORIES,
    }


def api_set_budget(handler, data):
    """Set a monthly cap. An amount of zero removes it rather than storing a
    cap of nothing, which would read as "spend nothing" on every bar."""
    conn = handler.conn
    category = want_category(data)
    amount = to_minor(data.get("amount") or 0)
    if amount < 0:
        raise ApiError("A budget can't be negative")
    if amount == 0:
        conn.execute("DELETE FROM budgets WHERE category = ?", (category,))
    else:
        conn.execute(
            "INSERT INTO budgets (category, amount, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(category) DO UPDATE SET amount = excluded.amount",
            (category, amount, now_ts()))
    conn.commit()
    return {"budget": budget_summary(conn, month_key(today_str())),
            "safe": safe_to_spend(conn)}


def api_list_commitments(handler, data):
    conn = handler.conn
    today = today_str()
    rows = conn.execute(
        "SELECT * FROM commitments ORDER BY active DESC, next_due").fetchall()
    items = [commitment_row(r, today) for r in rows]
    monthly_bills = sum(
        r["amount"] for r in rows
        if r["active"] and r["kind"] == "bill" and r["cadence"] == "monthly")
    monthly_income = sum(
        r["amount"] for r in rows
        if r["active"] and r["kind"] == "income" and r["cadence"] == "monthly")
    return {
        "commitments": items,
        "overdue": [c for c in items if c["overdue"]],
        "monthly_bills": monthly_bills, "monthly_bills_str": fmt_minor(monthly_bills),
        "monthly_income": monthly_income, "monthly_income_str": fmt_minor(monthly_income),
        "cadences": list(CADENCES), "kinds": list(COMMITMENT_KINDS),
    }


def api_add_commitment(handler, data):
    conn = handler.conn
    name = want_str(data, "name", max_len=120)
    amount = want_amount(data)
    kind = want_choice(data, "kind", COMMITMENT_KINDS, "bill")
    cadence = want_choice(data, "cadence", CADENCES, "monthly")
    category = want_category(data, default="bills" if kind == "bill" else "general")
    note = want_str(data, "note", max_len=500, required=False)
    due = want_date(data, "next_due") or today_str()
    if due < "2000-01-01":
        raise ApiError("That date is too far back")
    cur = conn.execute(
        "INSERT INTO commitments (name, amount, kind, cadence, category, anchor, "
        "next_due, note, active, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
        (name, amount, kind, cadence, category, due, due, note, now_ts()))
    conn.commit()
    row = conn.execute("SELECT * FROM commitments WHERE id = ?",
                       (cur.lastrowid,)).fetchone()
    return {"commitment": commitment_row(row)}


def api_update_commitment(handler, data, commitment_id):
    conn = handler.conn
    row = conn.execute("SELECT * FROM commitments WHERE id = ?",
                       (commitment_id,)).fetchone()
    if not row:
        raise ApiError("No such bill", 404)
    name = want_str(data, "name", max_len=120, required=False, default=row["name"])
    amount = want_amount(data) if "amount" in data else row["amount"]
    kind = want_choice(data, "kind", COMMITMENT_KINDS, row["kind"])
    cadence = want_choice(data, "cadence", CADENCES, row["cadence"])
    category = want_category(data, default=row["category"])
    note = want_str(data, "note", max_len=500, required=False, default=row["note"])
    active = 1 if data.get("active", bool(row["active"])) else 0
    # Moving the date moves the whole series: the anchor is what every later
    # occurrence is counted from, so leaving it behind would keep rent landing
    # on the old day forever.
    anchor = row["anchor"]
    due = row["next_due"]
    if data.get("next_due"):
        due = want_date(data, "next_due")
        anchor = due
    conn.execute(
        "UPDATE commitments SET name = ?, amount = ?, kind = ?, cadence = ?, "
        "category = ?, anchor = ?, next_due = ?, note = ?, active = ? WHERE id = ?",
        (name, amount, kind, cadence, category, anchor, due, note, active, commitment_id))
    conn.commit()
    row = conn.execute("SELECT * FROM commitments WHERE id = ?",
                       (commitment_id,)).fetchone()
    return {"commitment": commitment_row(row)}


def api_delete_commitment(handler, data, commitment_id):
    conn = handler.conn
    if not conn.execute("SELECT 1 FROM commitments WHERE id = ?",
                        (commitment_id,)).fetchone():
        raise ApiError("No such bill", 404)
    # The expenses it already produced stay, with commitment_id nulled by the
    # foreign key. Deleting a subscription should not rewrite what it cost you.
    conn.execute("DELETE FROM commitments WHERE id = ?", (commitment_id,))
    conn.commit()
    return {"ok": True}


def api_pay_commitment(handler, data, commitment_id):
    """Mark this occurrence settled and roll the date forward.

    A bill logs a real expense dated the day it was due, so the month it
    belongs to is the month it lands in even when you pay it late. Income only
    moves the date - save has no ledger of money arriving, and inventing one
    here would make `total_spent` answerable but nothing else.
    """
    conn = handler.conn
    row = conn.execute("SELECT * FROM commitments WHERE id = ?",
                       (commitment_id,)).fetchone()
    if not row:
        raise ApiError("No such bill", 404)
    if not row["active"]:
        raise ApiError("That one is already finished")

    settled = row["next_due"]
    expense = None
    if row["kind"] == "bill":
        cur = conn.execute(
            "INSERT INTO expenses (name, amount, category, note, spent_on, want_id, "
            "commitment_id, created_at) VALUES (?, ?, ?, '', ?, NULL, ?, ?)",
            (row["name"], row["amount"], row["category"], settled,
             commitment_id, now_ts()))
        expense = conn.execute("SELECT * FROM expenses WHERE id = ?",
                               (cur.lastrowid,)).fetchone()

    nxt = advance_due(row["anchor"], row["cadence"], settled)
    if nxt is None:
        conn.execute("UPDATE commitments SET active = 0 WHERE id = ?", (commitment_id,))
    else:
        conn.execute("UPDATE commitments SET next_due = ? WHERE id = ?",
                     (nxt, commitment_id))
    conn.commit()
    row = conn.execute("SELECT * FROM commitments WHERE id = ?",
                       (commitment_id,)).fetchone()
    return {
        "commitment": commitment_row(row),
        "settled": settled,
        "expense": expense_row(expense) if expense else None,
        "budget": budget_summary(conn, month_key(settled)),
    }


def api_forecast(handler, data):
    conn = handler.conn
    return forecast(conn, want_days(data))


def api_balance(handler, data):
    """What is in the account right now, and when you last said so.

    Every forward-looking number in the app is anchored to this one figure, so
    it is stored with the date you gave it: a projection built on a balance
    from three weeks ago is worse than no projection, and the client says so.
    """
    conn = handler.conn
    if "balance" in data:
        balance = to_minor(data.get("balance") or 0)
        if abs(balance) > MAX_AMOUNT:
            raise ApiError("That amount is too large")
        set_state(conn, "balance", balance)
        set_state(conn, "balance_at", today_str())
        conn.commit()
    return {"safe": safe_to_spend(conn), "forecast": forecast(conn)}


def api_spend_report(handler, data):
    """Where it went, by category and by month. Read-only, all derived."""
    conn = handler.conn
    months = conn.execute(
        "SELECT substr(spent_on, 1, 7) AS month, COALESCE(SUM(amount), 0) AS n, "
        "COUNT(*) AS c FROM expenses GROUP BY month ORDER BY month DESC LIMIT 12"
    ).fetchall()
    key = month_key(today_str())
    top = conn.execute(
        "SELECT category, COALESCE(SUM(amount), 0) AS n, COUNT(*) AS c FROM expenses "
        "WHERE spent_on BETWEEN ? AND ? GROUP BY category ORDER BY n DESC",
        month_bounds(key)).fetchall()
    biggest = conn.execute(
        "SELECT * FROM expenses ORDER BY amount DESC LIMIT 5").fetchall()
    return {
        "months": [{"month": r["month"], "total": r["n"],
                    "total_str": fmt_minor(r["n"]), "count": r["c"]} for r in months],
        "this_month": [{"category": r["category"], "total": r["n"],
                        "total_str": fmt_minor(r["n"]), "count": r["c"]} for r in top],
        "biggest": [expense_row(r) for r in biggest],
        "run_rate": daily_run_rate(conn),
        "run_rate_str": fmt_minor(daily_run_rate(conn)),
    }


# Routes are matched in order. Each `(\d+)` captures a path segment and is
# passed to the handler as an int after the request body.
ROUTES = [
    ("GET", r"^/api/claimed$", api_claimed, False),
    ("POST", r"^/api/signup$", api_signup, False),
    ("POST", r"^/api/login$", api_login, False),
    ("POST", r"^/api/logout$", api_logout, False),
    ("GET", r"^/api/me$", api_me, True),
    ("GET", r"^/api/stats$", api_stats, True),
    ("POST", r"^/api/profile$", api_profile, True),
    ("GET", r"^/api/wants$", api_list_wants, True),
    ("POST", r"^/api/wants$", api_add_want, True),
    ("POST", r"^/api/wants/(\d+)/extend$", api_extend_want, True),
    ("POST", r"^/api/wants/(\d+)/decide$", api_decide_want, True),
    ("DELETE", r"^/api/wants/(\d+)$", api_delete_want, True),
    ("GET", r"^/api/goals$", api_list_goals, True),
    ("POST", r"^/api/goals$", api_add_goal, True),
    ("PATCH", r"^/api/goals/(\d+)$", api_update_goal, True),
    ("DELETE", r"^/api/goals/(\d+)$", api_delete_goal, True),
    ("GET", r"^/api/goals/(\d+)/deposits$", api_goal_deposits, True),
    ("POST", r"^/api/goals/(\d+)/deposits$", api_add_deposit, True),
    ("POST", r"^/api/checkin$", api_check_in, True),
    ("GET", r"^/api/history$", api_history, True),
    ("GET", r"^/api/expenses$", api_list_expenses, True),
    ("POST", r"^/api/expenses$", api_add_expense, True),
    ("PATCH", r"^/api/expenses/(\d+)$", api_update_expense, True),
    ("DELETE", r"^/api/expenses/(\d+)$", api_delete_expense, True),
    ("GET", r"^/api/budget$", api_budget, True),
    ("POST", r"^/api/budgets$", api_set_budget, True),
    ("GET", r"^/api/commitments$", api_list_commitments, True),
    ("POST", r"^/api/commitments$", api_add_commitment, True),
    ("PATCH", r"^/api/commitments/(\d+)$", api_update_commitment, True),
    ("DELETE", r"^/api/commitments/(\d+)$", api_delete_commitment, True),
    ("POST", r"^/api/commitments/(\d+)/paid$", api_pay_commitment, True),
    ("GET", r"^/api/forecast$", api_forecast, True),
    ("POST", r"^/api/balance$", api_balance, True),
    ("GET", r"^/api/spend$", api_spend_report, True),
]
ROUTES = [(m, re.compile(p), fn, auth) for m, p, fn, auth in ROUTES]

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/login": ("login.html", "text/html; charset=utf-8"),
    "/login.html": ("login.html", "text/html; charset=utf-8"),
    "/manifest.json": ("manifest.json", "application/json"),
    "/sw.js": ("sw.js", "application/javascript"),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "save"
    protocol_version = "HTTP/1.1"

    # set per request
    user = None
    token = None
    conn = None
    _extra_headers = ()

    def client_ip(self):
        # Behind Caddy the socket address is always the proxy, so the forwarded
        # header is the only thing distinguishing callers for rate limiting.
        # It's spoofable by anything reaching this port directly, which is why
        # the lockout is a speed bump and not the security boundary.
        forwarded = self.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return self.client_address[0]

    def set_session(self, username):
        token = new_session(username)
        self._extra_headers = [
            ("Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
             % (SESSION_COOKIE, token, SESSION_TTL)),
        ]

    def clear_session(self):
        self._extra_headers = [
            ("Set-Cookie", "%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0" % SESSION_COOKIE),
        ]

    def read_session(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get(SESSION_COOKIE)
        self.token = morsel.value if morsel else None
        self.user = session_user(self.token)

    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in self._extra_headers:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_file(self, filename, content_type):
        path = os.path.join(HERE, filename)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error_page(404, "Not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error_page(self, status, message):
        body = ("<!doctype html><meta charset=utf-8><title>%d</title>"
                "<style>body{background:#16161d;color:#dcd7ba;font-family:ui-monospace,monospace;"
                "display:grid;place-items:center;height:100vh;margin:0}</style><p>%s</p>"
                % (status, message)).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY_SIZE:
            raise ApiError("That request is too large", 413)
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError("Body wasn't valid JSON")
        if not isinstance(data, dict):
            raise ApiError("Body must be a JSON object")
        return data

    def handle_request(self, method):
        self._extra_headers = ()
        path = urlparse(self.path).path
        self.read_session()

        if path.startswith("/api/"):
            self.handle_api(method, path)
            return

        if method != "GET":
            self.send_error_page(405, "Method not allowed")
            return

        # Everything that isn't the API is the app shell, and a visitor without
        # a session gets the login page instead - no vault contents are ever
        # part of a response handed to a stranger.
        if path in STATIC:
            filename, content_type = STATIC[path]
            if filename == "index.html" and not self.user:
                filename, content_type = "login.html", "text/html; charset=utf-8"
            self.send_file(filename, content_type)
            return
        # Icons are public on purpose: the manifest and the home-screen icon
        # have to load on /login, before there is a session. The pattern
        # requires a word character before ".png" so "/icons/.." can't name a
        # directory to walk out of.
        if re.fullmatch(r"/icons/\w[\w-]*\.png", path):
            self.send_file(os.path.join("icons", os.path.basename(path)), "image/png")
            return
        self.send_error_page(404, "Not found")

    def handle_api(self, method, path):
        for route_method, pattern, fn, needs_auth in ROUTES:
            match = pattern.match(path)
            if not match or route_method != method:
                continue
            try:
                if needs_auth and not self.user:
                    raise ApiError("Please log in", 401)
                # A GET carries its arguments in the query string. Values
                # arrive as strings; want_int/want_str/want_date all cope,
                # and every handler that predates this ignores `data` anyway.
                if method in ("POST", "PATCH", "PUT"):
                    data = self.read_body()
                else:
                    data = {k: v[0] for k, v in
                            parse_qs(urlparse(self.path).query).items() if v}
                self.conn = connect(self.user if needs_auth else None)
                try:
                    if needs_auth:
                        reconcile(self.conn)
                    args = [int(g) for g in match.groups()]
                    result = fn(self, data, *args)
                finally:
                    self.conn.close()
                    self.conn = None
                self.send_json(result)
            except ApiError as exc:
                self.send_json({"error": exc.message}, exc.status)
            except Exception as exc:  # noqa: BLE001 - never leak a traceback
                import traceback
                traceback.print_exc()
                self.send_json({"error": "Something went wrong: %s" % type(exc).__name__}, 500)
            return
        self.send_json({"error": "Not found"}, 404)

    def do_HEAD(self):
        if self.path.partition("?")[0] not in ('/', '/index.html', '/login'):
            self.send_error(501, "HEAD is supported on entry routes only")
            return
        self.do_GET()

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def do_PATCH(self):
        self.handle_request("PATCH")

    def do_DELETE(self):
        self.handle_request("DELETE")

    def log_message(self, *args):
        pass


def main():
    init_db()
    print("save listening on http://%s:%d" % (HOST, PORT))
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
