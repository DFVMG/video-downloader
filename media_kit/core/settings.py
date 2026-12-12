"""Simple key/value settings saved in the app's support folder."""

import json
import os
import threading

from media_kit.core import paths


def _settings_path() -> str:
    return os.path.join(paths.APP_SUPPORT, "settings.json")


def load_setting(key: str, default):
    try:
        with open(_settings_path()) as f:
            return json.load(f).get(key, default)
    except (OSError, ValueError):
        return default


_SETTINGS_LOCK = threading.Lock()


def save_setting(key: str, value):
    with _SETTINGS_LOCK:          # downloads running side by side may save at the same time
        try:
            path = _settings_path()
            try:
                with open(path) as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = {}
            data[key] = value
            os.makedirs(paths.APP_SUPPORT, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, path)       # never leaves a half-written file
        except OSError:
            pass
