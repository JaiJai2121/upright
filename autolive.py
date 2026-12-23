"""Persistent Auto Live subscriptions for Upright's single ASGI process."""
import asyncio
import logging
import shutil
import time
from dataclasses import dataclass

import tiktok

log = logging.getLogger("upright.auto")
CHECK_SECONDS = 60
MAX_NAMES = 30
FREE_TO_START = 1024**3
FREE_TO_STOP = 512 * 1024**2


@dataclass
class Watch:
    name: str
    paused: bool = False
    skip_room: str = ""
    status: str = "Waiting to check"
    checked: float = 0
    due: float = 0
    failures: int = 0


class AutoLive:
    def __init__(self, access, active, starting, limit, folder, start, stop):
        self.access, self.active, self.starting = access, active, starting
        self.limit, self.folder = limit, folder
        self.start, self.stop = start, stop
        self.items = {}
        self.jobs = {}
        self.closing = False
        self.low = False

    def open(self):
        self.closing = False
        db = self.access.db
        db.execute("""CREATE TABLE IF NOT EXISTS auto_live (
            name TEXT PRIMARY KEY COLLATE NOCASE, paused INTEGER NOT NULL DEFAULT 0,
            skip_room TEXT NOT NULL DEFAULT '')""")
        self.items = {name: Watch(name, bool(paused), skip)
                      for name, paused, skip in db.execute("SELECT name,paused,skip_room FROM auto_live")}
        self.runner = asyncio.create_task(self.run())

    async def close(self):
        self.closing = True
        await self.runner
        # Cancel lookups, but let an in-flight ffmpeg launch register for shutdown.
        for key, task in self.jobs.items():
            if key not in self.starting:
                task.cancel()
        await asyncio.gather(*list(self.jobs.values()), return_exceptions=True)
        self.jobs.clear()

    def add(self, name, actor):
        key = name.lower()
        if key in self.items:
            return False
        if len(self.items) >= MAX_NAMES:
            raise ValueError("Auto Live is full. Ask the owner to remove a name.")
        self.access.db.execute("INSERT INTO auto_live(name) VALUES (?)", (key,))
        self.items[key] = Watch(key)
        self.access.log(actor, "Added @" + key + " to Auto Live")
        return True

    def change(self, key, action, actor):
        w = self.items.get(key)
        if not w:
            raise ValueError("That username is no longer on the list.")
        if action == "remove":
            self.access.db.execute("DELETE FROM auto_live WHERE name=?", (key,))
            del self.items[key]
        elif action in ("pause", "resume"):
            paused = action == "pause"
            self.access.db.execute("UPDATE auto_live SET paused=? WHERE name=?", (paused, key))
            self.items[key] = Watch(key, paused, w.skip_room)
        else:
            raise ValueError("Unknown watchlist action.")
        self.access.log(actor, "Auto Live " + action + " @" + key)
        # Pausing or removing changes future checks. Stop is a separate control.

    def skip(self, key, room):
        w = self.items.get(key)
        if w and room:
            self.access.db.execute("UPDATE auto_live SET skip_room=? WHERE name=?", (str(room), key))
            w.skip_room = str(room)

    def finished(self, key, session, saved):
        w = self.items.get(key)
        if not w or self.closing:
            return
        # A user stop is remembered at the time of the click. A dropped
        # stream, time limit, low disk or server restart should be retried.
        if saved and not session.stopping and session.rec.returncode == 0 and not session.rec.max_seconds:
            self.skip(key, session.info.room_id)
        w.status = "Waiting for next live" if w.skip_room == str(session.info.room_id) else "Rechecking soon"
        w.due = time.monotonic() + (CHECK_SECONDS if w.status == "Waiting for next live" else 15)

    def snapshot(self):
        rows = []
        for w in self.items.values():
            s = self.active.get(w.name)
            state = w.status
            if w.paused:
                state = "Paused"
            elif s:
                state = "Saving" if s.stopping else "Recording"
            elif w.name in self.starting:
                state = "Starting"
            elif self.low:
                state = "Low disk space"
            rows.append(dict(name=w.name, state=state, paused=w.paused, checked=w.checked))
        return dict(rows=rows, limit=MAX_NAMES, interval=CHECK_SECONDS, low=self.low)

    def ready(self, w):
        return (not self.closing and self.items.get(w.name) is w and not w.paused
                and w.name not in self.active and w.name not in self.starting)

    def full(self):
        return len(self.active) + len(self.starting) >= self.limit

    async def check(self, w):
        delay = CHECK_SECONDS
        w.status = "Checking"
        try:
            info = await tiktok.fetch_live(w.name, None)
            if not self.ready(w):
                return
            if str(info.room_id) == w.skip_room:
                w.status = "Waiting for next live"
                return
            if self.full():
                w.status, delay = "Waiting for a slot", 10
                return
            # Limit background probing independently of manual recording.
            async with self.probe:
                if not self.ready(w):
                    return
                await tiktok.probe_streams(info.streams)
            choice = tiktok.choose(info.streams, "skip")
            if not self.ready(w):
                return
            if self.full():
                w.status, delay = "Waiting for a slot", 10
                return
            if shutil.disk_usage(self.folder).free < FREE_TO_START:
                w.status = "Low disk space"
                return
            # No await between capacity check and reserving the slot.
            self.starting.add(w.name)
            try:
                await self.start(w.name, info, choice, "Auto Live", True)
            finally:
                self.starting.discard(w.name)
            w.status = "Recording"
            w.failures = 0
        except tiktok.NotLive:
            w.status, w.failures = "Offline", 0
        except tiktok.NoPortraitStream:
            w.status, w.failures = "Landscape only · skipped", 0
        except Exception as exc:
            w.failures = min(5, w.failures + 1)
            delay = min(600, CHECK_SECONDS * 2**(w.failures-1))
            w.status = "Unavailable · retrying"
            log.warning("Auto Live check failed for %s (%s)", w.name, type(exc).__name__)
        finally:
            w.checked = time.time()
            w.due = time.monotonic() + delay

    async def run(self):
        self.probe = asyncio.Semaphore(1)
        while not self.closing:
            try:
                for key, task in list(self.jobs.items()):
                    if task.done():
                        del self.jobs[key]
                        task.result()
                free = shutil.disk_usage(self.folder).free
                self.low = free < FREE_TO_START
                if free < FREE_TO_STOP:
                    for s in list(self.active.values()):
                        if s.automatic and not s.stopping:
                            self.access.log("Auto Live", "Low storage, saving @" + s.rec.username)
                            self.stop(s)
                if not self.low and len(self.jobs) < 2:
                    now = time.monotonic()
                    due = [w for w in self.items.values()
                           if self.ready(w) and w.name not in self.jobs and w.due <= now]
                    if due:
                        w = min(due, key=lambda item: item.due)
                        self.jobs[w.name] = asyncio.create_task(self.check(w))
            except Exception:
                log.exception("Auto Live scheduler will retry")
            await asyncio.sleep(1)
