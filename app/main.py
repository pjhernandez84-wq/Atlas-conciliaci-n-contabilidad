"""Atlas accounting: minimal local authentication and company-scoping prototype."""
import hashlib
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError
from fastapi import FastAPI, HTTPException, Request, Response, Depends
from pydantic import BaseModel

DB_PATH = os.getenv("ATLAS_DB_PATH", "atlas.db")
COOKIE_SECURE = os.getenv("ATLAS_COOKIE_SECURE", "true").strip().lower() not in ("false", "0", "no", "off")
SESSION_TTL = 8 * 3600
MAX_FAILED_LOGINS = 5
FAILED_LOGIN_WINDOW = 15 * 60
ph = PasswordHasher()
# Hash ficticio: se verifica cuando el email no existe para que el tiempo de
# respuesta no revele qué emails están registrados.
DUMMY_HASH = ph.hash(secrets.token_urlsafe(32))
logger = logging.getLogger("atlas")


@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield


app = FastAPI(title="Atlas Contabilidad (prototipo)", lifespan=lifespan)


@contextmanager
def db():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


def purge_expired_sessions(con):
    con.execute("DELETE FROM sessions WHERE expires_at<=?", (int(time.time()),))


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS companies (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS memberships (user_id INTEGER NOT NULL REFERENCES users(id), company_id INTEGER NOT NULL REFERENCES companies(id), role TEXT NOT NULL CHECK(role IN ('admin','accountant','viewer')), PRIMARY KEY(user_id,company_id));
        CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires_at INTEGER NOT NULL);
        """)
        purge_expired_sessions(con)
        users_count = con.execute("SELECT count(*) FROM users").fetchone()[0]
        email = os.getenv("ATLAS_BOOTSTRAP_EMAIL", "").strip().lower()
        password = os.getenv("ATLAS_BOOTSTRAP_PASSWORD", "")
        if users_count > 0:
            return
        if not email and not password:
            logger.warning("No hay usuarios y no se ha configurado ATLAS_BOOTSTRAP_EMAIL/ATLAS_BOOTSTRAP_PASSWORD: nadie podrá iniciar sesión.")
            return
        if not email:
            raise RuntimeError("Falta ATLAS_BOOTSTRAP_EMAIL para crear el primer usuario.")
        if len(password) < 16:
            raise RuntimeError("ATLAS_BOOTSTRAP_PASSWORD debe tener 16 caracteres o más.")
        con.execute("INSERT INTO users (email,password_hash) VALUES (?,?)", (email, ph.hash(password)))
        logger.info("Usuario inicial creado: %s", email)


class Credentials(BaseModel):
    email: str
    password: str


class LoginLimiter:
    """Limita intentos fallidos por IP y por email (en memoria; un solo proceso)."""

    def __init__(self, max_failures: int, window: int):
        self.max_failures = max_failures
        self.window = window
        self._failures = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key, now):
        attempts = self._failures[key]
        while attempts and attempts[0] <= now - self.window:
            attempts.popleft()
        if not attempts:
            del self._failures[key]
        return attempts

    def blocked(self, *keys) -> bool:
        now = time.monotonic()
        with self._lock:
            return any(len(self._prune(k, now)) >= self.max_failures for k in keys)

    def fail(self, *keys):
        now = time.monotonic()
        with self._lock:
            for k in keys:
                self._failures[k].append(now)

    def reset(self, *keys):
        with self._lock:
            for k in keys:
                self._failures.pop(k, None)


login_limiter = LoginLimiter(MAX_FAILED_LOGINS, FAILED_LOGIN_WINDOW)


def token_digest(token: str):
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(request: Request):
    token = request.cookies.get("atlas_session")
    if not token:
        raise HTTPException(401, "No autenticado")
    with db() as con:
        user = con.execute("""SELECT u.id,u.email FROM sessions s JOIN users u ON u.id=s.user_id
            WHERE s.token_hash=? AND s.expires_at>?""", (token_digest(token), int(time.time()))).fetchone()
    if not user:
        raise HTTPException(401, "Sesión no válida o caducada")
    return dict(user)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/auth/login")
def login(credentials: Credentials, request: Request, response: Response):
    email = credentials.email.strip().lower()
    keys = (f"ip:{request.client.host if request.client else 'unknown'}", f"email:{email}")
    if login_limiter.blocked(*keys):
        raise HTTPException(429, "Demasiados intentos fallidos. Inténtalo más tarde.")
    with db() as con:
        row = con.execute("SELECT id,password_hash FROM users WHERE email=?", (email,)).fetchone()
        try:
            # Siempre se verifica un hash, exista o no el usuario.
            valid = ph.verify(row["password_hash"] if row else DUMMY_HASH, credentials.password) and bool(row)
        except (VerifyMismatchError, VerificationError):
            valid = False
        if not valid:
            login_limiter.fail(*keys)
            raise HTTPException(401, "Credenciales incorrectas")
        login_limiter.reset(f"email:{email}")
        if ph.check_needs_rehash(row["password_hash"]):
            con.execute("UPDATE users SET password_hash=? WHERE id=?", (ph.hash(credentials.password), row["id"]))
        purge_expired_sessions(con)
        token = secrets.token_urlsafe(48)
        con.execute("INSERT INTO sessions VALUES (?,?,?)", (token_digest(token), row["id"], int(time.time()) + SESSION_TTL))
    response.set_cookie("atlas_session", token, max_age=SESSION_TTL, httponly=True, secure=COOKIE_SECURE, samesite="strict", path="/")
    return {"message": "Sesión iniciada"}


@app.get("/auth/me")
def me(user=Depends(current_user)):
    return user


@app.post("/auth/logout")
def logout(request: Request, response: Response, user=Depends(current_user)):
    token = request.cookies.get("atlas_session")
    with db() as con:
        con.execute("DELETE FROM sessions WHERE token_hash=?", (token_digest(token),))
    response.delete_cookie("atlas_session", path="/", secure=COOKIE_SECURE, httponly=True, samesite="strict")
    return {"message": "Sesión cerrada"}


@app.get("/companies")
def companies(user=Depends(current_user)):
    with db() as con:
        rows = con.execute("""SELECT c.id,c.name,m.role FROM companies c JOIN memberships m ON m.company_id=c.id
            WHERE m.user_id=? ORDER BY c.name""", (user["id"],)).fetchall()
    return [dict(row) for row in rows]
