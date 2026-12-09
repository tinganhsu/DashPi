"""Pure scheduler: window priority, advance, refresh, and the 12/8 log scenarios."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from loop_schedule import (
    Event,
    ItemSpec,
    LoopSpec,
    SchedState,
    active_loop,
    aligned_due_at,
    find_overlaps,
    next_events,
    parse_hhmm,
    simulate,
)

TZ = ZoneInfo("Asia/Taipei")


def t(h: int, m: int = 0, s: int = 0, day: int = 8) -> datetime:
    return datetime(2026, 12, day, h, m, s, tzinfo=TZ)


def loop(name, start, end, *plugins, advance=None) -> LoopSpec:
    items = tuple(p if isinstance(p, ItemSpec) else ItemSpec(p) for p in plugins)
    return LoopSpec(name, parse_hhmm(start), parse_hhmm(end), items, advance)


# The 12/8 deployment: night / weather / news / ourpic, all "once per window"
# except ourpic which advances every 4 h.
NIGHT = loop("night", "23:00", "06:00", "apod", advance=0)
WEATHER = loop("weather", "06:00", "10:30", "weather", advance=0)
NEWS = loop("news", "10:30", "12:00", "news", advance=0)
OURPIC = loop("ourpic", "10:30", "23:00", "image_upload", "ai_photo_stylist")
LOOPS = (NIGHT, WEATHER, NEWS, OURPIC)


def state(loops=LOOPS, **kw) -> SchedState:
    return SchedState(loops=loops, global_advance_seconds=14400, **kw)


class TestParse:
    def test_hhmm(self):
        assert parse_hhmm("06:30") == 390
        assert parse_hhmm("24:00") == 1440
        with pytest.raises(ValueError):
            parse_hhmm("25:00")


class TestActiveLoop:
    def test_shortest_window_wins_when_overlapping(self):
        assert active_loop(LOOPS, t(11)).name == "news"  # 1.5 h beats ourpic 12.5 h
        assert active_loop(LOOPS, t(13)).name == "ourpic"

    def test_overnight_window(self):
        assert active_loop(LOOPS, t(23, 30)).name == "night"
        assert active_loop(LOOPS, t(2)).name == "night"
        assert active_loop(LOOPS, t(6)).name == "weather"

    def test_end_is_exclusive(self):
        assert active_loop(LOOPS, t(10, 29, 59)).name == "weather"
        assert active_loop(LOOPS, t(10, 30)).name == "news"

    def test_loop_without_items_is_ignored(self):
        empty = loop("empty", "00:00", "24:00")
        assert active_loop((empty,), t(12)) is None
        assert active_loop((empty, NEWS), t(11)).name == "news"

    def test_tie_goes_to_earlier_loop(self):
        a, b = loop("a", "08:00", "10:00", "p"), loop("b", "09:00", "11:00", "q")
        assert active_loop((a, b), t(9, 30)).name == "a"
        assert active_loop((b, a), t(9, 30)).name == "b"

    def test_whole_day_when_start_equals_end(self):
        full = loop("all", "00:00", "24:00", "p")
        assert full.window_minutes == 1440
        assert active_loop((full,), t(23, 59)).name == "all"


class TestWindowChange:
    def test_early_rtc_wake_sees_boundary_28s_away(self):
        """10:29:32: weather is still active; news starts in 28 s."""
        ev = next_events(
            state(last_active_loop="weather", current_index=0, last_display=t(6)),
            t(10, 29, 32),
        )
        assert ev[0] == Event(t(10, 30), "window_change", "news")

    def test_wakeup_at_22_41_first_event_is_night_at_2300(self):
        """12/8 22:41: ai_photo_stylist (no refresh) must not schedule anything before 23:00."""
        ev = next_events(
            state(
                last_active_loop="ourpic",
                current_index=1,
                last_display=t(22, 40, 51),
            ),
            t(22, 41, 28),
        )
        assert ev[0] == Event(t(23), "window_change", "night")
        assert all(e.kind != "refresh" for e in ev)

    def test_quiet_window_has_only_the_next_start(self):
        gap = (loop("morning", "07:00", "12:00", "p"),)
        ev = next_events(state(gap), t(3))
        assert ev == [Event(t(7), "window_change", "morning")]

    def test_window_end_into_quiet_is_not_an_event(self):
        gap = (loop("morning", "07:00", "12:00", "p", advance=0),)
        ev = next_events(
            state(gap, last_active_loop="morning", current_index=0, last_display=t(8)),
            t(9),
        )
        # Entering a gap keeps the frame; the next screen change is tomorrow's start.
        assert ev == [Event(t(7, day=9), "window_change", "morning")]

    def test_next_day_boundary(self):
        only_morning = (loop("morning", "07:00", "12:00", "p", advance=0),)
        ev = next_events(state(only_morning), t(13))
        assert ev == [Event(t(7, day=9), "window_change", "morning")]


class TestPending:
    def test_unrendered_active_loop_is_due_now(self):
        ev = next_events(state(), t(10, 30, 2))
        assert ev[0] == Event(t(10, 30, 2), "pending", "news")

    def test_never_displayed_is_pending(self):
        ev = next_events(state(last_active_loop="news"), t(11))
        assert ev[0].kind == "pending"

    def test_loop_change_since_last_render_is_pending(self):
        ev = next_events(state(last_active_loop="weather", last_display=t(9), current_index=0), t(10, 31))
        assert ev[0] == Event(t(10, 31), "pending", "news")


class TestAdvance:
    def _on_ourpic(self, **kw):
        return state(last_active_loop="ourpic", current_index=0, **kw)

    def test_once_per_window_never_advances(self):
        ev = next_events(
            state(last_active_loop="news", current_index=0, last_display=t(10, 30)),
            t(11),
        )
        assert [e.kind for e in ev] == ["window_change"]

    def test_slots_count_from_the_window_start_not_from_midnight(self):
        """A 10:30 loop advancing every 4 h changes at 10:30, 14:30, 18:30, 22:30."""
        solo = loop("solo", "10:30", "23:00", "a", "b", advance=14400)
        ev = next_events(
            state((solo,), last_active_loop="solo", current_index=0, last_display=t(10, 30, 5)),
            t(10, 31),
        )
        assert ev[0] == Event(t(14, 30), "advance", "solo")

    def test_loop_hidden_by_a_shorter_window_keeps_its_own_slots(self):
        """ourpic only gets the screen at 12:00, but its slot is still 14:30."""
        ev = next_events(self._on_ourpic(last_display=t(12, 0, 3)), t(12, 1))
        assert ev[0] == Event(t(14, 30), "advance", "ourpic")

    def test_per_loop_advance_overrides_global(self):
        hourly = loop("h", "00:00", "24:00", "a", "b", advance=3600)
        ev = next_events(
            state((hourly,), last_active_loop="h", current_index=0, last_display=t(9, 0, 3)),
            t(9, 5),
        )
        assert ev[0] == Event(t(10), "advance", "h")

    def test_restart_does_not_shift_the_slots(self):
        """12/8: a 14:40:51 restart used to move rotations to :40; slots stay on :30."""
        ev = next_events(self._on_ourpic(last_display=t(14, 40, 51)), t(14, 41))
        assert ev[0] == Event(t(18, 30), "advance", "ourpic")

    def test_a_missed_slot_is_due_immediately(self):
        ev = next_events(self._on_ourpic(last_display=t(14, 35)), t(18, 31))
        assert ev[0] == Event(t(18, 30), "advance", "ourpic")
        assert ev[0].at <= t(18, 31)

    def test_advance_after_window_end_is_dropped(self):
        ev = next_events(self._on_ourpic(last_display=t(22, 35)), t(22, 36))
        assert ev == [Event(t(23), "window_change", "night")]

    def test_advance_after_window_end_into_a_gap_is_dropped(self):
        gap = (loop("morning", "07:00", "12:00", "a", "b", advance=3600),)
        ev = next_events(
            state(gap, last_active_loop="morning", current_index=0, last_display=t(11, 5)),
            t(11, 10),
        )
        assert ev == [Event(t(7, day=9), "window_change", "morning")]

    def test_new_occurrence_of_the_same_loop_is_pending(self):
        """Last shown yesterday in the same loop: today's window start renders again."""
        ev = next_events(
            state(last_active_loop="weather", current_index=0, last_display=t(9, day=7)),
            t(6, 0, 30),
        )
        assert ev[0] == Event(t(6, 0, 30), "pending", "weather")


class TestOverlaps:
    def test_reports_overlapping_pairs(self):
        assert find_overlaps(LOOPS) == [("news", "ourpic")]

    def test_adjacent_windows_do_not_overlap(self):
        assert find_overlaps((NIGHT, WEATHER)) == []

    def test_overnight_overlap_is_found(self):
        late = loop("late", "22:00", "01:00", "p")
        assert find_overlaps((NIGHT, late)) == [("night", "late")]

    def test_empty_loops_are_not_reported(self):
        """A loop with no plugins shows nothing (e.g. a fresh install's empty all-day Default)."""
        empty = loop("empty", "11:00", "13:00")
        assert find_overlaps((NEWS, empty)) == []


class TestRefresh:
    def _loop(self, minutes):
        return loop("all", "00:00", "24:00", ItemSpec("clock", minutes * 60 if minutes else None), "x", advance=0)

    def test_refresh_none_means_never(self):
        ev = next_events(
            state((self._loop(None),), last_active_loop="all", current_index=0, last_display=t(9)),
            t(9, 1),
        )
        assert ev == []

    def test_hourly_refresh_after_restart_lands_on_the_hour(self):
        ev = next_events(
            state((self._loop(60),), last_active_loop="all", current_index=0, last_display=t(14, 40, 51)),
            t(14, 41),
        )
        assert ev == [Event(t(16), "refresh", "all", "clock")]

    def test_refresh_after_the_next_advance_is_dropped(self):
        lp = loop("a", "00:00", "24:00", ItemSpec("clock", 14400), "x", advance=3600)
        ev = next_events(
            state((lp,), last_active_loop="a", current_index=0, last_display=t(9, 0, 1)),
            t(9, 1),
        )
        assert [e.kind for e in ev] == ["advance"]

    def test_only_the_item_on_screen_refreshes(self):
        lp = loop("a", "00:00", "24:00", ItemSpec("clock", 3600), ItemSpec("weather", 1800), advance=0)
        ev = next_events(
            state((lp,), last_active_loop="a", current_index=1, last_display=t(9, 0, 1)),
            t(9, 1),
        )
        assert ev == [Event(t(9, 30), "refresh", "a", "weather")]  # 30 min grid, not clock's hourly 10:00


class TestAlignedDue:
    def test_matches_documented_cases(self):
        assert aligned_due_at(t(14, 40, 51), 3600) == t(16)
        assert aligned_due_at(t(16, 0, 2), 3600) == t(17)
        assert aligned_due_at(t(23, 50), 14400) == t(4, day=9)

    @pytest.mark.parametrize("seconds", [60, 300, 5407])
    def test_short_or_non_dividing_intervals_not_aligned(self, seconds):
        last = t(14, 40, 51)
        assert aligned_due_at(last, seconds) == last + timedelta(seconds=seconds)


class TestSimulate:
    def test_the_12_9_deployment_over_one_day(self):
        loops = (
            loop("night", "23:00", "06:00", "apod", advance=0),
            loop("weather", "06:00", "10:30", "weather", advance=0),
            loop("news", "10:30", "12:00", "news", advance=0),
            loop("ourpic", "10:30", "23:00", "image_upload", "ai_photo_stylist"),
        )
        shown = simulate(state(loops), t(0), 24)
        assert [(e.at.strftime("%H:%M"), e.loop, e.plugin_id, e.kind) for e in shown] == [
            ("00:00", "night", "apod", "pending"),
            ("06:00", "weather", "weather", "pending"),
            ("10:30", "news", "news", "pending"),
            ("12:00", "ourpic", "image_upload", "pending"),
            ("14:30", "ourpic", "ai_photo_stylist", "advance"),
            ("18:30", "ourpic", "image_upload", "advance"),
            ("22:30", "ourpic", "ai_photo_stylist", "advance"),
            ("23:00", "night", "apod", "pending"),
        ]

    def test_refresh_appears_between_advances(self):
        lp = loop("a", "00:00", "24:00", ItemSpec("clock", 3600), "x", advance=14400)
        shown = simulate(state((lp,)), t(0), 6)
        assert [(e.at.strftime("%H:%M"), e.kind, e.plugin_id) for e in shown] == [
            ("00:00", "pending", "clock"),
            ("01:00", "refresh", "clock"),
            ("02:00", "refresh", "clock"),
            ("03:00", "refresh", "clock"),
            ("04:00", "advance", "x"),  # x has no refresh, so nothing more in 6 h
        ]

    def test_empty_config_yields_nothing(self):
        assert simulate(state(()), t(0), 24) == []
