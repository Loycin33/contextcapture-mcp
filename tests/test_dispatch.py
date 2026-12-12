"""No Bentley imports, submissions or Engine calls. State, SQLite and file locks are real."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

import geo_core as g
import cc_mcp as api
import scheduler as queue
from production_spec import schema
from workflow import Supervisor, check_resources, unchanged


@pytest.fixture
def job(tmp_path, monkeypatch):
    data = tmp_path / "data"
    output = tmp_path / "outputs"
    run = tmp_path / "runtime"
    for p in (data / "flight", output, run / "runs", run / "workflows", run / "approvals"):
        p.mkdir(parents=True)
    for key, value in {"R": run, "DATA": data, "OUT": output, "S": run / "workflows"}.items():
        monkeypatch.setattr(g, key, value)
    monkeypatch.setattr(queue, "DB", run / "jobs.sqlite3")
    monkeypatch.setattr(queue, "wake", Mock(return_value=100))
    monkeypatch.setattr(g, "engine", Mock(side_effect=AssertionError("No Engine allowed")))
    monkeypatch.setattr(g, "native", Mock(side_effect=AssertionError("No SDK allowed")))
    return schema(
        dict(request_id="test-flight", image_dir=str(data / "flight"), output_dir=str(output / "new"))
    )


def activate(wid):
    with queue.transaction(write=True) as db:
        db.execute("UPDATE jobs SET status='ACTIVE' WHERE id=?", (wid,))


def test_concurrent_submission_and_ownership(job):
    with ThreadPoolExecutor(8) as pool:
        values = list(pool.map(queue.submit, [job] * 16))
    assert len({v["id"] for v in values}) == 1
    assert sum(not v["duplicate"] for v in values) == 1
    assert len(list(g.S.iterdir())) == 1
    with pytest.raises(g.Fault) as exc:
        queue.submit({**job, "tile_size": 100})
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"
    with pytest.raises(g.Fault) as exc:
        queue.submit({**job, "request_id": "test-other", "output_dir": job["output_dir"] + "/nested"})
    assert exc.value.code == "OUTPUT_RESERVED"


def test_control_and_priority(job):
    wid = queue.submit(job)["id"]
    second = queue.submit(
        {**job, "request_id": "second", "output_dir": str(g.OUT / "second"), "priority": 88}
    )["id"]
    with queue.transaction() as db:
        assert queue.pick(db)["id"] == second
    queue.control(wid, "priority", 99)
    with queue.transaction() as db:
        assert queue.pick(db)["id"] == wid
    queue.control(wid, "pause")
    with queue.transaction() as db:
        assert queue.pick(db)["id"] == second
    assert queue.control(wid, "resume")["queue"]["status"] == "QUEUED"
    assert queue.control(wid, "cancel")["queue"]["status"] == "CANCELLED"
    assert queue.control(wid, "resume")["changed"] is False
    assert queue.request(wid)["status"] == "CANCELLED"
    activate(second)
    assert queue.control(second, "pause")["queue"]["control"] == "pause"
    assert queue.request(second)["status"] == "ACTIVE"
    assert queue.control(second, "cancel")["queue"]["control"] == "cancel"
    assert queue.control(second, "pause")["requested"] == "cancel"


def test_orphaned_submission_recovered_once(job):
    wid = queue.submit(job)["id"]
    with queue.transaction(write=True) as db:
        db.execute("DELETE FROM jobs WHERE id=?", (wid,))
    assert queue.repair_registry()
    assert queue.repair_registry()
    with queue.transaction() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    activate(wid)
    queue.finish(wid, 1)
    assert queue.request(wid)["status"] == "ACTIVE"
    with queue.transaction() as db:
        assert queue.pick(db)["id"] == wid
    for _ in range(3):
        queue.finish(wid, 1)
    assert queue.request(wid)["status"] == "BLOCKED"


def test_recovery_requires_independent_heartbeat(job):
    wid = queue.submit(job)["id"]
    activate(wid)
    w = Supervisor(wid)
    w.run.mkdir()
    g.persist(w.lease, dict(state="restored"))
    w.trans("ENVIRONMENT_PENDING", environment="pending")
    for _ in range(4):
        queue.finish(wid, 1)
    assert queue.request(wid)["status"] == "ENVIRONMENT_PENDING"
    with pytest.raises(g.Fault):
        queue.control(wid, "cancel")


def test_monitor_before_control_on_reconnect(job, monkeypatch):
    wid = queue.submit(job)["id"]
    activate(wid)
    w = Supervisor(wid)
    w.run.mkdir()
    g.persist(w.run / "run.json", {})
    queue.control(wid, "pause")
    w.native = Mock(return_value={"at": {"state": "running", "job": "owned"}})
    w.monitor = Mock(return_value={"at": {"state": "completed", "job": "owned"}})
    w.reconcile()
    assert w.monitor.call_args.args == ("at",)
    assert not g.engine.called


def test_resume_export_does_not_skip_qa(job, monkeypatch):
    wid = queue.submit(job)["id"]
    activate(wid)
    w = Supervisor(wid)
    w.trans("PRODUCTION_DONE", compute="completed", quality_state="checking")

    def audit():
        w.trans("QUALITY_DONE", quality_state="passed", artifact_check={"gate_passed": True})

    w.audit = Mock(side_effect=audit)
    import delivery

    monkeypatch.setattr(delivery, "deliver", lambda *_: {"report": "local"})
    w.execute()
    assert w.s["state"] == "COMPLETED"
    assert w.audit.call_count == 1
    assert not g.native.called and not g.engine.called


def test_missing_output_cannot_pass(job):
    wid = queue.submit(job)["id"]
    activate(wid)
    w = Supervisor(wid)
    w.trans("PRODUCTION_DONE", compute="completed", quality_state="checking")
    w.execute()
    assert w.s["state"] == "PARTIAL"
    assert w.s["error"]["code"] == "OUTPUT_MISSING"
    assert not g.native.called


def test_intent_ambiguity_blocks_without_submission(job):
    w = Supervisor(queue.submit(job)["id"])
    w.run.mkdir()
    g.persist(w.run / "run.json", {})
    st = {"intent": {"stage": "at"}}
    w.native = Mock(side_effect=[st, g.Fault("SDK_REJECTED", "unknown"), st])
    w.execute()
    assert w.s["error"]["code"] == "INTENT_UNRESOLVED"
    assert [c.args[0] for c in w.native.call_args_list] == ["status", "recover", "status"]
    assert not g.engine.called


def test_resource_and_hash_gate(job, tmp_path):
    with pytest.raises(g.Fault) as err:
        check_resources({"disk_free_bytes": 8 * 1024**3 - 1, "ram_available_bytes": 8 * 1024**3})
    assert err.value.code == "RESOURCE_LOW"
    detail = tmp_path / "detail.json"
    f = tmp_path / "one.jpg"
    f.write_bytes(b"a")
    import hashlib

    g.persist(detail, {"photos": [dict(file=f.name, bytes=1, sha256=hashlib.sha256(b"a").hexdigest())]})
    assert unchanged([f], detail)
    f.write_bytes(b"b")
    assert not unchanged([f], detail)


@pytest.mark.parametrize(
    "changes",
    [
        {"tile_size": True},
        {"max_rms_px": float("nan")},
        {"priority": 101},
        {"srs": "EPSG:4326", "use_gps": True},
        {"srs": "EPSG:32617"},
        {"roi": [5, 2, 0, 2, 0, 2]},
        {"driver_options": {"SRS": "local"}},
        {"tiling": "single", "min_tiles": 3},
        {"reconstruction_settings": {"unknown": False}},
        {"output_dir": "C:\\outside"},
        {"tiles": ["a", "a"]},
        {"output_dir": "relative"},
    ],
)
def test_invalid_parameters(job, changes):
    with pytest.raises(g.Fault):
        schema({**job, **changes})


def test_exact_local_approval(job):
    approved = {**job, "mode": "full", "engine_policy": "approved_idle_handoff"}
    wid = queue.identifier(job["request_id"])
    g.persist(g.R / "approvals" / (wid + ".json"), approved)
    with pytest.raises(g.Fault):
        queue.authorize({**approved, "min_tiles": 2})
    assert queue.submit(approved)["id"] == wid


def test_usage_receipt_deduplication(job):
    args = dict(receipt="test-usage", input_tokens=101, output_tokens=42)
    assert api.call("cc3_record_usage", args) == {"duplicate": False}
    assert api.call("cc3_record_usage", args) == {"duplicate": True}
    with pytest.raises(g.Fault):
        api.call("cc3_record_usage", {**args, "output_tokens": 0})
    assert api.call("cc3_usage", {})["by_source"][0]["input_tokens"] == 101


def test_environment_owner_takes_precedence(job):
    wid = queue.submit(job)["id"]
    other = queue.submit({**job, "priority": 100, "request_id": "other", "output_dir": str(g.OUT / "other")})[
        "id"
    ]
    w = Supervisor(wid)
    w.trans("ENVIRONMENT_PENDING", environment="pending")
    with queue.transaction(write=True) as db:
        db.execute("UPDATE jobs SET status='ENVIRONMENT_PENDING' WHERE id=?", (wid,))
    result = queue.control(wid, "resume")
    assert result["queue"]["status"] == "ACTIVE"
    with queue.transaction() as db:
        assert queue.pick(db)["id"] == wid
        assert queue.member(db, other)["status"] == "QUEUED"
    assert not w.release()
    assert w.s["engine_restore_error"]["code"] == "MISSING_LEASE"
    assert not g.engine.called


def test_failed_claim_without_acknowledgement(job, monkeypatch):
    wid = queue.submit(job)["id"]
    w = Supervisor(wid)
    w.trans("PAUSED")
    launch = Mock(side_effect=AssertionError("Should only acknowledge the paused checkpoint"))
    monkeypatch.setattr(queue, "launch", launch)
    queue._dispatch()
    assert queue.request(wid)["status"] == "PAUSED"
    assert not launch.called
    queue.control(wid, "resume")
    assert queue.request(wid)["claim_sequence"] == w.s["event_sequence"]


def test_registry_migration_preserves_rows(job):
    import sqlite3

    wid = queue.submit(job)["id"]
    db = sqlite3.connect(queue.DB)
    try:
        with db:
            db.execute("ALTER TABLE jobs DROP COLUMN claim_sequence")
            db.execute("PRAGMA user_version=1")
        with queue.transaction() as migrated:
            assert migrated.execute("PRAGMA user_version").fetchone()[0] == 2
            assert queue.member(migrated, wid)["claim_sequence"] is None
        with db:
            db.execute("PRAGMA user_version=3")
        with pytest.raises(g.Fault, match="Unsupported jobs"):
            queue.request(wid)
    finally:
        db.close()


def test_corrupt_lease_holds_machine(job):
    wid = queue.submit(job)["id"]
    w = Supervisor(wid)
    w.run.mkdir()
    w.lease.write_bytes(b"{")
    assert queue.owns_environment(w.s)
    w.trans("BLOCKED")
    for _ in range(4):
        queue.finish(wid, 1)
    assert queue.request(wid)["status"] == "ENVIRONMENT_PENDING"
    assert not g.engine.called
