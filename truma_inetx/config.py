"""Configuration: defaults < $TRUMA_DATA_DIR/config.json < environment variables.

Every setting can be given as an environment variable (the Docker way) or
saved in config.json (what the setup UI writes). The environment wins.
"""
import json
import logging
import os
from pathlib import Path

log = logging.getLogger("truma.config")

DATA_DIR = os.environ.get("TRUMA_DATA_DIR", "/data")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
IDENTITY_FILE = os.path.join(DATA_DIR, ".truma_identity.json")

DEFAULTS = {
    # BlueZ adapter ("hci0" or "/org/bluez/hci0")
    "ble_adapter": "/org/bluez/hci0",
    # MQTT broker with Home Assistant discovery; empty host disables MQTT
    "mqtt_host": "",
    "mqtt_port": 1883,
    "mqtt_enabled": False,
    # REST API / setup UI. It can command a gas/diesel heater, so it stays on
    # localhost unless you put it behind something you trust.
    "rest_bind": "127.0.0.1",
    "rest_port": 8090,
    # Home Assistant device naming and which energy entities to expose
    "device_name": "Truma Combi",
    "device_model": "Combi (iNet X)",
    "fuel": "gas",          # "gas" or "diesel" (diesel adds the DieselLevel switch)
    "electric": False,      # Combi E models: expose the 900/1800 W element
    # How Home Assistant shows AirHeating.Mode 0 and 1 (the panel's wording)
    "fan_mode_labels": "Fast,Comfort",
}

# config key -> (environment variable, converter)
ENV = {
    "ble_adapter": ("TRUMA_BLE_ADAPTER", str),
    "mqtt_host": ("TRUMA_MQTT_HOST", str),
    "mqtt_port": ("TRUMA_MQTT_PORT", int),
    "rest_bind": ("TRUMA_REST_BIND", str),
    "rest_port": ("TRUMA_REST_PORT", int),
    "device_name": ("TRUMA_DEVICE_NAME", str),
    "device_model": ("TRUMA_DEVICE_MODEL", str),
    "fuel": ("TRUMA_FUEL", lambda v: v.strip().lower()),
    "electric": ("TRUMA_ELECTRIC", lambda v: v.strip().lower() in ("1", "true", "yes", "on")),
    "fan_mode_labels": ("TRUMA_FAN_MODE_LABELS", str),
}


def _adapter_path(value: str) -> str:
    return value if value.startswith("/") else f"/org/bluez/{value}"


def _load_file() -> dict:
    path = Path(CONFIG_FILE)
    if path.exists():
        try:
            with open(path) as f:
                return json.load(f)
        except Exception as e:
            log.warning("Failed to load config: %s", e)
    return {}


def load() -> dict:
    """Effective config: defaults, then config.json, then the environment."""
    config = dict(DEFAULTS)
    config.update(_load_file())
    for key, (var, conv) in ENV.items():
        if os.environ.get(var):
            config[key] = conv(os.environ[var])
    if os.environ.get("TRUMA_MQTT_HOST"):
        config["mqtt_enabled"] = True
    config["ble_adapter"] = _adapter_path(config["ble_adapter"])
    return config


def save(config: dict):
    path = Path(CONFIG_FILE)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'w') as f:
            json.dump(config, f, indent=2)
        log.info("Config saved")
    except Exception as e:
        log.warning("Failed to save config: %s", e)


def update(updates: dict) -> dict:
    """Merge updates into config.json and return the effective config."""
    saved = _load_file()
    saved.update(updates)
    save(saved)
    return load()
