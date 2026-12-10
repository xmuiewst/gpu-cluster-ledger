
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
DISK_STATE = Path("/var/lib/gpu-ledger-disk/usage.json")
SHARED_DATA_SOURCE = os.environ.get("GPU_LEDGER_SHARED_DATA_SOURCE", "192.0.2.11:/data")
SHARED_DATA_OWNER = os.environ.get("GPU_LEDGER_SHARED_DATA_OWNER", "gpu-a")
ENV = {**os.environ, "LC_ALL": "C", "LANGUAGE": "C"}
STATES = {"PENDING", "RUNNING", "CONFIGURING", "COMPLETING", "SUSPENDED", "STOPPED", "RESIZING", "STAGE_OUT"}


def iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def command(*args, timeout=4):
    return subprocess.run(args, env=ENV, check=True, capture_output=True,
                          text=True, errors="replace", timeout=timeout).stdout


def accounts():
    bounds = {"UID_MIN": 1000, "UID_MAX": 60000}
    for line in Path("/etc/login.defs").read_text().splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] in bounds:
            bounds[fields[0]] = int(fields[1])
    return {p.pw_uid: {"name": p.pw_name, "home": p.pw_dir}
            for p in pwd.getpwall() if bounds["UID_MIN"] <= p.pw_uid <= bounds["UID_MAX"]
            and p.pw_name != "scp_only"}


def task_name(path, comm):

    if not (comm.startswith(("python", "pypy", "pt_", "torchrun")) or comm in {"bash", "sh", "zsh", "Rscript"}):
        return comm
    try:
        with (path / "cmdline").open("rb") as stream:
            args = stream.read(4096).decode("utf-8", "replace").split("\0")[1:-1]
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return comm
    for index, arg in enumerate(args):
        if arg in ("-c", "--command", "-", "--"):
            break
        if arg == "-m" and index + 1 < len(args):
            module = args[index + 1]
            if re.fullmatch(r"[A-Za-z_][\w.]{0,119}", module):
                return module
            break
        if arg.startswith("-"):
            if arg not in {"-u", "-B", "-s", "-S", "-E", "-I", "-O", "-OO"}:
                break
            continue
        script = Path(arg).name
        if re.fullmatch(r"[\w. -]{1,120}\.(?:py|sh|R|jl|m)", script):
            return script
        break
    return comm


def processes(users):
    rows = []
    with os.scandir("/proc") as entries:
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            path = Path(entry.path)
            try:
                uid = entry.stat(follow_symlinks=False).st_uid
                if uid == 0:

                    with (path / "status").open() as status:
                        uid = next(int(line.split()[1]) for line in status if line.startswith("Uid:"))
                if uid not in users:
                    continue
                stat = (path / "stat").read_text(errors="replace")
                name, _, data = stat.partition("(")[2].rpartition(")")
                fields = data.split()
                if fields[0] in {"Z", "X"}:
                    continue
                rss = max(int(fields[21]), 0) * PAGE_SIZE
                rows.append({"pid": int(entry.name), "uid": uid, "name": task_name(path, name),
                             "ticks": int(fields[11]) + int(fields[12]), "started": int(fields[19]),
                             "rssBytes": rss})
            except (FileNotFoundError, ProcessLookupError, PermissionError, StopIteration):
                continue
    return rows


def filesystem_rows():
    mounts = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, after = line.split(" - ", 1)
        path = before.split()[4]
        fstype, source, _ = after.split(" ", 2)
        if path in {"/", "/home", "/data"} and fstype != "autofs":
            mounts[path] = (fstype, source)
    if "/data" not in mounts:
        for line in Path("/etc/fstab").read_text().splitlines():
            fields = line.split()
            if len(fields) >= 3 and fields[1] == "/data" and fields[0] == SHARED_DATA_SOURCE:
                mounts["/data"] = (fields[2], fields[0])
                break
    disks = []
    for path, (fstype, source) in sorted(mounts.items()):
        if fstype in {"nfs", "nfs4"}:

            shared = SHARED_DATA_OWNER if source == SHARED_DATA_SOURCE else None
            disks.append({"mount": path, "source": source, "sharedFrom": shared})
            continue
        stat = os.statvfs(path)
        used = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
        available = stat.f_bavail * stat.f_frsize
        disks.append({"mount": path, "source": source, "sharedFrom": None,
                      "totalBytes": stat.f_blocks * stat.f_frsize, "usedBytes": used,
                      "availableBytes": available,
                      "usedPct": round(100 * used / (used + available), 1) if used + available else None})
    return disks


def gpu_snapshot():


    report = ET.fromstring(command("/usr/bin/nvidia-smi", "-q", "-x", timeout=12))

    def value(element, field, multiplier=1):
        text = element.findtext(field, "N/A").split()
        try:
            n = float(text[0])
        except (ValueError, IndexError):
            return None
        return int(n * multiplier) if multiplier != 1 else round(n, 1)

    gpus = []
    processes = []
    for index, gpu in enumerate(report.findall("gpu")):
        power = value(gpu, "gpu_power_readings/instant_power_draw")
        if power is None:
            power = value(gpu, "power_readings/power_draw")
        gpus.append({"index": index, "name": gpu.findtext("product_name", "NVIDIA"),
                     "utilization": value(gpu, "utilization/gpu_util"),
                     "memoryUsedBytes": value(gpu, "fb_memory_usage/used", 1048576),
                     "memoryTotalBytes": value(gpu, "fb_memory_usage/total", 1048576),
                     "temperatureC": value(gpu, "temperature/gpu_temp"), "powerWatts": power})
        for proc in gpu.findall("processes/process_info"):
            pid = proc.findtext("pid", "")
            if pid.isdecimal():
                processes.append({"index": index, "pid": int(pid), "smPct": None,
                                  "memoryBytes": value(proc, "used_memory", 1048576)})
    if not gpus:
        raise ValueError("NVIDIA returned no devices")
    return gpus, processes


def queue_snapshot(users):
    result = json.loads(command("/usr/bin/squeue", "--all", "--json", "--states=" + ",".join(sorted(STATES))))
    if result["errors"]:
        raise ValueError("Slurm reported errors")
    jobs = []
    for job in result["jobs"]:
        roles = [job["job_state"]] if isinstance(job["job_state"], str) else job["job_state"]
        state = next((s for s in roles if s in STATES), None)
        uid = job["user_id"]
        if uid not in users or not state:
            continue
        start = job["start_time"] or 0
        if start and state != "PENDING":
            seconds = max(0, int(time.time()) - start)
            if job.get("suspend_time"):
                seconds = job.get("pre_sus_time", 0)
                if state != "SUSPENDED":
                    seconds += max(0, int(time.time()) - job["suspend_time"])
            days, rest = divmod(seconds, 86400)
            hours, rest = divmod(rest, 3600)
            minutes, seconds = divmod(rest, 60)
            elapsed = (f"{days}天 " if days else "") + f"{hours:02}:{minutes:02}:{seconds:02}"
        else:
            elapsed = None
        job_id = str(job["job_id"])
        if job.get("array_job_id") and job.get("array_task_id") is not None:
            job_id = f"{job['array_job_id']}_{job['array_task_id']}"
        jobs.append({"id": job_id, "account": users[uid]["name"], "name": job["name"],
                     "state": state, "nodeList": job["nodes"], "partition": job["partition"],
                     "elapsed": elapsed, "priority": job.get("priority", 0),
                     "submitTime": job.get("submit_time") or 0,
                     "stateReason": job.get("state_reason") or "",
                     "tresReq": job.get("tres_req_str") or "",
                     "tresAlloc": job.get("tres_alloc_str") or "",
                     "gresDetail": job.get("gres_detail") or []})
    pending_by_partition = {}
    for job in jobs:
        if job["state"] == "PENDING":
            pending_by_partition.setdefault(job["partition"], []).append(job)
    for pending in pending_by_partition.values():
        pending.sort(key=lambda job: (-job["priority"], job["submitTime"], job["id"]))
        for position, job in enumerate(pending):
            job["queuePosition"] = position
    jobs.sort(key=lambda job: (job["state"] == "PENDING", job["id"]))
    return {"status": "online", "observedAt": iso_now(), "jobs": jobs}


def collect(with_queue, gpu_reader=gpu_snapshot):
    warnings = []
    errors = []

    def measure(label, function, default):
        try:
            return function()
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError, IndexError, ET.ParseError) as exc:
            warnings.append(label)
            errors.append(f"{label} [{type(exc).__name__}]: {exc}")
            return default

    users = accounts()
    cpu = []
    for line in Path("/proc/stat").read_text().splitlines():
        fields = line.split()
        if fields[0] == "cpu":
            cpu = list(map(int, fields[1:9]))
        elif not fields[0].startswith("cpu"):
            break
    memory = {key.rstrip(":"): int(value) * 1024
              for key, value, *_ in map(str.split, Path("/proc/meminfo").read_text().splitlines())}
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    gpu_devices, gpu_tasks = measure("GPU 指标读取失败", gpu_reader, ([], None))
    queue = measure("Slurm 队列读取失败", lambda: queue_snapshot(users), None) if with_queue else None
    return {"observedAt": iso_now(), "monotonic": time.monotonic(), "bootId": boot_id,
            "clockTicks": CLOCK_TICKS, "bootTicks": int(time.clock_gettime(time.CLOCK_BOOTTIME) * CLOCK_TICKS), "cpuTicks": cpu, "cores": os.cpu_count(),
            "memory": {"totalBytes": memory["MemTotal"], "usedBytes": memory["MemTotal"] - memory["MemAvailable"]},
            "filesystems": measure("磁盘容量读取失败", filesystem_rows, []),
            "gpus": gpu_devices, "gpuProcesses": gpu_tasks,
            "users": users, "processes": measure("账户进程统计读取失败", lambda: processes(users), None),
            "disk": measure("账户磁盘采集结果读取失败",
                            lambda: json.loads(DISK_STATE.read_text()) if DISK_STATE.is_file() else None, None),
            "slurmConfSha256": measure("Slurm 配置读取失败",
                                        lambda: sha256(Path("/etc/slurm/slurm.conf").read_bytes()).hexdigest(),
                                        None),
            "warnings": warnings, "errors": errors, "queue": queue}


def stream():
    from nvml_probe import Nvml

    driver = None

    def read_gpu():
        nonlocal driver
        if driver is None:
            driver = Nvml()
        try:
            return driver.snapshot()
        except (RuntimeError, OSError):
            driver.close()
            driver = None
            raise

    try:
        for request in sys.stdin.buffer:
            if request != b"sample\n":
                raise ValueError("未知的采集指令")
            print(json.dumps(collect(False, read_gpu), ensure_ascii=True, separators=(",", ":")), flush=True)
    finally:
        if driver is not None:
            driver.close()


if __name__ == "__main__":
    if "--stream" in sys.argv:
        stream()
    else:
        print(json.dumps(collect("--queue" in sys.argv), ensure_ascii=True, separators=(",", ":")))
