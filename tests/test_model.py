import pytest

from model import Loop, LoopManager, PluginReference

class TestLoop:

    @pytest.mark.parametrize(
        "start,end,current,expected,priority",
        [
            # --- Non-wrapping cases 09:00 <-> 15:00 ---
            ("09:00", "15:00", "08:59", False, 360),  # just before start
            ("09:00", "15:00", "09:00", True, 360),   # exactly at start
            ("09:00", "15:00", "12:00", True, 360),   # during
            ("09:00", "15:00", "14:59", True, 360),   # just before end
            ("09:00", "15:00", "15:00", False, 360),  # exactly at end
            ("09:00", "15:00", "23:00", False, 360),  # way after

            # --- Wrapping cases (crossing midnight) 21:00 <-> 03:00 ---
            ("21:00", "03:00", "20:59", False, 360),  # just before start
            ("21:00", "03:00", "21:00", True, 360),   # exactly at start
            ("21:00", "03:00", "23:59", True, 360),   # before midnight
            ("21:00", "03:00", "00:00", True, 360),   # after midnight, inside
            ("21:00", "03:00", "02:59", True, 360),   # just before end
            ("21:00", "03:00", "03:00", False, 360),  # exactly at end
            ("21:00", "03:00", "11:00", False, 360),  # way after

            # --- Equal start and end 12:00 <-> 12:00 ---
            ("12:00", "12:00", "11:59", False, 0),
            ("12:00", "12:00", "12:00", False, 0),
            ("12:00", "12:00", "12:01", False, 0),

            # --- Midnight boundaries 18:00 <-> 00:00 ---
            ("18:00", "00:00", "17:59", False, 360),  # before start
            ("18:00", "00:00", "23:59", True, 360),   # before end
            ("18:00", "00:00", "00:00", False, 360),  # exactly at end

            # --- Midnight boundaries 00:00 <-> 06:00 ---
            ("00:00", "06:00", "00:00", True, 360),   # start at midnight
            ("00:00", "06:00", "05:59", True, 360),   # before end
            ("00:00", "06:00", "06:00", False, 360),  # exactly at end

            # --- All day 00:00 <-> 24:00 ---
            ("00:00", "24:00", "00:00", True, 1440),   # exactly at start
            ("00:00", "24:00", "10:00", True, 1440),   # during
            ("00:00", "24:00", "24:00", False, 1440),  # exactly at end
        ]
    )
    def test_is_active_and_priority(self, start, end, current, expected, priority):
        loop = Loop("Test Loop", start, end)
        assert loop.is_active(current) == expected
        assert loop.get_priority() == priority

class TestScheduleFields:
    """advance_seconds (per loop) and refresh_minutes (per item) round-trip and stay optional."""

    def test_unset_fields_are_not_written(self):
        loop = Loop("a", "00:00", "24:00", plugin_order=[
            {"plugin_id": "clock", "refresh_interval_seconds": 60}
        ])
        data = loop.to_dict()
        assert "advance_seconds" not in data
        assert "refresh_minutes" not in data["plugin_order"][0]
        assert loop.advance_seconds is None
        assert loop.plugin_order[0].refresh_minutes is None

    def test_round_trip(self):
        data = {
            "name": "a", "start_time": "10:30", "end_time": "23:00",
            "advance_seconds": 14400,
            "plugin_order": [
                {"plugin_id": "clock", "refresh_interval_seconds": 60, "refresh_minutes": 30},
                {"plugin_id": "x", "refresh_interval_seconds": 60},
            ],
        }
        loop = Loop.from_dict(data)
        assert loop.advance_seconds == 14400
        assert [r.refresh_minutes for r in loop.plugin_order] == [30, None]
        out = loop.to_dict()
        assert out["advance_seconds"] == 14400
        assert out["plugin_order"][0]["refresh_minutes"] == 30
        assert "refresh_minutes" not in out["plugin_order"][1]

    def test_zero_advance_means_once_per_window_and_is_kept(self):
        loop = Loop.from_dict({"name": "n", "start_time": "23:00", "end_time": "06:00", "advance_seconds": 0})
        assert loop.advance_seconds == 0
        assert loop.to_dict()["advance_seconds"] == 0

    def test_zero_refresh_minutes_is_kept(self):
        ref = PluginReference.from_dict(
            {"plugin_id": "p", "refresh_interval_seconds": 1, "refresh_minutes": 0}
        )
        assert ref.refresh_minutes == 0
        assert ref.to_dict()["refresh_minutes"] == 0

    def test_legacy_config_loads_through_the_manager(self):
        mgr = LoopManager.from_dict({"rotation_interval_seconds": 300, "loops": [
            {"name": "d", "start_time": "00:00", "end_time": "24:00",
             "plugin_order": [{"plugin_id": "clock", "refresh_interval_seconds": 60}]}
        ]})
        again = LoopManager.from_dict(mgr.to_dict())
        assert again.loops[0].advance_seconds is None
        assert again.loops[0].plugin_order[0].refresh_minutes is None
