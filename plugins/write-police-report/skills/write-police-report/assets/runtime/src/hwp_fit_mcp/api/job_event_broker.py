"""Transient workflow job event fan-out for active progress viewers."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass
from queue import Empty, Full, Queue
from threading import RLock
from typing import Any

DEFAULT_JOB_EVENT_QUEUE_SIZE = 128
DEFAULT_JOB_EVENT_RING_SIZE = 200
DEFAULT_JOB_EVENT_RING_TTL_SECONDS = 60.0


@dataclass(frozen=True)
class JobEvent:
    job_id: str
    event_id: int
    event: str
    payload: dict[str, Any]
    created_at: float


class JobEventSubscription:
    def __init__(
        self,
        *,
        broker: JobEventBroker,
        job_id: str,
        queue: Queue[JobEvent],
    ) -> None:
        self._broker = broker
        self.job_id = job_id
        self._queue = queue
        self._closed = False

    def get(self, *, timeout: float | None = None) -> JobEvent | None:
        if self._closed:
            return None
        try:
            return self._queue.get(timeout=timeout)
        except Empty:
            return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._broker.unsubscribe(self)


class JobEventBroker:
    """Thread-safe in-process pub/sub for short-lived job progress events."""

    def __init__(
        self,
        *,
        queue_size: int = DEFAULT_JOB_EVENT_QUEUE_SIZE,
        ring_size: int = DEFAULT_JOB_EVENT_RING_SIZE,
        ring_ttl_seconds: float = DEFAULT_JOB_EVENT_RING_TTL_SECONDS,
    ) -> None:
        if queue_size < 2:
            raise ValueError("queue_size must be at least 2.")
        if ring_size < 0:
            raise ValueError("ring_size must be non-negative.")
        if ring_ttl_seconds <= 0:
            raise ValueError("ring_ttl_seconds must be positive.")
        self._queue_size = queue_size
        self._ring_size = ring_size
        self._ring_ttl_seconds = ring_ttl_seconds
        self._lock = RLock()
        self._next_event_ids: dict[str, int] = defaultdict(int)
        self._recent_events: dict[str, deque[JobEvent]] = defaultdict(deque)
        self._subscribers: dict[str, set[JobEventSubscription]] = defaultdict(set)

    def publish(
        self,
        job_id: str,
        event: str,
        payload: dict[str, Any] | None = None,
    ) -> JobEvent:
        payload_copy = dict(payload or {})
        payload_copy.setdefault("job_id", job_id)
        now = time.monotonic()
        with self._lock:
            self._next_event_ids[job_id] += 1
            stored = JobEvent(
                job_id=job_id,
                event_id=self._next_event_ids[job_id],
                event=event,
                payload=payload_copy,
                created_at=now,
            )
            self._remember_event(stored)
            subscribers = tuple(self._subscribers.get(job_id, ()))
        for subscriber in subscribers:
            self._offer(subscriber, stored)
        return stored

    def subscribe(self, job_id: str, *, replay_after_id: int | None = None) -> JobEventSubscription:
        queue: Queue[JobEvent] = Queue(maxsize=self._queue_size)
        subscription = JobEventSubscription(broker=self, job_id=job_id, queue=queue)
        with self._lock:
            self._prune_recent_locked(job_id, time.monotonic())
            self._subscribers[job_id].add(subscription)
            replay_events = tuple(self._recent_events.get(job_id, ()))
        for event in replay_events:
            if replay_after_id is not None and event.event_id <= replay_after_id:
                continue
            self._offer(subscription, event)
        return subscription

    def unsubscribe(self, subscription: JobEventSubscription) -> None:
        with self._lock:
            subscribers = self._subscribers.get(subscription.job_id)
            if subscribers is None:
                return
            subscribers.discard(subscription)
            if not subscribers:
                self._subscribers.pop(subscription.job_id, None)

    def subscriber_count(self, job_id: str) -> int:
        with self._lock:
            return len(self._subscribers.get(job_id, ()))

    def _remember_event(self, event: JobEvent) -> None:
        if self._ring_size == 0:
            return
        recent_events = self._recent_events[event.job_id]
        recent_events.append(event)
        while len(recent_events) > self._ring_size:
            recent_events.popleft()
        self._prune_recent_locked(event.job_id, event.created_at)

    def _prune_recent_locked(self, job_id: str, now: float) -> None:
        recent_events = self._recent_events.get(job_id)
        if not recent_events:
            return
        expires_before = now - self._ring_ttl_seconds
        while recent_events and recent_events[0].created_at < expires_before:
            recent_events.popleft()
        if not recent_events:
            self._recent_events.pop(job_id, None)

    def _offer(self, subscription: JobEventSubscription, event: JobEvent) -> None:
        try:
            subscription._queue.put_nowait(event)
            return
        except Full:
            pass
        dropped = self._make_room(subscription)
        if dropped:
            gap = JobEvent(
                job_id=event.job_id,
                event_id=event.event_id,
                event="token_gap",
                payload={
                    "job_id": event.job_id,
                    "dropped_events": dropped,
                    "message": "일부 작성 과정은 건너뛰고 최신 상태를 이어서 보여드릴게요.",
                },
                created_at=time.monotonic(),
            )
            try:
                subscription._queue.put_nowait(gap)
            except Full:
                return
        try:
            subscription._queue.put_nowait(event)
        except Full:
            return

    def _make_room(self, subscription: JobEventSubscription) -> int:
        dropped = 0
        target_room = 2
        while dropped < self._queue_size:
            if subscription._queue.qsize() <= self._queue_size - target_room:
                break
            try:
                subscription._queue.get_nowait()
            except Empty:
                break
            dropped += 1
        return dropped


job_event_broker = JobEventBroker()
