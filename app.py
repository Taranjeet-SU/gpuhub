#!/usr/bin/env python3
"""GPU Hub - GPU monitoring + Ollama model management portal.

Run:
    python app.py create-admin <username>      # first time
    python app.py serve --host 0.0.0.0 --port 8095
"""
import argparse
import asyncio
import collections
import getpass
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

import psutil
from flask import Flask, g, jsonify, request, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------- config
BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("GPUHUB_DATA", BASE / "data"))
DATA.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA / "gpuhub.db"

OLLAMA_URL = os.environ.get("GPUHUB_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_PUBLIC = os.environ.get("GPUHUB_OLLAMA_PUBLIC", "")  # URL shown to users; default derived from request host
OLLAMA_MAX_HOURS = float(os.environ.get("GPUHUB_OLLAMA_MAX_HOURS", "8"))
VRAM_OVERHEAD = float(os.environ.get("GPUHUB_VRAM_OVERHEAD", "1.15"))  # model size x this = estimate
OLLAMA_MODELS_PATH = os.environ.get("GPUHUB_OLLAMA_MODELS_PATH", "/usr/share/ollama")  # where Ollama stores models
OLLAMA_REGISTRY = os.environ.get("GPUHUB_OLLAMA_REGISTRY", "https://registry.ollama.ai").rstrip("/")
PULL_RESERVE_GB = float(os.environ.get("GPUHUB_PULL_RESERVE_GB", "10"))    # always leave this much disk free
PULL_MAX_GB_USER = float(os.environ.get("GPUHUB_PULL_MAX_GB_USER", "50"))  # largest download a non-admin may start
PULL_MAX_CONCURRENT = int(os.environ.get("GPUHUB_PULL_MAX_CONCURRENT", "2"))
# ---- Jupyter sessions
SESSION_ENVS = {   # environments whose runtime exists under runtime/<id> can be started
    "pytorch": dict(label="PyTorch", detail="PyTorch 2.13, CUDA 13.0, Python 3.12", image="vllm/vllm-omni:v0.32.0rc1"),
}
PLANNED_ENVS = [dict(id="tensorflow", label="TensorFlow", detail="Needs disk space for its image"),
                dict(id="cuda", label="Base CUDA", detail="Needs disk space for its image")]
SESSION_RAM = os.environ.get("GPUHUB_SESSION_RAM", "32g")
SESSION_MIN_SECS = 60
# Every GPU Hub instance tags its session containers, so a second (test) instance never touches or reuses the
# live one's containers. The main instance (data in ./data) keeps the plain names.
INSTANCE = "" if DATA.resolve() == (BASE / "data").resolve() else hashlib.sha256(str(DATA.resolve()).encode()).hexdigest()[:6]
INSTANCE_LABEL = INSTANCE or "main"


def session_container(sid):
    return f"gpuhub-{INSTANCE}-s{sid}" if INSTANCE else f"gpuhub-s{sid}"
SESSION_MAX_SECS = int(float(os.environ.get("GPUHUB_SESSION_MAX_DAYS", "3")) * 86400)   # longest booking
SESSION_KEEP_SECS = int(float(os.environ.get("GPUHUB_SESSION_KEEP_DAYS", "30")) * 86400)  # how long paused sessions are kept
SESSION_MIN_FREE_RAM_MIB = int(float(os.environ.get("GPUHUB_SESSION_MIN_FREE_RAM_GB", "8")) * 1024)
WORKSPACES = Path(os.environ.get("GPUHUB_WORKSPACES", BASE / "workspaces"))
RUNTIME = BASE / "runtime"
NOTIFY_FILE = DATA / "notify.json"
# URL prefix the portal is published under by nginx (e.g. http://inference.grazitti.com/gpuhub/).
# The portal also answers without the prefix on its own port; JupyterLab sessions always use the prefix.
_base = os.environ.get("GPUHUB_BASE_PATH", "/gpuhub").strip("/")
BASE_PATH = f"/{_base}" if _base else ""
SAMPLE_SECS = 5
RECONCILE_SECS = 30
RETENTION_DAYS = 2           # GPU usage chart history (per-server and per-holder samples)
KEY_TTL_SECS = int(os.environ.get("GPUHUB_KEY_TTL_SECS", 14 * 86400))   # LLM API keys stop working this long after creation
KEY_WARN_SECS = int(os.environ.get("GPUHUB_KEY_WARN_SECS", 2 * 86400))   # Google Chat warning this long before a key expires
# What the hosted models would cost on a comparable paid API, for "cost saved" (list prices, USD per 1M tokens).
# Qwen4 35B-A3B, Nemotron 30B-A3B and Gemma 4 26B-A4B are small fast models: compared with Claude Haiku 5.5, which has
# the same prices as OpenAI gpt-6-luna. Haiku 5.5 charges more for prompts over 100K tokens. Thinking is billed as output.
COST_REF = dict(name="Claude Haiku 5.5", same_as="OpenAI gpt-6-luna", as_of="10 Dec 2026",
                input=0.10, cached=0.01, output=0.50, long_over=100_000, long=dict(input=0.50, cached=0.05, output=2.50))
COST_MID = dict(name="Claude Sonnet 5.5 / OpenAI gpt-6.2-sol", input=2.00, cached=0.10, output=10.00)   # a mid-size model, for scale


def ref_cost(inp, cached, out):
    p = COST_REF["long"] if inp > COST_REF["long_over"] else COST_REF
    cached = min(cached, inp)
    return ((inp - cached) * p["input"] + cached * p["cached"] + out * p["output"]) / 1e6


LLM_DETAIL_SECS = 2 * 3600   # individual LLM API requests (Usage > Requests) are kept 2 hours; hourly totals forever


def _secret_key():
    f = DATA / "secret_key"
    if not f.exists():
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text().strip()


app = Flask(__name__, static_folder=str(BASE / "static"))
app.secret_key = _secret_key()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=7 * 24 * 3600)

# ---------------------------------------------------------------- db
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user', status TEXT NOT NULL DEFAULT 'pending', created REAL);
CREATE TABLE IF NOT EXISTS gpu_samples(ts REAL, gpu INT, util INT, mem_used INT, mem_total INT, temp INT, power REAL);
CREATE INDEX IF NOT EXISTS ix_gpu_ts ON gpu_samples(ts);
CREATE TABLE IF NOT EXISTS sys_samples(ts REAL, cpu REAL, ram_used INT, ram_total INT, load1 REAL);
CREATE INDEX IF NOT EXISTS ix_sys_ts ON sys_samples(ts);
CREATE TABLE IF NOT EXISTS gpu_procs(
  pid INT, start_time REAL, owner TEXT, name TEXT, cmd TEXT, category TEXT,
  first_seen REAL, last_seen REAL, last_mem INT, max_mem INT, PRIMARY KEY(pid, start_time));
CREATE TABLE IF NOT EXISTS ollama_bookings(
  id INTEGER PRIMARY KEY, user_id INT, model TEXT, est_vram INT, actual_vram INT,
  start REAL, end REAL, status TEXT, purpose TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS audit(ts REAL, username TEXT, action TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit(ts);
CREATE TABLE IF NOT EXISTS holder_samples(ts REAL, holder TEXT, mem INT);
CREATE INDEX IF NOT EXISTS ix_holder_ts ON holder_samples(ts);
CREATE TABLE IF NOT EXISTS holders(holder TEXT PRIMARY KEY, label TEXT, kind TEXT, slot INT, first_seen REAL);
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, user_id INT, env TEXT, gpu_mib INT, duration REAL, purpose TEXT, status TEXT,
  created REAL, started REAL, ends REAL, stopped REAL, container TEXT, container_id TEXT, port INT, token TEXT,
  reason TEXT, stopped_by TEXT, note TEXT, last_active REAL);
CREATE TABLE IF NOT EXISTS alerts(key TEXT PRIMARY KEY, last_sent REAL, count INT);
CREATE TABLE IF NOT EXISTS holder_slots(node TEXT, holder TEXT, slot INT, first_seen REAL, PRIMARY KEY(node, holder));
CREATE TABLE IF NOT EXISTS reset_attempts(ts REAL, username TEXT, ip TEXT, ok INT);
CREATE INDEX IF NOT EXISTS ix_reset_attempts_ts ON reset_attempts(ts);
CREATE TABLE IF NOT EXISTS password_resets(
  id INTEGER PRIMARY KEY, user_id INT, status TEXT, requested REAL, token_hash TEXT, created REAL, expires REAL,
  created_by TEXT, used REAL);
CREATE TABLE IF NOT EXISTS api_keys(
  id INTEGER PRIMARY KEY, user_id INT, name TEXT, prefix TEXT, hash TEXT UNIQUE, created REAL, last_used REAL, revoked REAL);
CREATE TABLE IF NOT EXISTS llm_usage(
  id INTEGER PRIMARY KEY, ts REAL, user_id INT, key_id INT, model TEXT, endpoint TEXT, prompt_tokens INT,
  cached_tokens INT, completion_tokens INT, status INT, ms INT, stream INT);
CREATE INDEX IF NOT EXISTS ix_llm_usage_ts ON llm_usage(ts);
-- LLM API totals per local hour, user, key and model: kept forever (individual requests only LLM_DETAIL_SECS)
CREATE TABLE IF NOT EXISTS llm_usage_hourly(
  hour REAL, user_id INT, key_id INT, model TEXT, requests INT DEFAULT 0, input INT DEFAULT 0, cached INT DEFAULT 0,
  output INT DEFAULT 0, errors INT DEFAULT 0, ok_ms INT DEFAULT 0, ok INT DEFAULT 0, last REAL,
  PRIMARY KEY(hour, user_id, key_id, model));
"""
MIGRATIONS = [  # columns added after the first release; ignored if they already exist
    "ALTER TABLE gpu_procs ADD COLUMN holder TEXT",
    "ALTER TABLE gpu_procs ADD COLUMN what TEXT",
    "ALTER TABLE gpu_procs ADD COLUMN last_active REAL",
    "ALTER TABLE gpu_samples ADD COLUMN node TEXT DEFAULT 'gpu1'",
    "ALTER TABLE sys_samples ADD COLUMN node TEXT DEFAULT 'gpu1'",
    "ALTER TABLE holder_samples ADD COLUMN node TEXT DEFAULT 'gpu1'",
    "ALTER TABLE gpu_procs ADD COLUMN node TEXT DEFAULT 'gpu1'",
    "ALTER TABLE sessions ADD COLUMN node TEXT DEFAULT 'gpu1'",
    "ALTER TABLE ollama_bookings ADD COLUMN node TEXT DEFAULT 'gpu1'",
    "ALTER TABLE users ADD COLUMN perms TEXT",
    "ALTER TABLE users ADD COLUMN pw_changed REAL",   # sessions signed in before this are signed out
    "ALTER TABLE sessions ADD COLUMN resume INT DEFAULT 0",     # queued to resume a paused session
    "ALTER TABLE sessions ADD COLUMN name TEXT",                # the owner's name for the session
    "ALTER TABLE llm_usage ADD COLUMN reasoning_tokens INT",    # thinking tokens (part of completion_tokens); NULL = not recorded
    "ALTER TABLE llm_usage_hourly ADD COLUMN reasoning INT DEFAULT 0",
    "ALTER TABLE api_keys ADD COLUMN expires REAL",
    "ALTER TABLE llm_usage ADD COLUMN ref_cost REAL",          # USD the request would have cost on COST_REF
    "ALTER TABLE llm_usage_hourly ADD COLUMN ref_cost REAL DEFAULT 0",
    "ALTER TABLE api_keys ADD COLUMN warned REAL",    # "expires soon" card posted to Google Chat
    "ALTER TABLE api_keys ADD COLUMN expired_noted REAL",  # "expired" card posted to Google Chat   # the key stops working at this time (created + KEY_TTL_SECS)
    "ALTER TABLE llm_usage ADD COLUMN node TEXT",               # server (replica) that answered; NULL before load balancing
    "ALTER TABLE users ADD COLUMN sec_q TEXT",        # security question id (SECURITY_QUESTIONS)
    "ALTER TABLE api_keys ADD COLUMN max_input INTEGER",
    "ALTER TABLE api_keys ADD COLUMN max_concurrent INTEGER",   # requests running at once; NULL = KEY_CONC_DEFAULT
    "ALTER TABLE llm_usage ADD COLUMN queued_ms INTEGER",       # time the request waited for its key's turn  # input tokens allowed per request; NULL = KEY_INPUT_DEFAULT
    "ALTER TABLE users ADD COLUMN sec_a TEXT",        # salted hash of the normalised answer       # JSON {"perms": [...], "servers": [...]}; NULL = preset of the role
]
N_SLOTS = 8   # categorical colour slots; holders beyond this share the neutral "other" colour

_db_lock = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with db() as c:
        c.executescript(SCHEMA)
        for m in MIGRATIONS:
            try:
                c.execute(m)
            except sqlite3.OperationalError:
                pass  # column already exists
        # colours used to be global; keep the local server's existing colours when moving to per-server colours
        c.execute("""INSERT OR IGNORE INTO holder_slots SELECT ?, holder, slot, first_seen FROM holders WHERE slot >= 0""", (LOCAL,))
        # one user type: older "LLM API only" and custom-permission accounts become regular users
        c.execute("UPDATE users SET role='user', perms=NULL WHERE role NOT IN ('user','admin') OR (role='user' AND perms IS NOT NULL)")
        # keys from before expiry existed: they expire KEY_TTL_SECS after they were created, like new ones
        c.execute("UPDATE api_keys SET expires=created+? WHERE expires IS NULL", (KEY_TTL_SECS,))


def q(sql, args=(), one=False):
    with _db_lock, db() as c:
        cur = c.execute(sql, args)
        rows = [dict(r) for r in cur.fetchall()]
        return (rows[0] if rows else None) if one else rows


def ex(sql, args=()):
    with _db_lock, db() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid


def audit(username, action, detail=""):
    ex("INSERT INTO audit VALUES(?,?,?,?)", (time.time(), username, action, detail))


# ---------------------------------------------------------------- auth
def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    u = q("SELECT id, username, role, status, perms, pw_changed FROM users WHERE id=?", (uid,), one=True)
    if not u or u["status"] != "active" or (u["pw_changed"] or 0) != (session.get("pwv") or 0):
        return None
    u.pop("pw_changed", None)
    eff = user_perms(u)
    u.pop("perms", None)
    return dict(u, can=sorted(eff["perms"]), servers=eff["servers"], custom=eff["custom"])


ROLES = ("user", "admin")   # one user type: notebooks (+ their files) and the LLM API; admins have everything
PERMS = {   # permission -> what it unlocks, in words admins see
    "monitor": "Overview and Processes",
    "notebooks": "Jupyter notebooks",
    "files": "Files",
    "models": "Ollama models",
    "llm": "LLM API",
}
PRESETS = {"user": {"notebooks", "files", "llm"}}


def default_servers():
    return [n["id"] for n in NODES if n.get("sessions_for", "admins") == "all"]


def user_perms(u):
    """-> {perms: set, servers: [node ids for Jupyter sessions], custom: bool} for a users row."""
    if u["role"] == "admin":
        return dict(perms=set(PERMS), servers=[n["id"] for n in NODES if n.get("workspaces")], custom=False)
    return dict(perms=set(PRESETS["user"]), servers=default_servers(), custom=False)


def login_required(admin=False, perm=None):
    """admin: admins only. perm: permission name, or a tuple meaning any of them (admins have all)."""
    need = (perm,) if isinstance(perm, str) else (perm or ())

    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            u = current_user()
            if not u:
                return jsonify(error="Not logged in"), 401
            if admin and u["role"] != "admin":
                return jsonify(error="Admin only"), 403
            if need and not set(need) & set(u["can"]):
                return jsonify(error=f"Your account doesn't have access to {PERMS[need[0]]}. Ask a GPU Hub admin."), 403
            g.user = u
            return fn(*a, **kw)
        return wrapper
    return deco


@app.post("/api/signup")
def signup():
    d = request.get_json(force=True)
    username = (d.get("username") or "").strip().lower()
    pw = d.get("password") or ""
    if len(username) < 3:
        return jsonify(error="Use at least 3 characters for the username."), 400
    if len(username) > 40:
        return jsonify(error="Use at most 40 characters for the username."), 400
    if not re.fullmatch(r"[a-z0-9._-]+", username):
        return jsonify(error="Use only lowercase letters, digits, dot, dash or underscore in the username."), 400
    if len(pw) < 8:
        return jsonify(error="Use at least 8 characters for the password."), 400
    if q("SELECT 1 FROM users WHERE username=?", (username,), one=True):
        return jsonify(error="That username is taken. Pick another one."), 400
    role = "user"
    problem = security_answer_problem(d.get("sec_q"), d.get("sec_a"), pw)
    if problem:
        return jsonify(error=problem), 400
    ex("INSERT INTO users(username,password_hash,role,status,created,sec_q,sec_a) VALUES(?,?,?,?,?,?,?)",
       (username, generate_password_hash(pw), role, "pending", time.time(), d["sec_q"],
        generate_password_hash(normalise_answer(d["sec_a"]))))
    audit(username, "signup", "LLM API only" if role == "llm_user" else "GPU access")
    return jsonify(ok=True, message="Account created. An admin must approve it before you can log in.")


@app.post("/api/login")
def login():
    d = request.get_json(force=True)
    u = q("SELECT * FROM users WHERE username=?", ((d.get("username") or "").strip().lower(),), one=True)
    if not u or not check_password_hash(u["password_hash"], d.get("password") or ""):
        return jsonify(error="Invalid username or password"), 401
    if u["status"] != "active":
        return jsonify(error=f"Account is {u['status']} - ask an admin to approve it"), 403
    session.clear()
    session.permanent = True
    session["uid"] = u["id"]
    session["pwv"] = u["pw_changed"] or 0
    audit(u["username"], "login")
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/me")
def me():
    u = current_user()
    pending = None
    if u and u["role"] == "admin":
        pending = q("SELECT COUNT(*) AS n FROM users WHERE status='pending'", one=True)["n"] + open_reset_requests()
    if u:
        u = dict(u, has_sec_q=bool(q("SELECT sec_a FROM users WHERE id=?", (u["id"],), one=True)["sec_a"]))
    return jsonify(user=u, pending=pending)


# ---------------------------------------------------------------- passwords: change, and admin-issued reset links
RESET_HOURS = 24


def password_problem(username, pw):
    if len(pw) < 8:
        return "Use at least 8 characters for the password."
    if pw.lower() == (username or "").lower():
        return "Don't use your username as your password."
    return None


def set_password(uid, pw):
    now = time.time()
    ex("UPDATE users SET password_hash=?, pw_changed=? WHERE id=?", (generate_password_hash(pw), now, uid))
    return now


def open_reset_requests():
    return q("SELECT COUNT(*) AS n FROM password_resets WHERE status='requested'", one=True)["n"]


SECURITY_QUESTIONS = {
    "pet": "What was the name of your first pet?",
    "school": "What was the name of your first school?",
    "street": "What is the name of the street you grew up on?",
    "nickname": "What was your childhood nickname?",
    "vehicle": "What was the make and model of your first car or bike?",
    "friend": "What is the first name of your oldest friend?",
    "city": "In which city or town did your parents meet?",
}
RESET_MAX_FAILS = 5          # wrong answers per account before it locks
RESET_LOCK_SECS = 1800
RESET_MAX_PER_IP = 20        # answer attempts per network address per hour


def normalise_answer(a):
    return " ".join((a or "").lower().split())


def security_answer_problem(qid, answer, password=""):
    if qid not in SECURITY_QUESTIONS:
        return "Choose a security question."
    a = normalise_answer(answer)
    if len(a) < 3:
        return "Use at least 3 characters for the security answer."
    if password and a == normalise_answer(password):
        return "Your security answer can't be the same as your password."
    return None


def _client_ip():
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()


@app.get("/api/security-questions")
def api_security_questions():
    return jsonify(questions=[dict(id=k, text=v) for k, v in SECURITY_QUESTIONS.items()])


@app.post("/api/password/question")
def api_password_question():
    """Step 1 of 'Forgot your password?'. Unknown usernames get a stable made-up question, so the form
    can't be used to find out which accounts exist."""
    name = ((request.get_json(force=True) or {}).get("username") or "").strip().lower()[:40]
    if not name:
        return jsonify(error="Enter your username."), 400
    u = q("SELECT sec_q FROM users WHERE username=? AND status='active'", (name,), one=True)
    qid = u["sec_q"] if u and u["sec_q"] in SECURITY_QUESTIONS else None
    if not qid:
        keys = sorted(SECURITY_QUESTIONS)
        qid = keys[int(hashlib.sha256((app.secret_key if isinstance(app.secret_key, str) else app.secret_key.hex()) .encode()
                                      + name.encode()).hexdigest(), 16) % len(keys)]
    return jsonify(question=SECURITY_QUESTIONS[qid])


@app.post("/api/password/answer-reset")
def api_password_answer_reset():
    """Step 2: the right answer sets a new password and signs out every session of the account."""
    d = request.get_json(force=True) or {}
    name = (d.get("username") or "").strip().lower()[:40]
    ip, now = _client_ip(), time.time()
    fails = q("SELECT COUNT(*) AS n FROM reset_attempts WHERE username=? AND ok=0 AND ts > ?", (name, now - RESET_LOCK_SECS), one=True)["n"]
    by_ip = q("SELECT COUNT(*) AS n FROM reset_attempts WHERE ip=? AND ts > ?", (ip, now - 3600), one=True)["n"]
    if fails >= RESET_MAX_FAILS or by_ip >= RESET_MAX_PER_IP:
        return jsonify(error="Too many tries. Wait 30 minutes and try again, or ask a GPU Hub admin for a reset link."), 429
    u = q("SELECT id, username, sec_a FROM users WHERE username=? AND status='active'", (name,), one=True)
    ok = bool(u and u["sec_a"] and check_password_hash(u["sec_a"], normalise_answer(d.get("answer"))))
    ex("INSERT INTO reset_attempts VALUES(?,?,?,?)", (now, name, ip, int(ok)))
    if not ok:
        audit(name or "?", "password_reset_answer_failed", f"from {ip}")
        left = RESET_MAX_FAILS - fails - 1
        return jsonify(error="That answer doesn't match. Check the spelling and try again"
                             + (f" ({left} tr{'y' if left == 1 else 'ies'} left)." if left > 0 else ".")
                             + " If you never set a security question, ask a GPU Hub admin for a reset link."), 400
    problem = password_problem(u["username"], d.get("password") or "")
    if problem:
        return jsonify(error=problem), 400
    set_password(u["id"], d["password"])
    ex("UPDATE password_resets SET status='superseded' WHERE user_id=? AND status IN ('requested','issued')", (u["id"],))
    audit(u["username"], "password_changed", "with their security question")
    session.clear()
    return jsonify(ok=True, username=u["username"], message="Password reset. Sign in with your new password.")


@app.post("/api/account/security-question")
@login_required()
def api_set_security_question():
    d = request.get_json(force=True) or {}
    u = q("SELECT * FROM users WHERE id=?", (g.user["id"],), one=True)
    if not check_password_hash(u["password_hash"], d.get("current") or ""):
        return jsonify(error="Your current password isn't right."), 400
    problem = security_answer_problem(d.get("question"), d.get("answer"), d.get("current") or "")
    if problem:
        return jsonify(error=problem), 400
    ex("UPDATE users SET sec_q=?, sec_a=? WHERE id=?", (d["question"], generate_password_hash(normalise_answer(d["answer"])), u["id"]))
    audit(u["username"], "security_question_set")
    return jsonify(ok=True, message="Security question saved. You can now reset your password yourself.")


@app.post("/api/password/change")
@login_required()
def api_password_change():
    d = request.get_json(force=True)
    u = q("SELECT * FROM users WHERE id=?", (g.user["id"],), one=True)
    if not check_password_hash(u["password_hash"], d.get("current") or ""):
        return jsonify(error="Your current password isn't right."), 400
    new = d.get("new") or ""
    problem = password_problem(u["username"], new)
    if problem:
        return jsonify(error=problem), 400
    session["pwv"] = set_password(u["id"], new)      # this browser stays signed in; all others are signed out
    audit(u["username"], "password_changed", "by the account holder")
    return jsonify(ok=True, message="Password changed. Other browsers signed in to your account have been signed out.")


@app.post("/api/password/request")
def api_password_request():
    """'Forgot your password?': asks the admins for a reset link. Same answer whether or not the account exists."""
    name = ((request.get_json(force=True) or {}).get("username") or "").strip().lower()[:40]
    u = q("SELECT id, username, status FROM users WHERE username=?", (name,), one=True)
    if u and u["status"] == "active":
        recent = q("""SELECT 1 FROM password_resets WHERE user_id=? AND status='requested' AND requested > ?""",
                   (u["id"], time.time() - 600), one=True)
        if not recent:
            ex("UPDATE password_resets SET status='superseded' WHERE user_id=? AND status='requested'", (u["id"],))
            ex("INSERT INTO password_resets(user_id,status,requested) VALUES(?, 'requested', ?)", (u["id"], time.time()))
            audit(u["username"], "password_reset_requested")
    return jsonify(ok=True, message="If that account exists, the GPU Hub admins have been asked to send you a reset link.")


@app.post("/api/admin/users/<int:uid>/reset-link")
@login_required(admin=True)
def api_admin_reset_link(uid):
    u = q("SELECT id, username, status FROM users WHERE id=?", (uid,), one=True)
    if not u:
        return jsonify(error="No such user"), 404
    if u["status"] != "active":
        return jsonify(error="Enable the account first."), 400
    token = secrets.token_urlsafe(32)
    now = time.time()
    ex("UPDATE password_resets SET status='superseded' WHERE user_id=? AND status IN ('requested','issued')", (uid,))
    ex("""INSERT INTO password_resets(user_id,status,token_hash,created,expires,created_by) VALUES(?, 'issued', ?, ?, ?, ?)""",
       (uid, hashlib.sha256(token.encode()).hexdigest(), now, now + RESET_HOURS * 3600, g.user["username"]))
    audit(g.user["username"], "password_reset_link", f"for {u['username']}")
    return jsonify(ok=True, link=f"{public_base()}/#/reset/{token}", hours=RESET_HOURS, username=u["username"])


@app.post("/api/admin/resets/<int:rid>/dismiss")
@login_required(admin=True)
def api_admin_reset_dismiss(rid):
    ex("UPDATE password_resets SET status='dismissed' WHERE id=? AND status='requested'", (rid,))
    audit(g.user["username"], "password_reset_dismissed", f"request {rid}")
    return jsonify(ok=True, message="Request dismissed.")


def _reset_row(token):
    if not token or len(token) > 100:
        return None
    return q("""SELECT r.id, r.user_id, u.username FROM password_resets r JOIN users u ON u.id=r.user_id
                WHERE r.token_hash=? AND r.status='issued' AND r.expires > ? AND u.status='active'""",
             (hashlib.sha256(token.encode()).hexdigest(), time.time()), one=True)


@app.post("/api/password/reset/check")
def api_password_reset_check():
    r = _reset_row((request.get_json(force=True) or {}).get("token"))
    if not r:
        return jsonify(error="This reset link has expired or was already used. Ask a GPU Hub admin for a new one."), 400
    return jsonify(ok=True, username=r["username"])


@app.post("/api/password/reset")
def api_password_reset():
    d = request.get_json(force=True)
    r = _reset_row(d.get("token"))
    if not r:
        return jsonify(error="This reset link has expired or was already used. Ask a GPU Hub admin for a new one."), 400
    problem = password_problem(r["username"], d.get("password") or "")
    if problem:
        return jsonify(error=problem), 400
    set_password(r["user_id"], d["password"])        # signs out every existing session of this account
    ex("UPDATE password_resets SET status='used', used=? WHERE id=?", (time.time(), r["id"]))
    audit(r["username"], "password_changed", "with an admin reset link")
    session.clear()
    return jsonify(ok=True, username=r["username"], message="Password saved. Sign in with your new password.")


@app.get("/api/admin/users")
@login_required(admin=True)
def admin_users():
    users = q("SELECT id, username, role, status, created, perms FROM users ORDER BY created DESC")
    for u in users:
        eff = user_perms(u)
        u.pop("perms")
        u.update(can=sorted(eff["perms"]), servers=eff["servers"], custom=eff["custom"])
    resets = q("""SELECT r.id, r.requested, u.id AS user_id, u.username FROM password_resets r JOIN users u ON u.id=r.user_id
                  WHERE r.status='requested' ORDER BY r.requested""")
    return jsonify(users=users, resets=resets, perms=PERMS, presets={k: sorted(v) for k, v in PRESETS.items()},
                   default_servers=default_servers(), nodes=[dict(id=n["id"], label=n["label"]) for n in NODES if n.get("workspaces")])


@app.post("/api/admin/users/<int:uid>")
@login_required(admin=True)
def admin_update_user(uid):
    d = request.get_json(force=True)
    u = q("SELECT * FROM users WHERE id=?", (uid,), one=True)
    if not u:
        return jsonify(error="No such user"), 404
    if uid == g.user["id"]:
        return jsonify(error="You cannot change your own account here"), 400
    if d.get("reject"):
        if u["status"] != "pending":
            return jsonify(error="Only pending sign-ups can be rejected"), 400
        ex("DELETE FROM users WHERE id=?", (uid,))
        audit(g.user["username"], "reject_user", u["username"])
        return jsonify(ok=True, message=f"Rejected {u['username']}")
    status = d.get("status", u["status"])
    role = d.get("role", u["role"])
    if status not in ("pending", "active", "disabled") or role not in ROLES:
        return jsonify(error="Bad status/role"), 400
    perms = u["perms"]
    if "role" in d:
        perms = None                                 # choosing a preset resets custom permissions
    if "perms" in d and role != "admin":
        want = set(d["perms"] or []) & set(PERMS)
        servers = sorted(x for x in (d.get("servers") or []) if x in NODE_BY_ID)
        # store a preset when the switches match one exactly, so later preset changes apply to them
        preset = next((r for r, ps in PRESETS.items() if ps == want), None)
        if preset and servers == sorted(default_servers()):
            role, perms = preset, None
        else:
            role, perms = "user", json.dumps(dict(perms=sorted(want), servers=servers))
    if role == "admin":
        perms = None
    ex("UPDATE users SET status=?, role=?, perms=? WHERE id=?", (status, role, perms, uid))
    if perms:
        p = json.loads(perms)
        detail = f"{u['username']}: status={status} role=custom ({', '.join(PERMS[x] for x in p['perms']) or 'nothing'}"
        if "notebooks" in p["perms"]:
            detail += f"; notebooks on {', '.join(NODE_BY_ID[x]['label'] for x in p['servers']) or 'no server'}"
        detail += ")"
    else:
        detail = f"{u['username']}: status={status} role={role}"
    audit(g.user["username"], "update_user", detail)
    return jsonify(ok=True, message=f"Updated {u['username']}")


@app.get("/api/admin/audit")
@login_required(admin=True)
def admin_audit():
    return jsonify(rows=q("SELECT * FROM audit ORDER BY ts DESC LIMIT 1000"))


# ---------------------------------------------------------------- GPU / system sampling
# ---- GPU servers ("nodes"). The local one is sampled directly; others over SSH (read-only collector script).
NODES_FILE = DATA / "nodes.json"
# sessions_for: who may start Jupyter sessions there ("all" or "admins"). The real addresses live in data/nodes.json;
# these defaults only fill in settings missing there (GPU1_HOST / GPU2_HOST are placeholders).
DEFAULT_NODES = [
    dict(id="gpu1", label="GPU 1", host="GPU1_HOST", local=True, sessions_for="admins",
         ollama="http://127.0.0.1:11434", ollama_models_path="/usr/share/ollama",
         workspaces=str(WORKSPACES), runtime=str(RUNTIME)),
    dict(id="gpu2", label="GPU 2", host="GPU2_HOST", ssh="utkarsh.sanwal@GPU2_HOST", python="~/anaconda3/bin/python",
         sessions_for="all", ollama_port=11434, ollama_models_path="/home/utkarsh.sanwal/.ollama/models",
         workspaces="/home/utkarsh.sanwal/gpuhub/workspaces", runtime="/home/utkarsh.sanwal/gpuhub/runtime",
         helper="/home/utkarsh.sanwal/gpuhub/fs_helper.py"),
]


def load_nodes():
    """nodes.json, with settings added in later versions filled in from the defaults (existing values win)."""
    nodes = json.loads(NODES_FILE.read_text()) if NODES_FILE.exists() else []
    by_id = {n["id"]: n for n in nodes}
    for d in DEFAULT_NODES:
        if d["id"] in by_id:
            for k, v in d.items():
                by_id[d["id"]].setdefault(k, v)
        else:
            nodes.append(dict(d))
    NODES_FILE.write_text(json.dumps(nodes, indent=2))
    return nodes


NODES = load_nodes()
NODE_BY_ID = {n["id"]: n for n in NODES}
LOCAL = next(n["id"] for n in NODES if n.get("local"))
COLLECTOR = (BASE / "deploy" / "remote_collect.py").read_text()


def _blank_state():
    return {"gpus": [], "procs": [], "sys": {}, "disks": [], "alerts": [], "ts": 0, "error": None, "os_user": None}


NODE_STATE = {n["id"]: _blank_state() for n in NODES}
STATE = NODE_STATE[LOCAL]          # the local node; sessions and Ollama code use this name
_state_lock = threading.Lock()


def nvsmi(args):
    out = subprocess.run(["nvidia-smi", *args, "--format=csv,noheader,nounits"],
                         capture_output=True, text=True, timeout=15)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "nvidia-smi failed")
    return [[x.strip() for x in line.split(",")] for line in out.stdout.strip().splitlines() if line.strip()]


def _num(x, cast=float):
    try:
        return cast(float(x))
    except (TypeError, ValueError):
        return None


def classify(owner, cmd):
    if owner == "ollama":
        return "ollama-shared"
    low = (cmd or "").lower()
    if "ollama" in low:
        return "ollama-private"
    if "vllm" in low:
        return "vllm"
    return "external"


def describe(owner, cmd, name, container):
    """-> (holder key, who, what) in plain words. Holder = who the GPU memory is attributed to."""
    low = (cmd or "").lower()
    if owner == "ollama":
        holder, who = "ollama:shared", "Ollama (shared)"
    elif container and container.get("session"):
        holder, who = session_holder(container["user"])
    elif not container and ("vllm" in low or "omlx" in low) and " serve " in low and any(
            x["runner"] == "native" and f"--port {x['port']}" in (cmd or "") for x in llm_backends()):
        bk = next(x for x in llm_backends() if x["runner"] == "native" and f"--port {x['port']}" in (cmd or ""))
        holder, who = f"llm:{bk['id']}", f"LLM API ({bk['model']})"
    elif container and container.get("name", "").startswith("gpuhub-vllm-"):
        holder, who = f"llm:{container['name']}", "LLM API (" + next((x["model"] for x in llm_backends()
                                                                       if x.get("container") == container["name"]), "vLLM") + ")"
    elif container:
        holder, who = f"ctr:{container['name']}", container["name"]
    else:
        holder, who = f"user:{owner}", owner
    if "ipykernel" in low:
        what = "Jupyter notebook kernel"
    elif "vllm" in low:
        what = "vLLM model server"
    elif "omlx" in low:
        what = "oMLX model server"
    elif "ollama" in low:
        what = "Ollama model"
    else:
        args = (cmd or "").split()
        script = next((a for a in args[1:] if a.endswith(".py")), None)
        exe = os.path.basename(args[0]) if args else (name or "?")
        what = f"{exe} {os.path.basename(script)}" if script else exe
    return holder, who, what


_holder_slots = {}


def holder_slot(holder, who, kind, node=None):
    """Stable colour slot per holder *on one server* - colour follows the entity, never its rank.
    Each server has its own 8 colours, so a busy second server doesn't push holders into grey."""
    node = node or LOCAL
    key = (node, holder)
    if key not in _holder_slots:
        ex("INSERT OR IGNORE INTO holders VALUES(?,?,?,?,?)", (holder, who, kind, -1, time.time()))   # label lookup
        row = q("SELECT slot FROM holder_slots WHERE node=? AND holder=?", key, one=True)
        if row is None:
            used = {r["slot"] for r in q("SELECT slot FROM holder_slots WHERE node=? AND slot >= 0", (node,))}
            free = [i for i in range(N_SLOTS) if i not in used]
            if not free:
                # reuse the colour of a holder that hasn't held GPU memory on this server for 7 days
                stale = q("""SELECT h.holder, h.slot FROM holder_slots h WHERE h.node=? AND h.slot >= 0 AND NOT EXISTS
                             (SELECT 1 FROM holder_samples s WHERE s.holder=h.holder AND s.node=h.node AND s.ts > ?)
                             ORDER BY h.first_seen LIMIT 1""", (node, time.time() - 7 * 86400), one=True)
                if stale:
                    ex("UPDATE holder_slots SET slot=-1 WHERE node=? AND holder=?", (node, stale["holder"]))
                    _holder_slots.pop((node, stale["holder"]), None)
                    free = [stale["slot"]]
            slot = free[0] if free else -1
            ex("INSERT OR IGNORE INTO holder_slots VALUES(?,?,?,?)", (node, holder, slot, time.time()))
            row = {"slot": slot}
        _holder_slots[key] = row["slot"]
    return _holder_slots[key]


def gpu_activity():
    """Per-process GPU (SM) utilisation from `nvidia-smi pmon`; '-' means no activity in the sample window."""
    try:
        out = subprocess.run(["nvidia-smi", "pmon", "-c", "1", "-s", "u"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    res = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if line.startswith("#") or len(parts) < 4 or not parts[1].isdigit():
            continue
        res[int(parts[1])] = 0 if parts[3] == "-" else (_num(parts[3], int) or 0)
    return res


_observed = {}   # (pid, start_time) -> {"first_seen", "last_active"}


def disk_health():
    """Disks that matter for this server, de-duplicated by device."""
    out, seen = [], set()
    for path, label in (("/", "System disk"), (str(BASE), "Home disk"), (OLLAMA_MODELS_PATH, "Ollama models")):
        try:
            st = os.statvfs(path)
            dev = os.stat(path).st_dev
        except OSError:
            continue
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        if dev in seen:
            for d in out:
                if d["dev"] == dev and label == "Ollama models":
                    d["also"] = "stores Ollama models"
            continue
        seen.add(dev)
        mount = path
        while not os.path.ismount(mount):
            mount = os.path.dirname(mount)
        out.append(dict(dev=dev, label=label, mount=mount, total=total, free=free, also=""))
    for d in out:
        d.pop("dev")
    return out


def health_alerts(gpus, sysinfo, disks, node=None):
    alerts = []
    for d in disks:
        pct_free = 100 * d["free"] / d["total"] if d["total"] else 100
        gb = d["free"] / 2**30
        where = f"{d['label']} ({d['mount']})"
        if pct_free < 5 or gb < 5:
            alerts.append(dict(level="critical", text=f"{where} is {100 - pct_free:.0f}% full, with {gb:.1f} GB left."
                               + (" Model downloads are paused." if d["also"] or d["label"] == "Ollama models" else "")))
        elif pct_free < 10:
            alerts.append(dict(level="warning", text=f"{where} is {100 - pct_free:.0f}% full, with {gb:.0f} GB left."))
    for x in gpus:
        if x["temp"] is not None and x["temp"] >= 85:
            alerts.append(dict(level="critical", text=f"GPU {x['index']} is running hot at {x['temp']} °C."))
        elif x["temp"] is not None and x["temp"] >= 80:
            alerts.append(dict(level="warning", text=f"GPU {x['index']} is warm at {x['temp']} °C."))
    avail = sysinfo["ram_total"] - sysinfo["ram_used"]
    if avail < 0.05 * sysinfo["ram_total"]:
        alerts.append(dict(level="critical", text=f"RAM is almost used up, with {avail/1024:.1f} GB available."))
    elif avail < 0.10 * sysinfo["ram_total"]:
        alerts.append(dict(level="warning", text=f"RAM is low, with {avail/1024:.1f} GB available."))
    if node and len(NODES) > 1:
        n = NODE_BY_ID[node]
        for a in alerts:
            a.update(node=node, text=f"{n['label']} ({n['host']}): {a['text']}")
    return alerts


_CID_RE = re.compile(r"(?:docker[-/])([0-9a-f]{64})")
_containers = {}   # container id -> {id, name, image, restart, project} (cached)


def container_of(pid):
    """Return container info if `pid` runs inside a Docker container, else None."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            m = _CID_RE.search(f.read())
    except OSError:
        return None
    if not m:
        return None
    cid = m.group(1)
    if cid not in _containers:
        info = dict(id=cid[:12], full_id=cid, name=cid[:12], image="?", restart="", project="", session=None, user=None)
        try:
            out = subprocess.run(["docker", "inspect", "--format",
                                  '{{.Name}}|{{.Config.Image}}|{{.HostConfig.RestartPolicy.Name}}|'
                                  '{{index .Config.Labels "com.docker.compose.project"}}|'
                                  '{{index .Config.Labels "gpuhub.session"}}|{{index .Config.Labels "gpuhub.user"}}', cid],
                                 capture_output=True, text=True, timeout=10)
            if out.returncode == 0:
                name, image, restart, project, sess, user = (out.stdout.strip().split("|") + [""] * 6)[:6]
                info.update(name=name.lstrip("/"), image=image, restart=restart, project=project,
                            session=int(sess) if sess.isdigit() else None, user=user or None)
        except (OSError, subprocess.TimeoutExpired):
            pass
        _containers[cid] = info
    return _containers[cid]


def start_ticks(pid):
    """Process start time in clock ticks (field 22 of /proc/<pid>/stat) - stable ID against PID reuse."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            s = f.read()
        return s[s.rindex(")") + 2:].split()[19]
    except (OSError, IndexError):
        return None


def collect_local():
    """Raw sample of this server, in the same shape remote_collect.py prints."""
    gpus = []
    for r in nvsmi(["--query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,"
                    "temperature.gpu,power.draw,power.limit"]):
        gpus.append(dict(index=int(r[0]), uuid=r[1], name=r[2], util=_num(r[3], int),
                         mem_used=_num(r[4], int), mem_total=_num(r[5], int),
                         temp=_num(r[6], int), power=_num(r[7]), power_limit=_num(r[8])))
    uuid2idx = {x["uuid"]: x["index"] for x in gpus}
    procs = []
    for r in nvsmi(["--query-compute-apps=gpu_uuid,pid,process_name,used_memory"]):
        pid = _num(r[1], int)
        if pid is None:
            continue
        owner, cmd, st, rss = "?", r[2], 0.0, None
        try:
            p = psutil.Process(pid)
            with p.oneshot():
                owner = p.username()
                st = p.create_time()
                cmd = " ".join(p.cmdline()) or r[2]
                rss = p.memory_info().rss // (1024 * 1024)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        procs.append(dict(gpu=uuid2idx.get(r[0], 0), pid=pid, name=r[2], owner=owner, cmd=cmd[:500],
                          start_time=st, ticks=start_ticks(pid), mem=_num(r[3], int) or 0, rss_mb=rss,
                          container=container_of(pid)))
    act = gpu_activity() if procs else {}
    for p in procs:
        p["util"] = act.get(p["pid"])
    vm = psutil.virtual_memory()
    sysinfo = dict(cpu=psutil.cpu_percent(interval=None), cores=psutil.cpu_count(), load=os.getloadavg(),
                   ram_used=(vm.total - vm.available) // 2**20, ram_total=vm.total // 2**20)
    return dict(gpus=gpus, procs=procs, sys=sysinfo, disks=disk_health(), os_user=PORTAL_OS_USER)


def collect_remote(n):
    """Run the read-only collector on a remote server over one persistent SSH connection."""
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15",
           "-o", "ControlMaster=auto", "-o", f"ControlPath={Path.home()}/.ssh/gpuhub-%r@%h:%p", "-o", "ControlPersist=10m",
           n["ssh"], f"{n.get('python', 'python3')} -"]
    r = subprocess.run(cmd, input=COLLECTOR, capture_output=True, text=True, timeout=45)
    if r.returncode != 0:
        raise RuntimeError((r.stderr.strip() or "ssh failed")[-300:])
    return json.loads(r.stdout.strip().splitlines()[-1])


def ingest(node, raw, now):
    """Describe, attribute and record one sample of one server."""
    remote = node != LOCAL
    label = NODE_BY_ID[node]["label"]
    procs = raw["procs"]
    live = set()
    for p in procs:
        holder, who, what = describe(p["owner"], p["cmd"], p["name"], p["container"])
        nb = SESS_PIDS.get((node, p["pid"]), (None, None))[1]
        if nb:
            what = f"Jupyter kernel ({os.path.basename(nb)})"
        if remote and holder == "ollama:shared":      # a different Ollama than the one GPU Hub manages
            holder, who = f"ollama:{node}", f"Ollama ({label})"
        p.update(node=node, holder=holder, who=who, what=what, category=classify(p["owner"], p["cmd"]))
        k = (node, p["pid"], p["start_time"])
        live.add(k)
        o = _observed.get(k)
        if o is None:
            row = q("SELECT first_seen, last_active FROM gpu_procs WHERE pid=? AND start_time=?",
                    (p["pid"], p["start_time"]), one=True)
            o = _observed[k] = dict(first_seen=row["first_seen"] if row else now,
                                    last_active=row["last_active"] if row else None)
        if p.get("util"):
            o["last_active"] = now
        p["first_seen"], p["last_active"] = o["first_seen"], o["last_active"]
        p["idle_secs"] = now - (o["last_active"] or o["first_seen"])
        p["slot"] = holder_slot(holder, who, "container" if p["container"] else
                                ("ollama" if holder.startswith("ollama") else "user"), node)
    for k in [k for k in _observed if k[0] == node and k not in live]:
        del _observed[k]
    gpus, sysinfo, disks = raw["gpus"], raw["sys"], raw["disks"]
    alerts = health_alerts(gpus, sysinfo, disks, node)
    by_holder = {}
    for p in procs:
        by_holder[p["holder"]] = by_holder.get(p["holder"], 0) + p["mem"]
    with _db_lock, db() as c:
        for x in gpus:
            c.execute("INSERT INTO gpu_samples(ts,gpu,util,mem_used,mem_total,temp,power,node) VALUES(?,?,?,?,?,?,?,?)",
                      (now, x["index"], x["util"], x["mem_used"], x["mem_total"], x["temp"], x["power"], node))
        c.execute("INSERT INTO sys_samples(ts,cpu,ram_used,ram_total,load1,node) VALUES(?,?,?,?,?,?)",
                  (now, sysinfo["cpu"], sysinfo["ram_used"], sysinfo["ram_total"], sysinfo["load"][0], node))
        for h, mem in by_holder.items():
            c.execute("INSERT INTO holder_samples(ts,holder,mem,node) VALUES(?,?,?,?)", (now, h, mem, node))
        for p in procs:
            c.execute("""INSERT INTO gpu_procs(pid,start_time,owner,name,cmd,category,first_seen,last_seen,
                                               last_mem,max_mem,holder,what,last_active,node)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                         ON CONFLICT(pid,start_time) DO UPDATE SET last_seen=excluded.last_seen,
                         last_mem=excluded.last_mem, max_mem=MAX(max_mem, excluded.last_mem),
                         holder=excluded.holder, what=excluded.what, last_active=excluded.last_active""",
                      (p["pid"], p["start_time"], p["owner"], p["name"], p["cmd"], p["category"],
                       now, now, p["mem"], p["mem"], p["holder"], p["what"], p["last_active"], node))
    with _state_lock:
        NODE_STATE[node].update(gpus=gpus, procs=procs, sys=sysinfo, disks=disks, alerts=alerts, ts=now,
                                error=None, os_user=raw.get("os_user"), hostname=raw.get("hostname"))


def sample_once():
    ingest(LOCAL, collect_local(), time.time())


def node_loop(n):
    """Poll one remote server for as long as the portal runs."""
    while True:
        t0 = time.time()
        try:
            ingest(n["id"], collect_remote(n), time.time())
        except Exception as e:
            with _state_lock:
                NODE_STATE[n["id"]]["error"] = str(e)[:300]
        time.sleep(max(1, SAMPLE_SECS - (time.time() - t0)))


def sampler_loop():
    psutil.cpu_percent(interval=None, percpu=True)
    for n in NODES:
        if not n.get("local"):
            threading.Thread(target=node_loop, args=(n,), daemon=True).start()
    last_prune = last_req_prune = 0
    while True:
        try:
            sample_once()
        except Exception as e:  # keep sampling even if one round fails
            with _state_lock:
                STATE["error"] = str(e)
        if time.time() - last_prune > 3600:
            cut = time.time() - RETENTION_DAYS * 86400
            for t in ("gpu_samples", "sys_samples", "holder_samples"):
                ex(f"DELETE FROM {t} WHERE ts < ?", (cut,))
            ex("DELETE FROM gpu_procs WHERE last_seen < ?", (time.time() - 30 * 86400,))
            last_prune = time.time()
        if time.time() - last_req_prune > 300:            # individual requests: every 5 minutes, so 2 hours means 2 hours
            ex("DELETE FROM llm_usage WHERE ts < ?", (time.time() - LLM_DETAIL_SECS,))
            last_req_prune = time.time()
        time.sleep(SAMPLE_SECS)


def gpu_free_mib(gpu=0, node=None):
    with _state_lock:
        for x in NODE_STATE[node or LOCAL]["gpus"]:
            if x["index"] == gpu and x["mem_total"] is not None:
                return x["mem_total"] - x["mem_used"]
    return None


@app.get("/api/status")
@login_required(perm=("monitor", "notebooks", "files", "models"))
def api_status():
    with _state_lock:
        st = json.loads(json.dumps(STATE))
    st["now"] = time.time()
    st["sample_age"] = st["now"] - st["ts"] if st["ts"] else None
    reserved = {n["id"]: {} for n in NODES}
    for s in q("""SELECT s.id, s.gpu_mib, s.node, u.username FROM sessions s JOIN users u ON u.id=s.user_id
                  WHERE s.status IN ('starting','running')"""):
        node = s["node"] or LOCAL
        used = (SESSINFO.get(s["id"]) or {}).get("gpu_mib", 0)
        if s["gpu_mib"] - used >= 256 and node in reserved:      # ignore rounding-sized gaps
            holder, who = session_holder(s["username"])
            r = reserved[node].setdefault(holder, dict(holder=holder, who=who, mib=0, slot=holder_slot(holder, who, "jupyter", node)))
            r["mib"] += s["gpu_mib"] - used
    st["reserved"] = list(reserved[LOCAL].values())
    if g.user["role"] != "admin":          # command lines can contain paths/tokens - admins only
        for p in st["procs"]:
            p["cmd"] = p["what"]
    with _stops_lock:
        for k in [k for k, v in STOPS.items() if v["status"] != "stopping" and time.time() - v["ts"] > 120]:
            del STOPS[k]
        st["stops"] = dict(STOPS)
    if g.user["role"] == "admin":
        st["kill_helper"] = kill_helper_available()
        st["os_user"] = PORTAL_OS_USER
    nodes = []
    with _state_lock:
        snap = json.loads(json.dumps(NODE_STATE))
    for n in NODES:
        ns = snap[n["id"]]
        if g.user["role"] != "admin":
            for p in ns["procs"]:
                p["cmd"] = p.get("what", p["name"])
        nodes.append(dict(id=n["id"], label=n["label"], host=n["host"], local=bool(n.get("local")), kind=n.get("kind", "gpu"),
                          hostname=ns.get("hostname"), gpus=ns["gpus"], procs=ns["procs"], sys=ns["sys"],
                          disks=ns["disks"], alerts=ns["alerts"], error=ns["error"],
                          age=st["now"] - ns["ts"] if ns["ts"] else None,
                          os_user=ns.get("os_user") if g.user["role"] == "admin" else None,
                          kill_helper=(kill_helper_available() if n.get("local") else False) if g.user["role"] == "admin" else None,
                          reserved=list(reserved[n["id"]].values())))
    st["nodes"] = nodes
    return jsonify(st)


@app.get("/api/history")
@login_required(perm="monitor")
def api_history():
    hours = min(max(float(request.args.get("hours", 1)), 0.25), 24 * RETENTION_DAYS)
    now = time.time()
    since = now - hours * 3600
    bucket = max(SAMPLE_SECS, hours * 3600 / 240)
    gpu = q("""SELECT node, CAST(ts/? AS INT) AS b, AVG(ts) AS t, gpu, AVG(util) util, MAX(util) util_max, AVG(mem_used) mem_used,
               MAX(mem_total) mem_total, AVG(temp) temp, AVG(power) power
               FROM gpu_samples WHERE ts>=? GROUP BY node, b, gpu ORDER BY t""", (bucket, since))
    sysr = q("""SELECT node, CAST(ts/? AS INT) AS b, AVG(ts) AS t, AVG(cpu) cpu, AVG(ram_used) ram_used,
                MAX(ram_total) ram_total FROM sys_samples WHERE ts>=? GROUP BY node, b ORDER BY t""", (bucket, since))
    labels = {r["holder"]: r["label"] for r in q("SELECT holder, label FROM holders")}
    per_node = {}
    for n in NODES:
        nid = n["id"]
        meta = {r["holder"]: dict(label=labels.get(r["holder"], r["holder"]), slot=r["slot"])
                for r in q("SELECT holder, slot FROM holder_slots WHERE node=?", (nid,))}
        # GPU memory per holder: SUM over the bucket / samples in the bucket = average, absent holders count as 0
        counts = {r["b"]: r for r in q("""SELECT CAST(ts/? AS INT) AS b, COUNT(DISTINCT ts) AS n, AVG(ts) AS t
                                          FROM holder_samples WHERE ts>=? AND node=? GROUP BY b""", (bucket, since, nid))}
        hs = {}
        for r in q("""SELECT CAST(ts/? AS INT) AS b, holder, SUM(mem) AS mem FROM holder_samples
                      WHERE ts>=? AND node=? GROUP BY b, holder""", (bucket, since, nid)):
            if r["b"] in counts:
                hs.setdefault(r["holder"], {})[r["b"]] = r["mem"] / counts[r["b"]]["n"]
        order = sorted(counts)
        holders = [dict(holder=h, label=meta.get(h, {}).get("label", h), slot=meta.get(h, {}).get("slot", -1),
                        values=[round(v.get(b, 0)) for b in order]) for h, v in hs.items()]
        holders.sort(key=lambda x: (x["slot"] < 0, x["slot"]))
        first = q("SELECT MIN(ts) AS t FROM sys_samples WHERE node=?", (nid,), one=True)
        per_node[nid] = dict(holder_t=[counts[b]["t"] for b in order], holders=holders,
                             first=first["t"] if first else None,
                             events=q("""SELECT ts, username, action, detail FROM audit WHERE ts>=? AND action IN
                                         ('ollama_loaded','ollama_released','ollama_expired','ollama_force_unload',
                                          'stop_done','ollama_pull_done','session_running','session_stopped')
                                         AND (detail LIKE ? OR (? AND detail NOT LIKE '%[gpu%]%')) ORDER BY ts LIMIT 300""",
                                      (since, f"%[{nid}]%", 1 if n.get("local") else 0)))
    return jsonify(gpu=gpu, sys=sysr, bucket=bucket, since=since, now=now, nodes=per_node,
                   node_list=[dict(id=n["id"], label=n["label"], host=n["host"]) for n in NODES])


@app.get("/api/procs/history")
@login_required(perm="monitor")
def api_proc_history():
    rows = q("SELECT * FROM gpu_procs ORDER BY last_seen DESC LIMIT 400")
    if g.user["role"] != "admin":
        for r in rows:
            r["cmd"] = r.get("what") or r["name"]
    return jsonify(rows=rows, now=time.time())


# ---------------------------------------------------------------- stop GPU processes (admin)
KILL_HELPER = "/usr/local/sbin/gpuhub-kill"
PORTAL_OS_USER = psutil.Process(os.getpid()).username()   # Linux user the portal runs as
STOP_GRACE = 15
STOPS = {}            # "pid:ticks" -> {status: stopping|stopped|failed, msg, ts, by}
_stops_lock = threading.Lock()
_helper_cache = {"ts": 0, "ok": False}


def kill_helper_available():
    if time.time() - _helper_cache["ts"] > 60:
        try:
            r = subprocess.run(["sudo", "-n", "-l", KILL_HELPER], capture_output=True, timeout=10)
            _helper_cache["ok"] = r.returncode == 0 and os.path.exists(KILL_HELPER)
        except (OSError, subprocess.TimeoutExpired):
            _helper_cache["ok"] = False
        _helper_cache["ts"] = time.time()
    return _helper_cache["ok"]


def _set_stop(key, status, msg, by=None, cid=None):
    with _stops_lock:
        cur = STOPS.get(key, {})
        STOPS[key] = dict(status=status, msg=msg, ts=time.time(), by=by or cur.get("by"), cid=cid or cur.get("cid"))


def ssh_run(n, remote_cmd, stdin=None, timeout=90):
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ControlMaster=auto",
           "-o", f"ControlPath={Path.home()}/.ssh/gpuhub-%r@%h:%p", "-o", "ControlPersist=10m", n["ssh"], remote_cmd]
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)


REMOTE_KILL = r"""
import os, signal, sys, time
pid, start, force = int(sys.argv[1]), sys.argv[2], sys.argv[3] == "1"
def st():
    try:
        s = open(f"/proc/{pid}/stat").read(); r = s[s.rindex(")") + 2:].split(); return r[0], r[19]
    except OSError:
        return None
cur = st()
if cur is None: print("already exited"); sys.exit(0)
if cur[1] != start: print("refusing: the process ID now belongs to a different process"); sys.exit(3)
os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
for _ in range(10 if force else 30):
    c = st()
    if c is None or c[1] != start or c[0] == "Z": print("stopped"); sys.exit(0)
    time.sleep(0.5)
os.kill(pid, signal.SIGKILL); time.sleep(1); print("killed after the grace period")
"""


def remote_stop(node, pid, ticks, force, reason):
    n = NODE_BY_ID[node]
    with _state_lock:
        p = next((x for x in NODE_STATE[node]["procs"] if x["pid"] == pid and x["ticks"] == ticks), None)
        os_user = NODE_STATE[node].get("os_user")
    if not p:
        return jsonify(error="That process is no longer on the GPU"), 409
    c = p.get("container")
    if not c and p["owner"] != os_user:
        return jsonify(error=f"Stopping other users' processes on {n['label']} needs a helper installed there with sudo. "
                             f"Containers and {os_user}'s own processes can be stopped."), 400
    label = f"container {c['name']} on {n['label']} [{node}]" if c else f"pid {pid} ({p['owner']}) on {n['label']} [{node}]"
    key = f"{node}:{pid}:{ticks}"
    with _stops_lock:
        if STOPS.get(key, {}).get("status") == "stopping":
            return jsonify(error="Already stopping"), 409
    _set_stop(key, "stopping", "Stopping...", g.user["username"], c["id"] if c else None)
    audit(g.user["username"], "stop_requested", f"{label} cmd={p['cmd'][:200]!r} force={force} reason={reason!r}")
    username = g.user["username"]

    def work():
        try:
            if c:
                r = ssh_run(n, f"docker stop -t {0 if force else STOP_GRACE} {c['full_id']}", timeout=STOP_GRACE + 60)
                msg = f"Container {c['name']} on {n['label']} stopped."
            else:
                r = ssh_run(n, f"python3 - {pid} {ticks} {1 if force else 0}", stdin=REMOTE_KILL, timeout=STOP_GRACE + 30)
                msg = f"Process {pid} on {n['label']} stopped."
            if r.returncode != 0:
                raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or "remote command failed")
            _set_stop(key, "stopped", msg)
            audit(username, "stop_done", f"{label}: {msg}")
        except Exception as e:
            _set_stop(key, "failed", str(e)[:300])
            audit(username, "stop_failed", f"{label}: {e}")
    threading.Thread(target=work, daemon=True).start()
    return jsonify(ok=True, message=f"Stopping {'container ' + c['name'] if c else 'process ' + str(pid)} on {n['label']}"
                                    + ("" if force else f" (up to {STOP_GRACE}s)..."))


def _stop_worker(key, target, force, username, reason):
    kind = target["kind"]
    try:
        if kind == "container":
            c = target["container"]
            r = subprocess.run(["docker", "stop", "-t", "0" if force else str(STOP_GRACE), c["id"]],
                               capture_output=True, text=True, timeout=STOP_GRACE + 60)
            if r.returncode != 0:
                raise RuntimeError(r.stderr.strip() or "docker stop failed")
            msg = f"Container {c['name']} stopped."
        elif kind == "own":
            p = psutil.Process(target["pid"])
            (p.kill if force else p.terminate)()
            try:
                p.wait(5 if force else STOP_GRACE)
            except psutil.TimeoutExpired:
                p.kill()
                p.wait(10)
            msg = f"Process {target['pid']} stopped."
        else:
            cmd = ["sudo", "-n", KILL_HELPER, str(target["pid"]), target["ticks"]] + (["--force"] if force else [])
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=STOP_GRACE + 30)
            if r.returncode != 0:
                raise RuntimeError((r.stderr or r.stdout).strip() or "helper failed")
            msg = r.stdout.strip() or f"Process {target['pid']} stopped."
        _set_stop(key, "stopped", msg)
        audit(username, "stop_done", f"{target['label']}: {msg}")
    except Exception as e:
        _set_stop(key, "failed", str(e)[:300])
        audit(username, "stop_failed", f"{target['label']}: {e}")


@app.post("/api/procs/stop")
@login_required(admin=True)
def api_proc_stop():
    d = request.get_json(force=True)
    pid, ticks = _num(d.get("pid"), int), str(d.get("ticks") or "")
    reason = (d.get("reason") or "").strip()[:300]
    force = bool(d.get("force"))
    node = d.get("node") or LOCAL
    if not pid or not ticks:
        return jsonify(error="Missing process id"), 400
    if not reason:
        return jsonify(error="Add a reason. It's saved in the activity log."), 400
    if node not in NODE_BY_ID:
        return jsonify(error="Unknown server"), 400
    if node != LOCAL:
        return remote_stop(node, pid, ticks, force, reason)
    # re-verify against a fresh nvidia-smi listing and the process start time
    if str(pid) not in {r[0] for r in nvsmi(["--query-compute-apps=pid"])}:
        return jsonify(error="That process is no longer on the GPU"), 409
    if start_ticks(pid) != ticks:
        return jsonify(error="That process ID now belongs to a different process. Refresh and try again."), 409
    if pid in (1, os.getpid()):
        return jsonify(error="Refusing to stop this process"), 400
    try:
        p = psutil.Process(pid)
        owner, cmd = p.username(), " ".join(p.cmdline())
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return jsonify(error="Process exited"), 409
    if classify(owner, cmd) == "ollama-shared":
        return jsonify(error="This is a model on the shared Ollama server. Use Force unload in Models instead."), 400
    c = container_of(pid)
    if c:
        target = dict(kind="container", container=c, pid=pid, label=f"container {c['name']} (pid {pid})")
    elif owner == PORTAL_OS_USER:
        target = dict(kind="own", pid=pid, label=f"pid {pid} ({owner})")
    else:
        if not kill_helper_available():
            return jsonify(error="Stopping other users' processes needs the stop helper installed - "
                                 "see the setup note at the top of this tab"), 400
        target = dict(kind="helper", pid=pid, ticks=ticks, label=f"pid {pid} ({owner})")
    key = f"{LOCAL}:{pid}:{ticks}"
    with _stops_lock:
        if STOPS.get(key, {}).get("status") == "stopping":
            return jsonify(error="Already stopping"), 409
    _set_stop(key, "stopping", "Stopping...", g.user["username"], c["id"] if c else None)
    audit(g.user["username"], "stop_requested",
          f"{target['label']} cmd={cmd[:200]!r} force={force} reason={reason!r}")
    threading.Thread(target=_stop_worker, args=(key, target, force, g.user["username"], reason),
                     daemon=True).start()
    what = f"container {c['name']}" if c else f"process {pid}"
    return jsonify(ok=True, message=f"Stopping {what}" + ("" if force else f" (up to {STOP_GRACE}s)..."))


# ---------------------------------------------------------------- remote servers: tunnels, docker, files
import shlex
import socket

_tunnels = {}                 # (node, remote_port) -> (Popen, local_port)
_tun_lock = threading.Lock()


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ensure_tunnel(node, rport):
    """Local port forwarded over SSH to 127.0.0.1:<rport> on a remote server (kept alive, recreated if it died)."""
    n = NODE_BY_ID[node]
    with _tun_lock:
        t = _tunnels.get((node, rport))
        if t and t[0].poll() is None:
            return t[1]
        lport = _free_port()
        p = subprocess.Popen(["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                              "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                              "-L", f"127.0.0.1:{lport}:127.0.0.1:{rport}", n["ssh"]],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", lport), timeout=0.2).close()
                break
            except OSError:
                if p.poll() is not None:
                    raise RuntimeError(f"Couldn't open an SSH tunnel to {n['label']}")
                time.sleep(0.1)
        _tunnels[(node, rport)] = (p, lport)
        return lport


def close_tunnel(node, rport):
    with _tun_lock:
        t = _tunnels.pop((node, rport), None)
    if t:
        t[0].terminate()


def docker_on(node, *args, stdin=None, timeout=60, env=None):
    """Run a docker command on a server (locally, or over SSH)."""
    if node == LOCAL:
        return subprocess.run(["docker", *args], input=stdin, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, **(env or {})})
    prefix = "".join(f"read -r {k}; export {k}; " for k in (env or {}))     # secrets travel on stdin, never argv
    data = "".join(f"{v}\n" for v in (env or {}).values()) + (stdin or "")
    return ssh_run(NODE_BY_ID[node], prefix + "docker " + " ".join(shlex.quote(a) for a in args),
                   stdin=data or None, timeout=timeout)


def node_path(node, key, default=None):
    return NODE_BY_ID[node].get(key, default)


_remote_ids = {}


def node_uid(node):
    if node == LOCAL:
        return f"{os.getuid()}:{os.getgid()}"
    if node not in _remote_ids:
        r = ssh_run(NODE_BY_ID[node], "echo $(id -u):$(id -g)", timeout=20)
        _remote_ids[node] = r.stdout.strip()
    return _remote_ids[node]


FS_HELPER = BASE / "deploy" / "fs_helper.py"
_helper_synced = {}


def fs_cmd(node, user, op, *args):
    """Command line for the workspace file helper on a server (copied to remote servers when it changes)."""
    root = node_path(node, "workspaces", str(WORKSPACES))
    if node == LOCAL:
        return ["python3", str(FS_HELPER), root, user, op, *args]
    n = NODE_BY_ID[node]
    remote = node_path(node, "helper", "~/gpuhub/fs_helper.py")
    code = FS_HELPER.read_text()
    if _helper_synced.get(node) != code:
        r = ssh_run(n, f"mkdir -p $(dirname {remote}) && cat > {remote}", stdin=code, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(f"Couldn't install the file helper on {n['label']}: {r.stderr.strip()[-200:]}")
        _helper_synced[node] = code
    rcmd = "python3 " + remote + " " + " ".join(shlex.quote(a) for a in (root, user, op, *args))
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ControlMaster=auto",
            "-o", f"ControlPath={Path.home()}/.ssh/gpuhub-%r@%h:%p", "-o", "ControlPersist=10m", n["ssh"], rcmd]


def fs_json(node, user, op, *args, timeout=120):
    r = subprocess.run(fs_cmd(node, user, op, *args), capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise ValueError((r.stderr or "file operation failed").strip().splitlines()[-1])
    return json.loads(r.stdout)


# ---------------------------------------------------------------- Ollama (one per server)
def ollama_url(node):
    n = NODE_BY_ID[node]
    if n.get("ollama"):
        return n["ollama"].rstrip("/")
    if n.get("ollama_port"):
        return f"http://127.0.0.1:{ensure_tunnel(node, n['ollama_port'])}"
    raise RuntimeError(f"{n['label']} has no Ollama configured")


def has_ollama(node):
    n = NODE_BY_ID[node]
    return bool(n.get("ollama") or n.get("ollama_port"))


def ollama(path, payload=None, timeout=15, node=None):
    node = node or LOCAL
    data = json.dumps(payload).encode() if payload is not None else None
    base = ollama_url(node)
    req = urllib.request.Request(base + path, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode() or "{}"
            return json.loads(body.strip().splitlines()[-1])
    except urllib.error.HTTPError as e:
        msg = e.read().decode(errors="replace")
        try:
            msg = json.loads(msg).get("error", msg)
        except ValueError:
            pass
        raise RuntimeError(f"Ollama: {msg}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"Ollama on {NODE_BY_ID[node]['label']} is unreachable: {e}") from None


def parse_ts(s):
    """Ollama returns RFC3339 with nanoseconds; trim to microseconds."""
    if not s:
        return None
    s = re.sub(r"(\.\d{6})\d+", r"\1", s).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _ollama_keepalive(model, keep_alive, timeout, node):
    """Set keep_alive on a model (loads it if needed). Embedding models reject /api/generate; use /api/embed."""
    try:
        ollama("/api/generate", {"model": model, "prompt": "", "stream": False, "keep_alive": keep_alive},
               timeout=timeout, node=node)
    except RuntimeError as e:
        if "does not support generate" not in str(e):
            raise
        ollama("/api/embed", {"model": model, "input": [], "keep_alive": keep_alive}, timeout=timeout, node=node)


def ollama_load(model, seconds, node=None):
    _ollama_keepalive(model, int(max(seconds, 1)), 900, node or LOCAL)


def ollama_unload(model, node=None):
    _ollama_keepalive(model, 0, 120, node or LOCAL)


def ollama_loaded(node=None):
    return {m["name"]: m for m in ollama("/api/ps", node=node).get("models", [])}


_loading = set()          # (node, model) with a load in flight
_loading_lock = threading.Lock()
_reload_backoff = {}      # (node, model) -> next retry ts


def _load_worker(booking_id, model, seconds, username, node):
    try:
        ollama_load(model, seconds, node)
        info = ollama_loaded(node).get(model, {})
        ex("UPDATE ollama_bookings SET status='active', actual_vram=?, note=NULL WHERE id=? AND status='loading'",
           ((info.get("size_vram") or 0) // 2**20, booking_id))
        audit(username, "ollama_loaded", f"{model} on {NODE_BY_ID[node]['label']} [{node}]")
    except Exception as e:
        ex("UPDATE ollama_bookings SET status='failed', note=? WHERE id=?", (str(e)[:500], booking_id))
        audit(username, "ollama_load_failed", f"{model} on {NODE_BY_ID[node]['label']}: {e}")
    finally:
        with _loading_lock:
            _loading.discard((node, model))


def active_bookings(model=None, node=None):
    sql = ("SELECT b.*, u.username FROM ollama_bookings b JOIN users u ON u.id=b.user_id "
           "WHERE b.status IN ('loading','active')")
    args = []
    if model:
        sql += " AND b.model=?"
        args.append(model)
    if node:
        sql += " AND b.node=?"
        args.append(node)
    return q(sql, args)


def _end_booking(bid, status, username):
    b = q("SELECT * FROM ollama_bookings WHERE id=?", (bid,), one=True)
    node = b["node"] or LOCAL
    ex("UPDATE ollama_bookings SET status=?, end=MIN(end, ?) WHERE id=?", (status, time.time(), bid))
    audit(username, f"ollama_{status}", f"{b['model']} on {NODE_BY_ID[node]['label']} [{node}] (booking {bid})")
    remaining = active_bookings(b["model"], node)
    if remaining:   # someone else still needs it - shrink keep_alive to their latest end
        try:
            ollama_load(b["model"], max(x["end"] for x in remaining) - time.time(), node)
        except Exception:
            pass
        return f"Your booking ended. The model stays loaded for {len(remaining)} other booking(s)."
    try:
        if b["model"] in ollama_loaded(node):
            ollama_unload(b["model"], node)
    except Exception as e:
        return f"Booking ended but unloading failed: {e}"
    return "Model unloaded."


def reconcile():
    now = time.time()
    for b in q("SELECT id FROM ollama_bookings WHERE status='active' AND end<=?", (now,)):
        _end_booking(b["id"], "expired", "system")
    for node in [n["id"] for n in NODES if has_ollama(n["id"])]:
        try:
            loaded = ollama_loaded(node)
        except Exception:
            continue
        targets = {}
        for b in active_bookings(node=node):
            if b["status"] == "active":
                targets[b["model"]] = max(targets.get(b["model"], 0), b["end"])
        for model, end in targets.items():
            with _loading_lock:
                if (node, model) in _loading:
                    continue
            m = loaded.get(model)
            try:
                if m is None:      # evicted or Ollama restarted - reload, with backoff
                    if _reload_backoff.get((node, model), 0) > now:
                        continue
                    _reload_backoff[(node, model)] = now + 300
                    ollama_load(model, end - now, node)
                    audit("system", "ollama_reloaded", f"{model} on {NODE_BY_ID[node]['label']}")
                else:
                    exp = parse_ts(m.get("expires_at"))
                    if exp is None or abs(exp - end) > 90:   # another client changed keep_alive
                        ollama_load(model, end - now, node)
                    ex("UPDATE ollama_bookings SET actual_vram=? WHERE model=? AND node=? AND status='active'",
                       ((m.get("size_vram") or 0) // 2**20, model, node))
            except Exception as e:
                ex("UPDATE ollama_bookings SET note=? WHERE model=? AND node=? AND status='active'", (str(e)[:300], model, node))


def reconcile_loop():
    while True:
        try:
            reconcile()
        except Exception as e:
            print("reconcile error:", e, file=sys.stderr)
        time.sleep(RECONCILE_SECS)


# ---------------------------------------------------------------- Ollama model downloads
PULLS = {}            # "node:model" -> progress dict
_pulls_lock = threading.Lock()
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/]{0,190}(:[A-Za-z0-9._\-]{1,80})?$")


def normalize_model(name):
    name = (name or "").strip()
    for pre in ("https://", "http://", "ollama.com/library/", "ollama.com/", "www.ollama.com/library/"):
        if name.lower().startswith(pre):
            name = name[len(pre):]
    if name.lower().startswith("ollama run "):
        name = name[11:].strip()
    if not _NAME_RE.match(name) or ".." in name:
        return None
    if ":" not in name.rsplit("/", 1)[-1]:
        name += ":latest"
    return name


def models_disk_free(node=None):
    node = node or LOCAL
    path = node_path(node, "ollama_models_path", OLLAMA_MODELS_PATH)
    try:
        if node == LOCAL:
            st = os.statvfs(path)
            return st.f_bavail * st.f_frsize
        r = ssh_run(NODE_BY_ID[node], f"df -B1 --output=avail {shlex.quote(path)} | tail -1", timeout=20)
        return int(r.stdout.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def registry_lookup(name):
    """-> dict(found: True/False/None, size: bytes|None, note)."""
    if name.lower().startswith(("hf.co/", "huggingface.co/")):
        return dict(found=None, size=None,
                    note="Hugging Face models can't be checked in advance. Ollama verifies the name when the download starts.")
    repo, tag = name.rsplit(":", 1)
    if "/" not in repo:
        repo = "library/" + repo
    req = urllib.request.Request(f"{OLLAMA_REGISTRY}/v2/{repo}/manifests/{tag}",
                                 headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            man = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return dict(found=False, size=None, note="Check the name and tag on ollama.com/library.")
        return dict(found=None, size=None, note=f"Registry error {e.code}. Try again later.")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return dict(found=None, size=None, note=f"Could not reach the Ollama registry: {e}")
    size = sum(l.get("size", 0) for l in man.get("layers", [])) + man.get("config", {}).get("size", 0)
    return dict(found=True, size=size, note="")


def pull_check(name, user, node):
    """Everything the UI needs to decide whether `name` can be downloaded to `node`."""
    info = registry_lookup(name)
    try:
        local = {t["name"] for t in ollama("/api/tags", node=node).get("models", [])}
    except Exception:
        local = set()
    free = models_disk_free(node)
    label = NODE_BY_ID[node]["label"]
    res = dict(model=name, node=node, found=info["found"], size=info["size"], note=info["note"],
               already_local=name in local, disk_free=free, reserve=int(PULL_RESERVE_GB * 2**30))
    with _pulls_lock:
        active = [p for p in PULLS.values() if p["status"] == "downloading"]
    reason = None
    if res["already_local"]:
        reason = f"Already downloaded on {label}. Load it from the list below."
    elif info["found"] is False:
        reason = info["note"]
    elif any(p["model"] == name and p["node"] == node for p in active):
        reason = f"This model is already being downloaded to {label}."
    elif len(active) >= PULL_MAX_CONCURRENT:
        reason = f"{len(active)} downloads are already running. Wait for one to finish."
    elif free is not None and info["size"] and free - info["size"] < PULL_RESERVE_GB * 2**30:
        reason = (f"Not enough disk space on {label}: this needs {info['size']/2**30:.1f} GB plus a {PULL_RESERVE_GB:g} GB "
                  f"safety margin, and its model disk has {free/2**30:.1f} GB free. Ask an admin to make room.")
    elif free is not None and free < PULL_RESERVE_GB * 2**30:
        reason = f"Downloads to {label} are paused: its model disk has only {free/2**30:.1f} GB free."
    elif user["role"] != "admin" and info["size"] and info["size"] > PULL_MAX_GB_USER * 2**30:
        reason = f"Models over {PULL_MAX_GB_USER:g} GB need an admin to download."
    elif info["found"] is None and not name.lower().startswith(("hf.co/", "huggingface.co/")):
        reason = info["note"]
    res["can_download"], res["reason"] = reason is None, reason
    return res


def _pull_worker(key, name, expected, username, node):
    p = PULLS[key]
    resp = None
    try:
        req = urllib.request.Request(ollama_url(node) + "/api/pull", method="POST",
                                     data=json.dumps({"model": name, "stream": True}).encode(),
                                     headers={"Content-Type": "application/json"})
        resp = urllib.request.urlopen(req, timeout=120)
        layers, last_t, last_b, last_disk = {}, time.time(), 0, 0
        for raw in resp:
            if p["cancel"].is_set():
                raise InterruptedError(p.get("cancel_reason") or "Cancelled")
            line = raw.decode(errors="replace").strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("error"):
                raise RuntimeError(msg["error"])
            status = msg.get("status", "")
            if msg.get("digest") and msg.get("total"):
                layers[msg["digest"]] = (msg["total"], msg.get("completed", 0))
            done = sum(c for _, c in layers.values())
            total = max(expected or 0, sum(t for t, _ in layers.values()))
            now = time.time()
            with _pulls_lock:
                p.update(phase=status, completed=done, total=total or None)
                if now - last_t >= 1:
                    inst = (done - last_b) / (now - last_t)
                    p["speed"] = inst if not p.get("speed") else 0.7 * p["speed"] + 0.3 * inst
                    last_t, last_b = now, done
            if now - last_disk > 10:      # stop before the disk fills up
                last_disk = now
                free = models_disk_free(node)
                if free is not None and free < PULL_RESERVE_GB * 2**30 / 2:
                    raise RuntimeError(f"Stopped: the model disk is almost full ({free/2**30:.1f} GB left)")
            if status == "success":
                break
        else:
            raise RuntimeError("Download ended unexpectedly")
        with _pulls_lock:
            p.update(status="done", phase="Downloaded", completed=p.get("total") or p["completed"], ended=time.time())
        audit(username, "ollama_pull_done", f"{name} on {NODE_BY_ID[node]['label']} [{node}]")
    except InterruptedError as e:
        with _pulls_lock:
            p.update(status="cancelled", phase=str(e), ended=time.time())
        audit(username, "ollama_pull_cancelled", f"{name} on {NODE_BY_ID[node]['label']}")
    except Exception as e:
        with _pulls_lock:
            p.update(status="failed", phase=str(e)[:300], ended=time.time())
        audit(username, "ollama_pull_failed", f"{name} on {NODE_BY_ID[node]['label']}: {e}")
    finally:
        if resp is not None:
            resp.close()   # closing the stream makes Ollama abort the pull


def _req_node(d, default=None):
    node = (d.get("node") or default or "").strip()
    if node not in NODE_BY_ID or not has_ollama(node):
        raise ValueError("Choose a server that runs Ollama.")
    return node


@app.post("/api/ollama/check")
@login_required(perm="models")
def api_ollama_check():
    d = request.get_json(force=True)
    name = normalize_model(d.get("model"))
    if not name:
        return jsonify(error="That isn't a valid model name. Try something like llama3.2:3b or qwen3:8b."), 400
    try:
        node = _req_node(d, LOCAL)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(pull_check(name, g.user, node))


@app.post("/api/ollama/pull")
@login_required(perm="models")
def api_ollama_pull():
    d = request.get_json(force=True)
    name = normalize_model(d.get("model"))
    if not name:
        return jsonify(error="Invalid model name"), 400
    try:
        node = _req_node(d, LOCAL)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    chk = pull_check(name, g.user, node)
    if not chk["can_download"]:
        return jsonify(error=chk["reason"]), 409
    key = f"{node}:{name}"
    with _pulls_lock:
        PULLS[key] = dict(key=key, model=name, node=node, status="downloading", phase="Starting...", completed=0,
                          total=chk["size"], speed=None, started=time.time(), by=g.user["username"], by_id=g.user["id"],
                          cancel=threading.Event())
    audit(g.user["username"], "ollama_pull", f"{name} to {NODE_BY_ID[node]['label']} ({(chk['size'] or 0)/2**30:.1f} GB)")
    threading.Thread(target=_pull_worker, args=(key, name, chk["size"], g.user["username"], node), daemon=True).start()
    return jsonify(ok=True, message=f"Downloading {name} to {NODE_BY_ID[node]['label']}.")


@app.post("/api/ollama/pull/cancel")
@login_required(perm="models")
def api_ollama_pull_cancel():
    key = (request.get_json(force=True).get("key") or "").strip()
    with _pulls_lock:
        p = PULLS.get(key)
        if not p or p["status"] != "downloading":
            return jsonify(error="No active download for that model"), 404
        if p["by_id"] != g.user["id"] and g.user["role"] != "admin":
            return jsonify(error="Only the person who started it or an admin can cancel"), 403
        p["cancel_reason"] = f"Cancelled by {g.user['username']}"
        p["cancel"].set()
    return jsonify(ok=True, message="Cancelling...")


def pulls_snapshot():
    with _pulls_lock:
        for k in [k for k, v in PULLS.items() if v["status"] != "downloading" and time.time() - v.get("ended", 0) > 900]:
            del PULLS[k]
        return [{k: v for k, v in p.items() if k not in ("cancel", "cancel_reason")} for p in
                sorted(PULLS.values(), key=lambda x: -x["started"])]


def public_base():
    """URL prefix users reach GPU Hub at, from the browser's own request (works behind nginx and directly)."""
    return f"{request.headers.get('X-Forwarded-Proto', request.scheme)}://{request.host}{BASE_PATH}"


@app.get("/api/ollama")
@login_required(perm="models")
def api_ollama():
    books = active_bookings()
    out, servers = [], []
    for n in NODES:
        node = n["id"]
        if not has_ollama(node):
            continue
        err = None
        try:
            tags = ollama("/api/tags", node=node).get("models", [])
            loaded = ollama_loaded(node)
        except Exception as e:
            tags, loaded, err = [], {}, str(e)
        free = gpu_free_mib(node=node)
        servers.append(dict(id=node, label=n["label"], host=n["host"], error=err, free_mib=free,
                            endpoint=f"{public_base()}/ollama/{node}", disk_free=models_disk_free(node),
                            models_path=node_path(node, "ollama_models_path", OLLAMA_MODELS_PATH)))
        for t in tags:
            name = t["name"]
            L = loaded.get(name)
            bs = [b for b in books if b["model"] == name and (b["node"] or LOCAL) == node]
            with _loading_lock:
                is_loading = (node, name) in _loading
            det = t.get("details", {})
            out.append(dict(
                name=name, node=node, node_label=n["label"], free_mib=free,
                size_mib=t["size"] // 2**20, est_vram_mib=int(t["size"] * VRAM_OVERHEAD) // 2**20,
                params=det.get("parameter_size"), quant=det.get("quantization_level"), family=det.get("family"),
                state="loading" if is_loading else ("loaded" if L else "available"),
                vram_mib=(L.get("size_vram") or 0) // 2**20 if L else None,
                gpu_pct=round(100 * L["size_vram"] / L["size"]) if L and L.get("size") else None,
                ctx=L.get("context_length") if L else None,
                expires_at=parse_ts(L.get("expires_at")) if L else None,
                bookings=[dict(id=b["id"], username=b["username"], end=b["end"], start=b["start"],
                               status=b["status"], purpose=b["purpose"], mine=b["user_id"] == g.user["id"]) for b in bs],
                unbooked=bool(L) and not bs))
    out.sort(key=lambda m: (m["name"], m["node"]))
    return jsonify(models=out, servers=servers, max_hours=OLLAMA_MAX_HOURS, pulls=pulls_snapshot(),
                   disk_reserve=int(PULL_RESERVE_GB * 2**30),
                   error="; ".join(f"{s['label']}: {s['error']}" for s in servers if s["error"]) or None,
                   recent=q("""SELECT b.id, b.model, b.node, b.start, b.end, b.status, b.note, b.purpose, u.username
                               FROM ollama_bookings b JOIN users u ON u.id=b.user_id ORDER BY b.id DESC LIMIT 50"""))


@app.post("/api/ollama/load")
@login_required(perm="models")
def api_ollama_load():
    d = request.get_json(force=True)
    model = (d.get("model") or "").strip()
    hours = _num(d.get("hours"))
    purpose = (d.get("purpose") or "").strip()[:300]
    try:
        node = _req_node(d, LOCAL)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    label = NODE_BY_ID[node]["label"]
    if not hours or hours <= 0 or hours > OLLAMA_MAX_HOURS:
        return jsonify(error=f"Choose a length up to {OLLAMA_MAX_HOURS:g} hours."), 400
    try:
        tags = {t["name"]: t for t in ollama("/api/tags", node=node).get("models", [])}
        loaded = ollama_loaded(node)
    except Exception as e:
        return jsonify(error=str(e)), 502
    if model not in tags:
        return jsonify(error=f"{model} isn't downloaded on {label}."), 404
    now, end = time.time(), time.time() + hours * 3600
    if any(b["user_id"] == g.user["id"] for b in active_bookings(model, node)):
        return jsonify(error="You already have this model booked here. Use Add 1 hour to keep it longer."), 400
    est = int(tags[model]["size"] * VRAM_OVERHEAD) // 2**20
    with _loading_lock:
        in_flight = (node, model) in _loading
    already = model in loaded or in_flight
    if not already:
        free = gpu_free_mib(node=node)
        if free is not None and est > free:
            return jsonify(error=f"Not enough free GPU memory on {label}: {model} needs about {est/1024:.1f} GB "
                                 f"and {free/1024:.1f} GB is free. Try the other server or a smaller model."), 409
    others = active_bookings(model, node)
    status = "loading" if (not already or in_flight) else "active"
    bid = ex("""INSERT INTO ollama_bookings(user_id, model, est_vram, start, end, status, purpose, node)
                VALUES(?,?,?,?,?,?,?,?)""", (g.user["id"], model, est, now, end, status, purpose, node))
    audit(g.user["username"], "ollama_book", f"{model} on {label} for {hours:g}h")
    target = max([end] + [b["end"] for b in others])
    if not already:
        with _loading_lock:
            _loading.add((node, model))
        threading.Thread(target=_load_worker, args=(bid, model, target - now, g.user["username"], node), daemon=True).start()
        return jsonify(ok=True, message=f"Loading {model} on {label}. This can take up to a minute.")
    if in_flight:
        return jsonify(ok=True, message=f"{model} is already loading on {label}. Your booking is added.")
    try:
        ollama_load(model, target - now, node)
    except Exception as e:
        return jsonify(ok=True, message=f"Booked, but re-pinning failed: {e}")
    return jsonify(ok=True, message=f"Booked {model} on {label}. It was already loaded.")


@app.post("/api/ollama/extend")
@login_required(perm="models")
def api_ollama_extend():
    d = request.get_json(force=True)
    b = q("SELECT * FROM ollama_bookings WHERE id=? AND status IN ('loading','active')", (d.get("id"),), one=True)
    if not b or (b["user_id"] != g.user["id"] and g.user["role"] != "admin"):
        return jsonify(error="Booking not found"), 404
    node = b["node"] or LOCAL
    hours = _num(d.get("hours")) or 0
    new_end = b["end"] + hours * 3600
    if hours <= 0 or new_end - time.time() > OLLAMA_MAX_HOURS * 3600:
        return jsonify(error=f"Bookings can run at most {OLLAMA_MAX_HOURS:g} h from now."), 400
    ex("UPDATE ollama_bookings SET end=? WHERE id=?", (new_end, b["id"]))
    audit(g.user["username"], "ollama_extend", f"{b['model']} on {NODE_BY_ID[node]['label']} +{hours:g}h")
    try:
        ollama_load(b["model"], max(x["end"] for x in active_bookings(b["model"], node)) - time.time(), node)
    except Exception:
        pass  # reconciler will retry
    return jsonify(ok=True, message="Added 1 hour.")


@app.post("/api/ollama/release")
@login_required(perm="models")
def api_ollama_release():
    d = request.get_json(force=True)
    b = q("SELECT * FROM ollama_bookings WHERE id=? AND status IN ('loading','active')", (d.get("id"),), one=True)
    if not b or (b["user_id"] != g.user["id"] and g.user["role"] != "admin"):
        return jsonify(error="Booking not found"), 404
    return jsonify(ok=True, message=_end_booking(b["id"], "released", g.user["username"]))


@app.post("/api/ollama/unload")
@login_required(admin=True)
def api_ollama_force_unload():
    d = request.get_json(force=True)
    model = (d.get("model") or "").strip()
    try:
        node = _req_node(d, LOCAL)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    for b in active_bookings(model, node):
        ex("UPDATE ollama_bookings SET status='unloaded_by_admin', end=? WHERE id=?", (time.time(), b["id"]))
    try:
        ollama_unload(model, node)
    except Exception as e:
        return jsonify(error=str(e)), 502
    audit(g.user["username"], "ollama_force_unload", f"{model} on {NODE_BY_ID[node]['label']} [{node}]")
    return jsonify(ok=True, message=f"{model} unloaded from {NODE_BY_ID[node]['label']}.")


# ---------------------------------------------------------------- LLM API (vLLM, OpenAI-compatible)
# One or more vLLM servers ("backends"), each serving one model on one server and reachable only on that
# server's loopback (SSH tunnel from here). runner "docker": a container on a Linux GPU server; runner "native":
# a vLLM process started over SSH (Apple Silicon Macs run vllm-metal natively, Docker can't use their GPU).
# Users call <public>/v1 with their own API key; the request's "model" picks the backend; every request's
# token counts (input, cached input, output) are recorded in llm_usage.
LLM_FILE = DATA / "llm.json"
DOCKER_DEFAULT = dict(
    id="qwen38-gpu2", runner="docker", node="gpu2", model="qwen3.8:27b", repo="cyankiwi/Qwen3.8-27B-AWQ-INT4",
    image="vllm/vllm-omni:v0.32.0rc1", container="gpuhub-vllm-qwen", port=8100,
    hf_home="/home/utkarsh.sanwal/gpuhub/vllm/hf", cache="/home/utkarsh.sanwal/gpuhub/vllm/cache",
    gpu_util=0.80, max_len=65536, max_seqs=16,
    extra=["--reasoning-parser", "qwen3", "--enable-auto-tool-choice", "--tool-call-parser", "qwen3_coder",
           "--limit-mm-per-prompt", '{"image": 4, "video": 0}', "--kv-cache-dtype", "fp8"])
NATIVE_DEFAULT = dict(runner="native", workdir="~/gpuhub", venv="~/gpuhub/vllm-venv", hf_home="~/gpuhub/hf",
                      max_len=65536, max_seqs=8, extra=[])
LLM_STATES = {}
_llm_lock = threading.Lock()
KEY_PREFIX = "ghk_"


def llm_file():
    """data/llm.json (mode 600): the internal key every vLLM is started with, and the list of backends.
    An older single-model file is moved into the list as the first backend."""
    try:
        c = json.loads(LLM_FILE.read_text())
    except (OSError, ValueError):
        c = {}
    changed = False
    if "backends" not in c:
        old = {k: v for k, v in c.items() if k != "key"}
        c = {"key": c.get("key"), "backends": [dict(DOCKER_DEFAULT, **old)]}
        changed = True
    for bk in c["backends"]:
        for k, v in (DOCKER_DEFAULT if bk.get("runner", "docker") == "docker" else NATIVE_DEFAULT).items():
            if k not in bk and k != "id":
                bk[k], changed = v, True
    if not c.get("key"):
        c["key"], changed = "int_" + secrets.token_urlsafe(32), True
    if changed:
        LLM_FILE.write_text(json.dumps(c, indent=2))
        os.chmod(LLM_FILE, 0o600)
    return c


# ---- model library: every model folder in one directory on one server is listed automatically
# llm.json "library": {node, dir, group, port_from, omlx_cli, workdir, max_seqs, max_len, names{folder: API name},
# ports{folder: port}}. A folder becomes a model when it holds config.json, tokenizer files and complete
# .safetensors weights. Folder names are restricted to [A-Za-z0-9._-] because they end up in shell commands.
LIB_FILE = DATA / "llm-library.json"           # last scan, so models are routable right after a restart
LIB_SCAN = {"entries": [], "scanned": 0, "error": None}     # the first library's scan (kept for older callers)
LIB_SCANS = {}                                                  # node id -> scan of that Mac's library folder
_lib_lock = threading.Lock()
_llm_write_lock = threading.Lock()
LIB_FOLDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
try:
    _saved = json.loads(LIB_FILE.read_text())
    if "nodes" in _saved:
        LIB_SCANS.update(_saved["nodes"])
    else:                                                       # before several libraries: the first library's scan
        LIB_SCANS["__first__"] = _saved
except (OSError, ValueError):
    pass


def libs(c):
    """The model libraries in llm.json "library": one folder per Mac (a dict, or a list of them)."""
    lib = c.get("library")
    return [lib] if isinstance(lib, dict) else list(lib or [])


def lib_scan_of(lib, i):
    return LIB_SCANS.get(lib["node"]) or (LIB_SCANS.get("__first__") if i == 0 else None) or {"entries": [], "scanned": 0, "error": None}


def lib_id(lib, i, folder):
    """Backend id of a library folder: the first library keeps the original "lib-<folder>" ids."""
    return f"lib-{folder}" if i == 0 else f"lib-{lib['node']}-{folder}"


def lib_names(c):
    """API names of library folders (Rename), shared by every library so a folder on two Macs keeps one name."""
    out = {}
    for lib in libs(c):
        out.update(lib.get("names", {}))
    return out


def lib_manual(c, node, folder):
    """A folder already served by a hand-made backend on that Mac (e.g. qwen4-mac1) isn't listed again."""
    return any(b.get("node") == node and (b.get("folder") == folder or (b.get("repo") or "").rstrip("/").endswith("/" + folder))
               for b in c.get("backends", []))

LIB_SCAN_PY = r"""
import json, os, re, struct, sys, time
root = os.path.expanduser(sys.argv[1])
out, err = [], None
if not os.path.isdir(root):
    err = "The folder doesn't exist."
for name in (sorted(os.listdir(root)) if not err else []):
    p = os.path.join(root, name)
    if name.startswith(".") or not os.path.isdir(p):
        continue
    e = {"folder": name}
    try:
        files = os.listdir(p)
    except OSError as x:
        e["problem"] = "Can't read the folder: %s" % x; out.append(e); continue
    st = [f for f in files if f.endswith(".safetensors")]
    e["size"] = sum(os.path.getsize(os.path.join(p, f)) for f in st)
    newest = max([os.path.getmtime(os.path.join(p, f)) for f in files] or [0])
    cfg = None
    try:
        cfg = json.load(open(os.path.join(p, "config.json")))
    except FileNotFoundError:
        inner = [d for d in files if os.path.isfile(os.path.join(p, d, "config.json"))]
        e["problem"] = ("The model is one level too deep: move %s/%s up so it sits directly in this folder." % (name, inner[0])
                        if inner else "No config.json, so this isn't a model folder.")
    except ValueError:
        e["problem"] = "config.json isn't valid JSON."
    if cfg is not None and not isinstance(cfg, dict):
        e["problem"], cfg = "config.json isn't a model config.", None
    if cfg is not None:
        tc = cfg.get("text_config") or {}
        e["type"] = cfg.get("model_type") or tc.get("model_type")
        q = cfg.get("quantization") or cfg.get("quantization_config") or {}
        e["bits"] = q.get("bits") if isinstance(q, dict) else None
        e["ctx"] = cfg.get("max_position_embeddings") or tc.get("max_position_embeddings")
        if not st:
            e["problem"] = "No .safetensors weight files."
        else:
            try:
                want = set(json.load(open(os.path.join(p, "model.safetensors.index.json")))["weight_map"].values())
            except (OSError, ValueError, KeyError):
                want = set()
            missing = sorted(want - set(st))
            if missing:
                e["problem"] = "Weights are incomplete: %d of %d files are missing (still copying?)." % (len(missing), len(want))
            elif not any(f in files for f in ("tokenizer.json", "tokenizer_config.json", "tokenizer.model")):
                e["problem"] = "No tokenizer files (tokenizer.json or tokenizer_config.json)."
            elif time.time() - newest < 60:
                e["problem"] = "Files changed in the last minute (still copying?). Checked again shortly."
            else:
                tpl = ""
                try:
                    tpl = open(os.path.join(p, "chat_template.jinja")).read()
                except OSError:
                    try:
                        tpl = json.load(open(os.path.join(p, "tokenizer_config.json"))).get("chat_template") or ""
                        tpl = tpl if isinstance(tpl, str) else json.dumps(tpl)
                    except (OSError, ValueError, AttributeError):
                        pass
                if "reasoning_effort" in tpl:
                    m = re.search(r"reasoning_effort not in \(([^)]*)\)", tpl)
                    d = re.search(r"reasoning_effort if reasoning_effort is not none else '(\w+)'", tpl)
                    e["think"] = {"kind": "effort", "values": re.findall(r"'(\w+)'", m.group(1)) if m else ["low", "medium", "high"],
                                  "default": d.group(1) if d else None}
                elif "enable_thinking" in tpl:
                    e["think"] = {"kind": "budget", "can_off": True}
                elif "<think>" in tpl:
                    e["think"] = {"kind": "budget", "can_off": False}
                try:
                    with open(os.path.join(p, sorted(st)[0]), "rb") as fh:
                        n = struct.unpack("<Q", fh.read(8))[0]
                        meta = json.loads(fh.read(min(n, 50000000))).get("__metadata__") or {}
                    e["mlx"] = meta.get("format") == "mlx"
                except Exception:
                    e["mlx"] = None
    out.append(e)
print(json.dumps({"entries": out, "error": err}))
"""


def llm_save(c):
    with _llm_write_lock:
        tmp = LLM_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(c, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(LLM_FILE)


def lib_scan():
    """Scan every library folder over SSH; give each new valid folder a port. Returns the first library's scan."""
    c = llm_file()
    for i, lib in enumerate(libs(c)):
        lib_scan_one(c, lib, i)
    return LIB_SCAN


def lib_scan_one(c, lib, i):
    node = NODE_BY_ID[lib["node"]]
    prev = lib_scan_of(lib, i)
    try:
        r = ssh_run(node, f"{node.get('python', 'python3')} - {shlex.quote(lib['dir'])}", stdin=LIB_SCAN_PY, timeout=60)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[-200:])
        res = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as e:
        with _lib_lock:
            LIB_SCANS[lib["node"]] = dict(prev, error=f"Couldn't check {lib['dir']} on {node['label']}: {e}", scanned=time.time())
            if i == 0:
                LIB_SCAN.update(LIB_SCANS[lib["node"]])
        return
    res["entries"] = [e for e in res["entries"] if not lib_manual(c, lib["node"], e["folder"])]
    found = {e["folder"] for e in res["entries"]}
    for e in res["entries"]:
        if not LIB_FOLDER_RE.match(e["folder"]):
            e.update(problem="Rename the folder: use only letters, digits, “.”, “_” and “-” (no spaces).", unsafe=True)
    # a running model whose folder vanished stays listed, so it can still be stopped
    for old in prev["entries"]:
        if old["folder"] not in found and not old.get("problem") and \
                llm_state(lib_id(lib, i, old["folder"]))["state"] in ("ready", "starting", "launching"):
            res["entries"].append(dict(old, missing=True))
    # stable ports: kept per folder in llm.json (unique on each Mac)
    ports = lib.setdefault("ports", {})
    used = {b["port"] for b in c["backends"] if b.get("node") == lib["node"]} | set(ports.values())
    changed = False
    for e in res["entries"]:
        if not e.get("problem") and e["folder"] not in ports:
            p = int(lib.get("port_from", 8110))
            while p in used:
                p += 1
            ports[e["folder"]], changed = p, True
            used.add(p)
    if changed:
        llm_save(c)
    with _lib_lock:
        LIB_SCANS[lib["node"]] = dict(entries=res["entries"], scanned=time.time(),
                                      error=res.get("error") and f"{lib['dir']} on {node['label']}: {res['error']}")
        LIB_SCANS.pop("__first__", None) if i == 0 else None
        if i == 0:
            LIB_SCAN.update(LIB_SCANS[lib["node"]])
        try:
            LIB_FILE.write_text(json.dumps({"nodes": LIB_SCANS}))
        except OSError:
            pass


def lib_backends(c):
    out, names = [], lib_names(c)
    for i, lib in enumerate(libs(c)):
        wd = lib.get("workdir", "~/gpuhub")
        with _lib_lock:
            entries = list(lib_scan_of(lib, i)["entries"])
        for e in entries:
            f = e["folder"]
            if e.get("problem") or not LIB_FOLDER_RE.match(f) or f not in lib.get("ports", {}) or lib_manual(c, lib["node"], f):
                continue
            ctx = e.get("ctx") if isinstance(e.get("ctx"), int) and e.get("ctx") > 0 else 32768
            out.append(dict(id=lib_id(lib, i, f), runner="native", engine="omlx", node=lib["node"], workdir=wd,
                            omlx_cli=lib["omlx_cli"], max_len=min(ctx, int(lib.get("max_len", 131072))),
                            max_seqs=int(lib.get("max_seqs", 8)), group=lib.get("group"),
                            model=names.get(f, f), model_id=f, repo=f"{lib['dir']}/{f}",
                            port=int(lib["ports"][f]), omlx_base=f"{wd}/omlx-lib/{f}", model_dir=f"{wd}/omlx-lib/{f}/models",
                            link=f"{lib['dir'].rstrip('/')}/{f}", library=True, folder=f, size=e.get("size"),
                            bits=e.get("bits"), type=e.get("type"), mlx=e.get("mlx"), missing=e.get("missing", False),
                            think=e.get("think")))
    return out


def lib_loop():
    while True:
        try:
            lib_scan()
        except Exception as e:
            print("library scan error:", e, file=sys.stderr)
        time.sleep(60)


def llm_backends():
    c = llm_file()
    return c["backends"] + lib_backends(c)


def llm_backend(bid):
    return next((b for b in llm_backends() if b["id"] == bid), None)


def llm_for_model(name):
    hits = [b for b in llm_backends() if b["model"] == name or name in b.get("aliases", [])]
    return next((b for b in hits if llm_state(b["id"])["state"] == "ready"), hits[0] if hits else None)


# ---- load balancing: every backend serving the same model name (or listing it in "aliases") is a replica.
# One proxy process sees every request, so its own in-flight counts are the true load (no shared store needed).
# A replica's load = in-flight requests / its max_seqs + in-flight prompt tokens still being read (prefill) /
# LB_PREFILL_TOKENS, plus requests its /metrics shows that didn't come through us. A conversation (same API key and
# same opening ~1.5k tokens) goes back to the replica that already holds its prompt in cache, unless that replica
# is clearly busier than the least-loaded one (bounded-load affinity, as in SGLang's cache-aware router and
# consistent hashing with bounded loads). Health: the 10 s probe (llm_loop) decides "ready"; a 5 s /health check
# and failed requests (no connection, 502/503/504 before anything reached the caller) take a replica out for
# 30 s, doubling to 5 min while it keeps failing. A request that failed that way is retried once on another replica.
LB_PREFILL_TOKENS = 32768        # in-flight prompt tokens that weigh as much as a full set of max_seqs requests
LB_AFFINITY_SLACK = 0.25         # keep the cached replica while its load is within this of the least loaded one
LB_AFFINITY_CHARS = 6000         # opening of the prompt that identifies a conversation (~1.5k tokens, one cache block)
LB_AFFINITY_TTL = 1800
LB_COOLDOWN, LB_COOLDOWN_MAX = 30, 300
LB = {}                          # backend id -> live routing state
LB_AFFINITY = {}                 # conversation hash -> (backend id, last used)
_lb_lock = threading.Lock()


def _lb(bid):
    return LB.setdefault(bid, dict(inflight=0, tokens=0, served=0, fails=0, down_until=0, reason="", last_fail=0))


def llm_replicas(name, backends=None):
    """Backends that answer to model `name`, in llm_backends() order."""
    return [b for b in (backends or llm_backends()) if b["model"] == name or name in b.get("aliases", [])]


def lb_estimate_tokens(payload, body_len=0):
    """Prompt tokens of a request, roughly (about 3.5 characters a token; an image counts 1,000)."""
    count = globals().get("llm_count_input")             # exact-ish counter, when the input-limit code is present
    if count:
        try:
            n = count(payload, None)
            if isinstance(n, (int, float)) and n >= 0:
                return int(n)
        except Exception:
            pass
    chars, images = 0, 0

    def walk(x):
        nonlocal chars, images
        if isinstance(x, str):
            if x.startswith("data:") and len(x) > 1000:
                images += 1
            else:
                chars += len(x)
        elif isinstance(x, dict):
            for k, v in x.items():
                if k not in ("model", "stream", "stream_options", "max_tokens", "max_completion_tokens", "temperature"):
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    if isinstance(payload, dict):
        walk({k: payload.get(k) for k in ("messages", "prompt", "input", "instructions", "tools", "system")})
        return int(chars / 3.5) + 1000 * images
    return int(body_len / 3.5)


def lb_conversation(who, payload):
    """Hash of the API key and the opening of the prompt: requests of one conversation share it."""
    if not isinstance(payload, dict):
        return None
    head = json.dumps([payload.get("tools"), payload.get("instructions"), payload.get("messages"), payload.get("prompt"),
                       payload.get("input")], ensure_ascii=False, separators=(",", ":"))[:LB_AFFINITY_CHARS]
    return hashlib.sha1(f"{who.get('key_id')}|{payload.get('model')}|{head}".encode()).hexdigest()


def lb_load(b, extra_tokens=0, extra_req=0):
    st, m = _lb(b["id"]), llm_state(b["id"])
    seqs = max(1, int(b.get("max_seqs") or 8))
    mx = m.get("metrics") or {}
    outside = 0                                  # requests the server reports that didn't come through this proxy
    # (oMLX's /api/status counts are shown on Usage > Right now but not used here: read every 5 s, they still include
    # requests that just finished, which made an idle copy look busy. Every request goes through this proxy anyway.)
    if mx and time.time() - m.get("checked", 0) < 30 and "running" in mx:
        outside = max(0, mx.get("running", 0) + mx.get("waiting", 0) - st["inflight"])
    return (st["inflight"] + extra_req + outside) / seqs + (st["tokens"] + extra_tokens) / LB_PREFILL_TOKENS


def lb_pick(replicas, conv=None, tokens=0, exclude=()):
    """Choose the replica for one request -> backend or None. Ready and not cooling down first; if every ready
    replica is cooling down, the best of those (a single-copy model stays usable after one failed request)."""
    now = time.time()
    ready = [b for b in replicas if b["id"] not in exclude and llm_state(b["id"])["state"] == "ready"]
    with _lb_lock:
        live = [b for b in ready if _lb(b["id"])["down_until"] <= now] or ([] if exclude else ready)
        if not live:
            return None
        loads = {b["id"]: lb_load(b, tokens, 1) for b in live}
        least = min(loads.values())
        pick = None
        if conv:
            hit = LB_AFFINITY.get(conv)
            if hit and hit[0] in loads and now - hit[1] < LB_AFFINITY_TTL and loads[hit[0]] <= least + LB_AFFINITY_SLACK:
                pick = next(b for b in live if b["id"] == hit[0])
        if not pick:
            best = [b for b in live if loads[b["id"]] - least < 1e-9]
            # ties: the one that has served fewer requests, so idle replicas take turns
            pick = min(best, key=lambda b: (_lb(b["id"])["served"], secrets.randbelow(1000)))
        if conv:
            LB_AFFINITY[conv] = (pick["id"], now)
            if len(LB_AFFINITY) > 20000:                    # forget the oldest conversations
                for k, _ in sorted(LB_AFFINITY.items(), key=lambda kv: kv[1][1])[:5000]:
                    LB_AFFINITY.pop(k, None)
        st = _lb(pick["id"])
        st["inflight"] += 1
        st["tokens"] += tokens
        st["served"] += 1
    return pick


def lb_has_other(replicas, exclude):
    """Is there another ready replica, not cooling down, to retry on?"""
    now = time.time()
    with _lb_lock:
        return any(b["id"] not in exclude and llm_state(b["id"])["state"] == "ready" and _lb(b["id"])["down_until"] <= now
                   for b in replicas)


def lb_prefilled(bid, tokens):
    """The first bytes of the answer arrived: the prompt has been read, so its tokens no longer weigh."""
    with _lb_lock:
        st = _lb(bid)
        st["tokens"] = max(0, st["tokens"] - tokens)


def lb_done(bid, tokens):
    with _lb_lock:
        st = _lb(bid)
        st["inflight"] = max(0, st["inflight"] - 1)
        st["tokens"] = max(0, st["tokens"] - tokens)


def lb_fail(bid, reason):
    """Take a replica out of rotation: 30 s, doubling while it keeps failing, at most 5 min."""
    with _lb_lock:
        st = _lb(bid)
        st["fails"] += 1
        st["down_until"] = time.time() + min(LB_COOLDOWN * 2 ** (st["fails"] - 1), LB_COOLDOWN_MAX)
        st.update(reason=reason[:200], last_fail=time.time())
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] load balancer: {bid} out of rotation for "
          f"{st['down_until'] - time.time():.0f} s: {reason[:200]}", file=sys.stderr, flush=True)


def lb_ok(bid):
    with _lb_lock:
        st = _lb(bid)
        if st["down_until"] <= time.time():
            st.update(fails=0, reason="")


def lb_status(bid):
    with _lb_lock:
        st = dict(_lb(bid))
    st["down"] = st["down_until"] > time.time()
    return st


def lb_live_counts(b, multi):
    """oMLX /api/status: requests running and waiting on the server itself (also the health check of a replica)."""
    st = llm_state(b["id"])
    try:
        req = urllib.request.Request(llm_upstream(b) + "/api/status", headers={"Authorization": f"Bearer {llm_file()['key']}"})
        d = json.loads(urllib.request.urlopen(req, timeout=3).read())
        with _llm_lock:
            st["live"] = dict(running=int(d.get("active_requests") or 0), waiting=int(d.get("waiting_requests") or 0), at=time.time())
        if multi:
            lb_ok(b["id"])
    except Exception as e:
        with _llm_lock:
            st.pop("live", None)
        if multi and not lb_status(b["id"])["down"]:
            lb_fail(b["id"], f"Health check failed: {e}")


def lb_live():
    """Right now, per replica of every running model: requests running and waiting on the server, slots, health,
    and requests answered in the last hour. Shown on Usage, so anyone can see the load balancer at work."""
    bks = [b for b in llm_backends() if llm_state(b["id"])["state"] in ("ready", "starting", "launching")]
    off = llm_file().get("lb_off") or {}
    hour = {(r["model"], r["node"]): r["n"] for r in q(
        "SELECT model, node, COUNT(*) AS n FROM llm_usage WHERE ts > ? AND node IS NOT NULL GROUP BY model, node", (time.time() - 3600,))}
    out = []
    for b in bks:
        m, lb = llm_state(b["id"]), lb_status(b["id"])
        lv = m.get("live") or {}
        fresh = bool(lv) and time.time() - lv.get("at", 0) < 15
        out.append(dict(model=b["model"], node=b["node"], label=NODE_BY_ID[b["node"]]["label"], state=m["state"],
                        # the server's own count is read every 5 s; the portal's in-flight count is instant, so take the larger
                        slots=int(b.get("max_seqs") or 8), running=max(lv.get("running") or 0, lb["inflight"]) if fresh else None,
                        waiting=lv.get("waiting") if fresh else None, via_portal=lb["inflight"],
                        skipped=lb["down"], reason=lb.get("reason") if lb["down"] else "", until=lb.get("down_until") if lb["down"] else None,
                        last_hour=hour.get((b["model"], b["node"]), 0),
                        # load balancing off for this model and another server takes its requests
                        standby=bool(off.get(b["model"])) and off.get(b["model"]) != b["node"]
                                and any(x["model"] == b["model"] and x["node"] == off[b["model"]] for x in bks)))
    return out


@app.get("/api/llm/live")
@login_required(perm="llm")
def api_llm_live():
    snap, keys = key_gates_snapshot(), []
    if snap:
        admin = g.user["role"] == "admin"
        rows = q(f"""SELECT k.id, k.name, k.prefix, k.user_id, u.username FROM api_keys k JOIN users u ON u.id=k.user_id
                     WHERE k.id IN ({",".join("?" * len(snap))})""", list(snap))
        for r in rows:
            if admin or r["user_id"] == g.user["id"]:
                run, wait, lim = snap[r["id"]]
                keys.append(dict(name=r["name"], prefix=r["prefix"], username=r["username"] if admin else None,
                                 running=run, waiting=wait, limit=lim))
        keys.sort(key=lambda k: (-k["waiting"], -k["running"], k["name"]))
    return jsonify(now=time.time(), replicas=lb_live(), keys=keys)


def lb_health_loop():
    """Every 5 s: /health of each ready replica of a model served by more than one backend."""
    while True:
        try:
            bks = llm_backends()
            names = {}
            for b in bks:
                names[b["model"]] = names.get(b["model"], 0) + 1
                for a in b.get("aliases", []):
                    names[a] = names.get(a, 0) + 1
            for b in bks:
                if llm_state(b["id"])["state"] != "ready":
                    continue
                multi = max([names.get(b["model"], 0)] + [names.get(a, 0) for a in b.get("aliases", [])]) >= 2
                if b.get("engine") == "omlx":
                    lb_live_counts(b, multi)
                    continue
                if not multi:
                    continue
                try:
                    urllib.request.urlopen(urllib.request.Request(llm_upstream(b) + "/health"), timeout=3).read()
                    lb_ok(b["id"])
                except Exception as e:
                    if not lb_status(b["id"])["down"]:
                        lb_fail(b["id"], f"Health check failed: {e}")
        except Exception as e:
            print("load balancer health error:", e, file=sys.stderr)
        time.sleep(5)


def llm_state(bid):
    with _llm_lock:
        return LLM_STATES.setdefault(bid, dict(state="unknown", detail="", since=time.time(), metrics={}, checked=0))


def llm_upstream(b):
    port = b["port"] if b["node"] == LOCAL else ensure_tunnel(b["node"], b["port"])
    return f"http://127.0.0.1:{port}"


def _llm_set(bid, state, detail=""):
    st = llm_state(bid)
    with _llm_lock:
        if st["state"] != state:
            st["since"] = time.time()
        st.update(state=state, detail=detail, checked=time.time())


def _parse_metrics(text):
    want = {"vllm:num_requests_running": "running", "vllm:num_requests_waiting": "waiting",
            "vllm:kv_cache_usage_perc": "kv_cache", "vllm:gpu_cache_usage_perc": "kv_cache",
            "vllm:prefix_cache_queries_total": "pc_queries", "vllm:prefix_cache_hits_total": "pc_hits"}
    out = {}
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0]
        if name in want:
            try:
                out[want[name]] = out.get(want[name], 0) + float(line.rsplit(" ", 1)[1])
            except ValueError:
                pass
    return out


def _native_paths(b):
    return f"{b['workdir']}/run/vllm-{b['id']}.pid", f"{b['workdir']}/logs/vllm-{b['id']}.log"


def llm_probe(b):
    bid = b["id"]
    st = llm_state(bid)
    if st["state"] in ("launching", "stopping") and time.time() - st["since"] < 120:
        return
    if b.get("library") and st["state"] in ("stopped", "failed") and time.time() - st["checked"] < 60:
        return
    label = NODE_BY_ID[b["node"]]["label"]
    restarts = ""
    try:
        if b["runner"] == "docker":
            r = docker_on(b["node"], "inspect", "--format", "{{.State.Status}}|{{.State.ExitCode}}|{{.RestartCount}}",
                          b["container"], timeout=30)
            if r.returncode != 0:
                return _llm_set(bid, "stopped")
            status, code, restarts = (r.stdout.strip().split("|") + ["", "", ""])[:3]
            if status != "running":
                return _llm_set(bid, "failed" if code not in ("0", "") else "stopped",
                                f"The container exited with code {code}." if code not in ("0", "") else "")
        else:
            pidf, logf = _native_paths(b)
            r = ssh_run(NODE_BY_ID[b["node"]], f'if [ -f {pidf} ]; then kill -0 "$(cat {pidf})" 2>/dev/null && echo up '
                        f'|| {{ echo down; tail -n 4 {logf} 2>/dev/null; }}; else echo none; fi', timeout=30)
            out = r.stdout.strip().splitlines()
            if r.returncode != 0 or not out:
                return _llm_set(bid, "unknown", f"Can't reach {label}: {(r.stderr or '').strip()[-150:]}")
            if out[0] == "none":
                return _llm_set(bid, "stopped")
            if out[0] == "down":
                return _llm_set(bid, "failed", "The model server stopped. Last log lines: " + " | ".join(out[1:])[-300:])
    except Exception as e:
        return _llm_set(bid, "unknown", f"Can't reach {label}: {e}")
    try:
        base = llm_upstream(b)
        urllib.request.urlopen(urllib.request.Request(base + "/health"), timeout=3).read()
    except Exception:
        return _llm_set(bid, "starting", "Loading the model. This takes a few minutes after a start."
                        + (f" The server has restarted {restarts} times." if restarts not in ("0", "") else ""))
    if b.get("engine") == "omlx" and not st.get("omlx_ready"):
        try:
            omlx_prepare(b, base)
            st["omlx_ready"] = True
        except Exception as e:
            return _llm_set(bid, "starting", f"Loading the model. ({str(e)[:120]})")
    try:
        req = urllib.request.Request(base + "/metrics", headers={"Authorization": f"Bearer {llm_file()['key']}"})
        m = _parse_metrics(urllib.request.urlopen(req, timeout=5).read().decode())
    except Exception:
        m = {}
    with _llm_lock:
        st["metrics"] = m
    _llm_set(bid, "ready")


def omlx_prepare(b, base):
    """Give the model its API name (alias) and load it, so the first caller doesn't wait for the load."""
    hdr = {"Authorization": f"Bearer {llm_file()['key']}", "Content-Type": "application/json"}
    mid = b["model_id"]
    req = urllib.request.Request(f"{base}/admin/api/models/{mid}/settings", method="PUT", headers=hdr,
                                 data=json.dumps({"model_alias": b["model"]}).encode())
    urllib.request.urlopen(req, timeout=30).read()
    req = urllib.request.Request(f"{base}/admin/api/models/{mid}/load", method="POST", headers=hdr, data=b"{}")
    urllib.request.urlopen(req, timeout=600).read()          # returns once the weights are in memory


def llm_loop():
    while True:
        for b in llm_backends():
            try:
                llm_probe(b)
            except Exception as e:
                print("llm probe error:", b.get("id"), e, file=sys.stderr)
        time.sleep(10)


def llm_gpu_mib(b):
    with _state_lock:
        procs = list(NODE_STATE[b["node"]]["procs"])
    if b["runner"] == "docker":
        return sum(p.get("mem") or 0 for p in procs if (p.get("container") or {}).get("name") == b["container"]) or None
    return sum(p.get("mem") or 0 for p in procs if ("vllm" in (p.get("cmd") or "") or "omlx" in (p.get("cmd") or ""))
               and f"--port {b['port']}" in (p.get("cmd") or "")) or None


def llm_start(bid, username):
    b = llm_backend(bid)
    if not b:
        raise ValueError("Unknown model")
    node, label, key = b["node"], NODE_BY_ID[b["node"]]["label"], llm_file()["key"]
    # backends in the same group share one machine's memory: starting one stops the others first
    if b.get("group"):
        for other in llm_backends():
            if other["id"] != bid and other.get("group") == b["group"] and llm_state(other["id"])["state"] in ("ready", "starting", "launching"):
                llm_stop(other["id"], username)
    llm_state(bid).pop("omlx_ready", None)
    if b["runner"] == "native" and b.get("engine") == "omlx":
        pidf, logf = _native_paths(b)
        base, models = b["omlx_base"], b["model_dir"]
        # settings.json (mode 600) holds the API key, so it never appears on a command line
        link = f'ln -sfn {b["link"]} {models}/{b["model_id"]} && ' if b.get("link") else ""
        cmd = (f'cd {b["workdir"]} && mkdir -p run logs {base} {models} && {link}'
               f'if [ -f {pidf} ] && kill -0 "$(cat {pidf})" 2>/dev/null; then echo "already running"; exit 0; fi; '
               f'read -r K; umask 077; printf \'{{"server": {{"host": "127.0.0.1", "port": {int(b["port"])}}}, '
               f'"model": {{"model_dirs": ["%s"]}}, "auth": {{"api_key": "%s"}}}}\n\' "$(cd {models} && pwd)" "$K" > {base}/settings.json; '
               f'(OMLX_BASE_PATH={base} nohup {b["omlx_cli"]} serve --headless --host 127.0.0.1 --port {int(b["port"])} '
               f'--model-dir "$(cd {models} && pwd)" --max-concurrent-requests {int(b["max_seqs"])} '
               f'--paged-ssd-cache-max-size {b.get("ssd_cache", "100GB")} > {logf} 2>&1 < /dev/null & '
               f'echo $! > {pidf}); echo started')
        r = ssh_run(NODE_BY_ID[node], cmd, stdin=key + "\n", timeout=60)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[-400:])
        health_want(bid, True)
        _llm_set(bid, "launching", "Started. Loading the model takes a minute or two.")
        audit(username, "llm_start", f"{b['model']} on {label}")
        return
    if b["runner"] == "native":
        pidf, logf = _native_paths(b)
        q_ = shlex.quote
        serve = " ".join(q_(x) for x in ["serve", b["repo"], "--served-model-name", b["model"], "--host", "127.0.0.1",
                                         "--port", str(b["port"]), "--max-model-len", str(b["max_len"]),
                                         "--max-num-seqs", str(b["max_seqs"]), *b.get("extra", [])])
        cmd = (f'cd {b["workdir"]} && mkdir -p run logs && '
               f'if [ -f {pidf} ] && kill -0 "$(cat {pidf})" 2>/dev/null; then echo "already running"; exit 0; fi; '
               f'read -r VLLM_API_KEY; export VLLM_API_KEY; '
               f'(HF_HOME={b["hf_home"]} HF_HUB_OFFLINE=1 nohup {b["venv"]}/bin/vllm {serve} > {logf} 2>&1 < /dev/null & '
               f'echo $! > {pidf}); echo started')
        r = ssh_run(NODE_BY_ID[node], cmd, stdin=key + "\n", timeout=60)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[-400:])
        health_want(bid, True)
        _llm_set(bid, "launching", "Started. Loading the model takes a few minutes.")
        audit(username, "llm_start", f"{b['model']} on {label}")
        return
    with _state_lock:
        g0 = next((x for x in NODE_STATE[node]["gpus"] if x["index"] == 0), None)
    free = effective_free_gpu(node)
    if free is not None:
        free += llm_gpu_mib(b) or 0            # a running copy is replaced, so its memory counts as free
    if g0 and free is not None:
        need = int(g0["mem_total"] * b["gpu_util"])
        if free < need:
            raise ValueError(f"The model needs {need / 1024:.1f} GB of GPU memory on {label}; "
                             f"{free / 1024:.1f} GB is free. Stop sessions or unload Ollama models there first.")
    docker_on(node, "rm", "-f", b["container"], timeout=60)
    for d in (b["hf_home"], b["cache"]):
        if node == LOCAL:
            os.makedirs(d, exist_ok=True)
        else:
            ssh_run(NODE_BY_ID[node], f"mkdir -p {shlex.quote(d)}", timeout=20)
    args = ["run", "-d", "--name", b["container"], "--restart", "unless-stopped", "--gpus", "device=0",
            "--shm-size", "8g", "-p", f"127.0.0.1:{b['port']}:8000", "--user", node_uid(node),
            "-v", f"{b['hf_home']}:/hf", "-v", f"{b['cache']}:/cache",
            "-e", "HF_HOME=/hf", "-e", "HOME=/cache", "-e", "XDG_CACHE_HOME=/cache", "-e", "USER=gpuhub", "-e", "LOGNAME=gpuhub",
            "-e", "VLLM_CACHE_ROOT=/cache/vllm", "-e", "TRITON_CACHE_DIR=/cache/triton",
            "-e", "TORCHINDUCTOR_CACHE_DIR=/cache/inductor", "-e", "VLLM_API_KEY",
            "--label", "gpuhub.service=llm", "--label", f"gpuhub.model={b['model']}",
            "--entrypoint", "vllm", b["image"], "serve", b["repo"], "--served-model-name", b["model"],
            "--host", "0.0.0.0", "--port", "8000", "--gpu-memory-utilization", str(b["gpu_util"]),
            "--max-model-len", str(b["max_len"]), "--max-num-seqs", str(b["max_seqs"]),
            "--enable-prefix-caching", "--enable-prompt-tokens-details", *b.get("extra", [])]
    r = docker_on(node, *args, env={"VLLM_API_KEY": key}, timeout=120)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-400:])
    health_want(bid, True)
    _llm_set(bid, "launching", "Container started. Loading the model takes 2–5 minutes.")
    audit(username, "llm_start", f"{b['model']} on {label}")


def llm_stop(bid, username):
    b = llm_backend(bid)
    if not b:
        return
    health_want(bid, False)
    _llm_set(bid, "stopping")
    try:
        if b["runner"] == "native":
            pidf, _ = _native_paths(b)
            ssh_run(NODE_BY_ID[b["node"]], f'if [ -f {pidf} ]; then p=$(cat {pidf}); kill "$p" 2>/dev/null; '
                    f'for i in $(seq 1 40); do kill -0 "$p" 2>/dev/null || break; sleep 1; done; kill -9 "$p" 2>/dev/null; '
                    f'rm -f {pidf}; fi', timeout=90)
        else:
            docker_on(b["node"], "stop", "-t", "20", b["container"], timeout=60)
            docker_on(b["node"], "rm", "-f", b["container"], timeout=60)
    finally:
        _llm_set(bid, "stopped")
    audit(username, "llm_stop", f"{b['model']} on {NODE_BY_ID[b['node']]['label']}")


def llm_logs(b, lines=200):
    if b["runner"] == "native":
        _, logf = _native_paths(b)
        r = ssh_run(NODE_BY_ID[b["node"]], f"tail -n {int(lines)} {logf} 2>/dev/null || echo 'No server log yet.'", timeout=30)
        return r.stdout
    r = docker_on(b["node"], "logs", "--tail", str(int(lines)), b["container"], timeout=30)
    return (r.stdout + r.stderr) if r.returncode == 0 else "No server log: the model isn't running."


def _key_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


_key_seen = {}


def llm_key_user(token):
    """API key -> {key_id, user_id, username} if the key is live and its owner active."""
    if not token or not token.startswith(KEY_PREFIX) or len(token) > 200:
        return None
    row = q("""SELECT k.id AS key_id, k.user_id, u.username, u.role, u.perms, k.expires, k.max_input, k.max_concurrent FROM api_keys k JOIN users u ON u.id=k.user_id
               WHERE k.hash=? AND k.revoked IS NULL AND u.status='active'""", (_key_hash(token),), one=True)
    if row and (row["expires"] is None or row["expires"] <= time.time()):
        return dict(expired=row["expires"] or 0, username=row["username"])
    if row and "llm" not in user_perms(row)["perms"]:
        return dict(denied=True, username=row["username"])
    if row:
        row = {k: row[k] for k in ("key_id", "user_id", "username", "max_input", "max_concurrent")}
    if row and time.time() - _key_seen.get(row["key_id"], 0) > 60:
        _key_seen[row["key_id"]] = time.time()
        ex("UPDATE api_keys SET last_used=? WHERE id=?", (time.time(), row["key_id"]))
    return row


# ---- input-token limit per request, per API key
# Every key may send at most KEY_INPUT_DEFAULT input tokens in one request unless an admin sets api_keys.max_input
# (up to the largest context a model is served with). Counted before the request reaches the model, with the
# model's own tokenizer (tokenizer.json fetched once from the model folder and kept in DATA/tokenizers).
KEY_INPUT_DEFAULT = 70000
KEY_INPUT_MIN = 1000
IMAGE_TOKENS = 1000           # an image counts as this many input tokens (its real cost depends on its size)
MSG_OVERHEAD = 5              # chat template tokens around each message ("<|im_start|>role\n ... <|im_end|>\n")
TOOLS_OVERHEAD = 100          # the template's instructions around tool definitions
CHAT_OVERHEAD = 16            # the reply's opening (role header, empty thinking block) in chat requests
TOK_DIR = DATA / "tokenizers"
_tok_cache, _tok_fail, _tok_lock = {}, {}, threading.Lock()


def key_input_max():
    """The most an admin may allow: the longest context any model is served with."""
    return max([int(b.get("max_len") or 0) for b in llm_backends()] + [KEY_INPUT_DEFAULT])


def key_input_limit(who):
    return int(who.get("max_input") or KEY_INPUT_DEFAULT)


# ---- requests at once, per API key, with a queue
# Each key may have KEY_CONC_DEFAULT requests running at once unless an admin sets api_keys.max_concurrent. Extra requests
# wait in the key's own queue (oldest first) and start as soon as one of the key's requests finishes; they are never
# refused for being over the limit. Safety nets: at most KEY_QUEUE_MAX waiting per key, and a request that has waited
# KEY_QUEUE_WAIT_MAX seconds gets a 429 (nginx gives up on /v1 after 600 s). A waiting request whose caller hung up
# leaves the queue (aiohttp doesn't cancel handlers on disconnect, so the waiter checks the connection itself).
# The gates live in the proxy's event loop; Flask threads only read them (KEY_GATES) or post a new limit (KEY_CONC_SET).
KEY_CONC_DEFAULT = 4
KEY_CONC_MIN = 1
KEY_QUEUE_MAX = 200
KEY_QUEUE_WAIT_MAX = 1770          # just under nginx's 1800 s for /gpuhub/v1/
KEY_GATES = {}                # key id -> {"running": n, "waiters": deque of futures, "limit": n}
KEY_CONC_SET = {}             # key id -> limit just set by an admin (applies to requests already waiting)


def key_conc_max():
    """The most an admin may allow: every request slot of the largest model pool (more would only wait on the servers)."""
    pools = {}
    for b in llm_backends():
        pools[b["model"]] = pools.get(b["model"], 0) + int(b.get("max_seqs") or 8)
    return max(list(pools.values()) + [KEY_CONC_DEFAULT])


def key_conc_limit(who):
    kid = who["key_id"]
    return int(KEY_CONC_SET.get(kid) or who.get("max_concurrent") or KEY_CONC_DEFAULT)


class KeyQueueFull(Exception):
    pass


class KeyQueueTimeout(Exception):
    pass


class KeyClientGone(Exception):
    pass


def _gate(kid):
    return KEY_GATES.setdefault(kid, {"running": 0, "waiters": collections.deque(), "limit": KEY_CONC_DEFAULT})


def _gate_pump(kid):
    """Hand free slots to the oldest waiters (FIFO). Runs in the event loop."""
    g = _gate(kid)
    g["limit"] = int(KEY_CONC_SET.get(kid) or g["limit"])
    while g["waiters"] and g["running"] < g["limit"]:
        f = g["waiters"].popleft()
        if f.done():                       # cancelled while waiting
            continue
        g["running"] += 1
        f.set_result(True)


async def key_gate_acquire(who, request):
    """Wait for a free slot of this key -> seconds waited. Raises KeyQueueFull / KeyQueueTimeout / KeyClientGone."""
    kid = who["key_id"]
    g = _gate(kid)
    g["limit"] = key_conc_limit(who)
    if g["running"] < g["limit"] and not g["waiters"]:
        g["running"] += 1
        return 0.0
    if len(g["waiters"]) >= KEY_QUEUE_MAX:
        raise KeyQueueFull()
    fut = asyncio.get_running_loop().create_future()
    g["waiters"].append(fut)
    t0 = time.time()
    try:
        while True:
            try:
                await asyncio.wait_for(asyncio.shield(fut), 0.5)
                return time.time() - t0
            except asyncio.TimeoutError:
                pass
            if fut.done():
                return time.time() - t0
            tr = request.transport
            if tr is None or tr.is_closing():
                raise KeyClientGone()
            if time.time() - t0 > KEY_QUEUE_WAIT_MAX:
                raise KeyQueueTimeout()
            _gate_pump(kid)                # an admin may have raised the limit meanwhile
    except BaseException:
        if fut.done() and not fut.cancelled():
            key_gate_release(kid)          # the slot arrived just as we gave up: pass it on
        else:
            fut.cancel()
            try:
                g["waiters"].remove(fut)
            except ValueError:
                pass
        raise


def key_gate_release(kid):
    g = _gate(kid)
    g["running"] = max(0, g["running"] - 1)
    _gate_pump(kid)
    if not g["running"] and not g["waiters"]:
        KEY_GATES.pop(kid, None)


def key_gates_snapshot():
    """{key id: (running, waiting, limit)} for keys with requests in progress (read from a Flask thread)."""
    out = {}
    for kid, g in list(KEY_GATES.items()):
        w = sum(1 for f in list(g["waiters"]) if not f.done())
        if g["running"] or w:
            out[kid] = (g["running"], w, g["limit"])
    return out


def _tok_fetch_cmd(b):
    """Shell command printing the model's tokenizer.json on its server, or None if we don't know where it is."""
    dirs = [d for d in (b.get("link"), b.get("repo")) if isinstance(d, str) and d[:1] in "/~"]
    if dirs:
        return " || ".join(f"cat {shlex.quote(d) if d[0] == '/' else d}/tokenizer.json 2>/dev/null" for d in dirs)
    if b.get("repo") and b.get("hf_home"):            # a Hugging Face repo in the server's HF cache
        hub = f"{b['hf_home']}/hub/models--{b['repo'].replace('/', '--')}"
        return f"cat \"$(ls -d {shlex.quote(hub)}/snapshots/*/ | head -1)tokenizer.json\" 2>/dev/null"
    return None


def llm_tokenizer(b):
    """The model's tokenizer (cached in memory and on disk), or None if it can't be had (then lengths are estimated)."""
    key = re.sub(r"[^A-Za-z0-9._-]", "_", b.get("model_id") or b.get("repo") or b["model"])[:120]
    with _tok_lock:
        if key in _tok_cache:
            return _tok_cache[key]
        if time.time() - _tok_fail.get(key, 0) < 300:
            return None
        try:
            from tokenizers import Tokenizer
        except ImportError:
            _tok_fail[key] = time.time()
            return None
        path = TOK_DIR / f"{key}.json"
        try:
            if not path.exists():
                cmd = _tok_fetch_cmd(b)
                if not cmd:
                    raise RuntimeError("no tokenizer location")
                if b["node"] == LOCAL:
                    r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=60)
                else:
                    r = ssh_run(NODE_BY_ID[b["node"]], cmd, timeout=60)
                if r.returncode != 0 or not r.stdout.strip().startswith("{"):
                    raise RuntimeError("tokenizer.json not found")
                TOK_DIR.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(r.stdout)
                tmp.replace(path)
            tok = Tokenizer.from_file(str(path))
        except Exception as e:
            print(f"tokenizer for {b['model']}: {e}; estimating input length instead", file=sys.stderr)
            _tok_fail[key] = time.time()
            return None
        _tok_cache[key] = tok
        return tok


def _input_parts(payload):
    """(texts, number of messages, number of images, tools) of a chat/completions/responses request body."""
    texts, n_msg, n_img = [], 0, 0

    def content(c):
        nonlocal n_img
        if isinstance(c, str):
            texts.append(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, str):
                    texts.append(part)
                elif isinstance(part, dict):
                    t = part.get("type", "")
                    if "image" in t:
                        n_img += 1
                    elif "audio" in t or "file" in t:
                        texts.append(json.dumps(part)[:200000])
                    elif isinstance(part.get("text"), str):
                        texts.append(part["text"])
        elif isinstance(c, dict):
            content([c])

    def message(m):
        nonlocal n_msg
        if isinstance(m, str):
            n_msg += 1
            texts.append(m)
            return
        if not isinstance(m, dict):
            return
        n_msg += 1
        content(m.get("content"))
        for k in ("reasoning_content", "reasoning", "name", "output", "arguments"):
            if isinstance(m.get(k), str):
                texts.append(m[k])
        for tc in m.get("tool_calls") or []:
            if isinstance(tc, dict):
                texts.append(json.dumps(tc.get("function") or tc))

    for m in payload.get("messages") or []:               # chat completions
        message(m)
    p = payload.get("prompt")                              # completions
    if isinstance(p, str):
        texts.append(p)
    elif isinstance(p, list):
        texts.extend(x for x in p if isinstance(x, str))
    if isinstance(payload.get("instructions"), str):     # responses
        n_msg += 1
        texts.append(payload["instructions"])
    i = payload.get("input")
    if isinstance(i, str):
        n_msg += 1
        texts.append(i)
    elif isinstance(i, list):
        for m in i:
            message(m)
    tools = payload.get("tools") or payload.get("functions") or []
    return texts, n_msg, n_img, tools if isinstance(tools, list) else []


def llm_count_input(payload, b):
    """Input tokens of a request body for backend b: the model's tokenizer when available, else an estimate that
    errs high (3 characters per token). Includes the chat template's tokens per message, tools and images.
    Runs in a worker thread (tokenizing 100k tokens takes about 50 ms)."""
    texts, n_msg, n_img, tools = _input_parts(payload if isinstance(payload, dict) else {})
    if tools:
        texts.append(json.dumps(tools))
    tok = llm_tokenizer(b)
    if tok is not None:
        texts = [t for t in texts if t]
        n = sum(len(e.ids) for e in tok.encode_batch(texts, add_special_tokens=False)) if texts else 0
    else:
        n = sum((len(t.encode()) + 2) // 3 for t in texts)
    chat = isinstance(payload, dict) and bool(payload.get("messages"))
    return n + n_msg * MSG_OVERHEAD + (TOOLS_OVERHEAD if tools else 0) + (CHAT_OVERHEAD if chat else 0) + n_img * IMAGE_TOKENS + 3


def local_hour(ts):
    off = time.localtime(ts).tm_gmtoff                 # hours aligned to local time, like the Usage charts
    return (int(ts + off) // 3600) * 3600 - off


HOURLY_UPSERT = """INSERT INTO llm_usage_hourly(hour,user_id,key_id,model,requests,input,cached,output,errors,ok_ms,ok,last,reasoning,ref_cost)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(hour,user_id,key_id,model) DO UPDATE SET
    requests=requests+excluded.requests, input=input+excluded.input, cached=cached+excluded.cached,
    output=output+excluded.output, errors=errors+excluded.errors, ok_ms=ok_ms+excluded.ok_ms, ok=ok+excluded.ok,
    last=MAX(last, excluded.last), reasoning=COALESCE(reasoning,0)+excluded.reasoning,
    ref_cost=COALESCE(ref_cost,0)+excluded.ref_cost"""


def llm_hourly_backfill():
    """Once: build the hourly totals from the requests recorded before the table existed."""
    if q("SELECT 1 FROM llm_usage_hourly LIMIT 1", one=True):
        return
    rows = q("SELECT ts,user_id,key_id,model,prompt_tokens,cached_tokens,completion_tokens,status,ms FROM llm_usage")
    for r in rows:
        ok = r["status"] < 400
        ex(HOURLY_UPSERT, (local_hour(r["ts"]), r["user_id"], r["key_id"], r["model"] or "", 1, r["prompt_tokens"] or 0,
                           r["cached_tokens"] or 0, r["completion_tokens"] or 0, int(not ok), r["ms"] if ok else 0, int(ok), r["ts"], 0, 0))   # cost: llm_cost_backfill


def llm_cost_backfill():
    """Once: price the requests recorded before cost tracking (every request since the start is still stored)."""
    rows = q("SELECT id, prompt_tokens, cached_tokens, completion_tokens FROM llm_usage WHERE ref_cost IS NULL")
    if not rows:
        return
    with _db_lock, db() as c:
        c.executemany("UPDATE llm_usage SET ref_cost=? WHERE id=?",
                      [(ref_cost(r["prompt_tokens"] or 0, r["cached_tokens"] or 0, r["completion_tokens"] or 0), r["id"]) for r in rows])
        sums = {}
        for r in c.execute("SELECT ts, user_id, key_id, model, ref_cost FROM llm_usage WHERE id IN (%s)" % ",".join(str(r["id"]) for r in rows)):
            k = (local_hour(r[0]), r[1], r[2], r[3] or "")
            sums[k] = sums.get(k, 0) + r[4]
        c.executemany("UPDATE llm_usage_hourly SET ref_cost=COALESCE(ref_cost,0)+? WHERE hour=? AND user_id=? AND key_id IS ? AND model=?",
                      [(v, *k) for k, v in sums.items()])


def llm_record(who, endpoint, model, usage, status, ms, stream, node=None, queued_ms=None):
    usage = usage or {}
    det = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    now, ok = time.time(), status < 400
    inp, cac = int(usage.get("prompt_tokens", usage.get("input_tokens")) or 0), int(det.get("cached_tokens") or 0)
    out = int(usage.get("completion_tokens", usage.get("output_tokens")) or 0)
    odet = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    rsn = odet.get("reasoning_tokens") if isinstance(odet, dict) else None      # thinking, part of the output
    rsn = int(rsn) if isinstance(rsn, (int, float)) else None
    cost = ref_cost(inp, cac, out)
    ex(HOURLY_UPSERT, (local_hour(now), who["user_id"], who["key_id"], (model or "")[:120], 1, inp, cac, out,
                       int(not ok), int(ms) if ok else 0, int(ok), now, rsn or 0, cost))
    ex("""INSERT INTO llm_usage(ts,user_id,key_id,model,endpoint,prompt_tokens,cached_tokens,completion_tokens,status,ms,stream,reasoning_tokens,ref_cost,node,queued_ms)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
       (time.time(), who["user_id"], who["key_id"], (model or "")[:120], endpoint[:80],
        int(usage.get("prompt_tokens", usage.get("input_tokens")) or 0), int(det.get("cached_tokens") or 0),
        int(usage.get("completion_tokens", usage.get("output_tokens")) or 0), status, int(ms), int(bool(stream)), rsn, cost, node,
        int(queued_ms) if queued_ms else None))


@app.get("/api/llm")
@login_required(perm="llm")
def api_llm():
    admin = g.user["role"] == "admin"
    models, shown = [], set()
    bks = llm_backends()
    lb_off = llm_file().get("lb_off") or {}
    for bk in bks:
        st = llm_state(bk["id"])
        if not admin and (st["state"] != "ready" or bk["model"] in shown):   # users: models they can call now, once each
            continue
        shown.add(bk["model"])
        m = dict(id=bk["id"], model=bk["model"], state=st["state"], since=st["since"], max_len=bk["max_len"],
                 think=bk.get("think"))           # how thinking is controlled (Quickstart's Thinking setting)
        if admin:                                  # server details only for admins
            m.update({k: bk.get(k) for k in ("library", "folder", "size", "bits", "type", "mlx", "missing")})
            m.update(lb_off=lb_off.get(bk["model"]))     # load balancing off: the node that takes every request
            m.update(detail=st["detail"], metrics=st["metrics"], repo=bk["repo"], node=bk["node"], runner=bk["runner"],
                     engine="oMLX" if bk.get("engine") == "omlx" else "vLLM", group=bk.get("group"),
                     node_label=NODE_BY_ID[bk["node"]]["label"], gpu_mib=llm_gpu_mib(bk))
            lb = lb_status(bk["id"])                   # load balancer: this replica's share right now
            m.update(replicas=len(llm_replicas(bk["model"], bks)), max_seqs=bk.get("max_seqs"),
                     lb=dict(inflight=lb["inflight"], served=lb["served"], down=lb["down"],
                             until=lb["down_until"] if lb["down"] else None, reason=lb["reason"] if lb["down"] else ""))
        models.append(m)
    keys = q("""SELECT id, name, prefix, created, last_used, expires, max_input, max_concurrent FROM api_keys WHERE user_id=? AND revoked IS NULL
                ORDER BY created DESC""", (g.user["id"],))
    out = dict(models=models, endpoint=public_base() + "/v1", keys=keys, key_ttl=KEY_TTL_SECS, key_max_extend=KEY_MAX_EXTEND_DAYS, key_extend_step=KEY_EXTEND_STEP_DAYS, key_never=KEY_NEVER,
               key_input_default=KEY_INPUT_DEFAULT, key_input_min=KEY_INPUT_MIN, key_input_max=key_input_max(),
               key_conc_default=KEY_CONC_DEFAULT, key_conc_min=KEY_CONC_MIN, key_conc_max=key_conc_max(),
               node_labels={n["id"]: n["label"] for n in NODES})       # "Served by" in the Quickstart playground
    if admin:
        out["all_keys"] = q("""SELECT k.id, k.name, k.prefix, k.created, k.last_used, k.expires, k.max_input, k.max_concurrent, k.revoked, u.username
                               FROM api_keys k JOIN users u ON u.id=k.user_id ORDER BY u.username, k.created""")
        # users whose requests go to one server only (llm.json "user_nodes"), by server name
        out["user_nodes"] = {u: NODE_BY_ID[n]["label"] for u, n in (llm_file().get("user_nodes") or {}).items() if n in NODE_BY_ID}
        out["users"] = [r["username"] for r in q("SELECT username FROM users WHERE status='active' ORDER BY username")]
        ls = libs(llm_file())
        if ls:
            with _lib_lock:
                scans = [(lib, lib_scan_of(lib, i)) for i, lib in enumerate(ls)]
            out["library"] = dict(
                dirs=[dict(dir=lib["dir"], node_label=NODE_BY_ID[lib["node"]]["label"]) for lib in ls],
                dir=ls[0]["dir"], node_label=" and ".join(NODE_BY_ID[lib["node"]]["label"] for lib in ls),
                scanned=min((sc["scanned"] for _, sc in scans), default=0),
                error="; ".join(sc["error"] for _, sc in scans if sc.get("error")) or None,
                problems=[dict(folder=e["folder"], problem=e["problem"], size=e.get("size"), node_label=NODE_BY_ID[lib["node"]]["label"])
                          for lib, sc in scans for e in sc["entries"] if e.get("problem")])
    return jsonify(out)


@app.post("/api/llm/rescan")
@login_required(admin=True)
def api_llm_rescan():
    lib_scan()
    c = llm_file()
    scans = [(lib, lib_scan_of(lib, i)) for i, lib in enumerate(libs(c))]
    errs = [sc["error"] for _, sc in scans if sc.get("error")]
    if errs and len(errs) == len(scans):
        return jsonify(error="; ".join(errs)), 502
    parts = [f"{sum(1 for e in sc['entries'] if not e.get('problem')) + sum(1 for b in c['backends'] if b.get('node') == lib['node'])} "
             f"on {NODE_BY_ID[lib['node']]['label']}" for lib, sc in scans]
    return jsonify(ok=True, message=f"Checked the model folders: {', '.join(parts)} ready to use." + (f" {'; '.join(errs)}" if errs else ""))


@app.post("/api/llm/lb")
@login_required(admin=True)
def api_llm_lb():
    """Turn load balancing of one model on (every running copy takes requests) or off (one server's copy only)."""
    d = request.get_json(force=True) or {}
    model, on, node = d.get("model") or "", bool(d.get("enabled")), d.get("node")
    reps = llm_replicas(model)
    if len(reps) < 2:
        return jsonify(error="That model runs on one server only, so there is nothing to balance."), 400
    nodes = {r["node"]: NODE_BY_ID[r["node"]]["label"] for r in reps}
    if not on and node not in nodes:
        return jsonify(error="Pick the server that should take every request."), 400
    c = llm_file()
    off = c.setdefault("lb_off", {})
    if on:
        off.pop(model, None)
    else:
        off[model] = node
    if not off:
        c.pop("lb_off", None)
    llm_save(c)
    if on:
        audit(g.user["username"], "llm_lb", f"{model}: load balancing on across {', '.join(nodes.values())}")
        return jsonify(ok=True, message=f"Load balancing is on: requests for {model} go to whichever of {' and '.join(nodes.values())} is least busy.")
    audit(g.user["username"], "llm_lb", f"{model}: load balancing off, every request to {nodes[node]}")
    return jsonify(ok=True, message=f"Load balancing is off: every request for {model} goes to {nodes[node]}. "
                                    f"The other copy stays loaded, so turning it back on is instant.")


@app.post("/api/llm/rename")
@login_required(admin=True)
def api_llm_rename():
    d = request.get_json(force=True) or {}
    bk, name = llm_backend(d.get("id") or ""), (d.get("name") or "").strip()
    if not bk or not bk.get("library"):
        return jsonify(error="Unknown model"), 404
    if not MODEL_NAME_RE.match(name):
        return jsonify(error="Use up to 80 letters, digits, “.”, “_”, “-”, “:” or “/”, starting with a letter or digit."), 400
    if any(b["model"] == name and b.get("folder") != bk["folder"] for b in llm_backends()):
        return jsonify(error=f"Another model is already called {name}."), 409
    c = llm_file()
    for lib in libs(c):                                   # the same folder on every Mac keeps one name
        names = lib.setdefault("names", {})
        if name == bk["folder"]:
            names.pop(bk["folder"], None)
        else:
            names[bk["folder"]] = name
    llm_save(c)
    for b in llm_backends():
        if b.get("library") and b.get("folder") == bk["folder"]:
            llm_state(b["id"]).pop("omlx_ready", None)    # a running model takes the new name on the next check
    audit(g.user["username"], "llm_renamed", f"{bk['model']} → {name}")
    return jsonify(ok=True, message=f"Renamed to {name}. Programs must use the new name from now on.")


@app.post("/api/llm/<action>")
@login_required(admin=True)
def api_llm_action(action):
    bid = (request.get_json(force=True) or {}).get("id") or llm_backends()[0]["id"]
    if not llm_backend(bid):
        return jsonify(error="Unknown model"), 404
    try:
        if action == "start":
            llm_start(bid, g.user["username"])
            return jsonify(ok=True, message="Starting. The model is ready in a few minutes.")
        if action == "stop":
            threading.Thread(target=llm_stop, args=(bid, g.user["username"]), daemon=True).start()
            return jsonify(ok=True, message="Stopping the model.")
    except ValueError as e:
        return jsonify(error=str(e)), 409
    except Exception as e:
        _llm_set(bid, "failed", str(e)[:300])
        return jsonify(error=f"Couldn't start the model: {e}"), 502
    return jsonify(error="Unknown action"), 404


@app.get("/api/llm/logs")
@login_required(admin=True)
def api_llm_logs():
    bk = llm_backend(request.args.get("id") or llm_backends()[0]["id"])
    if not bk:
        return jsonify(error="Unknown model"), 404
    return jsonify(log=llm_logs(bk).replace(llm_file()["key"], "***")[-30000:])


@app.post("/api/llm/keys")
@login_required(perm="llm")
def api_llm_key_create():
    name = ((request.get_json(force=True) or {}).get("name") or "").strip()[:60] or "My key"
    if q("SELECT COUNT(*) AS n FROM api_keys WHERE user_id=? AND revoked IS NULL AND expires > ?",
         (g.user["id"], time.time()), one=True)["n"] >= 20:
        return jsonify(error="You have 20 keys. Revoke one you no longer use first."), 409
    token = KEY_PREFIX + secrets.token_urlsafe(32)
    t = time.time()
    kid = ex("INSERT INTO api_keys(user_id,name,prefix,hash,created,expires) VALUES(?,?,?,?,?,?)",
             (g.user["id"], name, token[:len(KEY_PREFIX) + 6], _key_hash(token), t, t + KEY_TTL_SECS))
    audit(g.user["username"], "llm_key_create", f"{name} ({token[:len(KEY_PREFIX) + 6]}…)")
    return jsonify(ok=True, id=kid, key=token, name=name, expires=t + KEY_TTL_SECS)


KEY_MAX_EXTEND_DAYS = 365       # an admin can push a key's expiry to at most this far ahead
KEY_EXTEND_STEP_DAYS = 14       # ...adding at most this many days per extension
KEY_NEVER = 253370764800        # api_keys.expires for a key that never expires (1 Jan 9999), so every "expires > now" check still holds


@app.post("/api/llm/keys/<int:kid>/extend")
@login_required(admin=True)
def api_llm_key_extend(kid):
    """Admins: give a key more days, or {"never": true} to remove its expiry. Days count from its current expiry, or from now
    if it has already expired. {"days": n, "from_never": true} puts an expiry back on a key that never expires."""
    body = request.get_json(force=True, silent=True)
    body = body if isinstance(body, dict) else {}
    never = body.get("never") is True
    try:
        days = 0 if never else int(body.get("days"))
    except (TypeError, ValueError):
        return jsonify(error="Choose how many days to add."), 400
    if not never and not 1 <= days <= KEY_EXTEND_STEP_DAYS:
        return jsonify(error=f"Add between 1 and {KEY_EXTEND_STEP_DAYS} days."), 400
    k = q("SELECT k.*, u.username FROM api_keys k JOIN users u ON u.id=k.user_id WHERE k.id=? AND k.revoked IS NULL", (kid,), one=True)
    if not k:
        return jsonify(error="Key not found, or it has been revoked"), 404
    now_ = time.time()
    was_never = k["expires"] == KEY_NEVER
    was = ("never expired" if was_never else "had expired" if (k["expires"] or 0) <= now_
           else f"was {local_time(k['expires'], '%d %b %Y %H:%M')}")
    who = f"{k['name']} ({k['prefix']}…) of {k['username']}"
    if never:
        if not was_never:
            ex("UPDATE api_keys SET expires=?, warned=NULL, expired_noted=NULL WHERE id=?", (KEY_NEVER, kid))
            audit(g.user["username"], "llm_key_never", f"{who} ({was})")
        return jsonify(ok=True, expires=KEY_NEVER, message=f"“{k['name']}” now never expires.")
    if was_never and body.get("from_never") is not True:        # an out-of-date page must not shorten it by accident
        return jsonify(error="This key never expires now. Reload the page to see its current state."), 409
    new = (now_ if was_never else max(k["expires"] or now_, now_)) + days * 86400
    if new > now_ + KEY_MAX_EXTEND_DAYS * 86400:
        left = int((k["expires"] - now_) // 86400)
        return jsonify(error=f"A key can be valid for at most {KEY_MAX_EXTEND_DAYS} days from today. This one already has "
                             f"{left} days left, so add at most {KEY_MAX_EXTEND_DAYS - left - 1} days."), 400
    ex("UPDATE api_keys SET expires=?, warned=NULL, expired_noted=NULL WHERE id=?", (new, kid))   # expiry cards fire again
    audit(g.user["username"], "llm_key_extend",
          f"{who}: {'expires in' if was_never else '+'}{' ' if was_never else ''}{days} d, now expires {local_time(new, '%d %b %Y %H:%M %Z')} ({was})")
    return jsonify(ok=True, expires=new,
                   message=f"“{k['name']}” now works until {local_time(new, '%d %b %Y, %H:%M %Z')}.")


@app.post("/api/llm/keys/<int:kid>/input-limit")
@login_required(admin=True)
def api_llm_key_input(kid):
    """Admins: {"max_input": n} sets how many input tokens one request with this key may have; null = the default."""
    body = request.get_json(force=True, silent=True)
    body = body if isinstance(body, dict) else {}
    val, top = body.get("max_input"), key_input_max()
    if val is not None:
        try:
            if isinstance(val, bool) or int(val) != val:
                raise ValueError
            val = int(val)
        except (TypeError, ValueError):
            return jsonify(error="Enter a whole number of tokens."), 400
        if not KEY_INPUT_MIN <= val <= top:
            return jsonify(error=f"Choose between {KEY_INPUT_MIN:,} and {top:,} tokens."), 400
        if val == KEY_INPUT_DEFAULT:
            val = None
    k = q("SELECT k.*, u.username FROM api_keys k JOIN users u ON u.id=k.user_id WHERE k.id=? AND k.revoked IS NULL", (kid,), one=True)
    if not k:
        return jsonify(error="Key not found, or it has been revoked"), 404
    old, new = k["max_input"] or KEY_INPUT_DEFAULT, val or KEY_INPUT_DEFAULT
    ex("UPDATE api_keys SET max_input=? WHERE id=?", (val, kid))
    if old != new or (k["max_input"] is None) != (val is None):
        audit(g.user["username"], "llm_key_input",
              f"{k['name']} ({k['prefix']}…) of {k['username']}: {old:,} → {new:,} input tokens per request{' (default)' if val is None else ''}")
    return jsonify(ok=True, max_input=new,
                   message=f"“{k['name']}” can now send up to {new:,} input tokens per request.")


@app.post("/api/llm/keys/<int:kid>/concurrency")
@login_required(admin=True)
def api_llm_key_concurrency(kid):
    """Admins: {"max_concurrent": n} sets how many requests of this key run at once; null = the default."""
    body = request.get_json(force=True, silent=True)
    body = body if isinstance(body, dict) else {}
    val, top = body.get("max_concurrent"), key_conc_max()
    if val is not None:
        try:
            if isinstance(val, bool) or int(val) != val:
                raise ValueError
            val = int(val)
        except (TypeError, ValueError):
            return jsonify(error="Enter a whole number of requests."), 400
        if not KEY_CONC_MIN <= val <= top:
            return jsonify(error=f"Choose between {KEY_CONC_MIN} and {top} requests at once."), 400
        if val == KEY_CONC_DEFAULT:
            val = None
    k = q("SELECT k.*, u.username FROM api_keys k JOIN users u ON u.id=k.user_id WHERE k.id=? AND k.revoked IS NULL", (kid,), one=True)
    if not k:
        return jsonify(error="Key not found, or it has been revoked"), 404
    old, new = k["max_concurrent"] or KEY_CONC_DEFAULT, val or KEY_CONC_DEFAULT
    ex("UPDATE api_keys SET max_concurrent=? WHERE id=?", (val, kid))
    KEY_CONC_SET[kid] = new                # requests already waiting use it from their next check (within 0.5 s)
    if old != new:
        audit(g.user["username"], "llm_key_concurrency",
              f"{k['name']} ({k['prefix']}…) of {k['username']}: {old} → {new} requests at once{' (default)' if val is None else ''}")
    return jsonify(ok=True, max_concurrent=new,
                   message=f"“{k['name']}” can now run {new} request{'s' if new != 1 else ''} at once. More wait in its queue.")


@app.post("/api/llm/keys/<int:kid>/revoke")
@login_required(perm="llm")
def api_llm_key_revoke(kid):
    k = q("SELECT k.*, u.username FROM api_keys k JOIN users u ON u.id=k.user_id WHERE k.id=?", (kid,), one=True)
    if not k or (k["user_id"] != g.user["id"] and g.user["role"] != "admin"):
        return jsonify(error="Key not found"), 404
    ex("UPDATE api_keys SET revoked=? WHERE id=?", (time.time(), kid))
    audit(g.user["username"], "llm_key_revoke", f"{k['name']} ({k['prefix']}…) of {k['username']}")
    return jsonify(ok=True, message=f"Key “{k['name']}” revoked. Programs using it now get an error.")


@app.get("/api/llm/usage")
@login_required(perm="llm")
def api_llm_usage():
    hours = max(0, min(int(request.args.get("hours", 24)), 24 * 3650))     # 0 = all time
    now = time.time()
    who_where, who_args = "", []
    who = request.args.get("user", "")
    if g.user["role"] != "admin":
        who_where, who_args = " AND u.user_id = ?", [g.user["id"]]
    elif who:
        who_where, who_args = " AND us.username = ?", [who]
    if hours == 0:                              # all time: from the first recorded hour
        first = q(f"SELECT MIN(u.hour) AS f FROM llm_usage_hourly u JOIN users us ON us.id=u.user_id WHERE 1=1{who_where}",
                  who_args, one=True)["f"]
        since = min(first or now - 86400, now - 86400)
        span_h = (now - since) / 3600
    else:
        since, span_h = now - hours * 3600, hours
    bucket = 3600 if span_h <= 48 else 6 * 3600 if span_h <= 24 * 14 else 86400
    off = time.localtime(now).tm_gmtoff       # align buckets to local hours / days
    if hours and hours * 3600 <= LLM_DETAIL_SECS:
        # within the detail window: exact, from the individual requests
        where, args = "u.ts >= ?" + who_where, [since] + who_args
        sums = """COUNT(*) AS requests, COALESCE(SUM(u.prompt_tokens),0) AS input, COALESCE(SUM(u.cached_tokens),0) AS cached,
                  COALESCE(SUM(u.completion_tokens),0) AS output, COALESCE(SUM(u.status >= 400),0) AS errors,
                  COALESCE(SUM(u.reasoning_tokens),0) AS reasoning"""
        frm = "FROM llm_usage u JOIN users us ON us.id=u.user_id LEFT JOIN api_keys k ON k.id=u.key_id"
        tcol, last, avg = "u.ts", "MAX(u.ts)", "AVG(CASE WHEN u.status < 400 THEN u.ms END)"
    else:
        # longer periods and all time: hourly totals (kept forever); an hour counts if it overlaps the period
        where, args = "u.hour > ?" + who_where, [since - 3600] + who_args
        sums = """COALESCE(SUM(u.requests),0) AS requests, COALESCE(SUM(u.input),0) AS input, COALESCE(SUM(u.cached),0) AS cached,
                  COALESCE(SUM(u.output),0) AS output, COALESCE(SUM(u.errors),0) AS errors,
                  COALESCE(SUM(u.reasoning),0) AS reasoning"""
        frm = "FROM llm_usage_hourly u JOIN users us ON us.id=u.user_id LEFT JOIN api_keys k ON k.id=u.key_id"
        tcol, last, avg = "u.hour", "MAX(u.last)", "CAST(SUM(u.ok_ms) AS REAL) / NULLIF(SUM(u.ok), 0)"
    totals = q(f"SELECT {sums}, {avg} AS avg_ms {frm} WHERE {where}", args, one=True)
    series = q(f"""SELECT CAST(({tcol} + {off}) / {bucket} AS INT) * {bucket} - {off} AS t, {sums} {frm} WHERE {where}
                   GROUP BY t ORDER BY t""", args)
    by_user = q(f"""SELECT us.username, {sums}, {last} AS last {frm} WHERE {where} GROUP BY us.username
                    ORDER BY input + output DESC""", args) if g.user["role"] == "admin" else []
    by_key = q(f"""SELECT u.key_id, us.username, COALESCE(k.name, '(deleted)') AS key_name, k.prefix, k.revoked, {sums}, {last} AS last
                   {frm} WHERE {where} GROUP BY u.key_id ORDER BY input + output DESC""", args)
    # latest requests: individual rows, kept LLM_DETAIL_SECS
    rwhere, rargs = "u.ts >= ?" + who_where, [since] + who_args
    rkey = request.args.get("key", "")
    if rkey.isdigit():                          # one key's requests (from a row in the key table)
        rwhere += " AND u.key_id = ?"; rargs.append(int(rkey))
    if request.args.get("failed") == "1":
        rwhere += " AND u.status >= 400"
    rfrm = "FROM llm_usage u JOIN users us ON us.id=u.user_id LEFT JOIN api_keys k ON k.id=u.key_id"
    per = 25                                    # paged, 25 at a time
    rpage = max(0, int(request.args.get("rpage", 0) or 0))
    recent_total = q(f"SELECT COUNT(*) AS n {rfrm} WHERE {rwhere}", rargs, one=True)["n"]
    recent = q(f"""SELECT u.ts, us.username, COALESCE(k.name, '(deleted)') AS key_name, u.model, u.endpoint, u.prompt_tokens,
                   u.cached_tokens, u.completion_tokens, u.reasoning_tokens, u.status, u.ms, u.stream, u.node, u.queued_ms {rfrm} WHERE {rwhere}
                   ORDER BY u.ts DESC LIMIT ? OFFSET ?""", rargs + [per, rpage * per])
    return jsonify(hours=hours, since=since, now=now, bucket=bucket, totals=totals, series=series,
                   by_user=by_user, by_key=by_key, recent=recent, recent_page=rpage, recent_per=per,
                   recent_total=recent_total, detail_secs=LLM_DETAIL_SECS,
                   node_labels={n["id"]: n["label"] for n in NODES})


# ---------------------------------------------------------------- notifications (Google Chat)
def notify_cfg():
    try:
        return json.loads(NOTIFY_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _gchat_post(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json; charset=UTF-8"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def gchat_card(title, rows, button=None, note=None):
    """A Google Chat card: a header, a two-column table of (label, value) rows, an optional note and link button."""
    h = lambda x: str(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    widgets = [{"columns": {"columnItems": [
        {"horizontalSizeStyle": "FILL_AVAILABLE_SPACE", "horizontalAlignment": "START", "verticalAlignment": "CENTER",
         "widgets": [{"textParagraph": {"text": f'<font color="#5F6573">{h(k)}</font>'}}]},
        {"horizontalSizeStyle": "FILL_AVAILABLE_SPACE", "horizontalAlignment": "START", "verticalAlignment": "CENTER",
         "widgets": [{"textParagraph": {"text": f"<b>{h(v)}</b>".replace("\n", "<br>")}}]}]}} for k, v in rows]
    sections = [{"widgets": widgets}]
    if note:
        sections.append({"widgets": [{"textParagraph": {"text": h(note).replace("\n", "<br>")}}]})
    if button:
        sections.append({"widgets": [{"buttonList": {"buttons": [{"text": button[0], "onClick": {"openLink": {"url": button[1]}}}]}}]})
    return {"header": {"title": title, "subtitle": "GPU Hub alert"}, "sections": sections}


def gchat(text, card=None):
    """Post to the configured Google Chat space: the card if given (plain text if Chat rejects it). Raises on failure."""
    url = notify_cfg().get("gchat_webhook")
    if not url:
        raise RuntimeError("No Google Chat webhook configured (data/notify.json)")
    if card:
        try:
            _gchat_post(url, {"cardsV2": [{"cardId": "gpuhub-alert", "card": card}]})
            return "card"
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
    _gchat_post(url, {"text": text})
    return "text"


def public_url(path=""):
    return notify_cfg().get("public_url", "").rstrip("/") + path


def human_dur(secs):
    secs = int(secs)
    if secs < 60:
        return f"{secs} s"
    d, h, m = secs // 86400, secs % 86400 // 3600, secs % 3600 // 60
    if d:
        return f"{d} day{'s' if d > 1 else ''}" + (f" {h} h" if h else "")
    return (f"{h} h {m} min" if m else f"{h} h") if h else f"{m} min"


# ---------------------------------------------------------------- Jupyter sessions (on any server)
SESSINFO = {}          # sid -> live info (kernels, ram, gpu) refreshed by the session loop
SESS_PIDS = {}         # (node, host pid) -> (sid, notebook path) for kernels, used to label GPU processes
_sess_lock = threading.Lock()
_env_cache = {}


def env_ready(env, node=None):
    node = node or LOCAL
    path = f"{node_path(node, 'runtime', str(RUNTIME))}/{env}/venv/bin/jupyter-lab"
    if node == LOCAL:
        return os.path.exists(path)
    hit = _env_cache.get((node, env))
    if hit and time.time() - hit[1] < 120:
        return hit[0]
    try:
        ok = ssh_run(NODE_BY_ID[node], f"test -x {shlex.quote(path)}", timeout=15).returncode == 0
    except Exception:
        ok = False
    _env_cache[(node, env)] = (ok, time.time())
    return ok


def can_start_on(user, node):
    """Admins: any server. Others: needs the notebooks permission and the server in their list."""
    if node not in NODE_BY_ID or not NODE_BY_ID[node].get("workspaces"):
        return False
    if user["role"] == "admin":
        return True
    return "notebooks" in user.get("can", []) and node in user.get("servers", [])


def session_holder(username):
    return f"jupyter:{username}", f"{username} (Jupyter)"


CLAUDE_NOTES = """# This session (GPU Hub)
- You are in a Jupyter session's container. Only /work (the user's files, kept) and /tmp (temporary) are writable; there is no sudo or apt.
- Notebooks use the Python environment in /work/.venvs/__ENV__. Install packages with: /work/.venvs/__ENV__/bin/python -m pip install <package>
- The GPU is shared with other people. Check nvidia-smi before using a lot of memory, and don't leave processes holding it.
- An open notebook doesn't show your edits by itself: ask the user to choose File > Reload Notebook from Disk.
"""


def claude_dir(node, sid=None):
    """Claude Code's settings and login for one session: a private folder outside the workspace, mounted only into that
    session's container. It survives a pause and is deleted with the session."""
    base = f"{os.path.dirname(node_path(node, 'workspaces', str(WORKSPACES)))}/claude-sessions/{INSTANCE_LABEL}"
    return base if sid is None else f"{base}/s{int(sid)}"


def claude_dir_make(node, sid, env_id):
    d = shlex.quote(claude_dir(node, sid))
    cmd = f"umask 077; mkdir -p {d} && chmod 700 {d} && {{ [ -e {d}/CLAUDE.md ] || cat > {d}/CLAUDE.md; }}"
    notes = CLAUDE_NOTES.replace("__ENV__", env_id)
    r = (subprocess.run(["bash", "-c", cmd], input=notes, capture_output=True, text=True, timeout=20) if node == LOCAL
         else ssh_run(NODE_BY_ID[node], cmd, stdin=notes, timeout=20))
    if r.returncode != 0:
        raise RuntimeError(f"Couldn't create the session's private folder: {r.stderr.strip()[-200:]}")


def claude_dir_remove(node, sid):
    """Delete a session's Claude Code login and history. Anything missed is caught by cleanup_claude_dirs()."""
    cmd = f"rm -rf -- {shlex.quote(claude_dir(node, sid))}"
    try:
        (subprocess.run(["bash", "-c", cmd], timeout=30) if node == LOCAL else ssh_run(NODE_BY_ID[node], cmd, timeout=30))
    except Exception as e:
        print("claude login cleanup:", e, file=sys.stderr)


def cleanup_claude_dirs(active):
    for n in [x for x in NODES if x.get("workspaces")]:
        cmd = f"ls -1 {shlex.quote(claude_dir(n['id']))} 2>/dev/null; true"
        try:
            r = (subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=20) if n["id"] == LOCAL
                 else ssh_run(n, cmd, timeout=20))
        except Exception:
            continue
        for d in r.stdout.split():
            if re.fullmatch(r"s\d+", d) and int(d[1:]) not in active:
                claude_dir_remove(n["id"], int(d[1:]))


def launch_session(s):
    """Start the container for session row `s` (status must be 'starting') on its server."""
    sid, username, env, node = s["id"], s["username"], SESSION_ENVS[s["env"]], s["node"] or LOCAL
    ws = f"{node_path(node, 'workspaces', str(WORKSPACES))}/{username}"
    rt = f"{node_path(node, 'runtime', str(RUNTIME))}/{s['env']}"
    if node == LOCAL:
        os.makedirs(ws, exist_ok=True)
    else:
        ssh_run(NODE_BY_ID[node], f"mkdir -p {shlex.quote(ws)}", timeout=20)
    claude_dir_make(node, sid, s["env"])
    token = secrets.token_hex(24)
    name = session_container(sid)
    script = r'''set -e
V=/work/.venvs/__ENV__
if [ ! -x "$V/bin/python" ]; then python3 -m venv --system-site-packages --without-pip "$V"; fi
SP=$("$V/bin/python" -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")
echo /opt/gpuhub/kernel-site > "$SP/zz-gpuhub-kernel.pth"
K=/work/.local/share/jupyter/kernels/python3; mkdir -p "$K"
printf '{"argv": ["%s/bin/python", "-m", "ipykernel_launcher", "-f", "{connection_file}"], "display_name": "Python 3 (__LABEL__)", "language": "python"}' "$V" > "$K/kernel.json"
mkdir -p /tmp/jupyter-runtime
export PATH="$PATH:/opt/gpuhub/bin"
exec /opt/gpuhub/venv/bin/jupyter-lab --ip=0.0.0.0 --port=8888 --no-browser \
  --ServerApp.base_url=__BASE__/s/__SID__/ --ServerApp.root_dir=/work --ServerApp.allow_remote_access=True \
  --ServerApp.disable_check_xsrf=True --ServerApp.trust_xheaders=True --ServerApp.terminado_settings='{"shell_command": ["/bin/bash"]}'
'''.replace("__ENV__", s["env"]).replace("__LABEL__", env["label"]).replace("__SID__", str(sid)).replace("__BASE__", BASE_PATH)
    args = ["run", "-d", "--name", name, "--label", f"gpuhub.session={sid}", "--label", f"gpuhub.user={username}",
            "--label", f"gpuhub.instance={INSTANCE_LABEL}",
            "--gpus", "device=0", "--memory", SESSION_RAM, "--memory-swap", SESSION_RAM, "--shm-size", "8g",
            "--read-only", "--tmpfs", "/tmp:rw,exec,size=4g,mode=1777",
            "--user", node_uid(node), "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "-e", "HOME=/work", "-e", "JUPYTER_TOKEN", "-e", "JUPYTER_RUNTIME_DIR=/tmp/jupyter-runtime",
            "-e", "JUPYTER_PREFER_ENV_PATH=0",   # the user's PyTorch kernel (in /work) wins over the server venv's kernel
            "-e", "PYTHONUNBUFFERED=1", "-e", "PIP_DISABLE_PIP_VERSION_CHECK=1",
            "-v", f"{ws}:/work", "-v", f"{rt}:/opt/gpuhub:ro", "-w", "/work",
            "-v", f"{claude_dir(node, sid)}:/claude", "-e", "CLAUDE_CONFIG_DIR=/claude", "-e", "DISABLE_AUTOUPDATER=1",
            "-p", "127.0.0.1::8888", "--entrypoint", "bash", env["image"], "-c", script]
    r = docker_on(node, *args, timeout=120, env={"JUPYTER_TOKEN": token})   # token via env/stdin, never argv
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[-400:] or "docker run failed")
    cid = r.stdout.strip().splitlines()[-1]
    port = int(docker_on(node, "port", name, "8888").stdout.strip().splitlines()[0].rsplit(":", 1)[1])
    ex("UPDATE sessions SET container=?, container_id=?, port=?, token=? WHERE id=?", (name, cid, port, token, sid))


def session_port(s):
    """Port on this machine that reaches the session's JupyterLab (an SSH tunnel for other servers)."""
    node = s["node"] or LOCAL
    return s["port"] if node == LOCAL else ensure_tunnel(node, s["port"])


def jupyter_api(s, path, method="GET", timeout=5):
    req = urllib.request.Request(f"http://127.0.0.1:{session_port(s)}{BASE_PATH}/s/{s['id']}/api/{path}", method=method,
                                 headers={"Authorization": f"token {s['token']}"},
                                 data=b"" if method == "POST" else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return json.loads(body) if body else {}


def container_state(name, node):
    r = docker_on(node, "inspect", "-f", "{{.State.Running}}|{{.State.OOMKilled}}|{{.State.ExitCode}}", name, timeout=20)
    if r.returncode != 0:
        return None
    running, oom, code = r.stdout.strip().split("|")
    return dict(running=running == "true", oom=oom == "true", code=int(code))


def cgroup_mem_mib(cid, node):
    paths = (f"/sys/fs/cgroup/system.slice/docker-{cid}.scope/memory.current", f"/sys/fs/cgroup/docker/{cid}/memory.current")
    if node != LOCAL:
        r = ssh_run(NODE_BY_ID[node], f"cat {paths[0]} 2>/dev/null || cat {paths[1]}", timeout=15)
        try:
            return int(r.stdout.strip()) // 2**20
        except ValueError:
            return None
    for p in paths:
        try:
            return int(open(p).read()) // 2**20
        except (OSError, ValueError):
            continue
    return None


PAUSE_REASONS = ("time_up", "stopped_by_owner", "stopped_by_admin")


def end_session(s, reason, by="system", note=None):
    """End a session. Time-up and Stop pause it: the container is stopped but kept, so its owner can resume it
    (same address, files and open notebooks) for SESSION_KEEP_SECS. Crashes and failures remove it."""
    node = s.get("node") or LOCAL
    pause = reason in PAUSE_REASONS and bool(s.get("container"))
    ex("UPDATE sessions SET status=?, stopped=?, reason=?, stopped_by=?, note=COALESCE(?, note), resume=0 WHERE id=?",
       ("paused" if pause else "stopped" if reason != "failed" else "failed", time.time(), reason, by, note, s["id"]))
    with _sess_lock:
        SESSINFO.pop(s["id"], None)
    audit(by, "session_stopped", f"session {s['id']} of {s['username']} on {NODE_BY_ID[node]['label']} [{node}]: {reason}")
    if s.get("port") and node != LOCAL:
        close_tunnel(node, s["port"])
    if s.get("container"):
        def rm():
            docker_on(node, "stop", "-t", "10", s["container"], timeout=60)
            if not pause:
                docker_on(node, "rm", "-f", s["container"], timeout=60)
                claude_dir_remove(node, s["id"])
        threading.Thread(target=rm, daemon=True).start()


def discard_session(s, reason, by):
    """Delete a paused session's container (files in the workspace stay)."""
    node = s.get("node") or LOCAL
    ex("UPDATE sessions SET status='stopped', reason=?, stopped_by=? WHERE id=?", (reason, by, s["id"]))
    audit(by, "session_discarded", f"session {s['id']} of {s['username']}: {reason}")
    if s.get("container"):
        def rm():
            docker_on(node, "rm", "-f", s["container"], timeout=60)
            claude_dir_remove(node, s["id"])
        threading.Thread(target=rm, daemon=True).start()


def resume_container(s):
    """Start a paused session's container again; rebuild it (same id, address and workspace) if it's gone."""
    node = s["node"] or LOCAL
    st = container_state(s["container"], node) if s.get("container") else None
    if st is None:
        return launch_session(s)
    m = docker_on(node, "inspect", "-f", "{{range .Mounts}}{{.Destination}} {{end}}", s["container"], timeout=20)
    if m.returncode == 0 and "/claude" not in m.stdout.split():     # made before Claude Code was added: rebuild it.
        docker_on(node, "rm", "-f", s["container"], timeout=60)    # nothing is lost, everything the user keeps is in /work
        return launch_session(s)
    r = docker_on(node, "start", s["container"], timeout=120)
    if r.returncode != 0:
        docker_on(node, "rm", "-f", s["container"], timeout=60)
        return launch_session(s)
    port = int(docker_on(node, "port", s["container"], "8888").stdout.strip().splitlines()[0].rsplit(":", 1)[1])
    ex("UPDATE sessions SET port=? WHERE id=?", (port, s["id"]))


def gather_session(s, procs_by_cid):
    """Kernels (state, notebook, GPU memory) and RAM for one running session."""
    node = s["node"] or LOCAL
    kernels = jupyter_api(s, "kernels")
    paths = {}
    try:
        for x in jupyter_api(s, "sessions"):
            paths[x["kernel"]["id"]] = x.get("path") or x.get("name")
    except Exception:
        pass
    gpu_by_kid, util_by_kid, pid_map, sess_gpu = {}, {}, {}, 0
    for p in procs_by_cid.get(s["container_id"], []):
        sess_gpu += p["mem"]
        m = re.search(r"kernel-([0-9a-f-]{36})\.json", p["cmd"])
        if m:
            kid = m.group(1)
            gpu_by_kid[kid] = gpu_by_kid.get(kid, 0) + p["mem"]
            util_by_kid[kid] = max(util_by_kid.get(kid, 0), p.get("util") or 0)
            pid_map[(node, p["pid"])] = (s["id"], paths.get(kid))
    now = time.time()
    out, busy, last = [], False, None
    for k in kernels:
        la = parse_ts(k.get("last_activity"))
        state = k.get("execution_state")
        busy |= state == "busy" or (util_by_kid.get(k["id"]) or 0) > 0
        last = max(filter(None, [last, la]), default=None)
        out.append(dict(id=k["id"], name=k.get("name"), path=paths.get(k["id"]), state=state,
                        last_activity=la, connections=k.get("connections", 0),
                        gpu_mib=gpu_by_kid.get(k["id"], 0), util=util_by_kid.get(k["id"], 0)))
    last_active = now if busy else max(filter(None, [s["last_active"], last, s["started"]]), default=now)
    if last_active != s["last_active"]:
        ex("UPDATE sessions SET last_active=? WHERE id=?", (last_active, s["id"]))
    info = dict(kernels=out, ram_mib=cgroup_mem_mib(s["container_id"], node), gpu_mib=sess_gpu,
                busy=busy, idle_secs=0 if busy else now - last_active, updated=now)
    with _sess_lock:
        SESSINFO[s["id"]] = info
        SESS_PIDS.update(pid_map)


def effective_free_gpu(node=None):
    """Free GPU memory on a server minus what its running sessions asked for but haven't allocated yet."""
    node = node or LOCAL
    free = gpu_free_mib(node=node)
    if free is None:
        return None
    reserved = 0
    for s in q("SELECT id, gpu_mib FROM sessions WHERE status IN ('starting','running') AND node=?", (node,)):
        used = SESSINFO.get(s["id"], {}).get("gpu_mib", 0)
        reserved += max(0, s["gpu_mib"] - used)
    return free - reserved


def session_tick():
    now = time.time()
    for s in q("""SELECT s.*, u.username FROM sessions s JOIN users u ON u.id=s.user_id
                  WHERE s.status='paused' AND s.stopped < ?""", (now - SESSION_KEEP_SECS,)):
        discard_session(s, "expired", "system")
    rows = q("""SELECT s.*, u.username FROM sessions s JOIN users u ON u.id=s.user_id
                WHERE s.status IN ('queued','starting','running') ORDER BY s.created""")
    with _state_lock:
        procs = [p for ns in NODE_STATE.values() for p in ns.get("procs", [])]
    procs_by_cid = {}
    for p in procs:
        c = p.get("container")
        if c and c.get("full_id"):
            procs_by_cid.setdefault(c["full_id"], []).append(p)
    with _sess_lock:
        SESS_PIDS.clear()
    for s in rows:
        node = s["node"] or LOCAL
        if s["status"] in ("starting", "running"):
            try:
                st = container_state(s["container"], node) if s["container"] else None
            except Exception:
                continue          # the server is unreachable right now; try again next tick
            if st is None or not st["running"]:
                if s["status"] == "starting" and st is None and now - s["started"] < 30:
                    continue
                reason = "ran_out_of_ram" if st and st["oom"] else "exited"
                logs = docker_on(node, "logs", "--tail", "15", s["container"], timeout=20).stderr[-600:] if s["container"] else ""
                end_session(s, reason, note=logs or None)
                continue
            if s["status"] == "starting":
                try:
                    jupyter_api(s, "status", timeout=3)
                    ex("UPDATE sessions SET status='running', started=?, ends=?, last_active=? WHERE id=?",
                       (now, now + s["duration"], now, s["id"]))
                    audit(s["username"], "session_running", f"session {s['id']} on {NODE_BY_ID[node]['label']} [{node}]")
                    notify_session_started(dict(s, started=now, ends=now + s["duration"]))
                except Exception:
                    if now - s["started"] > 600:
                        logs = docker_on(node, "logs", "--tail", "15", s["container"], timeout=20).stderr[-600:]
                        end_session(s, "failed", note=f"JupyterLab didn't start within 10 minutes. {logs}")
                continue
            if s["ends"] and now >= s["ends"]:
                end_session(s, "time_up")
                continue
            try:
                gather_session(s, procs_by_cid)
            except Exception as e:
                with _sess_lock:
                    SESSINFO.setdefault(s["id"], {})["error"] = str(e)[:200]
    # per server: start the oldest queued session that fits (one per tick so memory readings can catch up)
    for n in NODES:
        queued = [s for s in rows if s["status"] == "queued" and (s["node"] or LOCAL) == n["id"]]
        if not queued:
            continue
        s = queued[0]
        free = effective_free_gpu(n["id"])
        with _state_lock:
            sysinfo = NODE_STATE[n["id"]].get("sys") or {}
        ram_free = (sysinfo.get("ram_total", 0) - sysinfo.get("ram_used", 0)) if sysinfo else None
        if free is not None and free >= s["gpu_mib"] and (ram_free is None or ram_free >= SESSION_MIN_FREE_RAM_MIB):
            ex("UPDATE sessions SET status='starting', started=? WHERE id=?", (now, s["id"]))
            try:
                if s.get("resume"):
                    resume_container(s)
                    ex("UPDATE sessions SET resume=0 WHERE id=?", (s["id"],))
                    audit(s["username"], "session_resumed", f"session {s['id']} on {n['label']} [{n['id']}]")
                else:
                    launch_session(s)
                    audit(s["username"], "session_starting", f"session {s['id']} on {n['label']} [{n['id']}]")
            except Exception as e:
                end_session(dict(s, container=session_container(s["id"])), "failed", note=str(e)[:500])


def local_time(ts, fmt="%a %d %b, %H:%M %Z"):
    """Times in messages are shown in the team's zone (the server runs on UTC)."""
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo(os.environ.get("GPUHUB_TZ", "Asia/Kolkata"))
    except Exception:
        tz = None
    return datetime.fromtimestamp(ts, tz).strftime(fmt)


def _tok(n):
    n = n or 0
    return f"{n / 1e9:.2f} B" if n >= 1e9 else f"{n / 1e6:.2f} M" if n >= 1e6 else f"{n / 1e3:.1f} K" if n >= 1e3 else str(int(n))


def _usd(x):
    return f"${x:,.2f}" if x >= 0.995 or x == 0 else f"${x:.3f}" if x >= 0.0095 else "under $0.01"


REPORT_SUMS = """SELECT COALESCE(SUM(requests),0) req, COALESCE(SUM(errors),0) err, COALESCE(SUM(input),0) inp,
                COALESCE(SUM(cached),0) cac, COALESCE(SUM(output),0) out, COALESCE(SUM(reasoning),0) rsn,
                COALESCE(SUM(ref_cost),0) cost FROM llm_usage_hourly"""


def _sums(start, end):
    """LLM API totals for [start, end), from the hourly totals (hour = start of a UTC hour)."""
    return q(REPORT_SUMS + " WHERE hour >= ? AND hour < ?", (start, end), one=True)


def _mid_cost(r):
    M = COST_MID
    return ((r["inp"] - r["cac"]) * M["input"] + r["cac"] * M["cached"] + r["out"] * M["output"]) / 1e6


def _saved(r):
    return f"{_usd(r['cost'])} Haiku-class, {_usd(_mid_cost(r))} mid-size"


REPORT_NOTE = (f"Saved = what the same tokens would have cost on a paid API. Haiku-class = {COST_REF['name']} / "
               f"{COST_REF['same_as']} prices; mid-size = {COST_MID['name']} prices.")


def _report(title, rows, note):
    text = f"*GPU Hub: {title}*\n" + "\n".join(f"{k}: {v}" for k, v in rows) + "\n" + note
    card = gchat_card(title, rows, ("Open LLM API usage", public_url("/#/llm/usage")), note)
    card["header"]["subtitle"] = "GPU Hub report"
    return text, card


def daily_report(start, end, week_start):
    """Google Chat card: cost saved in [start, end), the week so far (from week_start) and all time."""
    d, wk, a = _sums(start, end), _sums(week_start, end), _sums(0, end)
    span = (local_time(end - 3600, "%a %d %b") if end - start <= 86400
            else f"{local_time(start, '%a %d %b %H:%M')} to {local_time(end, '%a %d %b %H:%M')}")
    rows = [("Day", span),
            ("Requests", f"{d['req']:,}" + (f" ({d['err']:,} failed)" if d["err"] else "")),
            ("Input tokens", _tok(d["inp"])),
            ("Generated tokens", _tok(d["out"])),
            ("Saved vs Haiku-class model", _usd(d["cost"])),
            ("Saved vs mid-size model", _usd(_mid_cost(d))),
            ("This week so far", _saved(wk)),
            ("Overall saved", _saved(a))]
    note = REPORT_NOTE + f" The day runs {local_time(start, '%H:%M')} to {local_time(end, '%H:%M %Z')}."
    return _report("Daily LLM API cost saved", rows, note)


def weekly_report(start, end):
    """Google Chat card: the week [start, end) - totals, cost saved each day, the top users, and all time."""
    w, a = _sums(start, end), _sums(0, end)
    days = []
    for k in range(int(round((end - start) / 86400))):
        d0 = start + k * 86400
        r = _sums(d0, d0 + 86400)
        days.append(f"{local_time(d0 + 86400 - 3600, '%a %d %b')}: {_usd(r['cost'])} ({r['req']:,} requests)")
    top = q("""SELECT us.username, SUM(h.ref_cost) cost FROM llm_usage_hourly h JOIN users us ON us.id=h.user_id
               WHERE h.hour >= ? AND h.hour < ? GROUP BY h.user_id HAVING cost > 0 ORDER BY cost DESC LIMIT 3""", (start, end))
    rows = [("Week", f"{local_time(start, '%a %d %b')} to {local_time(end, '%a %d %b %Y')}"),
            ("Requests", f"{w['req']:,}" + (f" ({w['err']:,} failed)" if w["err"] else "")),
            ("Input tokens", _tok(w["inp"])),
            ("Generated tokens", _tok(w["out"])),
            ("Saved vs Haiku-class model", _usd(w["cost"])),
            ("Saved vs mid-size model", _usd(_mid_cost(w))),
            ("Saved each day (Haiku-class)", "\n".join(days)),
            ("Top users by saving", "\n".join(f"{t['username']}: {_usd(t['cost'])}" for t in top) or "No usage"),
            ("Overall saved", _saved(a))]
    note = REPORT_NOTE + f" Each day runs {local_time(end, '%H:%M')} to {local_time(end, '%H:%M %Z')}."
    return _report("Weekly LLM API report", rows, note)


def report_due(now_ts, cfg):
    """The latest end-of-day report slot at or before now_ts -> (kind, start, end, week_start), or None.
    Slots: Monday to Friday at the report time (local); Friday's is the weekly report, the others daily. A daily report
    covers the time since the previous weekday's slot (Monday's includes the weekend)."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(os.environ.get("GPUHUB_TZ", "Asia/Kolkata"))
    wr = cfg.get("weekly_report", {})
    hh, mm = int(wr.get("hour", 18)), int(wr.get("minute", 30))
    friday = int(wr.get("weekday", 4))                                    # 0 = Monday
    def slot(day):
        return datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
    now_ = datetime.fromtimestamp(now_ts, tz)
    s = slot(now_)
    while s > now_ or s.weekday() > 4:
        s = slot(s - timedelta(days=1))
    prev = slot(s - timedelta(days=1))
    while prev.weekday() > 4:
        prev = slot(prev - timedelta(days=1))
    wk = slot(s - timedelta(days=(s.weekday() - friday) % 7 or 7))     # the last weekly report's slot
    kind = "weekly" if s.weekday() == friday else "daily"
    start = s.timestamp() - 7 * 86400 if kind == "weekly" else prev.timestamp()
    return kind, start, s.timestamp(), wk.timestamp()


def reports_tick(now_ts=None):
    """End of day: post the daily cost-saved card (Monday to Thursday) or the weekly report (Friday) to Google Chat,
    once per slot. A slot missed while GPU Hub was down is sent late, up to 12 hours after."""
    cfg = notify_cfg()
    if not cfg.get("gchat_webhook"):
        return
    now_ts = now_ts or time.time()
    kind, start, end, week_start = report_due(now_ts, cfg)
    if kind == "weekly" and cfg.get("weekly_report", {}).get("enabled") is False:
        return
    if kind == "daily" and cfg.get("daily_report", {}).get("enabled") is False:
        return
    if now_ts - end > 12 * 3600:
        return
    sent, failed = f"{kind}_report_sent", f"{kind}_report_failed"
    if q("SELECT 1 FROM audit WHERE action=? AND detail LIKE ?", (sent, f"%[{int(end)}]"), one=True):
        return
    if q("SELECT 1 FROM audit WHERE action=? AND ts > ?", (failed, now_ts - 1800), one=True):
        return                                                                 # retry every 30 min, not every pass
    text, card = weekly_report(start, end) if kind == "weekly" else daily_report(start, end, week_start)
    try:
        gchat(text, card)
        what = "week" if kind == "weekly" else "day"
        audit("system", sent, f"{what} to {local_time(end, '%d %b %H:%M')} [{int(end)}]")
    except Exception as e:
        audit("system", failed, str(e)[:200])


# ---------------------------------------------------------------- Mac health alerts (Google Chat)
# Every HEALTH_SECS: each Mac must answer the sampler, and each LLM model on a Mac that is supposed to be
# running must be up, answer /health and (every HEALTH_GEN_SECS, or right after a failure) generate a few tokens.
# HEALTH_FAILS failed checks in a row -> one "down" card; one "back up" card when it recovers. Models on a Mac
# that is down are listed in that Mac's card instead of getting cards of their own. "Supposed to be running"
# is set by a start (or when a model is first seen ready) and cleared by a stop, so planned stops don't alert.
# State is kept in data/health.json so a restart neither forgets an outage nor alerts twice.
HEALTH_FILE = DATA / "health.json"
HEALTH_SECS, HEALTH_FAILS, HEALTH_GEN_SECS = 30, 2, 150
HEALTH_NODE_STALE = 90           # the sampler polls every few seconds; no answer for this long = unreachable
HEALTH_START_GRACE = 900         # a model may load for this long after a start before "not answering" counts
_health_lock = threading.Lock()


def _health_load():
    try:
        h = json.loads(HEALTH_FILE.read_text())
    except (OSError, ValueError):
        h = {}
    h.setdefault("want", {})          # backend id -> time it was started / first seen ready
    h.setdefault("items", {})         # "node:<id>" / "llm:<id>" -> {fails, first_fail, reason, down, alerted}
    h.setdefault("gen", {})           # backend id -> last successful test generation
    return h


def _health_save(h):
    tmp = HEALTH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(h, indent=1))
    tmp.replace(HEALTH_FILE)


def health_want(bid, on):
    """Called by llm_start / llm_stop: should this model be running (and alerted on if it isn't)?"""
    with _health_lock:
        h = _health_load()
        if on:
            h["want"][bid] = time.time()
        else:
            h["want"].pop(bid, None)
            h["items"].pop(f"llm:{bid}", None)           # a planned stop ends any outage without a card
        _health_save(h)


def mac_nodes():
    return [n for n in NODES if n.get("kind") == "mac"]


def _health_node(n, now):
    """None if the Mac answers the sampler, else why not. 'skip' right after a portal start."""
    with _state_lock:
        ts, err = NODE_STATE[n["id"]]["ts"], NODE_STATE[n["id"]]["error"]
    if not ts and not err:
        return "skip"                                            # first poll not back yet
    if ts and now - ts < HEALTH_NODE_STALE:
        return None
    return "GPU Hub can't reach it over SSH" + (f": {str(err).strip()[:160]}" if err else ".")


def _health_generate(b):
    """A real request with the internal key: a few output tokens. Raises with a short reason."""
    body = {"model": b["model"], "messages": [{"role": "user", "content": "Reply with the word OK."}],
            "max_tokens": 5, "temperature": 0, "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(llm_upstream(b) + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {llm_file()['key']}", "Content-Type": "application/json"})
    try:
        d = json.loads(urllib.request.urlopen(req, timeout=90).read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"a test request got error {e.code}")
    except Exception as e:
        why = getattr(e, "reason", e)
        raise RuntimeError("a test request got no answer within 90 s" if isinstance(why, (TimeoutError, socket.timeout))
                           else "a test request couldn't connect to it")
    if not (isinstance(d, dict) and d.get("choices")):
        raise RuntimeError("a test request got an empty answer")


def _health_model(b, h, now):
    """None if the model works, 'skip' if it can't be judged now, else why not."""
    st = llm_state(b["id"])
    state, detail = st["state"], st.get("detail") or ""
    started = h["want"].get(b["id"], 0)
    if state in ("launching", "stopping") or (state == "starting" and now - started < HEALTH_START_GRACE):
        return "skip"
    if state == "unknown" and not st.get("checked"):
        return "skip"                                            # not probed yet since the portal started
    if state == "stopped":
        return "The model server isn't running (it stopped without an admin stopping it)."
    if state == "failed":
        return detail or "The model server stopped."
    if state == "starting":
        return "The model server is running but doesn't answer health checks."
    if state == "unknown":
        return detail or "GPU Hub can't check the model server."
    item = h["items"].get(f"llm:{b['id']}") or {}
    if now - h["gen"].get(b["id"], 0) >= HEALTH_GEN_SECS or item.get("fails"):
        try:
            _health_generate(b)
        except Exception as e:
            return f"It answers health checks, but {e}."
        h["gen"][b["id"]] = now
    return None


def _health_effect(b, down_ids, h):
    """What a model being down means for callers: other healthy copies of the same model take its requests."""
    others = [o for o in llm_backends() if o["id"] != b["id"] and o["model"] == b["model"] and o["id"] not in down_ids
              and llm_state(o["id"])["state"] == "ready"]
    if others:
        return f"Requests for {b['model']} now go to {', '.join(NODE_BY_ID[o['node']]['label'] for o in others)} only."
    return f"The LLM API can't serve {b['model']} until it's back."


def _health_post(title, rows, note, action, detail):
    text = f"*{title}*\n" + "\n".join(f"{k}: {v}" for k, v in rows) + (f"\n{note}" if note else "")
    if not notify_cfg().get("gchat_webhook"):
        return True                                              # nowhere to post; don't send stale alerts later
    try:
        gchat(text, gchat_card(title, rows, ("Open GPU Hub", public_url("/#/llm/models")), note))
        audit("system", action, detail)
        return True
    except Exception as e:
        if not q("SELECT 1 FROM audit WHERE action='health_alert_failed' AND ts > ?", (time.time() - 1800,), one=True):
            audit("system", "health_alert_failed", f"{detail}: {str(e)[:150]}")
        return False                                             # tried again next round


def health_check_once():
    now = time.time()
    with _health_lock:
        h = _health_load()
    backends = [b for b in llm_backends() if NODE_BY_ID.get(b["node"], {}).get("kind") == "mac"]
    bids = {b["id"] for b in backends}
    added = {}
    for b in backends:                                           # first seen ready counts as "supposed to run"
        if b["id"] not in h["want"] and llm_state(b["id"])["state"] == "ready":
            h["want"][b["id"]] = added[b["id"]] = now
    results = {}                                                 # item key -> reason / None / "skip"
    node_down = set()
    for n in mac_nodes():
        r = _health_node(n, now)
        results[f"node:{n['id']}"] = r
        it = h["items"].get(f"node:{n['id']}") or {}
        if r not in (None, "skip") and (it.get("down") or it.get("fails", 0) + 1 >= HEALTH_FAILS):
            node_down.add(n["id"])
    for b in backends:
        if b["id"] not in h["want"]:
            continue
        results[f"llm:{b['id']}"] = "covered" if b["node"] in node_down else _health_model(b, h, now)
    down_ids = {k[4:] for k, it in h["items"].items() if k.startswith("llm:") and it.get("down")}
    down_ids |= {k[4:] for k, r in results.items() if k.startswith("llm:") and r not in (None, "skip", "covered")
                 and (h["items"].get(k) or {}).get("fails", 0) + 1 >= HEALTH_FAILS}
    down_ids |= {b["id"] for b in backends if b["node"] in node_down}
    by_id = {b["id"]: b for b in backends}
    for key, r in results.items():
        it = h["items"].setdefault(key, {})
        kind, ident = key.split(":", 1)
        if kind == "node":
            name = NODE_BY_ID[ident]["label"]
        else:
            b = by_id[ident]
            name = f"{b['model']} on {NODE_BY_ID[b['node']]['label']}"
        if r in ("skip", "covered"):
            if r == "covered" and not it.get("down"):
                it.clear()                                       # the Mac's card covers it
            continue
        if r is None:                                            # healthy
            if it.get("down") and it.get("alerted"):
                took = human_dur(now - it["first_fail"])
                rows = [("Back up", local_time(now)), ("Was down for", took), ("Down since", local_time(it["first_fail"]))]
                if kind == "node":
                    models = [f"{b['model']}" for b in backends if b["node"] == ident and b["id"] in h["want"]]
                    if models:
                        rows.append(("Models", ", ".join(models) + " checked again from now"))
                if not _health_post(f"{name} is back up", rows, None, "health_recovered", f"{name} is back up after {took}"):
                    continue
            h["items"][key] = {}
            continue
        it["fails"] = it.get("fails", 0) + 1
        it.setdefault("first_fail", now)
        it["reason"] = r
        if it["fails"] >= HEALTH_FAILS and not it.get("down"):
            it["down"] = True
        if it.get("down") and not it.get("alerted"):
            rows = [("Down since", local_time(it["first_fail"])), ("Reason", r)]
            note = None
            if kind == "node":
                on = [b for b in backends if b["node"] == ident and b["id"] in h["want"]]
                if on:
                    rows.append(("Models on it", ", ".join(b["model"] for b in on)))
                    note = " ".join(dict.fromkeys(_health_effect(b, down_ids | {b["id"] for b in on}, h) for b in on))
                title = f"{name} is down"
            else:
                b = by_id[ident]
                rows.insert(0, ("Server", NODE_BY_ID[b["node"]]["label"]))
                note = _health_effect(b, down_ids, h)
                title = f"{b['model']} is down on {NODE_BY_ID[b['node']]['label']}"
            it["alerted"] = _health_post(title, rows, note, "health_alert_sent", f"{title}: {r[:150]}")
    with _health_lock:
        cur = _health_load()                                     # an admin may have started or stopped a model meanwhile
        want = {**cur["want"], **{k: v for k, v in added.items() if k not in cur["want"]}}
        macs = {n["id"] for n in mac_nodes()}
        items = {k: v for k, v in h["items"].items() if v and (
            (k.startswith("llm:") and k[4:] in bids and k[4:] in want) or (k.startswith("node:") and k[5:] in macs))}
        h = dict(cur, want=want, items=items, gen={k: v for k, v in h["gen"].items() if k in bids})
        _health_save(h)
    return h


def health_status():
    """For the Administration page: every Mac and every model that should be running, with its state."""
    with _health_lock:
        h = _health_load()
    out = []
    for n in mac_nodes():
        it = h["items"].get(f"node:{n['id']}") or {}
        out.append(dict(name=n["label"], kind="mac", down=bool(it.get("down")), failing=bool(it.get("fails")),
                        since=it.get("first_fail"), reason=it.get("reason")))
    for b in llm_backends():
        if b["id"] in h["want"] and NODE_BY_ID.get(b["node"], {}).get("kind") == "mac":
            it = h["items"].get(f"llm:{b['id']}") or {}
            out.append(dict(name=f"{b['model']} on {NODE_BY_ID[b['node']]['label']}", kind="model", down=bool(it.get("down")),
                            failing=bool(it.get("fails")), since=it.get("first_fail"), reason=it.get("reason")))
    return out


def health_loop():
    time.sleep(45)                                               # let the sampler and model probes run first
    while True:
        try:
            health_check_once()
        except Exception as e:
            print("health check error:", e, file=sys.stderr)
        time.sleep(HEALTH_SECS)


def key_expired_msg(ts):
    """The error message calls with an expired API key get (401, code invalid_api_key)."""
    when = local_time(ts, "%d %b %Y, %H:%M %Z") if ts else "earlier"
    return (f"This API key expired on {when}. API keys work for {human_dur(KEY_TTL_SECS)} after they are created. "
            "Create a new one in GPU Hub under LLM API > API keys.")


def key_expiry_alerts():
    """Google Chat cards: one when a key has KEY_WARN_SECS left, one when it has expired. Each is sent once per key;
    if posting fails it is retried on the next pass."""
    if not notify_cfg().get("gchat_webhook"):
        return
    now_ = time.time()
    rows = q("""SELECT k.*, u.username FROM api_keys k JOIN users u ON u.id=k.user_id
                WHERE k.revoked IS NULL AND u.status='active' AND k.expires IS NOT NULL
                  AND ((k.expires > ? AND k.expires <= ? AND k.warned IS NULL) OR (k.expires <= ? AND k.expired_noted IS NULL))""",
             (now_, now_ + KEY_WARN_SECS, now_))
    for k in rows:
        expired = k["expires"] <= now_
        if expired and now_ - k["expires"] > 7 * 86400:      # long gone (e.g. alerts were off): don't post stale news
            ex("UPDATE api_keys SET expired_noted=? WHERE id=?", (now_, k["id"]))
            continue
        key = f"{k['name']} ({k['prefix']}…)"
        info = [("Owner", k["username"]), ("Key", key), ("Created", local_time(k["created"])),
                ("Expired" if expired else "Expires", local_time(k["expires"])),
                ("Last used", local_time(k["last_used"]) if k["last_used"] else "Never")]
        err = key_expired_msg(k["expires"])
        if expired:
            title = "API key expired"
            note = (f"Calls with this key now fail with HTTP 401 (code invalid_api_key): \"{err}\" "
                    f"{k['username']}, create a new key in GPU Hub and put it in place of the old one.")
            text = f"*GPU Hub: API key expired*\n{k['username']}'s key {key} stopped working on {local_time(k['expires'])}. {note}"
        else:
            left = human_dur(k["expires"] - now_)
            title = f"API key expires in {left}"
            note = (f"After that, calls with this key fail with HTTP 401 (code invalid_api_key): \"{err}\" "
                    f"{k['username']}, create a new key in GPU Hub and swap it in before then to avoid errors.")
            text = f"*GPU Hub: API key expires in {left}*\n{k['username']}'s key {key} stops working on {local_time(k['expires'])}. {note}"
        try:
            gchat(text, gchat_card(title, info, ("Create a new key", public_url("/#/llm/keys")), note))
            ex(f"UPDATE api_keys SET {'expired_noted' if expired else 'warned'}=? WHERE id=?", (now_, k["id"]))
            audit("system", "key_expiry_sent", f"{'expired' if expired else 'expires soon'}: {key} of {k['username']}")
        except Exception as e:
            audit("system", "key_expiry_failed", f"{key} of {k['username']}: {str(e)[:150]}")


def notify_session_started(s):
    """Google Chat card when a Jupyter session starts or resumes on a GPU (sent in the background)."""
    if not notify_cfg().get("gchat_webhook"):
        return
    node = s.get("node") or LOCAL
    env = SESSION_ENVS.get(s["env"], {}).get("label", s["env"])
    resumed = (s.get("reason") or "") == "" and bool(q("SELECT 1 FROM audit WHERE action='session_resumed' AND detail LIKE ? AND ts > ?",
                                                        (f"session {s['id']} %", time.time() - 3600), one=True))
    rows = [("User", s["username"]), ("Session", s.get("name") or f"{env} session #{s['id']}"),
            ("What it's for", s.get("purpose") or "–"), ("Server", f"{NODE_BY_ID[node]['label']} ({NODE_BY_ID[node]['host']})"),
            ("GPU memory", f"{s['gpu_mib'] / 1024:.0f} GB requested"), ("Environment", env),
            ("Booked for", human_dur(s["duration"])), ("Ends", local_time(s["ends"]))]
    title = "Jupyter session resumed" if resumed else "New Jupyter session started"
    text = (f"*GPU Hub: {title.lower()}*\n{s['username']} started {rows[1][1]} on {NODE_BY_ID[node]['label']} with "
            f"{s['gpu_mib'] / 1024:.0f} GB of GPU memory for {human_dur(s['duration'])}. Purpose: {rows[2][1]}")
    card = gchat_card(title, rows, ("Open in GPU Hub", public_url("/#/notebooks/all")))

    def send():
        try:
            gchat(text, card)
            audit("system", "session_notice_sent", f"session {s['id']} of {s['username']}")
        except Exception as e:
            audit("system", "session_notice_failed", f"session {s['id']}: {str(e)[:150]}")
    threading.Thread(target=send, daemon=True).start()


# ---------------- idle alerts to Google Chat
def _alert_due(key, every):
    row = q("SELECT last_sent FROM alerts WHERE key=?", (key,), one=True)
    return row is None or time.time() - row["last_sent"] >= every


def _alert_sent(key):
    ex("""INSERT INTO alerts VALUES(?,?,1) ON CONFLICT(key) DO UPDATE SET last_sent=excluded.last_sent,
          count=alerts.count+1""", (key, time.time()))


def idle_alerts():
    cfg = notify_cfg()
    if not cfg.get("gchat_webhook"):
        return
    limit = float(cfg.get("idle_alert_hours", 24)) * 3600
    # 1) portal sessions
    for s in q("""SELECT s.*, u.username FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.status='running'"""):
        info = SESSINFO.get(s["id"]) or {}
        idle = info.get("idle_secs")
        key = f"session:{s['id']}"
        if idle is None or idle < limit or not _alert_due(key, limit):
            continue
        env = SESSION_ENVS.get(s["env"], {}).get("label", s["env"])
        where = NODE_BY_ID.get(s["node"] or LOCAL, {}).get("label", "")
        text = (f"*GPU Hub: idle Jupyter session*\n{s['username']}'s {env} session #{s['id']} on {where} has had no activity "
                f"for {human_dur(idle)} and holds {info.get('gpu_mib', 0)/1024:.1f} GB of GPU memory "
                f"({s['gpu_mib']/1024:.0f} GB requested).")
        if s["purpose"]:
            text += f"\nPurpose: {s['purpose']}"
        text += f"\nAdmins can stop it here: <{public_url('/#/notebooks/all')}|GPU Hub, Notebooks>"
        rows = [("User", s["username"]), ("Session", f"{s['name']} (#{s['id']}, {env})" if s.get("name") else f"#{s['id']}, {env}"),
                ("No activity for", human_dur(idle)),
                ("GPU memory held", f"{info.get('gpu_mib', 0)/1024:.1f} GB ({s['gpu_mib']/1024:.0f} GB requested)"),
                ("Server", f"{where} ({NODE_BY_ID.get(s['node'] or LOCAL, {}).get('host', '')})")]
        if s["purpose"]:
            rows.append(("Purpose", s["purpose"]))
        card = gchat_card("Idle Jupyter session", rows, ("Review in GPU Hub", public_url("/#/notebooks/all")))
        try:
            gchat(text, card)
            _alert_sent(key)
            audit("system", "idle_alert_sent", f"session {s['id']} of {s['username']}")
        except Exception as e:
            audit("system", "idle_alert_failed", str(e)[:200])
            return
    # 2) Jupyter kernels running outside GPU Hub (e.g. started over SSH)
    with _state_lock:
        procs = [p for ns in NODE_STATE.values() for p in ns.get("procs", [])]
    by_owner = {}
    for p in procs:
        if p["what"].startswith("Jupyter") and not (p.get("container") or {}).get("session") \
                and not (p.get("util") or 0) and p["idle_secs"] >= limit:
            by_owner.setdefault((p["who"], p.get("node", LOCAL)), []).append(p)
    for (owner, node), ps in by_owner.items():
        key = f"kernels:{owner}" if node == LOCAL else f"kernels:{node}:{owner}"
        where = f" on {NODE_BY_ID[node]['label']} ({NODE_BY_ID[node]['host']})" if len(NODES) > 1 else ""
        if not _alert_due(key, limit):
            continue
        mem = sum(p["mem"] for p in ps) / 1024
        oldest = min(p["start_time"] for p in ps if p["start_time"]) if any(p["start_time"] for p in ps) else None
        watched = all(p["last_active"] is None for p in ps)
        text = (f"*GPU Hub: idle Jupyter kernels*\n{owner} has {len(ps)} Jupyter kernel{'s' if len(ps) > 1 else ''} "
                f"with no GPU activity for {'at least ' if watched else ''}{human_dur(min(p['idle_secs'] for p in ps))}, "
                f"holding {mem:.1f} GB of GPU memory{where}.")
        if oldest:
            text += f" Running since {datetime.fromtimestamp(oldest).strftime('%b %d')}."
        text += f"\nAdmins can review and stop them here: <{public_url('/#/processes')}|GPU Hub, Processes>"
        rows = [("User", owner), ("Kernels", str(len(ps))),
                ("No GPU activity for", f"{'at least ' if watched else ''}{human_dur(min(p['idle_secs'] for p in ps))}"),
                ("GPU memory held", f"{mem:.1f} GB"),
                ("Server", f"{NODE_BY_ID[node]['label']} ({NODE_BY_ID[node]['host']})")]
        if oldest:
            rows.append(("Running since", datetime.fromtimestamp(oldest).strftime("%b %d")))
        card = gchat_card(f"Idle Jupyter kernel{'s' if len(ps) > 1 else ''}", rows, ("Review in GPU Hub", public_url("/#/processes")),
                          note="Started outside GPU Hub (for example over SSH). Admins can stop them from Processes.")
        try:
            gchat(text, card)
            _alert_sent(key)
            audit("system", "idle_alert_sent", f"{len(ps)} kernels of {owner}")
        except Exception as e:
            audit("system", "idle_alert_failed", str(e)[:200])
            return


def cleanup_containers():
    """Remove session containers whose session has ended (e.g. the portal restarted mid-stop)."""
    active = {x["id"] for x in q("SELECT id FROM sessions WHERE status IN ('starting','running','paused','queued')")}
    for n in [x for x in NODES if x.get("workspaces")]:
        try:
            r = docker_on(n["id"], "ps", "-a", "--filter", "label=gpuhub.session", "--filter", f"label=gpuhub.instance={INSTANCE_LABEL}", "--format",
                          '{{.Names}}|{{.Label "gpuhub.session"}}', timeout=30)
        except Exception:
            continue
        for line in r.stdout.split():
            name, _, sid = line.partition("|")
            if sid.isdigit() and int(sid) not in active:
                docker_on(n["id"], "rm", "-f", name, timeout=60)
    # read the list again: a session may have started while the servers were being checked
    cleanup_claude_dirs({x["id"] for x in q("SELECT id FROM sessions WHERE status IN ('starting','running','paused','queued')")})


def session_loop():
    last_alert = last_gc = 0
    while True:
        try:
            session_tick()
        except Exception as e:
            print("session loop error:", e, file=sys.stderr)
        if time.time() - last_gc > 60:
            last_gc = time.time()
            try:
                cleanup_containers()
            except Exception as e:
                print("cleanup error:", e, file=sys.stderr)
        if time.time() - last_alert > 300:
            last_alert = time.time()
            try:
                idle_alerts()
            except Exception as e:
                print("idle alert error:", e, file=sys.stderr)
            try:
                reports_tick()
            except Exception as e:
                print("daily/weekly report error:", e, file=sys.stderr)
            try:
                key_expiry_alerts()
            except Exception as e:
                print("key expiry alert error:", e, file=sys.stderr)
        time.sleep(SAMPLE_SECS)


# ---------------- session API
def _session_out(s, viewer):
    info = SESSINFO.get(s["id"]) or {}
    env = SESSION_ENVS.get(s["env"], {})
    node = s["node"] or LOCAL
    out = {k: s[k] for k in ("id", "env", "gpu_mib", "duration", "purpose", "status", "created", "started", "ends",
                             "stopped", "reason", "stopped_by", "note", "username")}
    out["resuming"] = bool(s.get("resume"))
    out["name"] = s.get("name")
    if s["status"] == "paused":
        out["kept_until"] = (s["stopped"] or 0) + SESSION_KEEP_SECS
    out.update(env_label=env.get("label", s["env"]), env_detail=env.get("detail", ""), mine=s["user_id"] == viewer["id"],
               node=node, node_label=NODE_BY_ID.get(node, {}).get("label", node),
               ram_limit_mib=int(SESSION_RAM.rstrip("g")) * 1024, info=info if s["status"] == "running" else None,
               open_url=f"s/{s['id']}/lab" if s["status"] == "running" and s["user_id"] == viewer["id"] else None)
    if out["note"] and viewer["role"] != "admin" and s["user_id"] != viewer["id"]:
        out["note"] = None
    return out


@app.get("/api/sessions")
@login_required(perm=("notebooks", "monitor"))
def api_sessions():
    show_all = request.args.get("all") == "1" and g.user["role"] == "admin"
    sql = """SELECT s.*, u.username FROM sessions s JOIN users u ON u.id=s.user_id
             WHERE (s.status IN ('queued','starting','running','paused') OR s.stopped > ?)"""
    args = [time.time() - 7 * 86400]
    if not show_all:
        sql += " AND s.user_id=?"
        args.append(g.user["id"])
    rows = q(sql + " ORDER BY s.created DESC LIMIT 200", args)
    queue = {}
    for r in q("SELECT id, node FROM sessions WHERE status='queued' ORDER BY created"):
        queue.setdefault(r["node"] or LOCAL, []).append(r["id"])
    servers = []
    for n in [x for x in NODES if x.get("workspaces")]:
        nid = n["id"]
        with _state_lock:
            sysinfo = NODE_STATE[nid].get("sys") or {}
        envs = [dict(id=k, label=v["label"], detail=v["detail"], ready=env_ready(k, nid)) for k, v in SESSION_ENVS.items()]
        envs += [dict(p, ready=False, planned=True) for p in PLANNED_ENVS]
        servers.append(dict(id=nid, label=n["label"], host=n["host"], allowed=can_start_on(g.user, nid),
                            only_admins=n.get("sessions_for", "admins") != "all", envs=envs,
                            free_mib=effective_free_gpu(nid), gpu_free_mib=gpu_free_mib(node=nid),
                            ram_free_mib=(sysinfo.get("ram_total", 0) - sysinfo.get("ram_used", 0)) if sysinfo else None))
    def qpos(r):
        lst = queue.get(r["node"] or LOCAL, [])
        return lst.index(r["id"]) + 1 if r["id"] in lst else None
    return jsonify(sessions=[dict(_session_out(r, g.user), queue_pos=qpos(r)) for r in rows], servers=servers,
                   min_free_ram_mib=SESSION_MIN_FREE_RAM_MIB, min_secs=SESSION_MIN_SECS, max_secs=SESSION_MAX_SECS,
                   keep_secs=SESSION_KEEP_SECS,
                   ram_limit_mib=int(SESSION_RAM.rstrip("g")) * 1024)


@app.post("/api/sessions")
@login_required(perm="notebooks")
def api_session_create():
    d = request.get_json(force=True)
    env, node = d.get("env"), d.get("node") or ""
    if not can_start_on(g.user, node):
        allowed = [n["label"] for n in NODES if can_start_on(g.user, n["id"])]
        return jsonify(error="You can start sessions on " + (", ".join(allowed) or "no server") + "."), 403
    label = NODE_BY_ID[node]["label"]
    if env not in SESSION_ENVS or not env_ready(env, node):
        return jsonify(error=f"That environment isn't available on {label} yet."), 400
    gpu_gb, secs = _num(d.get("gpu_gb")), _num(d.get("seconds"))
    if not gpu_gb or gpu_gb <= 0 or gpu_gb > 32:
        return jsonify(error="Choose how much GPU memory you expect to use, between 1 and 32 GB."), 400
    if not secs or secs < SESSION_MIN_SECS or secs > SESSION_MAX_SECS:
        return jsonify(error=f"A session can run from 1 minute to {human_dur(SESSION_MAX_SECS)}."), 400
    purpose = " ".join((d.get("purpose") or "").split())[:300]
    sname = " ".join((d.get("name") or "").split())[:60] or None
    if len(purpose) < 5:
        return jsonify(error="Describe what this session is for (at least 5 characters), for example the project or task."), 400
    sid = ex("""INSERT INTO sessions(user_id, env, gpu_mib, duration, purpose, status, created, node, name)
                VALUES(?,?,?,?,?,'queued',?,?,?)""", (g.user["id"], env, int(gpu_gb * 1024), secs, purpose, time.time(), node, sname))
    audit(g.user["username"], "session_requested", f"session {sid} on {label}: {env}, {gpu_gb:g} GB, {human_dur(secs)}")
    free = effective_free_gpu(node)
    fits = free is not None and free >= gpu_gb * 1024
    return jsonify(ok=True, id=sid, message=f"Starting your session on {label}." if fits else
                   f"Your session is in the queue for {label}. It starts when enough GPU memory is free.")


def _own_session(sid, allow_admin=True):
    s = q("SELECT s.*, u.username FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.id=?", (sid,), one=True)
    if not s or (s["user_id"] != g.user["id"] and not (allow_admin and g.user["role"] == "admin")):
        return None
    return s


@app.post("/api/sessions/<int:sid>/stop")
@login_required(perm="notebooks")
def api_session_stop(sid):
    s = _own_session(sid)
    if not s or s["status"] not in ("queued", "starting", "running"):
        return jsonify(error="That session isn't active."), 404
    reason = (request.get_json(force=True).get("reason") or "").strip()[:300]
    if s["user_id"] != g.user["id"] and not reason:
        return jsonify(error="Add a reason. It's shown to the session's owner and saved in the activity log."), 400
    if s["status"] == "queued":
        ex("UPDATE sessions SET status='stopped', stopped=?, reason='cancelled', stopped_by=? WHERE id=?",
           (time.time(), g.user["username"], sid))
        audit(g.user["username"], "session_cancelled", f"session {sid}")
        return jsonify(ok=True, message="Request cancelled.")
    by_admin = s["user_id"] != g.user["id"]
    end_session(s, "stopped_by_admin" if by_admin else "stopped_by_owner", by=g.user["username"],
                note=reason or None)
    return jsonify(ok=True, message=f"Session paused. Resume it any time in the next {human_dur(SESSION_KEEP_SECS)}: "
                                    "your files and open notebooks come back.")


@app.post("/api/sessions/<int:sid>/rename")
@login_required(perm="notebooks")
def api_session_rename(sid):
    s = _own_session(sid)
    if not s:
        return jsonify(error="Session not found"), 404
    name = " ".join(((request.get_json(force=True) or {}).get("name") or "").split())[:60] or None
    ex("UPDATE sessions SET name=? WHERE id=?", (name, sid))
    audit(g.user["username"], "session_renamed", f"session {sid}: {name or '(no name)'}")
    return jsonify(ok=True, message=f"Renamed to “{name}”." if name else "Name removed.")


@app.post("/api/sessions/<int:sid>/resume")
@login_required(perm="notebooks")
def api_session_resume(sid):
    s = _own_session(sid, allow_admin=False)
    if not s or s["status"] != "paused":
        return jsonify(error="Only a paused session of yours can be resumed."), 404
    node = s["node"] or LOCAL
    if not can_start_on(g.user, node):
        return jsonify(error=f"You can't start sessions on {NODE_BY_ID.get(node, {}).get('label', node)} any more."), 403
    secs = _num(request.get_json(force=True).get("seconds"))
    if not secs or secs < SESSION_MIN_SECS or secs > SESSION_MAX_SECS:
        return jsonify(error=f"Choose a length from 1 minute to {human_dur(SESSION_MAX_SECS)}."), 400
    ex("""UPDATE sessions SET status='queued', resume=1, duration=?, created=?, stopped=NULL, reason=NULL, stopped_by=NULL,
          note=NULL, ends=NULL WHERE id=?""", (secs, time.time(), sid))
    audit(g.user["username"], "session_resume_requested", f"session {sid}: {human_dur(secs)}")
    free = effective_free_gpu(node)
    fits = free is not None and free >= s["gpu_mib"]
    return jsonify(ok=True, message="Resuming your session." if fits else
                   "Your session is in the queue. It resumes when enough GPU memory is free.")


@app.post("/api/sessions/<int:sid>/discard")
@login_required(perm="notebooks")
def api_session_discard(sid):
    s = _own_session(sid)
    if not s or s["status"] != "paused":
        return jsonify(error="Only a paused session can be deleted."), 404
    discard_session(s, "discarded", g.user["username"])
    return jsonify(ok=True, message="Session deleted. Files in your workspace are kept.")


@app.post("/api/sessions/<int:sid>/extend")
@login_required(perm="notebooks")
def api_session_extend(sid):
    s = _own_session(sid)
    if not s or s["status"] not in ("queued", "starting", "running"):
        return jsonify(error="That session isn't active."), 404
    add = _num(request.get_json(force=True).get("seconds")) or 0
    if add <= 0:
        return jsonify(error="Choose how much time to add."), 400
    if s["status"] == "running":
        new_end = min(s["ends"] + add, s["started"] + SESSION_MAX_SECS)
        if new_end <= s["ends"]:
            return jsonify(error=f"This session has reached the {human_dur(SESSION_MAX_SECS)} maximum. Stop it and resume it later to book again."), 400
        ex("UPDATE sessions SET ends=?, duration=? WHERE id=?", (new_end, new_end - s["started"], sid))
        msg = f"Added {human_dur(new_end - s['ends'])}."
    else:
        new = min(s["duration"] + add, SESSION_MAX_SECS)
        ex("UPDATE sessions SET duration=? WHERE id=?", (new, sid))
        msg = f"Added {human_dur(new - s['duration'])}."
    audit(g.user["username"], "session_extended", f"session {sid}: {msg}")
    return jsonify(ok=True, message=msg)


@app.post("/api/sessions/<int:sid>/kernels/<kid>/<action>")
@login_required(perm="notebooks")
def api_session_kernel(sid, kid, action):
    s = _own_session(sid)
    if not s or s["status"] != "running" or action not in ("interrupt", "restart", "shutdown"):
        return jsonify(error="Not found"), 404
    if not re.fullmatch(r"[0-9a-f-]{36}", kid):
        return jsonify(error="Bad kernel id"), 400
    try:
        if action == "shutdown":
            jupyter_api(s, f"kernels/{kid}", method="DELETE", timeout=20)
        else:
            jupyter_api(s, f"kernels/{kid}/{action}", method="POST", timeout=30)
    except Exception as e:
        return jsonify(error=f"Jupyter didn't accept that: {e}"), 502
    audit(g.user["username"], f"kernel_{action}", f"session {sid}, kernel {kid[:8]}")
    return jsonify(ok=True, message={"interrupt": "Kernel interrupted.", "restart": "Kernel restarted.",
                                     "shutdown": "Kernel shut down."}[action])


@app.get("/api/admin/notify")
@login_required(admin=True)
def api_notify_status():
    cfg = notify_cfg()
    last = q("SELECT ts, action, detail FROM audit WHERE action IN ('idle_alert_sent','idle_alert_failed','notify_test') "
             "ORDER BY ts DESC LIMIT 1", one=True)
    url = cfg.get("gchat_webhook", "")
    space = re.search(r"/spaces/([^/]+)/", url)
    return jsonify(configured=bool(url), space=space.group(1) if space else None,
                   idle_hours=cfg.get("idle_alert_hours", 24), public_url=cfg.get("public_url"), last=last,
                   health=health_status(), health_last=q("""SELECT ts, action, detail FROM audit WHERE action IN
                   ('health_alert_sent','health_recovered') ORDER BY ts DESC LIMIT 1""", one=True),
                   reports=dict(time=f"{int(cfg.get('weekly_report', {}).get('hour', 18)):02d}:{int(cfg.get('weekly_report', {}).get('minute', 30)):02d}",
                                daily=cfg.get("daily_report", {}).get("enabled") is not False,
                                weekly=cfg.get("weekly_report", {}).get("enabled") is not False,
                                tz=local_time(time.time(), "%Z"),
                                last=q("""SELECT ts, action, detail FROM audit WHERE action IN ('daily_report_sent','weekly_report_sent',
                                       'daily_report_failed','weekly_report_failed') ORDER BY ts DESC LIMIT 1""", one=True)))


@app.post("/api/admin/notify/test")
@login_required(admin=True)
def api_notify_test():
    hours = notify_cfg().get('idle_alert_hours', 24)
    text = (f"*GPU Hub* is connected to this space. Jupyter sessions and kernels idle for more than "
            f"{hours} h will be reported here. (Test sent by {g.user['username']}.)")
    card = gchat_card("Test message: GPU Hub is connected", [
        ("Reports", f"Jupyter sessions and kernels idle for over {hours} h"), ("Sent by", g.user["username"]),
        ("Example: user", "someone"), ("Example: GPU memory held", "4.0 GB"), ("Example: server", "GPU 1")],
        ("Open GPU Hub", public_url("/#/processes")), note="Real alerts look like this, with one row per detail.")
    try:
        how = gchat(text, card)
    except Exception as e:
        audit(g.user["username"], "notify_test", f"failed: {e}")
        return jsonify(error=f"Google Chat didn't accept the message: {e}"), 502
    audit(g.user["username"], "notify_test", f"sent as {how}")
    return jsonify(ok=True, message="Test message sent to Google Chat as a table." if how == "card"
                   else "Google Chat didn't accept the table layout, so the test was sent as plain text.")


# ---------------------------------------------------------------- workspace files (per server)
UPLOAD_MAX = int(float(os.environ.get("GPUHUB_UPLOAD_MAX_GB", "1")) * 2**30)   # matches nginx client_max_body_size
from flask import Response, stream_with_context


def files_servers(user):
    """Servers whose workspaces this person can open: admins every server with workspaces, users the servers
    they can run notebooks on (they have no workspace anywhere else)."""
    return [n for n in NODES if n.get("workspaces") and (user["role"] == "admin" or can_start_on(user, n["id"]))]


def _files_target(args):
    """(node, username) the request may touch: users only their own workspace, admins anyone's."""
    allowed = [n["id"] for n in files_servers(g.user)]
    node = args.get("node") or (allowed[0] if allowed else LOCAL)
    if node not in NODE_BY_ID or node not in allowed:
        raise PermissionError("You don't have a workspace on that server.")
    user = (args.get("user") or g.user["username"]).strip().lower()
    if user != g.user["username"] and g.user["role"] != "admin":
        raise PermissionError("You can only open your own files.")
    if not re.fullmatch(r"[a-z0-9._-]{3,40}", user):
        raise PermissionError("Invalid user")
    return node, user


def _files_error(e):
    code = 403 if isinstance(e, PermissionError) else 400 if isinstance(e, ValueError) else 502
    return jsonify(error=str(e)), code


@app.get("/api/files")
@login_required(perm="files")
def api_files_list():
    try:
        node, user = _files_target(request.args)
        listing = fs_json(node, user, "list", request.args.get("path", ""), "1" if request.args.get("hidden") == "1" else "0")
        usage = fs_json(node, user, "usage")
    except Exception as e:
        return _files_error(e)
    running = q("""SELECT s.id FROM sessions s JOIN users u ON u.id=s.user_id WHERE u.username=? AND s.node=?
                   AND s.status IN ('starting','running')""", (user, node))
    return jsonify(**listing, node=node, user=user, usage=usage, running_sessions=[r["id"] for r in running],
                   upload_max=UPLOAD_MAX,
                   servers=[dict(id=n["id"], label=n["label"], host=n["host"]) for n in files_servers(g.user)],
                   users=[u["username"] for u in q("SELECT username FROM users ORDER BY username")] if g.user["role"] == "admin" else None)


@app.get("/api/files/download")
@login_required(perm="files")
def api_files_download():
    try:
        node, user = _files_target(request.args)
        path = request.args.get("path", "")
        is_dir = request.args.get("dir") == "1"
        cmd = fs_cmd(node, user, "zip" if is_dir else "cat", path)
    except Exception as e:
        return _files_error(e)
    name = (os.path.basename(path.rstrip("/")) or f"{user}-workspace") + (".zip" if is_dir else "")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    first = proc.stdout.read(65536)          # fail fast with a readable error before any bytes are sent
    if not first and proc.wait() != 0:
        return jsonify(error=(proc.stderr.read().decode(errors="replace").strip().splitlines() or ["Download failed"])[-1]), 404

    def stream():
        try:
            yield first
            while chunk := proc.stdout.read(1024 * 1024):
                yield chunk
        finally:
            proc.kill()
    audit(g.user["username"], "file_download", f"{user}:{path or '/'} on {NODE_BY_ID[node]['label']}")
    safe = re.sub(r'[^A-Za-z0-9._ -]', "_", name)
    return Response(stream_with_context(stream()), mimetype="application/zip" if is_dir else "application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{safe}"', "X-Accel-Buffering": "no"})


@app.put("/api/files/upload")
@login_required(perm="files")
def api_files_upload():
    try:
        node, user = _files_target(request.args)
    except Exception as e:
        return _files_error(e)
    size = request.content_length
    if size is None:
        return jsonify(error="Upload size unknown"), 411
    if size > UPLOAD_MAX:
        return jsonify(error=f"Files over {UPLOAD_MAX/2**30:g} GB can't be uploaded here. "
                             f"Upload them from inside a JupyterLab session instead."), 413
    name = request.args.get("name", "")
    try:
        cmd = fs_cmd(node, user, "put", request.args.get("path", ""), name)
    except Exception as e:
        return _files_error(e)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        while chunk := request.stream.read(1024 * 1024):
            proc.stdin.write(chunk)
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        pass
    out, err = proc.stdout.read(), proc.stderr.read()
    proc.wait(timeout=600)
    if proc.returncode != 0:
        return jsonify(error=(err.decode(errors="replace").strip().splitlines() or ["Upload failed"])[-1]), 400
    audit(g.user["username"], "file_upload", f"{user}:{request.args.get('path', '')}/{os.path.basename(name)} "
                                             f"({size/2**20:.1f} MB) on {NODE_BY_ID[node]['label']}")
    return jsonify(ok=True, message=f"Uploaded {os.path.basename(name)}.")


@app.post("/api/files/<op>")
@login_required(perm="files")
def api_files_op(op):
    if op not in ("mkdir", "rename", "delete"):
        return jsonify(error="Unknown operation"), 404
    d = request.get_json(force=True)
    try:
        node, user = _files_target(d)
        path = d.get("path", "")
        if op == "rename":
            fs_json(node, user, "rename", path, d.get("name", ""))
        else:
            fs_json(node, user, op, path)
    except Exception as e:
        return _files_error(e)
    audit(g.user["username"], f"file_{op}", f"{user}:{path}{' -> ' + d.get('name', '') if op == 'rename' else ''} "
                                             f"on {NODE_BY_ID[node]['label']}")
    return jsonify(ok=True, message={"mkdir": "Folder created.", "rename": "Renamed.", "delete": "Deleted."}[op])


@app.get("/api/admin/workspaces")
@login_required(admin=True)
def api_admin_workspaces():
    out = []
    for n in [x for x in NODES if x.get("workspaces")]:
        try:
            sizes = fs_json(n["id"], "*", "du", timeout=300)
            err = None
        except Exception as e:
            sizes, err = {}, str(e)
        free = None
        for dsk in NODE_STATE[n["id"]].get("disks", []):
            if node_path(n["id"], "workspaces", "").startswith(dsk["mount"]) and (free is None or len(dsk["mount"]) > 1):
                free = dsk["free"]
        out.append(dict(id=n["id"], label=n["label"], host=n["host"], error=err, disk_free=free,
                        workspaces=[dict(user=u, **v) for u, v in sorted(sizes.items(), key=lambda x: -x[1]["bytes"])]))
    return jsonify(servers=out)


@app.post("/api/admin/workspaces/delete")
@login_required(admin=True)
def api_admin_workspace_delete():
    d = request.get_json(force=True)
    node, user = d.get("node"), (d.get("user") or "").strip().lower()
    if node not in NODE_BY_ID or not re.fullmatch(r"[a-z0-9._-]{3,40}", user):
        return jsonify(error="Unknown server or user"), 400
    if q("""SELECT 1 FROM sessions s JOIN users u ON u.id=s.user_id WHERE u.username=? AND s.node=?
            AND s.status IN ('queued','starting','running')""", (user, node), one=True):
        return jsonify(error=f"{user} has a session on {NODE_BY_ID[node]['label']}. Stop it first."), 409
    try:
        fs_json(node, user, "delete_workspace", timeout=600)
    except Exception as e:
        return _files_error(e)
    audit(g.user["username"], "workspace_deleted", f"{user} on {NODE_BY_ID[node]['label']}")
    return jsonify(ok=True, message=f"Deleted {user}'s workspace on {NODE_BY_ID[node]['label']}.")


# ---------------------------------------------------------------- front proxy (JupyterLab + portal)
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length"}


def proxy_target(cookie, sid):
    """-> session row if the signed-in portal user owns running session `sid`, else None."""
    if not cookie:
        return None
    try:
        data = app.session_interface.get_signing_serializer(app).loads(cookie, max_age=7 * 86400)
    except Exception:
        return None
    s = q("""SELECT s.id, s.port, s.token, s.user_id, s.node, u.pw_changed FROM sessions s JOIN users u ON u.id=s.user_id
             WHERE s.id=? AND s.status='running' AND u.status='active'""", (sid,), one=True)
    if not s or s["user_id"] != data.get("uid") or (s["pw_changed"] or 0) != (data.get("pwv") or 0):
        return None
    try:
        return dict(s, port=session_port(s))
    except Exception:
        return None


def run_proxy(host, port, flask_port):
    import asyncio
    import aiohttp
    from aiohttp import web, WSMsgType

    async def pump_ws(src, dst):
        async for msg in src:
            if msg.type == WSMsgType.TEXT:
                await dst.send_str(msg.data)
            elif msg.type == WSMsgType.BINARY:
                await dst.send_bytes(msg.data)
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                break
        await dst.close()

    async def handler(request):
        path, qs = request.path, request.rel_url.query_string
        if BASE_PATH and path == BASE_PATH:                       # /gpuhub -> /gpuhub/
            raise web.HTTPFound(BASE_PATH + "/" + (f"?{qs}" if qs else ""))
        prefixed = bool(BASE_PATH) and path.startswith(BASE_PATH + "/")
        inner = path[len(BASE_PATH):] if prefixed else path
        m = re.match(r"^/s/(\d+)(/|$)", inner)
        if m and BASE_PATH and not prefixed:                      # sessions live under the prefix
            raise web.HTTPFound(BASE_PATH + path + (f"?{qs}" if qs else ""))
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP or k.lower() == "content-length"}
        if re.match(r"^/v1(/|$)", inner):                          # OpenAI-compatible LLM API
            return await llm_proxy(request, inner)
        mo = re.match(r"^/ollama/(\w+)(/.*)?$", inner)
        if mo and mo.group(1) in NODE_BY_ID and has_ollama(mo.group(1)):   # Ollama API of each server
            try:
                base = await asyncio.get_running_loop().run_in_executor(None, ollama_url, mo.group(1))
            except Exception as e:
                return web.Response(status=502, text=str(e))
            headers.pop("Cookie", None)
            headers["Host"] = base.split("//", 1)[1]
            url = base + (mo.group(2) or "/") + (f"?{request.rel_url.raw_query_string}" if request.rel_url.raw_query_string else "")
            return await forward(request, request.app["client"], url, headers)
        if m:
            s = await asyncio.get_running_loop().run_in_executor(
                None, proxy_target, request.cookies.get(app.config.get("SESSION_COOKIE_NAME", "session")), int(m.group(1)))
            if not s:
                if request.method == "GET" and "text/html" in request.headers.get("Accept", ""):
                    raise web.HTTPFound((BASE_PATH if prefixed else "") + "/#/notebooks")
                return web.Response(status=403, text="Sign in to GPU Hub as the session's owner.")
            upstream = f"http://127.0.0.1:{s['port']}"
            headers["Authorization"] = f"token {s['token']}"
            headers.pop("Cookie", None)          # portal cookies are not Jupyter's business
        else:
            upstream = f"http://127.0.0.1:{flask_port}"
            headers["Host"] = request.host
        headers["X-Forwarded-For"] = request.remote or ""
        headers["X-Forwarded-Proto"] = request.scheme
        raw = request.rel_url.raw_path
        if not m and prefixed:                                    # the portal itself never sees the prefix
            raw = raw[len(BASE_PATH):]
        url = upstream + raw + (f"?{request.rel_url.raw_query_string}" if request.rel_url.raw_query_string else "")
        sess = request.app["client"]
        if request.headers.get("Upgrade", "").lower() == "websocket":
            protocols = [p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
            for h in ("Sec-WebSocket-Key", "Sec-WebSocket-Version", "Sec-WebSocket-Extensions", "Sec-WebSocket-Protocol"):
                headers.pop(h, None)
            async with sess.ws_connect(url, headers=headers, protocols=protocols, max_msg_size=0, autoping=True) as up:
                down = web.WebSocketResponse(protocols=protocols, max_msg_size=0, autoping=True)
                await down.prepare(request)
                await asyncio.gather(pump_ws(down, up), pump_ws(up, down), return_exceptions=True)
                return down
        return await forward(request, sess, url, headers)

    OAI_TYPE = {400: "invalid_request_error", 401: "invalid_request_error", 403: "permission_error",
                404: "invalid_request_error", 409: "invalid_request_error", 413: "invalid_request_error",
                422: "invalid_request_error", 429: "rate_limit_error"}

    def oai_error(status, message, code=None, etype=None, param=None, rid=None):
        """Error body and status exactly as the OpenAI API returns them."""
        return web.json_response(dict(error=dict(message=message, type=etype or OAI_TYPE.get(status, "server_error"),
                                                 param=param, code=code)),
                                 status=status, headers={"x-request-id": rid or "req_" + secrets.token_hex(16)})

    def oai_normalize(status, data, method, path):
        """vLLM's error bodies -> OpenAI's shape (same status, message kept, OpenAI type/code names)."""
        try:
            d = json.loads(data)
        except ValueError:
            d = None
        err = d.get("error") if isinstance(d, dict) else None
        msg = err.get("message") if isinstance(err, dict) else (d or {}).get("detail") if isinstance(d, dict) else None
        if status == 404 and (not isinstance(err, dict) or msg in (None, "Not Found")):
            msg, code = f"Invalid URL ({method} {path})", None
        else:
            msg = str(msg or data[:500].decode(errors="replace") or "The server had an error processing your request.")
            low = msg.lower()
            code = ("context_length_exceeded" if "context length" in low or "maximum context" in low or "max_model_len" in low
                    else "model_not_found" if status == 404 and "model" in low else None)
        param = err.get("param") if isinstance(err, dict) and isinstance(err.get("param"), str) else None
        return json.dumps(dict(error=dict(message=msg, type=OAI_TYPE.get(status, "server_error"), param=param, code=code))).encode()

    async def llm_proxy(request, inner):
        """/v1/* -> vLLM. Checks the user's API key, swaps in the internal key, records token usage.
        Streams are passed through unchanged; usage is requested from vLLM and the extra usage chunk is
        dropped again if the client didn't ask for it, so responses are exactly what OpenAI clients expect.
        Errors use OpenAI's status codes and body shape."""
        loop = asyncio.get_running_loop()
        rid = "req_" + secrets.token_hex(16)
        auth = request.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("api-key", "").strip()
        if not token:
            return oai_error(401, "You didn't provide an API key. You need to provide your API key in an Authorization "
                                  "header using Bearer auth (i.e. Authorization: Bearer YOUR_KEY). You can create one in "
                                  "GPU Hub under LLM API > API keys.", rid=rid)
        who = await loop.run_in_executor(None, llm_key_user, token)
        if who and "expired" in who:
            return oai_error(401, key_expired_msg(who["expired"]), "invalid_api_key", rid=rid)
        if who and who.get("denied"):
            return oai_error(403, "Your GPU Hub account doesn't have access to the LLM API. Ask a GPU Hub admin to "
                                  "turn on the LLM API permission for your account.", rid=rid)
        if not who:
            shown = token[:8] + "*" * max(0, min(len(token) - 12, 30)) + token[-4:] if len(token) > 12 else "***"
            return oai_error(401, f"Incorrect API key provided: {shown}. You can find your API keys in GPU Hub under "
                                  "LLM API > API keys.", "invalid_api_key", rid=rid)
        backends = await loop.run_in_executor(None, llm_backends)
        lf = await loop.run_in_executor(None, llm_file)
        key = lf["key"]
        if request.method == "GET" and inner.rstrip("/") == "/v1/models":     # every model that is running now
            seen = {}                                                       # replicas of one model: listed once
            for bk in backends:
                if llm_state(bk["id"])["state"] == "ready":
                    t = int(llm_state(bk["id"])["since"])
                    seen[bk["model"]] = min(seen.get(bk["model"], t), t)
            data = [dict(id=m, object="model", created=t, owned_by="gpuhub") for m, t in seen.items()]
            return web.json_response(dict(object="list", data=data), headers={"x-request-id": rid})
        body = await request.read() if request.body_exists else b""
        endpoint = inner.rstrip("/")
        track = request.method == "POST" and endpoint in ("/v1/chat/completions", "/v1/completions", "/v1/responses")
        payload, stream, client_usage, model = None, False, True, None
        if track:
            try:
                payload = json.loads(body) if body else None
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                return oai_error(400, "We could not parse the JSON body of your request. (HINT: This likely means you "
                                      "aren't using your HTTP library correctly. The OpenAI API expects a JSON payload, "
                                      "but what was sent was not valid JSON.)", rid=rid)
        if isinstance(payload, dict):
            model, stream = payload.get("model"), bool(payload.get("stream"))
            if not model:
                return oai_error(400, "you must provide a model parameter", param="model", rid=rid)
            if stream and endpoint != "/v1/responses":
                so = payload.get("stream_options") or {}
                client_usage = bool(so.get("include_usage"))
                if not client_usage:
                    payload["stream_options"] = {**so, "include_usage": True}
                    body = json.dumps(payload).encode()
        # replicas: every backend serving this model name; the load balancer picks one per request (lb_pick)
        replicas = llm_replicas(model, backends) if model else \
            [next((x for x in backends if llm_state(x["id"])["state"] == "ready"), None)] if any(
                llm_state(x["id"])["state"] == "ready" for x in backends) else []
        if model and not replicas:
            names = ", ".join(dict.fromkeys(f"`{x['model']}`" for x in backends))
            return oai_error(404, f"The model `{model}` does not exist or you do not have access to it. Available: {names}.",
                             "model_not_found", param="model", rid=rid)
        n_in = None
        if track and isinstance(payload, dict) and replicas:    # the key's input-token limit per request (copies share a tokenizer)
            limit = key_input_limit(who)
            n_in = await loop.run_in_executor(None, llm_count_input, payload, replicas[0])
            if n_in > limit:
                param = "messages" if "messages" in payload else "prompt" if "prompt" in payload else "input"
                return oai_error(400, f"This request has about {n_in:,} input tokens. This API key allows up to {limit:,} "
                                      f"per request. Shorten the input, or ask a GPU Hub admin to raise the key's limit.",
                                 "input_tokens_limit_exceeded", param=param, rid=rid)
        if track and replicas:
            # users pinned to one server (llm.json "user_nodes": {username: node id}) only use that server's copy of a
            # model; models it doesn't serve are unaffected
            pin = (lf.get("user_nodes") or {}).get(who["username"])
            if pin and any(r["node"] == pin for r in replicas):
                replicas = [r for r in replicas if r["node"] == pin]
            elif len(replicas) > 1:
                # load balancing turned off for this model (llm.json "lb_off": {model: node}): only that server's copy,
                # unless it isn't running, so the API keeps answering
                only = (lf.get("lb_off") or {}).get(replicas[0]["model"])
                chosen = [r for r in replicas if r["node"] == only]
                if chosen and llm_state(chosen[0]["id"])["state"] == "ready":
                    replicas = chosen
            # never send a request to a copy whose context (max_len) is too small for it
            if n_in is not None:
                fit = [r for r in replicas if n_in <= int(r.get("max_len") or 0)]
                if not fit:
                    top = max(int(r.get("max_len") or 0) for r in replicas)
                    param = "messages" if "messages" in payload else "prompt" if "prompt" in payload else "input"
                    return oai_error(400, f"This request has about {n_in:,} input tokens. The model `{model}` accepts up to "
                                          f"{top:,} here. Shorten the input.", "context_length_exceeded", param=param, rid=rid)
                replicas = fit
        tokens = n_in if n_in is not None else lb_estimate_tokens(payload, len(body)) if track else 0
        conv = lb_conversation(who, payload) if track else None
        gated, qwait = False, 0.0
        if track:                                          # the key's requests-at-once limit: wait for its turn
            try:
                qwait = await key_gate_acquire(who, request)
                gated = True
            except KeyQueueFull:
                return oai_error(429, f"This API key already has {KEY_QUEUE_MAX} requests waiting. Wait for some to finish, "
                                      "or ask a GPU Hub admin to raise how many requests the key may run at once.",
                                 "rate_limit_exceeded", rid=rid)
            except KeyQueueTimeout:
                return oai_error(429, f"This request waited {KEY_QUEUE_WAIT_MAX // 60} minutes for its turn: the key's earlier "
                                      f"requests are still running. Retry later, send fewer requests at once, or ask a GPU Hub "
                                      "admin to raise how many requests the key may run at once.", "rate_limit_exceeded", rid=rid)
            except KeyClientGone:
                return web.Response(status=499)
        request["qwait"] = qwait
        bk = lb_pick(replicas, conv, tokens)
        if not bk:
            if gated:
                key_gate_release(who["key_id"])
            return oai_error(503, f"The model `{model or (replicas[0]['model'] if replicas else '')}` is not running right now. "
                                  "Ask a GPU Hub admin to start it, then retry.", rid=rid)
        t0, status, tried, held = time.time(), 502, [], True
        # usage: token counts from the answer; sent: bytes reached the caller (no retry after that);
        # prefilled: the first answer bytes arrived (prompt read); broke: the server connection broke mid-answer
        box = request["lb"] = dict(usage=None, sent=False, prefilled=False, broke=False)
        try:
            while True:
                tried.append(bk["id"])
                send = body
                if isinstance(payload, dict) and payload.get("model") not in (None, bk["model"]):
                    send = json.dumps({**payload, "model": bk["model"]}).encode()     # an alias: the server knows its own name
                retry_reason = None
                try:
                    base = await loop.run_in_executor(None, llm_upstream, bk)
                except Exception as e:
                    base, retry_reason = None, f"Couldn't open the connection: {e}"
                if base:
                    headers = {"Authorization": f"Bearer {key}", "Accept": request.headers.get("Accept", "*/*")}
                    if request.headers.get("Content-Type"):
                        headers["Content-Type"] = request.headers["Content-Type"]
                    qs = request.rel_url.raw_query_string
                    url = base + inner + (f"?{qs}" if qs else "")
                    try:
                        async with request.app["client"].request(request.method, url, headers=headers, data=send or None,
                                                                 allow_redirects=False) as r:
                            status = r.status
                            if status in (502, 503, 504) and len(tried) < 2 and lb_has_other(replicas, tried):
                                retry_reason = f"answered {status}"
                                await r.read()
                            else:
                                out = await relay(request, r, bk, rid, inner, track, client_usage, tokens)
                                if box["broke"]:
                                    status = 502
                                return out
                    except aiohttp.ClientConnectorError as e:
                        retry_reason = f"Couldn't connect: {e}"
                    except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError) as e:
                        if box["sent"]:                         # bytes already reached the caller: can't retry
                            raise
                        retry_reason = f"Connection dropped before answering: {type(e).__name__}"
                # this replica failed before the caller saw anything: take it out and try another one, once
                await loop.run_in_executor(None, lb_fail, bk["id"], f"{NODE_BY_ID[bk['node']]['label']}: {retry_reason}")
                lb_done(bk["id"], 0 if box["prefilled"] else tokens)
                held = False
                nxt = lb_pick(replicas, conv, tokens, exclude=tried) if len(tried) < 2 else None
                if not nxt:
                    status = 502 if status not in (503, 504) else status
                    return oai_error(503 if status == 503 else 502,
                                     "Bad gateway. The model server can't be reached." if status != 503 else
                                     f"The model `{bk['model']}` is not running right now. Ask a GPU Hub admin to start it, "
                                     "then retry.", rid=rid)
                print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] LLM API {rid} retried on {nxt['id']} after {bk['id']} {retry_reason}",
                      file=sys.stderr, flush=True)
                bk, held = nxt, True
                box.update(sent=False, prefilled=False)
        except aiohttp.ClientError as e:
            if request.transport is None or request.transport.is_closing():
                status = 499                               # the caller hung up while the answer was being sent to it
                raise asyncio.CancelledError() from e
            status = 502
            print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] LLM API {rid} user={who['username']} {endpoint} via {bk['id']} failed after "
                  f"{time.time() - t0:.0f} s: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            if not box["sent"]:
                return oai_error(502, "Bad gateway. The connection to the model server broke; please retry.", rid=rid)
            raise
        except (asyncio.CancelledError, ConnectionResetError):
            status = 499                                   # client went away mid-response
            raise
        finally:
            if gated:
                key_gate_release(who["key_id"])
            if held:
                lb_done(bk["id"], 0 if box["prefilled"] else tokens)
                if status < 500:
                    lb_ok(bk["id"])
            if track:
                loop.run_in_executor(None, llm_record, who, endpoint, model, box["usage"], status, (time.time() - t0) * 1000,
                                     stream, bk["node"], qwait * 1000)

    async def relay(request, r, bk, rid, inner, track, client_usage, tokens):
        """Pass the model server's answer through to the caller, noting progress in request["lb"]."""
        box = request["lb"]
        out = web.StreamResponse(status=r.status, reason=r.reason)
        ctype = r.headers.get("Content-Type", "application/json")
        out.headers["Content-Type"] = ctype
        out.headers["X-Accel-Buffering"] = "no"
        out.headers["x-request-id"] = rid
        out.headers["x-gpuhub-replica"] = bk["node"]
        out.headers["x-gpuhub-queue-wait-ms"] = str(int(request.get("qwait", 0) * 1000))
        if "text/event-stream" not in ctype:
            data = await r.read()
            if r.status >= 400:
                data = oai_normalize(r.status, data, request.method, inner)
                out.headers["Content-Type"] = "application/json"
            out.content_length = len(data)
            box["sent"] = True
            await out.prepare(request)
            await out.write(data)
            if track and r.status < 400:
                try:
                    box["usage"] = json.loads(data).get("usage")
                except (ValueError, AttributeError):
                    pass
            await out.write_eof()
            return out
        out.headers["Cache-Control"] = "no-cache"
        box["sent"] = True
        await out.prepare(request)
        buf = b""
        chunks = r.content.iter_any().__aiter__()
        while True:
            try:
                chunk = await chunks.__anext__()
            except StopAsyncIteration:
                break
            except aiohttp.ClientError as e:              # the server went away mid-answer: end the stream here
                box["broke"] = True
                lb_fail(bk["id"], f"{NODE_BY_ID[bk['node']]['label']}: connection broke mid-answer ({type(e).__name__})")
                print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] LLM API {rid} via {bk['id']}: stream broke: {type(e).__name__}: {e}",
                      file=sys.stderr, flush=True)
                break
            if not box["prefilled"]:
                box["prefilled"] = True                    # first bytes: the prompt has been read (prefill done)
                lb_prefilled(bk["id"], tokens)
            buf += chunk
            while b"\n\n" in buf:
                ev, buf = buf.split(b"\n\n", 1)
                keep = True
                for line in ev.split(b"\n"):
                    if not line.startswith(b"data:"):
                        continue
                    d = line[5:].strip()
                    if not d or d == b"[DONE]":
                        continue
                    try:
                        obj = json.loads(d)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    resp = obj.get("response")
                    u = obj.get("usage") or (resp.get("usage") if isinstance(resp, dict) else None)
                    if u:
                        box["usage"] = u
                        if not client_usage and not obj.get("choices"):
                            keep = False          # the usage-only chunk we asked for on the client's behalf
                if keep:
                    await out.write(ev + b"\n\n")
        if buf:
            await out.write(buf)
        await out.write_eof()
        return out

    async def forward(request, sess, url, headers):
        body = request.content if request.body_exists else None
        try:
            async with sess.request(request.method, url, headers=headers, data=body, allow_redirects=False) as r:
                out = web.StreamResponse(status=r.status, reason=r.reason)
                for k, v in r.headers.items():
                    if k.lower() not in HOP:
                        out.headers.add(k, v)
                if r.headers.get("Content-Length"):
                    out.content_length = int(r.headers["Content-Length"])
                await out.prepare(request)
                async for chunk in r.content.iter_any():
                    await out.write(chunk)
                await out.write_eof()
                return out
        except aiohttp.ClientConnectionError:
            return web.Response(status=502, text="The service isn't responding. It may still be starting.")

    async def make_app():
        a = web.Application(client_max_size=0)
        a.router.add_route("*", "/{tail:.*}", handler)

        async def ctx(app_):
            app_["client"] = aiohttp.ClientSession(auto_decompress=False, timeout=aiohttp.ClientTimeout(total=None, sock_connect=10),
                                                   cookie_jar=aiohttp.DummyCookieJar())
            yield
            await app_["client"].close()
        a.cleanup_ctx.append(ctx)

        async def close_tunnels(app_):
            with _tun_lock:
                for p, _ in list(_tunnels.values()):
                    p.terminate()
                _tunnels.clear()
        a.on_cleanup.append(close_tunnels)
        return a

    # on SIGTERM, wait up to 10 minutes for running requests (long LLM answers) before stopping
    web.run_app(make_app(), host=host, port=port, print=None, access_log=None, handle_signals=True, shutdown_timeout=600)


# ---------------------------------------------------------------- static
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


# ---------------------------------------------------------------- cli
def flask_keeper(port):
    """Run Flask on the internal port and start it again if it ever stops (it once exited silently, leaving
    the public port answering 502). Every exit is logged with its reason."""
    import traceback
    while True:
        started = time.time()
        try:
            app.run(host="127.0.0.1", port=port, threaded=True, use_reloader=False)
            reason = "returned without an error"
        except BaseException as e:                         # includes SystemExit / KeyboardInterrupt in this thread
            reason = f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] internal web server stopped after {time.time() - started:.0f} s "
              f"({reason}); restarting in 3 s", file=sys.stderr, flush=True)
        try:
            audit("system", "portal_restart", f"internal web server stopped: {reason.splitlines()[0][:150]}")
        except Exception:
            pass
        time.sleep(3)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8095)
    s.add_argument("--internal-port", type=int, default=18095, help="Flask, bound to 127.0.0.1")
    a = sub.add_parser("create-admin")
    a.add_argument("username")
    lc = sub.add_parser("llm", help="start or stop the LLM API model (same as the buttons in LLM API)")
    lc.add_argument("action", choices=["start", "stop"])
    lc.add_argument("id", nargs="?", help="backend id from data/llm.json (default: the first)")
    args = ap.parse_args()
    init_db()
    llm_hourly_backfill()
    llm_cost_backfill()
    if args.cmd == "llm":
        try:
            (llm_start if args.action == "start" else llm_stop)(args.id or llm_backends()[0]["id"], "cli")
        except ValueError as e:
            sys.exit(str(e))
        print(f"LLM API model: {args.action} requested. The portal shows its state under LLM API.")
        return
    if args.cmd == "create-admin":
        pw = os.environ.get("GPUHUB_ADMIN_PASSWORD") or getpass.getpass("Password: ")
        if len(pw) < 8:
            sys.exit("Password must be at least 8 characters")
        ex("""INSERT INTO users(username,password_hash,role,status,created) VALUES(?,?,'admin','active',?)
              ON CONFLICT(username) DO UPDATE SET password_hash=excluded.password_hash, role='admin', status='active'""",
           (args.username.lower(), generate_password_hash(pw), time.time()))
        ex("UPDATE users SET pw_changed=? WHERE username=?", (time.time(), args.username.lower()))   # signs out old sessions
        print(f"Admin '{args.username}' ready.")
        return
    threading.Thread(target=sampler_loop, daemon=True).start()
    threading.Thread(target=reconcile_loop, daemon=True).start()
    threading.Thread(target=session_loop, daemon=True).start()
    threading.Thread(target=llm_loop, daemon=True).start()
    threading.Thread(target=health_loop, daemon=True).start()
    threading.Thread(target=lib_loop, daemon=True).start()
    threading.Thread(target=lb_health_loop, daemon=True).start()
    WORKSPACES.mkdir(parents=True, exist_ok=True)
    # Flask serves the portal on an internal port; the proxy on the public port routes /s/<id>/ to
    # JupyterLab sessions (with websockets) and everything else to Flask.
    for pr in psutil.process_iter(["pid", "ppid", "cmdline", "username"]):    # tunnels orphaned by an earlier portal
        cl = pr.info.get("cmdline") or []
        if pr.info.get("ppid") == 1 and cl[:2] == ["ssh", "-N"] and "ExitOnForwardFailure=yes" in cl and pr.info.get("username") == PORTAL_OS_USER:
            try:
                pr.terminate()
            except psutil.Error:
                pass
    threading.Thread(target=flask_keeper, args=(args.internal_port,), daemon=True).start()
    run_proxy(args.host, args.port, args.internal_port)


if __name__ == "__main__":
    main()
