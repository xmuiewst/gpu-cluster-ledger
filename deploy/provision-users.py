#!/usr/bin/python3

from datetime import datetime, timezone
import fcntl
import grp
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import tempfile


STATE = Path("/var/lib/gpu-ledger-provision/state.tsv")
EXCLUDED = Path("/etc/gpu-ledger-provision/excluded-users")
LOCK = Path("/run/lock/gpu-ledger-provision.lock")
SLURM_CONF = Path("/etc/slurm/slurm.conf")
JOB_SUBMIT = Path("/etc/slurm/job_submit.lua")
QUOTA_BYTES_KIB = 250 * 1024 * 1024
PARTITION_BEGIN = "# ---- BEGIN GPU LEDGER AUTO USERS ----"
PARTITION_END = "# ---- END GPU LEDGER AUTO USERS ----"
LUA_BEGIN = "    -- BEGIN GPU LEDGER AUTO USERS"
LUA_END = "    -- END GPU LEDGER AUTO USERS"
TARGET_NODE = os.environ.get("GPU_LEDGER_TARGET_NODE", "gpu-a")


def run(*args):
    result = subprocess.run(args, check=True, capture_output=True, text=True)
    if result.stdout:
        print(result.stdout.rstrip())
    if result.stderr:
        print(result.stderr.rstrip(), file=sys.stderr)


def atomic_write(path, text):
    metadata = path.stat()
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fchown(stream.fileno(), metadata.st_uid, metadata.st_gid)
            os.fchmod(stream.fileno(), metadata.st_mode & 0o777)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def load_state():
    if not STATE.is_file():
        raise RuntimeError(f"缺少账户基线文件：{STATE}")
    entries = []
    for line in STATE.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) < 2:
            raise RuntimeError(f"账户基线格式错误：{line}")
        entries.append({"uid": int(fields[0]), "name": fields[1],
                        "partition": fields[2] if len(fields) >= 3 else "baseline"})
    return entries


def write_state(records):
    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lines = ["# uid\tusername\tpartition\tprovisioned_at\n"]
    for record in records:
        lines.append(f"{record['uid']}\t{record['name']}\t{record['partition']}\t"
                     f"{record.get('created', created)}\n")
    atomic_write(STATE, "".join(lines))


def excluded_users():
    if not EXCLUDED.is_file():
        return set()
    return {line.strip() for line in EXCLUDED.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")}


def pending_users(state, excluded):
    users = []
    for entry in pwd.getpwall():
        if not 1000 <= entry.pw_uid < 60000:
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", entry.pw_name):
            continue
        if entry.pw_name == "scp_only" or entry.pw_name in excluded:
            continue
        if os.path.basename(entry.pw_shell) in {"nologin", "false"}:
            continue
        if (entry.pw_uid, entry.pw_name) in state:
            continue
        users.append(entry)
    return users


def stale_records(records, current, excluded):
    stale = []
    for record in records:
        if record["partition"] == "baseline":
            continue
        entry = current.get(record["uid"])
        if (entry is None or entry.pw_name != record["name"]
                or entry.pw_name in excluded
                or os.path.basename(entry.pw_shell) in {"nologin", "false"}):
            stale.append(record)
    return stale


def ensure_group_and_membership(uid, name):
    group = f"slurm_member_{uid}"
    try:
        grp.getgrnam(group)
    except KeyError:
        run("/usr/sbin/groupadd", "--system", group)
    run("/usr/sbin/usermod", "-a", "-G", group, name)
    return group


def ensure_quota(name):
    run("/usr/sbin/setquota", "-u", name, str(QUOTA_BYTES_KIB), str(QUOTA_BYTES_KIB),
        "0", "0", "/")


def add_partition(text, partition, group):
    begin = text.find(PARTITION_BEGIN)
    end = text.find(PARTITION_END)
    if begin < 0 or end < begin:
        raise RuntimeError("slurm.conf 缺少 GPU Ledger 自动用户标记")
    if re.search(rf"^PartitionName={re.escape(partition)}\s", text, re.MULTILINE):
        return text, False
    line = (f"PartitionName={partition} Nodes={TARGET_NODE} Default=NO AllowGroups={group} "
            "MaxNodes=1 DefaultTime=01:00:00 MaxTime=2-00:00:00 State=UP "
            "PriorityTier=20 GraceTime=120 OverSubscribe=EXCLUSIVE\n")
    return text[:end] + line + text[end:], True


def add_license(text, license_name):
    match = re.search(r"^Licenses=(.*)$", text, re.MULTILINE)
    if not match:
        raise RuntimeError("slurm.conf 缺少 Licenses 配置")
    values = [item.strip() for item in match.group(1).split(",") if item.strip()]
    if any(item.split(":", 1)[0] == license_name for item in values):
        return text, False
    values.append(f"{license_name}:2")
    replacement = "Licenses=" + ",".join(values)
    return text[:match.start()] + replacement + text[match.end():], True


def add_lua_policy(text, uid, name, partition, license_name):
    begin = text.find(LUA_BEGIN)
    end = text.find(LUA_END)
    if begin < 0 or end < begin:
        raise RuntimeError("job_submit.lua 缺少 GPU Ledger 自动用户标记")
    if re.search(rf"^\s*\[{uid}\]\s*=", text, re.MULTILINE):
        return text, False
    entry = (f"    [{uid}] = {{\n"
             f"        name = \"{name}\",\n"
             f"        partition = \"{partition}\",\n"
             f"        license = \"{license_name}\",\n"
             f"        max_gpus = 2,\n"
             f"    }},\n")
    return text[:end] + entry + text[end:], True


def remove_partition(text, partition):
    pattern = re.compile(rf"^PartitionName={re.escape(partition)}\s.*\n", re.MULTILINE)
    updated, count = pattern.subn("", text)
    return updated, bool(count)


def remove_license(text, license_name):
    match = re.search(r"^Licenses=(.*)$", text, re.MULTILINE)
    if not match:
        raise RuntimeError("slurm.conf 缺少 Licenses 配置")
    values = [item.strip() for item in match.group(1).split(",") if item.strip()]
    kept = [item for item in values if item.split(":", 1)[0] != license_name]
    if len(kept) == len(values):
        return text, False
    replacement = "Licenses=" + ",".join(kept)
    return text[:match.start()] + replacement + text[match.end():], True


def remove_lua_policy(text, uid):
    pattern = re.compile(
        rf"^    \[{uid}\] = \{{\n(?:        .*\n)*?    \}},\n",
        re.MULTILINE,
    )
    updated, count = pattern.subn("", text)
    return updated, bool(count)


def remove_group(uid):
    group = f"slurm_member_{uid}"
    try:
        grp.getgrnam(group)
        run("/usr/sbin/groupdel", group)
    except KeyError:
        pass


def clear_quota(uid):
    run("/usr/sbin/setquota", "-u", str(uid), "0", "0", "0", "0", "/")


def main():
    if os.geteuid() != 0:
        raise SystemExit("必须由 root 运行")
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = load_state()
        excluded = excluded_users()
        current = {entry.pw_uid: entry for entry in pwd.getpwall()}
        stale = stale_records(records, current, excluded)
        retained = [record for record in records if record not in stale]
        state_keys = {(record["uid"], record["name"]) for record in retained}
        users = pending_users(state_keys, excluded)
        if not users and not stale:
            return

        original_conf = SLURM_CONF.read_text()
        original_lua = JOB_SUBMIT.read_text()
        new_conf, new_lua = original_conf, original_lua
        prepared = []

        for record in stale:
            if record["partition"] != "baseline":
                clear_quota(record["uid"])
                remove_group(record["uid"])
                new_conf, _ = remove_license(new_conf, f"{record['partition']}_gpu")
                new_conf, _ = remove_partition(new_conf, record["partition"])
                new_lua, _ = remove_lua_policy(new_lua, record["uid"])
            print(f"已回收 {record['name']} (uid {record['uid']})")

        for entry in users:
            partition = f"member{entry.pw_uid}"
            license_name = f"member{entry.pw_uid}_gpu"
            group = ensure_group_and_membership(entry.pw_uid, entry.pw_name)
            ensure_quota(entry.pw_name)
            new_conf, _ = add_license(new_conf, license_name)
            new_conf, _ = add_partition(new_conf, partition, group)
            new_lua, _ = add_lua_policy(new_lua, entry.pw_uid, entry.pw_name, partition, license_name)
            prepared.append({"uid": entry.pw_uid, "name": entry.pw_name,
                             "partition": partition})

        config_changed = new_conf != original_conf
        lua_changed = new_lua != original_lua
        try:
            if config_changed:
                atomic_write(SLURM_CONF, new_conf)
            if lua_changed:
                atomic_write(JOB_SUBMIT, new_lua)
            if config_changed or lua_changed:
                run("/usr/bin/scontrol", "reconfigure")
        except Exception:
            if config_changed:
                atomic_write(SLURM_CONF, original_conf)
            if lua_changed:
                atomic_write(JOB_SUBMIT, original_lua)
            if config_changed or lua_changed:
                subprocess.run(("/usr/bin/scontrol", "reconfigure"),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            raise

        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for record in prepared:
            retained.append({**record, "created": created})
        if stale or prepared:
            write_state(retained)
        for record in prepared:
            uid, name, partition = record["uid"], record["name"], record["partition"]
            print(f"已自动开通 {name} (uid {uid})：partition={partition}, quota=250 GiB")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"GPU 台账新账户自动开通失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
