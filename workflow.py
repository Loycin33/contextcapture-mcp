"""One resumable workflow per private project. No client, UI or model in the loop."""

from __future__ import annotations

import hashlib
import math
import os
import statistics
import time
import traceback
from pathlib import Path

import geo_core as g
import scheduler
import sdk_catalog
from production_spec import NATIVE_KEYS, schema

GiB = 1024**3


def check_resources(res, minimum=8):
    if res["disk_free_bytes"] < max(8, minimum) * GiB or (res["ram_available_bytes"] or 0) < 2 * GiB:
        g.arm("RESOURCE_LOW", f"Require {minimum:g} GiB disk reserve and 2 GiB free RAM")


def recommend(summary, res):
    from survey_qa import recommend as suggest

    return suggest(
        summary,
        (res["ram_available_bytes"] or 0) / GiB,
        max((x["vram_free_mib"] / 1024 for x in res["gpu"]), default=None),
        res["disk_free_bytes"] / GiB,
    )


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024**2), b""):
            h.update(block)
    return h.hexdigest()


def unchanged(paths, detail):
    rows = g.obj(detail)["photos"]
    root = Path(os.path.commonpath([f.parent for f in paths]))
    return len(rows) == len(paths) and all(
        f.relative_to(root).as_posix() == row["file"]
        and f.stat().st_size == row["bytes"]
        and digest(f) == row["sha256"]
        for f, row in zip(paths, rows)
    )


def reference_points(a, photos):
    from survey_spatial import transform_xy

    positions = a["survey"].get("positions")
    if not positions and a["use_gps"]:
        return photos
    if not positions:
        positions = [pt for pt in a["survey"].get("control_points", []) if not pt["check_point"]]
    result = []
    groups = {}
    for pt in positions:
        groups.setdefault(pt["srs"], []).append(pt["position"][:2])
    for crs, coords in groups.items():
        xy = transform_xy(coords, crs, "EPSG:4326")["points"]
        result.extend(dict(GPSLongitude=x, GPSLatitude=y) for x, y in xy)
    return result


def production_options(a, refs, driver):
    if a["output_crs_policy"] != "require_layout_crs":
        return {}
    from survey_spatial import describe_crs, transform_xy

    if not driver["srs"]:
        g.arm("UNSUPPORTED_DRIVER", "Driver has no target CRS option")
    target = a["srs"]
    ll = [(float(x["GPSLongitude"]), float(x["GPSLatitude"])) for x in refs]
    if not ll:
        g.arm("BAD_CRS", "No usable reference positions")
    area = describe_crs(target)["area_wgs84"]
    if area:
        w, s, e, n = area
        if any(not (s <= y <= n and (w <= x <= e if w <= e else (x >= w or x <= e))) for x, y in ll):
            g.arm("BAD_CRS", "Positions outside the requested CRS area of use")
    xy = list(map(statistics.median, zip(*ll)))
    independent = transform_xy([xy], "EPSG:4326", target)["points"][0]
    native = g.native("transform_points", source="EPSG:4326", target=target, points=[[*xy, 0]])[0]
    if math.dist(independent, native[:2]) > 0.01:
        g.arm("CRS_DISAGREEMENT", "PROJ and the SDK disagree at the reference median")
    result = {"production_srs": target}
    if driver["origin"]:
        result["production_origin"] = ",".join(str(round(c)) for c in native)
    return result


class Boundary(Exception):
    """A deferred control may only take effect outside an SDK job."""


def check_recovery_jobs(state, live, run, stage):
    """Validate both native jobs before g.bump can merge any cached observations.

    bentley.cc2_status provides raw at/osgb directly. cc3_native_status can also
    expose raw_* alongside the merged fields. A cache must never hide a conflict.
    """
    for key in ("at", "osgb"):
        observed = live.get(key) or {}
        raw = live.get("raw_" + key, observed) or {}
        cached = state.get(key) or {}
        count = run.get(key + "_attempts", 0)
        if (
            any(raw.get(field) != observed.get(field) for field in ("job", "state"))
            or type(count) is not int
            or type(live["attempts"].get(key)) is not int
            or live["attempts"][key] != count
        ):
            g.arm("INTENT_UNRESOLVED", "Conflicting raw or cached job evidence: " + key)
        if stage == "at" and key == "osgb":
            if (
                raw.get("job")
                or cached.get("job")
                or run.get("osgb_job")
                or count
                or raw.get("state") not in (None, "unsubmitted", "unknown")
            ):
                g.arm("INTENT_UNRESOLVED", "Unexpected production during AT reconciliation")
            continue
        if (
            not raw.get("job")
            or raw["job"] != run.get(key + "_job")
            or raw.get("state") not in ("pending", "running", "completed", "failed", "cancelled")
            or count not in (1, 2)
            or g.merged(cached, observed) != observed
        ):
            g.arm("INTENT_UNRESOLVED", "Native job cannot be independently confirmed: " + key)
        if key != stage and (
            raw["state"] != "completed"
            or raw["job"] != cached.get("job")
            or not state.get("at_quality")
            or live.get("reconstruction_id") is None
            or live["reconstruction_id"] != (state.get("layout") or {}).get("reconstruction_id")
        ):
            g.arm("INTENT_UNRESOLVED", "Production does not match the completed AT and layout")


class Supervisor:
    def __init__(self, wid):
        self.wid = wid
        self.p = g.state_path(wid)
        self.s = g.obj(self.p)
        self.a = self.s["spec"]
        self.folder = self.p.parent
        self.run = g.R / "runs" / wid
        self.lease = self.run / "engine_lease.json"
        self.survey = self.folder / "survey"
        self.detail = self.survey / "photos.json"
        self.started = time.monotonic()

    def trans(self, state, **updates):
        return g.bump(self.p, self.s, state, worker_pid=os.getpid(), **updates)

    def native(self, op, **kw):
        return g.native(op, run_id=self.wid, **kw)

    def inspect(self):
        return g.engine("inspect", self.wid)

    def boundary(self):
        action = scheduler.request(self.wid)["control"]
        if action == "cancel" and self.s.get("compute") == "completed":
            # Keep validating a finished model. A cancel cannot undo an export.
            return
        if action in ("pause", "cancel"):
            raise Boundary("PAUSED" if action == "pause" else "CANCELLED")

    def release(self):
        if not self.lease.exists():
            if self.s.get("environment") in ("private", "restoring", "pending"):
                self.trans(
                    "ENVIRONMENT_PENDING",
                    environment="pending",
                    engine_restore_error={
                        "code": "MISSING_LEASE",
                        "message": "Cannot verify the missing Engine lease",
                    },
                )
                return False
            return True
        if self.s.get("environment") == "restored" and g.obj(self.lease)["state"] == "restored":
            return True
        return g.restore_environment(self.s, lambda: g.engine("restore", self.wid), self.inspect, self.trans)

    def private_engine(self):
        if self.a["engine_policy"] == "approved_idle_handoff":
            lease = g.obj(self.lease) if self.lease.exists() else None
            if not lease or lease["state"] == "restored":
                scheduler.authorize(self.a)
                before = self.inspect()
                if any(
                    before[k]
                    for k in (
                        "original_running",
                        "original_pending",
                        "private_live_engines",
                        "private_running",
                        "private_pending",
                    )
                ):
                    g.arm("QUEUE_CONFLICT", "An original or private queue is not idle")
                self.trans("ENGINE_HANDOFF", engine_before=before, environment="handoff")
                g.engine("start", self.wid, "approved-idle-handoff")
            elif lease["state"] != "private_started":
                g.arm("ENGINE_LEASE_UNCERTAIN", "Recover the original environment first")
            for _ in range(25):
                if self.native("status").get("queue_health", {}).get("engines_online") == 1:
                    self.trans("ENGINE_READY", environment="private")
                    break
                time.sleep(2)
            else:
                g.arm("NO_ISOLATED_ENGINE", "No private Engine heartbeat")
        elif (self.native("status").get("queue_health") or {}).get("engines_online") != 1:
            g.arm(
                "NO_ISOLATED_ENGINE",
                "Attach a dedicated Engine to this private project queue before resuming",
            )

    def preflight(self):
        from survey_qa import inspect_photos

        a = self.a
        res = g.resources()
        target = g.workspace_root(a["output_dir"], True)
        res["disk_free_bytes"] = min(res["disk_free_bytes"], g.shutil.disk_usage(target).free)
        check_resources(res)
        self.trans("PREFLIGHT", error=None, resources=res)
        catalog = sdk_catalog.invoke("cc3_sdk_catalog", {})
        if not catalog["compatible"] or not catalog["license"]:
            g.arm("SDK_NOT_READY", "Check the SDK version and license")
        driver = next((d for d in catalog["drivers"] if d["name"] == a["driver"]), None)
        if not driver:
            g.arm("UNSUPPORTED_DRIVER", a["driver"])
        sdk_catalog.invoke("cc3_driver_options", dict(driver=a["driver"], options=a["driver_options"]))
        if a["driver"] == "OSGB" and a["mode"] == "full":
            exe = g.P / "config/viewer.local.json"
            if not exe.is_file() or not Path(g.obj(exe)["osgconv"]).is_file():
                g.arm("DECODER_UNAVAILABLE", "Configure the local OSGB decoder first")
            import osgb_audit  # noqa: F401 - ensure dependencies are present before costly work
        paths = g.input_paths(a["image_dir"])
        check_resources(res, max(8, math.ceil(sum(p.stat().st_size for p in paths) * 6 / GiB)))
        if self.s.get("photo_quality"):
            if not self.detail.exists() or not unchanged(paths, self.detail):
                g.arm("INPUT_CHANGED", "The original input inventory no longer matches inspection")
            summary = self.s["photo_quality"]
        else:
            self.trans("CHECKING_PHOTOS", sdk=catalog["sdk"])
            summary = inspect_photos(paths, self.survey)
            self.trans("PHOTOS_CHECKED", photo_quality=summary, recommendation=recommend(summary, res))
        if not summary["gate_passed"] or summary["corrupt"] or summary["duplicates"]:
            g.arm("INPUT_QUALITY", "Resolve corrupt or duplicate inputs and review the photo report")
        if a["use_gps"] and not a["survey"].get("positions") and summary["gps"] != len(paths):
            g.arm("INCOMPLETE_GPS", "EXIF positioning requires a valid position for every photo")
        self.boundary()
        if not self.run.exists():
            if Path(a["output_dir"]).exists():
                g.arm("OUTPUT_EXISTS", "Output was created after reservation")
            g.native(
                "create_run",
                native_id=self.wid,
                image_dir=a["image_dir"],
                output_dir=a["output_dir"],
                use_gps=a["use_gps"],
                settings={k: a[k] for k in NATIVE_KEYS if k in a},
            )
        run = g.obj(self.run / "run.json")
        if (
            run["input"] != a["image_dir"]
            or run["output"] != a["output_dir"]
            or run.get("use_gps") is not a["use_gps"]
            or run["settings"] != {k: a[k] for k in NATIVE_KEYS if k in a}
        ):
            g.arm("PROJECT_MISMATCH", "Stored project settings changed")
        st = self.native("status")
        if not st["blocks"]:
            self.trans("CREATING_BLOCK", block=self.native("create_block"))
        if not st["photos"]:
            self.trans("IMPORTING", import_result=self.native("import_photos"))
        st = self.native("status")
        if st["photos"] != len(paths) or not unchanged(g.input_paths(a["image_dir"]), self.detail):
            g.arm("INPUT_CHANGED", "Imported files no longer match the inspected input set")
        refs = reference_points(a, g.obj(self.run / "photos.json"))
        if refs:
            g.persist(self.survey / "references.json", refs)
        options = production_options(a, refs, driver)
        if "production_options" in self.s and self.s["production_options"] != options:
            g.arm("PROJECT_MISMATCH", "Production origin changed")
        self.trans("IMPORT_VERIFIED", native=st, production_options=options)
        g.meter(self.p, self.s, self.run)
        return st

    def monitor(self, stage):
        started = time.monotonic()
        from diagnostics import monitor_sample
        import policy
        limit = policy.load()["stall_seconds"]
        initial = None
        lost = 0
        while True:
            for trial in range(4):
                try:
                    st = self.native("status")
                    break
                except g.Fault as exc:
                    if trial == 3 or (
                        exc.code not in ("PROCESS_UNAVAILABLE", "SDK_PROCESS_FAILED")
                        and "Run is busy" not in str(exc)
                    ):
                        raise
                    time.sleep(2**trial)
            j = st.get(stage)
            if not j or j["state"] in ("unsubmitted", "unknown"):
                g.arm("INTENT_UNRESOLVED", "Cannot prove job identity. No resubmission.")
            code = j["state"]
            progress = j.get("percent") or 0
            if initial is None:
                initial = progress
            eta = None
            if progress > initial and progress < 100:
                eta = round((time.monotonic() - started) * (100 - progress) / (progress - initial))
            disk = min(g.shutil.disk_usage(path).free for path in
                       (g.P, g.workspace_root(self.a["output_dir"], True)))
            healthy = (st.get("queue_health") or {}).get("engines_online") == 1
            signal = monitor_sample(stage, progress, healthy, self.s.get("monitor"), limit)
            self.trans(
                stage.upper() + "_MONITORING",
                native=st, monitor=signal,
                eta_seconds=eta,
                disk_warning=disk < 8 * GiB,
                control_requested=scheduler.request(self.wid)["control"],
            )
            g.meter(self.p, self.s, self.run)
            if code == "completed":
                return st
            if code in ("failed", "cancelled"):
                g.arm("JOB_" + code.upper(), str(j)[:1800])
            lost = 0 if healthy else lost + 1
            if lost >= 4:
                g.arm("NO_ISOLATED_ENGINE", "Engine heartbeat lost. Job preserved for reconciliation.")
            time.sleep(10)

    def stage(self, st, key):
        job = st.get(key) or {}
        retry = scheduler.request(self.wid)["retry"] == key
        if job.get("state") == "completed":
            return st
        if job.get("state") in ("running", "pending"):
            return self.monitor(key)
        if job.get("state") in ("failed", "cancelled") and not retry:
            g.arm("JOB_" + job["state"].upper(), str(job)[:1400])
        self.boundary()
        scheduler.authorize(self.a)
        check_resources(g.resources())
        if self.a["engine_policy"] == "approved_idle_handoff":
            before = self.inspect()
            if before["original_running"] or before["original_pending"] or before["original_live_engines"]:
                g.arm("QUEUE_CONFLICT", "Original queue needs its Engine. New stage deferred.")
        if retry and (job.get("state") == "failed" or key == "at" and st.get("retry_prepared")):
            self.trans("RETRY_SUBMITTING", retry_stage=key)
            result = self.native("retry_" + key)
        elif st["attempts"][key] or job.get("job") or retry:
            g.arm("INTENT_UNRESOLVED", "Submission is not provably fresh")
        else:
            if key == "at":
                self.trans("AT_SUBMITTING")
                result = self.native("submit_at")
            else:
                options = self.s["production_options"]
                prepared = self.native("prepare_production", **options)
                self.trans("PRODUCTION_PREPARED", production=prepared)
                self.boundary()
                self.trans("OSGB_SUBMITTING")
                result = self.native("submit_osgb", production_id=prepared["id"], **options)
        self.trans(key.upper() + "_ACCEPTED", **{key + "_submission": result})
        return self.monitor(key)

    def run_production(self):
        from survey_qa import inspect_at

        a = self.a
        scheduler.authorize(a)
        st = self.preflight()
        if a["mode"] == "prepare":
            self.trans("PREPARED", native=st)
            return
        if st.get("intent"):
            try:
                self.native("recover")
            except Exception as exc:
                g.arm("INTENT_UNRESOLVED", str(exc))
            st = self.native("status")
        active = any((st.get(k) or {}).get("state") in ("running", "pending") for k in ("at", "osgb"))
        if not active:
            self.boundary()
        if (st.get("osgb") or {}).get("state") != "completed":
            self.private_engine()
        if not st.get("production_exists"):
            st = self.stage(st, "at")
            q = self.native("at_report")
            report = inspect_at(
                Path(q["report"]).with_name("ATReport.xml"),
                self.survey,
                control_points=q.get("control_points") or None,
                sdk_components=q.get("sdk_components"),
            )
            self.trans("AT_QUALITY_CHECKED", quality=q, at_quality=report)
            if (
                q["posed_main_component"] < q["photos"] * a["min_oriented_fraction"]
                or q["photos"] != report["photos"]
                or not report["gate_passed"]
                or "max_rms_px" in a
                and (report["rms_px"] is None or report["rms_px"] > a["max_rms_px"])
            ):
                g.arm("QUALITY_GATE", "AT did not meet the requested orientation, integrity or RMS gate")
            self.boundary()
            layout = self.native("layout", mode=a["tiling"], tile_size=a["tile_size"], srs=a["srs"])
            if self.s.get("layout") and self.s["layout"]["reconstruction_id"] != layout["reconstruction_id"]:
                g.arm("PROJECT_MISMATCH", "Reconstruction identity changed")
            st = self.native("status")
            self.trans("LAYOUT_CHECK", layout=layout, native=st)
            if layout["tiles"] < a["min_tiles"]:
                g.arm("TILING_GATE", "Fewer native tiles than requested")
            if layout["memory_gb_per_tile"] > g.resources()["ram_available_bytes"] / GiB:
                g.arm("RESOURCE_LOW", "SDK memory estimate exceeds currently available RAM")
        if (
            not self.s.get("at_quality")
            or not self.s.get("layout")
            or st["reconstruction_id"] != self.s["layout"]["reconstruction_id"]
        ):
            g.arm("PROJECT_MISMATCH", "Missing AT or layout checkpoint")
        st = self.stage(st, "osgb")
        self.trans(
            "PRODUCTION_DONE",
            compute="completed",
            native=st,
            output=a["output_dir"],
            quality_state="checking",
        )

    def audit(self):
        a = self.a
        folder = Path(g.scoped(a["output_dir"], g.OUT, False))
        if not folder.is_dir():
            g.arm("OUTPUT_MISSING", "Native destination missing")
        self.boundary()
        self.trans("CHECKING_MODEL", quality_state="checking", error=None)
        check_resources(g.resources())
        qa = self.folder / "qa"
        if qa.exists():
            qa.rename(self.folder / f"qa-archived-{time.time_ns()}")
        if a["driver"] == "OSGB":
            from osgb_audit import audit

            refs = self.survey / "references.json"
            spec = {**a, "use_gps": refs.exists()}
            layout = self.s["layout"]
            if a.get("tiles"):
                layout = {**layout, "tiles": len(a["tiles"]), "tile_names": a["tiles"]}
            result = audit(
                folder,
                qa,
                layout=layout,
                spec=spec,
                photos=g.obj(refs) if refs.exists() else [],
                production_options=self.s["production_options"],
            )
            written = {p.name for p in (folder / "Data").glob("Tile_*") if p.is_dir()}
            missing = set(layout["tile_names"]) - written
            if missing or len(written) != layout["tiles"]:
                result.setdefault("errors", []).append("Expected tile roots missing: " + str(sorted(missing)))
            elif result["gate_passed"]:
                from validate_scene import validate

                try:
                    validate(qa, folder)
                except ValueError as exc:
                    result["errors"].append("Independent scene verification: " + str(exc)[:900])
            if result.get("errors"):
                from osgb_report import write_html

                result.update(gate_passed=False, review_required=True)
                g.persist(qa / "audit.json", result)
                write_html(qa / "report.html", result)
        else:
            from delivery import audit_export

            result = audit_export(folder, qa, a)
        ok = result["gate_passed"]
        summary = {
            k: result[k]
            for k in (
                "files",
                "total_bytes",
                "tiles",
                "empty_tiles",
                "geometry_tiles",
                "output_crs",
                "output_origin",
                "faces",
                "hole_count",
                "decoded_textures",
                "leaf_pages",
                "duplicate_faces",
                "nonmanifold_edges",
                "degenerate_faces",
                "horizontal_units",
                "elapsed_seconds",
                "gate_passed",
                "review_required",
                "warnings",
                "errors",
                "driver",
            )
            if k in result
        }
        self.trans("QUALITY_DONE", artifact_check=summary, quality_state="passed" if ok else "failed")
        if not ok:
            g.arm("OUTPUT_QUALITY_GATE", str(result.get("errors"))[:1600])

    def recover_intent(self):
        """Operator-triggered identity check only, under both manual operation locks."""
        record = self.run / "run.json"
        if (
            self.s["id"] != self.wid
            or self.s.get("native_id") != self.wid
            or self.s.get("scheduler") != 1
            or record.resolve() != record
            or self.s.get("finish_after_restore")
            or scheduler.owns_environment(self.s)
        ):
            g.arm("STAGE_DENIED", "Check the native workflow and restore the Engine lease first")
        run = g.obj(record)
        previous = (self.s.get("native") or {}).get("intent")
        intent = self.s.get("recovery_intent") or previous or run.get("intent")
        unresolved = (self.s.get("error") or {}).get("code") == "INTENT_UNRESOLVED"
        if not unresolved and intent is None:
            return {"recovered": False, "submitted": False, "note": "No unresolved submission"}
        if not isinstance(intent, dict) or any(
            item is not None and item != intent for item in (previous, run.get("intent"))
        ):
            g.arm("INTENT_UNRESOLVED", "Missing or conflicting submission intent")
        stage, attempt = intent.get("stage"), intent.get("attempt")
        if (
            run.get("run_id") != self.wid
            or stage not in ("at", "osgb")
            or type(attempt) is not int
            or attempt not in (1, 2)
            or run.get(stage + "_attempts") != attempt
            or "prior_job" not in intent
        ):
            g.arm("INTENT_UNRESOLVED", "Submission stage or attempt cannot be established")

        # A process can exit between the SDK clearing run.intent and the independent
        # status read. Preserve the exact identity to allow a readback-only retry.
        if self.s.get("recovery_intent") is None:
            g.bump(
                self.p,
                self.s,
                self.s["state"],
                recovery_intent=intent,
                error={"code": "INTENT_UNRESOLVED", "message": "Awaiting independent SDK job readback"},
            )
        try:
            claimed = run.get(stage + "_job")
            if run.get("intent") is not None:
                result = self.native("recover")
                if result.get("recovered") is not True:
                    g.arm("INTENT_UNRESOLVED", "SDK did not confirm the intended job")
                claimed = result["job"]["job"]
            live = self.native("status")
            after = g.obj(record)
            if (
                not isinstance(claimed, str)
                or not claimed
                or claimed == intent["prior_job"]
                or after.get("run_id") != self.wid
                or live.get("run_id") != self.wid
                or after.get("intent") is not None
                or live.get("intent") is not None
                or after.get(stage + "_attempts") != attempt
                or after.get(stage + "_job") != claimed
            ):
                g.arm("INTENT_UNRESOLVED", "SDK and recorded submission identity disagree")
            check_recovery_jobs(self.s, live, after, stage)
        except (g.Fault, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            g.arm("INTENT_UNRESOLVED", str(exc)[:800])
        return scheduler.acknowledge_recovery(self.p, self.s, live, stage)

    def reconcile(self):
        # Reattach before applying changed resource/input checks or a deferred
        # control. An interrupted client must never cause a second submission.
        if not (self.run / "run.json").is_file() or self.s.get("compute") == "completed":
            return
        st = self.native("status")
        if st.get("intent"):
            try:
                self.native("recover")
            except Exception as exc:
                g.arm("INTENT_UNRESOLVED", str(exc))
            st = self.native("status")
        for stage in ("at", "osgb"):
            if (st.get(stage) or {}).get("state") in ("pending", "running"):
                self.trans("REATTACHING", native=st)
                st = self.monitor(stage)
        if (st.get("osgb") or {}).get("state") == "completed":
            if (
                not self.s.get("layout")
                or not self.s.get("at_quality")
                or self.s["layout"]["reconstruction_id"] != st["reconstruction_id"]
            ):
                g.arm("PROJECT_MISMATCH", "Export cannot be matched to the recorded reconstruction")
            self.trans(
                "PRODUCTION_DONE",
                compute="completed",
                native=st,
                output=self.a["output_dir"],
                quality_state="checking",
                finish_after_restore=None,
            )

    def execute(self):
        if self.s["state"] in scheduler.FINAL:
            return
        if self.s["id"] != self.wid or self.s["native_id"] != self.wid or self.s.get("scheduler") != 1:
            g.arm("PROJECT_MISMATCH", "Only this scheduler’s workflow may run")
        try:
            if not self.s.get("finish_after_restore"):
                self.reconcile()
            if not self.lease.is_file() and self.s.get("environment") in ("private", "restoring", "pending"):
                self.release()
                return
            if self.s.get("finish_after_restore"):
                if self.release():
                    terminal = self.s["finish_after_restore"]
                    self.trans(terminal, finish_after_restore=None)
                return
            if self.s["compute"] != "completed":
                schema(self.a)
                self.run_production()
                if self.s["state"] == "PREPARED":
                    return
            if not self.release():
                return
            self.audit()
            from delivery import deliver

            delivery = deliver(self.folder, self.s)
            self.trans("COMPLETED", delivery=delivery, error=None, eta_seconds=0)
        except Exception as exc:
            if isinstance(exc, Boundary):
                terminal = str(exc)
                error = None
            else:
                traceback.print_exc()
                code = getattr(exc, "code", "INTERNAL_ERROR")
                terminal = (
                    "PARTIAL"
                    if self.s["compute"] == "completed"
                    else (
                        "FAILED"
                        if code in ("JOB_FAILED", "INTERNAL_ERROR")
                        else "CANCELLED"
                        if code == "JOB_CANCELLED"
                        else "WAITING"
                        if code in ("RESOURCE_LOW", "QUEUE_CONFLICT", "NO_ISOLATED_ENGINE")
                        else "BLOCKED"
                    )
                )
                error = {"code": code, "message": str(exc)[:2000]}
            latest = {}
            if (self.run / "run.json").is_file() and self.s["compute"] != "completed":
                try:
                    latest["native"] = self.native("status")
                except Exception as refresh:
                    latest["refresh_error"] = str(refresh)[:400]
            # If a read/telemetry operation failed during a native job, keep
            # ownership. On the next attempt reconcile first, never resubmit.
            activity = latest.get("native", {})
            if any((activity.get(k) or {}).get("state") in ("pending", "running") for k in ("at", "osgb")):
                self.trans("REATTACHING", error=error, **latest)
                return
            if "refresh_error" in latest and scheduler.owns_environment(self.s):
                self.trans("REATTACHING", error=error, **latest)
                return
            if activity.get("intent"):
                terminal = "BLOCKED"
                error = {"code": "INTENT_UNRESOLVED", "message": str(exc)[:2000]}
            self.trans("STOPPING", finish_after_restore=terminal, error=error, **latest)
            if self.release():
                self.trans(terminal, finish_after_restore=None)


def worker(wid):
    p = g.state_path(wid)
    try:
        with g.lock(g.R / "production.lock"), g.lock(p.parent / "worker.lock"):
            if scheduler.request(wid)["status"] != "ACTIVE":
                g.arm("NOT_DISPATCHED", "Only the dispatcher may run workflows")
            if not scheduler.permitted(wid):
                g.arm("MODE_DENIED", "Local policy blocks this worker")
            Supervisor(wid).execute()
        return 0
    except g.Fault as exc:
        if exc.code == "LOCK_BUSY":
            return 75
        raise
