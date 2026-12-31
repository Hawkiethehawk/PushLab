"""线程安全的内存 SSE 事件广播器（Layer 6）。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import queue
import threading
import time
from typing import Any


class SseEventBroker:
    """支持后台工作线程安全发布、FastAPI 异步流订阅的轻量 SSE Broker。"""

    def __init__(self, *, max_queue_size: int = 200) -> None:
        self._max_queue_size = max_queue_size
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[tuple[str, dict[str, Any]]]] = set()

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        clean_type = (event_type or "message").strip() or "message"
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait((clean_type, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait((clean_type, payload))
                except queue.Full:
                    pass

    @staticmethod
    def format_sse(event_type: str, payload: dict[str, Any]) -> str:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return f"event: {event_type}\ndata: {encoded}\n\n"

    async def stream(
        self,
        *,
        heartbeat_seconds: float = 15.0,
        max_events: int | None = None,
    ) -> AsyncIterator[str]:
        q = self.subscribe()
        sent = 0
        try:
            yield self.format_sse("log", {"level": "info", "message": "SSE 通道已连接"})
            sent += 1
            if max_events is not None and sent >= max_events:
                return
            last_beat = time.monotonic()
            while True:
                try:
                    event_type, payload = q.get_nowait()
                    yield self.format_sse(event_type, payload)
                    sent += 1
                    last_beat = time.monotonic()
                    if max_events is not None and sent >= max_events:
                        return
                except queue.Empty:
                    now = time.monotonic()
                    if now - last_beat >= heartbeat_seconds:
                        yield self.format_sse("heartbeat", {"ok": True})
                        last_beat = now
                    await asyncio.sleep(0.1)
        finally:
            self.unsubscribe(q)


__all__ = ["SseEventBroker"]
