import json
from pathlib import Path
import shutil
import subprocess

import pytest

import installer


def test_setup_preserves_existing_files(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "CONFIG", tmp_path)
    installer.write_config("sdk", {"python": "original"})
    with pytest.raises(FileExistsError):
        installer.write_config("sdk", {"python": "replacement"})
    assert json.loads((tmp_path / "sdk.local.json").read_text())["python"] == "original"


def test_generated_client_entry(tmp_path, monkeypatch):
    root = tmp_path / "安装 CC"
    config = root / "config"
    config.mkdir(parents=True)
    for source in installer.ROOT.glob("*.py"):
        shutil.copy2(source, root)
    monkeypatch.setattr(installer, "ROOT", root)
    monkeypatch.setattr(installer, "CONFIG", config)
    monkeypatch.setattr(installer, "PY", Path(installer.sys.executable))
    run = subprocess.run
    commands = []

    def intercept(cmd, **kwargs):
        if "pip" in cmd:
            commands.append(cmd)
            return
        return run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", intercept)
    installer.install()
    assert len(commands) == 2
    target = config / "mcp.local.json"
    entry = json.loads(target.read_text(encoding="utf8"))["mcpServers"]["cc-mcp"]
    request = '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
    reply = run([entry["command"], *entry["args"]], input=request, capture_output=True,
                cwd=tmp_path, text=True, check=True, timeout=30)
    assert len(json.loads(reply.stdout)["result"]["tools"]) == 24
    target.write_text('{"custom":true}')
    installer.install()
    assert target.read_text() == '{"custom":true}'


def test_tool_reference():
    from cc_mcp import ALL_TOOLS as T

    text = (installer.ROOT / "TOOLS.md").read_text(encoding="utf8")
    assert {line.split("`")[1] for line in text.splitlines() if line.startswith("| `")} == {
        item["name"] for item in T
    }
