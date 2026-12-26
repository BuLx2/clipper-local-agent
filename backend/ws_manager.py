"""
ws_manager.py
-------------
This is the "live console terminal" plumbing.

The core idea: any number of browser tabs can open a WebSocket to
/ws/logs. Meanwhile, background worker threads (running yt-dlp,
whisper, ffmpeg) need to emit log lines *from a different thread* than
the asyncio event loop that owns the WebSocket connections.

You cannot safely call `await websocket.send_json(...)` directly from a
background thread -- asyncio objects aren't thread-safe. The standard
fix is: the worker thread pushes a plain string onto a thread-safe
queue, and a single coroutine running on the event loop drains that
queue and does the actual `await send_json(...)` fan-out. That's what
`ConnectionManager.broadcast_from_thread` + the `log_broadcaster`
background task do below.
"""

import asyncio
import json
from typing import Set

from fastapi import WebSocket


class ConnectionManager:
    def __init__(self):
        # Set of currently-open WebSocket connections. A set (not a list)
        # because we only ever add/remove/iterate -- no need for ordering,
        # and removal is O(1).
        self.active_connections: Set[WebSocket] = set()
        # Thread-safe queue: workers (any thread) call `.put_nowait(...)`,
        # and a single asyncio task (on the event loop) calls `.get()`.
        # asyncio.Queue is safe for "put from any thread, get from the
        # loop" ONLY when we schedule the put via call_soon_threadsafe,
        # which is exactly what broadcast_from_thread does below.
        self.queue: asyncio.Queue = asyncio.Queue()
        self.loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop):
        """Called once at startup so background threads know which
        event loop to schedule their thread-safe callback on."""
        self.loop = loop

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.add(websocket)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.discard(websocket)

    async def _broadcast(self, message: dict):
        """Send `message` to every currently-connected client.
        Dead connections (client closed the tab) are pruned as we go."""
        dead = []
        payload = json.dumps(message)
        for connection in self.active_connections:
            try:
                await connection.send_text(payload)
            except Exception:
                dead.append(connection)
        for d in dead:
            self.disconnect(d)

    def broadcast_from_thread(self, message: dict):
        """
        Thread-safe entry point. Worker threads call THIS (never
        `_broadcast` directly). It hands the message to the event loop
        via `call_soon_threadsafe`, which is the one asyncio primitive
        explicitly designed to be called from outside the loop's own
        thread.
        """
        if self.loop is None:
            return
        self.loop.call_soon_threadsafe(self.queue.put_nowait, message)

    async def log_broadcaster(self):
        """
        Long-running coroutine (started once at app startup) that
        drains the queue forever and broadcasts each message. This is
        the single place where thread-submitted messages actually reach
        the WebSocket clients.
        """
        while True:
            message = await self.queue.get()
            await self._broadcast(message)


# Module-level singleton: one manager shared by the whole app.
# (For a single-process, single-machine tool, a module-level singleton
# is simpler and just as correct as dependency-injecting it everywhere.)
manager = ConnectionManager()
