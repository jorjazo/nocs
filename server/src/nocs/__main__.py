"""nocsd entry point: ``uv run nocsd`` or ``python -m nocs``."""

import asyncio
import logging
import os
import signal
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import cast

import uvicorn

from nocs.api import create_app
from nocs.config import Settings
from nocs.logs import log_to_thread


def _stop(signum: int, frame: FrameType | None) -> None:
    raise SystemExit(0)


def unix_listener(path: Path) -> socket.socket | None:
    """The socket Tailscale brings HTTPS requests to, for this user and root only;
    ``None`` if it cannot be made: NOCS works without it."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_mask = os.umask(0o177)
    try:
        path.unlink(missing_ok=True)
        listener.bind(str(path))
    except OSError as e:
        listener.close()
        logging.getLogger("nocs").warning("no HTTPS through Tailscale: %s: %s", path, e)
        return None
    finally:
        os.umask(old_mask)
    return listener


class Server(uvicorn.Server):
    """uvicorn, which listens on one address, with another listener beside it."""

    def __init__(self, config: uvicorn.Config, beside: socket.socket | None) -> None:
        super().__init__(config)
        self._beside = beside

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self._beside is None or not self.started:
            return
        loop = asyncio.get_running_loop()

        def protocol() -> asyncio.Protocol:
            # As uvicorn makes its own; asyncio.Protocol, its type, takes no arguments.
            make = cast(Callable[..., asyncio.Protocol], self.config.http_protocol_class)
            return make(
                config=self.config,
                server_state=self.server_state,
                app_state=self.lifespan.state,
                _loop=loop,
            )

        # Closed with the others at shutdown.
        self.servers.append(await loop.create_unix_server(protocol, sock=self._beside))


def main() -> None:
    settings = Settings()
    # uvicorn stops on SIGINT and SIGTERM, then raises the signal again under the
    # handler it found. Python's own would end nocsd there and then, before the log
    # thread writes its last records and before multiprocessing's exit handlers
    # unlink the imaging worker's semaphores: this one ends it normally.
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    # uvicorn's loggers get no handlers of their own (log_config=None): their
    # records, the access log's too, reach the root logger's queue.
    with log_to_thread(settings.log_level):
        path = settings.tailscale_socket
        https = unix_listener(path) if path is not None else None
        if https is None:
            settings = settings.model_copy(update={"tailscale_socket": None})
        config = uvicorn.Config(
            create_app(settings),
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level,
            log_config=None,
            # The client's address is the connection's: Tailscale pairing trusts it, and
            # an X-Forwarded-For from a local process (or a proxy passing one on) must
            # not make it a node of the tailnet.
            proxy_headers=False,
        )
        server = Server(config, beside=https)
        server.run()
        if not server.started:
            sys.exit(3)  # as uvicorn.run does


if __name__ == "__main__":
    main()
