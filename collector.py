
from collections import deque
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import grp
import json
import logging
import math
import os
from pathlib import Path
import pwd
import re
import subprocess
import threading
import time

from probe import iso_now, queue_snapshot
from probe_transport import ProbeConnection, remote_source

NODES = tuple(node.strip() for node in os.environ.get("GPU_LEDGER_NODES", "gpu-a,gpu-b").split(",")
              if node.strip())
if len(NODES) < 2:
    raise ValueError("GPU_LEDGER_NODES must contain at least two node names")
SHARED_DATA_OWNER = os.environ.get("GPU_LEDGER_SHARED_DATA_OWNER", NODES[0])
ACTIVE_INTERVAL = 1
QUEUE_INTERVAL = 5
PROBE_RETRY = 5
IDLE_INTERVAL = 60
VIEW_WINDOW = 6
HISTORY_INTERVAL = 5
HISTORY_POINTS = 1440
HISTORY_FLUSH_INTERVAL = 60
HISTORY_RETENTION_DAYS = 5
DISK_MAX_AGE = 2 * 3600
LOG = logging.getLogger(__name__)


def empty_node(node):
    return {"id": node, "status": "pending", "observedAt": None, "warnings": [],
            "cpu": None, "memory": None, "filesystems": [], "gpus": [], "accounts": [], "tasks": [],
            "slurmConfSha256": None}


def cluster_queue(users):
    try:
        return queue_snapshot(users)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError) as exc:
        LOG.warning("Slurm 队列读取失败: %s", exc)
        return None


def process_load(current, previous):
    old = {p["pid"]: p for p in previous["processes"] or []} if previous else {}
    elapsed = current["monotonic"] - previous["monotonic"] if previous else 0
    if elapsed <= 0 or not previous or previous["processes"] is None:
        return {}
    denominator = elapsed * current["clockTicks"]
    usage = {}
    for p in current["processes"] or []:
        prior = old.get(p["pid"])
        if prior and p["started"] == prior["started"] and p["uid"] == prior["uid"]:
            delta = p["ticks"] - prior["ticks"]
        elif p["started"] >= previous["bootTicks"]:
            delta = p["ticks"]
        else:
            continue
        usage[p["pid"]] = round(100 * max(0, delta) / denominator, 1)
    return usage


def disk_accounts(raw):
    report = raw["disk"]
    if not report:
        return {}, ["逐账户磁盘采集器待启用"]
    try:
        age = datetime.now().astimezone().timestamp() - datetime.fromisoformat(report["observedAt"]).timestamp()
        if age > DISK_MAX_AGE:
            return {}, ["逐账户磁盘统计超过 2 小时未更新"]
        accounts = report["accounts"]
        root_capacity = next((disk.get("totalBytes") for disk in raw["filesystems"]
                              if disk.get("mount") == "/"), None)
        for account in accounts.values():
            if account.get("diskScope") in {"filesystem", "home"} and not account.get("diskCapacityBytes"):
                account["diskCapacityBytes"] = root_capacity
        return accounts, report["warnings"]
    except (KeyError, TypeError, ValueError) as exc:
        LOG.warning("逐账户磁盘统计格式无效: %s", exc)
        return {}, ["逐账户磁盘统计格式无效"]


def normalize(node, raw, previous):
    if previous and previous["bootId"] != raw["bootId"]:
        previous = None
    cpu = {"cores": raw["cores"], "utilization": None}
    if previous:
        delta = [a - b for a, b in zip(raw["cpuTicks"], previous["cpuTicks"])]
        ticks = sum(delta)
        if ticks > 0:
            busy = ticks - delta[3] - delta[4]
            cpu["utilization"] = round(100 * max(0, min(busy, ticks)) / ticks, 1)

    rows = raw["processes"]
    gpu_rows = raw["gpuProcesses"]
    loads = process_load(raw, previous)
    disks, disk_warnings = disk_accounts(raw)
    warnings = [*raw["warnings"], *disk_warnings]
    users = {}
    ranked = {}
    for key, item in raw["users"].items():
        uid = int(key)
        name = item["name"]
        disk = disks.get(name, {})
        if disk.get("uid") != uid:
            disk = {}
        users[uid] = {"name": name, "processCount": 0 if rows is not None else None,
                      "rssBytes": 0 if rows is not None else None,
                      "cpuPercent": 0 if previous and previous["processes"] is not None and rows is not None else None,
                      "gpuMemoryBytes": 0 if gpu_rows is not None and rows is not None else None,
                      "diskBytes": disk.get("diskBytes"), "diskLimitBytes": disk.get("diskLimitBytes"),
                      "diskCapacityBytes": disk.get("diskCapacityBytes"),
                      "diskScope": disk.get("diskScope"),
                      "diskObservedAt": disk.get("diskObservedAt")}
        ranked[uid] = []

    known = {p["pid"]: p for p in rows or []}
    gpu_pids = set()
    tasks = []
    for process in gpu_rows or []:
        p = known.get(process["pid"])
        if not p:
            continue
        user = users[p["uid"]]
        gpu_pids.add(p["pid"])
        vram = process["memoryBytes"]
        if vram is None:
            user["gpuMemoryBytes"] = None
        elif user["gpuMemoryBytes"] is not None:
            user["gpuMemoryBytes"] += vram
        tasks.append({"type": "gpu", "account": user["name"], "name": p["name"], "pid": p["pid"],
                      "rssBytes": p["rssBytes"], "cpuPercent": loads.get(p["pid"]), "gpuIndex": process["index"],
                      "gpuMemoryBytes": vram, "gpuUtilization": process["smPct"]})

    for p in rows or []:
        uid, pid = p["uid"], p["pid"]
        user = users[uid]
        user["processCount"] += 1
        user["rssBytes"] += p["rssBytes"]
        load = loads.get(pid)
        if load is not None and user["cpuPercent"] is not None:
            user["cpuPercent"] += load
        if pid not in gpu_pids:
            ranked[uid].append({"type": "process", "account": user["name"], "name": p["name"], "pid": pid,
                                "rssBytes": p["rssBytes"], "cpuPercent": load, "gpuIndex": None,
                                "gpuMemoryBytes": None, "gpuUtilization": None})

    tasks.sort(key=lambda p: (p["gpuMemoryBytes"] or 0, p["cpuPercent"] or 0), reverse=True)
    for candidates in ranked.values():
        candidates.sort(key=lambda p: (p["cpuPercent"] or 0, p["rssBytes"]), reverse=True)
        tasks.extend(candidates[:5])
    for user in users.values():
        if user["cpuPercent"] is not None:
            user["cpuPercent"] = round(user["cpuPercent"], 1)

    return {"id": node, "status": "degraded" if raw["warnings"] else "online", "observedAt": raw["observedAt"],
            "warnings": warnings, "cpu": cpu, "memory": raw["memory"], "filesystems": raw["filesystems"],
            "gpus": raw["gpus"], "accounts": sorted(users.values(), key=lambda user: user["name"].casefold()),
            "tasks": tasks, "slurmConfSha256": raw.get("slurmConfSha256")}


def trend_point(at, node):
    memory = node["memory"]
    gpu = [g["utilization"] for g in node["gpus"] if g["utilization"] is not None]
    if node["status"] == "offline":
        return {"at": at, "cpuPct": None, "memoryPct": None, "gpuPct": None}
    return {"at": at, "cpuPct": node["cpu"]["utilization"],
            "memoryPct": round(100 * memory["usedBytes"] / memory["totalBytes"], 1),
            "gpuPct": round(sum(gpu) / len(gpu), 1) if gpu else None}


def job_nodes(value):
    nodes = set()
    for part in (value or "").split(","):
        part = part.strip()
        match = re.fullmatch(r"([A-Za-z]+)\[([0-9,-]+)\]", part)
        if not match:
            if part in NODES:
                nodes.add(part)
            continue
        prefix, spec = match.groups()
        for item in spec.split(","):
            bounds = item.split("-", 1)
            try:
                start = int(bounds[0])
                end = int(bounds[1]) if len(bounds) == 2 else start
            except ValueError:
                continue
            for index in range(start, end + 1):
                node = f"{prefix}{index:02d}"
                if node in NODES:
                    nodes.add(node)
    return nodes


@lru_cache(maxsize=4)
def slurm_partitions(mtime_ns, size):
    partitions = []
    for line in Path("/etc/slurm/slurm.conf").read_text().splitlines():
        line = line.partition("#")[0]
        fields = dict(token.split("=", 1) for token in line.split() if "=" in token)
        if "PartitionName" not in fields:
            continue
        allowed = frozenset(group for group in fields.get("AllowGroups", "").split(",") if group)
        partitions.append((allowed, tuple(sorted(job_nodes(fields.get("Nodes", ""))))))
    return tuple(partitions)


def partition_nodes(username):
    account = pwd.getpwnam(username)
    groups = {grp.getgrgid(gid).gr_name
              for gid in os.getgrouplist(username, account.pw_gid)}
    nodes = set()
    metadata = Path("/etc/slurm/slurm.conf").stat()
    for allowed, partition_nodes_list in slurm_partitions(metadata.st_mtime_ns, metadata.st_size):
        if allowed and groups.isdisjoint(allowed):
            continue
        nodes.update(partition_nodes_list)
    return nodes


def job_gpu_indices(job):
    indices = set()
    for detail in job.get("gresDetail", []):
        for group in re.findall(r"IDX:([0-9,-]+)", detail):
            for item in group.split(","):
                bounds = item.split("-", 1)
                try:
                    start = int(bounds[0])
                    end = int(bounds[1]) if len(bounds) == 2 else start
                except ValueError:
                    continue
                indices.update(range(start, end + 1))
    return indices


def member_point(at, node, account):
    cpu = account["cpuPercent"]
    rss = account["rssBytes"]
    memory_total = (node["memory"] or {}).get("totalBytes")
    return {
        "at": at,
        "cpuPct": min(100, cpu) if cpu is not None else None,
        "memoryPct": round(100 * rss / memory_total, 1) if rss is not None and memory_total else None,
    }


class Collector:
    def __init__(self, state_dir):
        self.legacy_file = state_dir / "history.json"
        self.archive_dir = state_dir / "history"
        self.archive_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.prune_archives()
        try:
            cached = json.loads(self.legacy_file.read_text())
        except FileNotFoundError:
            cached = {}
        except (ValueError, OSError) as exc:
            LOG.warning("历史记录读取失败: %s", exc)
            cached = {}
        cutoff = datetime.now(timezone.utc) - timedelta(hours=2)
        restored = {node: {} for node in NODES}
        for node in NODES:
            for point in cached.get(node, []):
                try:
                    if datetime.fromisoformat(point["at"]) >= cutoff:
                        restored[node][point["at"]] = point
                except (KeyError, TypeError, ValueError):
                    continue
        for path in sorted(self.archive_dir.glob("usage-*.jsonl"))[-2:]:
            try:
                with path.open() as stream:
                    for line in stream:
                        record = json.loads(line)
                        node, point = record["node"], record["point"]
                        if node in restored and datetime.fromisoformat(point["at"]) >= cutoff:
                            restored[node][point["at"]] = point
            except (OSError, ValueError, KeyError, TypeError) as exc:
                LOG.warning("历史归档读取失败 %s: %s", path, exc)
        self.history = {
            node: deque((restored[node][at] for at in sorted(restored[node])), maxlen=HISTORY_POINTS)
            for node in NODES
        }
        self.member_history = {}
        self.latest = {node: empty_node(node) for node in NODES}
        self.users = {}
        self.queue = {"status": "pending", "observedAt": None, "jobs": []}
        self.ready = threading.Condition()
        self.last_view = -float("inf")
        self.archive_pending = []
        self.last_history_flush = time.monotonic()

    def prune_archives(self):
        cutoff = datetime.now().date() - timedelta(days=HISTORY_RETENTION_DAYS)
        candidates = list(self.archive_dir.glob("usage-*.jsonl"))
        if self.legacy_file.exists() and datetime.fromtimestamp(
                self.legacy_file.stat().st_mtime).date() <= cutoff:
            candidates.append(self.legacy_file)
        for path in candidates:
            try:
                for prefix in ("usage-", "history-"):
                    if path.stem.startswith(prefix):
                        archive_day = date.fromisoformat(path.stem.removeprefix(prefix))
                        break
                else:
                    if path == self.legacy_file:
                        archive_day = cutoff
                    else:
                        continue
                if archive_day <= cutoff:
                    path.unlink()
            except (OSError, ValueError) as exc:
                LOG.warning("历史归档清理失败 %s: %s", path, exc)

    def member_history_series(self, username, history_since, visible_nodes):
        since = history_since.get("my-resources", "") if isinstance(history_since, dict) else ""
        buckets = {}
        for node in sorted(visible_nodes):
            for point in self.member_history.get((node, username), ()):
                if since and point["at"] <= since:
                    continue
                bucket = int(datetime.fromisoformat(point["at"]).timestamp() // HISTORY_INTERVAL)
                current = buckets.setdefault(bucket, {"at": point["at"], "cpu": [], "memory": [], "gpu": []})
                current["at"] = max(current["at"], point["at"])
                if point["cpuPct"] is not None:
                    current["cpu"].append(point["cpuPct"])
                if point["memoryPct"] is not None:
                    current["memory"].append(point["memoryPct"])
            for point in self.history.get(node, ()):
                if since and point["at"] <= since:
                    continue
                bucket = int(datetime.fromisoformat(point["at"]).timestamp() // HISTORY_INTERVAL)
                current = buckets.setdefault(bucket, {"at": point["at"], "cpu": [], "memory": [], "gpu": []})
                current["at"] = max(current["at"], point["at"])
                if point["gpuPct"] is not None:
                    current["gpu"].append(point["gpuPct"])
        points = [
            {"at": point["at"],
             "cpuPct": min(100, round(sum(point["cpu"]), 1)) if point["cpu"] else None,
             "memoryPct": round(sum(point["memory"]), 1) if point["memory"] else None,
             "gpuPct": round(sum(point["gpu"]) / len(point["gpu"]), 1) if point["gpu"] else None}
            for point in (buckets[key] for key in sorted(buckets))
        ]
        return points[-HISTORY_POINTS:]

    def health(self):
        now = datetime.now(timezone.utc)

        def age(point):
            try:
                return max(0, int((now - datetime.fromisoformat(point["observedAt"])).total_seconds()))
            except (KeyError, TypeError, ValueError):
                return None

        with self.ready:
            nodes = {
                name: {
                    "status": node["status"],
                    "dataAgeSeconds": age(node),
                    "warnings": node["warnings"],
                    "diskUsage": [
                        {"mount": disk.get("mount"), "usedPct": disk.get("usedPct"),
                         "availableBytes": disk.get("availableBytes")}
                        for disk in node["filesystems"]
                    ],
                }
                for name, node in self.latest.items()
            }
            queue = {
                "status": self.queue["status"],
                "dataAgeSeconds": age(self.queue),
            }
            slurm_hashes = {name: node.get("slurmConfSha256") for name, node in self.latest.items()}

        core_ready = all(
            item["status"] in {"online", "degraded"}
            and item["dataAgeSeconds"] is not None
            and item["dataAgeSeconds"] <= 3 * IDLE_INTERVAL
            for item in nodes.values()
        )
        queue_ready = (queue["status"] == "online" and queue["dataAgeSeconds"] is not None
                       and queue["dataAgeSeconds"] <= 3 * QUEUE_INTERVAL)
        slurm_matched = all(slurm_hashes.values()) and len(set(slurm_hashes.values())) == 1
        disk_pressure = [
            {"node": name, **disk}
            for name, item in nodes.items() for disk in item["diskUsage"]
            if (disk["usedPct"] is not None and disk["usedPct"] >= 80)
            or (disk["availableBytes"] is not None and disk["availableBytes"] < 20 * 1024 ** 3)
        ]
        degraded = (not core_ready or not queue_ready or not slurm_matched or bool(disk_pressure)
                    or any(item["status"] == "degraded" or item["warnings"] for item in nodes.values()))
        return {
            "status": "ok" if core_ready and queue_ready and not degraded
            else "degraded" if core_ready else "unavailable",
            "ready": core_ready,
            "observedAt": iso_now(),
            "nodes": nodes,
            "queue": queue,
            "slurm": {"status": "matched" if slurm_matched else "mismatch", "hashes": slurm_hashes},
            "storagePressure": disk_pressure,
        }

    def history_range(self, hours, nodes):
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        bucket_seconds = max(HISTORY_INTERVAL, math.ceil(hours * 3600 / 720 / 60) * 60)
        buckets = {node: {} for node in nodes}
        seen = {node: set() for node in nodes}

        def accumulate(node, point):
            try:
                at = datetime.fromisoformat(point["at"])
            except (KeyError, TypeError, ValueError):
                return
            if at < start or point["at"] in seen[node]:
                return
            seen[node].add(point["at"])
            bucket = int(at.timestamp() // bucket_seconds)
            values = buckets[node].setdefault(
                bucket, {"at": point["at"], "cpu": [], "memory": [], "gpu": []})
            values["at"] = max(values["at"], point["at"])
            for source, target in (("cpuPct", "cpu"), ("memoryPct", "memory"), ("gpuPct", "gpu")):
                if point.get(source) is not None:
                    values[target].append(point[source])

        with self.ready:
            for node in nodes:
                for point in self.history.get(node, ()):
                    accumulate(node, point)

        file_count = max(2, math.ceil(hours / 24) + 1)
        for path in sorted(self.archive_dir.glob("usage-*.jsonl"))[-file_count:]:
            try:
                with path.open() as stream:
                    for line in stream:
                        try:
                            record = json.loads(line)
                            node = record["node"]
                            point = record["point"]
                            if node in buckets:
                                accumulate(node, point)
                        except (KeyError, TypeError, ValueError):
                            continue
            except OSError as exc:
                LOG.warning("历史归档读取失败 %s: %s", path, exc)

        result = {}
        result = {}
        for node, node_buckets in buckets.items():
            result[node] = [
                {"at": values["at"],
                 "cpuPct": round(sum(values["cpu"]) / len(values["cpu"]), 1) if values["cpu"] else None,
                 "memoryPct": round(sum(values["memory"]) / len(values["memory"]), 1)
                 if values["memory"] else None,
                 "gpuPct": round(sum(values["gpu"]) / len(values["gpu"]), 1) if values["gpu"] else None}
                for _, values in sorted(node_buckets.items())
            ]
        return bucket_seconds, result

    def member_view(self, username, history_since):
        own_jobs = [job for job in self.queue["jobs"] if job["account"] == username]
        allocated_gpus = set()
        occupied_gpus = set()
        active_gpus = set()
        permission_warning = None
        try:
            visible_nodes = partition_nodes(username)
        except (KeyError, OSError) as exc:
            visible_nodes = set()
            permission_warning = f"Slurm 分区权限读取失败（{exc}）"
        for node_name, node in self.latest.items():
            for task in node["tasks"]:
                if task["type"] != "gpu" or task["gpuIndex"] is None:
                    continue
                key = (node_name, int(task["gpuIndex"]))
                active_gpus.add(key)
                if task["account"] == username:
                    allocated_gpus.add(key)
                    visible_nodes.add(node_name)
        for job in own_jobs:
            if job["state"] == "PENDING":
                continue
            nodes = job_nodes(job.get("nodeList"))
            visible_nodes.update(nodes)
            for node in nodes:
                for index in job_gpu_indices(job):
                    allocated_gpus.add((node, index))
        for job in self.queue["jobs"]:
            if job["state"] == "PENDING":
                continue
            for node in job_nodes(job.get("nodeList")):
                for index in job_gpu_indices(job):
                    occupied_gpus.add((node, index))

        gpus = []
        tasks = []
        accounts = []
        observed = []
        statuses = []
        for node_name, node in self.latest.items():
            for gpu in node["gpus"]:
                key = (node_name, gpu["index"])
                if node_name in visible_nodes:
                    gpus.append({**gpu, "node": node_name,
                                 "allocated": key in allocated_gpus,
                                 "occupied": key in occupied_gpus,
                                 "active": key in active_gpus})
            for task in node["tasks"]:
                if task["account"] != username:
                    continue
                item = dict(task)
                item["node"] = node_name
                tasks.append(item)
            own = [account for account in node["accounts"] if account["name"] == username]
            if own:
                accounts.extend(own)
                if node["observedAt"]:
                    observed.append(node["observedAt"])
                statuses.append(node["status"])

        account = {
            "name": username,
            "processCount": sum(item["processCount"] or 0 for item in accounts) if accounts else 0,
            "rssBytes": sum(item["rssBytes"] or 0 for item in accounts) if accounts else 0,
            "cpuPercent": round(sum(item["cpuPercent"] or 0 for item in accounts), 1) if accounts else 0,
            "gpuMemoryBytes": sum(item["gpuMemoryBytes"] or 0 for item in accounts) if accounts else 0,
            "diskBytes": max((item["diskBytes"] or 0 for item in accounts), default=None) or None,
            "diskLimitBytes": max((item["diskLimitBytes"] or 0 for item in accounts), default=None) or None,
            "diskCapacityBytes": max((item.get("diskCapacityBytes") or 0 for item in accounts),
                                     default=None) or None,
            "diskScope": next((item["diskScope"] for item in accounts if item["diskScope"]), None),
            "diskObservedAt": max((item["diskObservedAt"] for item in accounts
                                   if item["diskObservedAt"]), default=None),
        }
        status = ("offline" if statuses and all(value == "offline" for value in statuses)
                  else "degraded" if "degraded" in statuses or "offline" in statuses
                  else "pending" if statuses and all(value == "pending" for value in statuses)
                  else "online" if statuses else "pending")
        jobs = []
        for job in own_jobs:
            jobs.append({
                "id": job["id"], "account": username, "name": job["name"], "state": job["state"],
                "partition": job["partition"], "elapsed": job["elapsed"],
                "queuePosition": job.get("queuePosition"),
                "stateReason": job.get("stateReason", ""),
                "tresAlloc": job.get("tresAlloc", ""),
                "gpuCount": len(job_gpu_indices(job)),
            })
        history = (self.member_history_series(username, history_since, visible_nodes)
                   if history_since is not None else [])
        node = {
            "id": "my-resources", "status": status, "observedAt": max(observed, default=None),
            "warnings": [permission_warning] if permission_warning else [],
            "cpu": {"cores": None, "utilization": account["cpuPercent"]},
            "memory": None, "filesystems": [], "gpus": gpus,
            "accounts": [account], "tasks": tasks, "history": history,
        }
        queue = {"status": self.queue["status"], "observedAt": self.queue.get("observedAt"),
                 "jobs": sorted(jobs, key=lambda job: (job["state"] == "PENDING", job["id"]))}
        return node, queue

    def view(self, history_since=None, username=None, admin=True):
        with self.ready:
            now = time.monotonic()
            was_active = now - self.last_view < VIEW_WINDOW
            self.last_view = now
            if not was_active:
                self.ready.notify_all()
            if not admin and username:
                member_node, member_queue = self.member_view(username, history_since)
                return {"apiVersion": 1, "now": iso_now(), "intervalSeconds": ACTIVE_INTERVAL,
                        "idleIntervalSeconds": IDLE_INTERVAL, "historyIntervalSeconds": HISTORY_INTERVAL,
                        "queueIntervalSeconds": QUEUE_INTERVAL,
                        "historyRetentionDays": HISTORY_RETENTION_DAYS,
                        "viewer": {"username": username, "admin": False},
                        "nodes": [member_node], "queue": member_queue}
            nodes = []
            for name in NODES:
                points = []
                if history_since is not None:
                    points = list(self.history[name])
                    since = history_since.get(name, "") if isinstance(history_since, dict) else history_since
                    if since:
                        points = [point for point in points if point["at"] > since]
                nodes.append({**self.latest[name], "history": points})
            queue = self.queue
        owner = nodes[0]["filesystems"]
        reference = next((disk for disk in owner if disk["mount"] == "/data"), None)
        if reference is None:
            reference = next((disk for disk in owner if disk["mount"] == "/"), {})
        nodes[1]["filesystems"] = [{**reference, **disk} if disk["sharedFrom"] == SHARED_DATA_OWNER else disk
                                   for disk in nodes[1]["filesystems"]]
        return {"apiVersion": 1, "now": iso_now(), "intervalSeconds": ACTIVE_INTERVAL,
                "idleIntervalSeconds": IDLE_INTERVAL,
                "historyIntervalSeconds": HISTORY_INTERVAL, "queueIntervalSeconds": QUEUE_INTERVAL,
                "historyRetentionDays": HISTORY_RETENTION_DAYS,
                "viewer": {"username": username, "admin": True},
                "nodes": nodes, "queue": queue}

    def next_poll(self, last_started, active_interval, connection=None):
        with self.ready:
            while True:
                now = time.monotonic()
                lease_ends = self.last_view + VIEW_WINDOW
                active = now < lease_ends
                if not active and connection and connection.child is not None:

                    return None
                due = last_started + (active_interval if active else IDLE_INTERVAL)
                if due <= now:
                    return now
                self.ready.wait((min(lease_ends, due) if active else due) - now)

    def publish(self, node, data, users):
        at = data["observedAt"] if data["status"] != "offline" else iso_now()
        bucket = int(datetime.fromisoformat(at).timestamp() // HISTORY_INTERVAL)
        with self.ready:
            self.latest[node] = data
            if users is not None:
                self.users[node] = users
            series = self.history[node]
            if series and int(datetime.fromisoformat(series[-1]["at"]).timestamp() // HISTORY_INTERVAL) >= bucket:
                return
            cutoff = datetime.now(timezone.utc) - timedelta(hours=2)
            while series and datetime.fromisoformat(series[0]["at"]) < cutoff:
                series.popleft()
            point = trend_point(at, data)
            series.append(point)
            self.archive_pending.append((node, point))
            current_accounts = {account["name"] for account in data["accounts"]}
            for key in list(self.member_history):
                if key[0] == node and key[1] not in current_accounts:
                    self.member_history.pop(key, None)
            for account in data["accounts"]:
                member_key = (node, account["name"])
                member_series = self.member_history.setdefault(member_key, deque(maxlen=HISTORY_POINTS))
                if member_series and int(datetime.fromisoformat(
                        member_series[-1]["at"]).timestamp() // HISTORY_INTERVAL) >= bucket:
                    continue
                member_series.append(member_point(at, data, account))

    def flush_history(self):
        with self.ready:
            if not self.archive_pending or time.monotonic() - self.last_history_flush < HISTORY_FLUSH_INTERVAL:
                return
            pending, self.archive_pending = self.archive_pending, []
            self.last_history_flush = time.monotonic()
        grouped = {}
        for node, point in pending:
            day = datetime.fromisoformat(point["at"]).astimezone().date()
            grouped.setdefault(day, []).append({"node": node, "point": point})
        try:
            for day, records in grouped.items():
                path = self.archive_dir / f"usage-{day.isoformat()}.jsonl"
                with path.open("a") as stream:
                    for record in records:
                        stream.write(json.dumps(record, separators=(",", ":")) + "\n")
        except OSError as exc:
            LOG.warning("历史记录写入失败: %s", exc)
            with self.ready:
                self.archive_pending[:0] = pending
            return
        self.prune_archives()

    def sample_node(self, node, source):
        connection = ProbeConnection(node, source)
        previous = None
        last_started = -float("inf")
        last_error = ()
        failed = False
        while True:
            now = self.next_poll(last_started, PROBE_RETRY if failed else ACTIVE_INTERVAL, connection)
            if now is None:
                connection.close()
                continue
            last_started = now
            try:
                raw = connection.sample()
                data = normalize(node, raw, previous)
                previous = raw
                seen = raw["users"]
                error = tuple(raw["errors"])
                failed = False
            except (subprocess.SubprocessError, OSError, EOFError, ValueError, KeyError, TypeError) as exc:
                connection.close()
                data = {**self.latest[node], "status": "offline",
                        "warnings": [f"暂时无法读取 {node}，保留最后一次采样"]}
                previous, seen, failed = None, None, True
                error = (f"{type(exc).__name__}: {exc}",)
            if error != last_error:
                if error:
                    LOG.warning("%s %s", node, " | ".join(error))
                else:
                    LOG.info("%s 采集恢复", node)
                last_error = error
            self.publish(node, data, seen)

    def run(self):
        source = remote_source()
        for node in NODES:
            threading.Thread(target=self.sample_node, args=(node, source),
                             name=f"ledger-{node}", daemon=True).start()
        last_started = -float("inf")
        while True:
            last_started = self.next_poll(last_started, QUEUE_INTERVAL)
            with self.ready:

                users = {int(uid): user for node in reversed(NODES)
                         for uid, user in self.users.get(node, {}).items()}
            if not users:
                self.flush_history()
                last_started = -float("inf")
                time.sleep(0.1)
                continue
            queue = cluster_queue(users)
            if queue is None:
                queue = {**self.queue, "status": "offline"}
            with self.ready:
                self.queue = queue
            self.flush_history()
