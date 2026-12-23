"""Upright: a small web app that records TikTok lives, vertical layout only.

Run:  python app.py   then open http://localhost:8000
"""
from __future__ import annotations

import asyncio
from access import Access, Gate
import collections
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

try:
    import uvicorn
    from dotenv import load_dotenv
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    from starlette.requests import Request
    from starlette.responses import FileResponse, JSONResponse, Response
    from starlette.routing import Route

    import autolive
    import recorder
    import tiktok
except ImportError as e:
    sys.exit(f"Missing a dependency ({e}). Run: pip install -r requirements.txt")

load_dotenv()
log = logging.getLogger("upright")


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        sys.exit(f"{name} in .env must be a whole number.")


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR
HOST = os.getenv("HOST", "127.0.0.1").strip()
PORT = env_int("PORT", 8000)
RECORD_DIR = Path(os.getenv("RECORD_DIR", "recordings")).resolve()
MAX_CONCURRENT = env_int("MAX_CONCURRENT", 3)
MAX_RECORD_SECONDS = env_int("MAX_RECORD_SECONDS", 0)  # 0 = until the live ends
LANDSCAPE_FALLBACK = os.getenv("LANDSCAPE_FALLBACK", "skip").strip().lower()  # skip | crop
SESSIONID = os.getenv("TIKTOK_SESSIONID") or None
PASSWORD = os.getenv("APP_PASSWORD") or ""
DEBUG_DUMP = os.getenv("DEBUG_DUMP", "0") == "1"
DEBUG_DIR = BASE_DIR / "debug"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}

access = Access(RECORD_DIR, PASSWORD, HOST in LOOPBACK)
PREVIEW_DIR = Path(tempfile.mkdtemp(prefix="upright-previews-"))
BOOT = secrets.token_hex(4)  # lets the page notice a server restart

MEDIA_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}\.(mp4|mkv|jpg)$")
MEDIA_TYPES = {".mp4": "video/mp4", ".mkv": "video/x-matroska", ".jpg": "image/jpeg"}


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------
@dataclass
class Session:
    rec: recorder.Recording
    info: tiktok.LiveInfo
    choice: tiktok.Choice
    actor: str = "System"
    automatic: bool = False
    stopping: bool = False
    task: asyncio.Task | None = None
    stop_task: asyncio.Task | None = None


active: dict[str, Session] = {}  # keyed by lowercase username
starting: set[str] = set()
events: collections.deque[dict] = collections.deque(maxlen=20)
_event_id = 0


def push_event(kind: str, username: str, message: str, file: str | None = None) -> None:
    global _event_id
    _event_id += 1
    events.append({"id": _event_id, "kind": kind, "username": username, "message": message, "file": file})


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse({"error": exc.message}, status_code=exc.status)


def guard(request: Request) -> None:
    """State-changing calls must carry a custom header. Other websites can't add one
    to a request aimed at this app without a CORS preflight, which we never allow."""
    if request.headers.get("x-upright") != "1":
        raise ApiError(403, "Open the app in your browser and use it from there.")


async def read_json(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        data = None
    if not isinstance(data, dict):
        raise ApiError(400, 'Send JSON like {"username": "testuser"}.')
    return data


def fmt_clock(sec: int) -> str:
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def safe_url(url: str | None) -> str | None:
    return url if isinstance(url, str) and url.startswith("https://") else None


def clean_name(data: dict) -> str:
    try:
        return tiktok.clean_username(str(data.get("username", "")))
    except ValueError as e:
        raise ApiError(422, str(e))


def session_json(s: Session) -> dict:
    r, c = s.rec, s.choice
    return {
        "username": r.username,
        "title": s.info.title,
        "cover": safe_url(s.info.cover_url),
        "viewers": s.info.viewers,
        "seconds": int(r.duration),
        "stopping": s.stopping,
        "automatic": s.automatic,
        "preview": bool(r.preview_path and r.preview_path.exists()),
        "layout": {"cropped": c.crop, "width": c.stream.width, "height": c.stream.height, "format": c.stream.kind},
        "watch_url": f"https://www.tiktok.com/@{r.username}/live",
    }


def dump_debug(info: tiktok.LiveInfo) -> None:
    """Save the room info (URL tokens removed) so a live's stream layouts can be inspected."""
    DEBUG_DIR.mkdir(exist_ok=True)
    text = json.dumps(info.raw, indent=2, ensure_ascii=False)
    text = re.sub(r"\?[^\s\"\\]*", "?<removed>", text)
    path = DEBUG_DIR / f"{info.username}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(text, encoding="utf-8")
    log.info("wrote %s", path)


async def resolve(name: str) -> tiktok.LiveInfo:
    info = await tiktok.fetch_live(name, SESSIONID)
    if DEBUG_DUMP:
        dump_debug(info)
    await tiktok.probe_streams(info.streams)
    return info


# --------------------------------------------------------------------------
# recording lifecycle
# --------------------------------------------------------------------------
async def finish(key: str, s: Session) -> None:
    """Runs in the background until ffmpeg ends, then files the result."""
    rec = s.rec
    path: Path | None = None
    try:
        path = await rec.wait()
    except Exception:
        log.exception("recording of %s failed while finishing", rec.username)
    seconds = int(rec.duration)

    if path:
        try:
            meta = {
                "title": s.info.title,
                "seconds": seconds,
                "layout": session_json(s)["layout"],
                "finished": time.time(),
            }
            path.with_suffix(".json").write_text(json.dumps(meta), encoding="utf-8")
            if rec.preview_path and rec.preview_path.exists():
                shutil.copyfile(rec.preview_path, path.with_suffix(".jpg"))
        except OSError:
            log.exception("couldn't write details next to %s", path)

    access.log(s.actor, "Saved " + path.name if path else "No usable video for @" + rec.username)
    access.version += 1
    active.pop(key, None)
    try:
        auto.finished(key, s, path is not None)
    except Exception:
        log.exception("Auto Live could not update @%s after recording", key)
    if rec.preview_path:
        rec.preview_path.unlink(missing_ok=True)

    if path is None:
        detail = rec.tail_text()
        push_event("error", rec.username, f"The recording of @{rec.username} ended with no usable video."
                   + (f" ffmpeg said: {detail.splitlines()[-1]}" if detail else ""))
    elif rec.returncode not in (0, None) and not s.stopping:
        push_event("error", rec.username,
                   f"The connection to @{rec.username} dropped. Saved what was captured ({fmt_clock(seconds)}).",
                   path.name)
    else:
        push_event("done", rec.username, f"Saved @{rec.username}'s recording ({fmt_clock(seconds)}).", path.name)


# --------------------------------------------------------------------------
# library
# --------------------------------------------------------------------------
def busy_paths() -> set[Path]:
    out: set[Path] = set()
    for s in active.values():
        out |= {s.rec.raw_path.resolve(), s.rec.final_path.resolve()}
    return out


def read_meta(media: Path) -> dict:
    try:
        data = json.loads(media.with_suffix(".json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def list_library() -> list[dict]:
    items: list[dict] = []
    if not RECORD_DIR.exists():
        return items
    busy = busy_paths()
    for user_dir in RECORD_DIR.iterdir():
        if user_dir.is_symlink() or not user_dir.is_dir() or not tiktok.USERNAME_RE.match(user_dir.name):
            continue
        for f in user_dir.iterdir():
            if f.is_symlink() or not f.is_file() or f.suffix not in (".mp4", ".mkv") or f.resolve() in busy:
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            meta = read_meta(f)
            items.append({
                "username": user_dir.name,
                "name": f.name,
                "size": st.st_size,
                "modified": st.st_mtime,
                "seconds": meta.get("seconds"),
                "title": meta.get("title") or "",
                "playable": f.suffix == ".mp4",
                "thumb": f.with_suffix(".jpg").exists(),
            })
    items.sort(key=lambda i: i["modified"], reverse=True)
    return items


def media_path(username: str, name: str) -> Path | None:
    """Resolve a file inside RECORD_DIR, or None if the request is anything else."""
    if username in {".", ".."} or not tiktok.USERNAME_RE.fullmatch(username) or not MEDIA_RE.fullmatch(name):
        return None
    path = (RECORD_DIR / username / name).resolve()
    if path != RECORD_DIR / username / name or not path.is_relative_to(RECORD_DIR) or not path.is_file() or path in busy_paths():
        return None
    return path


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------
async def index(request: Request) -> Response:
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


async def asset(request):
    name = request.path_params["name"]
    if name not in {"app.js", "style.css", "login.js", "favicon.svg"}:
        return Response(status_code=404)
    return FileResponse(STATIC_DIR / name)


async def login_page(request):
    return FileResponse(STATIC_DIR / "login.html")


async def api_status(request: Request) -> Response:
    return JSONResponse({
        "boot": BOOT,
        "version": access.version,
        "who": request.state.user["label"],
        "owner": request.state.user["owner"],
        "limit": MAX_CONCURRENT,
        "auto": auto.snapshot(),
        "active": [session_json(s) for s in active.values()],
        "events": list(events),
    })


async def api_check(request: Request) -> Response:
    """Look the user up and report what layouts their live offers, without recording."""
    guard(request)
    name = clean_name(await read_json(request))
    access.log(request.state.user["label"], "Checked @" + name)
    try:
        info = await resolve(name)
    except tiktok.NotLive as e:
        return JSONResponse({"live": False, "username": name, "message": str(e)})
    except tiktok.TikTokError as e:
        raise ApiError(502, str(e))
    except Exception:
        log.exception("check of %s failed", name)
        raise ApiError(500, "Something went wrong looking that user up. Check the app's console for details.")

    try:
        choice = tiktok.choose(info.streams, LANDSCAPE_FALLBACK)
        plan = {"mode": "crop" if choice.crop else "vertical",
                "width": choice.stream.width, "height": choice.stream.height}
    except tiktok.TikTokError as e:  # includes NoPortraitStream
        plan = {"mode": "none", "message": str(e)}

    sizes: dict[tuple[int, int], int] = collections.Counter(
        (s.width, s.height) for s in info.streams if s.width and s.height
    )
    layouts = [
        {"width": w, "height": h, "vertical": h > w, "variants": n}
        for (w, h), n in sorted(sizes.items(), key=lambda kv: kv[0][0] * kv[0][1], reverse=True)
    ]
    return JSONResponse({
        "live": True,
        "username": name,
        "title": info.title,
        "viewers": info.viewers,
        "cover": safe_url(info.cover_url),
        "layouts": layouts,
        "plan": plan,
    })


async def launch(name, info, choice, actor, automatic=False):
    """The caller reserves a slot in starting before entering this function."""
    key = name.lower()
    rec = recorder.Recording(
        name, choice.stream, choice.crop, RECORD_DIR, MAX_RECORD_SECONDS,
        preview_path=PREVIEW_DIR / f"{key}.jpg",
    )
    await rec.start()
    sess = Session(rec, info, choice, actor=actor, automatic=automatic)
    active[key] = sess
    sess.task = asyncio.create_task(finish(key, sess))
    access.log(actor, "Started @" + name)
    return sess


def stop_session(sess):
    if not sess.stopping:
        sess.stopping = True
        sess.stop_task = asyncio.create_task(sess.rec.stop())


auto = autolive.AutoLive(access, active, starting, MAX_CONCURRENT, RECORD_DIR, launch, stop_session)


async def api_watch(request: Request) -> Response:
    guard(request)
    data = await read_json(request)
    if not isinstance(data.get("username"), str):
        raise ApiError(422, "Enter a TikTok username.")
    name = clean_name(data).lower()
    if not access.valid(request):
        raise ApiError(401, "Sign in again.")
    user = request.state.user
    try:
        if request.url.path == "/api/watch":
            added = auto.add(name, user["label"])
            return JSONResponse({"username": name, "added": added, "paused": auto.items[name].paused})
        if not user["owner"]:
            raise ApiError(403, "Owner access required.")
        auto.change(name, data.get("action"), user["label"])
        return JSONResponse({"ok": True})
    except ValueError as exc:
        raise ApiError(409, str(exc))


async def api_rec(request: Request) -> Response:
    guard(request)
    name = clean_name(await read_json(request))
    key = name.lower()
    if key in active or key in starting:
        raise ApiError(409, f"Already recording @{name}.")
    if len(active) + len(starting) >= MAX_CONCURRENT:
        raise ApiError(429, f"Already recording {MAX_CONCURRENT} lives at once. Stop one to start another.")

    actor = request.state.user["label"]
    starting.add(key)
    try:
        info = await resolve(name)
        choice = tiktok.choose(info.streams, LANDSCAPE_FALLBACK)
        if not access.valid(request):
            raise ApiError(401, "Sign in again.")
        sess = await launch(name, info, choice, actor)
    except ApiError:
        raise
    except tiktok.NotLive as e:
        raise ApiError(404, str(e))
    except tiktok.NoPortraitStream as e:
        raise ApiError(422, str(e))
    except (tiktok.TikTokError, recorder.RecorderError) as e:
        raise ApiError(502, str(e))
    except Exception:
        log.exception("couldn't start recording %s", name)
        raise ApiError(500, "Something went wrong starting that recording. Check the app's console for details.")
    finally:
        starting.discard(key)

    return JSONResponse(session_json(sess), status_code=201)


async def api_stop(request: Request) -> Response:
    guard(request)
    sess = active.get(request.path_params["username"].lower())
    if sess is None:
        raise ApiError(404, "That recording already finished.")
    if sess.automatic and not request.state.user["owner"]:
        raise ApiError(403, "Only the owner can stop Auto Live recordings.")
    if not sess.stopping:
        auto.skip(sess.rec.username.lower(), sess.info.room_id)
        access.log(request.state.user["label"], "Stopped @" + sess.rec.username)
        stop_session(sess)
    return JSONResponse({"ok": True}, status_code=202)


async def api_preview(request: Request) -> Response:
    sess = active.get(request.path_params["username"].lower())
    path = sess.rec.preview_path if sess else None
    try:
        data = path.read_bytes() if path else b""
    except OSError:
        data = b""
    if not data:
        return Response(status_code=404)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


async def api_library(request: Request) -> Response:
    hidden = access.archived()
    items = []
    for item in list_library():
        archived = item["username"] + "/" + item["name"] in hidden
        if archived and not request.state.user["owner"]:
            continue
        items.append({**item, "archived": archived})
    disk = shutil.disk_usage(RECORD_DIR)
    return JSONResponse({"items": items, "free": disk.free if request.state.user["owner"] else None})


async def archive(request):
    guard(request)
    data = await read_json(request)
    if not request.state.user["owner"] or not access.valid(request):
        raise ApiError(403, "Owner access required.")
    path = media_path(request.path_params["username"], request.path_params["name"])
    if not path or path.suffix not in {".mp4",".mkv"} or type(data.get("archive")) is not bool:
        raise ApiError(400, "Select an existing recording.")
    item = path.relative_to(RECORD_DIR).as_posix()
    if data["archive"]:
        access.db.execute("INSERT OR IGNORE INTO archive VALUES (?,?)", (item, time.time()))
    else:
        access.db.execute("DELETE FROM archive WHERE item=?", (item,))
    access.log(request.state.user["label"], ("Archived " if data["archive"] else "Restored ") + item)
    access.version += 1
    return JSONResponse({"ok": True})


async def file_get(request: Request) -> Response:
    path = media_path(request.path_params["username"], request.path_params["name"])
    if path is None:
        return Response("Not found", status_code=404)
    download = request.query_params.get("download") == "1"
    item = path.relative_to(RECORD_DIR).as_posix()
    media = Path(item).with_suffix("").as_posix()
    if not request.state.user["owner"] and (access.is_hidden(item) or
            (path.suffix == ".jpg" and any(access.is_hidden(media + ext) for ext in (".mp4", ".mkv")))):
        return Response(status_code=404)
    if request.method == "GET" and path.suffix != ".jpg":
        user = request.state.user
        action = ("Requested download of " if download else "Opened ") + item
        if user.get("_last_file") != action or time.time() - user.get("_at",0) > 60:
            access.log(user["label"], action)
            user.update(_last_file=action, _at=time.time())
    return FileResponse(
        path,
        media_type=MEDIA_TYPES.get(path.suffix),
        filename=path.name if download else None,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@asynccontextmanager
async def lifespan(app: Starlette):
    access.open()
    auto.open()
    yield
    await auto.close()
    # Ctrl+C: let ffmpeg finish each file properly so nothing is lost.
    sessions = list(active.values())
    await asyncio.gather(*(s.rec.stop() for s in sessions), return_exceptions=True)
    tasks = [s.task for s in sessions if s.task]
    if tasks:
        await asyncio.wait(tasks, timeout=30)
    shutil.rmtree(PREVIEW_DIR, ignore_errors=True)
    access.db.close()
    access.db = None
    access.sessions.clear()


def build_app():
    # Only named assets are served from the project root.
    middleware = [Middleware(Gate, access=access)]
    if HOST in LOOPBACK:  # blocks DNS-rebinding tricks against the local app
        middleware.insert(0, Middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"]))
    starlette_app = Starlette(
        routes=[
            *access.routes(),
            Route("/login", login_page),
            Route("/", index),
            Route("/api/status", api_status),
            Route("/api/check", api_check, methods=["POST"]),
            Route("/api/watch", api_watch, methods=["POST"]),
            Route("/api/owner/watch", api_watch, methods=["POST"]),
            Route("/api/rec", api_rec, methods=["POST"]),
            Route("/api/stop/{username}", api_stop, methods=["POST"]),
            Route("/api/preview/{username}", api_preview),
            Route("/api/library", api_library),
            Route("/api/owner/archive/{username}/{name}", archive, methods=["POST"]),
            Route("/files/{username}/{name}", file_get),
            Route("/static/{name}", asset),
        ],
        middleware=middleware,
        exception_handlers={ApiError: api_error_handler},
        lifespan=lifespan,
    )
    return starlette_app


app = build_app()


def main() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            sys.exit(f"{tool} was not found on PATH. Install ffmpeg first (https://ffmpeg.org/download.html).")
    if LANDSCAPE_FALLBACK not in ("skip", "crop"):
        sys.exit("LANDSCAPE_FALLBACK in .env must be 'skip' or 'crop'.")
    if not PASSWORD:
        sys.exit("Set APP_PASSWORD in .env first.")
    RECORD_DIR.mkdir(parents=True, exist_ok=True)
    shown = "localhost" if HOST in LOOPBACK else HOST
    print(f"\n  Upright is running. Open  http://{shown}:{PORT}\n  Press Ctrl+C to stop (active recordings are saved first).\n")
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
