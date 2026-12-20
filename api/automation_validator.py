"""Template-driven validation of automations produced by the LLM.

Nothing about the automation format is hard-coded here. The rules live in JSON
templates (see templates/README.md) that are read on every validation, so a
format change means editing a template, not this file.

Public API
----------
validate_automation(automation, devices, services_provider=None) -> list[str]
    Errors found in one automation (empty list = valid). Messages are written
    for the LLM: they name the exact path and what is allowed.

`devices` is whatever the prompt shows to the LLM (e.g. getDevicesFast()["data"]).
Device ids and entity ids are collected from it recursively, so its exact shape
does not matter as long as devices carry "device_id" and "state_entity_id" (and
optionally "entities").

`services_provider(entity_id)` is optional. It must return the flat map of the
services of that entity, {service: {"name", "description", "fields"}}, or None.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

DEFAULT_TEMPLATES_DIR = Path("templates")

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d:[0-5]\d$")
OFFSET_RE = re.compile(r"^-?\d{2}:[0-5]\d:[0-5]\d$")
HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")
DURATION_KEYS = ("hours", "minutes", "seconds")

ServicesProvider = Callable[[str], Optional[Dict[str, Any]]]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _show(value: Any, limit: int = 60) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _names(items, limit: int = 15) -> str:
    items = [str(i) for i in items]
    extra = len(items) - limit
    text = ", ".join(items[:limit])
    return text + f", ... (+{extra} more)" if extra > 0 else text


def _domain(entity_id: Any) -> str:
    return entity_id.split(".", 1)[0] if isinstance(entity_id, str) else ""


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else value


def _get_path(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _flatten_fields(fields: Any) -> Dict[str, Any]:
    """Service fields may be grouped in sections: {section: {fields: {...}}}."""
    out: Dict[str, Any] = {}
    for key, spec in (fields or {}).items():
        if isinstance(spec, dict) and isinstance(spec.get("fields"), dict):
            out.update(_flatten_fields(spec["fields"]))
        else:
            out[key] = spec if isinstance(spec, dict) else {}
    return out


# ---------------------------------------------------------------------------
# What the LLM was allowed to use: devices, entities, services
# ---------------------------------------------------------------------------

class _Context:
    def __init__(self, devices: Any, services_provider: Optional[ServicesProvider]):
        # device_id -> {"main": state_entity_id | None, "entities": set}
        self.devices: Dict[str, Dict[str, Any]] = {}
        self.entities: Set[str] = set()
        self._provider = services_provider
        self._cache: Dict[str, Optional[Dict[str, Any]]] = {}
        self._walk(devices, None)

    def _walk(self, node: Any, inherited: Optional[str]) -> None:
        if isinstance(node, list):
            for item in node:
                self._walk(item, inherited)
            return
        if not isinstance(node, dict):
            return

        device_id = node.get("device_id")
        device_id = device_id if isinstance(device_id, str) and device_id else inherited

        own: Set[str] = set()
        for key in ("entity_id", "state_entity_id"):
            value = node.get(key)
            if isinstance(value, str):
                own.add(value)
            elif isinstance(value, list):
                own.update(v for v in value if isinstance(v, str))
        listed = node.get("entities")
        if isinstance(listed, list):
            own.update(v for v in listed if isinstance(v, str))
        self.entities |= own

        if device_id:
            info = self.devices.setdefault(device_id, {"main": None, "entities": set()})
            info["entities"] |= own
            main = node.get("state_entity_id")
            if isinstance(main, str) and info["main"] is None:
                info["main"] = main

        for key, child in node.items():
            # {"<32 hex id>": {...}}: devices keyed by their id
            child_device = key if isinstance(key, str) and HEX_ID_RE.match(key) else device_id
            if child_device and child_device != device_id and isinstance(child, dict):
                self.devices.setdefault(child_device, {"main": None, "entities": set()})
            if isinstance(child, (dict, list)):
                self._walk(child, child_device)

    def services_for(self, entity_id: str) -> Optional[Dict[str, Any]]:
        if self._provider is None:
            return None
        if entity_id not in self._cache:
            try:
                result = self._provider(entity_id)
            except Exception:  # a failing catalog must not break validation
                result = None
            # getServicesByEntity wraps the services: {"data": {service: {...}}}.
            # A flat {service: {...}} map is accepted too.
            if isinstance(result, dict) and "data" in result:
                inner = result["data"]
                if not (isinstance(inner, dict) and "fields" in inner):  # not a service called "data"
                    result = inner
            self._cache[entity_id] = result if isinstance(result, dict) and result else None
        return self._cache[entity_id]


def known_ids(devices: Any) -> Tuple[Set[str], Set[str]]:
    """(device ids, entity ids) found anywhere in the device list."""
    context = _Context(devices, None)
    return set(context.devices), set(context.entities)


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

class _Templates:
    def __init__(self, root: Any):
        self.root = Path(root)
        self.automation = self._read(self.root / "automation.json")
        self._kinds: Dict[str, Dict[str, Dict[str, Any]]] = {}

    @staticmethod
    def _read(path: Path) -> Dict[str, Any]:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Cannot read automation template {path}: {exc}") from exc

    def kinds(self, directory: str) -> Dict[str, Dict[str, Any]]:
        if directory not in self._kinds:
            folder = self.root / directory
            self._kinds[directory] = {
                p.stem: self._read(p) for p in sorted(folder.glob("*.json"))
            }
        return self._kinds[directory]


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------

class _Validator:
    def __init__(self, templates: _Templates, ctx: _Context):
        self.t = templates
        self.ctx = ctx

    def run(self, automation: Any) -> List[str]:
        if not isinstance(automation, dict):
            return ["automation: must be a JSON object"]
        root = self.t.automation
        return self._object(automation, root.get("fields", {}), "automation", root.get("rules", []))

    # ----- objects -----

    def _object(self, obj: Dict[str, Any], fields: Dict[str, Any], path: str,
                rules: List[Dict[str, Any]]) -> List[str]:
        errors: List[str] = []

        for key in obj:
            if key not in fields:
                errors.append(
                    f"{path}.{key}: is not a supported field here "
                    f"(supported: {_names(fields)}). Remove it."
                )

        for key, spec in fields.items():
            if key not in obj:
                if spec.get("required"):
                    errors.append(f"{path}.{key}: required field is missing")
                continue
            errors += self._value(obj[key], spec, f"{path}.{key}", obj)

        errors += self._rules(rules, obj, path)
        return errors

    # ----- values -----

    def _value(self, value: Any, spec: Dict[str, Any], path: str, parent: Dict[str, Any]) -> List[str]:
        kind = spec.get("type", "any")
        method = getattr(self, f"_t_{kind}", None)
        if method is None:
            raise RuntimeError(f"Template error at {path}: unknown field type {kind!r}")
        return method(value, spec, path, parent)

    @staticmethod
    def _allowed(spec: Dict[str, Any], parent: Dict[str, Any]) -> Optional[List[str]]:
        if "enum" in spec:
            return spec["enum"]
        by = spec.get("enum_by")
        if by:
            selector = parent.get(by["field"])
            values = by.get("values", {})
            if isinstance(selector, str) and selector in values:
                return values[selector]
            return by.get("default")
        return None

    def _t_any(self, value, spec, path, parent):
        return []

    def _t_string(self, value, spec, path, parent):
        if not isinstance(value, str):
            return [f"{path}: must be a string, got {_show(value)}"]
        errors = []
        allowed = self._allowed(spec, parent)
        if allowed is not None and value not in allowed:
            errors.append(f"{path}: {_show(value)} is not valid here; allowed values: {_names(allowed)}")
        if len(value) < spec.get("min_length", 0):
            errors.append(f"{path}: must not be empty")
        if "max_length" in spec and len(value) > spec["max_length"]:
            errors.append(f"{path}: must be at most {spec['max_length']} characters")
        if "pattern" in spec and not re.search(spec["pattern"], value):
            errors.append(f"{path}: {spec.get('message', 'has an invalid format')} (got {_show(value)})")
        return errors

    def _t_number(self, value, spec, path, parent):
        if not _is_number(value):
            return [f"{path}: must be a number (not a string), got {_show(value)}"]
        errors = []
        if "min" in spec and value < spec["min"]:
            errors.append(f"{path}: must be at least {spec['min']}, got {value}")
        if "max" in spec and value > spec["max"]:
            errors.append(f"{path}: must be at most {spec['max']}, got {value}")
        return errors

    def _t_integer(self, value, spec, path, parent):
        if isinstance(value, bool) or not isinstance(value, int):
            return [f"{path}: must be an integer, got {_show(value)}"]
        return self._t_number(value, spec, path, parent)

    def _t_boolean(self, value, spec, path, parent):
        return [] if isinstance(value, bool) else [f"{path}: must be true or false, got {_show(value)}"]

    def _t_time(self, value, spec, path, parent):
        if isinstance(value, str) and TIME_RE.match(value):
            return []
        return [f'{path}: must be a time "hh:mm:ss" (24 hour, with seconds), got {_show(value)}']

    def _t_offset(self, value, spec, path, parent):
        if isinstance(value, str) and OFFSET_RE.match(value):
            return []
        return [f'{path}: must be "hh:mm:ss", with a leading "-" for before, got {_show(value)}']

    def _t_duration(self, value, spec, path, parent):
        if not isinstance(value, dict):
            return [f"{path}: must be an object with hours, minutes and seconds, got {_show(value)}"]
        errors = []
        for key, part in value.items():
            if key not in DURATION_KEYS:
                errors.append(f"{path}.{key}: not allowed (use hours, minutes, seconds)")
            elif isinstance(part, bool) or not isinstance(part, int) or part < 0:
                errors.append(f"{path}.{key}: must be a non-negative integer, got {_show(part)}")
        if not errors and not any(value.get(k, 0) for k in DURATION_KEYS):
            errors.append(f"{path}: must be longer than zero; remove it if no duration is needed")
        return errors

    def _t_list(self, value, spec, path, parent):
        if not isinstance(value, list):
            return [f"{path}: must be a list, got {_show(value)}"]
        errors = []
        if len(value) < spec.get("min_items", 0):
            errors.append(f"{path}: needs at least {spec['min_items']} item(s), got {len(value)}")
        if "max_items" in spec and len(value) > spec["max_items"]:
            errors.append(f"{path}: allows at most {spec['max_items']} item(s), got {len(value)}")
        if spec.get("unique") and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            errors.append(f"{path}: must not contain duplicates")
        items = spec.get("items")
        if items:
            for index, item in enumerate(value):
                errors += self._value(item, items, f"{path}[{index}]", parent)
        return errors

    def _t_object(self, value, spec, path, parent):
        if not isinstance(value, dict):
            return [f"{path}: must be an object, got {_show(value)}"]
        errors = []
        if spec.get("empty") and value:
            errors.append(path + ": must be an empty object {}, got " + _show(value))
        if "fields" in spec:
            errors += self._object(value, spec["fields"], path, spec.get("rules", []))
        return errors

    def _t_device_id(self, value, spec, path, parent):
        if not isinstance(value, str) or not value:
            return [f"{path}: must be a device id string, got {_show(value)}"]
        if self.ctx.devices and value not in self.ctx.devices:
            return [f"{path}: device_id {_show(value)} is not in the device list; use only listed devices"]
        return []

    def _t_entity_id(self, value, spec, path, parent):
        if not isinstance(value, str) or not value:
            return [f"{path}: must be an entity id string, got {_show(value)}"]
        errors = []
        if self.ctx.entities and value not in self.ctx.entities:
            errors.append(f"{path}: entity {_show(value)} is not in the device list; use only listed entities")
        domains = spec.get("domains")
        if domains and _domain(value) not in domains:
            errors.append(f"{path}: must be an entity of domain {' or '.join(domains)}, got {_show(value)}")
        return errors

    def _t_template(self, value, spec, path, parent):
        kinds = self.t.kinds(spec["directory"])
        if not isinstance(value, dict):
            return [f"{path}: must be an object, got {_show(value)}"]

        select = spec.get("select", {})
        if "by_key" in select:
            key = select["by_key"]
            kind = value.get(key)
            if kind is None:
                return [f"{path}.{key}: required field is missing (one of: {_names(kinds)}); "
                        f"this step has the keys: {_names(value) or 'none'}. Use the key "
                        f"\"{key}\" to say which kind it is."]
            if not isinstance(kind, str) or kind not in kinds:
                return [f"{path}.{key}: unknown kind {_show(kind)}; supported: {_names(kinds)}"]
            template = kinds[kind]
        else:
            # Templates that match on exact values ("equals") are tried first, so a
            # step like a phone notification is not taken for a generic device action.
            ordered = sorted(kinds.values(), key=lambda t: "equals" not in t.get("match", {}))
            template = next((t for t in ordered if self._matches(t.get("match", {}), value)), None)
            if template is None:
                known = "; ".join(f"{name}: {t.get('description', '')}" for name, t in kinds.items())
                return [f"{path}: unsupported step {_show(value)}. Supported: {known}"]

        return self._object(value, template.get("fields", {}), path, template.get("rules", []))

    @staticmethod
    def _matches(match: Dict[str, Any], value: Dict[str, Any]) -> bool:
        keys = match.get("has_any_key")
        equals = match.get("equals")
        if not keys and not equals:
            return False
        if keys and not any(k in value for k in keys):
            return False
        if equals and any(value.get(k) != v for k, v in equals.items()):
            return False
        return True

    # ----- rules -----

    def _rules(self, rules: List[Dict[str, Any]], obj: Dict[str, Any], path: str) -> List[str]:
        errors: List[str] = []
        for rule in rules:
            method = getattr(self, f"_r_{rule.get('type')}", None)
            if method is None:
                raise RuntimeError(f"Template error at {path}: unknown rule type {rule.get('type')!r}")
            errors += method(rule, obj, path)
        return errors

    def _r_any_of(self, rule, obj, path):
        fields = rule["fields"]
        if any(_get_path(obj, f) is not None for f in fields):
            return []
        return [rule.get("message") and f"{path}: {rule['message']}"
                or f"{path}: at least one of {_names(fields)} is required"]

    def _r_less_than(self, rule, obj, path):
        a, b = rule["field"], rule["other"]
        va, vb = obj.get(a), obj.get(b)
        if _is_number(va) and _is_number(vb) and not va < vb:
            return [f"{path}: '{a}' ({va}) must be lower than '{b}' ({vb})"]
        return []

    def _r_not_equal(self, rule, obj, path):
        a, b = rule["fields"]
        if a in obj and b in obj and obj[a] == obj[b]:
            return [f"{path}: '{a}' and '{b}' must be different (both are {_show(obj[a])})"]
        return []

    def _r_domain_of(self, rule, obj, path):
        field = rule["field"]
        entity = _first(_get_path(obj, rule["entity_field"]))
        value = obj.get(field)
        if isinstance(value, str) and isinstance(entity, str) and value != _domain(entity):
            return [f"{path}.{field}: must be {_show(_domain(entity))}, the domain of {entity} (got {_show(value)})"]
        return []

    def _r_entity_belongs_to_device(self, rule, obj, path):
        entity = _first(_get_path(obj, rule["entity_field"]))
        device = _get_path(obj, rule["device_field"])
        info = self.ctx.devices.get(device) if isinstance(device, str) else None
        if isinstance(entity, str) and info and info["entities"] and entity not in info["entities"]:
            return [f"{path}.{rule['entity_field']}: {entity} does not belong to device {device}; "
                    f"its entities: {_names(sorted(info['entities']))}"]
        return []

    def _r_service(self, rule, obj, path):
        field = rule.get("field", "action")
        data_field = rule.get("data_field", "data")
        service_id = obj.get(field)
        device = _get_path(obj, rule["device_field"])
        if not isinstance(service_id, str) or not isinstance(device, str):
            return []  # already reported by the field checks
        if not re.match(r"^[a-z0-9_]+\.[a-z0-9_]+$", service_id):
            return []

        domain, name = service_id.split(".", 1)
        data = obj.get(data_field)
        data = data if isinstance(data, dict) else {}

        info = self.ctx.devices.get(device)
        if self.ctx.devices and info is None:
            return []  # unknown device: reported by the device_id check
        entity = info["main"] if info else None
        if info is not None and not entity:
            return [f"{path}.{rule['device_field']}: device {device} has no state_entity_id, "
                    f"so it cannot be controlled"]

        errors: List[str] = []
        if entity and domain != _domain(entity):
            errors.append(f"{path}.{field}: the domain must be {_show(_domain(entity))} "
                          f"(the domain of {entity}), got {_show(domain)}")
            return errors

        services = self.ctx.services_for(entity) if entity else None
        if services is not None:
            if name not in services:
                errors.append(f"{path}.{field}: {entity} has no service {_show(name)}; "
                              f"available: {_names(services)}")
            else:
                errors += self._service_data(services[name], data, f"{path}.{data_field}", service_id)
            return errors

        # No service catalog for this entity: only the standard services, no parameters.
        standard = rule.get("standard_services", {}).get(domain)
        if standard is not None and name not in standard:
            errors.append(f"{path}.{field}: {_show(service_id)} cannot be verified; "
                          f"available for {domain}: {_names(standard)}")
        if data:
            errors.append(f"{path}.{data_field}: the parameters of {service_id} cannot be verified "
                          f"(service catalog not available). Leave it as an empty object {{}} "
                          f"and mention in \"problems\" that the parameters could not be set.")
        return errors

    # ----- service data -----

    def _service_data(self, service: Any, data: Dict[str, Any], path: str, service_id: str) -> List[str]:
        fields = _flatten_fields((service or {}).get("fields"))
        errors: List[str] = []

        for key in data:
            if key not in fields:
                errors.append(f"{path}.{key}: {service_id} has no parameter {_show(key)}; "
                              f"parameters: {_names(fields) or 'none'}")
        for key, spec in fields.items():
            if spec.get("required") and key not in data:
                errors.append(f"{path}.{key}: required parameter of {service_id} is missing")
        for key, value in data.items():
            if key in fields:
                errors += self._param(value, fields[key], f"{path}.{key}")
        return errors

    def _param(self, value: Any, spec: Dict[str, Any], path: str) -> List[str]:
        selector = spec.get("selector") or {}
        kind = next(iter(selector), "text")
        cfg = selector.get(kind) or {}

        if kind == "text":
            return [] if isinstance(value, str) else [f"{path}: must be text, got {_show(value)}"]

        if kind == "number":
            if not _is_number(value):
                return [f"{path}: must be a number (not a string), got {_show(value)}"]
            errors = []
            if cfg.get("min") is not None and value < cfg["min"]:
                errors.append(f"{path}: must be at least {cfg['min']}, got {value}")
            if cfg.get("max") is not None and value > cfg["max"]:
                errors.append(f"{path}: must be at most {cfg['max']}, got {value}")
            return errors

        if kind == "boolean":
            return [] if isinstance(value, bool) else [f"{path}: must be true or false, got {_show(value)}"]

        if kind == "select":
            options = [o.get("value") if isinstance(o, dict) else o for o in (cfg.get("options") or [])]
            if cfg.get("multiple"):
                if not isinstance(value, list):
                    return [f"{path}: must be a list of options, got {_show(value)}"]
                values = value
            else:
                values = [value]
            if options and not cfg.get("custom_value"):
                bad = [v for v in values if v not in options]
                if bad:
                    return [f"{path}: {_show(bad[0])} is not an option; options: {_names(options)}"]
            return []

        if kind == "time":
            return self._t_time(value, {}, path, {})

        return []  # object, entity, color, ... : free-form


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def validate_automation(automation: Any, devices: Any,
                        services_provider: Optional[ServicesProvider] = None,
                        templates_dir: Any = DEFAULT_TEMPLATES_DIR) -> List[str]:
    """Return the list of problems of one automation (empty = valid)."""
    templates = _Templates(templates_dir)
    context = _Context(devices, services_provider)
    return _Validator(templates, context).run(automation)


def load_templates(templates_dir: Any = DEFAULT_TEMPLATES_DIR) -> "_Templates":
    """The templates the validator uses (also used to describe the format to the LLM)."""
    return _Templates(templates_dir)