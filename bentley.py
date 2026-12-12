"""Bentley iTwin Capture Flex 26.x adapter; isolated, short-lived process."""

import contextlib
import json
import math
import msvcrt
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from sdk_ops import (
    apply_at,
    apply_driver,
    apply_input,
    apply_reconstruction,
    control_point_report,
)

BASE = ROOT / "runtime" / "runs"
DATA = (ROOT / "data").resolve()
OUT = (ROOT / "outputs").resolve()


def now():
    return datetime.now(timezone.utc).isoformat()


def fail(msg):
    raise ValueError(msg)


def checked(path, root):
    p = Path(path)
    if not p.resolve().is_relative_to(root) or p.resolve() != p:
        fail("Path must stay inside the configured local workspace")
    for q in (p, *p.parents):
        if q.exists() and getattr(q.lstat(), "st_file_attributes", 0) & 1024:
            fail("Reparse points are not allowed")
    return p


def write_state(r, s):
    t = r / "run.next"
    with t.open("w", encoding="utf8") as stream:
        json.dump(s, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    t.replace(r / "run.json")


def event(r, action, **info):
    with (r / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(dict(time=now(), action=action, details=info), ensure_ascii=False) + "\n")


@contextlib.contextmanager
def lock(r):
    with (r / "run.lock").open("a+b") as f:
        if not f.tell():
            f.write(b"0")
            f.flush()
        f.seek(0)
        for attempt in range(121):
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if attempt == 120:
                    fail("Run is busy; retry status shortly")
                time.sleep(0.25)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def err(x):
    if not x.isNone():
        raise RuntimeError(str(x.message))


def save(p):
    err(p.writeToFile())


def block(p, i):
    b = p.getBlock(i)
    if not b.isLoaded():
        err(b.load())
    return b


def _failed_task(task):
    # TaskInfo fields in the 26.x binding are methods, not Python properties.
    def read(name, default=""):
        value = getattr(task, name, default)
        return value() if callable(value) else value

    message = read("hasUserMessage", True)
    return {
        "code": str(read("code")),
        "milestone": str(read("milestone")),
        "userMessageTitle": str(read("userMessageTitle")) if message else "",
        "userMessageContent": str(read("userMessageContent")) if message else "",
    }


def _failures(job, reconstruction):
    # The API exposes diagnostic messages, not a structured tile-to-task map.
    # Match all available tasks before applying the diagnostic sample limit.
    names = []
    if reconstruction is not None:
        names = [
            str(reconstruction.getInternalTile(i).getName())
            for i in range(reconstruction.getNumInternalTiles())
        ]
    choices = sorted(set(names) - {""}, key=len, reverse=True)
    match = (
        re.compile(r"(?<![\w-])(?:" + "|".join(map(re.escape, choices)) + r")(?![\w-])") if choices else None
    )
    sample, tiles = [], set()
    count = unmatched = 0
    tasks = job.getJobFailedTasks()
    for task in tasks:
        row = _failed_task(task)
        count += 1
        if count <= 100:
            sample.append(row)
        if reconstruction is not None:
            found = {tile for field in row.values() for tile in match.findall(field)} if match else set()
            tiles.update(found)
            unmatched += int(not found)
    result = {
        "failed_tasks": sample,
        "failed_task_count": count,
        "failed_tasks_truncated": count > len(sample),
    }
    if reconstruction is not None:
        result.update(
            failed_tiles=[name for name in names if name in tiles],
            unmatched_failed_tasks=unmatched,
            failed_tiles_source="Exact tile names in SDK failure messages. Coverage and cause are unverified.",
        )
    return result


def status(m, j, reconstruction=None):
    j.updateJobStatus()
    code = j.getJobStatus()
    names = ["unknown", "unsubmitted", "pending", "running", "completed", "failed", "cancelled"]
    key = next((k for k in names if code == getattr(m.JobStatus, "Job_" + k)), "unknown")
    failure = _failures(j, reconstruction) if key == "failed" else {"failed_tasks": []}
    return dict(
        state=key,
        label=m.jobStatusAsString(code),
        percent=j.getJobProgress(),
        message=j.getJobMessage(),
        job=j.getJobName(),
        checked=now(),
        **failure,
    )


def photo_path(q):
    return checked(DATA / q, DATA)


def import_paths(folder):
    paths = sorted(
        p
        for p in folder.rglob("*")
        if p.suffix.lower() in (".jpg", ".jpeg", ".tif", ".tiff", ".png") and p.is_file()
    )
    if not 3 <= len(paths) <= 10000:
        fail("Require 3 to 10000 supported photos")
    return [checked(p, DATA) for p in paths]


def photo_row(q, photo, g):
    e = photo.exifData
    a = {"file": str(q.relative_to(DATA)), "camera": q.parent.name, "component": int(photo.component)}
    for k in (
        "make",
        "model",
        "dateTimeOriginal",
        "focalLength",
        "focalLength35mm",
        "lensModel",
        "GPSLatitude",
        "GPSLongitude",
        "GPSAltitude",
    ):
        x = getattr(e, k, None)
        a[k] = (
            x
            if x is None or isinstance(x, (str, int, bool)) or (isinstance(x, float) and math.isfinite(x))
            else str(x)
        )
    a["focal_valid"] = bool(g.hasValidFocalLengthData())
    a["dimensions"] = {"width": int(photo.imageDimensions.width), "height": int(photo.imageDimensions.height)}
    return a


def _photos(block):
    groups = block.getPhotogroups()
    for i in range(groups.getNumPhotogroups()):
        yield from groups.getPhotogroup(i).getPhotoArray()


def sdk_components(block):
    """Read the adjusted Block. Component 0/1 does not encode the full acquisition graph."""
    groups = block.getPhotogroups()
    by_id = {}
    for photo in _photos(block):
        key = str(int(photo.id))
        if key in by_id:
            fail("Duplicate SDK photo ID in adjusted Block")
        by_id[key] = int(photo.component)
    if len(by_id) != groups.getNumPhotos():
        fail("SDK photo component count mismatch")
    return {
        "source": "Bentley SDK Photo.component",
        "scope": "Adjusted Block only. 0 = unassigned, 1 = main. Does not identify all connected components.",
        "by_photo_id": by_id,
        "main_component_photos": sum(v == 1 for v in by_id.values()),
        "unassigned_photos": sum(v == 0 for v in by_id.values()),
        "posed_main_component": groups.getNumPhotosWithCompletePose_byComponent(1),
    }


def _positioning_source(state):
    if state.get("settings", {}).get("survey", {}).get("positions"):
        return "positions"
    return "exif" if state.get("use_gps") else "none"


def _prepare_poses(m, block, source):
    if source == "exif":
        return
    # Auto import can populate the center AND rotation in both structures,
    # even for a Block whose positioning level is still relative. Clear them
    # before applying explicit POS. Keep read-only EXIF for inspection.
    for photo in _photos(block):
        photo.pose = m.PoseData()
        photo.poseMetadata = m.PoseMetadata()
    block.setPositioningLevel(m.PositioningLevel.PositioningLevel_relative)
    block.setChanged()


def _check_poses(block, source):
    """Reject residual EXIF poses, including on reopen of an older input."""
    centers = 0
    for photo in _photos(block):
        pose, metadata = photo.pose, photo.poseMetadata
        centers += int(pose.center is not None)
        if source == "none" and (pose.center is not None or metadata.center is not None):
            fail("Unexpected camera position with GPS disabled. Prepare a fresh input.")
        if source != "exif" and (pose.rotation is not None or metadata.rotation is not None):
            fail("Unexpected imported camera orientation. Prepare a fresh input.")
        if source == "positions" and metadata.center is None:
            fail("Missing external POS metadata")
    if source == "none":
        if block.isGeoreferenced():
            fail("Unexpected georeferenced input Block with GPS disabled")
    elif centers != block.getPhotogroups().getNumPhotos() or not block.isGeoreferenced():
        fail("Incomplete camera positions or missing georeference")
    return centers


def job_op(m, r, s, p, j, stage, retry=False, fresh=False):
    if not (r / "queue" / "JobQueue.db").is_file():
        fail("Private job queue not initialized")
    mon = m.JobTaskMonitor(str(r / "queue"))
    if (
        len(
            [
                e
                for e in mon.getEngines(int(m.EngineStatus.EngineStatus_TurnedOn))
                if mon.getEngineDetails(e).last_beat < 45
            ]
        )
        != 1
        or mon.getRunningJobs(8760)
        or mon.getPendingJobs(8760)
    ):
        fail("Private queue not uniquely available and idle")
    before = status(m, j)
    allowed = {"failed"} if retry and not fresh else {"unsubmitted", "unknown"}
    if before["state"] not in allowed:
        fail("Submission refused for state " + before["state"])
    if not retry and before["job"]:
        fail("Job name exists, never implicitly resubmit")
    if retry and s.get(stage + "_attempts") != 1:
        fail("Only one retry allowed")
    k = stage + "_attempts"
    if s.get(k, 0) >= (2 if retry else 1):
        fail("Attempt budget exhausted")
    if s.get("intent"):
        fail("Unresolved submission intent; reconcile first")
    if not m.isLicenseValid():
        fail("Bentley SDK license unavailable: " + str(m.lastLicenseErrorMsg())[:220])
    s[k] = s.get(k, 0) + 1
    s["intent"] = {"stage": stage, "attempt": s[k], "prior_job": before["job"], "time": now()}
    write_state(r, s)
    event(r, "submit_intent", **s["intent"])
    if retry and stage == "osgb":
        err(j.resubmitProcessing())
    else:
        err(j.submitProcessing())
    after = status(m, j)
    if after["state"] in ("unknown", "unsubmitted") or not after["job"]:
        fail("Submission response ambiguous; reconcile, do not repeat")
    s[stage + "_job"] = after["job"]
    s.pop("intent")
    s.pop("retry_prepared", None)
    write_state(r, s)
    event(r, "submitted", stage=stage, job=after["job"])
    return after


def epsg_key(value):
    match = re.fullmatch(
        r"(?:EPSG:|urn:ogc:def:crs:EPSG:[^:]*:|https?://www\.opengis\.net/def/crs/EPSG/[^/]+/)([1-9][0-9]{3,5})",
        value.strip(),
        re.I,
    )
    return int(match.group(1)) if match else None


def production_coordinates(options, target, origin=None):
    """Read SDK state without supplying a requested value as a default."""
    missing = "__CC_MCP_SDK_OPTION_MISSING__"
    values = {key: options.get_string(key, missing) for key in ("SRS", "SRSOrigin")}
    if epsg_key(target) is None or epsg_key(values["SRS"]) != epsg_key(target):
        fail("OSGB production SRS readback mismatch: " + values["SRS"])
    if origin is not None:
        try:
            expected = tuple(float(x) for x in origin.split(","))
            actual = tuple(float(x) for x in values["SRSOrigin"].split(","))
            if (
                len(expected) != 3
                or len(actual) != 3
                or not all(math.isfinite(x) for x in (*expected, *actual))
            ):
                raise ValueError("expected three finite values")
            if not all(math.isclose(x, y, rel_tol=0, abs_tol=1e-6) for x, y in zip(expected, actual)):
                raise ValueError("origin differs from the requested value")
        except ValueError as e:
            fail("OSGB production origin readback mismatch: " + values["SRSOrigin"] + " (" + str(e) + ")")
    return {"srs": values["SRS"], "origin": None if values["SRSOrigin"] == missing else values["SRSOrigin"]}


def configure_projected_osgb(m, production, target, origin=None):
    d = m.ProductionDriverManager.getDriverByName("OSGB")
    meta = m.PropertyTree()
    d.getOptionsMetaDescription(meta)
    if meta.get_string("SRS.Type", "") != "String" or meta.get_string("SRSOrigin.Type", "") != "String":
        fail("Installed SDK OSGB driver does not advertise SRS and SRSOrigin strings")
    opts = production.getDriverOptions()
    opts.put_string("SRS", target)
    if origin is not None:
        opts.put_string("SRSOrigin", origin)
    production.setDriverOptions(opts)
    return production_coordinates(production.getDriverOptions(), target, origin)


def prepare_osgb(m, p, b, rec, op, target=None, origin=None):
    pr = m.Production(rec)
    rec.addProduction(pr)
    pr.setDriverName("OSGB")
    if pr.getDriverName() != "OSGB":
        fail("OSGB driver could not be set")
    if op.exists():
        fail("OSGB destination already exists")
    op.parent.mkdir(parents=True, exist_ok=True)
    resolved = configure_projected_osgb(m, pr, target, origin) if target else None
    pr.setDestination(str(op))
    b.setChanged()
    save(p)
    return pr, resolved


def resolve_reconstruction(b):
    if b is None:
        return None, []
    entries = [b.getReconstruction(i) for i in range(b.getNumReconstructions())]
    records = [{"id": str(e.getId()), "name": str(e.getName())} for e in entries]
    ids = [r["id"] for r in records]
    roles = [r["name"] for r in records]
    if (
        any(not x for x in ids)
        or len(set(ids)) != len(ids)
        or roles
        not in (
            [],
            ["Pilot reconstruction"],
            ["Configured pilot layout"],
            ["Pilot reconstruction", "Configured pilot layout"],
        )
    ):
        fail("SDK reconstruction identity is ambiguous: " + str(records))
    return (entries[-1] if entries else None), records


def layout_info(rec, mode):
    n = rec.getNumInternalTiles()
    if not 1 <= n <= 10000:
        fail("Layout contains zero tiles or exceeds the 10000 tile guard")
    return {
        "srs": rec.getSRS(),
        "tiles": n,
        "mode": mode,
        "tile_size": rec.getTiling().tileSize,
        "tile_names": [rec.getInternalTile(i).getName() for i in range(n)],
        "memory_gb_per_tile": rec.getEstimatedMemoryUsePerTile(),
        "reconstruction_id": str(rec.getId()),
    }


def verify_layout(m, rec, desired, size, srs, opts):
    t = rec.getTiling()
    if t.tilingType != desired or (srs != "local" and epsg_key(rec.getSRS()) != epsg_key(srs)):
        fail("SDK layout type or CRS differs from request")
    if desired in (m.TilingType.TilingType_regularPlanarGrid, m.TilingType.TilingType_regularVolumetricGrid):
        if abs(t.tileSize - size) > 1e-6:
            fail("SDK changed the requested tile size")
        if opts.get("grid_origin"):
            pt = t.customOrigin
            if t.autoOrigin or math.dist((pt.x, pt.y, pt.z), opts["grid_origin"]) > 1e-6:
                fail("Grid origin changed")
    if (
        desired == m.TilingType.TilingType_adaptive
        and abs(t.targetMemoryUse - opts["target_memory_gb"]) > 1e-5
    ):
        fail("SDK adaptive target memory changed")
    if opts.get("roi"):
        box = rec.getROI().getBoundingBox()
        if math.dist((box.xMin, box.xMax, box.yMin, box.yMax, box.zMin, box.zMax), opts["roi"]) > 1e-5:
            fail("SDK changed ROI bounds")


def verify_production(pr, driver, values, selected):
    if driver != pr.getDriverName():
        fail("Driver mismatch")
    if selected and sorted(t.getName() for t in pr.getTileExtent()) != sorted(selected):
        fail("Tile selection mismatch")
    saved = pr.getDriverOptions()
    for key, value in values.items():
        raw = saved.get_string(key, "__missing__")
        if key == "SRS":
            ok = epsg_key(raw) == epsg_key(value)
        elif key == "SRSOrigin":
            ok = math.dist(list(map(float, value.split(","))), list(map(float, raw.split(",")))) < 1e-6
        elif isinstance(value, bool):
            ok = raw.lower() in (str(value).lower(), str(int(value)))
        elif isinstance(value, (float, int)):
            ok = math.isclose(value, float(raw), rel_tol=1e-7, abs_tol=1e-10)
        else:
            ok = value == raw
        if not ok:
            fail("Production readback mismatch for " + key)


def bind_roots(source, target):
    # One SDK invocation per child process. Re-check even on a reopened run.
    global DATA, OUT
    import policy
    inputs, outputs = policy.roots(ROOT / "data", ROOT / "outputs")
    DATA = policy.select(source, inputs)
    OUT = policy.select(target, outputs)
    checked(source, DATA)
    checked(target, OUT)


def core(m, tool, a):
    if tool == "cc2_environment":
        q = Path(m.Project().getJobQueuePath()).resolve()
        if not (q / "JobQueue.db").is_file():
            return {"configured_default": str(q), "verified": False}
        mon = m.JobTaskMonitor(str(q))
        return dict(
            configured_default=str(q),
            verified=True,
            original_running=len(mon.getRunningJobs(8760)),
            original_pending=len(mon.getPendingJobs(8760)),
            original_live_engines=sum(
                mon.getEngineDetails(e).last_beat < 30
                for e in mon.getEngines(int(m.EngineStatus.EngineStatus_TurnedOn))
            ),
        )
    if tool == "cc2_host":
        return {
            "sdk": m.version(),
            "license": m.isLicenseValid(),
            "schema": "1.0",
            "scope": "local isolated projects",
        }
    if tool == "cc2_transform_points":
        points = a["points"]
        if not isinstance(points, list) or len(points) > 500:
            fail("Invalid coordinate sample size")
        tr = m.SRSTransformation(a["source"], a["target"])
        result = []
        for v in points:
            pt = tr.transform(m.Point3d(*v))
            if pt is None or not all(math.isfinite(c) for c in (pt.x, pt.y, pt.z)):
                fail("Invalid SDK coordinate transformation")
            result.append([pt.x, pt.y, pt.z])
        return result
    if tool == "cc2_create_run":
        id = a["native_id"]
        if not re.fullmatch("[0-9a-f]{32}", id):
            fail("Invalid native id")
        r = checked(BASE / id, BASE)
        bind_roots(a["image_dir"], a["output_dir"])
        ip = checked(Path(a["image_dir"]), DATA)
        op = checked(Path(a["output_dir"]), OUT)
        if not ip.is_dir() or ip == DATA or op == OUT or op.exists():
            fail("Invalid input or existing output")
        r.mkdir()
        (r / "queue").mkdir()
        p = m.Project()
        p.setName("ContextCapture pilot")
        p.setProjectFilePath(str(r / "pilot.ccmx"))
        if not p.setJobQueuePath(str(r / "queue")):
            fail("SDK rejected isolated queue")
        save(p)
        write_state(
            r,
            {
                "schema": "2.0",
                "run_id": id,
                "input": str(ip),
                "output": str(op),
                "use_gps": a.get("use_gps", False),
                "settings": a.get("settings", {}),
            },
        )
        event(r, "create_run")
        return {"run_id": id, "project": str(r / "pilot.ccmx"), "queue": str(r / "queue")}
    id = a["run_id"]
    if not re.fullmatch("[0-9a-f]{32}", id):
        fail("Invalid run id")
    r = checked(BASE / id, BASE)
    if not (r / "run.json").is_file():
        fail("Unknown run")
    f = checked(r / "pilot.ccmx", BASE)
    with lock(r):
        s = json.loads((r / "run.json").read_text(encoding="utf-8"))
        if s["run_id"] != id:
            fail("Native identity mismatch")
        bind_roots(s["input"], s["output"])
        opts = s.get("settings", {})
        p = m.Project()
        err(p.readFromFile(str(f)))
        queue = checked(r / "queue", BASE)
        if Path(str(p.getJobQueuePath())).resolve() != queue:
            fail("Not the isolated queue")
        if tool == "cc2_create_block":
            if p.getNumBlocks() != 0:
                fail("Input block already exists")
            b = m.Block(p)
            p.addBlock(b)
            b.setName("Input photos")
            save(p)
            event(r, "create_block")
            return {"blocks": p.getNumBlocks(), "block": 0}
        if tool == "cc2_import_photos":
            if p.getNumBlocks() != 1:
                fail("Create one input block first")
            b = block(p, 0)
            g = b.getPhotogroups()
            if g.getNumPhotos():
                fail("Input block already populated")
            paths = import_paths(checked(Path(s["input"]), DATA))
            gps = 0
            for q in paths:
                ph = g.addPhotoInAutoMode(str(q))
                if ph is None:
                    fail("SDK could not import " + q.name)
                gps += int(ph.pose.center is not None)
            source = _positioning_source(s)
            _prepare_poses(m, b, source)
            survey = apply_input(m, p, b, opts.get("survey", {}), data_root=DATA)
            if survey["underobserved"]:
                fail("Each control or check point needs at least two distinct photos")
            if source == "exif":
                if gps != len(paths):
                    fail("Not all photos expose SDK positions; georeferencing stopped")
                b.setPositioningLevel(m.PositioningLevel.PositioningLevel_georeferenced)
            centers = _check_poses(b, source)
            meta = []
            for i in range(g.getNumPhotogroups()):
                group = g.getPhotogroup(i)
                for ph in group.getPhotoArray():
                    meta.append(
                        photo_row(photo_path(str(Path(ph.imageFilePath).relative_to(DATA))), ph, group)
                    )
            if len(meta) != len(paths):
                fail("SDK import count mismatch")
            (r / "photos.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            b.setChanged()
            save(p)
            event(r, "import_photos", images=len(meta), positioning_source=source, pose_centers=centers)
            return {
                "photos": len(meta),
                "gps": gps,
                "positioning_source": source,
                "pose_centers": centers,
                "groups": g.getNumPhotogroups(),
                "at_ready": b.isReadyForAT(),
                "survey": survey,
                "metadata": meta[:3],
                "metadata_file": str(r / "photos.json"),
            }
        if tool == "cc2_submit_at":
            if p.getNumBlocks() not in (1, 2) or s.get("at_attempts") or s.get("intent"):
                fail("AT already submitted or state is unexpected")
            base = block(p, 0)
            if not base.isReadyForAT():
                fail("Block is not ready for aerotriangulation")
            _check_poses(base, _positioning_source(s))
            if p.getNumBlocks() == 2:
                b = block(p, 1)
            else:
                b = m.Block(p)
                p.addBlock(b)
                if not b.setBlockTemplate(m.BlockTemplate.Template_adjusted, base):
                    fail("AT template rejected")
            b.setName("Pilot aerotriangulation")
            if _positioning_source(s) == "none":
                _check_poses(b, "none")
            j = b.getAT()
            actual = apply_at(m, j, opts.get("at_settings", {}))
            event(r, "at_settings", settings=actual)
            b.setChanged()
            save(p)
            return job_op(m, r, s, p, j, "at")
        b = block(p, p.getNumBlocks() - 1) if p.getNumBlocks() >= 2 else None
        at = b.getAT() if b else None
        rec, reconstructions = resolve_reconstruction(b)
        if rec and rec.getNumProductions() > 1:
            fail("Ambiguous production identity")
        pr = rec.getProduction(0) if rec and rec.getNumProductions() else None
        if pr and (
            pr.getDriverName() != opts.get("driver", "OSGB")
            or Path(pr.getDestination()).resolve() != Path(s["output"])
        ):
            fail("Stored production driver or output differs from request")
        if tool == "cc2_status":
            observation = {
                "run_id": id,
                "blocks": p.getNumBlocks(),
                "photos": block(p, 0).getPhotogroups().getNumPhotos() if p.getNumBlocks() else 0,
                "intent": s.get("intent"),
                "at": status(m, at) if at else None,
                "osgb": status(m, pr, reconstruction=rec) if pr else None,
                "queue": str(queue),
            }
            observation.update(
                reconstruction_exists=rec is not None,
                reconstruction_id=reconstructions[-1]["id"] if rec else None,
                reconstructions=reconstructions,
                checked=now(),
            )
            observation.update(
                production_exists=pr is not None,
                driver=pr.getDriverName() if pr else None,
                attempts={k: s.get(k + "_attempts", 0) for k in ("at", "osgb")},
            )
            if not s.get("intent"):
                for stage in ("at", "osgb"):
                    actual = observation.get(stage) or {}
                    claimed = s.get(stage + "_job")
                    if (
                        stage == "at"
                        and s.get("retry_prepared")
                        and p.getNumBlocks() == 3
                        and not actual.get("job")
                        and actual.get("state") in ("unsubmitted", "unknown")
                    ):
                        observation["retry_prepared"] = True
                        continue
                    if claimed:
                        if actual.get("job") != claimed or not s.get(stage + "_attempts"):
                            fail("Recorded native job ID disagrees with reopened project: " + stage)
                    elif (
                        actual.get("job")
                        or actual.get("state") not in (None, "unknown", "unsubmitted")
                        or s.get(stage + "_attempts")
                    ):
                        fail("Cannot establish job ownership: " + stage)
            if (queue / "JobQueue.db").is_file():
                mon = m.JobTaskMonitor(str(queue))
                observation["queue_health"] = {
                    "engines_online": sum(
                        mon.getEngineDetails(e).last_beat <= 45
                        for e in mon.getEngines(int(m.EngineStatus.EngineStatus_TurnedOn))
                    ),
                    "jobs_running": len(mon.getRunningJobs(8760)),
                    "jobs_pending": len(mon.getPendingJobs(8760)),
                }
            if pr and observation["osgb"]["state"] == "completed":
                files = [
                    x
                    for x in checked(Path(s["output"]), OUT).rglob(
                        "*.osgb" if pr.getDriverName() == "OSGB" else "*"
                    )
                    if x.is_file() and x.stat().st_size
                ]
                observation["osgb"]["nonempty_files"] = len(files)
            return observation
        if not at:
            fail("AT has not been prepared")
        st = status(m, at)
        if tool == "cc2_recover":
            intent = s.get("intent")
            if not intent:
                return {"recovered": False, "note": "No unresolved submission"}
            j = at if intent["stage"] == "at" else pr
            if not j:
                fail("Intended job object missing: manual triage required")
            current = status(m, j)
            if (
                not current["job"]
                or current["job"] == intent["prior_job"]
                or current["state"] in ("unsubmitted", "unknown")
            ):
                fail("Cannot uniquely confirm submission; duplicate submission not attempted")
            s[intent["stage"] + "_job"] = current["job"]
            s.pop("intent")
            s.pop("retry_prepared", None)
            write_state(r, s)
            event(r, "reconciled", job=current["job"])
            return {"recovered": True, "job": current}
        if tool == "cc2_retry_at":
            base = block(p, 0)
            _check_poses(base, _positioning_source(s))
            if (
                p.getNumBlocks() == 3
                and s.get("retry_prepared") == s.get("at_job")
                and s.get("at_job")
                and not s.get("intent")
            ):
                old = status(m, block(p, 1).getAT())
                if (
                    old["job"] != s["at_job"]
                    or old["state"] != "failed"
                    or b.getName() != "Pilot aerotriangulation retry"
                    or st["job"]
                ):
                    fail("AT retry identity cannot be recovered")
                if _positioning_source(s) == "none":
                    _check_poses(b, "none")
                return job_op(m, r, s, p, at, "at", retry=True, fresh=True)
            if (
                st["state"] != "failed"
                or st["job"] != s.get("at_job")
                or s.get("at_attempts") != 1
                or s.get("intent")
            ):
                fail("Retry requires the first attempt to have failed, with no unresolved submission")
            if not base.isReadyForAT():
                fail("Original input block is not ready")
            if p.getNumBlocks() != 2:
                fail("An adjusted block for retry already exists; do not duplicate")
            s["retry_prepared"] = st["job"]
            write_state(r, s)
            retry_block = m.Block(p)
            p.addBlock(retry_block)
            if not retry_block.setBlockTemplate(m.BlockTemplate.Template_adjusted, base):
                fail("AT retry template rejected")
            retry_block.setName("Pilot aerotriangulation retry")
            if _positioning_source(s) == "none":
                _check_poses(retry_block, "none")
            retry_at = retry_block.getAT()
            actual = apply_at(m, retry_at, opts.get("at_settings", {}))
            event(r, "at_retry_settings", settings=actual)
            retry_block.setChanged()
            save(p)
            event(r, "at_retry_prepared", previous=st["job"])
            return job_op(m, r, s, p, retry_at, "at", retry=True, fresh=True)
        if tool == "cc2_retry_osgb":
            if not pr or status(m, pr)["job"] != s.get("osgb_job") or not pr.canBeResubmitted():
                fail("SDK reports production cannot be retried")
            return job_op(m, r, s, p, pr, "osgb", retry=True)
        if st["state"] != "completed":
            fail("AT must complete before this operation")
        if tool == "cc2_at_report":
            if not b.canGenerateQualityReport() or not b.generateQualityReport(True):
                fail("Bentley quality report unavailable")
            components = sdk_components(b)
            return {
                "report": str(b.getQualityReportPath()),
                "control_points": control_point_report(m, p, b),
                "georeferenced": b.isGeoreferenced(),
                "photos": b.getPhotogroups().getNumPhotos(),
                "posed_main_component": components["posed_main_component"],
                "sdk_components": components,
            }
        if tool == "cc2_create_reconstruction":
            if rec:
                fail("Reconstruction already exists")
            if not b.isReadyForReconstruction():
                fail("Adjusted block cannot be reconstructed")
            rec = m.Reconstruction(b)
            err(b.addReconstruction(rec))
            rec.setName("Pilot reconstruction")
            if rec.getNumInternalTiles() < 1:
                fail("SDK generated empty reconstruction layout")
            b.setChanged()
            save(p)
            event(r, "create_reconstruction", tiles=rec.getNumInternalTiles())
            return {"tiles": rec.getNumInternalTiles(), "srs": rec.getSRS()}
        if tool == "cc2_layout":
            if pr:
                fail("Layout is locked once production is prepared")
            srs = a.get("srs", "local")
            size = a.get("tile_size", 50)
            mode = a.get("mode", "single")
            if not 1 <= size <= 10000:
                fail("Tile size out of range")
            if not b.isReadyForReconstruction():
                fail("Adjusted block cannot be reconstructed")
            desired = {
                "grid": m.TilingType.TilingType_regularPlanarGrid,
                "single": m.TilingType.TilingType_noTiling,
                "adaptive": m.TilingType.TilingType_adaptive,
                "volume": m.TilingType.TilingType_regularVolumetricGrid,
            }[mode]
            if rec and reconstructions[-1]["name"] == "Configured pilot layout":
                verify_layout(m, rec, desired, size, srs, opts)
                return layout_info(rec, mode)
            planned = m.Reconstruction(b)
            planned.setName("Configured pilot layout")
            if srs != "local":
                if (
                    not b.isGeoreferenced()
                    or not re.fullmatch("EPSG:[1-9][0-9]{3,5}", srs)
                    or not planned.setSRS(srs)
                ):
                    fail("SDK rejected projected layout or adjusted block lacks a georeference")
            roi = planned.getDefaultROI()
            if opts.get("roi"):
                if not roi.setBox(m.BoundingBox(*opts["roi"])) or not roi.isValid():
                    fail("Invalid reconstruction ROI")
            planned.setROI(roi)
            configured = apply_reconstruction(m, planned, opts.get("reconstruction_settings", {}))
            t = planned.getTiling()
            t.tilingType = desired
            if mode in ("grid", "volume"):
                t.tileSize = size
                t.discardEmptyTiles = True
                if opts.get("grid_origin"):
                    t.autoOrigin = False
                    t.customOrigin = m.Point3d(*opts["grid_origin"])
            if mode == "adaptive":
                t.targetMemoryUse = opts["target_memory_gb"]
            planned.setTiling(t)
            err(b.addReconstruction(planned))
            verify_layout(m, planned, desired, size, srs, opts)
            result = layout_info(planned, mode)
            b.setChanged()
            save(p)
            event(r, "set_layout", settings=configured, **result)
            return result
        if tool in ("cc2_prepare_production", "cc2_submit_osgb"):
            if not rec or reconstructions[-1]["name"] != "Configured pilot layout":
                fail("An unambiguous configured reconstruction is required")
            if s.get("osgb_attempts") or s.get("intent"):
                fail("Production already submitted or unresolved intent")
            op = checked(Path(s["output"]), OUT)
            if op.exists():
                fail("Output already exists")
            driver = opts.get("driver", "OSGB")
            values = dict(opts.get("driver_options", {}))
            if a.get("production_srs"):
                values["SRS"] = a["production_srs"]
            if a.get("production_origin"):
                values["SRSOrigin"] = a["production_origin"]
            selected = opts.get("tiles", [])
            if not pr:
                if tool != "cc2_prepare_production":
                    fail("Prepare and reopen before submitting")
                op.parent.mkdir(parents=True, exist_ok=True)
                pr = m.Production(rec)
                rec.addProduction(pr)
                resolved = apply_driver(m, pr, driver, values)
                pr.setDestination(str(op))
                if selected:
                    vec = m.InternalTileVec()
                    for i in range(rec.getNumInternalTiles()):
                        tile = rec.getInternalTile(i)
                        if tile.getName() in selected:
                            vec.append(tile)
                    if len(vec) != len(selected):
                        fail("Requested tile not found in layout")
                    pr.setTileExtent(vec)
                b.setChanged()
                save(p)
                event(r, "production_options", driver=driver, values=resolved, tiles=selected)
            verify_production(pr, driver, values, selected)
            if tool == "cc2_prepare_production":
                return {
                    "driver": driver,
                    "options": values,
                    "destination": str(op),
                    "tiles": selected,
                    "id": str(pr.getId()),
                }
            if a["production_id"] != str(pr.getId()):
                fail("Production identity changed since preflight")
            return job_op(m, r, s, p, pr, "osgb")
        fail("Unknown tool")


if __name__ == "__main__":
    try:
        binding = json.loads((ROOT / "config" / "sdk.local.json").read_text(encoding="utf-8-sig"))
        h = os.add_dll_directory(binding["bin"])
        import itwincapturemodelerflex as m

        if Path(m.ccBinDir).resolve() != Path(binding["bin"]).resolve() or m.version().split(".")[0] != "26":
            fail("Incompatible SDK version or binary directory")
        x = json.load(sys.stdin.buffer)
        result = {"ok": True, "result": core(m, x["tool"], x["args"])}
    except Exception as e:
        result = {
            "ok": False,
            "code": getattr(e, "code", "SDK_REJECTED"),
            "error": type(e).__name__ + ": " + str(e),
            "traceback": traceback.format_exc(),
        }
    print("\nCC2_RESULT " + json.dumps(result, ensure_ascii=True), flush=True)
