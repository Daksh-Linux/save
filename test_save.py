#!/usr/bin/env python3
"""End-to-end tests for save. No dependencies - just `python3 test_save.py`.

Starts a real server on a spare port against a throwaway database and talks to
it over HTTP, so what's tested is the request path a browser actually takes
rather than a mocked stand-in.

Two things here are worth more than the rest and should never be deleted to
make a change pass:

  * the cooling-off rules. A wait that can be shortened, or a skip that scores
    before the wait is over, quietly turns this app into a to-do list.
  * the streak and freeze arithmetic. It runs on every request through
    reconcile(), it writes as it goes, and a double-spent freeze or a
    retroactively invented "missed" day is the kind of bug you only notice
    months later when the number is already wrong.

Time is simulated by reaching into the SQLite file directly and backdating
rows. Waiting three real days for a test is not an option, and faking the clock
inside the server would mean testing a code path production never runs.
"""

import http.cookiejar
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import server  # noqa: E402  - imported for the pure functions, not to run it

PASSED = 0
DB_PATH = None


def ok(message):
    global PASSED
    PASSED += 1
    print("  ok:", message)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------- http client
class Client:
    """One browser: its own cookie jar, so sessions don't leak between tests."""

    def __init__(self, base):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw)
            except json.JSONDecodeError:
                return e.code, {"error": raw[:200]}

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body if body is not None else {})

    def patch(self, path, body=None):
        return self.call("PATCH", path, body if body is not None else {})

    def delete(self, path):
        return self.call("DELETE", path)


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def backdate_want(want_id, seconds):
    """Pretend a want was created `seconds` ago and has ripened accordingly."""
    conn = db()
    with conn:
        conn.execute(
            "UPDATE wants SET created_at = created_at - ?, ripe_at = ripe_at - ? WHERE id = ?",
            (seconds, seconds, want_id))
    conn.close()


def set_days(rows):
    """Replace the check-in history wholesale. rows: [(day, status), ...]"""
    conn = db()
    with conn:
        conn.execute("DELETE FROM days")
        for day, status in rows:
            conn.execute(
                "INSERT INTO days (day, status, created_at) VALUES (?, ?, 0)",
                (day, status))
    conn.close()


def set_state(key, value):
    conn = db()
    with conn:
        conn.execute("INSERT INTO state (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, str(value)))
    conn.close()


def get_state(key):
    conn = db()
    row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else None


def days_ago(n):
    from datetime import timedelta
    return (server.datetime.now(server.LOCAL_TZ).date() - timedelta(days=n)).isoformat()


# ---------------------------------------------------------------- unit checks
def test_money():
    assert server.to_minor("12.34") == 1234
    assert server.to_minor(12.34) == 1234
    assert server.to_minor(0.1) + server.to_minor(0.2) == server.to_minor(0.3)
    ok("dollars convert to whole cents, and 0.1 + 0.2 is exactly 0.3")

    assert server.fmt_minor(1234) == "12.34"
    assert server.fmt_minor(0) == "0.00"
    assert server.fmt_minor(5) == "0.05"
    ok("cents format back to two decimal places")

    for bad in [float("nan"), float("inf"), "abc", None, {}, [], True]:
        try:
            server.to_minor(bad)
        except server.ApiError:
            continue
        raise AssertionError("to_minor accepted %r" % (bad,))
    ok("to_minor rejects nan, inf, text, null, containers and booleans")


def test_wait_ladder():
    assert server.wait_hours_for(server.to_minor(1)) == 12
    assert server.wait_hours_for(server.to_minor(24.99)) == 12
    assert server.wait_hours_for(server.to_minor(25)) == 24
    assert server.wait_hours_for(server.to_minor(99.99)) == 24
    assert server.wait_hours_for(server.to_minor(100)) == 72
    assert server.wait_hours_for(server.to_minor(499.99)) == 72
    assert server.wait_hours_for(server.to_minor(500)) == 168
    assert server.wait_hours_for(server.to_minor(25_000)) == 168
    ok("the cooling ladder puts every amount in the right tier, boundaries included")

    prev = 0
    for ceiling, hours in server.COOL_TIERS:
        assert hours >= prev, "tiers must not get shorter as amounts grow"
        prev = hours
    ok("a bigger purchase never gets a shorter wait than a smaller one")


def test_xp_curve():
    assert server.skip_xp(0) == server.SKIP_XP_BASE
    assert server.skip_xp(server.to_minor(25)) == 30
    assert server.skip_xp(server.to_minor(400)) == 90
    ok("skip XP grows with the square root of the amount")

    # The cap is the thing stopping one imaginary huge skip outscoring a year
    # of real restraint, so it gets its own check.
    assert server.skip_xp(server.to_minor(10 ** 8)) == server.SKIP_XP_CAP
    assert server.deposit_xp(server.to_minor(10 ** 8)) == server.DEPOSIT_XP_CAP
    ok("XP from a single skip or deposit is capped")

    assert server.level_for_xp(0) == 1
    assert server.level_for_xp(99) == 1
    assert server.level_for_xp(100) == 2
    assert server.level_for_xp(299) == 2
    assert server.level_for_xp(300) == 3
    ok("levels turn over exactly on their thresholds")

    for lvl in range(1, 40):
        assert server.level_for_xp(server.xp_for_level(lvl)) == lvl
        assert server.xp_for_level(lvl + 1) > server.xp_for_level(lvl)
    ok("the level curve is monotonic and round-trips for 40 levels")

    assert server.level_title(1) == server.LEVEL_TITLES[0]
    assert server.level_title(999) == server.LEVEL_TITLES[-1]
    ok("a level past the end of the title list doesn't fall off it")


# ---------------------------------------------------------------- auth
def test_auth(base):
    anon = Client(base)
    status, body = anon.get("/api/claimed")
    assert status == 200 and body["claimed"] is False, body
    ok("an unclaimed save says so, before any account exists")

    status, _ = anon.get("/api/me")
    assert status == 401
    status, _ = anon.get("/api/wants")
    assert status == 401
    status, _ = anon.post("/api/checkin", {"status": "clean"})
    assert status == 401
    ok("every data endpoint refuses a caller with no session")

    status, body = anon.post("/api/signup", {"username": "ab", "password": "longenough"})
    assert status == 400, body
    status, body = anon.post("/api/signup", {"username": "demo_user", "password": "short"})
    assert status == 400, body
    ok("signup rejects a too-short username and a too-short password")

    client = Client(base)
    status, body = client.post("/api/signup", {"username": "demo_user", "password": "correct-horse"})
    assert status == 200 and body["username"] == "demo_user", body
    ok("the first account claims the save")

    status, body = anon.get("/api/claimed")
    assert status == 200 and body["claimed"] is True
    ok("the save reports itself claimed afterwards")

    status, body = anon.post("/api/signup", {"username": "someone", "password": "correct-horse"})
    assert status == 403, body
    assert "claimed" in body["error"].lower()
    ok("a second account cannot be created under any name")

    status, body = anon.post("/api/login", {"username": "demo_user", "password": "wrong"})
    assert status == 401, body
    ok("a wrong password is refused")

    other = Client(base)
    status, body = other.post("/api/login", {"username": "demo_user", "password": "correct-horse"})
    assert status == 200, body
    ok("the right password logs in")

    return client


# ---------------------------------------------------------------- the vault
def test_cooling_off(c):
    status, body = c.post("/api/wants", {"name": "Sneakers", "amount": "180",
                                         "category": "clothes"})
    assert status == 200, body
    want = body["want"]
    assert want["amount"] == 18000
    assert want["wait_hours"] == 72
    assert want["ripe"] is False
    ok("a want goes in at the tier its amount earns, still cooling")

    # This is the load-bearing rule of the whole app.
    status, body = c.post("/api/wants/%d/decide" % want["id"], {"decision": "skip"})
    assert status == 400, body
    assert "cooling" in body["error"].lower()
    ok("skipping refuses to score while the item is still cooling")

    status, body = c.post("/api/wants/%d/extend" % want["id"], {"wait_hours": 24})
    assert status == 400, body
    assert "longer" in body["error"].lower()
    status, body = c.post("/api/wants/%d/extend" % want["id"], {"wait_hours": 72})
    assert status == 400, body
    ok("a wait cannot be shortened, or set to what it already was")

    status, body = c.post("/api/wants/%d/extend" % want["id"], {"wait_hours": 999})
    assert status == 400, body
    ok("a wait cannot be set to a length that isn't on the ladder")

    status, body = c.post("/api/wants/%d/extend" % want["id"], {"wait_hours": 168})
    assert status == 200, body
    assert body["want"]["wait_hours"] == 168
    ok("a wait can be made longer")

    # Asking for a shorter wait than the amount earns is ignored, not honoured.
    status, body = c.post("/api/wants", {"name": "A laptop", "amount": "1200",
                                         "wait_hours": 12})
    assert status == 200, body
    assert body["want"]["wait_hours"] == 168, body
    ok("asking for a shorter wait than the ladder gives is ignored")

    status, body = c.post("/api/wants", {"name": "A book", "amount": "15",
                                         "wait_hours": 72})
    assert status == 200 and body["want"]["wait_hours"] == 72, body
    ok("asking for a longer wait than the ladder gives is honoured")

    return want["id"]


def test_decisions(c):
    status, body = c.post("/api/wants", {"name": "Headphones", "amount": "60"})
    wid = body["want"]["id"]

    # Buying is allowed mid-wait on purpose: save is not a lock, and an app you
    # have to lie to stops being worth opening.
    status, body = c.post("/api/wants/%d/decide" % wid, {"decision": "buy"})
    assert status == 200, body
    assert body["xp_gained"] == 0
    ok("buying is allowed while cooling, and scores nothing")

    status, body = c.post("/api/wants/%d/decide" % wid, {"decision": "skip"})
    assert status == 400, body
    ok("a want that was already decided can't be decided again")

    status, body = c.post("/api/wants", {"name": "A jacket", "amount": "120"})
    wid = body["want"]["id"]
    backdate_want(wid, 4 * 86400)

    before = c.get("/api/me")[1]["xp"]
    status, body = c.post("/api/wants/%d/decide" % wid, {"decision": "skip"})
    assert status == 200, body
    expected = server.skip_xp(server.to_minor(120))
    assert body["xp_gained"] == expected, body
    assert body["xp"] == before + expected
    ok("skipping a ripe want scores the XP its amount earns")

    status, body = c.get("/api/wants")
    skipped = [w for w in body["decided"] if w["id"] == wid]
    assert skipped and skipped[0]["decision"] == "skip"
    ok("the skip shows up in history")

    status, body = c.delete("/api/wants/%d" % wid)
    assert status == 400, body
    ok("a skip cannot be deleted - that total is the record")

    status, body = c.post("/api/wants", {"name": "Typo item", "amount": "1"})
    wid2 = body["want"]["id"]
    status, body = c.delete("/api/wants/%d" % wid2)
    assert status == 400, body
    assert "decide it first" in body["error"].lower()
    status, body = c.post("/api/wants/%d/decide" % wid2, {"decision": "removed"})
    assert status == 200 and body["xp_gained"] == 0
    status, body = c.delete("/api/wants/%d" % wid2)
    assert status == 200, body
    ok("a mistake can be taken out of the vault, scores nothing, and then deleted")

    status, body = c.post("/api/wants/999999/decide", {"decision": "skip"})
    assert status == 404, body
    status, body = c.post("/api/wants", {"name": "x", "amount": "10"})
    status, body = c.post("/api/wants/%d/decide" % body["want"]["id"], {"decision": "hmm"})
    assert status == 400, body
    ok("an unknown want is a 404 and an unknown decision is a 400")


def test_skip_and_bank(c):
    status, body = c.post("/api/goals", {"name": "Japan", "target": "3500"})
    assert status == 200, body
    goal = body["goal"]
    assert goal["target"] == 350000
    assert goal["saved"] == 0

    status, body = c.post("/api/wants", {"name": "A watch", "amount": "250",
                                         "goal_id": goal["id"]})
    wid = body["want"]["id"]
    backdate_want(wid, 8 * 86400)

    status, body = c.post("/api/wants/%d/decide" % wid,
                          {"decision": "skip", "bank": True})
    assert status == 200, body
    assert body["banked"] is True

    status, body = c.get("/api/goals")
    g = [x for x in body["goals"] if x["id"] == goal["id"]][0]
    assert g["saved"] == 25000, g
    ok("skipping with 'bank' moves the amount into the goal it was tagged with")

    # The two numbers are deliberately different things.
    status, body = c.post("/api/wants", {"name": "A lamp", "amount": "40"})
    wid = body["want"]["id"]
    backdate_want(wid, 3 * 86400)
    before_banked = c.get("/api/me")[1]["totals"]["banked"]
    status, body = c.post("/api/wants/%d/decide" % wid, {"decision": "skip"})
    assert status == 200, body
    assert body["banked"] is False
    after = c.get("/api/me")[1]["totals"]
    assert after["banked"] == before_banked, "a plain skip must not move money"
    assert after["skipped"] >= 4000
    ok("a skip without 'bank' scores but moves no money - skipped and banked stay separate")

    return goal["id"]


def test_goals(c, goal_id):
    status, body = c.post("/api/goals/%d/deposits" % goal_id,
                          {"amount": "120", "note": "payday"})
    assert status == 200, body
    assert body["goal"]["saved"] == 37000
    ok("a manual deposit adds to the goal")

    status, body = c.post("/api/goals/%d/deposits" % goal_id, {"amount": "-50"})
    assert status == 200, body
    assert body["goal"]["saved"] == 32000
    ok("a negative deposit takes money back out - a jar can be raided")

    status, body = c.post("/api/goals/%d/deposits" % goal_id, {"amount": "0"})
    assert status == 400, body
    ok("a zero deposit is refused")

    status, body = c.get("/api/goals/%d/deposits" % goal_id)
    assert status == 200 and len(body["deposits"]) == 3, body
    ok("the goal's ledger lists every movement")

    # The completion bonus has to fire exactly once, ever.
    before = c.get("/api/me")[1]["xp"]
    status, body = c.post("/api/goals/%d/deposits" % goal_id, {"amount": "3180"})
    assert status == 200 and body["goal_done"] is True, body
    after_first = c.get("/api/me")[1]["xp"]
    assert after_first >= before + server.GOAL_DONE_XP

    status, body = c.post("/api/goals/%d/deposits" % goal_id, {"amount": "10"})
    assert body["goal_done"] is False, body
    ok("the goal-complete bonus pays once and not again")

    status, body = c.get("/api/goals")
    g = [x for x in body["goals"] if x["id"] == goal_id][0]
    assert g["progress"] == 1.0, g
    assert g["remaining"] == 0
    ok("progress caps at 100% rather than running past it")

    status, body = c.post("/api/goals", {"name": "No target"})
    assert status == 200 and body["goal"]["target"] == 0
    assert body["goal"]["progress"] == 0
    ok("a goal with no target is allowed and doesn't divide by zero")

    status, body = c.post("/api/goals", {"name": "Bad", "target": "-5"})
    assert status == 400, body
    ok("a negative target is refused")

    status, body = c.patch("/api/goals/%d" % goal_id, {"archived": True})
    assert status == 200 and body["goal"]["archived"] is True
    status, body = c.patch("/api/goals/%d" % goal_id, {"archived": False})
    assert status == 200 and body["goal"]["archived"] is False
    ok("a goal can be archived and brought back")

    status, body = c.get("/api/goals/999999/deposits")
    assert status == 404, body
    ok("someone else's goal id is a 404, not a crash")


def test_default_goal(c):
    """A skip must never fail because no goal was set up first."""
    conn = db()
    with conn:
        conn.execute("DELETE FROM deposits")
        conn.execute("DELETE FROM goals")
    conn.close()

    status, body = c.post("/api/wants", {"name": "Impulse", "amount": "30"})
    wid = body["want"]["id"]
    backdate_want(wid, 3 * 86400)
    status, body = c.post("/api/wants/%d/decide" % wid, {"decision": "skip", "bank": True})
    assert status == 200 and body["banked"] is True, body

    status, body = c.get("/api/goals")
    assert len(body["goals"]) == 1, body
    assert body["goals"][0]["name"] == server.DEFAULT_GOAL_NAME
    assert body["goals"][0]["saved"] == 3000
    ok("banking with no goal set up creates the default jar instead of failing")


# ---------------------------------------------------------------- streak
def test_checkin(c):
    set_days([])
    set_state("freezes_spent", 0)

    status, body = c.post("/api/checkin", {"status": "clean"})
    assert status == 200, body
    assert body["streak"] == 1
    assert body["xp_gained"] == server.CLEAN_DAY_XP
    ok("a clean day starts a streak and scores")

    status, body = c.post("/api/checkin", {"status": "clean"})
    assert status == 400, body
    assert "already" in body["error"].lower()
    ok("you cannot check in twice in one day")

    status, body = c.post("/api/checkin", {"status": "nonsense"})
    assert status == 400, body
    ok("an unknown check-in status is refused")

    # Honesty has to pay, or the numbers become fiction.
    set_days([])
    status, body = c.post("/api/checkin", {"status": "slip", "amount": "38",
                                           "note": "food delivery"})
    assert status == 200, body
    assert body["streak"] == 0
    assert body["xp_gained"] == server.SLIP_XP > 0
    ok("logging a slip breaks the streak but still earns XP")

    status, body = c.get("/api/history")
    today = [d for d in body["days"] if d["day"] == days_ago(0)][0]
    assert today["status"] == "slip" and today["amount"] == 3800
    ok("the slip and what it cost are on the record")


def test_streak_maths(c):
    set_state("freezes_spent", 0)
    set_days([(days_ago(n), "clean") for n in range(0, 5)])
    status, body = c.get("/api/history")
    assert body["streak"] == 5, body
    ok("five clean days in a row is a streak of five")

    # Yesterday clean, today not answered yet: the run is alive, not broken.
    set_days([(days_ago(n), "clean") for n in range(1, 5)])
    status, body = c.get("/api/history")
    assert body["streak"] == 4, body
    ok("not having checked in yet today doesn't end a live streak")

    set_days([(days_ago(0), "clean"), (days_ago(1), "slip")] +
             [(days_ago(n), "clean") for n in range(2, 6)])
    status, body = c.get("/api/history")
    assert body["streak"] == 1, body
    ok("a slip in the middle cuts the streak at that day")

    # A frozen day carries the run across without counting toward it.
    set_days([(days_ago(0), "clean"), (days_ago(1), "frozen")] +
             [(days_ago(n), "clean") for n in range(2, 6)])
    status, body = c.get("/api/history")
    assert body["streak"] == 5, body
    ok("a frozen day bridges a streak without counting as a clean day")


def test_freezes(c):
    set_state("freezes_spent", 0)
    set_days([(days_ago(n), "clean") for n in range(1, 10)])   # 9 clean days
    status, body = c.get("/api/history")
    assert body["freezes"] == 0, body

    set_days([(days_ago(n), "clean") for n in range(1, 11)])   # 10 clean days
    status, body = c.get("/api/history")
    assert body["freezes"] == 1, body
    ok("a freeze is earned every %d clean days" % server.FREEZE_EVERY)

    set_days([(days_ago(n), "clean") for n in range(1, 60)])
    status, body = c.get("/api/history")
    assert body["freezes"] == server.FREEZE_MAX, body
    ok("freezes are capped rather than piling up forever")

    # A gap with a freeze in hand: reconcile should cover it and spend one.
    set_state("freezes_spent", 0)
    rows = [(days_ago(n), "clean") for n in range(2, 13)]      # 11 clean days
    set_days(rows)                                             # yesterday missing
    status, body = c.get("/api/history")
    yesterday = [d for d in body["days"] if d["day"] == days_ago(1)]
    assert yesterday and yesterday[0]["status"] == "frozen", body["days"][:4]
    assert body["streak"] == 11, body
    ok("a missed day is covered by a freeze and the streak survives")

    # And the freeze it spent must stay spent across further reads.
    spent_after = get_state("freezes_spent")
    c.get("/api/history")
    c.get("/api/me")
    assert get_state("freezes_spent") == spent_after, "reconcile spent a freeze twice"
    ok("reconcile is idempotent - re-reading doesn't spend the freeze again")

    # No freeze in hand: the gap is a real miss and the streak dies.
    set_state("freezes_spent", 99)
    set_days([(days_ago(n), "clean") for n in range(2, 6)])
    status, body = c.get("/api/history")
    yesterday = [d for d in body["days"] if d["day"] == days_ago(1)]
    assert yesterday and yesterday[0]["status"] == "missed", body["days"][:4]
    assert body["streak"] == 0, body
    ok("with no freeze left, a missed day breaks the streak")


def test_no_retroactive_misses(c):
    """An empty history must not become a wall of failures on first open."""
    set_days([])
    set_state("freezes_spent", 0)
    status, body = c.get("/api/history")
    assert body["days"] == [], body
    assert body["streak"] == 0
    ok("a save with no history stays empty rather than inventing missed days")


def test_auto_skip(c):
    status, body = c.post("/api/wants", {"name": "Forgotten thing", "amount": "20"})
    wid = body["want"]["id"]
    backdate_want(wid, (server.AUTO_SKIP_DAYS + 3) * 86400)

    status, body = c.get("/api/wants")
    match = [w for w in body["decided"] if w["id"] == wid]
    assert match, "a long-ripe want should have decided itself"
    assert match[0]["decision"] == "skip"
    assert match[0]["auto"] is True
    ok("a ripe want left for %d days auto-skips" % server.AUTO_SKIP_DAYS)

    open_ids = [w["id"] for w in body["ripe"] + body["waiting"]]
    assert wid not in open_ids
    ok("the auto-skipped want leaves the open vault")


# ---------------------------------------------------------------- profile
def test_profile(c):
    status, body = c.post("/api/profile", {"monthly_income": "6500",
                                           "hours_per_week": 40})
    assert status == 200, body
    # $6,500/mo * 12 / (40 * 52) = $37.50/hr
    assert 3700 < body["hourly_rate"] < 3800, body
    ok("an hourly rate is derived from monthly income and hours a week")

    status, body = c.post("/api/profile", {"hours_per_week": 0})
    assert status == 200 and body["hourly_rate"] == 0
    ok("zero hours means no rate, rather than a division by zero")

    status, body = c.post("/api/profile", {"hours_per_week": 200})
    assert status == 400, body
    status, body = c.post("/api/profile", {"monthly_income": "-5"})
    assert status == 400, body
    ok("impossible hours and negative income are refused")

    c.post("/api/profile", {"monthly_income": "6500", "hours_per_week": 40})


def test_stats(c):
    status, body = c.get("/api/stats")
    assert status == 200, body
    for key in ("totals", "streak", "best_streak", "clean_days", "categories", "level"):
        assert key in body, key
    assert body["totals"]["skipped"] >= 0
    ok("the stats page returns every field the UI reads")

    rr = body["totals"]["resist_rate"]
    assert rr is None or 0.0 <= rr <= 1.0
    ok("resist rate is a fraction, or null when nothing has been decided")


# ---------------------------------------------------------------- hostile input
def test_hostile_input(c):
    status, body = c.post("/api/wants", {"name": "Free money", "amount": "-500"})
    assert status == 400, body
    status, body = c.post("/api/wants", {"name": "Free money", "amount": "0"})
    assert status == 400, body
    ok("a want cannot have a zero or negative price")

    status, body = c.post("/api/wants", {"name": "Huge", "amount": "9" * 30})
    assert status == 400, body
    ok("an absurd amount is refused rather than overflowing")

    # A stored javascript: URL becomes a script the app itself hands the browser.
    for bad in ["javascript:alert(1)", "data:text/html,<script>", "  javascript:x",
                "vbscript:x", "file:///etc/passwd"]:
        status, body = c.post("/api/wants", {"name": "x", "amount": "10", "url": bad})
        assert status == 400, (bad, body)
    ok("only http(s) links are stored - no javascript:, data: or file: URLs")

    status, body = c.post("/api/wants", {"name": "x", "amount": "10",
                                         "url": "https://example.com/a?b=1"})
    assert status == 200, body
    ok("an ordinary https link is kept")

    status, body = c.post("/api/wants", {"name": "", "amount": "10"})
    assert status == 400, body
    status, body = c.post("/api/wants", {"name": "x" * 500, "amount": "10"})
    assert status == 400, body
    ok("an empty or overlong name is refused")

    status, body = c.post("/api/wants", {"name": "a\x00b", "amount": "10"})
    assert status == 400, body
    ok("a NUL in a name is refused, not stored and truncated downstream")

    # A lone surrogate survives JSON parsing but cannot be encoded to UTF-8.
    req = urllib.request.Request(c.base + "/api/wants", method="POST",
                                 data=b'{"name":"\\ud800","amount":"10"}')
    req.add_header("Content-Type", "application/json")
    for cookie in c.jar:
        req.add_header("Cookie", "%s=%s" % (cookie.name, cookie.value))
    try:
        with c.opener.open(req, timeout=10) as r:
            raise AssertionError("lone surrogate was accepted: %d" % r.status)
    except urllib.error.HTTPError as e:
        assert e.code == 400, e.code
    ok("a lone surrogate is a 400, not a 500 from deep inside SQLite")

    for body_bytes in [b"not json", b"[]", b'"a string"', b"123"]:
        req = urllib.request.Request(c.base + "/api/wants", method="POST", data=body_bytes)
        req.add_header("Content-Type", "application/json")
        for cookie in c.jar:
            req.add_header("Cookie", "%s=%s" % (cookie.name, cookie.value))
        try:
            with c.opener.open(req, timeout=10):
                raise AssertionError("accepted %r" % body_bytes)
        except urllib.error.HTTPError as e:
            assert e.code == 400, (body_bytes, e.code)
    ok("a body that isn't a JSON object is a clean 400")

    status, body = c.post("/api/goals", {"name": "x", "deadline": "not-a-date"})
    assert status == 400, body
    ok("an unparseable deadline is refused")

    status, body = c.post("/api/wants", {"name": "x", "amount": "10", "goal_id": 999999})
    assert status == 404, body
    status, body = c.post("/api/wants", {"name": "x", "amount": "10", "goal_id": "abc"})
    assert status == 400, body
    ok("a want pointed at a goal that doesn't exist is refused")

    status, body = c.get("/api/nope")
    assert status == 404, body
    ok("an unknown API path is a 404")


def test_no_traceback_leak(c, base):
    """Whatever breaks, the client sees a type name and never a stack trace."""
    status, body = c.post("/api/wants", {"name": "x", "amount": {"nested": "object"}})
    assert status == 400, body
    assert "Traceback" not in json.dumps(body)
    assert "File \"" not in json.dumps(body)
    ok("a malformed request never returns a traceback")


# ---------------------------------------------------------------- shell + PWA
def test_shell(base):
    anon = urllib.request.urlopen(base + "/", timeout=5)
    html = anon.read().decode()
    assert "Claim this save" in html or "id=\"form\"" in html, html[:200]
    assert "MONEY YOU DIDN'T SPEND" not in html
    ok("a visitor with no session gets the login page, not the app shell")

    for path, needle in [("/manifest.json", '"name": "save"'),
                         ("/sw.js", "save-shell"),
                         ("/login", "<form")]:
        with urllib.request.urlopen(base + path, timeout=5) as r:
            assert r.status == 200, path
            assert needle in r.read().decode(), path
    ok("the manifest, service worker and login page are served")

    for size in (192, 512):
        with urllib.request.urlopen(base + "/icons/%d.png" % size, timeout=5) as r:
            head = r.read(8)
            assert head == b"\x89PNG\r\n\x1a\n", size
    ok("both icons are served and are real PNGs")

    # Path traversal through the icon route.
    for bad in ["/icons/../server.py", "/icons/..%2fserver.py", "/icons/./../../etc/passwd"]:
        try:
            urllib.request.urlopen(base + bad, timeout=5)
            raise AssertionError("traversal succeeded: " + bad)
        except urllib.error.HTTPError as e:
            assert e.code in (400, 404), (bad, e.code)
    ok("the icon route can't be walked out of")


def test_no_external_requests():
    """save must not load anything from another domain.

    The whole pitch is that this data never leaves the box. A CDN font or an
    analytics script would quietly make that untrue, so it fails the suite.
    """
    import re as _re
    for name in ("index.html", "login.html"):
        with open(os.path.join(HERE, name), encoding="utf-8") as f:
            html = f.read()
        for match in _re.finditer(r'(?:src|href)\s*=\s*"([^"]+)"', html):
            url = match.group(1)
            assert not url.startswith(("http://", "https://", "//")), (name, url)
        assert "@import" not in html, name
        assert "fonts.googleapis" not in html, name
    ok("no page loads a script, style, font or image from another domain")


def test_no_duplicate_css_classes():
    """No class may be defined by two different rules in the stylesheet.

    This is a regression. `.bar` was both the header bar (`margin:0 auto`) and
    the progress bar, so every progress bar in the app was silently centred
    inside its own track - visible only on the ones that weren't full width.
    A collision like that produces no error anywhere; it just looks slightly
    wrong forever.
    """
    import re as _re
    with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
        css = f.read().split("<style>")[1].split("</style>")[0]
    css = _re.sub(r"/\*.*?\*/", "", css, flags=_re.S)

    # Drop @media and friends wholesale. A class restated inside one is an
    # override of itself, which is the point of the at-rule, not a collision.
    out, i = [], 0
    while i < len(css):
        at = css.find("@", i)
        if at < 0:
            out.append(css[i:])
            break
        out.append(css[i:at])
        brace = css.find("{", at)
        if brace < 0:
            break
        depth, j = 0, brace
        while j < len(css):
            if css[j] == "{":
                depth += 1
            elif css[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        i = j + 1
    css = "".join(out)

    seen = {}
    for selector in _re.findall(r"^\s*([^{@}\n][^{}]*)\{", css, _re.M):
        for part in selector.split(","):
            part = part.strip()
            # only bare single-class selectors - `.bar i` and `.bar.part i` are
            # deliberate refinements of one rule, not competing definitions
            if _re.fullmatch(r"\.[\w-]+", part):
                seen[part] = seen.get(part, 0) + 1
    dupes = sorted(k for k, n in seen.items() if n > 1)
    assert not dupes, "class defined by more than one rule: %s" % dupes
    ok("no CSS class is defined twice by competing rules")


def test_client_ladder_matches_server():
    """The add-form previews the wait; the preview must not lie.

    The client mirrors the ladder so it can show the wait before you commit. If
    the two drift, the form promises one wait and the server imposes another.
    """
    import re as _re
    with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
        js = f.read()
    match = _re.search(r"function waitFor\(cents\)\s*\{(.*?)\n\}", js, _re.S)
    assert match, "waitFor() not found in index.html"
    body = match.group(1)
    pairs = _re.findall(r"if \(cents < (\d+)\) return (\d+);", body)
    fallback = _re.search(r"return (\d+);\s*$", body.strip())
    assert fallback, body
    client = [(int(a), int(b)) for a, b in pairs] + [(None, int(fallback.group(1)))]
    assert client == list(server.COOL_TIERS), (client, server.COOL_TIERS)
    ok("the client's wait preview matches the server's ladder exactly")


# ---------------------------------------------------------------- the budget
def clear_budget():
    """Wipe the budget side only. The vault and the streak stay put."""
    conn = db()
    with conn:
        for table in ("expenses", "commitments", "budgets"):
            conn.execute("DELETE FROM %s" % table)
        conn.execute("DELETE FROM state WHERE key IN ('balance', 'balance_at')")
    conn.close()


def test_date_maths():
    """The recurrence arithmetic, before any of it touches the database."""
    from datetime import date as _date
    add = server.add_months

    assert add(_date(2026, 1, 31), 1) == _date(2026, 2, 28), add(_date(2026, 1, 31), 1)
    assert add(_date(2024, 1, 31), 1) == _date(2024, 2, 29), "leap year"
    assert add(_date(2026, 12, 15), 1) == _date(2027, 1, 15), "year rolls over"
    assert add(_date(2026, 3, 15), -3) == _date(2025, 12, 15), "and backwards"
    ok("adding a month clamps to the end of a short month")

    # The whole reason `anchor` exists: counted from the anchor the 31st comes
    # back, counted from the last occurrence it would be stuck on the 28th.
    series = [server.occurrence("2026-01-31", "monthly", n).isoformat()
              for n in range(4)]
    assert series == ["2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30"], series
    ok("a monthly bill on the 31st returns to the 31st after February")

    weekly = server.occurrences_between("2026-08-03", "weekly", "2026-08-01", "2026-08-31")
    assert weekly == ["2026-08-03", "2026-08-10", "2026-08-17", "2026-08-24",
                      "2026-08-31"], weekly
    ok("a weekly bill lands five times in a 31-day month")

    once = server.occurrences_between("2026-08-10", "once", "2026-08-01", "2026-12-31")
    assert once == ["2026-08-10"], once
    assert server.advance_due("2026-08-10", "once", "2026-08-10") is None
    ok("a one-off happens exactly once and then has no next date")

    assert server.month_bounds("2026-02") == ("2026-02-01", "2026-02-28")
    assert server.month_bounds("2024-02") == ("2024-02-01", "2024-02-29")
    ok("month bounds know how long February is")


def test_expenses(c):
    clear_budget()
    today = server.today_str()

    status, d = c.post("/api/expenses", {"name": "coffee", "amount": 4.50,
                                         "category": "food"})
    assert status == 200, d
    assert d["expense"]["amount"] == 450, d
    assert d["expense"]["spent_on"] == today, d
    ok("an expense is stored in cents and dated today by default")

    c.post("/api/expenses", {"name": "bus", "amount": 2.25, "category": "transport"})
    c.post("/api/expenses", {"name": "shirt", "amount": 30, "category": "clothes"})
    status, d = c.get("/api/expenses")
    assert d["count"] == 3, d
    assert d["total"] == 450 + 225 + 3000, d
    assert d["total_str"] == "36.75", d
    ok("the month's expenses add up exactly, in cents")

    # 0.1 + 0.2 is the canonical float failure. Three of them must come to 90c.
    clear_budget()
    for _ in range(3):
        c.post("/api/expenses", {"name": "x", "amount": 0.30})
    status, d = c.get("/api/expenses")
    assert d["total"] == 90, d["total"]
    ok("three 30c expenses come to exactly 90c, not 89 or 91")

    status, d = c.post("/api/expenses", {"name": "future", "amount": 5,
                                         "spent_on": "2099-01-01"})
    assert status == 400 and "future" in d["error"], d
    ok("an expense dated in the future is refused - that is a bill, not a spend")

    status, d = c.post("/api/expenses", {"name": "bad", "amount": 5,
                                         "category": "not-a-category"})
    assert status == 400, d
    ok("an unknown category is refused rather than silently stored")

    status, d = c.post("/api/expenses", {"name": "free", "amount": 0})
    assert status == 400, d
    ok("a zero-amount expense is refused")

    status, d = c.get("/api/expenses")
    first = d["expenses"][0]["id"]
    status, d = c.patch("/api/expenses/%d" % first, {"amount": 1.50})
    assert d["expense"]["amount"] == 150, d
    status, d = c.delete("/api/expenses/%d" % first)
    assert status == 200, d
    status, d = c.delete("/api/expenses/%d" % first)
    assert status == 404, d
    ok("an expense can be edited and deleted, and deleting twice is a 404")


def test_budget_caps(c):
    clear_budget()
    c.post("/api/budgets", {"category": "food", "amount": 200})
    c.post("/api/expenses", {"name": "lunch", "amount": 50, "category": "food"})

    status, d = c.get("/api/budget")
    row = [r for r in d["budget"]["rows"] if r["category"] == "food"][0]
    assert row["cap"] == 20000 and row["spent"] == 5000, row
    assert row["left"] == 15000 and row["pct"] == 0.25, row
    assert row["over"] is False, row
    ok("a cap reports spent, left and a fraction for the bar")

    c.post("/api/expenses", {"name": "dinner", "amount": 180, "category": "food"})
    status, d = c.get("/api/budget")
    row = [r for r in d["budget"]["rows"] if r["category"] == "food"][0]
    assert row["over"] is True and row["left"] == -3000, row
    assert row["pct"] <= 2.0, "the bar fraction is clamped so it can't overflow"
    ok("going over a cap is flagged, with the overspend as a negative")

    # An uncapped category still shows up - it is where the money went, and
    # hiding it because nobody set a limit is how a month goes unexplained.
    c.post("/api/expenses", {"name": "taxi", "amount": 12, "category": "transport"})
    status, d = c.get("/api/budget")
    cats = [r["category"] for r in d["budget"]["rows"]]
    assert "transport" in cats, cats
    row = [r for r in d["budget"]["rows"] if r["category"] == "transport"][0]
    assert row["cap"] == 0 and row["pct"] is None, row
    ok("spending in a category with no cap is still reported")

    c.post("/api/budgets", {"category": "food", "amount": 0})
    status, d = c.get("/api/budget")
    row = [r for r in d["budget"]["rows"] if r["category"] == "food"][0]
    assert row["cap"] == 0, row
    ok("a cap of zero removes the cap instead of meaning 'spend nothing'")

    status, d = c.post("/api/budgets", {"category": "food", "amount": -5})
    assert status == 400, d
    ok("a negative budget is refused")


def test_commitments(c):
    clear_budget()
    today = server.today_str()

    status, d = c.post("/api/commitments", {
        "name": "rent", "amount": 1200, "cadence": "monthly",
        "next_due": "2026-01-31", "category": "bills"})
    assert status == 200, d
    rent = d["commitment"]["id"]
    assert d["commitment"]["anchor"] == "2026-01-31", d
    ok("a bill stores the date it was anchored to")

    status, d = c.post("/api/commitments/%d/paid" % rent)
    assert d["settled"] == "2026-01-31", d
    assert d["commitment"]["next_due"] == "2026-02-28", d
    assert d["expense"]["amount"] == 120000, d
    assert d["expense"]["spent_on"] == "2026-01-31", d
    ok("paying a bill logs an expense dated the day it was due")

    status, d = c.post("/api/commitments/%d/paid" % rent)
    assert d["commitment"]["next_due"] == "2026-03-31", d
    ok("the next payment goes back to the 31st rather than sticking on the 28th")

    status, d = c.post("/api/commitments", {
        "name": "salary", "amount": 3000, "kind": "income",
        "cadence": "monthly", "next_due": today})
    salary = d["commitment"]["id"]
    status, d = c.post("/api/commitments/%d/paid" % salary)
    assert d["expense"] is None, d
    ok("income moves its date without inventing an expense")

    status, d = c.post("/api/commitments", {
        "name": "flight", "amount": 400, "cadence": "once", "next_due": today})
    flight = d["commitment"]["id"]
    status, d = c.post("/api/commitments/%d/paid" % flight)
    assert d["commitment"]["active"] is False, d
    status, d = c.post("/api/commitments/%d/paid" % flight)
    assert status == 400, d
    ok("a one-off closes itself once paid and can't be paid twice")

    status, d = c.post("/api/commitments", {"name": "x", "amount": 5,
                                            "cadence": "fortnightly"})
    assert status == 400, d
    status, d = c.post("/api/commitments", {"name": "x", "amount": 5,
                                            "kind": "gift"})
    assert status == 400, d
    ok("an unknown cadence or kind is refused")

    status, d = c.delete("/api/commitments/%d" % rent)
    assert status == 200, d
    status, d = c.get("/api/expenses?month=2026-01")
    assert d["count"] == 1, d
    assert d["expenses"][0]["commitment_id"] is None, d
    ok("deleting a bill keeps the expenses it already produced")


def test_forecast(c):
    clear_budget()
    today = server.today_str()
    c.post("/api/balance", {"balance": 1000})

    status, d = c.get("/api/forecast?days=30")
    assert d["balance"] == 100000, d
    assert d["days"] == 30 and len(d["curve"]) == 31, len(d["curve"])
    ok("the forecast walks one point per day, inclusive of today")

    # A bill bigger than the balance, landing inside the window.
    from datetime import timedelta
    due = (server.date.fromisoformat(today) + timedelta(days=5)).isoformat()
    c.post("/api/commitments", {"name": "tax", "amount": 1500,
                                "cadence": "once", "next_due": due})
    status, d = c.get("/api/forecast?days=30")
    assert d["goes_negative"] is True, d
    assert d["low"]["date"] == due, (d["low"], due)
    assert d["low"]["balance"] <= -50000, d["low"]
    ok("a bill that overdraws the account is caught, with the date it happens")

    # Income after the bill: still dips, still recovers. The end balance alone
    # would hide the hole, which is the whole reason the curve is walked.
    later = (server.date.fromisoformat(today) + timedelta(days=10)).isoformat()
    c.post("/api/commitments", {"name": "pay", "amount": 4000, "kind": "income",
                                "cadence": "once", "next_due": later})
    status, d = c.get("/api/forecast?days=30")
    assert d["projected"] > 0, d["projected"]
    assert d["goes_negative"] is True, "the dip before payday still counts"
    assert d["low"]["date"] == due, d["low"]
    ok("a dip that recovers before the end is still reported as a dip")

    status, d = c.get("/api/forecast?days=999")
    assert status == 400, d
    status, d = c.get("/api/forecast?days=0")
    assert status == 400, d
    ok("the forecast window is bounded at both ends")


def test_run_rate_excludes_bills(c):
    """The one arithmetic trap in the forecast: charging a bill twice.

    Bills are counted exactly, on their dates. If the run-rate also averaged
    them in, every bill would be subtracted once as itself and again as a
    slice of the daily rate.
    """
    clear_budget()
    c.post("/api/balance", {"balance": 5000})
    status, d = c.get("/api/forecast")
    assert d["run_rate"] == 0, d
    ok("with nothing logged the run rate is zero, not a guess")

    today = server.today_str()
    c.post("/api/commitments", {"name": "rent", "amount": 600,
                                "cadence": "monthly", "next_due": today})
    c.post("/api/commitments/%d/paid" % c.get("/api/commitments")[1]["commitments"][0]["id"])
    status, d = c.get("/api/forecast")
    assert d["run_rate"] == 0, ("a paid bill must not raise the run rate", d["run_rate"])
    ok("an expense logged by a bill is left out of the daily run rate")

    c.post("/api/expenses", {"name": "lunch", "amount": 60})
    status, d = c.get("/api/forecast")
    assert d["run_rate"] == 100, d["run_rate"]      # 6000c / 60 days
    ok("an ordinary expense does raise it, averaged over 60 days")


def test_safe_to_spend(c):
    clear_budget()
    c.post("/api/balance", {"balance": 2000})
    status, d = c.get("/api/budget")
    assert d["safe"]["amount"] == 200000, d["safe"]
    assert d["safe"]["has_balance"] is True, d["safe"]
    ok("with no bills and no caps, safe-to-spend is just the balance")

    _, last = server.month_bounds(server.month_key(server.today_str()))
    c.post("/api/commitments", {"name": "rent", "amount": 500,
                                "cadence": "once", "next_due": last})
    status, d = c.get("/api/budget")
    assert d["safe"]["bills_due"] == 50000, d["safe"]
    assert d["safe"]["amount"] == 150000, d["safe"]
    ok("a bill still due this month comes straight off the top")

    # A cap with room left is money already spoken for, even though nothing
    # has taken it yet - otherwise safe-to-spend double-promises the food money.
    c.post("/api/budgets", {"category": "food", "amount": 300})
    status, d = c.get("/api/budget")
    assert d["safe"]["budget_reserved"] == 30000, d["safe"]
    assert d["safe"]["amount"] == 120000, d["safe"]
    ok("unspent room in a capped category is reserved, not offered again")

    c.post("/api/expenses", {"name": "lunch", "amount": 300, "category": "food"})
    status, d = c.get("/api/budget")
    assert d["safe"]["budget_reserved"] == 0, d["safe"]
    ok("once a cap is used up it reserves nothing further")

    clear_budget()
    status, d = c.get("/api/budget")
    assert d["safe"]["has_balance"] is False, d["safe"]
    ok("with no balance ever set, the app says so instead of showing zero")


def test_buy_logs_expense(c):
    """The join between the two halves of the app.

    A want you bought is money that left. Making the tracker hear about it
    automatically is the difference between one app and two that happen to
    share a login.
    """
    clear_budget()
    status, d = c.post("/api/wants", {"name": "headphones", "amount": 90,
                                      "category": "tech"})
    want_id = d["want"]["id"]
    status, d = c.post("/api/wants/%d/decide" % want_id, {"decision": "buy"})
    assert d["logged"] is True, d

    status, d = c.get("/api/expenses")
    assert d["count"] == 1, d
    logged = d["expenses"][0]
    assert logged["amount"] == 9000 and logged["category"] == "tech", logged
    assert logged["want_id"] == want_id, logged
    ok("buying a want logs it as a real expense, tagged back to the want")

    status, d = c.post("/api/wants", {"name": "keyboard", "amount": 50})
    want_id = d["want"]["id"]
    c.post("/api/wants/%d/decide" % want_id, {"decision": "buy", "log": False})
    status, d = c.get("/api/expenses")
    assert d["count"] == 1, "log:false must not log"
    ok("logging can be declined for a purchase made from somewhere else")

    # A skip is not a spend. If it ever became one the headline number on the
    # vault would be counting the same money as the tracker.
    clear_budget()
    status, d = c.post("/api/wants", {"name": "jacket", "amount": 200})
    want_id = d["want"]["id"]
    backdate_want(want_id, 400 * 3600)
    c.post("/api/wants/%d/decide" % want_id, {"decision": "skip"})
    status, d = c.get("/api/expenses")
    assert d["count"] == 0, d
    ok("letting something go logs no expense - a skip is not a spend")


def test_budget_hostile_input(c):
    clear_budget()
    for body in ({"name": "x", "amount": "abc"},
                 {"name": "x", "amount": float("1e30")},
                 {"name": "", "amount": 5},
                 {"name": "a" * 300, "amount": 5},
                 {"name": "nul\x00", "amount": 5},
                 {"name": "\ud800", "amount": 5}):
        status, d = c.post("/api/expenses", body)
        assert status == 400, (body, status, d)
    ok("hostile expense input is a clean 400, never a 500")

    status, d = c.post("/api/expenses", {"name": "x", "amount": 5,
                                         "spent_on": "not-a-date"})
    assert status == 400, d
    status, d = c.get("/api/budget?month=nonsense")
    assert status == 400, d
    status, d = c.get("/api/budget?month=2026-99")
    assert status == 400, d
    ok("an unparseable date or month is refused rather than crashing a query")

    status, d = c.patch("/api/expenses/999999", {"amount": 1})
    assert status == 404, d
    status, d = c.post("/api/commitments/999999/paid")
    assert status == 404, d
    ok("acting on an expense or bill that doesn't exist is a 404")

    status, d = c.post("/api/expenses", {"name": "x", "amount": 5,
                                         "want_id": 999999})
    assert status == 404, d
    ok("an expense pointed at a want that doesn't exist is refused")


def test_budget_needs_auth(base):
    """Every budget route is behind the session, same as the vault.

    save is single-account and every table is unscoped, so an endpoint that
    forgot its auth flag would hand a stranger the whole ledger.
    """
    stranger = Client(base)
    for method, path in (("GET", "/api/expenses"), ("POST", "/api/expenses"),
                         ("GET", "/api/budget"), ("POST", "/api/budgets"),
                         ("GET", "/api/commitments"), ("POST", "/api/commitments"),
                         ("GET", "/api/forecast"), ("POST", "/api/balance"),
                         ("GET", "/api/spend"), ("DELETE", "/api/expenses/1")):
        status, d = stranger.call(method, path, {} if method != "GET" else None)
        assert status == 401, (method, path, status)
    ok("every budget endpoint refuses a caller with no session")


def test_spend_report(c):
    clear_budget()
    c.post("/api/expenses", {"name": "big", "amount": 500, "category": "tech"})
    c.post("/api/expenses", {"name": "small", "amount": 5, "category": "food"})
    status, d = c.get("/api/spend")
    assert d["months"][0]["total"] == 50500, d["months"]
    assert d["this_month"][0]["category"] == "tech", d["this_month"]
    assert d["biggest"][0]["name"] == "big", d["biggest"]
    ok("the spend report ranks categories and finds the biggest single spend")


def test_money_tab_contract(c):
    """Every field viewMoney() reads, asserted to exist.

    The Money tab builds its HTML by hand from four responses. A renamed key
    does not raise anything in JavaScript - it renders the string "undefined"
    into the page and keeps going, which is how a money app ends up cheerfully
    displaying "$NaN" to someone deciding whether they can afford dinner.
    """
    clear_budget()
    today = server.today_str()
    c.post("/api/balance", {"balance": 1500})
    c.post("/api/budgets", {"category": "food", "amount": 300})
    c.post("/api/expenses", {"name": "lunch", "amount": 12, "category": "food"})
    c.post("/api/commitments", {"name": "rent", "amount": 800,
                                "cadence": "monthly", "next_due": today})

    _, me = c.get("/api/me")
    for key in ("today", "categories", "cadences", "commitment_kinds", "due_soon"):
        assert key in me, key

    _, body = c.get("/api/budget")
    for key in ("amount", "per_day", "days_left", "balance", "income_due",
                "bills_due", "budget_reserved", "has_balance"):
        assert key in body["safe"], key
    for key in ("month", "rows", "total_cap", "total_spent", "total_left"):
        assert key in body["budget"], key
    for key in ("category", "cap", "spent", "left", "over", "pct"):
        assert key in body["budget"]["rows"][0], key

    _, f = c.get("/api/forecast")
    for key in ("days", "today", "balance", "balance_at", "run_rate", "projected",
                "low", "goes_negative", "events", "curve"):
        assert key in f, key
    for key in ("date", "name", "amount", "kind", "category", "commitment_id",
                "overdue"):
        assert key in f["events"][0], key
    for key in ("date", "balance"):
        assert key in f["curve"][0], key
    assert "balance" in f["low"] and "date" in f["low"], f["low"]

    _, e = c.get("/api/expenses")
    for key in ("month", "expenses", "total", "count"):
        assert key in e, key
    for key in ("id", "name", "amount", "category", "note", "spent_on",
                "want_id", "commitment_id"):
        assert key in e["expenses"][0], key

    _, cm = c.get("/api/commitments")
    for key in ("commitments", "overdue", "monthly_bills", "cadences", "kinds"):
        assert key in cm, key
    for key in ("id", "name", "amount", "kind", "cadence", "category", "anchor",
                "next_due", "active", "overdue", "days_away"):
        assert key in cm["commitments"][0], key
    ok("every field the Money tab renders is present in the API responses")

    # Amounts the client formats itself must be integers. money() divides by
    # 100 and pads the remainder; handed a float it prints "$12.4000000001".
    for value in (body["safe"]["amount"], body["safe"]["per_day"],
                  body["budget"]["total_spent"], f["projected"], f["run_rate"],
                  f["low"]["balance"], f["curve"][-1]["balance"],
                  e["expenses"][0]["amount"]):
        assert isinstance(value, int), (value, type(value))
    ok("every amount the client formats is an integer number of cents")


# ---------------------------------------------------------------- runner
def main():
    global DB_PATH
    tmp = tempfile.mkdtemp(prefix="save-test-")
    DB_PATH = os.path.join(tmp, "test.db")
    port = free_port()
    env = dict(os.environ, PORT=str(port), SAVE_HOST="127.0.0.1",
               SAVE_DB=DB_PATH, SAVE_USERS=os.path.join(tmp, "users.json"))
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    base = "http://127.0.0.1:%d" % port
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise SystemExit("server exited: " + proc.stderr.read().decode())
            try:
                urllib.request.urlopen(base + "/api/me", timeout=1)
            except urllib.error.HTTPError:
                break          # 401 means it's up and answering
            except Exception:
                time.sleep(0.1)
        else:
            raise SystemExit("server never came up")

        print("money and scoring:")
        test_money()
        test_wait_ladder()
        test_xp_curve()

        print("auth:")
        client = test_auth(base)

        print("cooling off:")
        test_cooling_off(client)
        test_decisions(client)

        print("goals and banking:")
        goal_id = test_skip_and_bank(client)
        test_goals(client, goal_id)
        test_default_goal(client)

        print("streak:")
        test_checkin(client)
        test_streak_maths(client)
        test_freezes(client)
        test_no_retroactive_misses(client)

        print("time passing:")
        test_auto_skip(client)

        print("profile and stats:")
        test_profile(client)
        test_stats(client)

        print("the budget:")
        test_date_maths()
        test_expenses(client)
        test_budget_caps(client)
        test_commitments(client)
        test_forecast(client)
        test_run_rate_excludes_bills(client)
        test_safe_to_spend(client)
        test_buy_logs_expense(client)
        test_spend_report(client)
        test_money_tab_contract(client)

        print("hostile input:")
        test_hostile_input(client)
        test_budget_hostile_input(client)
        test_budget_needs_auth(base)
        test_no_traceback_leak(client, base)

        print("shell and pwa:")
        test_shell(base)
        test_no_external_requests()
        test_no_duplicate_css_classes()
        test_client_ladder_matches_server()

        print("\n%d checks passed" % PASSED)
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    main()
