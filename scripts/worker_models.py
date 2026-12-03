"""Resolve worker model overrides and difficulty before a Codex session starts."""

import re


PRESETS = {
    "routine": ("gpt-6.2-sol", "medium"),
    "standard": ("gpt-6.2-sol", "ultra"),
    "complex": ("gpt-6.2-astra", "ultra"),
}


def options(value):
    if not isinstance(value, dict) or set(value) - {"model", "effort", "difficulty"}:
        raise ValueError("A worker profile may specify model, effort and difficulty")
    for key in ("model", "effort"):
        if key in value and (not isinstance(value[key], str)
                             or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", value[key])):
            raise ValueError(f"Invalid worker {key}")
    if "difficulty" in value and value["difficulty"] not in PRESETS:
        raise ValueError("Choose routine, standard or complex difficulty")
    return dict(value)


def resolve(group, worker=None):
    chosen = options(group)
    if worker is not None:
        chosen.update(options(worker))
    base_model, base_effort = PRESETS[chosen.get("difficulty", "standard")]
    source = "difficulty" if "difficulty" in chosen else "default"
    return {"model": chosen.get("model", base_model), "effort": chosen.get("effort", base_effort),
            "difficulty": chosen.get("difficulty"), "model_source": "specified" if "model" in chosen else source,
            "effort_source": "specified" if "effort" in chosen else source}
