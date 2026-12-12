"""Shared local storage, readback and SDK process boundaries."""

import contextlib
import ctypes
import json
import msvcrt
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

P = Path(__file__).resolve().parent
sys.path.insert(0, str(P))
R = P / "runtime"
S = R / "workflows"
DATA = P / "data"
OUT = P / "outputs"
VERSION = "0.2.0"
for d in (S, R / "runs", R / "temp", R / "approvals", DATA, OUT):
    d.mkdir(parents=True, exist_ok=True)


class Fault(RuntimeError):
    def __init__(self, code, msg):
        self.code = code
        super().__init__(msg)


def now():
    return datetime.now(timezone.utc).isoformat()


def arm(code, msg):
    raise Fault(code, msg)


def obj(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def persist(p, x):
    q = p.with_name(p.name + "." + uuid.uuid4().hex + ".tmp")
    with q.open("x", encoding="utf-8") as f:
        json.dump(x, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    for i in range(6):
        try:
            q.replace(p)
            return
        except PermissionError:
            if i == 5:
                raise
            time.sleep(0.05)


@contextlib.contextmanager
def lock(f):
    with f.open("a+b") as x:
        if x.tell() == 0:
            x.write(b"0")
            x.flush()
        x.seek(0)
        try:
            msvcrt.locking(x.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            arm("LOCK_BUSY", "Another worker owns this lock")
        try:
            yield
        finally:
            x.seek(0)
            msvcrt.locking(x.fileno(), msvcrt.LK_UNLCK, 1)


def state_path(w):
    if not isinstance(w, str) or not re.fullmatch("[0-9a-f]{32}", w):
        arm("BAD_ID", "Invalid workflow ID")
    p = S / w / "state.json"
    if p.resolve() != p or any(y.is_symlink() for y in (p, p.parent)):
        arm("PATH_INVALID", "Workflow path is redirected")
    if not p.is_file():
        arm("NOT_FOUND", "No such workflow")
    return p


def workspace_root(path, output=False):
    import policy
    try:
        return policy.select(path, policy.roots(DATA, OUT)[int(output)])
    except (ValueError, TypeError, OSError) as exc:
        arm("PATH_INVALID", str(exc))


def scoped(v, root, directory):
    if root == DATA or root == OUT:
        root = workspace_root(v, root == OUT)
    if not isinstance(v, str):
        arm("PATH_INVALID", "Expected a local absolute path")
    if (
        not v
        or len(v) > 1024
        or v.startswith(("\\", "/"))
        or any(c in v[2:] for c in ':*?"<>|')
        or any(ord(c) < 32 for c in v)
    ):
        arm("PATH_INVALID", "Invalid local path")
    p = Path(v)
    if any(part.endswith((".", " ")) or Path(part).is_reserved() for part in p.parts[1:]):
        arm("PATH_INVALID", "Non-canonical Windows path")
    if not p.is_absolute() or p != p.resolve() or ".." in p.parts or not p.is_relative_to(root) or p == root:
        arm("PATH_INVALID", "Use approved roots; links and external roots denied")
    if any(y.exists() and getattr(y.lstat(), "st_file_attributes", 0) & 1024 for y in (p, *p.parents)):
        arm("PATH_INVALID", "Reparse points are forbidden")
    if directory and not p.is_dir():
        arm("INPUT_MISSING", "Image directory does not exist")
    return str(p)


def runproc(argv, input=None, timeout=75):
    try:
        return subprocess.run(
            argv,
            input=input,
            capture_output=True,
            cwd=P,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        arm("PROCESS_UNAVAILABLE", str(e)[:200])


def native(n, **a):
    b = obj(P / "config/sdk.local.json")
    q = runproc(
        [b["python"], "-I", "-B", str(P / "bentley.py")],
        json.dumps({"tool": "cc2_" + n, "args": a}, allow_nan=False).encode(),
        900 if n in ("import_photos", "at_report") else 150,
    )
    for l in reversed(q.stdout.splitlines()):
        if l.startswith(b"CC2_RESULT "):
            y = json.loads(l[11:])
            if y["ok"] and q.returncode == 0:
                return y["result"]
            if a.get("run_id") and (R / "runs" / a["run_id"]).is_dir():
                ev = R / "runs" / a["run_id"] / "sdk_errors.jsonl"
                with ev.open("a", encoding="utf8") as f:
                    f.write(
                        json.dumps(
                            {
                                "event_time": now(),
                                "operation": n,
                                "sdk_error": y,
                                "stderr": q.stderr.decode(errors="replace"),
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
            arm(y.get("code", "SDK_REJECTED"), y.get("error", "Unclassified SDK error"))
    arm("SDK_PROCESS_FAILED", "SDK worker exited with " + str(q.returncode))


def resources():
    gpu = []
    exe = shutil.which("nvidia-smi")
    if exe:
        try:
            q = runproc(
                [
                    exe,
                    "--query-gpu=name,memory.total,memory.free,utilization.gpu,temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                timeout=8,
            )
        except Fault:
            q = None
        if q and q.returncode == 0:
            for line in q.stdout.decode(errors="replace").splitlines():
                x = line.split(",")
                try:
                    gpu.append(
                        dict(
                            name=x[0].strip(),
                            vram_total_mib=int(x[1]),
                            vram_free_mib=int(x[2]),
                            load_percent=int(x[3]),
                            temperature_c=float(x[4]),
                        )
                    )
                except (ValueError, IndexError):
                    pass
    import ctypes

    class MS(ctypes.Structure):
        _fields_ = [("len", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (key, ctypes.c_ulonglong) for key in ["total", "free", "x", "y", "z", "w", "v"]
        ]

    m = MS()
    m.len = ctypes.sizeof(m)
    ok = bool(ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)))
    d = shutil.disk_usage(P)
    try:
        import psutil

        cpu = psutil.cpu_percent(interval=0.10)
        io = psutil.disk_io_counters()
        activity = {"read_bytes": io.read_bytes, "write_bytes": io.write_bytes} if io else None
    except (ImportError, OSError):
        cpu = None
        activity = None
    return {
        "cpu_percent": cpu,
        "disk_total_bytes": d.total,
        "system_io": activity,
        "host": os.environ.get("COMPUTERNAME"),
        "cpu": os.environ.get("PROCESSOR_IDENTIFIER"),
        "gpu": gpu,
        "ram_available_bytes": m.free if ok else None,
        "ram_total_bytes": m.total if ok else None,
        "disk_free_bytes": d.free,
        "sampled_at": now(),
    }


def merged(previous, current):
    if not current:
        return previous
    if not previous:
        return current
    if previous.get("checked", "") > current.get("checked", ""):
        return previous
    if (
        previous.get("job") == current.get("job")
        and previous.get("state") in ("completed", "failed", "cancelled")
        and current.get("state") in ("unknown", "unsubmitted", "pending", "running")
    ):
        return previous
    return current


@contextlib.contextmanager
def append_stream(path):
    """Preserve a torn record without concatenating it with the next one."""
    with path.open("a+b") as stream:
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
    with path.open("a", encoding="utf8") as stream:
        yield stream


def read_rows(lines):
    records = []
    rejected = 0
    for line in lines:
        if line.strip():
            try:
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError()
                records.append(value)
            except (ValueError, RecursionError):
                rejected += 1
    return records, rejected


def bump(p, s, state, **kw):
    if "native" in kw:
        kw["native"] = {**kw["native"]}
        for key in ("at", "osgb"):
            kw["native"][key] = merged(s.get(key), kw["native"].get(key))
            kw[key] = kw["native"][key]
    sequence = s.get("event_sequence", 0) + 1
    s.update(state=state, updated_at=now(), event_sequence=sequence, **kw)
    persist(p, s)
    with append_stream(p.parent / "events.jsonl") as f:
        evidence = {k: s.get(k) for k in ("compute", "quality_state", "environment", "error")}
        for k in ("at", "osgb"):
            evidence[k + "_status"] = (
                {f: s[k].get(f) for f in ("job", "state", "percent", "checked")} if s.get(k) else None
            )
        f.write(
            json.dumps(
                {
                    "event_time": s["updated_at"],
                    "at": s["updated_at"],
                    "sequence": sequence,
                    "state": state,
                    **evidence,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    return s


def footprint(folder):
    total = 0
    for parent, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not getattr((Path(parent) / d).lstat(), "st_file_attributes", 0) & 1024]
        for name in files:
            try:
                total += (Path(parent) / name).stat().st_size
            except FileNotFoundError:
                pass
    return total


def meter(p, s, run):
    value = resources()
    times = (ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong())
    if ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(t) for t in times)):
        clock = [t.value for t in times]
        prior = s.get("cpu_clock")
        s["cpu_clock"] = clock
        if prior:
            idle, kernel, user = (a - b for a, b in zip(clock, prior))
            value["cpu_percent"] = round(100 * (kernel + user - idle) / max(1, kernel + user), 2)
    value.update(
        version=VERSION,
        workflow_id=s["id"],
        sample_id=uuid.uuid4().hex,
        stage=s["state"],
        project_bytes=footprint(run),
        output_bytes=footprint(s["spec"]["output_dir"]),
    )
    with append_stream(p.parent / "performance.jsonl") as f:
        f.write(json.dumps(value, ensure_ascii=False) + "\n")


def input_paths(folder):
    root = workspace_root(folder)
    result = []
    for base, dirs, files in os.walk(
        scoped(str(folder), DATA, True), onerror=lambda exc: arm("INPUT_UNREADABLE", str(exc))
    ):
        for d in dirs:
            scoped(str(Path(base) / d), root, True)
        for file in files:
            p = Path(base) / file
            if p.suffix.lower() in (".jpg", ".jpeg", ".tif", ".tiff", ".png"):
                scoped(str(p), root, False)
                if not p.is_file():
                    arm("INPUT_MISSING", p.name)
                result.append(p)
    if not 3 <= len(result) <= 10000:
        arm("INPUT_COUNT", "Require 3–10000 supported image files")
    return sorted(result)


def restore_environment(s, restore, observe, trans):
    trans("RESTORING_ENVIRONMENT", environment="restoring")
    try:
        lease = restore()
        check = observe()
        expected = 1 if lease.get("previous") else 0
        if check["original_live_engines"] != expected or any(
            check[k] for k in ("private_live_engines", "private_pending", "private_running")
        ):
            arm("ENGINE_RESTORE_UNVERIFIED", str(check))
        trans(
            "FINALIZING",
            environment="restored",
            engine_restore=lease,
            engine_after=check,
            engine_restore_error=None,
        )
        return True
    except Exception as e:
        trans(
            "ENVIRONMENT_PENDING",
            environment="pending",
            engine_restore_error={"code": getattr(e, "code", "ENGINE_ERROR"), "message": str(e)},
        )
        return False


def engine(action, w, approval=""):
    b = obj(P / "config/sdk.local.json")
    q = runproc([b["python"], "-I", "-B", str(P / "engine_control.py"), action, w, approval], timeout=125)
    try:
        v = json.loads(q.stdout.splitlines()[-1])
    except Exception:
        arm("ENGINE_PROCESS_FAILED", "Engine control returned no JSON")
    if not v["ok"]:
        x = v.get("error", "Engine error")
        code = x.split(":")[0]
        arm(
            code if re.fullmatch("[A-Z_]+", code) else "ENGINE_ERROR",
            x + " | " + json.dumps(v.get("diagnostics", {}), ensure_ascii=False),
        )
    return v["result"]
