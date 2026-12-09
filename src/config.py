"""Device configuration — JSON-backed settings with atomic writes and thread safety."""

import os
import json
import logging
import tempfile
import threading
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash
from model import RefreshInfo, LoopManager
from schedule_migration import migrate_schedule

logger = logging.getLogger(__name__)

class Config:
    # Base path for the project directory
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

    # File paths relative to the script's directory
    config_file = os.path.join(BASE_DIR, "config", "device.json")

    # File path for storing the current image being displayed
    current_image_file = os.path.join(BASE_DIR, "static", "images", "current_image.png")

    # Directory path for storing plugin instance images
    plugin_image_dir = os.path.join(BASE_DIR, "static", "images", "plugins")

    @property
    def builtin_plugins_dir(self):
        """Where the plugins shipped with DashPi live."""
        return os.path.join(self.BASE_DIR, "plugins")

    @property
    def user_plugins_dir(self):
        """Where third-party plugins are installed.

        Beside src/ rather than inside it, so installing one does not mix
        untracked directories into the source tree. The installed layout
        symlinks /usr/local/<app>/src to the checkout and an update deletes
        /usr/local/<app>, so the real path — not the symlinked one — is what
        survives. Read from the environment on each access so a deployment can
        redirect it without touching the code.
        """
        return os.getenv("DASHPI_PLUGINS_DIR") or os.path.join(
            os.path.dirname(os.path.realpath(self.BASE_DIR)), "plugins"
        )

    def __init__(self):
        self._config_lock = threading.Lock()
        self.config = self.read_config()
        self.plugins_list = self.read_plugins_list()
        self.loop_manager = self.load_loop_manager()
        self.refresh_info = self.load_refresh_info()
        try:
            migrate_schedule(self)
        except Exception:
            # Never keep the device from booting; it is retried on the next start.
            logger.exception("Schedule migration failed; continuing with the old fields")
        # Load .env once at startup
        load_dotenv(override=True)

    def read_config(self):
        """Reads the device config JSON file and returns it as a dictionary."""
        logger.debug(f"Reading device config from {self.config_file}")
        with open(self.config_file) as f:
            config = json.load(f)

        logger.debug("Loaded config:\n%s", json.dumps(config, indent=3))

        return config

    def read_plugins_list(self):
        """Reads plugin-info.json from every plugin folder in both plugin roots.

        Each entry gains two derived keys: ``plugin_dir``, because a plugin id
        alone no longer says where the plugin lives, and ``user_installed``,
        which is taken from the root it was found in rather than from a
        ``repository`` key — the install CLI only writes that key when jq is
        available, so a plugin without it would otherwise be unmanageable.

        Built-ins are read first and win any id collision, so dropping a
        directory named after a core plugin into the user root cannot shadow it.
        The base plugin has no plugin-info.json and is therefore excluded.
        """
        plugins_list = []
        seen = set()

        for root, user_installed in ((self.builtin_plugins_dir, False),
                                     (self.user_plugins_dir, True)):
            if not os.path.isdir(root):
                if not user_installed:
                    logger.warning(f"Built-in plugins directory not found: {root}")
                continue

            for plugin in sorted(os.listdir(root)):
                plugin_path = os.path.join(root, plugin)
                if not os.path.isdir(plugin_path) or plugin == "__pycache__":
                    continue

                plugin_info_file = os.path.join(plugin_path, "plugin-info.json")
                if not os.path.isfile(plugin_info_file):
                    continue

                logger.debug(f"Reading plugin info from {plugin_info_file}")
                try:
                    with open(plugin_info_file) as f:
                        plugin_info = json.load(f)
                except (OSError, json.JSONDecodeError) as e:
                    # One malformed third-party plugin must not stop boot.
                    logger.warning(f"Skipping plugin metadata {plugin_info_file}: {e}")
                    continue

                plugin_id = plugin_info.get("id")
                if not plugin_id:
                    logger.warning(f"Plugin metadata has no id: {plugin_info_file}")
                    continue
                if plugin_id in seen:
                    logger.warning(
                        f"Ignoring {plugin_path}: plugin id '{plugin_id}' is already "
                        f"provided by a built-in and cannot be shadowed"
                    )
                    continue

                seen.add(plugin_id)
                plugin_info["plugin_dir"] = plugin_path
                plugin_info["user_installed"] = user_installed
                plugins_list.append(plugin_info)

        return plugins_list

    def reload_plugins(self):
        """Re-scan both plugin roots.

        The list is otherwise read once at startup, so a plugin installed while
        the server is running would stay invisible until a restart. Everything
        that reads plugins goes through get_plugins()/get_plugin(), so
        refreshing this one list is enough.
        """
        self.plugins_list = self.read_plugins_list()

    def write_config(self):
        """Updates the cached config from the model objects and writes to the config file atomically.

        Uses atomic write pattern (write to temp file, then rename) to prevent
        config corruption if power is lost during write. Thread-safe via _config_lock.
        """
        with self._config_lock:
            logger.debug(f"Writing device config to {self.config_file}")
            self.update_value("loop_config", self.loop_manager.to_dict())
            self.update_value("refresh_info", self.refresh_info.to_dict())

            # Atomic write: write to temp file first, then rename
            config_dir = os.path.dirname(self.config_file)
            try:
                with tempfile.NamedTemporaryFile(mode='w', dir=config_dir,
                                                  suffix='.tmp', delete=False) as tmp_file:
                    json.dump(self.config, tmp_file, indent=4)
                    tmp_path = tmp_file.name
                # Atomic rename (on POSIX systems)
                os.replace(tmp_path, self.config_file)
            except Exception as e:
                logger.error(f"Failed to write config atomically: {e}")
                # Fallback to direct write if atomic fails
                try:
                    with open(self.config_file, 'w') as outfile:
                        json.dump(self.config, outfile, indent=4)
                except Exception as fallback_err:
                    logger.error(f"Fallback config write also failed: {fallback_err}")

    def get_config(self, key=None, default=None):
        """Gets the value of a specific configuration key or returns the entire config if none provided."""
        if key is not None:
            return self.config.get(key, default if default is not None else {})
        return self.config

    def get_plugins(self):
        """Returns the list of plugin configurations, sorted by custom order if set."""
        plugin_order = self.config.get('plugin_order', [])

        if not plugin_order:
            return self.plugins_list

        # Create a dict for quick lookup
        plugins_dict = {p['id']: p for p in self.plugins_list}

        # Build ordered list
        ordered = []
        for plugin_id in plugin_order:
            if plugin_id in plugins_dict:
                ordered.append(plugins_dict.pop(plugin_id))

        # Append any remaining plugins not in the order (new plugins)
        ordered.extend(plugins_dict.values())

        return ordered

    def set_plugin_order(self, order):
        """Sets the custom plugin display order."""
        self.update_value('plugin_order', order, write=True)

    def get_plugin(self, plugin_id):
        """Finds and returns a plugin config by its ID."""
        return next((plugin for plugin in self.plugins_list if plugin['id'] == plugin_id), None)

    def get_resolution(self):
        """Returns the display resolution as a tuple (width, height) from the configuration."""
        resolution = self.get_config("resolution")
        width, height = resolution
        return (int(width), int(height))

    def update_config(self, config):
        """Updates the config with the new values provided and writes to the config file."""
        self.config.update(config)
        self.write_config()

    def update_value(self, key, value, write=False):
        """Updates a specific key in the configuration with a new value and optionally writes it to the config file."""
        self.config[key] = value
        if write:
            self.write_config()

    def load_env_key(self, key):
        """Returns the value of an environment variable."""
        return os.getenv(key)

    def reload_env(self):
        """Reloads the .env file. Call after modifying API keys."""
        load_dotenv(override=True)

    def load_refresh_info(self):
        """Loads the refresh information from the config."""
        return RefreshInfo.from_dict(self.get_config("refresh_info"))

    def get_refresh_info(self):
        """Returns the refresh information."""
        return self.refresh_info

    def load_loop_manager(self):
        """Loads the loop manager object from the config."""
        loop_config = self.get_config("loop_config", default={})
        return LoopManager.from_dict(loop_config)

    def get_loop_manager(self):
        """Returns the loop manager."""
        return self.loop_manager

    def get_loop_override(self):
        """Returns the current loop override dict, or None if no override is active."""
        return self.config.get("loop_override")

    def set_loop_override(self, override_dict):
        """Sets a loop override (pin plugin or override loop) and persists."""
        self.update_value("loop_override", override_dict, write=True)

    def clear_loop_override(self):
        """Clears any active loop override and persists."""
        self.update_value("loop_override", None, write=True)

    def set_password(self, password):
        """Hashes and sets the admin password."""
        hashed = generate_password_hash(password)
        self.update_value("admin_password", hashed, write=True)

    def check_password(self, password):
        """Verifies the provided password against the stored hash."""
        hashed = self.config.get("admin_password")
        if not hashed:
            return False
        return check_password_hash(hashed, password)

    def has_password(self):
        """Checks if an admin password has been set."""
        return "admin_password" in self.config and self.config["admin_password"]
