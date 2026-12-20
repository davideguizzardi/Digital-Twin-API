"""Small diff between two automations, meant for the frontend.

diff_automations(before, after) -> {
    "is_new": bool,            # there was no automation before
    "changed": bool,
    "changes": [{"path", "op", "before", "after", "text"}, ...]
}

`op` is "added", "removed" or "changed". `path` looks like "triggers[0].at" or
"actions[1]". A list whose items only changed order is one "changed" entry on the
list itself (path "actions", "reordered": true). An added/removed list item is reported once, as a whole, with the
item in `after` / `before`. `text` is a one-line description for display.
The `id` is ignored. Singular keys (trigger / condition / action) and a single
trigger object are read as the plural lists the templates use.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

IGNORED_KEYS = {"id"}
PLURAL = {"trigger": "triggers", "condition": "conditions", "action": "actions"}
KIND_KEYS = ("trigger", "condition", "action", "platform")
MISSING = object()


def _canonical(automation: Any) -> Dict[str, Any]:
    if not isinstance(automation, dict):
        return {}
    out: Dict[str, Any] = {}
    for key, value in automation.items():
        if key in IGNORED_KEYS:
            continue
        key = PLURAL.get(key, key)
        if key in PLURAL.values() and isinstance(value, dict):
            value = [value]
        out[key] = value
    return out


def _short(value: Any, limit: int = 60) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _change(path: str, op: str, before: Any = MISSING, after: Any = MISSING) -> Dict[str, Any]:
    if op == "added":
        text = f"{path}: added {_short(after)}"
    elif op == "removed":
        text = f"{path}: removed {_short(before)}"
    else:
        text = f"{path}: {_short(before)} → {_short(after)}"
    return {
        "path": path, "op": op,
        "before": None if before is MISSING else before,
        "after": None if after is MISSING else after,
        "text": text,
    }


def _kind(item: Any) -> Any:
    if isinstance(item, dict):
        for key in KIND_KEYS:
            if key in item:
                return (key, item[key])
    return None


def _diff_value(path: str, before: Any, after: Any, out: List[Dict[str, Any]]) -> None:
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in list(before) + [k for k in after if k not in before]:
            sub = f"{path}.{key}" if path else str(key)
            if key not in after:
                out.append(_change(sub, "removed", before=before[key]))
            elif key not in before:
                out.append(_change(sub, "added", after=after[key]))
            else:
                _diff_value(sub, before[key], after[key], out)
    elif isinstance(before, list) and isinstance(after, list):
        _diff_list(path, before, after, out)
    else:
        out.append(_change(path, "changed", before, after))


def _diff_list(path: str, before: List[Any], after: List[Any], out: List[Dict[str, Any]]) -> None:
    """Match items so that removing one in the middle does not look like many edits."""
    matched: Dict[int, int] = {}          # index in after -> index in before
    used_before = set()

    # 1. identical items
    for j, item in enumerate(after):
        for i, old in enumerate(before):
            if i not in used_before and old == item:
                matched[j] = i
                used_before.add(i)
                break
    # 2. same kind (e.g. both "light.turn_on" actions, both "time" triggers)
    for j, item in enumerate(after):
        if j in matched or _kind(item) is None:
            continue
        for i, old in enumerate(before):
            if i not in used_before and _kind(old) == _kind(item):
                matched[j] = i
                used_before.add(i)
                break
    # 3. same position, whatever they are
    for j, item in enumerate(after):
        if j not in matched and j < len(before) and j not in used_before:
            matched[j] = j
            used_before.add(j)

    for j, item in enumerate(after):
        sub = f"{path}[{j}]"
        if j in matched:
            _diff_value(sub, before[matched[j]], item, out)
        else:
            out.append(_change(sub, "added", after=item))
    for i, old in enumerate(before):
        if i not in used_before:
            out.append(_change(f"{path}[{i}]", "removed", before=old))

    # Same items in a different order (matters for actions).
    order = [matched[j] for j in range(len(after)) if j in matched]
    if order != sorted(order):
        change = _change(path, "changed", before, after)
        change["text"] = f"{path}: order changed"
        change["reordered"] = True
        out.append(change)


def diff_automations(before: Any, after: Any) -> Dict[str, Any]:
    old, new = _canonical(before), _canonical(after)
    if not old:
        return {"is_new": True, "changed": bool(new), "changes": []}
    changes: List[Dict[str, Any]] = []
    _diff_value("", old, new, changes)
    return {"is_new": False, "changed": bool(changes), "changes": changes}