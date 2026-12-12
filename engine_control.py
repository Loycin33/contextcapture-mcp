"""Operator-owned dedicated Engine lease. No TerminateProcess, DB edits or registry writes."""

import ctypes
import getpass
import json
import os
import re
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

P = Path(__file__).resolve().parent
B = json.loads((P / "config/sdk.local.json").read_text(encoding="utf-8-sig"))
h = os.add_dll_directory(B["bin"])
import msvcrt

import itwincapturemodelerflex as m

E = Path(B["bin"]).parent.parent / "iTwin Capture Engine" / "bin" / "iTwinCaptureEngine.exe"
OP = {}


def step(name, target):
    OP.update(operation=name, target=str(target))


def state(p, x):
    step("lease atomic replace", p)
    t = p.with_suffix(".tmp")
    with t.open("w", encoding="utf8") as stream:
        json.dump(x, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    t.replace(p)


def monitor(q):
    for name in ("JobQueue.db", "Engines.db"):
        database = q / name
        if not database.is_file() or database.resolve() != database or not database.stat().st_size:
            raise RuntimeError("QUEUE_UNVERIFIED: missing, empty or redirected queue")
    step("SDK JobTaskMonitor", q)
    n = m.JobTaskMonitor(str(q))
    live = [
        v
        for v in n.getEngines(int(m.EngineStatus.EngineStatus_TurnedOn))
        if n.getEngineDetails(v).last_beat < 30
    ]
    return n, live, len(n.getRunningJobs(8760)), len(n.getPendingJobs(8760))


def processes():
    step("CIM process enumeration", "Win32_Process:iTwinCaptureEngine.exe")
    argv = [
        "powershell.exe",
        "-NoProfile",
        "-Command",
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); @(Get-CimInstance Win32_Process -Filter \"Name='iTwinCaptureEngine.exe'\" | Select-Object ProcessId,ExecutablePath,CommandLine,CreationDate) | ConvertTo-Json -Compress",
    ]
    d = subprocess.check_output(argv, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW).strip()
    if not d:
        return []
    o = json.loads(d)
    return [o] if isinstance(o, dict) else o


def spawn(q, tag, folder):
    private=tag=="engine_private"
    env = {**os.environ,"ITWIN_CAPTURE_ENGINE_JOBQUEUE":str(q)}
    if private:
        env.update(TMP=str(P/"runtime/temp"),TEMP=str(P/"runtime/temp"))
    # Output of a restored shared Engine can include unrelated future jobs.
    # Retain private diagnostics only, never subscribe to the default queue.
    target = folder / (tag + ".log") if tag == "engine_private" else Path(os.devnull)
    step("open Engine stdout log", target)
    with target.open("ab") as f:
        step("CreateProcess Engine", E)
        x = subprocess.Popen(
            [str(E)],
            cwd=P if private else E.parent,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=f,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    return x.pid


def identity(n, name, proc):
    d = n.getEngineDetails(name)
    if (
        not d.valid
        or str(d.host_name).casefold() != os.environ["COMPUTERNAME"].casefold()
        or str(d.user_name).casefold() != getpass.getuser().casefold()
        or d.version != m.version()
        or not 0 <= d.last_beat < 30
        or int(d.signal) != 0
        or d.status != m.EngineStatus.EngineStatus_Ready
    ):
        raise RuntimeError("ENGINE_IDENTITY: expected local, ready, unsignalled Engine")
    if not proc["ExecutablePath"] or Path(proc["ExecutablePath"]).resolve() != E.resolve():
        raise RuntimeError("ENGINE_IDENTITY: different binary")
    match = re.fullmatch(r"/Date\((\d+)\)/", proc["CreationDate"])
    stamp = datetime.strptime(str(d.start_time), "%Y%m%dT%H%M%S.%f").replace(tzinfo=timezone.utc).timestamp()
    if not match or not -2 <= stamp - int(match[1]) / 1000 <= 120:
        raise RuntimeError("ENGINE_IDENTITY: heartbeat start time differs from process")


def close(q, proc, lease=None):
    n, live, r, p = monitor(q)
    if r or p or len(live) != 1 or n is None:
        raise RuntimeError("QUEUE_CONFLICT: not exactly one fresh, idle Engine")
    identity(n, live[0], proc)
    now = processes()
    if (
        len(now) != 1
        or now[0]["CreationDate"] != proc["CreationDate"]
        or now[0]["ProcessId"] != proc["ProcessId"]
    ):
        raise RuntimeError("ENGINE_IDENTITY: process set changed")
    n, check, r, p = monitor(q)
    if r or p or check != live:
        raise RuntimeError("QUEUE_CONFLICT: queue changed before handoff")
    identity(n, live[0], proc)
    if lease:
        j, x = lease
        x["state"] = "close_requested"
        state(j, x)
    step("SDK EngineSignal_Close", q)
    if not n.sendSignal(m.EngineSignal.EngineSignal_Close, live[0]):
        if lease:
            x["state"] = "intent"
            state(j, x)
        raise RuntimeError("ENGINE_CLOSE_REFUSED")
    if lease:
        x["state"] = "close_sent"
        state(j, x)
    for _ in range(25):
        time.sleep(1)
        if not any(x["ProcessId"] == proc["ProcessId"] for x in processes()):
            return
    raise RuntimeError("ENGINE_CLOSE_TIMEOUT: no force stop performed")


def main(action, id, approval):
    if len(id) != 32 or any(c not in "0123456789abcdef" for c in id):
        raise RuntimeError("BAD_ID")
    folder = P / "runtime" / "runs" / id
    q = folder / "queue"
    if not (folder / "run.json").is_file():
        raise RuntimeError("NO_NATIVE_WORKFLOW")
    if (
        q.resolve() != q
        or not q.is_dir()
        or json.loads((folder / "run.json").read_text(encoding="utf8"))["run_id"] != id
    ):
        raise RuntimeError("ENGINE_CONFIGURATION_CHANGED")
    if Path(m.ccBinDir).resolve() != Path(B["bin"]).resolve() or m.version().split(".")[0] != "26":
        raise RuntimeError("SDK_INCOMPATIBLE")
    default = Path(str(m.Project().getJobQueuePath())).resolve()
    if default == q or q.is_relative_to(default) or default.is_relative_to(q):
        raise RuntimeError("QUEUE_CONFLICT: queues not isolated")
    j = folder / "engine_lease.json"
    d0 = monitor(default)
    d1 = monitor(q)
    if action == "inspect":
        return {
            "configured_default": str(default),
            "original_running": d0[2],
            "original_pending": d0[3],
            "original_live_engines": len(d0[1]),
            "private_live_engines": len(d1[1]),
            "private_running": d1[2],
            "private_pending": d1[3],
        }
    if not E.is_file():
        raise RuntimeError("ENGINE_BINARY_MISSING")
    if action in ("start", "precheck"):
        if d0[0] is None or d0[2] or d0[3] or any(d1[1:]):
            raise RuntimeError("QUEUE_CONFLICT: cannot establish idle queues")
        for lease in (P / "runtime/runs").glob("*/engine_lease.json"):
            if json.loads(lease.read_text())["state"] != "restored":
                raise RuntimeError("ENGINE_LEASE_EXISTS: recover before any new lease")
        procs = processes()
        old = None
        if not procs and d0[1]:
            raise RuntimeError("QUEUE_CONFLICT: unmatched default heartbeat")
        if procs:
            if approval != "approved-idle-handoff":
                raise RuntimeError("QUEUE_CONFLICT: existing Engine retained; explicit idle handoff required")
            if len(procs) != 1 or len(d0[1]) != 1 or d0[2] or d0[3] or d1[1]:
                raise RuntimeError("QUEUE_CONFLICT: old Engine or queue not provably idle")
            old = procs[0]
            if not old["CommandLine"] or not old["ExecutablePath"] or old["CommandLine"].strip('"') != str(E):
                raise RuntimeError("ENGINE_ORIGINAL_ARGS_UNKNOWN")
            identity(d0[0], d0[1][0], old)
        if action == "precheck":
            return {"handoff_ready": True, "previous_pid": old["ProcessId"] if old else None}
        if j.exists():
            j.rename(j.with_name(f"engine_lease_restored_{time.time_ns()}.json"))
        x = {"state": "intent", "default": str(default), "private": str(q), "previous": old}
        state(j, x)
        if old:
            close(default, old, (j, x))
        x["state"] = "original_closed"
        state(j, x)
        x["pid"] = spawn(q, "engine_private", folder)
        x["state"] = "private_started"
        state(j, x)
        matches = [v for v in processes() if v["ProcessId"] == x["pid"]]
        if len(matches) != 1:
            raise RuntimeError("ENGINE_IDENTITY: new private process not found")
        x["created"] = matches[0]["CreationDate"]
        state(j, x)
        return x
    if action != "restore" or not j.is_file():
        raise RuntimeError("NO_ENGINE_LEASE")
    x = json.loads(j.read_text())
    if x["private"] != str(q) or x["default"] != str(default):
        raise RuntimeError("ENGINE_CONFIGURATION_CHANGED")
    procs = processes()
    if x["state"] == "restored":
        return x
    if x["state"] in ("close_requested", "close_sent"):
        if procs or d0[1] or d1[1]:
            raise RuntimeError("ENGINE_LEASE_UNCERTAIN: original close not proven")
        x["state"] = "original_closed"
        state(j, x)
    if x["state"] == "intent":
        old = x.get("previous")
        if (
            old
            and len(procs) == 1
            and procs[0]["ProcessId"] == old["ProcessId"]
            and procs[0]["CreationDate"] == old["CreationDate"]
            and len(d0[1]) == 1
            and not d1[1]
        ):
            x["state"] = "restored"
            state(j, x)
            return x
        if procs or d0[1] or d1[1]:
            raise RuntimeError("ENGINE_LEASE_UNCERTAIN: original exit not proven")
        x["state"] = "original_closed"
        state(j, x)
    if x["state"] == "original_closed":
        if procs or d1[1]:
            raise RuntimeError("ENGINE_LEASE_UNCERTAIN: an unidentified engine is active")
        x["state"] = "private_closed"
        state(j, x)
    if x["state"] == "private_started":
        if d1[2] or d1[3]:
            raise RuntimeError("QUEUE_CONFLICT: private jobs still active")
        if procs:
            if (
                len(procs) != 1
                or procs[0]["ProcessId"] != x["pid"]
                or procs[0]["CreationDate"] != x.get("created")
            ):
                raise RuntimeError("ENGINE_IDENTITY: will not stop a foreign process")
            for _ in range(12):
                mon, names, r, p = monitor(q)
                if (
                    len(names) == 1
                    and not r
                    and not p
                    and mon.getEngineDetails(names[0]).status == m.EngineStatus.EngineStatus_Ready
                ):
                    break
                time.sleep(1)
            close(q, procs[0])
        x["state"] = "private_closed"
        state(j, x)
    if x["state"] == "restore_pending":
        if (
            len(d0[1]) == 1
            and len(procs) == 1
            and procs[0]["ProcessId"] == x["restored_pid"]
            and not d1[1]
            and Path(procs[0]["ExecutablePath"]).resolve() == E.resolve()
        ):
            x["state"] = "restored"
            state(j, x)
            return x
        raise RuntimeError("ENGINE_RESTORE_HEARTBEAT_UNVERIFIED")
    if x["state"] != "private_closed":
        raise RuntimeError("ENGINE_LEASE_UNCERTAIN")
    if x["previous"]:
        if processes():
            raise RuntimeError("ENGINE_COLLISION_ON_RESTORE")
        x["restored_pid"] = spawn(default, "engine_default_restored", folder)
        x["state"] = "restore_pending"
        state(j, x)
        for _ in range(20):
            time.sleep(1)
            if len(monitor(default)[1]) == 1:
                seen = processes()
                if (
                    len(seen) == 1
                    and seen[0]["ProcessId"] == x["restored_pid"]
                    and Path(seen[0]["ExecutablePath"]).resolve() == E.resolve()
                ):
                    break
        else:
            raise RuntimeError("ENGINE_RESTORE_HEARTBEAT_UNVERIFIED")
    x["state"] = "restored"
    state(j, x)
    return x


if __name__ == "__main__":
    try:
        a = sys.argv[1:]
        a = (a + [""])[:3]
        lock = P / "runtime/engine_admin.lock"
        if a[0] in ("inspect", "precheck"):
            print(json.dumps({"ok": True, "result": main(*a)}))
            sys.exit(0)
        # A named Windows kernel mutex covers other installations on this machine.
        # The OS closes the handle if this short-lived controller exits unexpectedly.
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        mutex = dll.CreateMutexW
        mutex.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
        mutex.restype = ctypes.c_void_p
        handle = mutex(None, True, r"Global\GeoAgent.Bentley.EngineAdmin.v1")
        if not handle or ctypes.get_last_error() == 183:
            raise RuntimeError("LOCK_BUSY: another Engine supervisor")
        step("msvcrt byte-range lock", lock)
        with lock.open("a+b") as f:
            if not f.tell():
                f.write(b"0")
                f.flush()
            for attempt in range(20):
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if attempt == 19:
                        raise
                    time.sleep(0.25)
            try:
                result = main(*a)
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        print(json.dumps({"ok": True, "result": result}))
    except Exception as e:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": str(e),
                    "diagnostics": {
                        **OP,
                        "identity": getpass.getuser(),
                        "pid": os.getpid(),
                        "errno": getattr(e, "errno", None),
                        "winerror": getattr(e, "winerror", None),
                        "trace": traceback.format_exc(limit=5),
                    },
                }
            )
        )
        sys.exit(1)
