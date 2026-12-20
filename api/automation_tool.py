"""The `create_automation` tool the LLM calls to create or change an automation.

- build_tool_definition(): the tool description sent to the model. It is
  generated from templates/, so a template change reaches the model too.
- run_tool(): executes a tool call. The automation is validated against the
  templates; if it is valid it is saved to the current automation file (what the
  editor shows), otherwise the errors are returned as the tool result so the
  model can fix them and call the tool again.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from automation_validator import DEFAULT_TEMPLATES_DIR, load_templates, validate_automation

TOOL_NAME = "create_automation"
CURRENT_AUTOMATION_PATH = "current_automation.json"

TOOL_DESCRIPTION = (
    "Create a new automation, or change the current one, and save it so the user sees it in the "
    "editor. Always pass the COMPLETE automation, not only the changed part. The automation is "
    "validated: the result is {\"status\": \"saved\"} or {\"status\": \"error\", \"errors\": [...]}; "
    "on error fix every problem and call the tool again. Also write a text answer to the user."
)

ERROR_NEXT_STEP = (
    "Fix ALL of these problems and call create_automation again with the complete automation, "
    "keeping everything that was correct. If a problem cannot be fixed (for example the device "
    "does not exist), do not call the tool again: explain it to the user instead."
)

SAVED_NEXT_STEP = (
    "The automation was saved and the user already sees it in the editor. Now write your answer "
    "to the user."
)


# ---------------------------------------------------------------------------
# Tool definition, generated from the templates
# ---------------------------------------------------------------------------

def _signature(template: Dict[str, Any]) -> str:
    """'at*, offset' style summary: required fields are marked with *."""
    return ", ".join(
        f"{name}{'*' if spec.get('required') else ''}"
        for name, spec in template.get("fields", {}).items()
    )


def _kinds_text(templates, spec: Dict[str, Any]) -> str:
    kinds = templates.kinds(spec["directory"])
    parts = []
    for name, template in kinds.items():
        label = name if "by_key" in spec.get("select", {}) else (template.get("description") or name)
        parts.append(f"{label} [{_signature(template)}]")
    return "; ".join(parts)


def _schema(spec: Dict[str, Any], templates) -> Dict[str, Any]:
    kind = spec.get("type", "any")
    out: Dict[str, Any] = {}
    description = spec.get("description", "")

    if kind in ("string", "time", "offset", "device_id", "entity_id"):
        out["type"] = "string"
        if "enum" in spec:
            out["enum"] = spec["enum"]
    elif kind in ("number", "integer", "boolean"):
        out["type"] = kind
    elif kind == "duration":
        out["type"] = "object"
    elif kind == "object":
        out["type"] = "object"
    elif kind == "list":
        out["type"] = "array"
        if "min_items" in spec:
            out["minItems"] = spec["min_items"]
        if "max_items" in spec:
            out["maxItems"] = spec["max_items"]
        out["items"] = _schema(spec.get("items", {}), templates)
    elif kind == "template":
        out["type"] = "object"
        select = spec.get("select", {})
        if "by_key" in select:
            head = f'The kind is given by the "{select["by_key"]}" key. Supported kinds'
        else:
            head = "Supported steps"
        description = (description + " " if description else "") + (
            f"{head} (fields marked * are required): {_kinds_text(templates, spec)}."
        )
    else:
        out["type"] = ["string", "integer"]

    if description:
        out["description"] = description
    return out


def build_tool_definition(templates_dir: Any = DEFAULT_TEMPLATES_DIR) -> Dict[str, Any]:
    """The tool as the Ollama / OpenAI "tools" parameter expects it."""
    templates = load_templates(templates_dir)
    fields = templates.automation.get("fields", {})

    return {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": TOOL_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {
                    "automation": {
                        "type": "object",
                        "description": "The complete automation.",
                        "properties": {name: _schema(spec, templates) for name, spec in fields.items()},
                        "required": [name for name, spec in fields.items() if spec.get("required")],
                    }
                },
                "required": ["automation"],
            },
        },
    }


# ---------------------------------------------------------------------------
# Running a tool call
# ---------------------------------------------------------------------------

def _error_result(errors: List[str], limit: int = 25) -> Dict[str, Any]:
    shown = errors[:limit]
    if len(errors) > limit:
        shown.append(f"... and {len(errors) - limit} more")
    return {"status": "error", "errors": shown, "next_step": ERROR_NEXT_STEP}


def _extract_automation(arguments: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Tool arguments -> automation. Tolerates the usual model slips (JSON in a string,
    the automation passed without the wrapper)."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError as exc:
            return None, f"The tool arguments are not valid JSON ({exc})."

    if not isinstance(arguments, dict):
        return None, 'The tool needs one argument, "automation", an object.'

    if "automation" in arguments:
        automation = arguments["automation"]
    elif {"triggers", "actions", "alias"} & set(arguments):
        automation = arguments
    else:
        return None, 'The argument "automation" is missing.'

    if isinstance(automation, str):
        try:
            automation = json.loads(automation)
        except ValueError as exc:
            return None, f'"automation" must be an object, not text ({exc}).'

    if not isinstance(automation, dict) or not automation:
        return None, '"automation" must be a non-empty object.'
    return automation, None


def _current_id(path: Any) -> Any:
    try:
        with open(path, "r") as handle:
            current = json.load(handle)
    except (OSError, ValueError):
        return None
    return current.get("id") if isinstance(current, dict) else None


def run_tool(name: Any, arguments: Any, devices: Any, services_provider=None,
             current_path: Any = CURRENT_AUTOMATION_PATH,
             templates_dir: Any = DEFAULT_TEMPLATES_DIR) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Execute one tool call. Returns (result for the model, saved automation or None)."""
    if name != TOOL_NAME:
        return _error_result([f"Unknown tool {name!r}. The only tool is {TOOL_NAME}."]), None

    automation, problem = _extract_automation(arguments)
    if problem:
        return _error_result([problem]), None

    errors = validate_automation(automation, devices, services_provider, templates_dir)
    if errors:
        return _error_result(errors), None

    # Editing keeps the identity of the automation the editor is working on.
    current_id = _current_id(current_path)
    if current_id is not None:
        automation["id"] = current_id

    with open(current_path, "w") as handle:
        json.dump(automation, handle, indent=4)

    return {"status": "saved", "next_step": SAVED_NEXT_STEP}, automation
