# Working in Nakama-kun

- Use Python 3.12+ and `uv`. Install the locked dev dependencies with `uv sync --locked --group dev`.
- Application code lives in `src/nakama_kun/`, tests in `tests/`, and offline replay fixtures and oracles in `bench/`. See [agent architecture](docs/AGENTS.md) and [security boundaries](docs/SECURITY.md).
- Keep tests offline and deterministic: fake model providers, isolate file writes in temp directories, and do not use real Telegram credentials. Do not commit `.env` files, telemetry, caches, or local replay results. Keep the pinned benchmark baseline tracked.
- Preserve fail-closed authorization and workspace boundaries. Treat command policy as a guardrail, not a sandbox. Report outcomes from verified evidence, not model claims.

## Verification

Run the tests covering your change first. Before opening a PR, run the CI gates:

```sh
uv run --locked python scripts/check_repo_artifacts.py
uv run --locked ruff check .
uv run --locked mypy src bench
uv run --locked pytest -q --cov=src/nakama_kun
```

For changes to routing, verification, or tool behavior, run `uv run --locked python -m bench replay --revision current`. See [the benchmark guide](bench/README.md) for fixture and baseline checks. Live model runs are separate and need owner approval.
