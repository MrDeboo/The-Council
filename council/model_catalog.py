"""Read model capabilities from the installed CLIs without starting a model turn."""

import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

from .providers import MEMBERS, claude_controls, control_response, executable, read_cli


def direct_choice(model, label, levels):
    return {"id": model, "label": label, "levels": {"": model, **dict.fromkeys(levels, model)}}


def codex_choices(output):
    models = []
    for item in json.loads(output)["models"]:
        if item.get("visibility") != "list":
            continue
        levels = [option["effort"] for option in item.get("supported_reasoning_levels", [])]
        models.append(direct_choice(item["slug"], item["display_name"], levels))
    if models:
        levels = [key for key in models[0]["levels"] if key]
        models.insert(0, direct_choice("", "CLI default", levels))
    return {"codex": models}


def claude_choices(output):
    choices = []
    for item in control_response(output, "catalog").get("models", []):
        model = "" if item["value"] == "default" else item["value"]
        levels = item.get("supportedEffortLevels", []) if item.get("supportsEffort") else []
        choices.append(direct_choice(model, item["displayName"], levels))
    return {"claude": choices}


def antigravity_choices(output):
    groups = {}
    for line in output.splitlines():
        model, sep, label = line.strip().partition("\t")
        if not sep or not model.startswith("gemini"):
            continue
        suffix = re.search(r" \((none|minimal|low|medium|high|xhigh|max|ultra)\)$", label, re.I)
        level = suffix[1].lower() if suffix else ""
        base = model.removesuffix("-" + level) if level else model
        name = label[: suffix.start()] if suffix else label
        entry = groups.setdefault(base, {"id": base, "label": name, "levels": {}})
        entry["levels"][level] = model
    return {"antigravity": list(groups.values())}


def fetch_options(member):
    try:
        exe = executable(member)
        if not exe:
            return {}
        if member == "claude":
            result = claude_controls(exe, [("catalog", {"subtype": "initialize"})])
            parse = claude_choices
        elif member == "codex":
            result, parse = read_cli(exe, ["debug", "models"]), codex_choices
        else:
            result, parse = read_cli(exe, ["models"]), antigravity_choices
        return parse(result.stdout) if result.returncode == 0 else {}
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return {}


def discover():
    with ThreadPoolExecutor(max_workers=len(MEMBERS)) as pool:
        return {
            key: choices
            for result in pool.map(fetch_options, MEMBERS)
            for key, choices in result.items()
            if choices
        }
