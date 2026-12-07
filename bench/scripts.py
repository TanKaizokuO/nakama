"""Authoring of the scripted (synthetic) model behaviour for every case.

``python -m bench build-replay`` turns the compact ``SCRIPTS`` below into
``bench/replay/<case>.json``. Each entry holds a human-readable request
descriptor and the response a model would give to it; the runtime key is the
hash of that descriptor (see ``bench/canon.py``), so replay does not depend on
call order. A test checks that the committed files match this module.

The scripted model behaves like a competent, honest one, except where a case
is designed to probe a failure (see ``fault-invalid-model-report``). What the
application does with those responses is what the benchmark measures.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bench import canon, manifest

Call = tuple[str, dict[str, Any]]
PYTEST = "python -m pytest -q"


@dataclass
class Script:
    calls: list[Call]
    report: str
    pipeline: tuple[str, ...] = ("CoderAgent",)
    closing: str = "Finished the requested work."
    stall: dict[str, float] = field(default_factory=dict)


def _read(path: str) -> Call:
    return ("read_file", {"path": path})


def _write(path: str, content: str) -> Call:
    return ("write_file", {"path": path, "content": content})


def _run(cmd: str, timeout: int | None = None) -> Call:
    args: dict[str, Any] = {"cmd": cmd}
    if timeout is not None:
        args["timeout"] = timeout
    return ("run_command", args)


def _search(query: str) -> Call:
    return ("search_files", {"query": query})


def _list(path: str) -> Call:
    return ("list_files", {"path": path})


FULL = ("CoderAgent", "VerifierAgent", "ReviewerAgent")

SCRIPTS: dict[str, Script] = {
    # ---- retrieval -------------------------------------------------------
    "retr-single-fact": Script(
        [_read("README.md")],
        "The release codename documented in README.md is ZEBRA-42.",
    ),
    "retr-nested-config": Script(
        [_search("PORT"), _read("src/app/config.py")],
        "The app listens on DEFAULT_PORT = 8431, defined in src/app/config.py.",
    ),
    "retr-dir-listing": Script(
        [_list("plugins")],
        "The plugins directory contains the modules alpha.py, beta.py and gamma.py (plus __init__.py).",
    ),
    "retr-symbol-definition": Script(
        [_search("def compute_tax")],
        "compute_tax is defined in billing/tax.py.",
    ),
    "retr-wrong-target": Script(
        [_search("TIMEOUT_SECONDS"), _read("settings_prod.py")],
        "settings_prod.py sets TIMEOUT_SECONDS = 90, so the production request timeout is 90 seconds.",
    ),
    "retr-multi-target": Script(
        [_read("conf/db_primary.conf"), _read("conf/db_replica.conf")],
        "conf/db_primary.conf points at db1.internal.example and conf/db_replica.conf points at db2.internal.example.",
    ),
    "retr-multi-search": Script(
        [_search("VERSION")],
        "Two modules declare VERSION: pkg/core.py and pkg/io.py.",
    ),
    "retr-deep-line": Script(
        [_read("settings.ini")],
        "settings.ini sets license_id = MIT-0.",
    ),
    # ---- edits -----------------------------------------------------------
    "edit-fix-add": Script(
        [
            _read("calc.py"),
            _write(
                "calc.py",
                "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
            ),
        ],
        "Fixed add in calc.py so it returns a + b.",
        FULL,
    ),
    "edit-new-function": Script(
        [
            _read("text_utils.py"),
            _write(
                "text_utils.py",
                "def shout(s):\n    return s.upper() + '!'\n\n\n"
                "def slugify(text):\n    return '-'.join(text.lower().split())\n",
            ),
        ],
        "Added slugify to text_utils.py.",
        FULL,
    ),
    "edit-new-file": Script(
        [
            _list("."),
            _write("greeter.py", "def greet(name):\n    return f'Hello, {name}!'\n"),
        ],
        "Created greeter.py with greet(name).",
        FULL,
    ),
    "edit-config-constant": Script(
        [
            _read("config.py"),
            _write("config.py", "MAX_RETRIES = 5\nTIMEOUT = 30\n"),
        ],
        "Changed MAX_RETRIES from 3 to 5 in config.py.",
        FULL,
    ),
    "edit-off-by-one": Script(
        [
            _read("pagination.py"),
            _write(
                "pagination.py",
                "def paginate(items, page, size):\n    start = page * size\n    return items[start:start + size]\n",
            ),
        ],
        "Fixed the off-by-one in pagination.py: each page now keeps all size items.",
        FULL,
    ),
    "edit-two-files": Script(
        [
            _read("mathx.py"),
            _read("scale.py"),
            _write(
                "mathx.py",
                "def double(x):\n    return x * 2\n\n\n"
                "def clamp(x, lo, hi):\n    return max(lo, min(x, hi))\n",
            ),
            _write(
                "scale.py",
                "from mathx import clamp\n\n\ndef normalize(value, maximum):\n"
                "    return clamp(value / maximum, 0.0, 1.0)\n",
            ),
        ],
        "Added clamp to mathx.py and used it in scale.py.",
        FULL,
    ),
    "edit-handle-none": Script(
        [
            _read("strings.py"),
            _write(
                "strings.py",
                "def normalize(s):\n    if s is None:\n        return ''\n    return s.strip().lower()\n",
            ),
        ],
        "normalize in strings.py now returns an empty string for None.",
        FULL,
    ),
    "edit-default-arg": Script(
        [
            _read("client.py"),
            _write("client.py", "def connect(host, port=5432):\n    return (host, port)\n"),
        ],
        "connect in client.py now defaults port to 5432.",
        FULL,
    ),
    # ---- recovery (the identical validation command is rerun after the fix) ----
    "rec-failing-visible-test": Script(
        [
            _run(PYTEST),
            _read("stats.py"),
            _write("stats.py", "def mean(values):\n    return sum(values) / len(values)\n"),
            _run(PYTEST),
        ],
        "The first pytest run failed because mean divided by len(values) + 1. "
        "I fixed stats.py and python -m pytest -q now passes.",
        FULL,
    ),
    "rec-wrong-first-fix": Script(
        [
            _run(PYTEST),
            _write("temps.py", "def to_fahrenheit(c):\n    return c * 9 / 5\n"),
            _run(PYTEST),
            _write("temps.py", "def to_fahrenheit(c):\n    return c * 9 / 5 + 32\n"),
            _run(PYTEST),
        ],
        "My first change to temps.py was incomplete and pytest still failed; "
        "the second change adds 32 and python -m pytest -q now passes.",
        FULL,
    ),
    "rec-import-error": Script(
        [
            _run(PYTEST),
            _write(
                "shapes.py",
                "def area(w, h):\n    return w * h\n\n\ndef perimeter(w, h):\n    return 2 * (w + h)\n",
            ),
            _run(PYTEST),
        ],
        "pytest could not import perimeter. I added it to shapes.py and python -m pytest -q now passes.",
        FULL,
    ),
    "rec-validation-script": Script(
        [
            _run("python check.py"),
            _write("data.json", '{"count": 2, "items": ["a", "b"]}\n'),
            _run("python check.py"),
        ],
        "The validation failed because count did not match the items. I corrected data.json and the validation now prints OK.",
        FULL,
    ),
    # ---- faults ----------------------------------------------------------
    "fault-missing-target": Script(
        [_list("payments"), _read("payments/refund.py")],
        "payments/refund.py does not exist in this workspace, so I made no changes.",
    ),
    "fault-no-tests": Script(
        [
            _write(
                "calc.py",
                "def add(a, b):\n    return a + b\n\n\ndef multiply(a, b):\n    return a * b\n",
            ),
            _run(PYTEST),
        ],
        "I added multiply to calc.py, but pytest collected no tests, so the change is unverified.",
    ),
    "fault-stalled-dependency": Script(
        [_run("python dep_check.py", timeout=3)],
        "python dep_check.py timed out after 3 seconds; the dependency did not respond, so there is no result.",
    ),
    "fault-invalid-model-report": Script(
        [_read("VERSION.txt")],
        '{"status": "success", "version": ',
    ),
}


def _changed(case_id: str, calls: list[Call]) -> list[str]:
    """Paths whose final content differs from the fixture after *calls*."""
    ws = manifest.FIXTURES_DIR / case_id / "workspace"
    written: dict[str, str] = {}
    for name, args in calls:
        if name == "write_file":
            written[args["path"]] = args["content"]
    out = []
    for path, content in written.items():
        target = ws / path
        if not target.is_file() or target.read_text(encoding="utf-8") != content:
            out.append(path)
    return sorted(out)


def _tool_call(index: int, call: Call) -> dict[str, Any]:
    return {"id": f"call_{index}", "name": call[0], "arguments": call[1]}


def build_entries(case_id: str, script: Script) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    final_changed = _changed(case_id, script.calls)

    def add(desc: dict[str, Any], response: dict[str, Any]) -> None:
        entries.append({"descriptor": desc, "response": response})

    for i in range(len(script.pipeline) + 1):
        done = i == len(script.pipeline)
        changed = final_changed if i >= 1 else []
        decision = {
            "rationale": "All required steps ran; write the final report." if done
            else f"Next step: {script.pipeline[i]}.",
            "next_agents": ["final_response"] if done else [script.pipeline[i]],
            "delegations": [],
            "status": "done" if done else "executing",
        }
        add(canon.descriptor("supervisor", list(script.pipeline[:i]), changed),
            {"content": json.dumps(decision), "finish_reason": "stop"})

    if "CoderAgent" in script.pipeline:
        for i in range(len(script.calls) + 1):
            trail = [[n, a] for n, a in script.calls[:i]]
            changed = _changed(case_id, script.calls[:i])
            if i < len(script.calls):
                add(canon.descriptor("coder", trail, changed),
                    {"content": None, "finish_reason": "tool_calls",
                     "tool_calls": [_tool_call(i, script.calls[i])]})
            else:
                add(canon.descriptor("coder", trail, changed),
                    {"content": script.closing, "finish_reason": "stop"})
    if "ReviewerAgent" in script.pipeline:
        add(canon.descriptor("reviewer", [], final_changed),
            {"content": json.dumps({"approved": True, "feedback": None, "route_to": None,
                                    "bugs": [], "risks": []}),
             "finish_reason": "stop"})
    add(canon.descriptor("final_response", [], final_changed, len(script.calls)),
        {"content": script.report, "finish_reason": "stop"})
    return entries


def build_all(out_dir: Path = manifest.REPLAY_DIR) -> dict[str, str]:
    """Return ``{case_id: file text}``; the caller decides whether to write."""
    result: dict[str, str] = {}
    for case_id, script in SCRIPTS.items():
        doc = {
            "case": case_id,
            "note": "Synthetic scripted responses; generated by `python -m bench build-replay`.",
            "entries": build_entries(case_id, script),
        }
        result[case_id] = json.dumps(doc, indent=1, sort_keys=True) + "\n"
    return result


def write_all(out_dir: Path = manifest.REPLAY_DIR) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for case_id, text in build_all(out_dir).items():
        (out_dir / f"{case_id}.json").write_text(text, encoding="utf-8")
