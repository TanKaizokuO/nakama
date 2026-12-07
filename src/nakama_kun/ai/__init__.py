import contextlib
import os

from loguru import logger

# Keep the default log beside the caller's workspace unless a directory is set.
log_dir = os.environ.get("NAKAMA_LOG_DIR") or "logs"
os.makedirs(log_dir, exist_ok=True)
log_file = os.path.join(log_dir, "nakama_kun.log")

# Setup logger configuration
with contextlib.suppress(Exception):
    logger.remove(0)

_log_sink_id = logger.add(
    log_file,
    rotation="10 MB",
    retention="1 month",
    level="INFO",
    format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - {message}",
)

logger.info("nakama_kun AI Integration Layer initialized.")
