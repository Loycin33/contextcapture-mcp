"""CC-MCP stdio MCP entry point. Native execution is always out of process."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scheduler
import policy
import sdk_catalog as sdk
import service
from support import parse
from geo_core import (  # noqa: F401 - r2 compatibility exports
    DATA,
    OUT,
    VERSION,
    Fault,
    P,
    R,
    S,
    arm,
    bump,
    engine,
    lock,
    merged,
    native,
    now,
    obj,
    persist,
    resources,
    restore_environment,
    state_path,
)
from production_spec import FIELDS, REQUIRED, schema


def submit(a):
    spec = schema(a)
    result = scheduler.submit(spec)
    stages = ["survey", "project", "import"]
    if spec["mode"] == "full":
        stages.extend(["AT", "reconstruction", "export", "audit"])
    return dict(result, mode=spec["mode"], planned_stages=stages, warning=policy.WARNING)


STR = {"type": "string"}


def tool(name, desc, props=(), req=(), read=False):
    return {
        "name": "cc3_" + name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": dict(props),
            "required": list(req),
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": read,
            "destructiveHint": False,
            "idempotentHint": read,
            "openWorldHint": False,
        },
    }


ID = [("id", {"type": "string", "pattern": "^(?:[0-9a-f]{32})$"})]
LIMIT = {"type": "integer", "minimum": 1, "maximum": 500}
COUNT = {"type": "integer", "minimum": 0, "maximum": 10**10}
TEXT = {"type": "string", "minLength": 1, "maxLength": 8000}
T = [
    tool(
        "workflow_submit",
        "Validate and schedule one detached survey → AT → reconstruction → export → audit. Stable request_id deduplicates. Engine handoff requires local approval.",
        FIELDS.items(),
        REQUIRED,
    ),
    tool(
        "workflow_status",
        "Read durable state. Set compact=true for a summary.",
        ID + [("compact", {"type": "boolean"})],
        ["id"],
        True,
    ),
    tool(
        "workflow_resume",
        "Resume at a checkpoint, reconcile SDK identities, never replay ambiguous submissions.",
        ID,
        ["id"],
    ),
    tool(
        "workflow_control",
        "Set queued priority or request pause/cancel/resume at a safe stage boundary. Does not terminate native jobs.",
        ID
        + [
            ("action", {"type": "string", "enum": ["pause", "cancel", "resume", "priority"]}),
            ("priority", {"type": "integer", "minimum": 0, "maximum": 100}),
        ],
        ["id", "action"],
    ),
    tool(
        "workflow_list",
        "List active and historical workflows.",
        [("limit", LIMIT), ("offset", COUNT)],
        read=True,
    ),
    tool(
        "workflow_detail",
        "Read recent events or host performance in time order.",
        ID + [("section", {"type": "string", "enum": ["events", "performance"]}), ("limit", LIMIT)],
        ["id", "section"],
        True,
    ),
    tool(
        "retry",
        "Request the single explicit retry of a failed native job. osgb is the export stage.",
        ID + [("stage", {"type": "string", "enum": ["at", "osgb"]})],
        ["id", "stage"],
    ),
    tool("hardware", "Read current CPU, GPU, VRAM, system RAM and disk telemetry.", read=True),
    tool(
        "queue_list",
        "Page through unresolved environment, active, queued, waiting and paused workflows.",
        [("limit", LIMIT), ("offset", COUNT)],
        read=True,
    ),
    tool(
        "workflow_batch",
        "Get terse status for up to 50 distinct workflow IDs in one request.",
        [("ids", {"type": "array", "minItems": 1, "maxItems": 50, "items": ID[0][1]})],
        ["ids"],
        True,
    ),
    tool(
        "quality_detail",
        "Read paginated image, AT or model observations, including local coordinates. No recomputation.",
        [("id", {"type": "string", "pattern": "^(?:(?:survey-)?[0-9a-f]{32})$"})]
        + [
            ("section", {"type": "string", "enum": list(service.SECTIONS)}),
            ("limit", LIMIT),
            ("offset", COUNT),
        ],
        ["id", "section"],
        True,
    ),
    tool(
        "artifact_verify",
        "Recheck the current output inventory and OSGB bytes against the delivery and mesh cache. Read-only.",
        ID,
        ["id"],
        True,
    ),
    tool(
        "health", "Check software, license, default queue, hardware, decoder and temporary read/write access."
    ),
    tool("native_status", "Reopen a workflow and read native jobs and queue health.", ID, ["id"], True),
    tool("engine_inspect", "Inspect the default and private Engine queues.", ID, ["id"], True),
    tool(
        "engine_start",
        "Start a private Engine only for an idle external workflow and only with no existing Engine.",
        ID,
        ["id"],
    ),
    tool(
        "engine_restore",
        "Gracefully release an idle Engine lease and check the original heartbeat.",
        ID,
        ["id"],
    ),
    tool(
        "dashboard", "Read local workspace datasets, queue, hardware and notification summaries.", read=True
    ),
    tool(
        "survey",
        "Inspect local images, EXIF and overlap. Save an independent local survey report.",
        [("image_dir", STR)],
        ["image_dir"],
    ),
    tool(
        "describe_crs",
        "Resolve a local EPSG definition and axis units offline.",
        [("srs", STR)],
        ["srs"],
        True,
    ),
    tool(
        "transform_xy",
        "Transform horizontal XY pairs with offline PROJ. No height transformations.",
        [
            ("source", STR),
            ("target", STR),
            ("points", {"type": "array", "items": sdk.XY, "minItems": 1, "maxItems": 10000}),
        ],
        ["source", "target", "points"],
        True,
    ),
    tool("capabilities", "Report implemented tools, recovery granularity and verification scope.", read=True),
    tool(
        "usage",
        "Read measured tool calls, durations and reported token usage. Missing token readings are null.",
        read=True,
    ),
    tool(
        "record_usage",
        "Record actual client token counts once per client-supplied receipt.",
        [("receipt", sdk.REQUEST_ID), ("input_tokens", COUNT), ("output_tokens", COUNT)],
        ["receipt", "input_tokens", "output_tokens"],
    ),
]
T.extend(sdk.tools())
SDK_TOOLS = {t["name"] for t in sdk.tools()}
DIRECT = {
    "block": "create_block",
    "import": "import_photos",
    "quality_report": "at_report",
    "reconstruct": "create_reconstruction",
    "layout": "layout",
    "recover": "recover",
}
T.extend(
    tool(k, "Manual isolated project operation with no new job submission: " + v, ID, ["id"])
    for k, v in DIRECT.items()
)
T.extend(
    tool(
        k,
        "Continue a waiting workflow from the validated " + stage + " stage through the supervisor.",
        ID,
        ["id"],
    )
    for k, stage in [("submit_at", "AT"), ("submit_osgb", "export")]
)
ALL_TOOLS = T
PROFILE = policy.load()["profile"]
T = policy.expose(ALL_TOOLS, PROFILE)
TABLE = {x["name"]: x for x in T}


def manual(k, wid):
    p = state_path(wid)
    with lock(R / "production.lock"), lock(p.parent / "worker.lock"):
        s = obj(p)
        registered = scheduler.request(wid)["status"]
        if registered in {"ACTIVE", "QUEUED"}:
            arm("LOCK_BUSY", "Supervisor owns the workflow")
        if not (R / "runs" / wid / "run.json").is_file():
            arm("NATIVE_NOT_READY", "Wait for project initialization")
        if k == "engine_restore":
            if not (R / "runs" / wid / "engine_lease.json").is_file():
                arm("NO_ENGINE_LEASE", "This workflow does not own an Engine")
            lease = obj(R / "runs" / wid / "engine_lease.json")
            if (
                lease["state"] == "restored"
                and s["environment"] == "restored"
                and registered != "ENVIRONMENT_PENDING"
            ):
                return {"already_restored": True, "observation": engine("inspect", wid)}
            original = s["state"]
            ok = restore_environment(
                s,
                lambda: engine("restore", wid),
                lambda: engine("inspect", wid),
                lambda state, **kw: bump(p, s, state, **kw),
            )
            if not ok:
                arm("ENGINE_RESTORE_UNVERIFIED", str(s.get("engine_restore_error")))
            terminal = s.get("finish_after_restore") or (
                original if original in scheduler.STOPPED else "WAITING"
            )
            bump(p, s, terminal, finish_after_restore=None)
            with scheduler.transaction(write=True) as db:
                db.execute("UPDATE jobs SET status=?,updated=? WHERE id=?", (terminal, now(), wid))
            scheduler.wake()
            return s["engine_after"]
        if k == "recover":
            from workflow import Supervisor

            with scheduler.transaction(write=True) as db:
                prior = scheduler.replay_recovery(db, scheduler.member(db, wid), s)
                if prior:
                    return prior
            if registered not in scheduler.RECOVERY_STATES or s["state"] != registered:
                arm("STAGE_DENIED", "Reconcile only a stopped workflow with no active lease")
            return Supervisor(wid).recover_intent()
        if s["state"] not in ("PREPARED", "WAITING", "PAUSED", "BLOCKED"):
            arm("STAGE_DENIED", "Expected a prepared, waiting, paused or blocked workflow")
        if k == "engine_start":
            scheduler.authorize(s["spec"])
            if s["spec"]["mode"] != "full" or s["spec"]["engine_policy"] != "external":
                arm("MODE_DENIED", "Manual start requires a full, external workflow")
            if s["state"] != "WAITING" or (s.get("error") or {}).get("code") != "NO_ISOLATED_ENGINE":
                arm("STAGE_DENIED", "Complete preflight first and wait for the dedicated Engine")
            # Reserve the entire workstation BEFORE launching. Even if this
            # client dies the dispatcher will wait for the owner to reconnect.
            with scheduler.transaction(write=True) as db:
                if (
                    scheduler.member(db, wid)["status"] != "WAITING"
                    or db.execute(
                        "SELECT 1 FROM jobs WHERE status IN ('ACTIVE','ENVIRONMENT_PENDING')"
                    ).fetchone()
                ):
                    arm("LOCK_BUSY", "Another workflow owns the workstation")
                db.execute("UPDATE jobs SET status='ENVIRONMENT_PENDING',updated=? WHERE id=?", (now(), wid))
            try:
                result = engine("start", wid)
                bump(p, s, "WAITING", environment="private")
                return result
            except Exception:
                if not scheduler.owns_environment(s):
                    with scheduler.transaction(write=True) as db:
                        db.execute(
                            "UPDATE jobs SET status='WAITING',updated=? WHERE id=? AND status='ENVIRONMENT_PENDING'",
                            (now(), wid),
                        )
                    scheduler.wake()
                raise
        a = s["spec"]
        extra = dict(srs=a["srs"], mode=a["tiling"], tile_size=a["tile_size"]) if k == "layout" else {}
        return native(DIRECT[k], run_id=wid, **extra)


def call(name, a):
    if isinstance(name, str) and name not in TABLE and any(t["name"] == name for t in ALL_TOOLS):
        arm("PROFILE_DENIED", "Tool unavailable in this local profile")
    if not isinstance(name, str) or name not in TABLE or not isinstance(a, dict):
        arm("BAD_PARAMS", "Unknown tool or invalid arguments")
    if name in SDK_TOOLS:
        return sdk.invoke(name, a)
    if name == "cc3_workflow_submit" and PROFILE != "production" and a.get("mode") == "full":
        arm("PROFILE_DENIED", "Full mode requires local production profile")
    sdk.validate(a, TABLE[name]["inputSchema"])
    k = name[4:]
    if k == "workflow_submit":
        return submit(a)
    if k == "workflow_status":
        return service.status(a["id"], a.get("compact", False))
    if k == "workflow_batch":
        return service.batch(a["ids"])
    if k == "quality_detail":
        return service.quality_detail(a["id"], a["section"], a.get("offset", 0), a.get("limit", 40))
    if k == "artifact_verify":
        return service.artifact_verify(a["id"])
    if k == "workflow_list":
        return service.listing(**a)
    if k == "queue_list":
        return service.queue_list(**a)
    if k == "workflow_detail":
        return service.detail(a["id"], a["section"], a.get("limit", 100))
    if k == "workflow_resume":
        return scheduler.control(a["id"], "resume")
    if k == "workflow_control":
        return scheduler.control(a["id"], a["action"], a.get("priority"))
    if k == "retry":
        return scheduler.control(a["id"], "retry", a["stage"])
    if k == "hardware":
        return resources()
    if k == "health":
        return service.health()
    if k == "dashboard":
        return service.dashboard()
    if k == "survey":
        return service.survey(a["image_dir"])
    if k == "usage":
        return service.stats()
    if k == "record_usage":
        return service.usage("client", "token_receipt", True, 0, a)
    if k == "capabilities":
        return dict(
            version=VERSION,
            profile=PROFILE, tools=sorted(TABLE),
            drivers="cc3_sdk_catalog",
            verification={
                "OSGB": "full native pages, mesh, embedded textures, XY coverage and horizontal CRS when referenced",
                "other": "format-specific subsets; manual review required",
                "unsupported_audits": ["ESRI i3s", "OPC", "GS", "Internal"],
                "projected_output_checks": ["OSGB", "LAS", "Orthophoto/DSM"],
            },
            engine="single dispatcher, isolated queue, exact approval for handoff",
            pause_cancel="stage boundary only; active native jobs finish",
            recovery="automatic recovery only in production; unknown submissions are blocked",
            coordinates="horizontal verification only; absolute and height accuracy unverified",
        )
    if k in ("describe_crs", "transform_xy"):
        import survey_spatial

        return getattr(survey_spatial, k)(**a)
    wid = a["id"]
    state_path(wid)
    if k == "engine_inspect":
        return engine("inspect", wid)
    if k == "native_status":
        s = obj(state_path(wid))
        live = native("status", run_id=wid)
        for key in ("at", "osgb"):
            live["raw_" + key] = live.get(key)
            live[key] = merged(s.get(key), live.get(key))
        return live
    if k in ("submit_at", "submit_osgb"):
        s = obj(state_path(wid))
        if s["spec"]["mode"] != "full":
            arm("MODE_DENIED", "Prepare mode cannot submit")
        st = native("status", run_id=wid)
        if k == "submit_osgb" and (st["at"] or {}).get("state") != "completed":
            arm("STAGE_DENIED", "AT must complete before export")
        return scheduler.control(wid, "resume")
    return manual(k, wid)


def payload(name, a, source="mcp"):
    start = time.monotonic()
    api = "cc_mcp.contextcapture/1"
    ok = False
    try:
        result = call(name, a)
        ok = True
        return {"ok": True, "api": api, "result": result}
    except Exception as exc:
        code = getattr(exc, "code", "BAD_PARAMS" if isinstance(exc, ValueError) else "INTERNAL_ERROR")
        return {"ok": False, "api": api, "error": {"code": code, "message": str(exc)[:850]}}
    finally:
        try:
            service.usage(
                source,
                name if isinstance(name, str) and name in TABLE else "unknown",
                ok,
                round((time.monotonic() - start) * 1000),
            )
        except Exception as exc:
            print("Metrics unavailable:", str(exc)[:100], file=sys.stderr)


def recover():
    if PROFILE == "production" and scheduler.repair_registry():
        scheduler.wake()


def stdio():
    recover()
    for line in sys.stdin.buffer:
        q = {}
        try:
            try:
                q = parse(line)
            except (ValueError, RecursionError):
                print(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
                    ),
                    flush=True,
                )
                continue
            if not isinstance(q, dict) or q.get("jsonrpc") != "2.0" or not isinstance(q.get("method"), str):
                raise ValueError("Invalid Request")
            m = q["method"]
            if "id" not in q:
                continue
            i = q["id"]
            if type(i) not in (str, int):
                raise ValueError("Invalid Request")
            p = q.get("params", {})
            if not isinstance(p, dict):
                print(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": i, "error": {"code": -32602, "message": "Invalid params"}}
                    ),
                    flush=True,
                )
                continue
            if m == "initialize":
                rev = p.get("protocolVersion")
                if rev not in {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}:
                    rev = "2025-06-18"
                r = {
                    "protocolVersion": rev,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "cc-mcp", "version": VERSION},
                }
            elif m == "tools/list":
                r = {"tools": T}
            elif m == "ping":
                r = {}
            elif m == "tools/call":
                x = payload(p.get("name"), p.get("arguments", {}))
                r = {
                    "isError": not x["ok"],
                    "structuredContent": x,
                    "content": [{"type": "text", "text": json.dumps(x, ensure_ascii=False, allow_nan=False)}],
                }
            else:
                print(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": i, "error": {"code": -32601, "message": "Unknown method"}}
                    ),
                    flush=True,
                )
                continue
            print(
                json.dumps({"jsonrpc": "2.0", "id": i, "result": r}, ensure_ascii=True, allow_nan=False),
                flush=True,
            )
        except Exception:
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": q.get("id")
                        if isinstance(q, dict) and type(q.get("id")) in (int, str)
                        else None,
                        "error": {"code": -32600, "message": "Invalid request"},
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "serve":
        stdio()
    elif cmd == "dispatch":
        scheduler.dispatch()
    elif cmd == "worker":
        from workflow import worker

        sys.exit(worker(sys.argv[2]))
    else:
        data = parse(sys.argv[2]) if len(sys.argv) > 2 else {}
        report = payload(cmd, data, "cli")
        print(json.dumps(report, ensure_ascii=True, allow_nan=False))
        sys.exit(not report["ok"])
