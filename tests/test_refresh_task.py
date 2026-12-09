"""Tests for the critical path: RefreshTask + action classes + display pipeline.

Coverage:
  - ManualRefresh / AutoRefresh / LoopRefresh action class unit tests
  - End-to-end smoke test: manual_update → Clock plugin → display_manager.display_image()
  - _compute_sleep_time: sleep interval, auto-refresh, blanked-display, first-run
  - _determine_refresh_action: manual priority, loop rotation, auto-refresh, standalone
  - _execute_refresh_action: plugin-not-found error, plugin-returns-None, display called
"""

import os
import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from PIL import Image

from refresh_task import (
    RefreshTask, ManualRefresh, AutoRefresh, LoopRefresh, MIN_AUTO_REFRESH_GAP, MAX_SCHEDULE_WAIT,
)
from model import Loop, LoopManager, PluginReference

NOW = datetime(2026, 12, 8, 12, 0, 10, tzinfo=timezone.utc)


def use_loops(task_config, *loops, rotation=300):
    """Replace the mock loop manager with a real one built from loop dicts."""
    mgr = LoopManager.from_dict({"rotation_interval_seconds": rotation, "loops": list(loops)})
    task_config.get_loop_manager.return_value = mgr
    return mgr


def day_loop(*items, name="d", start="00:00", end="24:00", advance_seconds=None):
    data = {"name": name, "start_time": start, "end_time": end, "plugin_order": list(items)}
    if advance_seconds is not None:
        data["advance_seconds"] = advance_seconds
    return data


def item(plugin_id="clock", refresh_minutes=None):
    d = {"plugin_id": plugin_id, "refresh_interval_seconds": 60, "plugin_settings": {}}
    if refresh_minutes is not None:
        d["refresh_minutes"] = refresh_minutes
    return d


def showing(task, loop_name="d", index=0, seconds_ago=0, now=NOW):
    """Pretend plugin `index` of `loop_name` was displayed `seconds_ago` seconds before `now`."""
    task._get_current_datetime = MagicMock(return_value=now)
    task.last_active_loop_name = loop_name
    task.last_display_time = now - timedelta(seconds=seconds_ago)
    mgr = task.device_config.get_loop_manager()
    mgr.get_loop(loop_name).current_plugin_index = index


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_plugin():
    """A plugin that returns a valid 800x480 PIL image."""
    plugin = MagicMock()
    plugin.config = {"image_settings": []}
    plugin.generate_image.return_value = Image.new("RGB", (800, 480), "navy")
    return plugin


@pytest.fixture
def task_config(tmp_path):
    """A device_config mock rich enough to run RefreshTask."""
    cfg = MagicMock()
    cfg.get_resolution.return_value = (800, 480)
    cfg.current_image_file = str(tmp_path / "current.jpg")
    cfg.plugin_image_dir = str(tmp_path / "plugins")
    os.makedirs(cfg.plugin_image_dir, exist_ok=True)

    # Blank current image so the task doesn't fail on first load
    Image.new("RGB", (800, 480), "black").save(cfg.current_image_file)

    def config_side_effect(key=None, default=None):
        values = {
            "orientation": "horizontal",
            "timezone": "UTC",
            "loop_enabled": True,
            "display_type": "mock",
            "show_plugin_icon": False,
            "auto_refresh_tracking": {},
        }
        if key is None:
            return dict(values)
        return values.get(key, default)

    cfg.get_config.side_effect = config_side_effect
    cfg.get_loop_override.return_value = None
    cfg.get_plugin.return_value = None

    loop_mgr = MagicMock()
    loop_mgr.loops = []
    loop_mgr.rotation_interval_seconds = 300
    loop_mgr.determine_active_loop.return_value = None
    cfg.get_loop_manager.return_value = loop_mgr

    refresh_info = MagicMock()
    refresh_info.plugin_id = None
    refresh_info.image_hash = None
    cfg.get_refresh_info.return_value = refresh_info

    return cfg


@pytest.fixture
def mock_display():
    """A display_manager mock that records display_image calls."""
    display = MagicMock()
    display._display_blanked = False
    display.supports_fast_refresh.return_value = True
    return display


# ---------------------------------------------------------------------------
# Action class unit tests — no threading required
# ---------------------------------------------------------------------------

class TestManualRefresh:
    def test_execute_calls_generate_image(self, mock_plugin, task_config):
        action = ManualRefresh("clock", {"face": "digital"})
        result = action.execute(mock_plugin, task_config, datetime.now(timezone.utc))

        mock_plugin.generate_image.assert_called_once_with({"face": "digital"}, task_config)
        assert isinstance(result, Image.Image)

    def test_metadata(self):
        action = ManualRefresh("weather", {"units": "imperial"})
        assert action.get_plugin_id() == "weather"
        assert action.get_refresh_info()["refresh_type"] == "Manual Update"
        assert action.get_refresh_info()["plugin_id"] == "weather"


class TestAutoRefresh:
    def test_execute_calls_generate_image(self, mock_plugin, task_config):
        action = AutoRefresh("stocks", {"tickers": "AAPL"})
        result = action.execute(mock_plugin, task_config, datetime.now(timezone.utc))

        mock_plugin.generate_image.assert_called_once_with({"tickers": "AAPL"}, task_config)
        assert isinstance(result, Image.Image)

    def test_metadata(self):
        action = AutoRefresh("stocks", {})
        assert action.get_plugin_id() == "stocks"
        assert action.get_refresh_info()["refresh_type"] == "Auto Refresh"

    def test_none_settings_becomes_empty_dict(self, mock_plugin, task_config):
        """None settings should not crash generate_image call."""
        action = AutoRefresh("clock", None)
        action.execute(mock_plugin, task_config, datetime.now(timezone.utc))
        mock_plugin.generate_image.assert_called_once_with({}, task_config)


class TestLoopRefresh:
    def test_metadata(self):
        loop = MagicMock()
        loop.name = "Morning"
        plugin_ref = MagicMock()
        plugin_ref.plugin_id = "clock"

        action = LoopRefresh(loop, plugin_ref)
        assert action.get_plugin_id() == "clock"
        info = action.get_refresh_info()
        assert info["refresh_type"] == "Loop"
        assert info["loop"] == "Morning"
        assert info["plugin_id"] == "clock"

    def test_execute_generates_and_caches_image(self, mock_plugin, task_config, tmp_path):
        loop = MagicMock()
        loop.name = "Default"
        plugin_ref = MagicMock()
        plugin_ref.plugin_id = "clock"
        plugin_ref.plugin_settings = {"face": "analog"}
        plugin_ref.should_refresh.return_value = True

        action = LoopRefresh(loop, plugin_ref)
        result = action.execute(mock_plugin, task_config, datetime.now(timezone.utc))

        mock_plugin.generate_image.assert_called_once_with({"face": "analog"}, task_config)
        assert isinstance(result, Image.Image)

        # Cached JPEG should be written to plugin_image_dir
        cache_path = os.path.join(task_config.plugin_image_dir, "loop_clock.jpg")
        assert os.path.exists(cache_path)

    def test_execute_always_generates_even_when_data_is_fresh(self, mock_plugin, task_config, tmp_path):
        """refresh_interval_seconds no longer gates rendering."""
        loop = MagicMock()
        loop.name = "Default"
        plugin_ref = MagicMock()
        plugin_ref.plugin_id = "clock"
        plugin_ref.plugin_settings = {}
        plugin_ref.should_refresh.return_value = False

        cache_path = os.path.join(task_config.plugin_image_dir, "loop_clock.jpg")
        Image.new("RGB", (800, 480), "green").save(cache_path, "JPEG")

        action = LoopRefresh(loop, plugin_ref)
        result = action.execute(mock_plugin, task_config, datetime.now(timezone.utc))

        mock_plugin.generate_image.assert_called_once()
        assert isinstance(result, Image.Image)


# ---------------------------------------------------------------------------
# End-to-end smoke test: the critical path through RefreshTask
# ---------------------------------------------------------------------------

class TestRefreshTaskCriticalPath:
    """
    Verifies that the full path works:
      manual_update(ManualRefresh) → _run picks it up → execute() → display_manager.display_image()

    Uses the real Clock plugin (no network, pure PIL render) and a mock display.
    Plugin registry must be pre-loaded so get_plugin_instance("clock") succeeds.
    """

    @pytest.fixture
    def clock_plugin_config(self):
        """Minimal plugin config dict matching what device_config.get_plugin() returns."""
        return {
            "id": "clock",
            "display_name": "Clock",
            "class": "Clock",
            "image_settings": [],
        }

    def test_manual_update_clock_reaches_display(self, task_config, mock_display, clock_plugin_config):
        from plugins.plugin_registry import load_plugins, PLUGIN_CLASSES

        # Ensure Clock is registered
        if "clock" not in PLUGIN_CLASSES:
            load_plugins([clock_plugin_config])

        # Wire config to return clock plugin config for get_plugin("clock")
        task_config.get_plugin.side_effect = lambda pid: clock_plugin_config if pid == "clock" else None

        task = RefreshTask(task_config, mock_display)

        # Suppress filesystem status writes
        task._set_global_status = MagicMock()
        task._stop_splash_if_needed = MagicMock()

        task.start()
        try:
            action = ManualRefresh("clock", {"face": "digital", "showTitle": "false"})
            task.manual_update(action)

            mock_display.display_image.assert_called_once()
            image_arg = mock_display.display_image.call_args[0][0]
            assert isinstance(image_arg, Image.Image)
            assert image_arg.size[0] > 0 and image_arg.size[1] > 0
        finally:
            task.stop()

    def test_manual_update_plugin_not_found_does_not_crash(self, task_config, mock_display):
        """If plugin config is missing, _run logs an error but doesn't crash or hang."""
        task_config.get_plugin.return_value = None  # simulate unconfigured plugin

        task = RefreshTask(task_config, mock_display)
        task._set_global_status = MagicMock()
        task._stop_splash_if_needed = MagicMock()

        task.start()
        try:
            action = ManualRefresh("nonexistent_plugin", {})
            task.manual_update(action)  # should return without crashing
            mock_display.display_image.assert_not_called()
        finally:
            task.stop()


# ---------------------------------------------------------------------------
# _compute_sleep_time unit tests
# ---------------------------------------------------------------------------

class TestComputeSleepTime:
    def _make_task(self, task_config, mock_display):
        task = RefreshTask(task_config, mock_display)
        task._set_global_status = MagicMock()
        task._stop_splash_if_needed = MagicMock()
        return task

    def test_returns_loop_interval_by_default(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task.first_run = False
        loop_mgr = task_config.get_loop_manager()
        loop_mgr.rotation_interval_seconds = 300
        task_config.get_loop_override.return_value = None

        sleep_time, use_auto, ar_secs = task._compute_sleep_time(loop_mgr)

        assert sleep_time == 300
        assert use_auto is False
        assert ar_secs is None

    def test_first_run_always_uses_3s(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task.first_run = True
        loop_mgr = task_config.get_loop_manager()
        loop_mgr.rotation_interval_seconds = 300
        task_config.get_loop_override.return_value = None

        sleep_time, _, _ = task._compute_sleep_time(loop_mgr)
        assert sleep_time == 3

    def test_blanked_display_extends_to_300s(self, task_config, mock_display):
        mock_display._display_blanked = True
        task = self._make_task(task_config, mock_display)
        task.first_run = False
        loop_mgr = task_config.get_loop_manager()
        loop_mgr.rotation_interval_seconds = 60
        task_config.get_loop_override.return_value = None

        sleep_time, _, _ = task._compute_sleep_time(loop_mgr)
        assert sleep_time == 300

    def test_refresh_event_sets_flag_and_waits_until_it_is_due(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task.first_run = False
        use_loops(task_config, day_loop(item(refresh_minutes=1), advance_seconds=0))
        showing(task, seconds_ago=10)

        sleep_time, use_auto, ar_secs = task._compute_sleep_time(task_config.get_loop_manager())
        assert use_auto is True
        assert ar_secs == 60
        assert sleep_time == pytest.approx(50)

    def test_waits_for_the_advance_slot_counted_from_the_window_start(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task.first_run = False
        use_loops(task_config, day_loop(item(), item("weather"), start="10:30", end="23:00",
                                        advance_seconds=14400))
        now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
        showing(task, seconds_ago=30, now=now)

        sleep_time, use_auto, _ = task._compute_sleep_time(task_config.get_loop_manager())
        assert use_auto is False
        assert sleep_time == MAX_SCHEDULE_WAIT  # 14:30 is 2.5 h away; looked at again in 15 min
        assert task._next_event[0] == "advance"
        assert task._next_event[1] == pytest.approx(2.5 * 3600)

    def test_a_loop_with_no_future_event_polls_at_the_rotation_interval(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task.first_run = False
        use_loops(task_config, day_loop(item(), advance_seconds=0))
        showing(task, seconds_ago=30)
        # Whole-day single loop, once per window: nothing is scheduled before midnight's horizon
        sleep_time, use_auto, _ = task._compute_sleep_time(task_config.get_loop_manager())
        assert use_auto is False and sleep_time > 0


# ---------------------------------------------------------------------------
# _determine_refresh_action unit tests
# ---------------------------------------------------------------------------

class TestDetermineRefreshAction:
    def _make_task(self, task_config, mock_display):
        task = RefreshTask(task_config, mock_display)
        task._set_global_status = MagicMock()
        task._stop_splash_if_needed = MagicMock()
        return task

    def _base_config_side(self, key=None, default=None):
        vals = {
            "loop_enabled": True,
            "log_system_stats": False,
            "orientation": "horizontal",
            "timezone": "UTC",
            "display_type": "mock",
            "auto_refresh_tracking": {},
        }
        if key is None:
            return dict(vals)
        return vals.get(key, default)

    def test_manual_update_takes_priority(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task_config.get_config.side_effect = self._base_config_side

        action = ManualRefresh("clock", {})
        task.manual_update_request = action

        loop_mgr = task_config.get_loop_manager()
        loop_mgr.rotation_interval_seconds = 300
        latest_refresh = task_config.get_refresh_info()
        current_dt = datetime.now(timezone.utc)

        result = task._determine_refresh_action(current_dt, latest_refresh, loop_mgr, False, None)

        assert result is action
        assert task.manual_update_request == ()

    def test_loop_rotation_due_on_first_run(self, task_config, mock_display):
        """Nothing shown yet: the active loop's window is 'pending' and is due immediately."""
        task = self._make_task(task_config, mock_display)
        task_config.get_config.side_effect = self._base_config_side
        task.manual_update_request = ()
        loop_mgr = use_loops(task_config, day_loop(item("clock"), item("weather")))
        task._get_current_datetime = MagicMock(return_value=NOW)

        result = task._determine_refresh_action(NOW, task_config.get_refresh_info(), loop_mgr, False, None)

        assert isinstance(result, LoopRefresh)
        assert result.get_plugin_id() == "clock"
        assert task.last_active_loop_name == "d"

    def test_nothing_due_between_events(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task_config.get_config.side_effect = self._base_config_side
        loop_mgr = use_loops(task_config, day_loop(item("clock"), item("weather"), advance_seconds=14400))
        showing(task, seconds_ago=5)  # shown just after the 12:00 slot; the next one is 16:00
        assert task._determine_refresh_action(NOW, task_config.get_refresh_info(), loop_mgr, False, None) is None

    def test_advance_slot_rotates_to_the_next_plugin(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task_config.get_config.side_effect = self._base_config_side
        loop_mgr = use_loops(task_config, day_loop(item("clock"), item("weather"), advance_seconds=14400))
        # shown at 03:59, the 04:00 slot has arrived
        now = datetime(2026, 12, 8, 4, 0, 1, tzinfo=timezone.utc)
        showing(task, seconds_ago=62, now=now)
        loop_mgr.get_loop("d").current_plugin_index = 0
        result = task._determine_refresh_action(now, task_config.get_refresh_info(), loop_mgr, False, None)
        assert isinstance(result, LoopRefresh) and result.get_plugin_id() == "weather"

    def test_due_refresh_redraws_the_plugin_on_screen(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task_config.get_config.side_effect = self._base_config_side
        loop_mgr = use_loops(task_config, day_loop(item("clock", refresh_minutes=1), advance_seconds=0))
        showing(task, seconds_ago=61)
        task.auto_refresh_plugin_settings = {"face": "digital"}
        latest = task_config.get_refresh_info()
        latest.plugin_id = "clock"

        result = task._determine_refresh_action(NOW, latest, loop_mgr, True, 60)

        assert isinstance(result, AutoRefresh) and result.get_plugin_id() == "clock"

    def test_plugin_without_refresh_minutes_is_not_redrawn(self, task_config, mock_display):
        """ai_photo_stylist: a stored 60 s interval on a plain plugin never redraws it."""
        task = self._make_task(task_config, mock_display)
        task_config.get_config.side_effect = self._base_config_side
        loop_mgr = use_loops(task_config, day_loop(item("ai_photo_stylist"), advance_seconds=0))
        showing(task, seconds_ago=3600)
        latest = task_config.get_refresh_info()
        latest.plugin_id = "ai_photo_stylist"
        assert task._determine_refresh_action(NOW, latest, loop_mgr, False, None) is None

    def test_returns_none_when_loop_disabled_and_already_displayed(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task_config.get_loop_override.return_value = None
        task.manual_update_request = ()
        task._displayed_this_boot = True

        def cfg_no_loop(key=None, default=None):
            vals = {"loop_enabled": False, "log_system_stats": False}
            if key is None:
                return dict(vals)
            return vals.get(key, default)

        task_config.get_config.side_effect = cfg_no_loop

        loop_mgr = task_config.get_loop_manager()
        loop_mgr.rotation_interval_seconds = 300
        latest_refresh = task_config.get_refresh_info()
        current_dt = datetime.now(timezone.utc)

        result = task._determine_refresh_action(current_dt, latest_refresh, loop_mgr, False, None)
        assert result is None

    def test_manual_clears_request_from_queue(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task_config.get_config.side_effect = self._base_config_side

        action = ManualRefresh("weather", {"units": "imperial"})
        task.manual_update_request = action

        loop_mgr = task_config.get_loop_manager()
        result = task._determine_refresh_action(
            datetime.now(timezone.utc), task_config.get_refresh_info(), loop_mgr, False, None
        )

        assert result is action
        assert task.manual_update_request == ()  # cleared


# ---------------------------------------------------------------------------
# _execute_refresh_action unit tests
# ---------------------------------------------------------------------------

class TestExecuteRefreshAction:
    def _make_task(self, task_config, mock_display):
        task = RefreshTask(task_config, mock_display)
        task._set_global_status = MagicMock()
        task._stop_splash_if_needed = MagicMock()
        return task

    def test_plugin_not_found_sets_error_status(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)
        task_config.get_plugin.return_value = None

        loop_mgr = task_config.get_loop_manager()
        action = ManualRefresh("missing_plugin", {})
        task._execute_refresh_action(action, datetime.now(timezone.utc),
                                     task_config.get_refresh_info(), loop_mgr)

        mock_display.display_image.assert_not_called()
        task._set_global_status.assert_called_with("error", "Plugin not found: missing_plugin")

    def test_plugin_returns_none_skips_display(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display)

        plugin_cfg = {"id": "clock", "display_name": "Clock", "class": "Clock", "image_settings": []}
        task_config.get_plugin.return_value = plugin_cfg

        mock_plugin = MagicMock()
        mock_plugin.config = {"image_settings": []}
        mock_plugin.generate_image.return_value = None  # simulate grace-period skip

        loop_mgr = task_config.get_loop_manager()
        action = ManualRefresh("clock", {})

        with patch("refresh_task.get_plugin_instance", return_value=mock_plugin):
            task._execute_refresh_action(action, datetime.now(timezone.utc),
                                         task_config.get_refresh_info(), loop_mgr)

        mock_display.display_image.assert_not_called()

    def test_successful_render_calls_display_image(self, task_config, mock_display):
        from plugins.plugin_registry import load_plugins, PLUGIN_CLASSES

        plugin_cfg = {"id": "clock", "display_name": "Clock", "class": "Clock", "image_settings": []}
        if "clock" not in PLUGIN_CLASSES:
            load_plugins([plugin_cfg])
        task_config.get_plugin.side_effect = lambda pid: plugin_cfg if pid == "clock" else None

        task = self._make_task(task_config, mock_display)
        loop_mgr = task_config.get_loop_manager()
        action = ManualRefresh("clock", {"face": "digital", "showTitle": "false"})

        task._execute_refresh_action(action, datetime.now(timezone.utc),
                                     task_config.get_refresh_info(), loop_mgr)

        mock_display.display_image.assert_called_once()
        img_arg = mock_display.display_image.call_args[0][0]
        from PIL import Image as PILImage
        assert isinstance(img_arg, PILImage.Image)


# ---------------------------------------------------------------------------
# Auto-refresh floor on slow (e-ink) displays
# ---------------------------------------------------------------------------

class TestAutoRefreshFloor:
    def _make_task(self, task_config, mock_display, fast):
        mock_display.display.supports_fast_refresh.return_value = fast
        task = RefreshTask(task_config, mock_display)
        task.auto_refresh_plugin_settings = {"autoRefresh": "0.033"}  # 2 s
        return task

    def test_lcd_keeps_fast_auto_refresh(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display, fast=True)
        assert task._get_auto_refresh_seconds() == 2

    def test_eink_auto_refresh_is_at_least_a_minute(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display, fast=False)
        assert task._get_auto_refresh_seconds() == 60

    def test_eink_slower_auto_refresh_unchanged(self, task_config, mock_display):
        task = self._make_task(task_config, mock_display, fast=False)
        task.auto_refresh_plugin_settings = {"autoRefresh": "5"}
        assert task._get_auto_refresh_seconds() == 300


# ---------------------------------------------------------------------------
# Auto-refresh wait counts from the start of the last refresh
# ---------------------------------------------------------------------------

class TestAutoRefreshWait:
    def _make_task(self, task_config, mock_display, seconds_ago, refresh_minutes=0.083):
        task = RefreshTask(task_config, mock_display)
        task.first_run = False
        loop_mgr = use_loops(
            task_config, day_loop(item(refresh_minutes=refresh_minutes), advance_seconds=0)
        )  # 0.083 min = 5 s
        showing(task, seconds_ago=seconds_ago)
        return task, loop_mgr

    def test_render_time_comes_out_of_the_wait(self, task_config, mock_display):
        task, loop_mgr = self._make_task(task_config, mock_display, seconds_ago=2)
        sleep_time, use_auto, _ = task._compute_sleep_time(loop_mgr)
        assert use_auto is True
        assert sleep_time == pytest.approx(3, abs=0.1)

    def test_slow_render_still_pauses_briefly(self, task_config, mock_display):
        task, loop_mgr = self._make_task(task_config, mock_display, seconds_ago=8)
        sleep_time, _, _ = task._compute_sleep_time(loop_mgr)
        assert sleep_time == MIN_AUTO_REFRESH_GAP

    def test_pinned_plugin_gets_eink_floor(self, task_config, mock_display):
        mock_display.display.supports_fast_refresh.return_value = False
        task, loop_mgr = self._make_task(task_config, mock_display, seconds_ago=0)
        task_config.get_loop_override.return_value = {"type": "plugin", "plugin_id": "flight_tracker"}
        base = task_config.get_config.side_effect

        def _side(key=None, default=None):
            if key == "plugin_last_settings_flight_tracker":
                return {"autoRefresh": "0.033"}
            return base(key, default)

        task_config.get_config.side_effect = _side
        _, _, ar_secs = task._compute_sleep_time(loop_mgr)
        assert ar_secs == 60


# ---------------------------------------------------------------------------
# A scheduled render that fails must not leave its event due (no retry spin)
# ---------------------------------------------------------------------------

class TestFailedRenderIsNotRetriedImmediately:
    def _task(self, task_config, mock_display):
        task = RefreshTask(task_config, mock_display)
        task.first_run = False
        task._set_global_status = MagicMock()
        task._stop_splash_if_needed = MagicMock()
        return task

    def _due_pending(self, task_config, task):
        """Nothing shown yet, so the loop is pending now."""
        mgr = use_loops(task_config, day_loop(item("clock"), advance_seconds=14400))
        task._get_current_datetime = MagicMock(return_value=NOW)
        return mgr

    def _next_wait(self, task, mgr):
        return task._compute_sleep_time(mgr)[0]

    def test_plugin_returning_none_counts_as_its_turn(self, task_config, mock_display):
        task = self._task(task_config, mock_display)
        mgr = self._due_pending(task_config, task)
        task_config.get_plugin.return_value = {"id": "clock", "display_name": "Clock", "image_settings": []}
        plugin = MagicMock()
        plugin.config = {"image_settings": []}
        plugin.generate_image.return_value = None
        loop, ref = task._determine_next_plugin_loop_mode(mgr, NOW)
        assert self._next_wait(task, mgr) == MIN_AUTO_REFRESH_GAP  # due right now

        with patch("refresh_task.get_plugin_instance", return_value=plugin):
            task._execute_refresh_action(LoopRefresh(loop, ref), NOW, task_config.get_refresh_info(), mgr)

        assert task.last_display_time == NOW
        assert self._next_wait(task, mgr) > MIN_AUTO_REFRESH_GAP

    def test_unknown_plugin_counts_as_its_turn(self, task_config, mock_display):
        task = self._task(task_config, mock_display)
        mgr = self._due_pending(task_config, task)
        task_config.get_plugin.return_value = None
        loop, ref = task._determine_next_plugin_loop_mode(mgr, NOW)

        task._execute_refresh_action(LoopRefresh(loop, ref), NOW, task_config.get_refresh_info(), mgr)

        assert self._next_wait(task, mgr) > MIN_AUTO_REFRESH_GAP

    def test_manual_update_does_not_move_the_schedule(self, task_config, mock_display):
        task = self._task(task_config, mock_display)
        task_config.get_plugin.return_value = None
        task.last_display_time = None
        task._execute_refresh_action(
            ManualRefresh("clock", {}), NOW, task_config.get_refresh_info(), task_config.get_loop_manager()
        )
        assert task.last_display_time is None

    def test_mark_attempted_is_skipped_for_manual_only(self, task_config, mock_display):
        task = self._task(task_config, mock_display)
        task._mark_attempted(ManualRefresh("clock", {}), NOW)
        assert task.last_display_time is None
        task._mark_attempted(AutoRefresh("clock", {}), NOW)
        assert task.last_display_time == NOW


class TestIdleStatusFromSchedule:
    def test_reports_the_real_time_to_the_next_event_not_the_capped_wait(self, task_config, mock_display):
        task = RefreshTask(task_config, mock_display)
        task.first_run = False
        task._set_global_status = MagicMock()
        mgr = use_loops(task_config, day_loop(item("clock"), item("weather"), start="10:30", end="23:00",
                                              advance_seconds=14400))
        showing(task, seconds_ago=30, now=datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc))

        sleep_time, use_auto, ar = task._compute_sleep_time(mgr)
        assert sleep_time == MAX_SCHEDULE_WAIT
        task._update_idle_status(sleep_time, use_auto, ar, mgr)

        _, detail = task._set_global_status.call_args[0][:2]
        assert detail == "Next plugin in 2.5h"
        kwargs = task._set_global_status.call_args[1]
        assert kwargs["countdown_seconds"] == int(2.5 * 3600)
        assert kwargs["is_auto_refresh"] is False
