"""Read-only checks. No dispatcher startup, job submission or queue changes."""
import json
from importlib import metadata
from pathlib import Path
import platform
import sys
import time
from datetime import datetime

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import policy


def monitor_sample(stage, progress, online, previous, limit, now=None):
    now = time.time() if now is None else now
    since = now
    if previous and (stage, progress) == (previous["stage"], previous["progress"]):
        since = min(now, previous["changed"])
    elapsed = round(now - since)
    return dict(stage=stage, progress=progress, changed=since, unchanged_seconds=elapsed,
                heartbeat=online, threshold_seconds=limit,
                signal="heartbeat_lost" if not online else
                "progress_stalled" if elapsed >= limit else "monitoring")


def snapshot(state):
    import geo_core as g
    data = {"host": g.resources(), "last_queue": (state.get("native") or {}).get("queue_health")}
    try:
        import psutil
        data["processes"] = [
            proc.info for proc in psutil.process_iter(["pid", "name", "status"])
            if (proc.info["name"] or "").lower() in {"itwincaptureengine.exe", "python.exe", "pythonw.exe"}
        ]
    except (ImportError, OSError) as exc:
        data["process_error"] = str(exc)
    if state.get("updated_at"):
        age = time.time() - datetime.fromisoformat(state["updated_at"]).timestamp()
        data.update(last_update_seconds=round(age), stale=age >= policy.load()["stall_seconds"])
    return data


def doctor():
    import geo_core as g
    import sdk_catalog
    issues = []
    report = {"windows": platform.version(), "python": platform.python_version(),
              "interpreter": sys.executable, "config": str(ROOT / "config")}
    if sys.version_info[:2] != (3, 10) or sys.maxsize <= 2**32:
        issues.append("HOST_PYTHON")
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        name, expected = line.split()[0].split("==")
        try:
            if metadata.version(name) != expected:
                issues.append("DEPENDENCY_VERSION " + name)
        except metadata.PackageNotFoundError:
            issues.append("DEPENDENCY_MISSING " + name)
    try:
        report["profile"] = policy.load()["profile"]
        roots = policy.roots(g.DATA, g.OUT)
        report["disk_free_bytes"] = {str(p): g.shutil.disk_usage(p).free for p in [ROOT, *roots[1]]}
        if min(report["disk_free_bytes"].values()) < 8 * 1024**3:
            issues.append("RESOURCE_LOW")
    except Exception as exc:
        issues.append("POLICY_OR_DISK " + str(exc))
    try:
        sdk = sdk_catalog.invoke("cc3_sdk_catalog", {})
        report["sdk"] = {key: sdk[key] for key in
                         ("python", "sdk", "compatible", "license", "engine_binary_present", "edition")}
        for key, error in (("license", "LICENSE_UNAVAILABLE"), ("compatible", "SDK_INCOMPATIBLE"),
                           ("engine_binary_present", "ENGINE_MISSING")):
            if not sdk[key]:
                issues.append(error)
        report["environment"] = g.native("environment")
    except Exception as exc:
        issues.append(getattr(exc, "code", "SDK_ERROR") + " " + str(exc)[:200])
    try:
        decoder = g.obj(ROOT / "config/viewer.local.json")["osgconv"]
        if not Path(decoder).is_file():
            raise ValueError()
        report["decoder"] = decoder
    except (KeyError, TypeError, ValueError, OSError):
        issues.append("DECODER_UNAVAILABLE (OSGB)")
    report.update(snapshot({}))
    report["issues"] = issues
    return report


if __name__ == "__main__":
    info = doctor()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    sys.exit(bool(info["issues"]))
