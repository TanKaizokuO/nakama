import threading
from collections.abc import Callable

from loguru import logger

from nakama_kun.telemetry.events import TelemetryEvent


class TelemetryEventBus:
    def __init__(self) -> None:
        self._subscribers: list[Callable[[TelemetryEvent], None]] = []
        self._lock = threading.Lock()

    def subscribe(self, callback: Callable[[TelemetryEvent], None]) -> None:
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

    def publish(self, event: TelemetryEvent) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for callback in subscribers:
            try:
                callback(event)
            except Exception as e:
                # Swallows subscriber exceptions as specified
                logger.error(f"Error in telemetry subscriber callback: {e}")


telemetry_bus = TelemetryEventBus()
