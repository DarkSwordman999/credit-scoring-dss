"""Small bounded in-memory research queue; not a production or distributed service."""
from __future__ import annotations

import re
from collections import OrderedDict, deque
from concurrent.futures import Future
from threading import Condition, Thread, current_thread
from typing import Sequence

from .core import LIMITS, LossResult, Scenario, calculate_many

_KEY = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
Payload = tuple[Scenario, ...]
JobFuture = Future[tuple[LossResult, ...]]


class QueueFull(RuntimeError):
    """The runner's configured in-flight capacity is exhausted."""


class KeyConflict(ValueError):
    """A retained idempotency key belongs to a different normalized payload."""


class ResearchRunner:
    """Bounded threads for independent in-memory research jobs.

    Each job computes a strictly bounded, sequential batch (no nested pool).
    Explicit keys deduplicate while retained. Cancelled or completed records
    remain terminal until eviction. No durable storage or cross-process claims.
    """

    def __init__(self, workers: int = 2, max_inflight: int = 8, max_records: int = 32):
        if type(workers) is not int or not 1 <= workers <= LIMITS["workers"]:
            raise ValueError("workers: 1..8")
        if type(max_inflight) is not int or not workers <= max_inflight <= 64:
            raise ValueError("max_inflight: workers..64")
        if type(max_records) is not int or not max_inflight <= max_records <= 256:
            raise ValueError("max_records: max_inflight..256")
        self._max_inflight = max_inflight
        self._max_records = max_records
        self._condition = Condition()
        self._queue: deque[tuple[str, Payload, JobFuture]] = deque()
        self._records: OrderedDict[str, tuple[Payload, JobFuture]] = OrderedDict()
        self._running = 0
        self._closed = False
        self._threads = [
            Thread(target=self._work, name=f"el-research-{i}", daemon=True)
            for i in range(workers)
        ]
        for thread in self._threads:
            thread.start()

    def _evaluate(self, payload: Payload) -> tuple[LossResult, ...]:
        return tuple(calculate_many(payload))

    def _work(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or bool(self._queue))
                if not self._queue:
                    return
                _, payload, future = self._queue.popleft()
                if not future.set_running_or_notify_cancel():
                    continue
                self._running += 1
            try:
                result = self._evaluate(payload)
            except BaseException as error:
                with self._condition:
                    self._running -= 1
                future.set_exception(error)
            else:
                with self._condition:
                    self._running -= 1
                future.set_result(result)

    def submit(self, key: str, scenarios: Sequence[Scenario]) -> JobFuture:
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise ValueError("key: 1..64 символов A-Z/a-z/0-9/._- (без персональных данных)")
        # Queue bounds include memory: at most 1000 scenarios/job, unlike
        # directly invoked batch calculation which permits 10000.
        if (not isinstance(scenarios, Sequence)
                or not 1 <= len(scenarios) <= LIMITS["grid"]
                or any(not isinstance(item, Scenario) for item in scenarios)):
            raise ValueError("job: 1..1000 проверенных сценариев")
        payload = tuple(scenarios)
        with self._condition:
            if self._closed:
                raise RuntimeError("research runner is closed")
            retained = self._records.get(key)
            if retained is not None:
                if retained[0] != payload:
                    raise KeyConflict("key уже связан с другим набором сценариев")
                return retained[1]
            # Callers can also cancel the shared Future directly. Remove all
            # cancelled pending items before evaluating physical queue capacity.
            self._queue = deque(item for item in self._queue if not item[2].cancelled())
            if self._running + len(self._queue) >= self._max_inflight:
                raise QueueFull("очередь исследовательских расчётов заполнена")
            if len(self._records) >= self._max_records:
                victim = next((name for name, (_, future) in self._records.items() if future.done()), None)
                if victim is None:
                    raise QueueFull("хранилище задач заполнено")
                del self._records[victim]
            future: JobFuture = Future()
            self._records[key] = (payload, future)
            self._queue.append((key, payload, future))
            self._condition.notify()
            return future

    def cancel_pending(self, key: str) -> bool:
        """Cancel and remove a queued job; a running job is never interrupted."""
        with self._condition:
            retained = self._records.get(key)
            if retained is None:
                return False
            self._queue = deque(item for item in self._queue if item[0] != key)
            future = retained[1]
        # Future callbacks execute synchronously; do not hold our lock.
        return future.cancel()

    def close(self, *, cancel_pending: bool = False) -> None:
        if current_thread() in self._threads:
            raise RuntimeError("close must be called outside research worker")
        with self._condition:
            self._closed = True
            pending = list(self._queue) if cancel_pending else []
            if cancel_pending:
                self._queue.clear()
            self._condition.notify_all()
        for _, _, future in pending:
            future.cancel()
        for thread in self._threads:
            thread.join()

    def __enter__(self) -> ResearchRunner:
        return self

    def __exit__(self, *_exc):
        self.close(cancel_pending=True)
