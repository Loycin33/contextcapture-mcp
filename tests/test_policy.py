import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import cc_mcp as api
import diagnostics
import geo_core as g
import policy
import scheduler
import support
from production_spec import schema


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "FILE", tmp_path / "policy.json")
    for name, rel in dict(DATA="data", OUT="outputs", R="runtime", S="runtime/workflows").items():
        path = tmp_path / rel
        path.mkdir(parents=True)
        monkeypatch.setattr(g, name, path)
    (g.R / "approvals").mkdir()
    (g.DATA / "flight").mkdir()
    monkeypatch.setattr(scheduler, "DB", g.R / "jobs.sqlite3")
    monkeypatch.setattr(scheduler, "wake", Mock(return_value=1))
    return dict(request_id="test-release", image_dir=str(g.DATA / "flight"), output_dir=str(g.OUT / "new"))


@pytest.mark.parametrize("profile,count", [("readonly", 20), ("prepare", 24), ("production", 42)])
def test_profiles(profile, count, isolated, monkeypatch):
    tools = policy.expose(api.ALL_TOOLS, profile)
    table = {tool["name"]: tool for tool in tools}
    assert len(table) == count
    monkeypatch.setattr(api, "PROFILE", profile)
    monkeypatch.setattr(api, "TABLE", table)
    for tool in tools:
        hints = tool["annotations"]
        if profile == "readonly":
            assert hints["readOnlyHint"]
        if hints["destructiveHint"]:
            assert profile == "production" and not hints["readOnlyHint"]
    full = dict(isolated, mode="full")
    if profile != "production":
        for key in ("engine_start", "workflow_control", "project_edit", "submit_at", "retry"):
            assert not api.payload("cc3_" + key, {})["ok"]
        assert not api.payload("cc3_workflow_submit", full)["ok"]
        assert not scheduler.wake.called
    else:
        assert table["cc3_workflow_submit"]["annotations"]["destructiveHint"]
        assert not api.payload("cc3_workflow_submit", full)["ok"]
        support.approve(full)
        assert not api.payload("cc3_workflow_submit", dict(full, priority=5))["ok"]
        assert "AT" in api.call("cc3_workflow_submit", full)["planned_stages"]


def test_omitted_mode(isolated):
    result = api.submit(isolated)
    assert result["mode"] == "prepare" and "AT" not in result["planned_stages"]
    assert scheduler.permitted(result["id"])
    policy.FILE.write_text('{"profile":"readonly"}')
    assert not scheduler.permitted(result["id"])


def test_external_paths(isolated, tmp_path):
    inputs, outputs = tmp_path / "photos", tmp_path / "delivery"
    (inputs / "flight").mkdir(parents=True)
    outputs.mkdir()
    data = dict(isolated, image_dir=str(inputs / "flight"), output_dir=str(outputs / "job"))
    with pytest.raises(g.Fault):
        schema(data)
    policy.FILE.write_text(json.dumps(dict(input_roots=[str(inputs)], output_roots=[str(outputs)])))
    assert schema(data)["mode"] == "prepare"
    for path in (outputs, inputs / "job", outputs / ".." / "job"):
        with pytest.raises(g.Fault):
            schema(dict(data, output_dir=str(path)))
    policy.FILE.write_text(json.dumps(dict(output_roots=[str(inputs)], input_roots=[str(inputs)])))
    with pytest.raises(g.Fault):
        schema(data)


def test_monitor():
    first = diagnostics.monitor_sample("at", 10, True, None, 60, now=10)
    assert diagnostics.monitor_sample("at", 10, True, first, 60, 75)["signal"] == "progress_stalled"
    assert diagnostics.monitor_sample("at", 11, True, first, 60, 75)["signal"] == "monitoring"
    assert diagnostics.monitor_sample("at", 11, False, first, 60, 75)["signal"] == "heartbeat_lost"
