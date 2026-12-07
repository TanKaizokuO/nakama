"""
Configuration package for nakama_kun.

Extension point for Phase 2: settings, env vars, secrets management.
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AppConfig:
    """
    Central application configuration.

    Designed as an extension point — Phase 2 will populate fields such as
    llm_model, telegram_token, memory_backend, tool_registry, etc.
    """

    app_name: str = "nakama_kun"
    version: str = "0.1.0"
    debug: bool = False

    # Phase 2 extension points (intentionally empty for now)
    # llm_model: str = "gemini-2.0-flash"
    # telegram_token: str | None = None
    # memory_backend: str = "in_memory"

    # Future mode configs — populated by sub-packages
    modes: dict[str, dict[str, Any]] = field(default_factory=dict)


def find_env_file() -> str:
    """Locate a `.env` file by searching parent directories of CWD and the project package structure."""
    import os
    from pathlib import Path

    # NAKAMA_ENV_FILE pins the .env path; a missing path disables loading. Unset keeps discovery.
    explicit = os.environ.get("NAKAMA_ENV_FILE")
    if explicit:
        return explicit

    # 1. Search upwards from Current Working Directory
    cwd = Path(os.getcwd()).resolve()
    for parent in [cwd] + list(cwd.parents):
        env_path = parent / ".env"
        if env_path.is_file():
            return str(env_path)

    # 2. Search upwards from the package root directory
    pkg_file = Path(__file__).resolve()
    for parent in list(pkg_file.parents):
        env_path = parent / ".env"
        if env_path.is_file():
            return str(env_path)

    return ".env"  # Default fallback


def load_env_vars() -> None:
    """Load environment variables from the `.env` file into os.environ."""
    import os
    from pathlib import Path

    env_file = find_env_file()
    if not Path(env_file).is_file():
        return

    try:
        import dotenv
        dotenv.load_dotenv(env_file)
    except ImportError:
        # Fallback manual parser in case python-dotenv is not installed
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        key, val = line.split("=", 1)
                        key = key.strip()
                        val = val.strip()
                        if len(val) >= 2 and val[0] in ('"', "'") and val[-1] == val[0]:
                            val = val[1:-1]
                        if key and key not in os.environ:
                            os.environ[key] = val
        except Exception:
            pass


# Automatically load env vars on import of this configuration package
load_env_vars()


def get_default_config() -> AppConfig:
    """Return the default application configuration."""
    return AppConfig()


