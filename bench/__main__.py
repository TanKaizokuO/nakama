"""Command line: ``python -m bench <replay|validate|build-replay|report>``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from bench import manifest, report, runner, scripts

DEFAULT_RESULTS = manifest.BENCH_DIR / "results"


def _cmd_validate(_: argparse.Namespace) -> int:
    mf = manifest.load_manifest()
    problems = manifest.validate(mf)
    for p in problems:
        print(f"INVALID: {p}")
    print(f"{len(mf.cases)} cases, fixture revision {mf.fixture_revision}: "
          f"{'OK' if not problems else 'INVALID'}")
    return 1 if problems else 0


def _cmd_build_replay(args: argparse.Namespace) -> int:
    if args.check:
        stale = [
            cid for cid, text in scripts.build_all().items()
            if not (manifest.REPLAY_DIR / f"{cid}.json").is_file()
            or (manifest.REPLAY_DIR / f"{cid}.json").read_text(encoding="utf-8") != text
        ]
        for cid in stale:
            print(f"STALE: bench/replay/{cid}.json")
        return 1 if stale else 0
    scripts.write_all()
    print(f"wrote {len(scripts.SCRIPTS)} replay files")
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    label = "current" if args.revision == "current" else args.revision[:7]
    out = Path(args.out) if args.out else DEFAULT_RESULTS / label
    ids = args.cases.split(",") if args.cases else None
    artifact = runner.run_replay(
        args.revision, out, ids, jobs=args.jobs, adapter=args.adapter,
        progress=lambda line: print(line, flush=True),
    )
    s = artifact["summary"]
    print(f"\nREPLAY-ONLY (scripted responses; not live scores)  revision={artifact['revision']['sha']}")
    print(f"task cases: {s['task']['passed']}/{s['task']['total']}")
    for cat, t in s["task"]["by_category"].items():
        print(f"  {cat}: {t['passed']}/{t['total']}")
    print(f"fault cases (reported separately): {s['fault']['passed']}/{s['fault']['total']}")
    print(f"artifacts: {out}")
    if args.check:
        want = json.loads(Path(args.check).read_text(encoding="utf-8"))
        if runner.comparable(want) != runner.comparable(artifact):
            print(f"MISMATCH against {args.check}")
            return 2
        print(f"matches {args.check}")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    artifact = json.loads(Path(args.result).read_text(encoding="utf-8"))
    Path(args.out).write_text(report.render(artifact), encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


def _cmd_live(_: argparse.Namespace) -> int:
    print("live mode is not implemented: live runs are an owner-run gate (see bench/README.md).")
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bench", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate", help="validate the manifest").set_defaults(func=_cmd_validate)
    p_build = sub.add_parser("build-replay", help="regenerate bench/replay/*.json")
    p_build.add_argument("--check", action="store_true", help="fail if committed files are stale")
    p_build.set_defaults(func=_cmd_build_replay)
    p_rep = sub.add_parser("replay", help="run all cases offline against a revision")
    p_rep.add_argument("--revision", required=True, help="git revision, or 'current' for the working tree")
    p_rep.add_argument("--out", help="output directory (default bench/results/<revision>)")
    p_rep.add_argument("--cases", help="comma-separated case ids (default: all 24)")
    p_rep.add_argument("--jobs", type=int, default=4)
    p_rep.add_argument("--adapter", choices=("auto", "baseline"), default="auto")
    p_rep.add_argument("--check", help="compare scores against a committed result.json")
    p_rep.set_defaults(func=_cmd_replay)
    sub.add_parser("live", help="reserved; refuses to run").set_defaults(func=_cmd_live)
    p_report = sub.add_parser("report", help="render RESULTS.md from a result.json")
    p_report.add_argument("--result", default=str(DEFAULT_RESULTS / "08cb770" / "result.json"))
    p_report.add_argument("--out", default=str(manifest.BENCH_DIR / "RESULTS.md"))
    p_report.set_defaults(func=_cmd_report)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
