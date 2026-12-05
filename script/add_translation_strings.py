#!/usr/bin/env python3
"""Update OpenEMS sensor translations from a config entry.

Run with --clean [strings.json] to only convert the existing state names to
sentence case.
"""

import json
from pathlib import Path
import re
import sys
from typing import Any

# CONFIG_ENTRIES_PATH = Path("/workspaces/ha_core/config/.storage/core.config_entries")
# STRINGS_PATH = Path("/workspaces/ha_core/homeassistant/components/openems/strings.json")
CONFIG_ENTRIES_PATH = Path("./core.config_entries")
STRINGS_PATH = Path("custom_components/openems/strings.json")
SNAKE_REPLACE_PATTERN = re.compile(r"[^-a-zA-Z0-9]")
CAMEL_CASE_PATTERN = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
CAMEL_CASE_NAME = re.compile(r"[A-Z][a-z]+(?:[A-Z][a-z0-9]*)+")
CAPITALIZED_WORD = re.compile(r"(?<![.:] )\b[A-Z][a-z]+\b")
WORD = re.compile(r"\b[A-Za-z]+\b")
# all caps words that are kept in enum names like CEI_016
ACRONYMS = {
    "AC",
    "CCS",
    "CEI",
    "CHF",
    "DC",
    "EMS",
    "EUR",
    "MPPT",
    "NG",
    "OK",
    "PV",
    "SEK",
}
# all caps words that are plain English
CAPS_WORDS = {"NO", "OFF", "ON"}
SPELLINGS = {
    "gprs": "GPRS",
    "lan": "LAN",
    "led": "LED",
    "pv": "PV",
    "soc": "SoC",
}
# states of these channels are names (countries, products), keep their spelling
NAME_KEYS = {
    "battery2_protocol",
    "battery_hardware_type",
    "battery_protocol",
    "battery_protocol_arm",
    "currency",
    "goodwe_type",
    "safety_country",
    "safety_country_code",
}


def to_snake_case(name: str) -> str:
    """Convert a name to the format used by the OpenEMS integration."""
    name = SNAKE_REPLACE_PATTERN.sub("_", name).lower()
    return re.sub(r"[_-]{2,}", "_", name).strip("-_")


def translation_key(channel_name: str) -> str:
    """Generate the translation key used by the OpenEMS integration."""
    channel_name = channel_name.removeprefix("_Property")
    return to_snake_case(CAMEL_CASE_PATTERN.sub("_", channel_name))


def _capitalize(name: str) -> str:
    return name[:1].upper() + name[1:]


def _respell(name: str) -> str:
    name = re.sub(r"\bwi-?fi\b", "Wi-Fi", name, flags=re.IGNORECASE)
    return WORD.sub(lambda m: SPELLINGS.get(m[0].lower(), m[0]), name)


def state_name(option_name: str, key: str) -> str:
    """Convert an OpenEMS option name to a sentence case state name."""
    name = re.sub(r",(?=[A-Za-z])", ", ", " ".join(option_name.split()))
    name = name.replace("FENECON", "Fenecon")
    if not re.search("[a-z]", name):
        # Java enum names like BASELINE_MIN_MISSING, keep multi word names
        if " " in name or name in ACRONYMS:
            return name
        words = [
            word if word in ACRONYMS or re.search(r"\d", word) else word.lower()
            for word in name.split("_")
        ]
        return _respell(_capitalize(" ".join(words)))
    if key in NAME_KEYS:
        return name
    if CAMEL_CASE_NAME.fullmatch(name):
        name = CAMEL_CASE_PATTERN.sub(" ", name).lower()
    else:
        name = CAPITALIZED_WORD.sub(lambda m: m[0].lower() if m.start() else m[0], name)
        name = WORD.sub(lambda m: m[0].lower() if m[0] in CAPS_WORDS else m[0], name)
    return _respell(_capitalize(name))


def clean(path: Path) -> None:
    """Convert the existing state names to sentence case."""
    strings = json.loads(path.read_text(encoding="utf-8"))
    for key, sensor in strings["entity"]["sensor"].items():
        for state_key, name in sensor.get("state", {}).items():
            sensor["state"][state_key] = state_name(name, key)
    _write(path, strings)


def _write(path: Path, strings: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(strings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def main() -> None:
    """Update sensor translations for every OpenEMS channel with options."""
    storage = json.loads(CONFIG_ENTRIES_PATH.read_text(encoding="utf-8"))
    openems_entry = next(
        entry
        for entry in storage["data"]["entries"]
        if entry.get("domain") == "openems"
    )
    strings = json.loads(STRINGS_PATH.read_text(encoding="utf-8"))
    sensors = strings.setdefault("entity", {}).setdefault("sensor", {})

    for component in openems_entry["data"]["components"].values():
        for channel in component["channels"]:
            if not isinstance(channel.get("options"), dict) or not channel["options"]:
                continue

            key = translation_key(channel["id"])
            # the library reports the option "Undefined" as None
            state = {
                option_key: state_name(option_name, key)
                for option_name in channel["options"]
                if (option_key := to_snake_case(option_name)) != "undefined"
            }
            if not state:
                continue
            # keys are shared by all components, keep existing spellings
            states = sensors.setdefault(key, {}).setdefault("state", {})
            for option_key, option_name in state.items():
                states.setdefault(option_key, option_name)

    _write(STRINGS_PATH, strings)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--clean"]:
        clean(Path(sys.argv[2]) if len(sys.argv) > 2 else STRINGS_PATH)
    else:
        main()
