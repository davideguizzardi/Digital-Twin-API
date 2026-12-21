# automation_router.py
#region Imports
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from typing import Any, Optional
from homeassistant_functions import (
    getEntity, getAutomations, createAutomationDirect, deleteAutomation,
    getDevicesFast, getDeviceId, getDeviceInfo, getEntityInfo
)
from database_functions import (
    get_configuration_item_by_key, get_usage_entry_for_appliance_state,
    get_all_energy_slots_with_cost, get_minimum_cost_slot,
    get_minimum_energy_slots, get_maximum_cost_slot, set_automation_state,
    get_configuration_of_device
)

from schemas import Automation
from classes import (
    BetterActivationTimeSuggestion,
    ConflictResolutionActivationTimeSuggestion,
    ConflictResolutionSplitSuggestion,
    ConflictResolutionDeactivateAutomationsSuggestion
)
from demo_functions import get_demo_automations
from collections import defaultdict
from enum import Enum
from datetime import timedelta
from dateutil import parser, tz
import copy
import datetime
import json
import logging

logger = logging.getLogger("uvicorn.error")
#endregion


#region Models
class AutomationMeta(BaseModel):
    """Backend-calculated data; never mixed into Home Assistant's config fields."""
    model_config = ConfigDict(extra="allow")

    id: str = ""
    entity_id: str = ""
    state: str = ""
    time: str = ""
    days: list[str] = Field(default_factory=list)
    expanded_triggers: list[dict[str, Any]] = Field(default_factory=list)
    expanded_conditions: list[dict[str, Any]] = Field(default_factory=list)
    expanded_actions: list[dict[str, Any]] = Field(default_factory=list)
    average_power_drawn: float = 0
    energy_consumption: float = 0
    monthly_cost: float = -1
    maximum_cost_per_run: float = -1
    minimum_cost_per_run: float = -1


class EnrichedAutomation(BaseModel):
    """
    Home Assistant configuration plus backend metadata.
    Unknown HA fields are retained so the original config can be returned intact.
    """
    model_config = ConfigDict(extra="allow")

    id: Optional[str] = None
    alias: Optional[str] = None
    description: Optional[str] = None
    mode: Optional[str] = None
    triggers: list[dict[str, Any]] = Field(default_factory=list)
    conditions: list[dict[str, Any]] = Field(default_factory=list)
    actions: list[dict[str, Any]] = Field(default_factory=list)
    meta: AutomationMeta = Field(default_factory=AutomationMeta)


def _model_dict(value):
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_none=False)
    return value if isinstance(value, dict) else {}


def _meta(automation):
    if isinstance(automation, EnrichedAutomation):
        return automation.meta.model_dump()
    value = _model_dict(automation).get("meta", {})
    return value if isinstance(value, dict) else {}


def _meta_value(automation, key, default=None):
    metadata = _meta(automation)
    if key in metadata:
        return metadata[key]
    return _model_dict(automation).get(key, default)


def automation_time(automation):
    return _meta_value(automation, "time", "") or ""


def automation_days(automation):
    return _meta_value(automation, "days", []) or []


def automation_actions(automation):
    metadata = _meta(automation)
    if "expanded_actions" in metadata:
        return metadata.get("expanded_actions") or []
    root = _model_dict(automation)
    # Legacy enriched payloads used "action"; HA's original key is "actions".
    return root.get("action", root.get("actions", [])) or []


def automation_power(automation):
    return _meta_value(automation, "average_power_drawn", 0) or 0


def automation_energy(automation):
    return _meta_value(automation, "energy_consumption", 0) or 0


def automation_state(automation):
    return _meta_value(automation, "state", "") or ""


def automation_id(automation):
    root = _model_dict(automation)
    return _meta_value(automation, "id", root.get("id", "")) or ""


def _set_meta_value(automation, key, value):
    if isinstance(automation, EnrichedAutomation):
        setattr(automation.meta, key, value)
    else:
        automation.setdefault("meta", {})[key] = value


def _serialize_automation(automation):
    return automation.model_dump(exclude_none=True) if isinstance(automation, BaseModel) else automation
#endregion


#region Constants
class Conflict(Enum):
    def __new__(cls, *args, **kwargs):
        value = len(cls.__members__) + 1
        obj = object.__new__(cls)
        obj._value_ = value
        return obj

    def __init__(self, label, description):
        self.type = label
        self.description = description

    EXCESSIVE_ENERGY = (
        "Excessive energy consumption",
        "The power required by the system will exceed the maximum value of {treshold} W from {start} to {end}"
    )
    NOT_FEASIBLE_AUTOMATION = (
        "Not feasible automation",
        "The automation's required power ({automation_power} W) exceeds the maximum power available ({treshold} W)"
    )


DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
POWER_TRESHOLD_DEFAULT = 150
MINIMUM_SAVED_VALUE = 0.01
MIN_AUTOMATION_POWER = 5
#endregion


#region Formatting functions
def format_action(action):
    return str(action).replace("_", " ").lower()


def format_duration(duration):
    if not isinstance(duration, dict):
        return ""
    hours = duration.get("hours", 0) or 0
    minutes = duration.get("minutes", 0) or 0
    seconds = duration.get("seconds", 0) or 0
    parts = []
    if hours > 0:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes > 0:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    if seconds > 0:
        parts.append(f"{seconds} second{'s' if seconds != 1 else ''}")
    return ", ".join(parts)


def getTriggerDescription(trigger):
    platform = trigger.get("platform", trigger.get("trigger", "unknown platform"))
    if platform == "device":
        device_name = "Unknown device"
        if trigger.get("device_id"):
            device_info = getDeviceInfo(trigger["device_id"]) or {}
            custom = device_info.get("name_by_user")
            device_name = custom if custom and custom != "None" else device_info.get("name", device_name)
        domain = trigger.get("domain", "unknown domain")
        if domain == "sensor":
            description = f'When "{device_name}" {trigger.get("type", "unknown type")}'
            if "above" in trigger and "below" in trigger:
                description += f" is between {trigger['above']} and {trigger['below']}"
            elif "above" in trigger:
                description += f" is above {trigger['above']}"
            elif "below" in trigger:
                description += f" is below {trigger['below']}"
            else:
                description += " changes"
        elif domain == "binary_sensor":
            description = f'When "{device_name}" is {trigger.get("type", "unknown type")}'
        elif domain == "bthome":
            description = f'When you {str(trigger.get("subtype", "unknown action")).replace("_", " ")} "{device_name}"'
        else:
            description = f'When "{device_name}" is {format_action(trigger.get("type", "unknown action"))}'
        duration = format_duration(trigger.get("for"))
        if duration:
            description += f" for {duration}"
        return description

    if platform == "time":
        value = trigger.get("at", "unknown time")
        return f"Time is {value[:-3] if isinstance(value, str) and len(value.split(':')) == 3 else value}"
    if platform == "sun":
        event = trigger.get("event", "unknown event")
        offset = trigger.get("offset")
        if offset:
            try:
                seconds = int(offset)
                minutes = abs(seconds) // 60
                return f"{minutes} minutes {'after' if seconds > 0 else 'before'} {event}"
            except (TypeError, ValueError):
                return f"It is the {event}"
        return f"It is the {event}"
    if platform == "time_pattern":
        return "Time pattern-based trigger description"
    return "Unknown platform trigger"


def format_time_offset(seconds):
    hours = abs(seconds) // 3600
    minutes = (abs(seconds) % 3600) // 60
    parts = []
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    return ", ".join(parts) if parts else "0 minutes"


def getConditionDescription(condition):
    platform = condition.get("condition", "unknown condition")
    if platform == "device":
        device_name = "Unknown device"
        if condition.get("device_id"):
            device_info = getDeviceInfo(condition["device_id"]) or {}
            custom = device_info.get("name_by_user")
            device_name = custom if custom and custom != "None" else device_info.get("name", device_name)
        domain = condition.get("domain", "unknown domain")
        if domain == "sensor":
            measured = str(condition.get("type", "unknown measure")).replace("is_", "")
            description = f'"{device_name}" {measured}'
            if "above" in condition and "below" in condition:
                description += f" is between {condition['above']} and {condition['below']}"
            elif "above" in condition:
                description += f" is above {condition['above']}"
            elif "below" in condition:
                description += f" is below {condition['below']}"
            else:
                description += " changes"
        else:
            description = f'"{device_name}" {format_action(condition.get("type", "in unknown state"))}'
        duration = format_duration(condition.get("for"))
        if duration:
            description += f" for {duration}"
        return description

    if platform == "time":
        description = ""
        if "before" in condition and "after" in condition:
            description = f"Time is between {condition['after']} and {condition['before']}"
        elif "before" in condition:
            description = f"Time is before {condition['before']}"
        elif "after" in condition:
            description = f"Time is after {condition['after']}"
        if condition.get("weekday"):
            days_text = f"Day is {','.join(condition['weekday'])}"
            description = f"{description} and {days_text}" if description else days_text
        return description

    if platform == "sun":
        parts = []
        if condition.get("before"):
            try:
                offset = int(condition.get("before_offset") or 0)
            except (TypeError, ValueError):
                offset = 0
            parts.append(f"{format_time_offset(offset)} before {condition['before']}" if offset > 0 else f"before {condition['before']}")
        if condition.get("after"):
            try:
                offset = int(condition.get("after_offset") or 0)
            except (TypeError, ValueError):
                offset = 0
            parts.append(f"{format_time_offset(offset)} after {condition['after']}" if offset > 0 else f"after {condition['after']}")
        return f"Sun is {' and '.join(parts)}" if parts else "No sun conditions available."
    return "Unknown condition"


def formatServiceString(service):
    return str(service).replace("_", " ").capitalize()
#endregion


#region Enrichment helpers
def getDeviceName(device_id):
    configuration = get_configuration_of_device(device_id)
    if configuration:
        return configuration.get("name") or "Unknown device"
    info = getDeviceInfo(device_id) or {}
    custom = info.get("name_by_user")
    return custom if custom and custom != "None" else info.get("name", "Unknown device")


def processCondition(condition):
    condition = copy.deepcopy(condition)
    if condition.get("condition") in ("and", "or", "not"):
        condition["conditions"] = [processCondition(x) for x in condition.get("conditions", [])]
        condition["description"] = getConditionDescription(condition)
        return condition

    device_id = None
    if condition.get("condition") == "device":
        device_id = condition.get("device_id")
    elif "entity_id" in condition:
        entity_id = condition.get("entity_id")
        device_id = getDeviceId(entity_id)
        entity_info = getEntityInfo(entity_id) or {}
        condition.update(entity_info)
        condition["entity_id"] = entity_id

    if device_id:
        condition["device_name"] = getDeviceName(device_id)
    condition["description"] = getConditionDescription(condition)
    return condition


def extract_action_operations(action):
    """Expand HA device/service actions into (device_id, service, domain, data) tuples."""
    pairs = []
    action_data = action.get("data", action.get("service_data"))
    if action.get("device_id") is not None:
        service = action.get("type") or action.get("service")
        if service:
            if service=="notify":
                action_data = {
                    key: value
                    for key, value in {
                        "message": action.get("message", ""),
                        "title": action.get("title"),
                    }.items()
                    if value is not None
                }
            pairs.append((action["device_id"], service, action.get("domain", ""), action_data))
            return pairs

    service_value = action.get("service") or action.get("action")
    if not service_value:
        return pairs
    if "." not in service_value:
        logger.warning("Skipping malformed service/action string: %s", service_value)
        return pairs

    domain, service = service_value.split(".", 1)
    if domain == "notify":
        pairs.append((service, service, domain, action_data))
        return pairs

    target = action.get("target") or {}
    entity_ids = target.get("entity_id")
    device_ids = target.get("device_id")

    if entity_ids:
        entity_ids = entity_ids if isinstance(entity_ids, list) else [entity_ids]
        pairs.extend((getDeviceId(eid), service, domain, action_data) for eid in entity_ids)
    if device_ids:
        device_ids = device_ids if isinstance(device_ids, list) else [device_ids]
        pairs.extend((device_id, service, domain, action_data) for device_id in device_ids)
    if not target and action.get("entity_id"):
        entity_ids = action["entity_id"]
        entity_ids = entity_ids if isinstance(entity_ids, list) else [entity_ids]
        pairs.extend((getDeviceId(eid), service, domain, action_data) for eid in entity_ids)
    return pairs


def getAutomationTime(triggers):
    """Infer a clock time from time/sun triggers, using local timezone."""
    triggers = triggers if isinstance(triggers, list) else [triggers] if isinstance(triggers, dict) else []
    time_triggers = [x for x in triggers if x.get("platform", x.get("trigger", "")) == "time"]
    if time_triggers:
        value = time_triggers[0].get("at", "")
        if isinstance(value, str) and len(value.split(":")) == 3:
            return value[:-3]
        return value

    sun_triggers = [x for x in triggers if x.get("platform", x.get("trigger", "")) == "sun"]
    if sun_triggers:
        response = getEntity("sun.sun")
        if not response or response.get("status_code") != 200:
            return ""
        sun = response.get("data", {})
        event = sun_triggers[0].get("event")
        attributes = sun.get("attributes", {})
        if event == "sunset":
            time_attr = attributes.get("next_setting")
        elif event == "sunrise":
            time_attr = attributes.get("next_rising")
        else:
            return ""
        if not time_attr:
            return ""
        sun_time = parser.parse(time_attr).astimezone(tz.tzlocal())
        offset = sun_triggers[0].get("offset")
        if offset:
            try:
                if isinstance(offset, str) and ":" in offset:
                    sign = -1 if offset.startswith("-") else 1
                    pieces = offset.lstrip("+-").split(":")
                    seconds = int(pieces[0]) * 3600 + int(pieces[1]) * 60 + (int(pieces[2]) if len(pieces) > 2 else 0)
                    sun_time += datetime.timedelta(seconds=sign * seconds)
                else:
                    sun_time += datetime.timedelta(seconds=int(offset))
            except (TypeError, ValueError, IndexError):
                logger.warning("Invalid sun trigger offset: %r", offset)
        return sun_time.strftime("%H:%M:%S")
    return ""


def getAutomationDetails(automation, state_map=None) -> EnrichedAutomation:
    """Return original HA configuration with all calculated/enriched fields nested in meta."""
    original = copy.deepcopy(_model_dict(automation))
    state_map = state_map or {}
    trigger_key = "trigger" if "trigger" in original else "triggers"
    condition_key = "condition" if "condition" in original else "conditions"
    action_key = "action" if "action" in original else "actions"

    triggers = original.get(trigger_key, []) or []
    conditions = original.get(condition_key, []) or []
    actions = original.get(action_key, []) or []
    if isinstance(triggers, dict):
        triggers = [triggers]
    if isinstance(conditions, dict):
        conditions = [conditions]
    if isinstance(actions, dict):
        actions = [actions]

    activation_time = getAutomationTime(triggers)
    expanded_triggers = []
    for trigger in triggers:
        trigger = copy.deepcopy(trigger)
        platform = trigger.get("platform", trigger.get("trigger"))
        if platform == "device":
            device_id = trigger.get("device_id")
            if device_id:
                trigger["device_name"] = getDeviceName(device_id)
        elif "entity_id" in trigger:
            entity_ids = trigger["entity_id"]
            entity_ids = entity_ids if isinstance(entity_ids, list) else [entity_ids]
            for entity_id in entity_ids:
                new_trigger = copy.deepcopy(trigger)
                new_trigger["entity_id"] = entity_id
                new_trigger["device_id"] = getDeviceId(entity_id)
                entity_info = getEntityInfo(entity_id) or {}
                new_trigger["type"] = entity_info.get("type", new_trigger.get("type", ""))
                new_trigger["unit_of_measurement"] = entity_info.get("unit_of_measurement", "")
                if new_trigger["device_id"]:
                    new_trigger["device_name"] = getDeviceName(new_trigger["device_id"])
                new_trigger["description"] = getTriggerDescription(new_trigger)
                expanded_triggers.append(new_trigger)
            continue
        trigger["description"] = getTriggerDescription(trigger)
        expanded_triggers.append(trigger)

    expanded_conditions = [processCondition(condition) for condition in conditions]
    time_conditions = [x for x in expanded_conditions if x.get("condition") == "time"]
    activation_days = time_conditions[0].get("weekday", []) if time_conditions else []

    operations = []
    for action in actions:
        operations.extend(extract_action_operations(action))

    average_power = 0.0
    energy_consumption = 0.0
    expanded_actions = []
    if state_map is None:
        state_map = {}
    for device_id, service, domain, action_data in operations:
        if domain == "notify":
            expanded_actions.append({
                "device_id": "", "state": "notify",
                "service": "send_notification_to", "domain": domain,
                "description": "", "device_name": str(service).replace("_", " "),
                "data": action_data
            })
            continue
        state = state_map.get(service, "same")
        device_name = getDeviceName(device_id) if device_id else "Unknown device"
        action_info = {
            "device_id": device_id or "", "state": state, "service": service,
            "domain": domain, "description": f"{formatServiceString(service)} {device_name}",
            "device_name": device_name, "data": action_data
        }
        if state not in ("on|off", "same") and device_id:
            usage_data = get_usage_entry_for_appliance_state(device_id, state)
            if usage_data:
                usage_data = copy.deepcopy(usage_data)
                usage_data.update(action_info)
                avg_power = float(usage_data.get("average_power", 0) or 0)
                duration = float(usage_data.get("average_duration", 0) or 0)
                average_power += avg_power
                energy_consumption += avg_power * (duration / 60)
                expanded_actions.append(usage_data)
            else:
                expanded_actions.append(action_info)
        else:
            expanded_actions.append(action_info)

    minimum_cost = -1
    maximum_cost = -1
    monthly_cost = -1
    if activation_time:
        monthly_cost = getMonthlyAutomationCost({
            "meta": {
                "time": activation_time,
                "days": activation_days,
                "expanded_actions": expanded_actions
            }
        }, None, activation_days if activation_days else DAYS)
    else:
        min_slot = get_minimum_cost_slot()
        max_slot = get_maximum_cost_slot()
        if min_slot:
            minimum_cost = (energy_consumption / 1000) * float(min_slot["cost"])
        if max_slot:
            maximum_cost = (energy_consumption / 1000) * float(max_slot["cost"])

    metadata = AutomationMeta(
        id=str(original.get("id", "") or ""),
        entity_id=str(original.get("entity_id", "") or ""),
        state=str(original.get("state", "") or ""),
        time=activation_time,
        days=activation_days,
        expanded_triggers=expanded_triggers,
        expanded_conditions=expanded_conditions,
        expanded_actions=expanded_actions,
        average_power_drawn=average_power,
        energy_consumption=energy_consumption,
        monthly_cost=monthly_cost,
        maximum_cost_per_run=maximum_cost,
        minimum_cost_per_run=minimum_cost
    )
    # Do not let the response model's default empty lists overwrite singular HA keys.
    original["meta"] = metadata.model_dump()
    return EnrichedAutomation.model_validate(original)
#endregion


#region Energy and power matrices
def getEnergyCostMatrix():
    cost_array = get_all_energy_slots_with_cost() or []
    cost_matrix = {}
    for day in DAYS:
        slots = [x for x in cost_array if x.get("day") == day]
        if not slots:
            cost_matrix[day] = [0.0] * 1440
            continue
        # The DB stores hourly slots. Keep a safe fallback for incomplete data.
        hourly = {int(x.get("hour", i)): float(x.get("slot_value", 0) or 0) for i, x in enumerate(slots)}
        default = float(slots[0].get("slot_value", 0) or 0)
        cost_matrix[day] = [hourly.get(minute // 60, default) for minute in range(1440)]
    return cost_matrix


def getPowerMatrix(automation):
    power_array = [0.0] * (1440 * 7)
    activation_value = automation_time(automation)
    if not activation_value:
        return {day: [0.0] * 1440 for day in DAYS}
    activation = parser.parse(activation_value)
    active_days = automation_days(automation) or DAYS
    for action in automation_actions(automation):
        duration = max(0, int(action.get("average_duration", 0) or 0))
        power = float(action.get("average_power", 0) or 0)
        for day in active_days:
            if day not in DAYS:
                continue
            start = activation.hour * 60 + activation.minute + 1440 * DAYS.index(day)
            for offset in range(duration):
                power_array[(start + offset) % len(power_array)] += power
    return {day: power_array[i * 1440:(i + 1) * 1440] for i, day in enumerate(DAYS)}


def getAutomationStateMatrix(state_array, power_array, automation, day):
    activation_value = automation_time(automation)
    if not activation_value or day not in DAYS:
        return
    activation = parser.parse(activation_value)
    active_days = automation_days(automation) or DAYS
    if day not in active_days:
        return
    day_start = DAYS.index(day) * 1440
    for action in automation_actions(automation):
        device_id = action.get("device_id")
        if not device_id or device_id not in state_array:
            continue
        duration = max(0, int(action.get("average_duration", 0) or 0))
        start = activation.hour * 60 + activation.minute + day_start
        for offset in range(duration):
            index = (start + offset) % (1440 * 7)
            state_array[device_id][index] = action.get("state", "")
            power_array[device_id][index] = action.get("maximum_power", action.get("average_power", 0)) or 0


def getAutomationCost(automation, energy_cost_matrix=None, day_list=DAYS):
    power_matrix = getPowerMatrix(automation)
    costs = {day: 0.0 for day in day_list}
    if not energy_cost_matrix:
        return costs
    for day in day_list:
        if day not in power_matrix or day not in energy_cost_matrix:
            continue
        power_day, cost_day = power_matrix[day], energy_cost_matrix[day]
        if len(power_day) != 1440 or len(cost_day) != 1440:
            continue
        costs[day] = sum((power_day[i] / 1000) * cost_day[i] / 60 for i in range(1440))
    return costs


def getMonthlyAutomationCost(automation, energy_cost_matrix=None, day_list=DAYS):
    energy_cost_matrix = energy_cost_matrix or getEnergyCostMatrix()
    power_matrix = getPowerMatrix(automation)
    total = 0.0
    for day in day_list:
        if day not in power_matrix:
            continue
        costs = energy_cost_matrix.get(day, [0.0] * 1440)
        if len(costs) != 1440:
            continue
        total += sum((power_matrix[day][i] / 1000) * costs[i] / 60 for i in range(1440))
    return total * 4
#endregion


#region Conflict detection and suggestions
def findBetterActivationTime(automation, device_list, saved_automations) -> list:
    temp_automation = copy.deepcopy(_serialize_automation(automation))
    active_days = automation_days(automation) or DAYS
    activation_value = automation_time(automation)
    if not activation_value:
        return []

    energy_cost_matrix = getEnergyCostMatrix()
    daily_cost = getAutomationCost(automation, energy_cost_matrix)
    monthly_cost = getMonthlyAutomationCost(automation, energy_cost_matrix, active_days)
    minimum_slot = get_minimum_cost_slot()
    ideal_cost = float(minimum_slot["cost"]) * (automation_energy(automation) / 1000) if minimum_slot else 0
    minimum_slots = get_minimum_energy_slots() or []

    suggestions = defaultdict(lambda: {
        "suggestion_type": "better_activation", "days": [],
        "new_activation_time": "", "monthly_saved_money": 0
    })
    activation_hour = float(activation_value.split(":")[0])
    for day in active_days:
        if daily_cost.get(day, 0) <= ideal_cost:
            continue
        slots = sorted(
            [x for x in minimum_slots if x.get("day_name") == day],
            key=lambda x: abs(float(x.get("hour", 0)) - activation_hour)
        )
        for slot in slots:
            new_hour = int(slot["hour"])
            minutes = ["00", "10", "20", "30", "40", "50"] if new_hour > activation_hour else ["50", "40", "30", "20", "10", "00"]
            found = False
            for minute in minutes:
                new_time = f"{new_hour:02d}:{minute}:00"
                candidate = copy.deepcopy(temp_automation)
                candidate.setdefault("meta", {})["time"] = new_time
                new_cost = getMonthlyAutomationCost(candidate, energy_cost_matrix, active_days)
                saved = monthly_cost - new_cost
                if saved <= MINIMUM_SAVED_VALUE:
                    continue
                conflicts = getConflicts(device_list, saved_automations + [candidate])
                if not conflicts:
                    suggestions[new_time]["days"].append(day)
                    suggestions[new_time]["new_activation_time"] = new_time
                    suggestions[new_time]["monthly_saved_money"] = saved
                    found = True
                    break
            if found:
                break
    return list(suggestions.values())


def _power_threshold():
    item = get_configuration_item_by_key("power_threshold")
    return float(item["value"]) if item else POWER_TRESHOLD_DEFAULT


def getExcessivePowerConflicts(cumulative_power_array):
    threshold = _power_threshold()
    conflicts = defaultdict(lambda: {
        "type": Conflict.EXCESSIVE_ENERGY.type, "days": [], "threshold": threshold
    })
    active = False
    start = end = 0
    for index, value in enumerate(cumulative_power_array):
        day_index, minute = divmod(index, 1440)
        if day_index >= len(DAYS):
            break
        day = DAYS[day_index]
        if value > threshold:
            if not active:
                start = minute
                active = True
            end = minute
        elif active:
            start_text = f"{start // 60:02}:{start % 60:02}"
            end_text = f"{end // 60:02}:{end % 60:02}"
            key = f"{start_text}-{end_text}"
            conflicts[key].update({
                "start": start_text, "end": end_text,
                "description": Conflict.EXCESSIVE_ENERGY.description.format(
                    treshold=threshold, start=start_text, end=end_text
                )
            })
            if day not in conflicts[key]["days"]:
                conflicts[key]["days"].append(day)
            active = False
    if active:
        day_index = min((len(cumulative_power_array) - 1) // 1440, 6)
        start_text = f"{start // 60:02}:{start % 60:02}"
        end_text = f"{end // 60:02}:{end % 60:02}"
        key = f"{start_text}-{end_text}"
        conflicts[key].update({
            "start": start_text, "end": end_text,
            "description": Conflict.EXCESSIVE_ENERGY.description.format(
                treshold=threshold, start=start_text, end=end_text
            )
        })
        conflicts[key]["days"].append(DAYS[day_index])
    return list(conflicts.values())


def getStatePowerMatrix(device_list: dict, automations_list: list):
    state_array, power_array, device_info = {}, {}, {}
    for device in device_list.get("data", []):
        if device.get("device_class") in ["sensor", "event", "sun", "weather", "device_tracker"]:
            continue
        device_id = device.get("device_id")
        if not device_id:
            continue
        state_array[device_id] = [""] * (1440 * 7)
        power_array[device_id] = [0.0] * (1440 * 7)
        device_info[device_id] = {
            "device_id": device_id, "device_name": device.get("name", "")
        }

    for day in DAYS:
        eligible = [
            item for item in automations_list
            if not automation_days(item) or day in automation_days(item)
        ]
        for item in sorted(eligible, key=automation_time):
            getAutomationStateMatrix(state_array, power_array, item, day)

    cumulative = [sum(device_values[i] for device_values in power_array.values()) for i in range(1440 * 7)]
    state_matrix, cumulative_matrix = {day: {} for day in DAYS}, {}
    for day_index, day in enumerate(DAYS):
        start, end = day_index * 1440, (day_index + 1) * 1440
        for device_id in state_array:
            state_matrix[day][device_id] = {
                "state_list": state_array[device_id][start:end],
                "power_list": power_array[device_id][start:end],
                **device_info[device_id]
            }
        cumulative_matrix[day] = cumulative[start:end]
    return state_matrix, cumulative_matrix


def getConflicts(device_list, automations_list) -> list:
    _, cumulative_matrix = getStatePowerMatrix(device_list, automations_list)
    flattened = [value for day_values in cumulative_matrix.values() for value in day_values]
    return getExcessivePowerConflicts(flattened)


def getFeasibilityConflicts(automation):
    threshold = _power_threshold()
    required_power = sum(
        float(action.get("maximum_power", action.get("average_power", 0)) or 0)
        for action in automation_actions(automation)
    )
    if required_power >= threshold:
        return {
            "type": Conflict.NOT_FEASIBLE_AUTOMATION.type,
            "threshold": threshold,
            "description": Conflict.NOT_FEASIBLE_AUTOMATION.description.format(
                treshold=threshold, automation_power=required_power
            ),
            "days": DAYS
        }
    return None


def searchFutureActivationTime(device_list, automation_to_add, saved_automations):
    candidate = copy.deepcopy(_serialize_automation(automation_to_add))
    original = automation_time(candidate)
    if not original:
        return ""
    for _ in range(1440):
        conflicts = getConflicts(device_list, [candidate] + saved_automations)
        if not conflicts:
            return automation_time(candidate)
        current = parser.parse(automation_time(candidate))
        conflict_end = parser.parse(conflicts[0]["end"])
        if conflict_end.time() < current.time():
            return ""
        new_time = (conflict_end + timedelta(minutes=1)).strftime("%H:%M")
        candidate.setdefault("meta", {})["time"] = new_time
    return ""


def searchPastActivationTime(device_list, automation_to_add, saved_automations):
    candidate = copy.deepcopy(_serialize_automation(automation_to_add))
    original = automation_time(candidate)
    if not original:
        return ""
    for _ in range(1440):
        conflicts = getConflicts(device_list, [candidate] + saved_automations)
        if not conflicts:
            return automation_time(candidate)
        start = parser.parse(conflicts[0]["start"])
        end = parser.parse(conflicts[0]["end"])
        duration = max(0, int((end - start).total_seconds() // 60))
        current = parser.parse(automation_time(candidate))
        new_dt = current - timedelta(minutes=duration + 1)
        if new_dt.date() < current.date() or new_dt.strftime("%H:%M") >= current.strftime("%H:%M"):
            return ""
        candidate.setdefault("meta", {})["time"] = new_dt.strftime("%H:%M")
    return ""


def getChangeTimeSuggestions(first_conflict, automation, dev_list, saved_automations):
    new_times = []
    base = copy.deepcopy(_serialize_automation(automation))
    start = parser.parse(first_conflict["start"])
    end = parser.parse(first_conflict["end"])
    duration = max(0, int((end - start).total_seconds() // 60))

    past = copy.deepcopy(base)
    current = parser.parse(automation_time(past))
    past.setdefault("meta", {})["time"] = (current - timedelta(minutes=duration + 1)).strftime("%H:%M")
    past_time = searchPastActivationTime(dev_list, past, saved_automations)
    if past_time:
        new_times.append(past_time)

    future = copy.deepcopy(base)
    future.setdefault("meta", {})["time"] = (end + timedelta(minutes=1)).strftime("%H:%M")
    future_time = searchFutureActivationTime(dev_list, future, saved_automations)
    if future_time:
        new_times.append(future_time)

    return [ConflictResolutionActivationTimeSuggestion(new_activation_time=new_times)] if new_times else []


def getAutomationsToDeactivateSuggestions(conflict_list, saved_automations):
    suggestions = []
    for conflict in conflict_list:
        conflicting = []
        conflict_time = parser.parse(conflict["start"])
        for automation in saved_automations:
            start_value = automation_time(automation)
            actions = automation_actions(automation)
            if not start_value or automation_power(automation) < 2 or not actions:
                continue
            start = parser.parse(start_value)
            durations = [float(x.get("average_duration", 0) or 0) for x in actions]
            end = start + timedelta(minutes=max(durations, default=0))
            if start <= conflict_time <= end:
                root = _model_dict(automation)
                conflicting.append({
                    "name": root.get("alias") or root.get("name") or "Unnamed automation",
                    "id": automation_id(automation)
                })
        if conflicting:
            conflict["conflicting_automations"] = conflicting
            suggestions.append(
                ConflictResolutionDeactivateAutomationsSuggestion(automations_list=conflicting)
            )
    return suggestions
#endregion


#region Router
def getAutomationRouter(enable_demo=False):
    automation_router = APIRouter(tags=["Automation"], prefix="/automation")

    def _load_automation_details():
        response = getAutomations()
        if response.get("status_code") != 200:
            raise HTTPException(
                status_code=response.get("status_code", 500),
                detail=f"Failed to fetch automations: {response.get('data')}"
            )
        try:
            with open("./data/devices_new_state_map.json") as file:
                state_map = json.load(file)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Failed to load state map: {exc}")
        return [getAutomationDetails(item, state_map) for item in response.get("data", [])]

    @automation_router.get("")
    def get_automations(get_suggestions: bool = False):
        try:
            if enable_demo:
                return get_demo_automations()
            details = _load_automation_details()
            try:
                devices = getDevicesFast()
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"Failed to load device list: {exc}")

            output = []
            for automation in details:
                payload = _serialize_automation(automation)
                if get_suggestions:
                    try:
                        payload["suggestions"] = findBetterActivationTime(
                            automation, devices, details
                        )
                    except Exception:
                        logger.exception(
                            "Suggestion generation failed for automation %s",
                            automation_id(automation)
                        )
                        payload["suggestions"] = []
                output.append(payload)
            return output
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Unhandled error in get_automations")
            raise HTTPException(status_code=500, detail=f"Internal server error: {exc}")

    @automation_router.post("")
    def add_automation(automation_in: Automation):
        try:
            return createAutomationDirect(automation_in.automation)
        except Exception as exc:
            logger.exception("Failed to add automation")
            raise HTTPException(status_code=500, detail=f"Failed to create automation: {exc}")

    @automation_router.delete("/{automation_id}")
    def delete_automation(automation_id: str):
        try:
            success = deleteAutomation(automation_id)
            if success:
                success = set_automation_state(automation_id, "deleted")
            return {"success": success}
        except Exception as exc:
            logger.exception("Error deleting automation %s", automation_id)
            raise HTTPException(status_code=500, detail=f"Failed to delete automation: {exc}")

    @automation_router.get("/matrix")
    def get_state_matrix():
        try:
            automations = _load_automation_details()
            devices = getDevicesFast()
            state_matrix = {}
            for device in devices.get("data", []):
                if device.get("device_class") in ["sensor", "event", "sun", "weather", "device_tracker"]:
                    continue
                device_id = device.get("device_id")
                if not device_id:
                    continue
                state_matrix[device_id] = {
                    "state_list": [""] * 1440,
                    "power_list": [0] * 1440,
                    "device_id": device_id,
                    "device_name": device.get("name", "")
                }

            for automation in sorted(automations, key=automation_time):
                activation_value = automation_time(automation)
                if not activation_value:
                    continue
                try:
                    activation = parser.parse(activation_value)
                    start = activation.hour * 60 + activation.minute
                    for action in automation_actions(automation):
                        device_id = action.get("device_id")
                        if not device_id or device_id not in state_matrix:
                            continue
                        duration = max(0, int(action.get("average_duration", 0) or 0))
                        end = min(start + duration, 1440)
                        state_matrix[device_id]["state_list"][start:end] = [action.get("state", "")] * (end - start)
                        power = action.get("maximum_power", action.get("average_power", 0)) or 0
                        state_matrix[device_id]["power_list"][start:end] = [power] * (end - start)
                except Exception:
                    logger.exception(
                        "Error processing automation %s",
                        _model_dict(automation).get("alias", "<unknown>")
                    )
            return state_matrix
        except Exception as exc:
            logger.exception("Failed to generate state matrix")
            raise HTTPException(status_code=500, detail=f"Error generating state matrix: {exc}")

    @automation_router.post("/simulate")
    def simulate_automation_addition(automation_in: Automation, return_state_matrix: bool = True):
        start_call = datetime.datetime.now()
        try:
            new_automation = getAutomationDetails(automation_in.automation)
            saved_automations = _load_automation_details()
            saved_automations = [item for item in saved_automations if automation_state(item) == "on"]
            combined = saved_automations + [new_automation]
            devices = getDevicesFast()

            conflicts, suggestions = [], []
            feasibility = getFeasibilityConflicts(new_automation)
            if feasibility:
                conflicts = [feasibility]
                actions = sorted(
                    automation_actions(new_automation),
                    key=lambda item: float(item.get("average_power", 0) or 0)
                )
                threshold = _power_threshold()
                splits, current_split, current_total = [], [], 0.0
                for action in actions:
                    power = float(action.get("average_power", 0) or 0)
                    if current_split and current_total + power >= threshold:
                        splits.append(current_split)
                        current_split, current_total = [], 0.0
                    current_split.append(action)
                    current_total += power
                if current_split:
                    splits.append(current_split)
                suggestions.append(
                    ConflictResolutionSplitSuggestion(actions_split=splits).to_dict()
                )
            else:
                energy_conflicts = getConflicts(devices, combined)
                if energy_conflicts:
                    conflicts.extend(energy_conflicts)
                    try:
                        suggestions.extend(
                            getChangeTimeSuggestions(
                                energy_conflicts[0], new_automation, devices, saved_automations
                            )
                        )
                        suggestions.extend(
                            getAutomationsToDeactivateSuggestions(
                                energy_conflicts, saved_automations
                            )
                        )
                    except Exception:
                        logger.exception("Failed to generate conflict-resolution suggestions")

            if not conflicts and automation_power(new_automation) > MIN_AUTOMATION_POWER:
                try:
                    suggestions.extend(
                        findBetterActivationTime(new_automation, devices, saved_automations)
                    )
                except Exception:
                    logger.exception("Better activation-time suggestion generation failed")

            result = {
                "automation": _serialize_automation(new_automation),
                "conflicts": conflicts,
                "suggestions": suggestions
            }
            if return_state_matrix:
                try:
                    state_matrix, cumulative_matrix = getStatePowerMatrix(devices, combined)
                    result.update({
                        "state_matrix": state_matrix,
                        "cumulative_power_matrix": cumulative_matrix
                    })
                except Exception:
                    logger.exception("Failed to generate state/power matrix")
            logger.debug(
                "Simulation completed in %.3fs",
                (datetime.datetime.now() - start_call).total_seconds()
            )
            return result
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Unhandled error in simulation")
            raise HTTPException(status_code=500, detail=f"Simulation failed: {exc}")

    @automation_router.get("/current")
    def get_current_automation():
        try:
            with open("./current_automation.json") as file:
                current = json.load(file)
            if not current:
                raise HTTPException(status_code=404, detail="No current automation found")
            enriched = getAutomationDetails(current)
            return _serialize_automation(enriched)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Failed to fetch current automation")
            raise HTTPException(status_code=500, detail=f"Error fetching current automation: {exc}")

    @automation_router.post("/current")
    def set_current_automation(automation_in: Automation):
        try:
            with open("./current_automation.json", "w") as file:
                json.dump(automation_in.automation, file, indent=2)
            return {"message": "Current automation updated successfully"}
        except Exception as exc:
            logger.exception("Failed to update current automation")
            raise HTTPException(status_code=500, detail=f"Error updating current automation: {exc}")

    return automation_router
#endregion
