"""Append-only JSONL run ledger that correlates requests to results.

Rules the ledger enforces:
* a token count is ``None`` (unknown) unless the provider reported it;
  absent usage is never recorded as zero;
* streamed chunks are never counted as tokens;
* cost is only ``billed_usd`` when a provider billed it, otherwise an
  ``estimated_usd`` that carries its provenance, otherwise ``None``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class Ledger:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.events: list[dict[str, Any]] = []
        self._seq = 0
        self._t0 = time.perf_counter()

    def next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq:04d}"

    def emit(self, event: str, **fields: Any) -> dict[str, Any]:
        record: dict[str, Any] = {"event": event, **fields}
        record["t_ms"] = round((time.perf_counter() - self._t0) * 1000, 1)
        self.events.append(record)
        if self.path is not None:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
        return record


def usage_record(
    input_tokens: int | None,
    output_tokens: int | None,
    source: str,
) -> dict[str, Any]:
    """Usage as reported by a provider; ``None`` means the provider said nothing."""
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "source": source,
    }


def unknown_usage(source: str) -> dict[str, Any]:
    return usage_record(None, None, source)


def response_usage(prompt: int, completion: int, total: int, source: str) -> dict[str, Any]:
    """Interpret an ``AIResponse.usage`` triple.

    The app's ``TokenUsage`` defaults every field to 0, so an all-zero triple
    means the provider reported nothing; a real call always has input tokens.
    """
    if prompt == 0 and completion == 0 and total == 0:
        return unknown_usage(source)
    return usage_record(prompt, completion, source)


def cost_record(
    billed_usd: float | None = None,
    estimated_usd: float | None = None,
    provenance: str = "not measured",
    estimate_date: str | None = None,
) -> dict[str, Any]:
    return {
        "billed_usd": billed_usd,
        "estimated_usd": estimated_usd,
        "estimate_date": estimate_date,
        "provenance": provenance,
    }


def _sum_known(values: list[int | None]) -> int | None:
    """Sum only when every value is known; one unknown makes the total unknown."""
    if any(v is None for v in values):
        return None
    return sum(v for v in values if v is not None)


def _cost_summary(ok: list[dict[str, Any]]) -> dict[str, Any]:
    """Replay has no cost; live sums per-call estimates, unknown if any call lacks one."""
    if not any("cost" in e for e in ok):
        return {
            "billed_usd": None,
            "estimated_usd": None,
            "provenance": "replay: no provider call was made, so nothing was billed or estimated",
        }
    estimates = [(e.get("cost") or {}).get("estimated_usd") for e in ok]
    known = [float(v) for v in estimates if v is not None]
    return {
        "billed_usd": None,
        "estimated_usd": round(sum(known), 6) if len(known) == len(estimates) else None,
        "estimated_usd_known_sum": round(sum(known), 6),
        "calls_without_estimate": len(estimates) - len(known),
        "provenance": "live: per-call estimates (OpenRouter usage.cost or pinned pricing), not a bill",
    }


def summarize(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate a ledger into counts. Unknown usage is disclosed, never zeroed."""
    results = [e for e in events if e["event"] == "model_result"]
    ok = [e for e in results if e.get("outcome") == "ok"]
    inputs = [e["usage"]["input_tokens"] for e in ok]
    outputs = [e["usage"]["output_tokens"] for e in ok]
    known_calls = sum(1 for v in inputs if v is not None)
    requested = sum(len(e.get("tool_calls") or []) for e in ok)
    router_reqs = [e for e in events if e["event"] == "tool_request"]
    tool_res = [e for e in events if e["event"] == "tool_result"]
    router_blocked = sum(1 for e in tool_res if e.get("blocked"))
    dispatched = sum(1 for e in tool_res if e.get("dispatched"))
    return {
        "model_requests": sum(1 for e in events if e["event"] == "model_request"),
        "model_results_ok": len(ok),
        "model_results_failed": len(results) - len(ok),
        "usage": {
            "calls_with_usage": known_calls,
            "calls_without_usage": len(ok) - known_calls,
            "input_tokens": _sum_known(inputs) if ok else None,
            "output_tokens": _sum_known(outputs) if ok else None,
            "input_tokens_known_sum": sum(v for v in inputs if v is not None),
            "output_tokens_known_sum": sum(v for v in outputs if v is not None),
        },
        "cost": _cost_summary(ok),
        "tools": {
            "requested_by_model": requested,
            "reached_router": len(router_reqs),
            "blocked_before_router": max(requested - len(router_reqs), 0),
            "blocked_at_router": router_blocked,
            "dispatched": dispatched,
        },
    }
