"""Pure scheduling model: which loop is active and when the display next changes.

No I/O, no clock reads, no dependency on the config or runner classes. The
caller passes a :class:`SchedState` snapshot and ``now``; :func:`next_events`
answers "what changes the screen next, and when". The loop runner, the ESP32
sleep calculation and the schedule preview are meant to share this one
answer instead of each re-deriving it (see DashESP docs/scheduling-redesign.md).

Concepts (one field each):

* **Window**   ``LoopSpec.start_min`` / ``end_min`` - when a loop is eligible.
  Overlapping windows: the shortest wins, ties go to the earlier loop.
* **Advance**  ``LoopSpec.advance_seconds`` - how often the loop moves to its
  next plugin, counted from the window's start time (a 10:30 window advancing
  every 4 h changes at 10:30, 14:30, 18:30 ...). ``None`` inherits the global
  value, ``0`` shows one plugin per window.
* **Refresh**  ``ItemSpec.refresh_seconds`` - re-render the plugin that is on
  screen every N seconds. ``None`` means only when it becomes current.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

# Intervals shorter than this, or that do not divide a day, are not aligned.
ALIGN_MIN_SECONDS = 600
_SECONDS_PER_DAY = 86400
_MINUTES_PER_DAY = 1440

EventKind = Literal["pending", "window_change", "advance", "refresh"]


@dataclass(frozen=True)
class ItemSpec:
    plugin_id: str
    refresh_seconds: int | None = None


@dataclass(frozen=True)
class LoopSpec:
    name: str
    start_min: int  # minutes after local midnight, 0..1440
    end_min: int
    items: tuple[ItemSpec, ...] = ()
    advance_seconds: int | None = None

    @property
    def window_minutes(self) -> int:
        """Length of the window; a start == end window covers the whole day."""
        return (self.end_min - self.start_min) % _MINUTES_PER_DAY or _MINUTES_PER_DAY

    def is_active_at(self, minute_of_day: int) -> bool:
        if self.start_min <= self.end_min:
            return self.start_min <= minute_of_day < self.end_min
        return minute_of_day >= self.start_min or minute_of_day < self.end_min


@dataclass(frozen=True)
class SchedState:
    """Snapshot of config plus what the runner has done so far."""

    loops: tuple[LoopSpec, ...]
    global_advance_seconds: int
    last_active_loop: str | None = None  # loop of the frame on screen
    current_index: int | None = None  # item on screen within that loop
    last_display: datetime | None = None


@dataclass(frozen=True)
class Event:
    at: datetime
    kind: EventKind
    loop: str | None  # loop that is (or becomes) active; None = quiet window
    plugin_id: str | None = None


def parse_hhmm(value: str) -> int:
    """``"06:30"`` -> 390; ``"24:00"`` -> 1440."""
    hh, mm = value.split(":")
    minutes = int(hh) * 60 + int(mm)
    if not 0 <= minutes <= _MINUTES_PER_DAY:
        raise ValueError(f"time out of range: {value!r}")
    return minutes


def aligned_due_at(last: datetime, interval_seconds: int) -> datetime:
    """Next time an every-``interval_seconds`` action is due after ``last``.

    Counting the interval from ``last`` makes the phase follow whenever the
    runner (re)started (14:40 -> :41 every hour), which then collides with loop
    boundaries. For intervals of at least ``ALIGN_MIN_SECONDS`` that divide a
    day, use multiples of local midnight instead, never sooner than half an
    interval after ``last``. Other intervals keep ``last + interval``.
    """
    plain = last + timedelta(seconds=interval_seconds)
    if interval_seconds < ALIGN_MIN_SECONDS or _SECONDS_PER_DAY % interval_seconds != 0:
        return plain
    midnight = last.replace(hour=0, minute=0, second=0, microsecond=0)
    earliest = last + timedelta(seconds=interval_seconds / 2)
    slots = math.ceil((earliest - midnight).total_seconds() / interval_seconds)
    return midnight + timedelta(seconds=slots * interval_seconds)


def _minute_of_day(dt: datetime) -> int:
    return dt.hour * 60 + dt.minute


def active_loop(loops: tuple[LoopSpec, ...], dt: datetime) -> LoopSpec | None:
    """Loop that owns ``dt``: shortest window among loops that have items."""
    minute = _minute_of_day(dt)
    candidates = [lp for lp in loops if lp.items and lp.is_active_at(minute)]
    if not candidates:
        return None
    return min(candidates, key=lambda lp: lp.window_minutes)  # min() keeps list order on ties


def find_overlaps(loops: tuple[LoopSpec, ...]) -> list[tuple[str, str]]:
    """Pairs of loops whose windows share at least one minute of the day.

    The scheduler resolves overlaps (shortest window wins) but the user should
    be told, since the longer loop is silently hidden for that stretch. A loop
    with no items shows nothing, so it is not reported (e.g. the empty
    all-day "Default" a fresh install starts with).
    """
    loops = tuple(lp for lp in loops if lp.items)
    masks = [[lp.is_active_at(m) for m in range(_MINUTES_PER_DAY)] for lp in loops]
    pairs: list[tuple[str, str]] = []
    for i in range(len(loops)):
        for j in range(i + 1, len(loops)):
            if any(a and b for a, b in zip(masks[i], masks[j])):
                pairs.append((loops[i].name, loops[j].name))
    return pairs


def _window_start(loop: LoopSpec, now: datetime) -> datetime:
    """Start of the occurrence of ``loop``'s window that contains ``now``."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight + timedelta(minutes=loop.start_min)
    return start - timedelta(days=1) if start > now else start


def _next_window_change(
    loops: tuple[LoopSpec, ...], now: datetime, current: LoopSpec | None
) -> tuple[datetime | None, Event | None]:
    """``(leave_at, next_start)`` for the loop that is active at ``now``.

    ``leave_at`` is the first boundary where a different loop (or none) becomes
    active. ``next_start`` is the first boundary from there on where some loop
    is active, which is the next time the screen changes because of windows.
    Entering a gap with no loop does not change the screen (the frame is kept),
    so it is a ``leave_at`` but not an event.
    """
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    boundaries: set[datetime] = set()
    for lp in loops:
        for minute in (lp.start_min, lp.end_min):
            for day in (0, 1, 2):
                boundaries.add(midnight + timedelta(days=day, minutes=minute))
    current_name = current.name if current else None
    leave_at: datetime | None = None
    for boundary in sorted(b for b in boundaries if b > now):
        nxt = active_loop(loops, boundary)
        if leave_at is None:
            if (nxt.name if nxt else None) == current_name:
                continue
            leave_at = boundary
        if nxt is not None:
            return leave_at, Event(boundary, "window_change", nxt.name)
    return leave_at, None


def next_events(state: SchedState, now: datetime) -> list[Event]:
    """Events that change the screen, soonest first.

    An event with ``at <= now`` is due immediately (``pending`` when the active
    loop has not been rendered yet). Later events that would be pre-empted by an
    earlier window change or advance are dropped, since the screen changes then
    anyway.
    """
    current = active_loop(state.loops, now)
    events: list[Event] = []

    leave_at, change = _next_window_change(state.loops, now, current)
    if change is not None:
        events.append(change)

    if current is None:
        return sorted(events, key=lambda e: e.at)

    window_start = _window_start(current, now)
    if (
        state.last_active_loop != current.name
        or state.last_display is None
        or state.last_display < window_start  # last shown in an earlier occurrence
    ):
        events.append(Event(now, "pending", current.name))
        return sorted(events, key=lambda e: e.at)

    horizon = leave_at

    advance = current.advance_seconds
    if advance is None:
        advance = state.global_advance_seconds
    if advance and advance > 0:
        # First slot (window start + k * advance) after what is on screen; it is
        # restart-proof because it depends only on the window and the last display.
        k = int((state.last_display - window_start).total_seconds() // advance) + 1
        due = window_start + timedelta(seconds=k * advance)
        if horizon is None or due < horizon:
            events.append(Event(due, "advance", current.name))
            horizon = due if horizon is None else min(horizon, due)

    idx = state.current_index
    if idx is not None and 0 <= idx < len(current.items):
        item = current.items[idx]
        if item.refresh_seconds and item.refresh_seconds > 0:
            due = aligned_due_at(state.last_display, item.refresh_seconds)
            if horizon is None or due < horizon:
                events.append(Event(due, "refresh", current.name, item.plugin_id))

    return sorted(events, key=lambda e: e.at)


def simulate(state: SchedState, start: datetime, hours: float = 24) -> list[Event]:
    """Display changes between ``start`` and ``start + hours``, assuming the
    runner acts on every event the moment it is due and picks plugins in order.

    Returns one ``Event`` per frame change (``pending`` = a loop's window start,
    or the first frame after a restart; ``advance``; ``refresh``) with the
    plugin shown. Randomised loops are shown in order, which is only an
    approximation of what will really be picked.
    """
    end = start + timedelta(hours=hours)
    now = start
    shown: list[Event] = []
    for _ in range(2000):  # guard against a pathological config
        events = next_events(state, now)
        if not events:
            break
        ev = events[0]
        at = max(ev.at, now)
        if at > end:
            break
        now = at
        if ev.kind == "window_change":
            continue  # the loop's own "pending" event is the frame change
        loop = next((lp for lp in state.loops if lp.name == ev.loop), None)
        if loop is None or not loop.items:
            break
        cur = state.current_index
        if ev.kind == "refresh":
            idx = cur if cur is not None else 0
        elif state.last_active_loop == loop.name and cur is not None:
            idx = (cur + 1) % len(loop.items)
        else:
            idx = 0
        shown.append(Event(now, ev.kind, loop.name, loop.items[idx].plugin_id))
        state = replace(state, last_active_loop=loop.name, current_index=idx, last_display=now)
    return shown
