"""Links from the assistant's answer to things the UI can show.

The model writes normal markdown links with a custom scheme:

    [the RGB lamp](device:<device_id>)
    [the power sensor](entity:<entity_id>)
    [the automation](automation:current)

resolve_refs() checks every such link against what really exists. A valid link
stays in the text (the frontend renders it as a chip that opens the right tab);
an invalid one is replaced by its plain label, so the model can never make the UI
point at something that does not exist. It also returns the list of distinct
subjects, which the frontend can use to open cards without parsing the text.

To support a new subject type, add it to REF_TYPES with a function that says
whether an id is valid.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Set, Tuple

from automation_validator import known_ids

MAX_REFS = 5

# [label](type:id)   id: no spaces or closing parenthesis
_LINK = re.compile(r"\[([^\]\n]*)\]\(([a-z_]+):([^)\s]+)\)")


def _types(devices: Any, has_automation: bool, users: Any = None) -> Dict[str, Callable[[str], bool]]:
    device_ids, entity_ids = known_ids(devices)
    types: Dict[str, Callable[[str], bool]] = {
        "device": lambda i: i in device_ids,
        "entity": lambda i: i in entity_ids,
        "automation": lambda i: has_automation and i == "current",
    }
    if users is not None:  # only when the backend can say which users exist
        user_ids = {str(u) for u in users}
        types["user"] = lambda i: i in user_ids
    return types


def _names(devices: Any) -> Dict[str, str]:
    """device_id / entity_id -> a readable name, used when the model left the label empty."""
    names: Dict[str, str] = {}

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            name = node.get("name_by_user") or node.get("name")
            if isinstance(name, str) and name:
                for key in ("device_id", "state_entity_id", "entity_id"):
                    value = node.get(key)
                    if isinstance(value, str):
                        names.setdefault(value, name)
            for child in node.values():
                if isinstance(child, (dict, list)):
                    walk(child)

    walk(devices)
    return names


def resolve_refs(text: str, devices: Any, has_automation: bool = False,
                 users: Any = None) -> Tuple[str, List[Dict[str, str]]]:
    """Returns (text with only valid links, distinct refs in order of appearance)."""
    if not isinstance(text, str) or not text:
        return text or "", []

    types = _types(devices, has_automation, users)
    names = _names(devices)
    refs: List[Dict[str, str]] = []
    seen: Set[Tuple[str, str]] = set()

    def replace(match: "re.Match[str]") -> str:
        label, kind, ident = match.group(1).strip(), match.group(2), match.group(3)
        check = types.get(kind)
        if check is None:
            return match.group(0)      # not one of ours: an ordinary link, left alone
        if not check(ident):
            return label or names.get(ident, "")
        label = label or names.get(ident, ident)
        if (kind, ident) not in seen and len(refs) < MAX_REFS:
            seen.add((kind, ident))
            refs.append({"type": kind, "id": ident, "label": label})
        return f"[{label}]({kind}:{ident})"

    return _LINK.sub(replace, text), refs