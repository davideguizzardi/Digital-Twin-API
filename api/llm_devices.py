"""The device list as the model sees it: short text, one device per line.

getDevicesFast() returns far more than the model needs (states, last events,
manufacturer, power and energy ids, map data, ...). A small model gets lost in
that, so the prompt gets this digest instead. The validator, the links and the
rest of the backend keep using the full list.

    Office Light | device_id=f5f0... | type=light | state_entity_id=light.luce_ufficio | entities: sensor.x_power "Potenza" (power, W)
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

LEGEND = ("Devices, one per line: name | device_id | type | state_entity_id (the main entity, "
          "missing when the device has none: it cannot be controlled) | other entities as entity_id "
          "\"name\" (class, unit). Any listed entity can be used in a trigger or a condition.")

# Every entity can be a trigger or a condition, so none is filtered by kind;
# only a very long list is cut (the count of the rest is shown).
MAX_ENTITIES = 15
MAX_NAME = 60


def _text(value: Any, limit: int = MAX_NAME) -> str:
    text = re.sub(r"[\x00-\x1f\x7f|\"]+", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _type(device: Dict[str, Any]) -> str:
    main = str(device.get("state_entity_id") or "")
    kind = _text(device.get("category") or device.get("device_class"), 30).lower()
    if kind == "notify" or main.startswith("notify."):
        return "phone"          # a device the caregiver can send notifications to
    return kind or (main.split(".", 1)[0] if main else "sensor")


def _entity(entity: Dict[str, Any]) -> str:
    out = str(entity.get("entity_id") or "")
    name = _text(entity.get("name"))
    if name:
        out += f' "{name}"'
    details = [d for d in (_text(entity.get("entity_class"), 30), _text(entity.get("unit_of_measurement"), 10)) if d]
    if details:
        out += f" ({', '.join(details)})"
    return out


def describe_devices(devices: List[Dict[str, Any]]) -> str:
    lines = [LEGEND]
    for device in devices or []:
        if not isinstance(device, dict) or not device.get("device_id"):
            continue
        main = device.get("state_entity_id") or ""
        parts = [_text(device.get("name_by_user") or device.get("name")) or "Unnamed",
                 f"device_id={device['device_id']}",
                 f"type={_type(device)}"]
        if main:
            parts.append(f"state_entity_id={main}")

        others = [e for e in (device.get("list_of_entities") or [])
                  if isinstance(e, dict) and e.get("entity_id") and e["entity_id"] != main]
        if others:
            shown = [_entity(e) for e in others[:MAX_ENTITIES]]
            more = len(others) - MAX_ENTITIES
            parts.append("entities: " + "; ".join(shown) + (f"; +{more} more" if more > 0 else ""))
        lines.append(" | ".join(parts))
    return "\n".join(lines)