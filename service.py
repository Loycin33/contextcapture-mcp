"""Local MCP queries."""

from __future__ import annotations

from functools import lru_cache
import os
import time
import tempfile
import uuid
from pathlib import Path

import geo_core as g
import scheduler
import sdk_catalog

SURVEY = g.R / "surveys"


def load(path):
    return g.obj(path) if path.is_file() else {}


def asset_root(wid, section):
    if wid.startswith("survey-"):
        if not g.re.fullmatch("survey-[a-f0-9]{32}", wid) or section != "survey":
            g.arm("BAD_ID", "Invalid inspection")
        return SURVEY / wid / "survey"
    return g.state_path(wid).parent / section


def summary(state):
    result = {
        k: state[k]
        for k in (
            "id",
            "state",
            "created_at",
            "updated_at",
            "compute",
            "quality_state",
            "environment",
            "error",
            "eta_seconds",
            "control_requested",
            "photo_quality",
            "at_quality",
            "quality",
            "artifact_check",
            "recommendation",
            "disk_warning",
            "monitor",
            "queue",
            "qa_ready",
            "scene_ready",
            "issues_ready",
            "preview_ready",
            "audit_ready",
            "qa_report_ready",
            "readonly",
            "version",
            "delivery",
            "event_sequence",
            "engine_restore_error",
        )
        if k in state
    }
    for k in ("at", "osgb"):
        if state.get(k):
            result[k] = {
                f: state[k].get(f) for f in ("state", "percent", "job", "checked", "message", "failed_tiles")
            }
    result["spec"] = {k: v for k, v in state["spec"].items() if k not in ("survey", "tiles")}
    if state.get("layout"):
        result["layout"] = {k: v for k, v in state["layout"].items() if k != "tile_names"}
    if result.get("quality"):
        result["quality"] = {
            k: v for k, v in result["quality"].items() if k not in ("control_points", "sdk_components")
        }
    if result.get("error"):
        result["error"] = {**result["error"], "message": str(result["error"].get("message", ""))[:350]}
    return result


def asset_status(qa):
    scene = (qa / "scene.json").is_file()
    audit = (qa / "audit.json").is_file()
    return dict(
        qa_ready=scene and audit,
        scene_ready=scene,
        audit_ready=audit,
        issues_ready=(qa / "issues.png").is_file(),
        preview_ready=(qa / "preview.png").is_file(),
        qa_report_ready=(qa / "report.html").is_file(),
    )


def status(wid, compact=False, queue=None):
    p = g.state_path(wid)
    s = g.obj(p)
    if s.get("scheduler"):
        s["queue"] = queue or scheduler.request(wid)
    if not compact and s["state"].endswith("_MONITORING"):
        from diagnostics import snapshot
        s["diagnostics"] = snapshot(s)
    s.update(asset_status(p.parent / "qa"))
    return summary(s) if compact else s


def listing(limit=50, offset=0):
    with scheduler.transaction() as db:
        rows = db.execute(
            "SELECT * FROM jobs ORDER BY (status='ACTIVE') DESC, (status='QUEUED') DESC, created DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        total = db.execute("SELECT count(*) FROM jobs").fetchone()[0]
    items = [status(r["id"], True, dict(r)) for r in rows]
    return dict(items=items, total=total)


QUEUE_STATES = ("ENVIRONMENT_PENDING", "ACTIVE", "QUEUED", "WAITING", "PAUSED")


def queue_counts(db):
    counts = dict.fromkeys(QUEUE_STATES, 0)
    counts.update(
        {
            row[0]: row[1]
            for row in db.execute("SELECT status,count(*) FROM jobs GROUP BY status")
            if row[0] in counts
        }
    )
    return counts


def queue_list(limit=50, offset=0):
    with scheduler.transaction() as db:
        args = (*QUEUE_STATES, limit, offset)
        entries = db.execute(
            """SELECT * FROM jobs WHERE status IN (?,?,?,?,?)
               ORDER BY CASE status WHEN 'ENVIRONMENT_PENDING' THEN 0 WHEN 'ACTIVE' THEN 1
                    WHEN 'QUEUED' THEN 2 WHEN 'WAITING' THEN 3 ELSE 4 END,
                    priority DESC,created LIMIT ? OFFSET ?""",
            args,
        ).fetchall()
        total = sum(queue_counts(db).values())
    return dict(items=[status(row["id"], True, dict(row)) for row in entries], total=total)


def detail(wid, section, limit):
    f = g.state_path(wid).parent / (section + ".jsonl")
    if not f.is_file():
        return {"items": []}
    from collections import deque

    with f.open("rb") as stream:
        lines = list(deque(stream, maxlen=limit + 1))
    items,rejected=g.read_rows(lines)
    return {"items":items[-limit:],"invalid_records":rejected}


def health():
    checks = {}
    result = {"hardware": g.resources(), "checks": checks, "sdk": {}, "engine": {}}
    for kind, op in [
        ("sdk", lambda: sdk_catalog.invoke("cc3_sdk_catalog", {})),
        ("engine", lambda: g.native("environment")),
    ]:
        try:
            result[kind] = op()
            checks[kind] = bool(
                (result[kind]["license"] and result[kind]["compatible"])
                if kind == "sdk"
                else result[kind]["verified"]
            )
        except Exception as exc:
            checks[kind] = False
            result[kind]["error"] = str(exc)[:300]
    cfg = load(g.P / "config/viewer.local.json")
    checks["decoder"] = Path(cfg.get("osgconv", "")).is_file()
    checks["disk_reserve"] = result["hardware"]["disk_free_bytes"] >= 8 * 1024**3
    for d in (g.R, g.OUT):
        try:
            with tempfile.TemporaryFile(dir=d) as stream:
                stream.write(b"CC-MCP")
                stream.flush()
                os.fsync(stream.fileno())
                stream.seek(0)
                checks[d.name + "_io"] = stream.read() == b"CC-MCP"
        except OSError:
            checks[d.name + "_io"] = False
    return result


def datasets():
    items = []
    for d in sorted(g.DATA.iterdir()):
        if not d.is_dir():
            continue
        try:
            g.scoped(str(d), g.DATA, True)
            folder = d / "images" if (d / "images").is_dir() else d
            paths = g.input_paths(folder)
        except (OSError, g.Fault):
            continue
        items.append({"name": d.name, "image_dir": str(folder), "photos": len(paths)})
    return items


@lru_cache(maxsize=2)
def _recent_datasets(root, interval):
    # Discovery alone is cached. Submission and preflight rescan the source.
    return datasets()


def dashboard():
    with scheduler.transaction() as db:
        notices = [dict(r) for r in db.execute("SELECT * FROM notices ORDER BY seq DESC LIMIT 25")]
        totals = queue_counts(db)
    return dict(
        hardware=g.resources(),
        workflows=listing(100)["items"],
        datasets=_recent_datasets(g.DATA, int(time.monotonic() // 15)),
        notices=notices,
        queue_counts=totals,
        settings=dict(
            data_root=str(g.DATA),
            output_root=str(g.OUT),
            version=g.VERSION,
            driver_default="OSGB",
        ),
    )


def survey(image_dir):
    from survey_qa import inspect_photos
    from workflow import check_resources, recommend

    paths = g.input_paths(image_dir)
    res = g.resources()
    check_resources(res)
    key = "survey-" + uuid.uuid4().hex
    result = inspect_photos(paths, asset_root(key, "survey"))
    return dict(id=key, photo_quality=result, recommendation=recommend(result, res))


def usage(source, tool, ok, ms, counts=None):
    with scheduler.transaction(write=True) as db:
        values = counts or {}
        inp, out = values.get("input_tokens"), values.get("output_tokens")
        receipt = values.get("receipt")
        if receipt:
            row = db.execute(
                "SELECT input_tokens, output_tokens FROM usage WHERE receipt=?", (receipt,)
            ).fetchone()
            if row:
                if (inp, out) != tuple(row):
                    g.arm("IDEMPOTENCY_CONFLICT", "Different token counts for the same receipt")
                return {"duplicate": True}
        db.execute(
            "INSERT INTO usage(at,source,tool,ok,milliseconds,input_tokens,output_tokens,receipt) VALUES(?,?,?,?,?,?,?,?)",
            (g.now(), source, tool, int(ok), ms, inp, out, receipt),
        )
    return {"duplicate": False}


def stats():
    with scheduler.transaction() as db:
        return {
            "by_source": [
                dict(row)
                for row in db.execute("""
            SELECT source, count(*) AS calls, sum(ok) AS successes, sum(milliseconds) AS elapsed_ms,
                   count(input_tokens) AS measured_calls, sum(input_tokens) AS input_tokens,
                   sum(output_tokens) AS output_tokens FROM usage GROUP BY source""")
            ],
            "scope": "MCP calls are measured locally. Client token usage needs an explicit receipt.",
        }


SECTIONS = {
    "images": ("survey", "photos.json", "photos"),
    "pairs": ("survey", "photos.json", "pairs"),
    "poses": ("survey", "at.json", "photos"),
    "issues": ("qa", "audit.json", "holes"),
    "tiles": ("qa", "audit.json", "tile_metrics"),
    "neighbors": ("qa", "audit.json", "adjacent_tiles"),
    "empty": ("qa", "audit.json", "empty_diagnostics"),
}


def quality_detail(wid, section, offset=0, limit=40):
    kind, name, key = SECTIONS[section]
    data = load(asset_root(wid, kind) / name)
    if key not in data or not isinstance(data[key], list):
        g.arm("NO_QUALITY_DATA", "No recorded observations for this section")
    rows = data[key]
    return dict(id=wid, section=section, total=len(rows), offset=offset, items=rows[offset : offset + limit])


def batch(ids):
    if len(set(ids)) != len(ids):
        g.arm("BAD_PARAMS", "Use distinct workflow IDs")
    items = []
    for wid in ids:
        try:
            s = status(wid, True)
            row = {
                key: s.get(key)
                for key in ("id", "state", "compute", "environment", "quality_state", "error", "updated_at")
            }
            row.update(
                at=(s.get("at") or {}).get("percent"),
                export=(s.get("osgb") or {}).get("percent"),
                queue=s.get("queue", {}).get("status"),
                review_required=(s.get("artifact_check") or {}).get("review_required"),
            )
        except (g.Fault, OSError, ValueError) as exc:
            row = dict(id=wid, error=dict(code=getattr(exc, "code", "READ_FAILED"), message=str(exc)[:160]))
        items.append(row)
    return {"items": items}


def artifact_verify(wid):
    """Compare today's bytes with a completed delivery without rewriting its status."""
    from workflow import digest

    s = status(wid)
    if s["state"] != "COMPLETED" or (
        not s.get("readonly") and s.get("queue", {}).get("status") != "COMPLETED"
    ):
        g.arm("STAGE_DENIED", "Only completed deliveries can be verified")
    folder = Path(g.scoped(s["spec"]["output_dir"], g.OUT, False))
    if not folder.is_dir():
        g.arm("OUTPUT_MISSING", "Output folder is missing")
    qa = asset_root(wid, "qa")
    if not qa.is_dir():
        g.arm("NO_QUALITY_DATA", "No audit available")
    errors = []
    count = 0
    evidence = None
    with g.lock(g.R / "artifact-check.lock"):
        report = g.obj(qa.parent / "report.json")
        index = qa.parent / "inventory.json"
        if (
            digest(index) != report["inventory_sha256"]
            or report["id"] != wid
            or report["spec"] != s["spec"]
        ):
            g.arm("INVENTORY_CHANGED", "Delivery index or report no longer matches")
        records = g.obj(index)
        expected = {r["path"]: r for r in records}
        if not expected or len(expected) != len(records):
            g.arm("INVENTORY_CHANGED", "Ambiguous or empty inventory")
        files = {}

        def denied(e):
            raise e

        for root, dirs, names in os.walk(folder, onerror=denied):
            for name in dirs:
                g.scoped(str(Path(root) / name), folder, True)
            for name in names:
                path = Path(root) / name
                g.scoped(str(path), folder, False)
                files[path.relative_to(folder).as_posix()] = path
        for name, r in expected.items():
            p = files.pop(name, None)
            if p is None:
                errors.append(dict(file=name, code="MISSING"))
            elif p.stat().st_size != r["bytes"] or digest(p) != r["sha256"]:
                errors.append(dict(file=name, code="CHANGED"))
            else:
                count += 1
        errors.extend(dict(file=name, code="ADDED") for name in files)
        if s["spec"]["driver"] == "OSGB" and not errors:
            from validate_scene import validate

            try:
                evidence = validate(qa, folder)
            except (ValueError, TypeError, OSError, KeyError, IndexError, RuntimeError) as exc:
                errors.append(dict(code="SCENE_MISMATCH", reason=str(exc)[:350]))
    return dict(
        id=wid,
        checked=g.now(),
        integrity_passed=not errors,
        verified_inventory_files=count,
        has_original_inventory=True,
        scene=evidence,
        error_count=len(errors),
        errors=errors[:30],
        review_required=(s.get("artifact_check") or {}).get("review_required"),
        scope="Read-only integrity check. No change to the original delivery or survey accuracy assessment.",
    )
