"""Old autoRefresh / refresh_interval_seconds -> refresh_minutes, once, with a backup."""

import json

import pytest

from model import LoopManager
from schedule_migration import (
    BACKUP_SUFFIX,
    CURRENT_SCHEMA,
    SCHEMA_KEY,
    migrate_schedule,
    plugin_is_live,
    refresh_minutes_for,
)


class FakeConfig:
    def __init__(self, tmp_path, loops, plugins, rotation=300, schema=None):
        self.config_file = str(tmp_path / "device.json")
        self.values = {} if schema is None else {SCHEMA_KEY: schema}
        self.loop_manager = LoopManager.from_dict({"rotation_interval_seconds": rotation, "loops": loops})
        self.plugins = {p["id"]: p for p in plugins}
        with open(self.config_file, "w") as f:
            json.dump({"original": True}, f)
        self.writes = 0

    def get_config(self, key, default=None):
        return self.values.get(key, default)

    def update_value(self, key, value, write=False):
        self.values[key] = value

    def write_config(self):
        self.writes += 1

    def get_loop_manager(self):
        return self.loop_manager

    def get_plugin(self, plugin_id):
        return self.plugins.get(plugin_id)


def live_plugin(tmp_path, pid):
    d = tmp_path / pid
    d.mkdir()
    (d / "settings.html").write_text('<input type="hidden" id="autoRefresh" name="autoRefresh">')
    return {"id": pid, "plugin_dir": str(d)}


def plain_plugin(tmp_path, pid):
    d = tmp_path / pid
    d.mkdir()
    (d / "settings.html").write_text("<input name='x'>")
    return {"id": pid, "plugin_dir": str(d)}


def item(pid, interval, **settings):
    return {"plugin_id": pid, "refresh_interval_seconds": interval, "plugin_settings": settings}


def loops(*items):
    return [{"name": "d", "start_time": "00:00", "end_time": "24:00", "plugin_order": list(items)}]


class TestPluginIsLive:
    def test_settings_field(self, tmp_path):
        assert plugin_is_live(live_plugin(tmp_path, "clock"))

    def test_plain_settings_page_is_not_live(self, tmp_path):
        assert not plugin_is_live(plain_plugin(tmp_path, "ai_photo_stylist"))

    def test_default_refresh_minutes_in_plugin_info(self):
        assert plugin_is_live({"id": "x", "default_refresh_minutes": 5})
        assert not plugin_is_live({"id": "x", "default_refresh_minutes": 0})
        assert not plugin_is_live({"id": "x", "default_refresh_minutes": True})

    def test_unknown_plugin(self):
        assert not plugin_is_live(None)


class TestRefreshMinutesFor:
    live = {"id": "c", "default_refresh_minutes": 1}

    def test_explicit_wins_even_for_a_plain_plugin(self):
        assert refresh_minutes_for({"id": "p"}, {"autoRefresh": "15"}, 3600, 14400) == 15

    def test_blank_or_zero_explicit_falls_through(self):
        assert refresh_minutes_for(self.live, {"autoRefresh": "0"}, 60, 300) == 1

    def test_live_plugin_derives_from_a_shorter_interval(self):
        assert refresh_minutes_for(self.live, {}, 60, 300) == 1

    def test_interval_not_shorter_than_rotation(self):
        assert refresh_minutes_for(self.live, {}, 300, 300) is None

    def test_plain_plugin_never_derives(self):
        assert refresh_minutes_for({"id": "p"}, {}, 60, 300) is None


class TestMigrate:
    def test_fills_refresh_minutes_and_marks_the_schema(self, tmp_path):
        cfg = FakeConfig(
            tmp_path,
            loops(item("clock", 60), item("ai_photo_stylist", 3600), item("w", 14400, autoRefresh="20")),
            [live_plugin(tmp_path, "clock"), plain_plugin(tmp_path, "ai_photo_stylist"),
             plain_plugin(tmp_path, "w")],
            rotation=14400,
        )
        assert migrate_schedule(cfg) is True
        refs = cfg.loop_manager.loops[0].plugin_order
        assert [r.refresh_minutes for r in refs] == [1, None, 20]
        assert cfg.values[SCHEMA_KEY] == CURRENT_SCHEMA and cfg.writes == 1

    def test_backup_is_the_untouched_original_and_kept_on_rerun(self, tmp_path):
        cfg = FakeConfig(tmp_path, loops(item("clock", 60)), [live_plugin(tmp_path, "clock")])
        migrate_schedule(cfg)
        backup = cfg.config_file + BACKUP_SUFFIX
        assert json.load(open(backup)) == {"original": True}

    def test_second_run_does_nothing(self, tmp_path):
        cfg = FakeConfig(tmp_path, loops(item("clock", 60)), [live_plugin(tmp_path, "clock")])
        migrate_schedule(cfg)
        assert migrate_schedule(cfg) is False
        assert cfg.writes == 1

    def test_already_migrated_schema_is_skipped(self, tmp_path):
        cfg = FakeConfig(tmp_path, loops(item("clock", 60)), [], schema=CURRENT_SCHEMA)
        assert migrate_schedule(cfg) is False
        assert cfg.loop_manager.loops[0].plugin_order[0].refresh_minutes is None

    def test_existing_refresh_minutes_is_not_overwritten(self, tmp_path):
        cfg = FakeConfig(tmp_path, loops(item("clock", 60)), [live_plugin(tmp_path, "clock")])
        cfg.loop_manager.loops[0].plugin_order[0].refresh_minutes = 45
        migrate_schedule(cfg)
        assert cfg.loop_manager.loops[0].plugin_order[0].refresh_minutes == 45

    def test_write_false_changes_nothing_on_disk(self, tmp_path):
        cfg = FakeConfig(tmp_path, loops(item("clock", 60)), [live_plugin(tmp_path, "clock")])
        migrate_schedule(cfg, write=False)
        assert cfg.writes == 0 and not (tmp_path / ("device.json" + BACKUP_SUFFIX)).exists()
