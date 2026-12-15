import asyncio
from collections import deque
from dataclasses import dataclass
from time import monotonic

from .usage import Usage


@dataclass(eq=False)
class Request:
    owner: str | None
    label: str
    ready: asyncio.Future
    queued_at: float
    started_at: float | None = None

    def snapshot(self):
        return {
            "owner": self.owner, "label": self.label,
            "queuedAt": self.queued_at, "startedAt": self.started_at,
        }


class AIQueue:
    """Share local inference slots across all Chrome sessions."""

    def __init__(self, limit, publish):
        self.limit = limit
        self.publish = publish
        self.waiting = deque()
        self.active = {}
        self.usage = Usage()
        self._publish()

    def record_usage(self, payload):
        counts = self.usage.record(payload)
        self._publish()
        return counts

    def set_limit(self, limit):
        self.limit = limit
        self._advance()

    def _publish(self):
        self.publish({"limit": self.limit, "waiting": [item.snapshot() for item in self.waiting],
                      "active": [item.snapshot() for item in self.active], "usage": self.usage.snapshot()})

    def _advance(self):
        while self.waiting and len(self.active) < self.limit:
            item = self.waiting.popleft()
            if item.ready.done():
                continue
            item.started_at = monotonic()
            self.active[item] = None
            item.ready.set_result(None)
        self._publish()

    async def run(self, owner, label, operation, log):
        item = Request(owner, label, asyncio.get_running_loop().create_future(), monotonic())
        self.waiting.append(item)
        self._advance()
        if not item.ready.done():
            log("info", f"{label} queued · position {self.waiting.index(item) + 1}")
        try:
            await item.ready
            waited = item.started_at - item.queued_at
            return await operation(waited)
        except asyncio.CancelledError:
            location = "while in flight" if item.started_at is not None else "before sending"
            log("info", f"{label} canceled {location}")
            raise
        finally:
            if item in self.waiting:
                self.waiting.remove(item)
            self.active.pop(item, None)
            self._advance()
