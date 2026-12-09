"""Tests for Flask blueprint routes across all 5 blueprints.

Uses the `client` fixture from conftest.py which provides a Flask test client
with mock DEVICE_CONFIG, REFRESH_TASK, and DISPLAY_MANAGER injected.
"""

import json
import os
import pytest
from unittest.mock import patch, MagicMock
from PIL import Image


# ===========================================================================
# Main Blueprint
# ===========================================================================

class TestMainBlueprint:
    def test_main_page(self, client, flask_app):
        # Need templates to exist — if they don't, we'll get a 500
        # Since templates may reference variables, we test that the route is registered
        with flask_app.test_request_context():
            rules = [r.rule for r in flask_app.url_map.iter_rules()]
            assert "/" in rules

    def test_display_page_registered(self, flask_app):
        with flask_app.test_request_context():
            rules = [r.rule for r in flask_app.url_map.iter_rules()]
            assert "/display" in rules

    def test_current_image_200(self, client, flask_app, tmp_path):
        # Create an image at the path the blueprint expects
        img_path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                "src", "static", "images", "current_image.png")
        if os.path.exists(img_path):
            resp = client.get("/api/current_image")
            assert resp.status_code == 200
            assert resp.content_type == "image/png"
        else:
            # Create it for the test
            os.makedirs(os.path.dirname(img_path), exist_ok=True)
            Image.new("RGB", (800, 480), "white").save(img_path)
            try:
                resp = client.get("/api/current_image")
                assert resp.status_code == 200
            finally:
                os.remove(img_path)

    def test_current_image_404_when_missing(self, client, flask_app):
        with patch("blueprints.main.os.path.exists", return_value=False):
            resp = client.get("/api/current_image")
            assert resp.status_code == 404

    def test_current_image_304_not_modified(self, client, flask_app):
        # Ensure the image exists at the path the blueprint expects
        img_path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                "src", "static", "images", "current_image.png")
        created = False
        if not os.path.exists(img_path):
            os.makedirs(os.path.dirname(img_path), exist_ok=True)
            Image.new("RGB", (800, 480), "white").save(img_path)
            created = True
        try:
            resp1 = client.get("/api/current_image")
            assert resp1.status_code == 200
            last_modified = resp1.headers.get("Last-Modified")
            assert last_modified is not None

            resp2 = client.get("/api/current_image", headers={
                "If-Modified-Since": last_modified
            })
            assert resp2.status_code == 304
        finally:
            if created:
                os.remove(img_path)

    def test_plugin_order_valid(self, client):
        resp = client.post("/api/plugin_order",
                          data=json.dumps({"order": ["clock", "weather"]}),
                          content_type="application/json")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True

    def test_plugin_order_invalid(self, client):
        resp = client.post("/api/plugin_order",
                          data=json.dumps({"order": "not-a-list"}),
                          content_type="application/json")
        assert resp.status_code == 400

    def test_toggle_loop_enable(self, client):
        resp = client.post("/toggle_loop",
                          data=json.dumps({"enabled": True}),
                          content_type="application/json")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["enabled"] is True

    def test_toggle_loop_disable(self, client):
        resp = client.post("/toggle_loop",
                          data=json.dumps({"enabled": False}),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_toggle_loop_missing_field(self, client):
        resp = client.post("/toggle_loop",
                          data=json.dumps({}),
                          content_type="application/json")
        assert resp.status_code == 400

    def test_weather_location_empty(self, client):
        resp = client.get("/api/weather_location")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["latitude"] is None


# ===========================================================================
# Settings Blueprint
# ===========================================================================

class TestSettingsBlueprint:
    def test_settings_page_registered(self, flask_app):
        with flask_app.test_request_context():
            rules = [r.rule for r in flask_app.url_map.iter_rules()]
            assert "/settings" in rules

    def test_waveshare_epd_backup_restore_preserves_local_driver(self, tmp_path):
        from blueprints.settings import _backup_waveshare_epd, _restore_waveshare_epd

        repo_dir = tmp_path
        epd_dir = repo_dir / "src" / "display" / "waveshare_epd"
        epd_dir.mkdir(parents=True)
        local_driver = epd_dir / "epd7in3e.py"
        local_driver.write_text("# downloaded driver\n")
        (epd_dir / "__pycache__").mkdir()
        (epd_dir / "__pycache__" / "epd7in3e.pyc").write_bytes(b"cached")

        backup_dir = _backup_waveshare_epd(str(repo_dir))
        import shutil
        shutil.rmtree(epd_dir)

        _restore_waveshare_epd(str(repo_dir), backup_dir)

        assert local_driver.read_text() == "# downloaded driver\n"
        assert not (epd_dir / "__pycache__" / "epd7in3e.pyc").exists()

    def test_save_settings_valid(self, client):
        resp = client.post("/save_settings", data={
            "deviceName": "TestPi",
            "orientation": "horizontal",
            "timezoneName": "US/Central",
            "timeFormat": "12h",
            "saturation": "1.0",
            "brightness": "1.0",
            "sharpness": "1.0",
            "contrast": "1.0",
        })
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    def test_save_settings_preserves_unposted_image_settings(self, client, flask_app):
        cfg = flask_app.config["DEVICE_CONFIG"]
        cfg.get_config.side_effect = lambda key=None, default=None: (
            {"future_profile": "safe", "inky_saturation": 0.7}
            if key == "image_settings"
            else "US/Central"
            if key == "timezone"
            else {}
        )

        resp = client.post("/save_settings", data={
            "deviceName": "TestPi",
            "orientation": "horizontal",
            "timezoneName": "US/Central",
            "timeFormat": "12h",
            "saturation": "1.0",
            "sharpness": "1.0",
            "contrast": "1.0",
            "einkOptimizationEnabled": "on",
        })

        assert resp.status_code == 200
        saved_settings = cfg.update_config.call_args.args[0]
        assert saved_settings["image_settings"]["future_profile"] == "safe"
        assert saved_settings["image_settings"]["inky_saturation"] == 0.7
        assert saved_settings["image_settings"]["eink_optimization_enabled"] is True

    def test_save_settings_stores_checkboxes_as_booleans(self, client, flask_app):
        """A checkbox posts "on" or nothing; device.json should hold True/False.

        Every consumer only tests truthiness, so "on" happened to work — but it
        left a string in the config file, and the same handler already gets
        this right for einkOptimizationEnabled and the schedule toggles.
        """
        cfg = flask_app.config["DEVICE_CONFIG"]

        resp = client.post("/save_settings", data={
            "deviceName": "TestPi",
            "orientation": "horizontal",
            "timezoneName": "US/Central",
            "timeFormat": "12h",
            "saturation": "1.0",
            "brightness": "1.0",
            "sharpness": "1.0",
            "contrast": "1.0",
            "invertImage": "on",
            "showPluginIcon": "on",
            # logSystemStats omitted: an unchecked box posts nothing at all.
        })

        assert resp.status_code == 200
        saved = cfg.update_config.call_args.args[0]
        assert saved["inverted_image"] is True
        assert saved["show_plugin_icon"] is True
        assert saved["log_system_stats"] is False

    def test_save_settings_missing_timezone(self, client):
        resp = client.post("/save_settings", data={
            "timeFormat": "12h",
        })
        assert resp.status_code == 400

    def test_save_settings_invalid_time_format(self, client):
        resp = client.post("/save_settings", data={
            "timezoneName": "US/Central",
            "timeFormat": "invalid",
        })
        assert resp.status_code == 400


# ===========================================================================
# Plugin Blueprint
# ===========================================================================

class TestPluginBlueprint:
    def test_plugin_not_found(self, client):
        resp = client.get("/plugin/nonexistent_plugin_xyz")
        assert resp.status_code == 404

    def _plugins_root(self, tmp_path):
        """Build a plugins root with a sibling directory sharing its prefix."""
        plugins = tmp_path / "plugins"
        (plugins / "clock").mkdir(parents=True)
        (plugins / "clock" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        sibling = tmp_path / "plugins_backup"
        sibling.mkdir()
        (sibling / "secret.txt").write_text("not yours")
        return plugins

    def test_plugin_image_served(self, flask_app, tmp_path):
        from blueprints import plugin as plugin_bp_module

        plugins = self._plugins_root(tmp_path)
        with patch.object(plugin_bp_module, "resolve_path", return_value=str(plugins)):
            with flask_app.test_request_context():
                resp = plugin_bp_module.image("clock", "icon.png")
        assert resp.status_code == 200

    def test_plugin_image_rejects_traversal_to_prefix_sibling(self, flask_app, tmp_path):
        """A sibling dir whose name starts with the plugins root is still outside it."""
        from blueprints import plugin as plugin_bp_module

        plugins = self._plugins_root(tmp_path)
        with patch.object(plugin_bp_module, "resolve_path", return_value=str(plugins)):
            with flask_app.test_request_context():
                body, status = plugin_bp_module.image(
                    "clock", "../../plugins_backup/secret.txt"
                )
        assert status == 403

    def test_plugin_image_rejects_escaping_the_plugin_dir(self, flask_app, tmp_path):
        from blueprints import plugin as plugin_bp_module

        plugins = self._plugins_root(tmp_path)
        (plugins / "other").mkdir()
        (plugins / "other" / "private.txt").write_text("not yours either")
        with patch.object(plugin_bp_module, "resolve_path", return_value=str(plugins)):
            with flask_app.test_request_context():
                body, status = plugin_bp_module.image("clock", "../other/private.txt")
        assert status == 403

    def test_stocks_get_settings(self, client):
        resp = client.get("/plugin/stocks/settings")
        assert resp.status_code == 200

    def test_stocks_save_settings(self, client):
        resp = client.post("/plugin/stocks/settings",
                          data=json.dumps({"settings": {"autoRefresh": True}}),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_stocks_save_settings_missing(self, client):
        resp = client.post("/plugin/stocks/settings",
                          data=json.dumps({}),
                          content_type="application/json")
        assert resp.status_code == 400

    def test_stocks_get_tickers(self, client):
        resp = client.get("/plugin/stocks/tickers")
        assert resp.status_code == 200

    def test_stocks_save_tickers_valid(self, client, flask_app):
        # Set up existing tickers
        cfg = flask_app.config["DEVICE_CONFIG"]
        cfg.get_config.side_effect = None
        cfg.get_config.return_value = [
            {"symbol": "AAPL", "name": "Apple"},
            {"symbol": "MSFT", "name": "Microsoft"},
        ]
        resp = client.post("/plugin/stocks/tickers",
                          data=json.dumps({"tickers": ["AAPL", "MSFT"]}),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_stocks_save_tickers_invalid(self, client):
        resp = client.post("/plugin/stocks/tickers",
                          data=json.dumps({"tickers": "not-a-list"}),
                          content_type="application/json")
        assert resp.status_code == 400

    def test_stocks_remove_ticker_not_found(self, client):
        resp = client.delete("/plugin/stocks/tickers/FAKE")
        assert resp.status_code == 404

    def test_stocks_add_ticker_missing(self, client):
        resp = client.post("/plugin/stocks/tickers/add",
                          data=json.dumps({}),
                          content_type="application/json")
        assert resp.status_code == 400

    def test_update_now_async(self, client):
        resp = client.post("/update_now_async", data={
            "plugin_id": "clock",
        })
        assert resp.status_code == 202


# ===========================================================================
# Loops Blueprint
# ===========================================================================

class TestLoopsBlueprint:
    def test_loops_page_registered(self, flask_app):
        with flask_app.test_request_context():
            rules = [r.rule for r in flask_app.url_map.iter_rules()]
            assert "/loops" in rules

    def test_create_loop(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        lm.add_loop.return_value = True
        resp = client.post("/create_loop",
                          data=json.dumps({
                              "name": "Test Loop",
                              "start_time": "09:00",
                              "end_time": "17:00",
                          }),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_create_loop_missing_fields(self, client):
        resp = client.post("/create_loop",
                          data=json.dumps({"name": "Incomplete"}),
                          content_type="application/json")
        assert resp.status_code == 400

    def test_create_loop_duplicate(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        lm.add_loop.return_value = False
        resp = client.post("/create_loop",
                          data=json.dumps({
                              "name": "Dup",
                              "start_time": "09:00",
                              "end_time": "17:00",
                          }),
                          content_type="application/json")
        assert resp.status_code == 400

    def test_update_loop(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        lm.update_loop.return_value = True
        resp = client.post("/update_loop",
                          data=json.dumps({
                              "old_name": "Old",
                              "new_name": "New",
                              "start_time": "08:00",
                              "end_time": "20:00",
                          }),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_update_loop_not_found(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        lm.update_loop.return_value = False
        resp = client.post("/update_loop",
                          data=json.dumps({
                              "old_name": "Nope",
                              "new_name": "Still Nope",
                              "start_time": "08:00",
                              "end_time": "20:00",
                          }),
                          content_type="application/json")
        assert resp.status_code == 404

    def test_delete_loop(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        mock_loop = MagicMock()
        lm.get_loop.return_value = mock_loop
        resp = client.post("/delete_loop",
                          data=json.dumps({"loop_name": "Test"}),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_delete_loop_not_found(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        lm.get_loop.return_value = None
        resp = client.post("/delete_loop",
                          data=json.dumps({"loop_name": "Ghost"}),
                          content_type="application/json")
        assert resp.status_code == 404

    def test_add_plugin_to_loop(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        cfg = flask_app.config["DEVICE_CONFIG"]
        mock_loop = MagicMock()
        mock_loop.add_plugin.return_value = True
        mock_loop.plugin_order = []
        lm.get_loop.return_value = mock_loop
        cfg.get_plugin.return_value = {"id": "clock", "display_name": "Clock"}
        resp = client.post("/add_plugin_to_loop",
                          data=json.dumps({
                              "loop_name": "Default",
                              "plugin_id": "clock",
                              "refresh_interval_seconds": 300,
                          }),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_add_plugin_loop_not_found(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        lm.get_loop.return_value = None
        resp = client.post("/add_plugin_to_loop",
                          data=json.dumps({
                              "loop_name": "Missing",
                              "plugin_id": "clock",
                          }),
                          content_type="application/json")
        assert resp.status_code == 404

    def test_remove_plugin_from_loop(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        mock_loop = MagicMock()
        mock_loop.remove_plugin.return_value = True
        lm.get_loop.return_value = mock_loop
        resp = client.post("/remove_plugin_from_loop",
                          data=json.dumps({
                              "loop_name": "Default",
                              "plugin_id": "clock",
                          }),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_remove_plugin_not_in_loop(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        mock_loop = MagicMock()
        mock_loop.remove_plugin.return_value = False
        lm.get_loop.return_value = mock_loop
        resp = client.post("/remove_plugin_from_loop",
                          data=json.dumps({
                              "loop_name": "Default",
                              "plugin_id": "ghost",
                          }),
                          content_type="application/json")
        assert resp.status_code == 404

    def test_reorder_plugins(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        mock_loop = MagicMock()
        lm.get_loop.return_value = mock_loop
        resp = client.post("/reorder_plugins",
                          data=json.dumps({
                              "loop_name": "Default",
                              "plugin_ids": ["weather", "clock"],
                          }),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_reorder_plugins_loop_not_found(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        lm.get_loop.return_value = None
        resp = client.post("/reorder_plugins",
                          data=json.dumps({
                              "loop_name": "Missing",
                              "plugin_ids": [],
                          }),
                          content_type="application/json")
        assert resp.status_code == 404

    def test_update_rotation_interval(self, client, flask_app):
        resp = client.post("/update_rotation_interval",
                          data=json.dumps({"interval": 10, "unit": "minute"}),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_update_rotation_interval_missing(self, client):
        resp = client.post("/update_rotation_interval",
                          data=json.dumps({}),
                          content_type="application/json")
        assert resp.status_code == 400

    def test_toggle_loop_randomize(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        mock_loop = MagicMock()
        mock_loop.randomize = False
        lm.get_loop.return_value = mock_loop
        resp = client.post("/toggle_loop_randomize",
                          data=json.dumps({"loop_name": "Default"}),
                          content_type="application/json")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["randomize"] is True

    def test_toggle_loop_randomize_not_found(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        lm.get_loop.return_value = None
        resp = client.post("/toggle_loop_randomize",
                          data=json.dumps({"loop_name": "Missing"}),
                          content_type="application/json")
        assert resp.status_code == 404

    def test_update_plugin_settings(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        mock_loop = MagicMock()
        mock_ref = MagicMock()
        mock_ref.plugin_id = "clock"
        mock_loop.plugin_order = [mock_ref]
        lm.get_loop.return_value = mock_loop
        resp = client.post("/update_plugin_settings",
                          data=json.dumps({
                              "loop_name": "Default",
                              "plugin_id": "clock",
                              "plugin_settings": {"face": "Digital"},
                          }),
                          content_type="application/json")
        assert resp.status_code == 200

    def test_update_plugin_settings_loop_not_found(self, client, flask_app):
        lm = flask_app.config["DEVICE_CONFIG"].get_loop_manager()
        lm.get_loop.return_value = None
        resp = client.post("/update_plugin_settings",
                          data=json.dumps({
                              "loop_name": "Missing",
                              "plugin_id": "clock",
                              "plugin_settings": {},
                          }),
                          content_type="application/json")
        assert resp.status_code == 404

    @patch("blueprints.loops.get_http_session")
    def test_search_city(self, mock_session, client):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "results": [{
                "name": "Dallas",
                "country": "US",
                "admin1": "Texas",
                "latitude": 32.78,
                "longitude": -96.80,
            }]
        }
        mock_session.return_value.get.return_value = mock_resp
        resp = client.post("/search_city",
                          data=json.dumps({"city_name": "Dallas"}),
                          content_type="application/json")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert len(data["cities"]) == 1

    def test_search_city_empty(self, client):
        resp = client.post("/search_city",
                          data=json.dumps({"city_name": ""}),
                          content_type="application/json")
        assert resp.status_code == 400


# ===========================================================================
# API Keys Blueprint
# ===========================================================================

class TestApiKeysBlueprint:
    def test_apikeys_page_registered(self, flask_app):
        with flask_app.test_request_context():
            rules = [r.rule for r in flask_app.url_map.iter_rules()]
            assert "/api-keys" in rules

    @patch("blueprints.apikeys.get_env_path")
    def test_save_apikeys_valid(self, mock_env_path, client, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("")
        mock_env_path.return_value = str(env_file)

        resp = client.post("/api-keys/save",
                          data=json.dumps({
                              "entries": [
                                  {"key": "OPENAI_API_KEY", "value": "sk-test123"},
                                  {"key": "NASA_API_KEY", "value": "DEMO_KEY"},
                              ]
                          }),
                          content_type="application/json")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True

    @patch("blueprints.apikeys.get_env_path")
    def test_save_apikeys_invalid_key_format(self, mock_env_path, client, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("")
        mock_env_path.return_value = str(env_file)

        resp = client.post("/api-keys/save",
                          data=json.dumps({
                              "entries": [
                                  {"key": "123-INVALID", "value": "test"},
                              ]
                          }),
                          content_type="application/json")
        assert resp.status_code == 400

    @patch("blueprints.apikeys.get_env_path")
    def test_save_apikeys_key_too_long(self, mock_env_path, client, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("")
        mock_env_path.return_value = str(env_file)

        resp = client.post("/api-keys/save",
                          data=json.dumps({
                              "entries": [
                                  {"key": "A" * 101, "value": "test"},
                              ]
                          }),
                          content_type="application/json")
        assert resp.status_code == 400

    @patch("blueprints.apikeys.get_env_path")
    def test_save_apikeys_keep_existing(self, mock_env_path, client, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("EXISTING_KEY=secret_value\n")
        mock_env_path.return_value = str(env_file)

        resp = client.post("/api-keys/save",
                          data=json.dumps({
                              "entries": [
                                  {"key": "EXISTING_KEY", "keepExisting": True},
                              ]
                          }),
                          content_type="application/json")
        assert resp.status_code == 200

    @patch("blueprints.apikeys.get_env_path")
    def test_save_apikeys_empty(self, mock_env_path, client, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("")
        mock_env_path.return_value = str(env_file)

        resp = client.post("/api-keys/save",
                          data=json.dumps({"entries": []}),
                          content_type="application/json")
        assert resp.status_code == 200


class TestLoopItemRefreshMinutes:
    """The loop item form stores refresh_minutes; clients that omit it get the migration's answer."""

    @pytest.fixture
    def real(self, flask_app):
        from model import LoopManager
        cfg = flask_app.config["DEVICE_CONFIG"]
        mgr = LoopManager.from_dict({"rotation_interval_seconds": 300, "loops": [
            {"name": "L", "start_time": "00:00", "end_time": "24:00", "plugin_order": []}]})
        cfg.get_loop_manager.return_value = mgr
        cfg.get_plugin.return_value = {"id": "clock", "display_name": "Clock",
                                       "default_refresh_minutes": 1}
        return mgr

    def _post(self, client, path, **body):
        return client.post(path, data=json.dumps(body), content_type="application/json")

    def test_add_stores_the_explicit_value(self, client, real):
        r = self._post(client, "/add_plugin_to_loop", loop_name="L", plugin_id="clock",
                       refresh_interval_seconds=1800, refresh_minutes=20, plugin_settings={})
        assert r.status_code == 200
        assert real.get_loop("L").plugin_order[0].refresh_minutes == 20

    def test_update_to_zero_clears_it(self, client, real):
        self._post(client, "/add_plugin_to_loop", loop_name="L", plugin_id="clock",
                   refresh_minutes=20, plugin_settings={})
        self._post(client, "/update_plugin_settings", loop_name="L", plugin_id="clock",
                   refresh_minutes=0, plugin_settings={})
        ref = real.get_loop("L").plugin_order[0]
        assert ref.refresh_minutes is None
        assert "refresh_minutes" not in ref.to_dict()

    def test_junk_value_means_off(self, client, real):
        self._post(client, "/add_plugin_to_loop", loop_name="L", plugin_id="clock",
                   refresh_minutes="soon", plugin_settings={})
        assert real.get_loop("L").plugin_order[0].refresh_minutes is None

    def test_client_without_the_field_gets_the_migration_rule(self, client, real):
        # clock is live and 60 s < the 300 s rotation -> 1 minute
        self._post(client, "/add_plugin_to_loop", loop_name="L", plugin_id="clock",
                   refresh_interval_seconds=60, plugin_settings={})
        assert real.get_loop("L").plugin_order[0].refresh_minutes == 1

    def test_edit_page_shows_the_current_value_and_loops_page_the_label(self, client, real):
        self._post(client, "/add_plugin_to_loop", loop_name="L", plugin_id="clock",
                   refresh_minutes=20, plugin_settings={})
        page = client.get("/loops").get_data(as_text=True)
        assert "Redraws every 20 min" in page
        self._post(client, "/update_plugin_settings", loop_name="L", plugin_id="clock",
                   refresh_minutes=0, plugin_settings={})
        assert "Once per turn" in client.get("/loops").get_data(as_text=True)
