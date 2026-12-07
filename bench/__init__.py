"""Offline benchmark harness for nakama_kun (replay mode only).

The harness lives outside ``src/`` so it can run the application source from
any pinned git revision without modifying it. See ``bench/README.md``.
"""

HARNESS_VERSION = "1"
MODE_REPLAY = "replay"
REPLAY_LABEL = (
    "REPLAY-ONLY: model responses are scripted synthetic fixtures. "
    "These numbers are regression evidence, not live model scores."
)
