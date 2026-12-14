"""The notices WebSocket (``/api/notices``), for the Android app's watch in the background.

Lighter than the state's: only notices and the activity, so that a phone in a pocket
keeps it open all night. The owner's only; a ping after ``KEEPALIVE`` seconds of
silence lets the app tell a dead connection (the box gone) from a quiet night.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from nocs.api.auth import REVOKED, Sockets, identity
from nocs.api.schemas import (
    Notice,
    NoticeMessage,
    NoticesHello,
    NoticesServerMessage,
    NoticesStatusMessage,
    PingMessage,
)
from nocs.notices import Activity, NoticeService
from nocs.notices import Notice as Told

log = logging.getLogger(__name__)

KEEPALIVE = 20.0
HELLO_TIMEOUT = 2.0
AGAIN_AFTER_BOOT = timedelta(minutes=10)
"""After nocsd restarted, the notices of its new life not older than this are sent
again: what happened while the app could not connect."""


def notices_router(
    notices: Callable[[], NoticeService], sockets: Sockets, now: Callable[[], datetime]
) -> APIRouter:
    router = APIRouter()

    @router.websocket("/api/notices")
    async def stream(websocket: WebSocket) -> None:  # pyright: ignore[reportUnusedFunction]
        who = identity(websocket)
        # Not a page: the box's Host card counts the app's page, not its watch.
        with sockets.track(who, page=False) as revoked:
            await websocket.accept()
            hello = NoticesHello()
            try:
                with anyio.move_on_after(HELLO_TIMEOUT):
                    hello = NoticesHello.model_validate_json(await websocket.receive_text())
            except ValidationError:
                pass
            except WebSocketDisconnect:
                return
            await _stream(websocket, notices(), hello, revoked, now)

    return router


async def _stream(
    websocket: WebSocket,
    service: NoticeService,
    hello: NoticesHello,
    revoked: anyio.Event,
    now: Callable[[], datetime],
) -> None:
    subscription = service.subscribe()

    async def send(message: NoticesServerMessage) -> None:
        await websocket.send_text(message.model_dump_json())

    def status(activity: frozenset[Activity]) -> NoticesStatusMessage:
        return NoticesStatusMessage(boot=service.boot, activity=sorted(a.value for a in activity))

    async def sender() -> None:
        await send(status(service.activity))
        if hello.boot == service.boot:
            # No notice of this boot yet: nothing missed (not all of them again).
            missed = service.recent(hello.after) if hello.after is not None else []
        elif hello.boot is not None:
            since = now() - AGAIN_AFTER_BOOT
            missed = [n for n in service.recent() if n.time >= since]
        else:
            missed = []
        last = 0
        for notice in missed:
            await send(_message(notice))
            last = notice.id
        while True:
            update = None
            with anyio.move_on_after(KEEPALIVE):
                update = await subscription.get()
            if update is None:
                await send(PingMessage())
            elif isinstance(update, frozenset):
                await send(status(update))
            elif update.id > last:
                await send(_message(update))
                last = update.id

    try:
        async with anyio.create_task_group() as group:

            async def receiver() -> None:
                with contextlib.suppress(WebSocketDisconnect):
                    while True:
                        await websocket.receive_text()
                group.cancel_scope.cancel()

            async def watcher() -> None:
                await revoked.wait()
                group.cancel_scope.cancel()

            group.start_soon(sender)
            group.start_soon(receiver)
            group.start_soon(watcher)
    except* WebSocketDisconnect:
        pass
    except* Exception as errors:
        log.warning("notices websocket closed with error: %r", errors.exceptions)
    finally:
        subscription.close()
    if revoked.is_set():
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            await websocket.close(REVOKED, "revoked")


def _message(notice: Told) -> NoticeMessage:
    return NoticeMessage(notice=Notice.model_validate(notice.wire()))
