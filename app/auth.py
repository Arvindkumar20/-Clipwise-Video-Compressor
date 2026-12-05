"""Small SQLite-backed accounts, sessions, and email OTP helpers."""
import hashlib
import hmac
import os
import secrets
import sqlite3
import smtplib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "clipwise.sqlite3"


def load_env_file():
    env_path = BASE_DIR / ".env"
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


load_env_file()


def now():
    return datetime.now(timezone.utc)


def timestamp(value=None):
    return (value or now()).isoformat()


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.executescript("""
        PRAGMA journal_mode = WAL;
        CREATE TABLE IF NOT EXISTS users (
          id TEXT PRIMARY KEY, username TEXT NOT NULL COLLATE NOCASE UNIQUE,
          email TEXT NOT NULL COLLATE NOCASE UNIQUE, password_hash TEXT NOT NULL,
          email_verified INTEGER NOT NULL DEFAULT 0, profile_picture TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          expires_at TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS email_otps (
          user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          purpose TEXT NOT NULL, target TEXT NOT NULL, code_hash TEXT NOT NULL,
          expires_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
          PRIMARY KEY (user_id, purpose)
        );
        CREATE TABLE IF NOT EXISTS auth_throttle (
          throttle_key TEXT PRIMARY KEY, failures INTEGER NOT NULL,
          window_started TEXT NOT NULL, blocked_until TEXT
        );
        CREATE TABLE IF NOT EXISTS jobs (
          file_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          original_filename TEXT NOT NULL, original_size INTEGER NOT NULL,
          compressed_size INTEGER NOT NULL, crf INTEGER NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS image_jobs (
          image_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          original_filename TEXT NOT NULL, output_filename TEXT NOT NULL, output_format TEXT NOT NULL,
          original_size INTEGER NOT NULL, output_size INTEGER NOT NULL,
          original_width INTEGER NOT NULL, original_height INTEGER NOT NULL,
          output_width INTEGER NOT NULL, output_height INTEGER NOT NULL, quality INTEGER NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS jobs_user_created ON jobs(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS image_jobs_user_created ON image_jobs(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
        """)


def password_hash(password):
    salt = secrets.token_bytes(16)
    value = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${value.hex()}"


def check_password(password, stored):
    try:
        algorithm, salt_hex, digest_hex = stored.split("$")
        if algorithm != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def otp_hash(user_id, purpose, code):
    secret = os.getenv("OTP_PEPPER")
    if not secret:
        raise RuntimeError("OTP_PEPPER must be configured before sending verification codes.")
    return hmac.new(secret.encode(), f"{user_id}:{purpose}:{code}".encode(), hashlib.sha256).hexdigest()


def send_otp_email(address, code, purpose):
    host = os.getenv("SMTP_HOST")
    sender = os.getenv("SMTP_FROM")
    if not host or not sender:
        raise RuntimeError("Email delivery is not configured. Set SMTP_HOST and SMTP_FROM first.")
    port = int(os.getenv("SMTP_PORT", "587"))
    subject = "Verify your Clipwise account" if purpose == "verify_email" else "Confirm your Clipwise account change"
    action = {
        "verify_email": "verify your email address",
        "change_email": "confirm this new email address",
        "change_password": "confirm your password change",
    }.get(purpose, "confirm your request")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = address
    message.set_content(f"Use this one-time code to {action}: {code}\n\nIt expires in 10 minutes. If you did not request this, you can ignore this email.")
    use_ssl = os.getenv("SMTP_USE_SSL", "0").lower() in {"1", "true", "yes"}
    smtp_class = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    with smtp_class(host, port, timeout=15) as server:
        if not use_ssl and os.getenv("SMTP_STARTTLS", "1").lower() in {"1", "true", "yes"}:
            server.starttls()
        username, password = os.getenv("SMTP_USERNAME"), os.getenv("SMTP_PASSWORD")
        if username:
            server.login(username, password or "")
        server.send_message(message)


def create_otp(user_id, purpose, target):
    code = f"{secrets.randbelow(1_000_000):06d}"
    created = now()
    with db() as conn:
        previous = conn.execute("SELECT created_at FROM email_otps WHERE user_id=? AND purpose=?", (user_id, purpose)).fetchone()
        if previous and (created - datetime.fromisoformat(previous["created_at"])).total_seconds() < 60:
            raise RuntimeError("Please wait one minute before requesting another code.")
        conn.execute("""INSERT INTO email_otps(user_id,purpose,target,code_hash,expires_at,attempts,created_at)
          VALUES(?,?,?,?,?,0,?) ON CONFLICT(user_id,purpose) DO UPDATE SET
          target=excluded.target, code_hash=excluded.code_hash, expires_at=excluded.expires_at,
          attempts=0, created_at=excluded.created_at""",
          (user_id, purpose, target, otp_hash(user_id, purpose, code), timestamp(created + timedelta(minutes=10)), timestamp(created)))
    try:
        send_otp_email(target, code, purpose)
    except Exception:
        with db() as conn:
            conn.execute("DELETE FROM email_otps WHERE user_id=? AND purpose=?", (user_id, purpose))
        raise


def consume_otp(user_id, purpose, code, target=None):
    with db() as conn:
        row = conn.execute("SELECT * FROM email_otps WHERE user_id=? AND purpose=?", (user_id, purpose)).fetchone()
        if not row:
            return None
        if target is not None and row["target"].lower() != target.lower():
            return None
        if datetime.fromisoformat(row["expires_at"]) < now() or row["attempts"] >= 5:
            conn.execute("DELETE FROM email_otps WHERE user_id=? AND purpose=?", (user_id, purpose))
            return None
        expected = otp_hash(user_id, purpose, code)
        if not hmac.compare_digest(expected, row["code_hash"]):
            conn.execute("UPDATE email_otps SET attempts=attempts+1 WHERE user_id=? AND purpose=?", (user_id, purpose))
            return None
        conn.execute("DELETE FROM email_otps WHERE user_id=? AND purpose=?", (user_id, purpose))
        return dict(row)


def login_throttled(key):
    current = now()
    with db() as conn:
        row = conn.execute("SELECT * FROM auth_throttle WHERE throttle_key=?", (key,)).fetchone()
        if not row:
            return False
        if row["blocked_until"] and datetime.fromisoformat(row["blocked_until"]) > current:
            return True
        if (current - datetime.fromisoformat(row["window_started"])).total_seconds() > 900:
            conn.execute("DELETE FROM auth_throttle WHERE throttle_key=?", (key,))
            return False
        return row["failures"] >= 8


def record_login_failure(key):
    current = now()
    with db() as conn:
        row = conn.execute("SELECT * FROM auth_throttle WHERE throttle_key=?", (key,)).fetchone()
        if not row or (current - datetime.fromisoformat(row["window_started"])).total_seconds() > 900:
            conn.execute("INSERT INTO auth_throttle VALUES(?,?,?,NULL) ON CONFLICT(throttle_key) DO UPDATE SET failures=1,window_started=excluded.window_started,blocked_until=NULL", (key, 1, timestamp(current)))
            return
        failures = row["failures"] + 1
        blocked = timestamp(current + timedelta(minutes=15)) if failures >= 8 else None
        conn.execute("UPDATE auth_throttle SET failures=?,blocked_until=? WHERE throttle_key=?", (failures, blocked, key))


def clear_login_failures(key):
    with db() as conn:
        conn.execute("DELETE FROM auth_throttle WHERE throttle_key=?", (key,))


def new_session(user_id):
    token = secrets.token_urlsafe(32)
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (timestamp(),))
        conn.execute("INSERT INTO sessions VALUES(?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), user_id,
          timestamp(now() + timedelta(days=14)), timestamp()))
    return token


def get_session_user(token):
    if not token:
        return None
    hashed = hashlib.sha256(token.encode()).hexdigest()
    with db() as conn:
        row = conn.execute("""SELECT u.id,u.username,u.email,u.email_verified,u.profile_picture,u.created_at,
          (SELECT COUNT(*) FROM jobs j WHERE j.user_id=u.id) AS job_count
          FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires_at>?""",
          (hashed, timestamp())).fetchone()
        return dict(row) if row else None


def delete_session(token):
    if token:
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))
