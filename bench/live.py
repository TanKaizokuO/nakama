"""Live mode, parent side: preflight, spend cap and the OpenRouter relay.

The parent never imports the app. Each attempt still runs in ``bench.worker``
inside the replay sandbox (scrubbed environment, socket guard, network
namespace where available). The worker has no network and never sees the API
key: its provider writes each request to a Unix socket served by
:class:`Relay` in this process, which is the only code that talks to the
network, and only to :data:`OPENROUTER_BASE_URL`.

Spend is controlled here, across all attempts: before a call is sent the relay
reserves its worst-case cost (an upper bound on input tokens plus the pinned
output cap, at the highest pinned per-token price) and refuses the call if the
running estimate plus that reservation would pass ``--max-usd``. Every cost is
an estimate (OpenRouter's reported ``usage.cost``, else pinned per-token
pricing), never a bill. A call whose usage is unknown is charged its full
reservation and recorded as unknown, never as zero.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import difflib
import json
import os
import socketserver
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from bench import HARNESS_VERSION, LIVE_LABEL, MODE_LIVE, manifest, runner, scoring

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
KEY_ENV = "OPENROUTER_API_KEY"
DEFAULT_EFFORT = "max"
DEFAULT_MAX_OUTPUT_TOKENS = 16384
ABLATIONS = ("none", "early-stop-off", "verify-off")
LIVE_RESULTS = manifest.BENCH_DIR / "results" / "live"
STATUS_NOT_RUN_BUDGET = "not_run:budget"
STATUS_SPEND_CAP = "stopped:spend_cap"
REQUEST_TIMEOUT_S = 180.0
# Some models (anthropic/claude-haiku-5.5 among them) reject a conversation that
# ends with an assistant message ("does not support assistant message prefill"),
# with HTTP 400. The app's coder node sends the prior nodes' assistant messages
# last, so the relay appends this user turn, identically for every revision.
CONTINUE_TURN = {"role": "user", "content": "Continue."}
PAYLOAD_ADJUSTMENTS = {
    "trailing_assistant": "a request ending with an assistant message gets one user turn 'Continue.' appended",
}
# Per-message framing overhead added to the byte bound on input tokens.
MESSAGE_OVERHEAD_TOKENS = 64
REQUEST_OVERHEAD_TOKENS = 1024


class PreflightError(Exception):
    """A live run may not start; nothing was sent to the model."""


# ---------------------------------------------------------------------------
# Credentials (read in this process only, never printed or written)
# ---------------------------------------------------------------------------


def _main_checkout_env() -> Path | None:
    """``.env`` of the main checkout when the bench runs from a git worktree."""
    try:
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=runner.REPO_ROOT, check=True, capture_output=True, text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return Path(common).parent / ".env"


def load_api_key(env_file: Path | None = None) -> tuple[str, str]:
    """Return ``(key, source)``. ``source`` names where it came from, never the value."""
    value = os.environ.get(KEY_ENV, "").strip()
    if value:
        return value, f"environment: {KEY_ENV}"
    candidates = [env_file] if env_file is not None else [runner.REPO_ROOT / ".env", _main_checkout_env()]
    from dotenv import dotenv_values

    for path in candidates:
        if path is None or not path.is_file():
            continue
        found = (dotenv_values(path).get(KEY_ENV) or "").strip()
        if found:
            return found, f"env file: {path}"
    searched = ", ".join(str(p) for p in candidates if p is not None)
    raise PreflightError(f"{KEY_ENV} is not set in the environment or in {searched}")


# ---------------------------------------------------------------------------
# Model, pricing and pinned settings
# ---------------------------------------------------------------------------


def fetch_models(client: httpx.Client) -> list[dict[str, Any]]:
    """GET the public model list (free, unauthenticated)."""
    try:
        resp = client.get("/models")
    except httpx.HTTPError as exc:
        raise PreflightError(f"could not read the OpenRouter model list: {type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise PreflightError(f"OpenRouter model list returned HTTP {resp.status_code}")
    data = resp.json().get("data")
    if not isinstance(data, list):
        raise PreflightError("OpenRouter model list has no data array")
    return [m for m in data if isinstance(m, dict)]


def _price(raw: dict[str, Any], key: str) -> float:
    try:
        return float(raw.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


@dataclass(frozen=True)
class Pricing:
    """Per-token USD prices pinned from the model list (an estimate basis)."""

    raw: dict[str, Any]

    def tiers(self) -> list[dict[str, Any]]:
        return [self.raw, *[o for o in self.raw.get("overrides") or [] if isinstance(o, dict)]]

    def tier_for(self, prompt_tokens: int) -> dict[str, Any]:
        """The price tier that applies to a request with *prompt_tokens* input tokens."""
        chosen = self.raw
        for tier in self.raw.get("overrides") or []:
            if isinstance(tier, dict) and prompt_tokens >= int(tier.get("min_prompt_tokens") or 0):
                chosen = {**self.raw, **tier}
        return chosen

    def worst_case_usd(self, input_tokens_upper: int, output_tokens_upper: int) -> float:
        """Highest cost a call within these token bounds can be estimated at."""
        tier = self.tier_for(input_tokens_upper)
        in_price = max(
            _price(tier, "prompt"), _price(tier, "input_cache_write"), _price(tier, "input_cache_write_1h")
        )
        return (
            input_tokens_upper * in_price
            + output_tokens_upper * _price(tier, "completion")
            + _price(tier, "request")
        )

    def estimate_usd(self, prompt_tokens: int, completion_tokens: int) -> float:
        tier = self.tier_for(prompt_tokens)
        return (
            prompt_tokens * _price(tier, "prompt")
            + completion_tokens * _price(tier, "completion")
            + _price(tier, "request")
        )


def resolve_model(models: list[dict[str, Any]], model_id: str, effort: str) -> dict[str, Any]:
    """Pin the model entry, its pricing and the reasoning effort, or refuse."""
    by_id = {str(m.get("id")): m for m in models}
    entry = by_id.get(model_id)
    if entry is None:
        close = difflib.get_close_matches(model_id, sorted(by_id), n=5, cutoff=0.5)
        raise PreflightError(
            f"model {model_id!r} is not in the OpenRouter model list; closest ids: {close or 'none'}"
        )
    pricing = entry.get("pricing")
    if not isinstance(pricing, dict) or _price(pricing, "prompt") <= 0 or _price(pricing, "completion") <= 0:
        raise PreflightError(f"model {model_id!r} has no usable per-token pricing to pin")
    supported = list(entry.get("supported_parameters") or [])
    for needed in ("tools", "max_tokens"):
        if needed not in supported:
            raise PreflightError(f"model {model_id!r} does not support {needed!r}")
    reasoning = entry.get("reasoning") if isinstance(entry.get("reasoning"), dict) else {}
    if effort != "none":
        efforts = list((reasoning or {}).get("supported_efforts") or [])
        if "reasoning" not in supported or effort not in efforts:
            raise PreflightError(
                f"model {model_id!r} does not support reasoning effort {effort!r} "
                f"(supported: {efforts or 'none'})"
            )
    return {
        "id": model_id,
        "canonical_slug": entry.get("canonical_slug"),
        "pricing": pricing,
        "supported_parameters": supported,
        "reasoning": reasoning,
        "max_completion_tokens": (entry.get("top_provider") or {}).get("max_completion_tokens"),
    }


def pinned_settings(effort: str, max_output_tokens: int) -> dict[str, Any]:
    """Request settings added to every call, identical for every revision."""
    settings: dict[str, Any] = {
        "max_tokens": max_output_tokens,
        "usage": {"include": True},
        "provider": {"allow_fallbacks": False},
    }
    if effort != "none":
        settings["reasoning"] = {"effort": effort}
    return settings


# ---------------------------------------------------------------------------
# Spend cap
# ---------------------------------------------------------------------------


@dataclass
class SpendMeter:
    """Running estimated spend with reservations; thread-safe."""

    cap_usd: float
    spent_usd: float = 0.0
    reserved_usd: float = 0.0
    calls: int = 0
    calls_cost_unknown: int = 0
    refused: int = 0
    stopped: str | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reserve(self, worst_usd: float) -> bool:
        """Reserve *worst_usd*, or stop the run if that could pass the cap."""
        with self._lock:
            if self.stopped is not None:
                self.refused += 1
                return False
            if self.spent_usd + self.reserved_usd + worst_usd > self.cap_usd:
                self.refused += 1
                self.stopped = (
                    f"next call could cost up to ${worst_usd:.4f}; estimated spend "
                    f"${self.spent_usd:.4f} plus ${self.reserved_usd:.4f} in flight would pass "
                    f"the ${self.cap_usd:.2f} cap"
                )
                return False
            self.reserved_usd += worst_usd
            return True

    def settle(self, worst_usd: float, estimated_usd: float | None) -> None:
        """Replace a reservation with the call's estimate (unknown -> charge the reservation)."""
        with self._lock:
            self.reserved_usd = max(self.reserved_usd - worst_usd, 0.0)
            self.calls += 1
            if estimated_usd is None:
                self.calls_cost_unknown += 1
                self.spent_usd += worst_usd
            else:
                self.spent_usd += max(estimated_usd, 0.0)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "cap_usd": self.cap_usd,
                "estimated_spend_usd": round(self.spent_usd, 6),
                "calls": self.calls,
                "calls_cost_unknown_charged_at_reservation": self.calls_cost_unknown,
                "calls_refused": self.refused,
                "stopped": self.stopped,
            }


def input_tokens_upper(payload: dict[str, Any]) -> int:
    """Upper bound on input tokens: one token never spans less than one UTF-8 byte."""
    body = json.dumps(
        {"messages": payload.get("messages"), "tools": payload.get("tools")}, ensure_ascii=False
    ).encode("utf-8")
    return len(body) + MESSAGE_OVERHEAD_TOKENS * len(payload.get("messages") or []) + REQUEST_OVERHEAD_TOKENS


# ---------------------------------------------------------------------------
# Relay
# ---------------------------------------------------------------------------


def end_with_user_turn(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Append :data:`CONTINUE_TURN` when *messages* end with an assistant message.

    Benchmark-only request normalisation (the production provider is unchanged):
    without it every such call is a provider 400, not a model answer.
    """
    if messages and messages[-1].get("role") == "assistant":
        return [*messages, dict(CONTINUE_TURN)], True
    return messages, False


def _error_detail(data: Any) -> str:
    """OpenRouter's error message plus the upstream provider's own text, if any.

    "Provider returned error" alone is not diagnosable; the upstream reason is
    in ``error.metadata.raw``. Response bodies never carry request headers.
    """
    error = (data.get("error") or {}) if isinstance(data, dict) else {}
    if not isinstance(error, dict):
        return str(error)[:600]
    raw_meta = error.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    parts = [str(error.get("message") or "")]
    if meta.get("provider_name"):
        parts.append(f"provider={meta['provider_name']}")
    if meta.get("raw"):
        parts.append(f"raw={meta['raw']}")
    return " | ".join(p for p in parts if p)[:600]


class Relay:
    """Serves model calls for sandboxed workers over a Unix socket."""

    def __init__(
        self,
        socket_path: Path,
        client: httpx.Client,
        api_key: str,
        model: dict[str, Any],
        settings: dict[str, Any],
        meter: SpendMeter,
    ) -> None:
        self.socket_path = socket_path
        self._client = client
        self._key = api_key
        self._model = model
        self._settings = settings
        self._pricing = Pricing(model["pricing"])
        self.meter = meter
        relay = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                line = self.rfile.readline()
                try:
                    reply = relay.process(json.loads(line))
                except Exception as exc:  # never leak details such as headers
                    reply = {"error_kind": "relay", "detail": type(exc).__name__}
                self.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))

        self._server = socketserver.ThreadingUnixStreamServer(str(socket_path), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> Relay:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()

    def process(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = request.get("payload") or {}
        messages, adjusted = end_with_user_turn(list(payload.get("messages") or []))
        payload = {**payload, "messages": messages}
        max_out = int(self._settings["max_tokens"])
        cap = request.get("output_cap")
        if isinstance(cap, int) and cap > 0:
            max_out = min(max_out, cap)
        upper = input_tokens_upper(payload)
        worst = self._pricing.worst_case_usd(upper, max_out)
        if not self.meter.reserve(worst):
            return {"refused": "spend_cap", "detail": self.meter.stopped}
        body: dict[str, Any] = {
            "messages": messages,
            **self._settings,
            "model": self._model["id"],
            "max_tokens": max_out,
        }
        if payload.get("tools"):
            body["tools"] = payload["tools"]
        if payload.get("tool_choice"):
            body["tool_choice"] = payload["tool_choice"]
        estimated: float | None = None
        try:
            try:
                resp = self._client.post(
                    "/chat/completions", json=body, headers={"Authorization": f"Bearer {self._key}"}
                )
            except httpx.HTTPError as exc:
                return {"error_kind": "network", "detail": type(exc).__name__}
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if resp.status_code != 200 or "choices" not in data:
                return {
                    "error_kind": "status", "status_code": resp.status_code, "detail": _error_detail(data),
                    "appended_user_turn": adjusted,
                }
            estimated, provenance = self._estimate(data.get("usage"))
            data["bench_cost"] = {
                "billed_usd": None,
                "estimated_usd": estimated,
                "provenance": provenance,
                "reservation_usd": round(worst, 6),
            }
            return {"status_code": 200, "body": data, "appended_user_turn": adjusted}
        finally:
            self.meter.settle(worst, estimated)

    def _estimate(self, usage: Any) -> tuple[float | None, str]:
        if not isinstance(usage, dict):
            return None, "unknown: OpenRouter reported no usage"
        cost = usage.get("cost")
        if isinstance(cost, int | float) and not isinstance(cost, bool):
            return float(cost), "estimate: OpenRouter usage.cost (credits reported for this call, not a bill)"
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if isinstance(prompt, int) and isinstance(completion, int) and (prompt or completion):
            return (
                self._pricing.estimate_usd(prompt, completion),
                "estimate: reported tokens x pinned per-token pricing (not a bill)",
            )
        return None, "unknown: OpenRouter reported no cost or tokens"


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


@dataclass
class LiveConfig:
    revision: str
    model: str
    repeats: int
    max_usd: float
    cases: list[str] | None = None
    ablation: str = "none"
    effort: str = DEFAULT_EFFORT
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    jobs: int = 2
    out: Path | None = None
    env_file: Path | None = None


def ablation_env(ablation: str) -> dict[str, str]:
    return {"NAKAMA_EARLY_STOP": "0"} if ablation == "early-stop-off" else {}


def check_ablation(ablation: str, app_src: Path) -> None:
    if ablation not in ABLATIONS:
        raise PreflightError(f"unknown ablation {ablation!r}; choose from {', '.join(ABLATIONS)}")
    if ablation == "early-stop-off":
        gs = app_src / "nakama_kun" / "orchestration" / "goal_satisfaction.py"
        if not gs.is_file() or "NAKAMA_EARLY_STOP" not in gs.read_text(encoding="utf-8"):
            raise PreflightError("this revision has no NAKAMA_EARLY_STOP switch; early-stop-off would be a no-op")


def _attempt_name(case_id: str, repeat: int) -> str:
    return f"{case_id}.r{repeat}"


def not_run_record(case: dict[str, Any], repeat: int, reason: str) -> dict[str, Any]:
    return {
        "id": case["id"], "category": case["category"], "repeat": repeat, "passed": False,
        "status": STATUS_NOT_RUN_BUDGET, "reasons": [f"not run: {reason}"], "checks": {},
        "_events": [], "_wall": 0.0,
    }


def run_attempts(
    plan: list[tuple[dict[str, Any], int]],
    run_one: Callable[[dict[str, Any], int], dict[str, Any]],
    meter: SpendMeter,
    jobs: int,
    progress: Callable[[str], None] | None = None,
    on_done: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Run *plan* on up to *jobs* workers; results come back in plan order.

    Each attempt stages its own directory, and the one :class:`SpendMeter` is
    shared (its reservations are atomic), so the cap holds across workers. Once
    the meter stops, every attempt not yet started is ``not_run:budget``.
    *on_done* runs as each attempt finishes (e.g. to write its ledger at once);
    *progress* lines arrive in completion order.
    """

    def guarded(case: dict[str, Any], repeat: int) -> dict[str, Any]:
        if meter.stopped is not None:
            res = not_run_record(case, repeat, f"spend cap reached before start ({meter.stopped})")
        else:
            res = run_one(case, repeat)
            res["repeat"] = repeat
        if progress:
            verdict = "PASS" if res["passed"] else "FAIL"
            spent = meter.snapshot()["estimated_spend_usd"]
            progress(f"{verdict} {_attempt_name(case['id'], repeat)} [{res['status']}] est_spend=${spent:.4f}")
        if on_done:
            on_done(res)
        return res

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(jobs, 1)) as pool:
        futures = [pool.submit(guarded, c, r) for c, r in plan]
        return [fut.result() for fut in futures]


def run_live(config: LiveConfig, progress: Callable[[str], None] | None = None,
             transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """Preflight, then run every (case, repeat) through the relay. Fails closed."""
    if config.max_usd is None or not config.max_usd > 0:
        raise PreflightError("--max-usd is required and must be positive")
    if config.repeats < 1:
        raise PreflightError("--repeats must be at least 1")
    if config.ablation not in ABLATIONS:
        raise PreflightError(f"unknown ablation {config.ablation!r}")
    api_key, key_source = load_api_key(config.env_file)
    mf = manifest.load_manifest()
    problems = manifest.validate(mf)
    if problems:
        raise PreflightError("manifest invalid: " + "; ".join(problems))
    known = {c["id"] for c in mf.cases}
    unknown_ids = sorted(set(config.cases or []) - known)
    if unknown_ids:
        raise PreflightError(f"unknown case ids: {unknown_ids}")
    selected = [c for c in mf.cases if not config.cases or c["id"] in config.cases]
    with httpx.Client(base_url=OPENROUTER_BASE_URL, timeout=REQUEST_TIMEOUT_S, transport=transport) as client:
        model = resolve_model(fetch_models(client), config.model, config.effort)
        settings = pinned_settings(config.effort, config.max_output_tokens)
        meter = SpendMeter(config.max_usd)
        floor = Pricing(model["pricing"]).worst_case_usd(REQUEST_OVERHEAD_TOKENS, 1)
        if floor > config.max_usd:
            raise PreflightError(f"--max-usd {config.max_usd} cannot cover even one minimal call")
        with tempfile.TemporaryDirectory(prefix="bench-live-") as tmp:
            root = Path(tmp)
            rev = runner.stage_revision(config.revision, root / "rev")
            check_ablation(config.ablation, rev.app_src)
            sha = rev.sha or "unknown"
            out = config.out or (LIVE_RESULTS / sha[:12] / config.ablation)
            if out.exists() and any(out.iterdir()):
                raise PreflightError(f"{out} is not empty; live ledgers are never overwritten")
            header = _header(config, rev, model, settings, key_source, selected)
            plan = [(c, r) for r in range(1, config.repeats + 1) for c in selected]
            work_root = root / "cases"
            work_root.mkdir()
            sock = root / "relay.sock"
            with Relay(sock, client, api_key, model, settings, meter):
                def run_one(case: dict[str, Any], repeat: int) -> dict[str, Any]:
                    return runner.run_case(
                        case, rev, "auto", work_root,
                        live={
                            "relay_socket": str(sock), "model": config.model,
                            "ablation": config.ablation, "attempt": _attempt_name(case["id"], repeat),
                        },
                        extra_env=ablation_env(config.ablation),
                    )
                results = run_attempts(
                    plan, run_one, meter, config.jobs, progress,
                    on_done=lambda res: write_attempt(out, header, res),
                )
    spend = meter.snapshot()
    write_live(out, header, results, spend)
    return {"out": str(out), "header": header, "results": results, "spend": spend}


def _header(
    config: LiveConfig,
    rev: runner.Revision,
    model: dict[str, Any],
    settings: dict[str, Any],
    key_source: str,
    selected: list[dict[str, Any]],
) -> dict[str, Any]:
    mf = manifest.load_manifest()
    cases_arg = f" --cases {','.join(config.cases)}" if config.cases else ""
    return {
        "event": "live_header",
        "mode": MODE_LIVE,
        "label": LIVE_LABEL,
        "harness_version": HARNESS_VERSION,
        "fixture_revision": mf.fixture_revision,
        "manifest_sha256": manifest.manifest_digest(),
        "fixtures_sha256": manifest.fixtures_digest(),
        "revision": {
            "requested": rev.requested, "sha": rev.sha, "tree_sha": rev.tree_sha,
            "dirty_src": rev.dirty, "app_source_sha256": rev.source_digest, "origin": rev.origin,
        },
        "provider": {"name": "openrouter", "base_url": OPENROUTER_BASE_URL, "key_source": key_source.split(":")[0]},
        "model": model,
        "settings": settings,
        "payload_adjustments": PAYLOAD_ADJUSTMENTS,
        "pricing_pinned_at": datetime.date.today().isoformat(),
        "ablation": config.ablation,
        "repeats": config.repeats,
        "plan": [c["id"] for c in selected],
        "max_usd": config.max_usd,
        "environment": runner.environment_info(),
        "invocation": (
            f"python -m bench live --revision {config.revision} --model {config.model} "
            f"--repeats {config.repeats} --max-usd {config.max_usd}{cases_arg} --ablation {config.ablation}"
        ),
    }


def write_attempt(out: Path, header: dict[str, Any], res: dict[str, Any]) -> None:
    """Write one self-contained ledger (header, raw events, scored end record); idempotent.

    Called as each attempt finishes, so a run that is interrupted keeps the
    ledgers of every attempt that completed. File names depend only on the case
    and repeat, so the ledger set is the same for any ``--jobs``.
    """
    if "_events" not in res:
        return
    events = res.pop("_events")
    wall = round(float(res.pop("_wall", 0.0)), 2)
    res["wall_seconds"] = wall
    end = {
        "event": "attempt_end", "case_id": res["id"], "category": res["category"],
        "repeat": res["repeat"], "status": res["status"], "passed": bool(res["passed"]),
        "reasons": res.get("reasons", []), "checks": res.get("checks", {}),
        "network_attempts": res.get("network_attempts", 0), "wall_seconds": wall,
    }
    lines = [json.dumps(header, sort_keys=True)]
    lines += [json.dumps(e, sort_keys=True, default=str) for e in events]
    lines.append(json.dumps(end, sort_keys=True))
    ledgers = out / "ledgers"
    ledgers.mkdir(parents=True, exist_ok=True)
    name = _attempt_name(res["id"], res["repeat"])
    (ledgers / f"{name}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_live(out: Path, header: dict[str, Any], results: list[dict[str, Any]], spend: dict[str, Any]) -> None:
    """Write any ledger not yet written, then ``run.json`` with the spend summary."""
    (out / "ledgers").mkdir(parents=True, exist_ok=True)
    for res in results:
        write_attempt(out, header, res)
    summary = {
        "header": header,
        "spend": spend,
        "attempts": [
            {k: r.get(k) for k in ("id", "category", "repeat", "status", "passed", "reasons")}
            for r in results
        ],
        "scoring_note": "Scored by bench.scoring; failed, timed-out and not-run attempts stay in denominators.",
        "bounded_statuses": list(scoring.BOUNDED_STATUSES),
        "written_at_unix": int(time.time()),
    }
    (out / "run.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
