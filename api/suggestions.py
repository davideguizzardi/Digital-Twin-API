"""One proactive suggestion for the automation the caregiver is editing.

suggest(...) asks the model whether there is one clearly useful improvement. The
answer is a complete improved automation plus a one-sentence reason, validated
like anything the model produces. Nothing is saved: the page shows the suggestion
and the caregiver accepts or dismisses it.

This is deliberately separate from the chat: its own prompt and tool, nothing is
added to the history, and the automation comes from the editor (the request),
not from current_automation.json.
"""
from __future__ import annotations

import copy
import json
import logging
from typing import Any, Callable, Dict, List, Optional

from automation_diff import diff_automations
from automation_tool import build_tool_definition, _extract_automation
from automation_validator import validate_automation
from llm_devices import describe_devices

logger = logging.getLogger(__name__)

TOOL_NAME = "suggest_improvement"
MAX_ATTEMPTS = 2           # the first try plus one fix after validation errors
MAX_CHANGES = 3            # "one small change": a bigger rewrite is not a suggestion
MAX_DISMISSED = 5

PLURAL = {"trigger": "triggers", "condition": "conditions", "action": "actions"}

SYSTEM = """You review a smart home automation (Home Assistant) that a caregiver is building for a person, and you may propose ONE small improvement.

Propose something only when it is clearly useful, for example: a missing time window or weekday condition, a phone notification or a spoken message that tells the caregiver or the person that something happened, or a missing "turn off" counterpart. When in doubt, propose nothing.

Rules:
- Call {tool} with the COMPLETE improved automation and a "reason": one short sentence, in {language}, that says what you suggest and why, in plain words for a non-technical person.
- Change as little as possible: keep every existing step exactly as it is and add or adjust at most one thing.
- Do not change times, doses or anything about medication or the person's routine. Do not remove anything.
- Use only devices and entities from the list below. Never invent ids. Follow the shape of the steps already in the automation and the tool description.
- Do not repeat a suggestion the caregiver dismissed (listed below, if any).
- If there is nothing worth suggesting, do not call the tool: answer only NONE.

Shapes you may need:
- Phone notification: {{"device_id": "<device_id of the phone>", "domain": "mobile_app", "type": "notify", "message": "..."}}
- Spoken message: {{"action": "tts.speak", "metadata": {{}}, "target": {{"device_id": "<tts device_id>"}}, "data": {{"cache": true, "media_player_entity_id": "<media_player entity_id>", "message": "...", "language": "en"}}}}
- Time condition: {{"condition": "time", "after": "08:00:00", "before": "22:00:00"}}

{devices}
"""


def to_template_form(automation: Any) -> Dict[str, Any]:
    """The editor's automation in the form the templates use.

    The page keeps singular lists (trigger / condition / action) plus `meta` and
    `expanded_*` display data; the templates and the model use triggers /
    conditions / actions without those.
    """
    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if not str(k).startswith("expanded_") and k != "meta"}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    out: Dict[str, Any] = {}
    for key, value in (automation or {}).items():
        if key == "meta" or str(key).startswith("expanded_"):
            continue
        key = PLURAL.get(key, key)
        if key in PLURAL.values() and isinstance(value, dict):
            value = [value]
        out[key] = clean(value)
    for key in PLURAL.values():
        out.setdefault(key, [])
    return out


def build_suggestion_tool() -> Dict[str, Any]:
    """create_automation's schema (generated from the templates) plus a reason, never saved."""
    tool = copy.deepcopy(build_tool_definition())
    function = tool["function"]
    function["name"] = TOOL_NAME
    function["description"] = (
        "Propose one small improvement of the automation. Pass the COMPLETE improved automation and "
        "a short reason. Nothing is saved: the caregiver decides. The automation is validated; on "
        "error fix every problem and call the tool again."
    )
    parameters = function["parameters"]
    parameters["properties"] = {
        "reason": {"type": "string", "description": "One short sentence: what you suggest and why."},
        **parameters["properties"],
    }
    parameters["required"] = ["reason", "automation"]
    return tool


def _call_from(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        if function.get("name") == TOOL_NAME:
            return function
    return None


def suggest(automation: Any, devices: List[Dict[str, Any]],
            call_llm: Callable[..., Dict[str, Any]],
            services_provider=None,
            language: str = "English",
            dismissed: Optional[List[str]] = None,
            patient_context: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Returns {"reason", "automation", "diff"} or None when there is nothing to suggest.

    Never raises for a model that misbehaves: no valid suggestion is just None.
    """
    current = to_template_form(automation)
    if not current["triggers"] or not current["actions"]:
        return None

    dismissed = [str(d)[:200] for d in (dismissed or [])][-MAX_DISMISSED:]
    system = SYSTEM.format(tool=TOOL_NAME, language=str(language)[:30] or "English",
                           devices=describe_devices(devices))
    if dismissed:
        system += "\nDismissed suggestions (do not repeat):\n" + "\n".join(f"- {d}" for d in dismissed) + "\n"

    conversation: List[Dict[str, Any]] = []
    if patient_context:
        conversation.append({"role": "system", "content": patient_context})
    conversation.append({"role": "user", "content":
                         "AUTOMATION:\n" + json.dumps(current, ensure_ascii=False) +
                         "\n\nPropose one improvement, or answer NONE."})
    tools = [build_suggestion_tool()]

    for _ in range(MAX_ATTEMPTS):
        message = call_llm(system, conversation, tools)
        function = _call_from(message)
        if function is None:
            return None                      # NONE, or a plain answer: nothing to suggest

        arguments = function.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = None
        reason = str((arguments or {}).get("reason") or "").strip() if isinstance(arguments, dict) else ""

        proposed, problem = _extract_automation(arguments)
        errors = [problem] if problem else validate_automation(proposed, devices, services_provider)
        if not errors and not reason:
            errors = ['"reason" is missing: add one short sentence.']

        if not errors:
            proposed = to_template_form(proposed)
            proposed["id"] = (automation or {}).get("id", proposed.get("id"))
            diff = diff_automations(current, proposed)
            if not diff["changed"] or len(diff["changes"]) > MAX_CHANGES:
                return None
            if any(c["op"] == "removed" for c in diff["changes"]):
                return None                  # a suggestion adds or adjusts, it never removes
            return {"reason": reason[:300], "automation": proposed, "diff": diff}

        conversation.append({"role": "assistant", "content": message.get("content") or "",
                             "tool_calls": message.get("tool_calls")})
        conversation.append({"role": "tool", "tool_name": TOOL_NAME,
                             "content": json.dumps({"status": "error", "errors": errors[:15]}, ensure_ascii=False)})
    return None
