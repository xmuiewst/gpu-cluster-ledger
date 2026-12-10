import importlib.util
from collections import deque
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest

from collector import Collector, disk_accounts
from server import AUTH_ATTEMPTS, AUTH_IP_ATTEMPTS, AUTH_USER_ATTEMPTS, Server, authorized_admin_view


ROOT = Path(__file__).resolve().parents[1]


def load_provision_module():
    path = ROOT / "deploy" / "provision-users.py"
    spec = importlib.util.spec_from_file_location("gpu_ledger_provision", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MemberViewTests(unittest.TestCase):
    def test_unlimited_filesystem_quota_reports_volume_capacity(self):
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        raw = {
            "filesystems": [{"mount": "/", "totalBytes": 2_000_000}],
            "disk": {
                "observedAt": now,
                "accounts": {"gpu-ledger": {
                    "uid": 1000, "diskBytes": 1_000_000, "diskLimitBytes": 0,
                    "diskScope": "filesystem", "diskObservedAt": now,
                }},
                "warnings": [],
            },
        }
        accounts, warnings = disk_accounts(raw)
        self.assertEqual(accounts["gpu-ledger"]["diskCapacityBytes"], 2_000_000)
        self.assertEqual(warnings, [])

    def test_home_usage_without_quota_reports_volume_capacity(self):
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        raw = {
            "filesystems": [{"mount": "/", "totalBytes": 2_000_000}],
            "disk": {
                "observedAt": now,
                "accounts": {"researcher": {
                    "uid": 1001, "diskBytes": 16_384, "diskLimitBytes": None,
                    "diskScope": "home", "diskObservedAt": now,
                }},
                "warnings": [],
            },
        }
        accounts, _ = disk_accounts(raw)
        self.assertEqual(accounts["researcher"]["diskCapacityBytes"], 2_000_000)

    def test_member_only_receives_own_account_tasks_and_jobs(self):
        collector = Collector.__new__(Collector)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        gpus = [
            {"index": 0, "name": "V100", "utilization": 80, "memoryUsedBytes": 1,
             "memoryTotalBytes": 10, "temperatureC": 60, "powerWatts": 180},
            {"index": 1, "name": "V100", "utilization": 5, "memoryUsedBytes": 1,
             "memoryTotalBytes": 10, "temperatureC": 40, "powerWatts": 30},
        ]
        collector.latest = {"gpu-a": {
            "id": "gpu-a", "status": "online", "observedAt": now, "warnings": [],
            "cpu": {"cores": 12, "utilization": 25}, "memory": None, "filesystems": [],
            "gpus": gpus,
            "accounts": [{
                "name": "member1", "processCount": 1, "rssBytes": 100, "cpuPercent": 5,
                "gpuMemoryBytes": 1, "diskBytes": 20480, "diskLimitBytes": 268435456000,
                "diskCapacityBytes": 2014574526464,
                "diskScope": "filesystem", "diskObservedAt": now,
            }],
            "tasks": [
                {"type": "gpu", "account": "member1", "name": "own.py", "pid": 1,
                 "rssBytes": 100, "cpuPercent": 5, "gpuIndex": 0, "gpuMemoryBytes": 1,
                 "gpuUtilization": 80},
                {"type": "gpu", "account": "researcher", "name": "private.py", "pid": 2,
                 "rssBytes": 100, "cpuPercent": 5, "gpuIndex": 1, "gpuMemoryBytes": 1,
                 "gpuUtilization": 5},
            ],
        }}
        collector.queue = {"status": "online", "observedAt": now, "jobs": [
            {"id": "1", "account": "member1", "name": "own.py", "state": "RUNNING",
             "nodeList": "gpu-a", "gresDetail": ["gpu:1(IDX:0)"], "partition": "member132",
             "elapsed": "00:01:00"},
            {"id": "2", "account": "researcher", "name": "private.py", "state": "RUNNING",
             "nodeList": "gpu-a", "gresDetail": ["gpu:1(IDX:1)"], "partition": "researcher32",
             "elapsed": "00:01:00"},
        ]}

        node, queue = collector.member_view("member1", None)
        self.assertEqual([account["name"] for account in node["accounts"]], ["member1"])
        self.assertEqual([task["name"] for task in node["tasks"]], ["own.py"])
        self.assertEqual([job["account"] for job in queue["jobs"]], ["member1"])
        self.assertEqual(len(node["gpus"]), 2)
        self.assertEqual(node["accounts"][0]["diskLimitBytes"], 268435456000)
        self.assertEqual(node["accounts"][0]["diskCapacityBytes"], 2014574526464)


class ViewAuthorizationTests(unittest.TestCase):
    def test_admin_can_select_personal_or_admin(self):
        session = {"admin": True}
        self.assertTrue(authorized_admin_view(session, "admin"))
        self.assertFalse(authorized_admin_view(session, "personal"))

    def test_member_cannot_escalate_to_admin(self):
        session = {"admin": False}
        self.assertFalse(authorized_admin_view(session, "admin"))
        self.assertFalse(authorized_admin_view(session, "personal"))

    def test_unknown_scope_is_rejected(self):
        with self.assertRaises(ValueError):
            authorized_admin_view({"admin": True}, "all")


class AuthenticationLimitTests(unittest.TestCase):
    def setUp(self):
        self.server = Server.__new__(Server)
        self.server.auth_lock = threading.Lock()
        self.server.auth_attempts = {}

    def test_pair_limit(self):
        for _ in range(AUTH_ATTEMPTS):
            self.assertTrue(self.server.allow_auth_attempt("198.51.100.1", "alice"))
        self.assertFalse(self.server.allow_auth_attempt("198.51.100.1", "alice"))

    def test_ip_limit_across_usernames(self):
        for index in range(AUTH_IP_ATTEMPTS):
            self.assertTrue(self.server.allow_auth_attempt("198.51.100.2", f"user{index}"))
        self.assertFalse(self.server.allow_auth_attempt("198.51.100.2", "other"))

    def test_user_limit_across_ips(self):
        for index in range(AUTH_USER_ATTEMPTS):
            self.assertTrue(self.server.allow_auth_attempt(f"198.51.100.{index + 10}", "alice"))
        self.assertFalse(self.server.allow_auth_attempt("198.51.100.200", "alice"))


class HealthAndHistoryTests(unittest.TestCase):
    def test_health_reports_fresh_nodes_and_queue(self):
        collector = Collector.__new__(Collector)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        collector.ready = threading.Condition()
        collector.latest = {
            "gpu-a": {"status": "online", "observedAt": now, "warnings": [],
                     "slurmConfSha256": "abc", "filesystems": []},
            "gpu-b": {"status": "online", "observedAt": now, "warnings": [],
                     "slurmConfSha256": "abc", "filesystems": []},
        }
        collector.queue = {"status": "online", "observedAt": now}
        report = collector.health()
        self.assertEqual(report["status"], "ok")
        self.assertTrue(report["ready"])
        self.assertEqual(report["slurm"]["status"], "matched")

    def test_health_reports_slurm_config_mismatch(self):
        collector = Collector.__new__(Collector)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        collector.ready = threading.Condition()
        collector.latest = {
            "gpu-a": {"status": "online", "observedAt": now, "warnings": [],
                     "slurmConfSha256": "abc", "filesystems": []},
            "gpu-b": {"status": "online", "observedAt": now, "warnings": [],
                     "slurmConfSha256": "def", "filesystems": []},
        }
        collector.queue = {"status": "online", "observedAt": now}
        report = collector.health()
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["slurm"]["status"], "mismatch")

    def test_health_reports_disk_pressure(self):
        collector = Collector.__new__(Collector)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        collector.ready = threading.Condition()
        collector.latest = {
            "gpu-a": {"status": "online", "observedAt": now, "warnings": [],
                     "slurmConfSha256": "abc",
                     "filesystems": [{"mount": "/", "usedPct": 85, "availableBytes": 10 ** 12}]},
            "gpu-b": {"status": "online", "observedAt": now, "warnings": [],
                     "slurmConfSha256": "abc", "filesystems": []},
        }
        collector.queue = {"status": "online", "observedAt": now}
        report = collector.health()
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["storagePressure"][0]["node"], "gpu-a")

    def test_long_history_combines_memory_and_archive(self):
        collector = Collector.__new__(Collector)
        collector.ready = threading.Condition()
        collector.archive_dir = Path(tempfile.mkdtemp(prefix="gpu-ledger-history-test-"))
        timestamp = int(datetime.now(timezone.utc).timestamp())
        now = datetime.fromtimestamp(timestamp - timestamp % 120 + 60, timezone.utc)
        in_memory = {"at": now.isoformat(timespec="seconds"),
                     "cpuPct": 10, "memoryPct": 20, "gpuPct": 30}
        archived = {"at": (now - timedelta(seconds=10)).replace(microsecond=0).isoformat(timespec="seconds"),
                    "cpuPct": 20, "memoryPct": 30, "gpuPct": 40}
        collector.history = {"gpu-a": deque([in_memory])}
        day = now.date().isoformat()
        (collector.archive_dir / f"usage-{day}.jsonl").write_text(
            json.dumps({"node": "gpu-a", "point": archived}) + "\n")
        bucket, result = collector.history_range(24, {"gpu-a"})
        self.assertGreaterEqual(bucket, 60)
        self.assertEqual(len(result["gpu-a"]), 1)
        self.assertEqual(result["gpu-a"][0]["gpuPct"], 35.0)


class ProvisioningMutationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.provision = load_provision_module()

    def test_policy_add_and_remove_are_idempotent(self):
        conf = ("Licenses=old:2\n"
                "# ---- BEGIN GPU LEDGER AUTO USERS ----\n"
                "# ---- END GPU LEDGER AUTO USERS ----\n")
        conf, changed = self.provision.add_license(conf, "member1100_gpu")
        self.assertTrue(changed)
        conf, _ = self.provision.add_partition(conf, "member1100", "slurm_member_1100")
        self.assertIn("PartitionName=member1100 Nodes=gpu-a", conf)

        conf, changed = self.provision.remove_partition(conf, "member1100")
        self.assertTrue(changed)
        conf, changed = self.provision.remove_license(conf, "member1100_gpu")
        self.assertTrue(changed)
        self.assertEqual(conf, ("Licenses=old:2\n"
                                "# ---- BEGIN GPU LEDGER AUTO USERS ----\n"
                                "# ---- END GPU LEDGER AUTO USERS ----\n"))

    def test_lua_policy_add_and_remove(self):
        lua = ("local restricted_users = {\n"
               "    -- BEGIN GPU LEDGER AUTO USERS\n"
               "    -- END GPU LEDGER AUTO USERS\n"
               "}\n\nlocal function gpu_count(value)\nend\n")
        updated, changed = self.provision.add_lua_policy(
            lua, 1100, "alice", "member1100", "member1100_gpu")
        self.assertTrue(changed)
        self.assertIn("[1100]", updated)
        updated, same = self.provision.add_lua_policy(
            updated, 1100, "alice", "member1100", "member1100_gpu")
        self.assertFalse(same)
        updated, removed = self.provision.remove_lua_policy(updated, 1100)
        self.assertTrue(removed)
        self.assertNotIn("[1100]", updated)

    def test_stale_records_detect_delete_rename_exclusion_and_nologin(self):
        current = {
            1001: SimpleNamespace(pw_uid=1001, pw_name="keep", pw_shell="/bin/bash"),
            1002: SimpleNamespace(pw_uid=1002, pw_name="renamed", pw_shell="/bin/bash"),
            1003: SimpleNamespace(pw_uid=1003, pw_name="excluded", pw_shell="/bin/bash"),
            1004: SimpleNamespace(pw_uid=1004, pw_name="locked", pw_shell="/usr/sbin/nologin"),
        }
        records = [
            {"uid": 1001, "name": "keep", "partition": "member1001"},
            {"uid": 1002, "name": "oldname", "partition": "member1002"},
            {"uid": 1003, "name": "excluded", "partition": "member1003"},
            {"uid": 1004, "name": "locked", "partition": "member1004"},
            {"uid": 1005, "name": "deleted", "partition": "member1005"},
            {"uid": 1006, "name": "gpu-ledger", "partition": "baseline"},
        ]
        stale = self.provision.stale_records(records, current, {"excluded"})
        self.assertEqual([item["uid"] for item in stale], [1002, 1003, 1004, 1005])


if __name__ == "__main__":
    unittest.main()
