"""SQLite scheduling and deferred controls, independent of the Bentley queue.

Only this module writes dispatch rows. The stage journal remains authoritative
for native identities. A process lock survives an unresponsive client and is
released by Windows if its owner dies.
"""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import subprocess
import sys
import time
import traceback
from pathlib import Path

import geo_core as g

FINAL = {"COMPLETED", "PREPARED", "CANCELLED"}
STOPPED = FINAL | {"PARTIAL", "FAILED", "BLOCKED", "WAITING", "PAUSED"}
RETRYABLE = {
    "RESOURCE_LOW",
    "QUEUE_CONFLICT",
    "PROCESS_UNAVAILABLE",
    "SDK_PROCESS_FAILED",
    "ENGINE_PROCESS_FAILED",
    "ENGINE_RESTORE_HEARTBEAT_UNVERIFIED",
}
DB = g.R / "jobs.sqlite3"


@contextlib.contextmanager
def transaction(*, write=False):
    db = sqlite3.connect(DB, timeout=12, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA busy_timeout=12000")
        if db.execute("PRAGMA user_version").fetchone()[0] == 0:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                db.execute("""CREATE TABLE jobs(
                    id TEXT PRIMARY KEY, created TEXT NOT NULL, priority INTEGER NOT NULL,
                    status TEXT NOT NULL, control TEXT, retry TEXT,
                    wake REAL NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
                    updated TEXT NOT NULL, diagnostic TEXT)""")
                db.execute("CREATE INDEX dispatch ON jobs(status,priority DESC,created)")
                db.execute("""CREATE TABLE notices(
                    seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at TEXT NOT NULL,
                    state TEXT NOT NULL, message TEXT NOT NULL)""")
                db.execute("""CREATE TABLE usage(
                    seq INTEGER PRIMARY KEY, at TEXT NOT NULL, source TEXT NOT NULL,
                    tool TEXT NOT NULL, ok INTEGER NOT NULL, milliseconds INTEGER NOT NULL,
                    input_tokens INTEGER, output_tokens INTEGER, receipt TEXT UNIQUE)""")
                db.execute("PRAGMA user_version=1")
            db.commit()
        if db.execute("PRAGMA user_version").fetchone()[0] == 1:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                db.execute("ALTER TABLE jobs ADD COLUMN claim_sequence INTEGER")
                db.execute("PRAGMA user_version=2")
            db.commit()
        if db.execute("PRAGMA user_version").fetchone()[0] != 2:
            g.arm("DB_VERSION", "Unsupported jobs database. Use its matching application.")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def member(db, wid):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (wid,)).fetchone()
    if row is None:
        g.arm("NOT_SCHEDULED", "Workflow not registered with this scheduler")
    return dict(row)


def register(db, state):
    db.execute(
        """INSERT OR IGNORE INTO jobs(id,created,priority,status,updated,claim_sequence)
                  VALUES (?,?,?,?,?,?)""",
        (
            state["id"],
            state["created_at"],
            state["spec"]["priority"],
            "QUEUED",
            g.now(),
            state.get("event_sequence", 0),
        ),
    )


def notify(db, wid, state, message=""):
    db.execute(
        "INSERT INTO notices(id,at,state,message) VALUES(?,?,?,?)", (wid, g.now(), state, str(message)[:800])
    )


def launch(args, log):
    if log.name == "dispatcher.log" and log.exists() and log.stat().st_size >= 5 * 1024**2:
        try:
            log.replace(log.with_suffix(".log.1"))
        except OSError:
            pass  # Existing dispatcher may still own the file.
    with log.open("ab") as out:
        return subprocess.Popen(
            [sys.executable, "-I", "-B", "-X", "utf8", str(g.P / "cc_mcp.py"), *args],
            cwd=g.P,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )


def wake():
    # Starting while another dispatcher is exiting is safe. The empty-queue
    # decision and releasing dispatcher.lock are both protected by wake.lock.
    for _ in range(100):
        try:
            with g.lock(g.R / "wake.lock"):
                try:
                    with g.lock(g.R / "dispatcher.lock"):
                        pass
                except g.Fault as exc:
                    if exc.code == "LOCK_BUSY":
                        return None
                    raise
                return launch(["dispatch"], g.R / "dispatcher.log").pid
        except g.Fault as exc:
            if exc.code != "LOCK_BUSY":
                raise
            time.sleep(0.05)
    g.arm("SCHEDULER_BUSY", "Request persisted. Reconnect to wake the scheduler.")


def authorize(spec):
    if spec["mode"] != "full":
        return
    key = identifier(spec["request_id"])
    files = (g.R / "approvals" / (key + ".json"),)
    for f in files:
        if f.is_file() and g.obj(f) == spec:
            return
    g.arm("HANDOFF_NOT_AUTHORIZED" if spec["engine_policy"] == "approved_idle_handoff" else "COMPUTE_NOT_AUTHORIZED", "An exact local approval for this request is required")


def identifier(request):
    return hashlib.sha256(request.encode()).hexdigest()[:32]


def submit(spec):
    authorize(spec)
    wid = identifier(spec["request_id"])
    p = g.S / wid / "state.json"
    output = Path(spec["output_dir"])
    with transaction(write=True) as db:
        duplicate = p.exists()
        if duplicate:
            s = g.obj(g.state_path(wid))
            if s["spec"] != spec:
                g.arm("IDEMPOTENCY_CONFLICT", "The request ID already identifies a different specification")
            if s.get("scheduler") != 1:
                return {"id": wid, "state": s["state"], "duplicate": True}
        else:
            if output.exists():
                g.arm("OUTPUT_EXISTS", "Output already exists")
            for existing in g.S.glob("*/state.json"):
                old = Path(g.obj(existing)["spec"]["output_dir"])
                if output.is_relative_to(old) or old.is_relative_to(output):
                    g.arm("OUTPUT_RESERVED", "An existing workflow owns this path or an overlapping tree")
            s = dict(
                api="cc_mcp.contextcapture/1",
                scheduler=1,
                id=wid,
                native_id=wid,
                version=g.VERSION,
                spec=spec,
                state="QUEUED",
                compute="pending",
                quality_state="pending",
                environment="unchanged",
                created_at=g.now(),
                updated_at=g.now(),
            )
            p.parent.mkdir(exist_ok=True)
            if p.parent.resolve() != p.parent:
                g.arm("PATH_INVALID", "Redirected workflow directory")
            g.persist(p, s)
        register(db, s)
        row = member(db, wid)
    result = {"id": wid, "duplicate": duplicate, "state": s["state"]}
    if row["status"] in ("QUEUED", "ACTIVE"):
        result["dispatcher_pid"] = wake()
    return result


def owns_environment(s):
    if s.get("environment") in {"private", "restoring", "pending"} or s["state"] == "ENVIRONMENT_PENDING":
        return True
    p = g.R / "runs" / s["id"] / "engine_lease.json"
    try:
        return p.is_file() and g.obj(p)["state"] != "restored"
    except (OSError, KeyError, ValueError, TypeError):
        return True


def check_stop(state, operation):
    """Never turn uncertain SDK ownership into a terminal cancellation."""
    if owns_environment(state):
        g.arm("ENGINE_LEASE_EXISTS", "Recover the active lease before stopping supervision")
    if (
        (state.get("error") or {}).get("code") == "INTENT_UNRESOLVED"
        or state.get("recovery_intent")
        or (state.get("native") or {}).get("intent")
    ):
        g.arm("INTENT_UNRESOLVED", "Confirm the native submission before changing supervision")
    journal = g.R / "runs" / state["id"] / "run.json"
    if journal.exists():
        if journal.resolve() != journal:
            g.arm("PATH_INVALID", "Redirected submission journal")
        run = g.obj(journal)
        if run.get("run_id") != state["id"] or run.get("intent") is not None:
            g.arm("INTENT_UNRESOLVED", "Check the submission journal before stopping supervision")
    else:
        run = {}
    for key in ("at", "osgb"):
        job = state.get(key) or {}
        if job.get("state") in ("pending", "running"):
            g.arm("JOB_ACTIVE", "Reconnect supervision before requesting a stop")
        recorded = run.get(key + "_attempts") or run.get(key + "_job") or job.get("job")
        if recorded and (
            not job.get("job")
            or job["job"] != run.get(key + "_job")
            or job.get("state") not in ("completed", "failed", "cancelled")
        ):
            g.arm("INTENT_UNRESOLVED", "Reconcile the recorded job before stopping supervision")
    if operation == "cancel" and (
        state.get("compute") == "completed" or (state.get("osgb") or {}).get("state") == "completed"
    ):
        g.arm("CONTROL_DENIED", "The native result already exists. Retain its quality status.")


RECOVERY_STATES = {"BLOCKED", "WAITING", "PAUSED", "FAILED"}


def replay_recovery(db, row, state):
    """Replay a verified stop acknowledgement lost between file and SQLite commit."""
    marker = row["diagnostic"] or ""
    if not marker.startswith("recovery:") or row["status"] not in RECOVERY_STATES:
        return None
    _, stage, sequence = marker.split(":")
    if (
        stage not in ("at", "osgb")
        or state["id"] != row["id"]
        or str(state["event_sequence"]) != sequence
        or state.get("recovery_intent") is not None
        or (state.get("native") or {}).get("intent") is not None
    ):
        # The checkpoint was never committed. Leave the original block for readback.
        return None
    job = state[stage]
    outcome = {"failed": "FAILED", "cancelled": "CANCELLED"}.get(job["state"], "WAITING")
    if state["state"] != outcome or not job.get("job") or state["native"][stage] != job:
        return None
    db.execute(
        """UPDATE jobs SET status=?,control=NULL,retry=NULL,failures=0,wake=0,
               diagnostic=NULL,updated=?,claim_sequence=? WHERE id=?""",
        (outcome, g.now(), state["event_sequence"], row["id"]),
    )
    notify(db, row["id"], outcome, "Reconciled " + stage + " job " + job["job"])
    return {"recovered": True, "job": job, "stage": stage, "state": outcome, "submitted": False}


def acknowledge_recovery(path, state, native, stage):
    """Called under the manual production and worker locks. Never wake or submit."""
    wid = state["id"]
    job = native[stage]
    outcome = {"failed": "FAILED", "cancelled": "CANCELLED"}.get(job["state"], "WAITING")
    error = None if outcome == "WAITING" else {"code": "JOB_" + outcome, "message": str(job)[:1600]}
    with transaction(write=True) as db:
        if member(db, wid)["status"] not in RECOVERY_STATES:
            g.arm("LOCK_BUSY", "Workflow supervision changed during reconciliation")
        # Commit the expected sequence first. No task becomes runnable at this step.
        marker = f"recovery:{stage}:{state['event_sequence'] + 1}"
        db.execute("UPDATE jobs SET diagnostic=? WHERE id=?", (marker, wid))
    with transaction(write=True) as db:
        g.bump(path, state, outcome, native=native, recovery_intent=None, error=error, control_requested=None)
        result = replay_recovery(db, member(db, wid), state)
        if not result:
            g.arm("INTENT_UNRESOLVED", "Recovery checkpoint differs from the expected acknowledgement")
        return result


def control(wid, operation, value=None):
    p = g.state_path(wid)
    with contextlib.ExitStack() as guards, transaction(write=True) as db:
        row = member(db, wid)
        s = g.obj(p)
        mode = row["status"]
        if mode != "ACTIVE":
            # Manual recovery and Engine reservation use this same non-blocking lock.
            guards.enter_context(g.lock(p.parent / "worker.lock"))
            if replay_recovery(db, row, s):
                row = member(db, wid)
                mode = row["status"]
        if operation == "priority":
            if type(value) is not int or not 0 <= value <= 100:
                g.arm("BAD_PARAMS", "Priority must be an integer in [0,100]")
            if mode not in ("QUEUED", "PAUSED", "WAITING"):
                g.arm("CONTROL_DENIED", "Queue priority applies only before dispatch")
            db.execute("UPDATE jobs SET priority=?, updated=? WHERE id=?", (value, g.now(), wid))
        elif s["state"] in FINAL or mode in FINAL:
            return {"id": wid, "state": s["state"], "changed": False}
        elif operation in ("pause", "cancel"):
            if row["control"] == "cancel":
                return {"id": wid, "state": s["state"], "changed": False, "requested": "cancel"}
            if mode == "ACTIVE":
                db.execute("UPDATE jobs SET control=?,updated=? WHERE id=?", (operation, g.now(), wid))
            else:
                if mode == "ENVIRONMENT_PENDING":
                    g.arm("ENGINE_LEASE_EXISTS", "Recover the active lease before stopping supervision")
                check_stop(s, operation)
                mode = "PAUSED" if operation == "pause" else "CANCELLED"
                if mode != s["state"]:
                    g.bump(p, s, mode)
                    notify(db, wid, mode)
                db.execute(
                    "UPDATE jobs SET status=?, control=NULL, updated=? WHERE id=?", (mode, g.now(), wid)
                )
        elif operation in ("resume", "retry"):
            if mode == "ACTIVE":
                if operation == "retry":
                    g.arm("LOCK_BUSY", "Active supervision cannot be retried")
                wake()
                return {"id": wid, "state": s["state"], "changed": False, "requested": row["control"]}
            error = (s.get("error") or {}).get("code")
            if operation == "retry":
                if error == "INTENT_UNRESOLVED" or s.get("recovery_intent"):
                    g.arm("RETRY_DENIED", "Reconcile the original submission before requesting a retry")
                if value not in ("at", "osgb") or (s.get(value) or {}).get("state") != "failed":
                    g.arm("RETRY_DENIED", "A failed native stage must be observed")
                run = g.obj(g.R / "runs" / wid / "run.json")
                if run.get(value + "_attempts") != 1 or run.get("intent"):
                    g.arm("RETRY_DENIED", "Unresolved submission or retry budget exhausted")
            elif (
                error
                in {
                    "JOB_FAILED",
                    "JOB_CANCELLED",
                    "QUALITY_GATE",
                    "TILING_GATE",
                    "INPUT_CHANGED",
                    "INTENT_UNRESOLVED",
                }
                and s["state"] != "ENVIRONMENT_PENDING"
            ):
                g.arm("MANUAL_TRIAGE", "Inspect failed stage before a bounded retry or a new request")
            next_state = "ACTIVE" if owns_environment(s) or mode == "ENVIRONMENT_PENDING" else "QUEUED"
            if (
                next_state == "ACTIVE"
                and db.execute(
                    "SELECT 1 FROM jobs WHERE status IN ('ACTIVE','ENVIRONMENT_PENDING') AND id<>?", (wid,)
                ).fetchone()
            ):
                g.arm("ENGINE_LEASE_EXISTS", "Another supervisor owns this workstation")
            db.execute(
                """UPDATE jobs SET status=?, claim_sequence=?, control=NULL, retry=coalesce(?,retry),
                       wake=0, failures=0, updated=?, diagnostic=NULL WHERE id=?""",
                (
                    next_state,
                    s.get("event_sequence", 0),
                    value if operation == "retry" else None,
                    g.now(),
                    wid,
                ),
            )
            # Retain the checkpoint in state.json until a worker owns its lock.
        else:
            g.arm("BAD_PARAMS", "Unknown control")
        result = member(db, wid)
    if result["status"] in ("QUEUED", "ACTIVE"):
        wake()
    return {
        "id": wid,
        "state": s["state"],
        "queue": result,
        "changed": row != result,
        "granularity": "Stage boundary. Running native jobs finish before release.",
    }


def request(wid):
    with transaction() as db:
        return member(db, wid)


def repair_registry():
    # Recover the narrow interval between persisting the spec and committing SQL.
    with transaction(write=True) as db:
        for row in db.execute("SELECT * FROM jobs WHERE diagnostic LIKE 'recovery:%'").fetchall():
            replay_recovery(db, row, g.obj(g.state_path(row["id"])))
        known = {r[0] for r in db.execute("SELECT id FROM jobs")}
        for p in g.S.glob("*/state.json"):
            if p.parent.name in known:
                continue
            s = g.obj(g.state_path(p.parent.name))
            if s.get("scheduler") == 1 and s["id"] == p.parent.name and s["state"] == "QUEUED":
                register(db, s)
        return bool(db.execute("SELECT 1 FROM jobs WHERE status IN ('QUEUED','ACTIVE') LIMIT 1").fetchone())


def pick(db):
    # Interrupted supervision owns the machine first, regardless of priority.
    current = db.execute("SELECT * FROM jobs WHERE status='ACTIVE' ORDER BY updated LIMIT 1").fetchone()
    if current:
        return dict(current)
    return db.execute(
        """SELECT * FROM jobs WHERE status='QUEUED'
                       ORDER BY (wake<=?) DESC, priority DESC, created LIMIT 1""",
        (time.time(),),
    ).fetchone()


def finish(wid, returncode):
    p = g.state_path(wid)
    with transaction(write=True) as db:
        row = member(db, wid)
        s = g.obj(p)
        state = s["state"]
        owned = owns_environment(s)
        interrupted = state not in STOPPED
        error = (s.get("error") or {}).get("code", "")
        failures = row["failures"]
        diagnostic = ""
        wake_at = 0
        if owned or interrupted or error in RETRYABLE and state in {"WAITING", "BLOCKED"}:
            failures += 1
            diagnostic = f"exit={returncode}, last checkpoint={state}, error={error}"
            if failures <= 3 or (owned and state == "REATTACHING" and failures <= 6):
                state = "ACTIVE" if owned or interrupted else "QUEUED"
                wake_at = time.time() + min(120, 5 * 2 ** min(6, failures))
            elif owned:
                # Never lend the machine to the next request with a lease in doubt.
                state = "ENVIRONMENT_PENDING"
                g.bump(p, s, state, environment="pending", scheduler_diagnostic=diagnostic)
            elif interrupted:
                state = "BLOCKED"
                g.bump(p, s, state, error={"code": "SUPERVISOR_INTERRUPTED", "message": diagnostic})
        if state not in ("QUEUED", "ACTIVE"):
            notify(db, wid, state, s.get("error") or diagnostic)
        db.execute(
            """UPDATE jobs SET status=?, failures=?, wake=?, updated=?, diagnostic=?, claim_sequence=?,
                   control=CASE WHEN ? IN ('ACTIVE','QUEUED') THEN control ELSE NULL END,
                   retry=CASE WHEN ? IN ('ACTIVE','QUEUED') THEN retry ELSE NULL END
                   WHERE id=?""",
            (state, failures, wake_at, g.now(), diagnostic, s.get("event_sequence", 0), state, state, wid),
        )
    if state not in ("QUEUED", "ACTIVE"):
        try:
            if state in ("COMPLETED", "FAILED", "BLOCKED", "PARTIAL", "PREPARED"):
                g.persist(p.parent / "notification.json", dict(id=wid, state=state, at=g.now(), error=error))
            from delivery import archive_logs

            archive_logs(p.parent, wid)
        except Exception as exc:
            with transaction(write=True) as db:
                notify(db, wid, "LOG_ARCHIVE_FAILED", exc)


def permitted(wid):
    import policy
    profile = policy.load()["profile"]
    spec = g.obj(g.state_path(wid))["spec"]
    return profile == "production" or (profile == "prepare" and spec["mode"] == "prepare")


def _dispatch():
    while True:
        with transaction(write=True) as db:
            job = pick(db)
            if not job:
                return
            wid = job["id"]
            if not permitted(wid):
                return
            delay = job["wake"] - time.time()
            if delay <= 0:
                if db.execute(
                    "SELECT id FROM jobs WHERE status='ENVIRONMENT_PENDING' AND id<>?", (wid,)
                ).fetchone():
                    return
                # Retain the sequence recorded on enqueue, explicit resume, or
                # bounded retry. A later STOPPED checkpoint means that only the
                # SQLite acknowledgement was lost, even on a crashed pause.
                db.execute("UPDATE jobs SET status='ACTIVE',updated=? WHERE id=?", (g.now(), wid))
        if delay > 0:
            time.sleep(min(delay, 2))
            continue
        p = g.state_path(wid)
        try:
            with g.lock(p.parent / "worker.lock"):
                state = g.obj(p)
                claimed = job["claim_sequence"]
                if state["state"] in STOPPED and (
                    claimed is None or state.get("event_sequence", 0) > claimed
                ):
                    finish(wid, 0)
                    continue
        except g.Fault as exc:
            if exc.code != "LOCK_BUSY":
                raise
            time.sleep(2)
            continue
        try:
            child = launch(["worker", wid], p.parent / f"worker-{time.time_ns()}.log")
            rc = child.wait()
        except OSError:
            traceback.print_exc()
            rc = -1
        if rc == 75:  # An orphaned worker still owns the production lock.
            time.sleep(2)
            continue
        finish(wid, rc)


def dispatch():
    try:
        with g.lock(g.R / "dispatcher.lock"):
            _dispatch()
    except g.Fault as exc:
        if exc.code != "LOCK_BUSY":
            raise
        return
    # An enqueue between the last SELECT and releasing the dispatcher lock
    # observes a running dispatcher. Recheck here to close that race.
    with transaction() as db:
        again = (
            (next_job := pick(db)) and permitted(next_job["id"]) and not db.execute("SELECT 1 FROM jobs WHERE status='ENVIRONMENT_PENDING'").fetchone()
        )
    if again:
        wake()
