"""Upright's single-process session store and persistent owner controls."""
import asyncio
import hashlib
import logging
import os
import re
import secrets
import sqlite3
import time
from collections import deque
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

def derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=3,
                          maxmem=64*1024*1024, dklen=32)


class Access:
    def __init__(self, directory: Path, guest, local):
        self.owner = os.getenv("ADMIN_PASSWORD", "")
        self.guest = guest
        self.local = local
        self.cookie = "upright" if local else "__Host-upright"
        self.sessions = {}
        self.failures = deque(maxlen=100)
        self.lock = asyncio.Lock()
        self.path = directory / ".upright-data" / "control.sqlite"
        self.db = None
        self.version = 0

    def open(self):
        if self.db is not None:
            return
        self.path.parent.mkdir(exist_ok=True, parents=True)
        db = sqlite3.connect(self.path, timeout=2, isolation_level=None)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS history (at REAL, who TEXT, action TEXT);
            CREATE TABLE IF NOT EXISTS archive (item TEXT PRIMARY KEY, at REAL);
            CREATE TABLE IF NOT EXISTS password (id INTEGER PRIMARY KEY, salt BLOB, digest BLOB);
        """)
        self.db = db

    def log(self, who, action):
        try:
            self.db.execute("INSERT INTO history VALUES (?,?,?)", (time.time(), who, action))
            self.db.execute("DELETE FROM history WHERE rowid <= (SELECT max(rowid)-1000 FROM history)")
        except sqlite3.Error:
            logging.exception("Unable to save activity")

    def archived(self):
        return {row[0] for row in self.db.execute("SELECT item FROM archive")}

    def is_hidden(self, name):
        return bool(self.db.execute("SELECT 1 FROM archive WHERE item=?", (name,)).fetchone())

    def current(self, token):
        s = self.sessions.get(token)
        now = time.time()
        if s and (now-s["seen"] > 3600 or now-s["start"] > 86400):
            self.sessions.pop(token, None)
            return None
        return s

    def valid(self, request):
        return self.current(request.cookies.get(self.cookie)) is request.state.user

    async def guest_matches(self, password):
        row = self.db.execute("SELECT salt,digest FROM password WHERE id=1").fetchone()
        if row:
            return secrets.compare_digest(await asyncio.to_thread(derive, password, row[0]), row[1])
        return bool(self.guest) and secrets.compare_digest(password.encode(), self.guest.encode())

    async def login(self, request):
        data = await payload(request)
        password = data.get("password")
        owner = data.get("role") == "owner"
        name = "Owner" if owner else data.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,28}", name) or (
            not owner and name.lower() in {"admin", "owner", "system"}):
            return error("Choose a short name using letters, numbers, dots, dashes or underscores.")
        if not isinstance(password, str) or not 1 <= len(password) <= 256:
            return error("Enter your password.")
        client = request.client.host if request.client else "unknown"
        async with self.lock:
            now = time.time()
            while self.failures and now-self.failures[0][0] > 60:
                self.failures.popleft()
            if len(self.failures) >= 80 or sum(ip==client for _,ip in self.failures) >= 10:
                return error("Too many attempts. Try again in a minute.", 429)
            if owner:
                ok = (len(self.owner) >= 15 and self.owner != self.guest and
                      secrets.compare_digest(password.encode(), self.owner.encode()) and
                      not await self.guest_matches(password))
            else:
                ok = await self.guest_matches(password)
            if not ok:
                self.failures.append((now, client))
                return error("Sign-in failed. Check the role and password.", 401)
            for key in list(self.sessions):
                self.current(key)
            if len(self.sessions) >= 500 and not owner:
                return error("Too many sessions. Ask the owner to sign out guests.", 429)
            self.sessions.pop(request.cookies.get(self.cookie), None)
            token = secrets.token_urlsafe(32)
            sid = secrets.token_hex(6)
            self.sessions[token] = dict(id=sid, owner=owner, name=name, seen=now, start=now,
                                        label=f"{name} · {sid[:6]}")
            self.log(self.sessions[token]["label"], "Signed in")
        response = JSONResponse({"ok": True})
        response.set_cookie(self.cookie, token, httponly=True, secure=not self.local, samesite="lax", path="/")
        return response

    async def logout(self, request):
        self.sessions.pop(request.cookies.get(self.cookie), None)
        self.log(request.state.user["label"], "Signed out")
        response = JSONResponse({"ok": True})
        response.delete_cookie(self.cookie, path="/", secure=not self.local, httponly=True)
        return response

    async def panel(self, request):
        now = time.time()
        users = []
        for token in list(self.sessions):
            s = self.current(token)
            if s:
                users.append({**{k:v for k,v in s.items() if not k.startswith("_")},
                              "online":now-s["seen"] < 15, "me":s is request.state.user})
        history = list(self.db.execute("SELECT at,who,action FROM history ORDER BY rowid DESC LIMIT 1000"))
        return JSONResponse({"users":users, "history":history})

    def revoke(self, me, target):
        count = 0
        for key, s in list(self.sessions.items()):
            if s is not me and (s["id"] == target or (target=="guests" and not s["owner"])):
                del self.sessions[key]
                self.log(me["label"], "Signed out " + s["label"])
                count += 1
        return count

    async def kick(self, request):
        data = await payload(request)
        async with self.lock:
            if not self.valid(request):
                return error("Sign in again.", 401)
            return JSONResponse({"count":self.revoke(request.state.user, data.get("id"))})

    async def password(self, request):
        value = (await payload(request)).get("password")
        if not isinstance(value, str) or not 15 <= len(value.strip()) <= 256 or len(value)>256 or value == self.owner:
            return error("Use 15–256 characters and a different password from the owner.")
        async with self.lock:
            if await self.guest_matches(value):
                return error("Choose a new guest password.")
            salt = secrets.token_bytes(16)
            digest = await asyncio.to_thread(derive, value, salt)
            if not self.valid(request):
                return error("Sign in again.", 401)
            self.db.execute("INSERT OR REPLACE INTO password VALUES (1,?,?)", (salt, digest))
            self.revoke(request.state.user, "guests")
            self.log(request.state.user["label"], "Changed guest password")
        return JSONResponse({"ok": True})

    def routes(self):
        return [Route("/api/login", self.login, methods=["POST"]),
                Route("/api/logout", self.logout, methods=["POST"]),
                Route("/api/owner", self.panel),
                Route("/api/owner/kick", self.kick, methods=["POST"]),
                Route("/api/owner/password", self.password, methods=["POST"])]


def error(message, status=400):
    return JSONResponse({"error": message}, status_code=status)


async def payload(request):
    try:
        if int(request.headers.get("content-length", "0")) > 4096:
            return {}
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


class Gate:
    def __init__(self, app, access):
        self.app, self.ac = app, access

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope,receive,send)
        ac = self.ac
        req = Request(scope)
        path = scope["path"]
        token = req.cookies.get(ac.cookie)
        user = ac.current(token)
        if user:
            user["seen"] = time.time()
        req.state.user = user
        public = path in {"/login", "/api/login", "/static/login.js", "/static/style.css", "/static/favicon.svg"}
        route = self.app
        if req.method == "DELETE":
            route = error("Deletion is disabled.", 403)
        elif req.method not in {"HEAD","GET"} and req.headers.get("x-upright") != "1":
            route = error("Use the Upright app.", 403)
        elif not public and not user:
            route = RedirectResponse("/login", 303) if path == "/" else error("Sign in again.", 401)
        elif path.startswith("/api/owner") and not user["owner"]:
            route = error("Owner access required.", 403)
        elif path == "/login" and user:
            route = RedirectResponse("/", 303)

        async def secure(message):
            if message["type"] == "http.response.start":
                headers = [(k,v) for k,v in message.get("headers",[]) if k.lower()!=b"cache-control"]
                message["headers"] = headers + [
                    (b"cache-control", b"private, no-store"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"content-security-policy", b"default-src 'self'; img-src 'self' https:; style-src 'self' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")]
            elif (message["type"] == "http.response.body" and path.startswith("/files/")
                  and user and ac.current(token) is not user):
                raise OSError("Session ended during transfer")
            await send(message)
        await route(scope,receive,secure)
