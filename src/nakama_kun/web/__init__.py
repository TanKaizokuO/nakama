from __future__ import annotations

import threading
import time
import webbrowser

import uvicorn
from loguru import logger

from nakama_kun.web.app import app
from nakama_kun.web.auth import LOOPBACK_HOSTS, loopback_allowed_hosts, session_manager
from nakama_kun.web.service_wiring import get_web_context


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def run_web_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    workspace_root: str | None = None,
    ssl_certfile: str | None = None,
    ssl_keyfile: str | None = None,
) -> None:
    """Launch the dashboard on a clean URL and print a one-time bootstrap code.

    Non-loopback binds are refused unless TLS is configured, so the session cookie
    is never sent in clear text over a network.
    """
    tls = bool(ssl_certfile and ssl_keyfile)
    loopback = host in LOOPBACK_HOSTS
    if not loopback and not tls:
        raise SystemExit(
            f"Refusing to serve the web dashboard on non-loopback host {host!r} without TLS. "
            "Bind to 127.0.0.1, or pass --ssl-certfile and --ssl-keyfile."
        )

    if loopback:
        session_manager.configure_allowed_hosts(loopback_allowed_hosts(port))
    else:
        session_manager.configure_allowed_hosts({f"{_url_host(host)}:{port}"})
    bootstrap_code = session_manager.reset()

    context = get_web_context(workspace_root)
    scheme = "https" if tls else "http"
    # The URL carries no credential: no query string, no fragment.
    url = f"{scheme}://{_url_host(host)}:{port}/"
    wildcard = host in {"0.0.0.0", "::"}

    print("\n" + "═" * 70)
    print(" 🤖 nakama_kun Web Interface is starting up...")
    print(f" 📁 Workspace Root: {context.workspace_root}")
    print(f" 🔌 Server Endpoint: {url}")
    print("\n 🔗 Open the dashboard:")
    print(f"    \033[1;36m{url}\033[0m")
    print("\n 🔑 One-time sign-in code (paste it when the dashboard asks;")
    print(f"    valid once, for {int(session_manager.bootstrap_ttl // 60)} minutes):")
    print(f"    \033[1;33m{bootstrap_code}\033[0m")
    print("═" * 70 + "\n")

    def open_browser_delayed() -> None:
        try:
            time.sleep(1.0)
            webbrowser.open(url)
        except Exception as e:
            logger.warning(f"Failed to auto-open browser: {e}")

    if not wildcard:
        thread = threading.Thread(target=open_browser_delayed, daemon=True)
        thread.start()

    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info",
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
    )
