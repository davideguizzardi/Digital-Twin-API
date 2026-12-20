# Automation templates

The validator (`automation_validator.py`) has no hard-coded format: it reads these
files on every validation. To change what an automation may contain, edit or add a
template here; no Python change is needed.

```
templates/
  automation.json          root: keys of an automation and where triggers/conditions/actions come from
  triggers/<kind>.json     one file per trigger kind (the file name is the value of the "trigger" key)
  conditions/<kind>.json   one file per condition kind (the file name is the value of the "condition" key)
  actions/<name>.json      action templates, chosen by their "match" block
  base_automation.json     the skeleton shown to the LLM through {template} (not used by the validator)
```

The same files also build the `create_automation` tool that the LLM calls
(`automation_tool.py`): the root keys come from `automation.json`, and the `description`
of the root, of each kind and of each field is shown to the model in the tool schema.
Write them as short instructions for the model. A required field is marked `*` there.

Adding a new trigger kind = adding `triggers/<kind>.json`. Adding a field = adding it to `fields`.

## Template file

```jsonc
{
  "description": "shown to the LLM when a step is not recognised",
  "match": {"has_any_key": ["action", "target"]},   // only for templates picked by "match" (actions)
  // or on exact values: "match": {"equals": {"domain": "mobile_app", "type": "notify"}}
  // (when both are given, both must hold)
  "fields": { "<name>": <field spec>, ... },
  "rules":  [ <rule>, ... ]
}
```

Every key that is not listed in `fields` is rejected ("Do not add unsupported fields").

## Field spec

`required` (bool) works on every type.

| type | extra keys |
|------|-----------|
| `string` | `enum`, `enum_by`, `min_length`, `max_length`, `pattern` (+ `message`) |
| `number`, `integer` | `min`, `max` |
| `boolean` | |
| `time` | string `"hh:mm:ss"` (24 h) |
| `offset` | string `"[-]hh:mm:ss"` (sun offset, `-` = before) |
| `duration` | `{hours, minutes, seconds}`, non-negative integers, not all zero |
| `list` | `items` (a field spec), `min_items`, `max_items`, `unique` |
| `object` | `fields` (nested specs), `empty` (must be `{}`), `rules` |
| `device_id` | must be in the device list |
| `entity_id` | must be in the device list; `domains` limits the entity domain |
| `template` | `directory`, `select`: `{"by_key": "<key>"}` or `{"match": true}`; picks a template file for each item |
| `any` | no check |

`enum_by`: allowed values depend on another field, e.g. the device `type` by `domain`:
`{"field": "domain", "values": {"cover": ["opened", ...]}, "default": ["turned_on", ...]}`.

## Rules

| rule | meaning |
|------|---------|
| `{"type": "any_of", "fields": [...]}` | at least one of the fields is present |
| `{"type": "less_than", "field": "a", "other": "b"}` | `a` < `b` when both are present |
| `{"type": "not_equal", "fields": ["a", "b"]}` | `a` and `b` differ when both are present |
| `{"type": "domain_of", "field": "domain", "entity_field": "entity_id"}` | `domain` equals the domain of the entity |
| `{"type": "entity_belongs_to_device", "entity_field": "...", "device_field": "..."}` | the entity is one of that device's entities |
| `{"type": "service", "field": "action", "device_field": "target.device_id", "data_field": "data", "standard_services": {...}}` | the service belongs to the device's domain and exists for its state entity; `data` is checked against the service's fields. Without a service catalog only `standard_services` are accepted and `data` must be empty |

Field names in rules can be dotted paths (`target.device_id`).

## When the format changes

1. Edit / add the template file.
2. The tool schema and the validation follow automatically, so the model gets the new
   format and the error messages from the tool.
3. Update the LLM prompt text (`SYSTEM`) if its examples mention the old format. They are
   written by hand and are not generated from these files.