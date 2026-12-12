"""Local policy shared by the host and isolated SDK interpreters."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILE = ROOT / "config/policy.local.json"
PROFILES = ("readonly", "prepare", "production")
WARNING = "Horizontal XY only. Vertical datum, geoid conversion and absolute accuracy are unverified."


def load():
    cfg = json.loads(FILE.read_text(encoding="utf-8-sig")) if FILE.exists() else {}
    if not isinstance(cfg, dict) or set(cfg) - {"profile", "input_roots", "output_roots", "stall_seconds"}:
        raise ValueError("Invalid local policy fields")
    cfg.setdefault("profile", "prepare")
    cfg.setdefault("stall_seconds", 1800)
    if cfg["profile"] not in PROFILES or type(cfg["stall_seconds"]) is not int or cfg["stall_seconds"] < 60:
        raise ValueError("Invalid profile or stall_seconds (minimum 60)")
    return cfg


def roots(data, out):
    cfg = load()
    result = []
    for field, base in (("input_roots", data), ("output_roots", out)):
        entries = cfg.get(field, [])
        if not isinstance(entries, list):
            raise ValueError("Expected an array of local roots")
        paths = [base]
        for entry in entries:
            p = Path(entry)
            if (not p.is_absolute() or p.drive.startswith("\\") or p == p.parent
                    or not p.is_dir() or p.resolve() != p
                    or any(getattr(q.lstat(), "st_file_attributes", 0) & 1024 for q in (p, *p.parents))
                    or p.is_relative_to(ROOT) or ROOT.is_relative_to(p)):
                raise ValueError("Use existing dedicated external drive folders without links")
            paths.append(p)
        result.append(paths)
    all_paths = sum(result, [])
    for i, p in enumerate(all_paths):
        if any(p.is_relative_to(q) or q.is_relative_to(p) for q in all_paths[:i]):
            raise ValueError("Overlapping roots")
    return result


def select(path, roots):
    p = Path(path)
    for root in roots:
        if p != root and p.is_relative_to(root):
            return root
    raise ValueError("Path outside approved roots")


def classify(tool):
    key = tool["name"][4:]
    if key in ("engine_start", "engine_restore"):
        return "engine"
    if key in ("workflow_resume", "workflow_control", "retry", "submit_at", "submit_osgb", "recover"):
        return "compute"
    if key == "workflow_submit":
        return "submit"
    if key in ("survey", "health", "record_usage"):
        return "prepare"
    return "read" if tool["annotations"]["readOnlyHint"] else "write"


def expose(tools, profile):
    from copy import deepcopy
    visible = []
    for tool in deepcopy(tools):
        role = classify(tool)
        if profile == "readonly" and role != "read":
            continue
        if profile != "production" and role in ("engine", "compute", "write"):
            continue
        if role == "submit":
            if profile == "prepare":
                tool["inputSchema"]["properties"]["mode"]["enum"] = ["prepare"]
                tool["inputSchema"]["properties"]["engine_policy"]["enum"] = ["external"]
                role = "prepare"
                tool["description"] = "Prepare only. Writes a local project. No compute submission."
            else:
                role = "compute"
                tool["description"] = "Default prepare. Explicit full submits AT, reconstruction and export after local approval."
            tool["description"] += " " + WARNING
        label = dict(read="查询", prepare="本地准备或记录", write="写入工程", compute="计算或调度，需确认",
                     engine="控制引擎，需确认")[role]
        tool["description"] = "[" + label + "] " + tool["description"]
        tool["annotations"].update(readOnlyHint=role == "read", idempotentHint=role == "read",
                                   destructiveHint=role in ("compute", "engine", "write"))
        visible.append(tool)
    return visible
