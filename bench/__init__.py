"""Benchmark harness for nakama_kun: offline replay plus an owner-run live mode.

The harness lives outside ``src/`` so it can run the application source from
any pinned git revision without modifying it. See ``bench/README.md``.
"""

HARNESS_VERSION = "1"
MODE_REPLAY = "replay"
REPLAY_LABEL = (
    "REPLAY-ONLY: model responses are scripted synthetic fixtures. "
    "These numbers are regression evidence, not live model scores."
)
MODE_LIVE = "live"
LIVE_LABEL = (
    "LIVE: model responses come from a real model via OpenRouter. Costs are estimates "
    "from reported usage or pinned pricing, never bills."
)
