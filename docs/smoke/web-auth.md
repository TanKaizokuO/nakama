# Web session auth smoke test

Date: 2026-12-08. Issue: #8. Base: `origin/main` (2df405b).

## Setup

- Server started the documented way, `uv run nakama_kun web --port 18765`, from an empty temporary directory (so all relative data paths landed there). The BGE-M3 model loaded at startup; the port answered once loading finished.
- Probed with `curl` against `http://127.0.0.1:18765`. No agent task was submitted, so no model calls were made.
- The sign-in code and session id were read from the log and the cookie jar by script and never printed or recorded. The server process group was killed afterwards, and the port was confirmed closed.

## Results

| Check | Expected | Observed | Result |
| :--- | :--- | :--- | :--- |
| (a) Printed login URL | No `?token=` or other credential | `http://127.0.0.1:18765/`; no `token=` anywhere in the log | PASS |
| (b) One-time code | Accepted once, rejected on reuse | First `POST /api/session` returned 204; second with the same code returned 401 | PASS |
| (c) Cookie flags | `HttpOnly`, `SameSite=Strict` | `Set-Cookie: nakama_session=...; HttpOnly; Max-Age=43200; Path=/; SameSite=strict` (no `Secure` over plain loopback HTTP, as designed) | PASS |
| (d) Foreign origin | Rejected | WebSocket upgrade with `Origin: http://evil.example` and a valid cookie: 403. POST with a foreign `Origin`: 403. Foreign `Host`: 403 | PASS |
| (e) Served JS | No `localStorage` use for auth | `/app.js` and `/` contain no `localStorage` or `sessionStorage`, and no `token=` | PASS |

## Extra observations

- `GET /api/status` returned 200 with the cookie and 401 without it.
- WebSocket upgrade with the correct `Origin` and cookie returned 101. With the correct `Origin` but no cookie, or with a cookie but no `Origin`, it returned 403.
- Responses carried no `Access-Control-*` headers, even for a foreign `Origin`.
- Not covered here: the TLS path (`Secure` cookie), a real browser session, and expiry timing (covered by unit tests).
