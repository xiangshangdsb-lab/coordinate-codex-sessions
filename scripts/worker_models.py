"""Resolve worker model overrides and difficulty before a Codex session starts."""

import re


PRESETS = {
    "routine": ("gpt-6.2-sol", "medium"),
    "standard": ("gpt-6.2-sol", "ultra"),
    "complex": ("gpt-6.2-astra", "ultra"),
}
LEGACY_V1_PRESETS = {**PRESETS, "routine": PRESETS["standard"], "important": PRESETS["complex"]}
V1_PRESETS = {level: ("gpt-6.3-astra", "ultra") for level in LEGACY_V1_PRESETS}


def reject_misplaced_profile(record, location):
    if isinstance(record, dict):
        for key in ("model", "effort", "difficulty", "reasoning_effort", "model_reasoning_effort"):
            if key in record:
                field = "effort" if key.endswith("_effort") else key
                raise ValueError(f"{location}.{key} is misplaced. Use {location}.profile.{field}")


def options(value, *, presets=PRESETS):
    if not isinstance(value, dict) or set(value) - {"model", "effort", "difficulty"}:
        raise ValueError("A worker profile may specify model, effort and difficulty")
    for key in ("model", "effort"):
        if key in value and (not isinstance(value[key], str)
                             or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", value[key])):
            raise ValueError(f"Invalid worker {key}")
    if "difficulty" in value and (not isinstance(value["difficulty"], str)
                                  or value["difficulty"] not in presets):
        raise ValueError(f"Unknown difficulty. Choose from {', '.join(presets)}")
    return dict(value)


def resolve(group, worker=None, *, presets=PRESETS):
    chosen = options(group, presets=presets)
    if worker is not None:
        chosen.update(options(worker, presets=presets))
    base_model, base_effort = presets[chosen.get("difficulty", "standard")]
    source = "difficulty" if "difficulty" in chosen else "default"
    return {"model": chosen.get("model", base_model), "effort": chosen.get("effort", base_effort),
            "difficulty": chosen.get("difficulty"), "model_source": "specified" if "model" in chosen else source,
            "effort_source": "specified" if "effort" in chosen else source}
