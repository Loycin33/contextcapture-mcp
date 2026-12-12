"""Install in place. Never start the dispatcher or change global client settings."""
import json
from pathlib import Path
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parent
PY = ROOT / ".venv/Scripts/python.exe"
CONFIG = ROOT / "config"
FLAGS = ["-I", "-B", "-X", "utf8"]


def write_config(name, value):
    target = CONFIG / (name + ".local.json")
    with target.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False)
    print("Created", target)


def install():
    if not PY.exists():
        if PY.parents[1].exists():
            raise ValueError("Incomplete .venv. Use a fresh installation folder.")
        venv.create(PY.parents[1], with_pip=True)
    cmd = [str(PY), *FLAGS]
    subprocess.run(cmd + ["-m", "pip", "install", "--disable-pip-version-check",
                          "--only-binary=:all:", "--require-hashes", "-r", str(ROOT / "requirements.lock")], check=True)
    subprocess.run(cmd + ["-m", "pip", "check"], check=True)
    script = str(ROOT / "cc_mcp.py")
    data = subprocess.check_output(cmd + [script, "cc3_capabilities"], timeout=60)
    result = json.loads(data)["result"]
    print("CC-mcp", result["version"], "-", len(result["tools"]), "tools")
    entry = {"command": str(PY), "args": [*FLAGS, script, "serve"]}
    local = CONFIG / "mcp.local.json"
    if local.exists():
        print("Kept existing", local)
        if json.loads(local.read_text(encoding="utf-8-sig")).get("mcpServers", {}).get("cc-mcp") != entry:
            print("Check existing paths against this entry:", json.dumps(entry))
    else:
        write_config("mcp", {"mcpServers": {"cc-mcp": entry}})
    print("Installed. Merge config/mcp.local.json into your client. Run Configure.cmd for Bentley.")


def ask_path(label, directory=False):
    raw = input(label + " (Enter to skip): ").strip().strip('"')
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute() or not (path.is_dir() if directory else path.is_file()):
        raise ValueError("Expected an existing absolute path: " + raw)
    return str(path)


def configure():
    sys.path.insert(0, str(ROOT))
    import sdk_catalog as sdk

    if sdk.BINDING.exists():
        print("Kept existing SDK binding.")
    else:
        python = ask_path("Trusted SDK Python 3.12 x64 python.exe")
        if python:
            folder = ask_path("Modeler bin folder", directory=True)
            if folder:
                write_config("sdk", {"python": python, "bin": folder, "module": sdk.MODULE})
    if not (CONFIG / "viewer.local.json").exists():
        decoder = ask_path("Optional osgconv.exe")
        if decoder:
            write_config("viewer", {"osgconv": decoder})
    if sdk.BINDING.exists():
        result = sdk.invoke("cc3_sdk_catalog", {})
        print("SDK", result["sdk"], "Compatible:", result["compatible"],
              "License:", result["license"], "Drivers:", len(result["drivers"]))
        if not result["compatible"] or not result["license"]:
            raise ValueError("Check SDK version, Python ABI and Bentley license.")
    else:
        print("SDK setup skipped. SDK-dependent tools remain unavailable.")


if __name__ == "__main__":
    try:
        if sys.platform != "win32" or sys.version_info[:2] != (3, 10) or sys.maxsize <= 2**32:
            raise ValueError("Use Windows x64 and Python 3.10 x64.")
        if sys.argv[1:] == ["--configure"]:
            configure()
        else:
            install()
    except Exception as exc:
        print("Setup failed:", exc, file=sys.stderr)
        sys.exit(1)
