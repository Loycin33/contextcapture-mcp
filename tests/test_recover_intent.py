"""Offline operator recovery. Only temporary SQLite, checkpoints and locks are real."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

import geo_core as g
import cc_mcp as api
import scheduler
from production_spec import schema
from workflow import Supervisor


@pytest.fixture
def stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "PROFILE", "production")
    monkeypatch.setattr(api, "TABLE", {t["name"]: t for t in api.policy.expose(api.ALL_TOOLS, "production")})
    for name, path in {
        "P": tmp_path,
        "R": tmp_path / "runtime",
        "S": tmp_path / "runtime/workflows",
        "DATA": tmp_path / "data",
        "OUT": tmp_path / "outputs",
    }.items():
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(g, name, path)
        monkeypatch.setattr(api, name, path)
    monkeypatch.setattr(scheduler, "DB", g.R / "jobs.sqlite3")
    monkeypatch.setattr(scheduler, "wake", Mock(return_value=1))
    denied = Mock(side_effect=AssertionError("Unexpected Engine, dispatch or native SDK operation"))
    monkeypatch.setattr(scheduler, "launch", denied)
    for module in (g, api):
        monkeypatch.setattr(module, "native", denied)
        monkeypatch.setattr(module, "engine", denied)
    (g.DATA / "flight").mkdir()
    spec = schema(
        {
            "request_id": "interrupted-test",
            "image_dir": str(g.DATA / "flight"),
            "output_dir": str(g.OUT / "model"),
        }
    )
    spec["mode"] = "full"
    (g.R / "approvals").mkdir()
    g.persist(g.R / "approvals" / (scheduler.identifier(spec["request_id"]) + ".json"), spec)
    wid = scheduler.submit(spec)["id"]
    scheduler.wake.reset_mock()
    w = Supervisor(wid)
    w.run.mkdir(parents=True)
    journal = w.run / "run.json"
    with scheduler.transaction(write=True) as db:
        db.execute("UPDATE jobs SET status='BLOCKED' WHERE id=?", (wid,))

    def setup(stage="at", status="running", attempt=1):
        intent = {
            "stage": stage,
            "attempt": attempt,
            "prior_job": "prior" if attempt == 2 else "",
            "time": g.now(),
        }
        run = {"run_id": wid, "intent": intent, stage + "_attempts": attempt}
        if stage == "osgb":
            run.update(at_attempts=1, at_job="at-completed")
        g.persist(journal, run)
        native = {"run_id": wid, "intent": intent, "attempts": {"at": 1, "osgb": 0}, "reconstruction_id": "R"}
        native["attempts"][stage] = attempt
        if stage == "osgb":
            native["at"] = {"job": "at-completed", "state": "completed"}
        native[stage] = {"job": "", "state": "unknown"}
        w.trans(
            "BLOCKED",
            error={"code": "INTENT_UNRESOLVED"},
            native=deepcopy(native),
            layout={"reconstruction_id": "R"},
            at_quality={"gate_passed": True},
        )
        native[stage] = {"job": "observed", "state": status}
        native["intent"] = None
        operations = []

        def simulate(op, run_id):
            assert run_id == wid
            operations.append(op)
            if op == "recover":
                saved = g.obj(journal)
                assert saved.pop("intent") == intent
                saved[stage + "_job"] = "observed"
                g.persist(journal, saved)
                return {"recovered": True, "job": {"job": "observed", "state": status}}
            if op == "status":
                return deepcopy(native)
            pytest.fail("No submission, retry or other SDK call allowed")

        monkeypatch.setattr(g, "native", simulate)
        return w, native, operations

    yield setup
    assert not denied.called


def recover(w):
    return api.call("cc3_recover", {"id": w.wid})


def refuse(code, function, *args):
    with pytest.raises(g.Fault) as caught:
        function(*args)
    assert caught.value.code == code


@pytest.mark.parametrize("stage", ["at", "osgb"])
@pytest.mark.parametrize("status", ["pending", "running", "completed"])
def test_readback_then_explicit_resume(stopped, stage, status):
    w, native, operations = stopped(stage, status)
    result = recover(w)
    assert result == {
        "recovered": True,
        "submitted": False,
        "state": "WAITING",
        "stage": stage,
        "job": native[stage],
    }
    assert operations == ["recover", "status"]
    assert scheduler.request(w.wid)["status"] == "WAITING"
    state = g.obj(w.p)
    assert state["error"] is None and state[stage] == native[stage]
    assert state["native"]["intent"] is None and state["recovery_intent"] is None
    assert not recover(w)["recovered"] and not scheduler.wake.called
    if status != "completed":
        refuse("JOB_ACTIVE", scheduler.control, w.wid, "cancel")
    elif stage == "osgb":
        refuse("CONTROL_DENIED", scheduler.control, w.wid, "cancel")
    assert scheduler.control(w.wid, "resume")["queue"]["status"] == "QUEUED"
    scheduler.wake.assert_called_once()
    resumed = Supervisor(w.wid)
    final = deepcopy(native)
    final[stage]["state"] = "completed"
    resumed.monitor = Mock(return_value=final)
    resumed.reconcile()
    if status != "completed":
        resumed.monitor.assert_called_once_with(stage)
    if stage == "osgb":
        assert resumed.s["compute"] == "completed"
    assert operations == ["recover", "status", "status"]


@pytest.mark.parametrize("status,attempt", [("failed", 1), ("failed", 2), ("cancelled", 1)])
def test_observed_terminal_and_retry_budget(stopped, status, attempt):
    w, _, operations = stopped("at", status, attempt)
    assert recover(w)["state"] == status.upper()
    assert scheduler.request(w.wid)["status"] == status.upper()
    assert g.obj(w.p)["error"]["code"] == "JOB_" + status.upper()
    assert not scheduler.wake.called
    if status == "cancelled":
        assert not scheduler.control(w.wid, "resume")["changed"]
    elif attempt == 2:
        refuse("RETRY_DENIED", scheduler.control, w.wid, "retry", "at")
    else:
        refuse("MANUAL_TRIAGE", scheduler.control, w.wid, "resume")
        assert scheduler.control(w.wid, "retry", "at")["queue"]["retry"] == "at"
    assert operations == ["recover", "status"]


@pytest.mark.parametrize("mismatch", ["id", "job", "attempts", "unknown", "intent", "unavailable"])
def test_interrupted_confirmation_requires_fresh_readback(stopped, monkeypatch, mismatch):
    w, live, operations = stopped()
    good = deepcopy(live)
    if mismatch == "id":
        live["run_id"] = "f" * 32
    elif mismatch == "job":
        live["at"]["job"] = "foreign"
    elif mismatch == "attempts":
        live["attempts"]["at"] = 2
    elif mismatch == "unknown":
        live["at"]["state"] = "unknown"
    elif mismatch == "intent":
        live["intent"] = {"stage": "osgb"}
    native = g.native

    def fault(op, **args):
        result = native(op, **args)
        if mismatch == "unavailable" and op == "status":
            g.arm("SDK_PROCESS_FAILED", "interrupted")
        return result

    monkeypatch.setattr(g, "native", fault)
    refuse("INTENT_UNRESOLVED", recover, w)
    assert operations == ["recover", "status"]
    assert g.obj(w.p)["recovery_intent"]["stage"] == "at"
    assert "intent" not in g.obj(w.run / "run.json")
    assert scheduler.request(w.wid)["status"] == "BLOCKED"
    refuse("INTENT_UNRESOLVED", scheduler.control, w.wid, "cancel")
    refuse("RETRY_DENIED", scheduler.control, w.wid, "retry", "at")
    refuse("MANUAL_TRIAGE", scheduler.control, w.wid, "resume")
    live.update(good)
    monkeypatch.setattr(g, "native", native)
    assert recover(w)["state"] == "WAITING"
    assert operations == ["recover", "status", "status"]
    assert not scheduler.wake.called


def test_prior_manual_sdk_success_can_be_acknowledged(stopped):
    w, _, operations = stopped()
    # A previous client only updated run.json and left the workflow blocked.
    assert g.native("recover", run_id=w.wid)["recovered"]
    refuse("INTENT_UNRESOLVED", scheduler.control, w.wid, "cancel")
    assert recover(w)["recovered"]
    assert operations == ["recover", "status"]
    assert not scheduler.wake.called


@pytest.mark.parametrize("source", ["checkpoint", "journal", "changed_job", "missing_job", "reservation"])
def test_cannot_cancel_or_pause_unverified_work(stopped, source):
    w, _, operations = stopped()
    journal = w.run / "run.json"
    if source == "checkpoint":
        g.persist(journal, {"run_id": w.wid})
    else:
        w.trans("BLOCKED", error=None, native={})
        if source == "reservation":
            with scheduler.transaction(write=True) as db:
                db.execute("UPDATE jobs SET status='ENVIRONMENT_PENDING'")
        elif source != "journal":
            g.persist(journal, {"run_id": w.wid, "at_attempts": 1, "at_job": "new"})
            if source == "changed_job":
                w.trans("BLOCKED", at={"job": "old", "state": "failed"})
    for action in ("cancel", "pause"):
        code = "ENGINE_LEASE_EXISTS" if source == "reservation" else "INTENT_UNRESOLVED"
        refuse(code, api.call, "cc3_workflow_control", {"id": w.wid, "action": action})
    assert g.obj(w.p)["state"] == "BLOCKED"
    assert not operations and not scheduler.wake.called


def test_control_does_not_race_manual_lock(stopped):
    w, _, operations = stopped()
    with g.lock(w.folder / "worker.lock"):
        for action in ("pause", "resume", "cancel", "retry"):
            refuse("LOCK_BUSY", scheduler.control, w.wid, action)
    assert not operations and not scheduler.wake.called


def test_unknown_and_contradictory_identity_keep_block(stopped):
    w, _, operations = stopped()
    journal = w.run / "run.json"
    original = g.obj(journal)
    for patch in ({"at_attempts": 2}, {"run_id": "other"}, {"intent": {"stage": "osgb"}}):
        g.persist(journal, original | patch)
        refuse("INTENT_UNRESOLVED", recover, w)
    g.persist(journal, {"run_id": w.wid})
    w.trans("BLOCKED", native={})
    refuse("INTENT_UNRESOLVED", recover, w)
    assert scheduler.request(w.wid)["status"] == "BLOCKED"
    assert not operations and not scheduler.wake.called


@pytest.mark.parametrize("key", ["at", "osgb"])
@pytest.mark.parametrize("change", [{"state": "unknown"}, {"job": "foreign"}, {"state": "failed"}, None])
def test_raw_native_disagreement_is_never_hidden_by_cache(stopped, key, change):
    w, live, calls = stopped("osgb", "running")
    live["raw_" + key] = (live[key] | change) if change else None
    refuse("INTENT_UNRESOLVED", recover, w)
    assert scheduler.request(w.wid)["status"] == "BLOCKED"
    assert g.obj(w.p)["error"]["code"] == "INTENT_UNRESOLVED"
    live["raw_" + key] = deepcopy(live[key])
    assert recover(w)["state"] == "WAITING"
    assert calls == ["recover", "status", "status"]
    assert not scheduler.wake.called


@pytest.mark.parametrize("mutation", ["at_job", "at_not_done", "missing_at", "layout", "unexpected_export"])
def test_reject_inconsistent_native_stage_sequence(stopped, mutation):
    w, live, _ = stopped("at" if mutation == "unexpected_export" else "osgb")
    if mutation == "at_job":
        live["at"]["job"] = "foreign"
    elif mutation == "at_not_done":
        live["at"]["state"] = "running"
    elif mutation == "missing_at":
        live.pop("at")
    elif mutation == "layout":
        live["reconstruction_id"] = "foreign"
    else:
        live["osgb"] = {"state": "running", "job": "foreign"}
    refuse("INTENT_UNRESOLVED", recover, w)
    assert scheduler.request(w.wid)["status"] == "BLOCKED"
    assert not scheduler.wake.called


@pytest.mark.parametrize("crash", ["before_checkpoint", "after_checkpoint", "manual_retry"])
def test_split_file_database_commit_never_dispatches(stopped, monkeypatch, crash):
    w, _, calls = stopped("osgb", "completed")
    original = g.bump

    def interrupt(path, state, next_state, **kwargs):
        if next_state != "WAITING":
            return original(path, state, next_state, **kwargs)
        if crash != "before_checkpoint":
            original(path, state, next_state, **kwargs)
        raise SystemExit("simulated process loss")

    with monkeypatch.context() as temporary:
        temporary.setattr(g, "bump", interrupt)
        with pytest.raises(SystemExit):
            recover(w)
    assert scheduler.request(w.wid)["status"] == "BLOCKED"
    assert scheduler.request(w.wid)["diagnostic"].startswith("recovery:osgb:")
    if crash == "manual_retry":
        assert recover(w)["state"] == "WAITING"
    else:
        assert not scheduler.repair_registry()
        if crash == "before_checkpoint":
            assert scheduler.request(w.wid)["status"] == "BLOCKED"
            refuse("INTENT_UNRESOLVED", scheduler.control, w.wid, "cancel")
            assert recover(w)["state"] == "WAITING"
    assert not scheduler.repair_registry()
    row = scheduler.request(w.wid)
    assert row["status"] == g.obj(w.p)["state"] == "WAITING"
    assert row["diagnostic"] is None and row["claim_sequence"] == g.obj(w.p)["event_sequence"]
    with scheduler.transaction() as db:
        assert db.execute("SELECT count(*) FROM notices WHERE state='WAITING'").fetchone()[0] == 1
    assert calls == ["recover", "status"] + (["status"] if crash == "before_checkpoint" else [])
    assert not scheduler.wake.called
