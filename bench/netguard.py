"""Deny network access inside benchmark processes (pure stdlib).

``bench/_guard/sitecustomize.py`` calls :func:`install` so the worker and any
Python child it spawns (for example a ``pytest`` run through ``run_command``)
refuse every non-local connection and every name lookup. Each denied attempt
is appended to the file named by ``BENCH_NET_LOG`` so the parent can count
them. AF_UNIX stays usable because asyncio needs it for its self-pipe.
"""

from __future__ import annotations

import json
import os
import socket
from typing import Any

_INSTALLED = False


class NetworkDeniedError(OSError):
    """Raised for any attempted network access while the guard is installed."""


def _record(kind: str, target: str) -> None:
    path = os.environ.get("BENCH_NET_LOG")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"kind": kind, "target": target, "pid": os.getpid()}) + "\n")
        except OSError:
            pass


def _deny(kind: str, target: Any) -> NetworkDeniedError:
    text = repr(target)[:200]
    _record(kind, text)
    return NetworkDeniedError(f"network access denied by benchmark guard: {kind} {text}")


def installed() -> bool:
    return _INSTALLED


def install() -> None:
    """Patch the socket module. Idempotent."""
    global _INSTALLED
    if _INSTALLED:
        return
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def connect(self: socket.socket, address: Any) -> None:
        if self.family == socket.AF_UNIX:
            original_connect(self, address)
            return
        raise _deny("connect", address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        if self.family == socket.AF_UNIX:
            return original_connect_ex(self, address)
        raise _deny("connect_ex", address)

    def sendto(self: socket.socket, *args: Any) -> int:
        raise _deny("sendto", args[-1] if args else "")

    def lookup(*args: Any, **kwargs: Any) -> Any:
        raise _deny("dns", args[0] if args else "")

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        raise _deny("create_connection", address)

    socket.socket.connect = connect  # type: ignore[method-assign,assignment]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign,assignment]
    socket.socket.sendto = sendto  # type: ignore[method-assign,assignment]
    socket.getaddrinfo = lookup
    socket.gethostbyname = lookup
    socket.gethostbyname_ex = lookup
    socket.create_connection = create_connection
    _INSTALLED = True
