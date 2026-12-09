"""One-time move of the legacy auto-refresh settings onto ``refresh_minutes``.

Before, a plugin on screen was redrawn when its settings had ``autoRefresh``
(minutes), or, if not, when the loop item's ``refresh_interval_seconds`` was
shorter than the rotation interval (derived at display time, for any plugin).
Now the item says it itself: ``PluginReference.refresh_minutes``.

* an explicit ``autoRefresh`` > 0 in the item's settings becomes ``refresh_minutes``;
* otherwise a *live* plugin (its settings.html has an ``autoRefresh`` field, or
  plugin-info.json sets ``default_refresh_minutes`` > 0) whose
  ``refresh_interval_seconds`` is shorter than the rotation interval gets that
  interval; a plugin that is not live (e.g. ai_photo_stylist) is drawn once per
  turn, which is what its settings page always implied.

Idempotent (``schedule_schema``), never overwrites a value already set, leaves
the old fields in place and copies config.json to ``config.json.pre-schedule-v2``
first.
"""

import json
import logging
import os
import re
import shutil

logger = logging.getLogger(__name__)

SCHEMA_KEY = "schedule_schema"
CURRENT_SCHEMA = 2
BACKUP_SUFFIX = ".pre-schedule-v2"

_AUTO_REFRESH_ATTR = re.compile(r"""(?:id|name)\s*=\s*['"]autoRefresh['"]""", re.IGNORECASE)


def tidy_minutes(minutes):
    """30.0 -> 30, so stored values and pages show whole minutes without ".0"."""
    return int(minutes) if float(minutes).is_integer() else minutes


def explicit_minutes(plugin_settings):
    raw = (plugin_settings or {}).get("autoRefresh")
    if raw is None or raw == "" or raw is False:
        return None
    try:
        minutes = float(raw)
    except (TypeError, ValueError):
        return None
    return minutes if minutes > 0 else None


def plugin_is_live(plugin_config):
    """True if the plugin can redraw itself while it is on screen."""
    if not plugin_config:
        return False
    minutes = plugin_config.get("default_refresh_minutes")
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and minutes > 0:
        return True
    plugin_dir = plugin_config.get("plugin_dir")
    if not plugin_dir:
        return False
    try:
        with open(os.path.join(plugin_dir, "settings.html"), encoding="utf-8") as f:
            return _AUTO_REFRESH_ATTR.search(f.read()) is not None
    except OSError:
        return False


def refresh_minutes_for(plugin_config, plugin_settings, refresh_interval_seconds, rotation_seconds):
    """What the old code did while this item was on screen, in minutes (None = nothing)."""
    explicit = explicit_minutes(plugin_settings)
    if explicit is not None:
        return tidy_minutes(explicit)
    if (plugin_is_live(plugin_config) and refresh_interval_seconds
            and 0 < refresh_interval_seconds < rotation_seconds):
        return tidy_minutes(refresh_interval_seconds / 60)
    return None


def migrate_schedule(device_config, write=True):
    """Fill ``refresh_minutes`` from the old fields. Returns True if it migrated."""
    if int(device_config.get_config(SCHEMA_KEY, default=0) or 0) >= CURRENT_SCHEMA:
        return False

    config_file = getattr(device_config, "config_file", None)
    if write and config_file and os.path.isfile(config_file):
        backup = config_file + BACKUP_SUFFIX
        if not os.path.exists(backup):  # keep the very first copy
            shutil.copy2(config_file, backup)

    manager = device_config.get_loop_manager()
    rotation = max(5, int(manager.rotation_interval_seconds or 300))
    items = 0
    for loop in manager.loops:
        for ref in loop.plugin_order:
            if ref.refresh_minutes is None:
                ref.refresh_minutes = refresh_minutes_for(
                    device_config.get_plugin(ref.plugin_id),
                    ref.plugin_settings,
                    ref.refresh_interval_seconds,
                    rotation,
                )
            items += 1

    device_config.update_value(SCHEMA_KEY, CURRENT_SCHEMA)
    if write:
        device_config.write_config()
        logger.info("Schedule migrated to schema %d: %d items", CURRENT_SCHEMA, items)
    return True
