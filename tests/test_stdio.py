"""Exercise a fresh installation without inheriting any local jobs or SDK bindings."""
import json
from pathlib import Path
import shutil
import subprocess
import sys


def test_standalone_stdio(tmp_path):
    root = tmp_path / "CC MCP"
    root.mkdir()
    for source in Path(__file__).resolve().parents[1].glob("*.py"):
        shutil.copy2(source, root)
    requests = [
        ("initialize", {"protocolVersion": "2025-06-18"}),
        ("tools/list", {}),
        ("tools/call", {"name": "cc3_capabilities"}),
        ("tools/call", {"name": "cc3_project_list"}),
        ("tools/call", {"name": "cc3_sdk_catalog"}),
        ("tools/call", {"name": "cc3_plan"}),
    ]
    wire = "".join(json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p)) + "\n"
                   for i, (m, p) in enumerate(requests))
    proc = subprocess.run([sys.executable, "-I", "-B", str(root / "cc_mcp.py")],
                          cwd=tmp_path, input=wire, text=True, capture_output=True,
                          timeout=30, check=True)
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [r["id"] for r in replies] == list(range(len(requests)))
    hello, listing, caps, projects, sdk, removed = [r["result"] for r in replies]
    assert hello["serverInfo"]["name"] == "cc-mcp"
    names = [t["name"] for t in listing["tools"]]
    assert len(set(names)) == len(names) == 24
    assert sorted(names) == caps["structuredContent"]["result"]["tools"]
    assert not projects["isError"]
    assert sdk["structuredContent"]["error"]["code"] == "SDK_NOT_CONFIGURED"
    assert removed["isError"]
    for folder in ("runtime", "data", "outputs"):
        assert (root / folder).is_dir() and not (tmp_path / folder).exists()
