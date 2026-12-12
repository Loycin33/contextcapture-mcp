"""Local operator actions. None of the approval commands are MCP tools."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

import geo_core as g
import scheduler
from production_spec import schema


def parse(data):
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("Repeated JSON key")
        return value

    def number(s):
        value = float(s)
        if not math.isfinite(value):
            raise ValueError("Invalid JSON number")
        return value

    return json.loads(data, object_pairs_hook=unique, parse_constant=number, parse_float=number)


def approve(spec):
    spec = schema(spec)
    if spec["mode"] != "full" or spec["engine_policy"] != "approved_idle_handoff":
        g.arm("MODE_DENIED", "Only full requests with approved_idle_handoff require approval")
    key = scheduler.identifier(spec["request_id"])
    approval = g.R / "approvals" / (key + ".json")
    with g.lock(approval.with_suffix(".lock")):
        for f in (approval, g.S / key / "state.json"):
            if f.is_file():
                other = g.obj(f)
                if (other if f == approval else other["spec"]) != spec:
                    g.arm("IDEMPOTENCY_CONFLICT", "This ID already belongs to another specification")
        if not approval.exists():
            g.persist(approval, spec)
    return {"approval": str(approval), "id": key, "submitted": False}


def read_request(path):
    value = parse(path.read_text(encoding="utf-8-sig"))
    return schema(value)


def main():
    cli = argparse.ArgumentParser(description="Local operator console")
    actions = cli.add_subparsers(dest="action", required=True)
    for action in ("review", "approve"):
        command = actions.add_parser(action)
        command.add_argument("json_file", type=Path)
        if action == "approve":
            command.add_argument("--request-id", required=True)
    actions.add_parser("recover")
    args = cli.parse_args()
    if args.action == "recover":
        pending = scheduler.repair_registry()
        return {"pending": pending, "dispatcher_pid": scheduler.wake() if pending else None}
    spec = read_request(args.json_file)
    if args.action == "review":
        return spec
    if args.request_id != spec["request_id"]:
        g.arm("BAD_ID", "Review the full request and confirm its exact request ID")
    return approve(spec)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False, indent=2))
    except (ValueError, TypeError, g.Fault, OSError) as exc:
        raise SystemExit(str(exc))
