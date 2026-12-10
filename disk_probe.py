
import argparse
from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
import errno
import grp
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import tempfile
import time
from typing import NamedTuple


OUTPUT = Path("/var/lib/gpu-ledger-disk/usage.json")
HOME_TIMEOUT = 30
SCAN_BUDGET = 240


Q_GETFMT = 0x800004 << 8
Q_GETQUOTA = 0x800007 << 8
QIF_SPACE = 1 << 1
quotactl = ctypes.CDLL(None, use_errno=True).quotactl
quotactl.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
quotactl.restype = ctypes.c_int


class DiskQuota(ctypes.Structure):
    _fields_ = [
        ("bhardlimit", ctypes.c_uint64), ("bsoftlimit", ctypes.c_uint64),
        ("curspace", ctypes.c_uint64), ("ihardlimit", ctypes.c_uint64),
        ("isoftlimit", ctypes.c_uint64), ("curinodes", ctypes.c_uint64),
        ("btime", ctypes.c_uint64), ("itime", ctypes.c_uint64),
        ("valid", ctypes.c_uint32),
    ]


class Mount(NamedTuple):
    device: int
    fstype: str
    source: str


def iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def login_accounts():
    bounds = {"UID_MIN": 1000, "UID_MAX": 60000}
    for line in Path("/etc/login.defs").read_text().splitlines():
        fields = line.partition("#")[0].split()
        if len(fields) >= 2 and fields[0] in bounds:
            bounds[fields[0]] = int(fields[1])
    if not 0 <= bounds["UID_MIN"] <= bounds["UID_MAX"] < 2**32 - 1:
        raise ValueError("/etc/login.defs 的 UID 范围无效")
    return sorted((entry for entry in pwd.getpwall()
                   if bounds["UID_MIN"] <= entry.pw_uid <= bounds["UID_MAX"]
                   and entry.pw_name != "scp_only"),
                  key=lambda entry: (entry.pw_uid, entry.pw_name))


def mount_name(field):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), field)


def mount_table():
    mounts = {}
    with Path("/proc/self/mountinfo").open(encoding="utf-8", errors="surrogateescape") as stream:
        for line in stream:
            left, right = line.split(" - ", 1)
            _, _, device, _, target, *_ = left.split(" ")
            fstype, source, _ = right.split(" ", 2)
            major, minor = map(int, device.split(":"))
            mounts[Path(mount_name(target))] = Mount(os.makedev(major, minor), fstype, mount_name(source))
    return mounts


@contextmanager
def open_local_home(home, mounts):
    if home.anchor != "/" or home == Path("/") or ".." in home.parts:
        raise ValueError("主目录路径无效")


    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    path = Path("/")
    mount = mounts[path]
    fd = os.open(path, flags)
    try:
        for name in home.parts[1:]:
            path /= name
            mount = mounts.get(path, mount)
            if mount.fstype != "ext4":
                raise ValueError(f"已跳过 {mount.fstype} 挂载")
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if os.fstat(fd).st_dev != mount.device:
                raise ValueError("主目录挂载已变化")
        yield fd, mount
    finally:
        os.close(fd)


def read_quota(operation, mount, uid, result):
    if quotactl(operation, os.fsencode(mount.source), uid, ctypes.byref(result)) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def quota_enabled(mount):
    try:
        read_quota(Q_GETFMT, mount, 0, ctypes.c_uint32())
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        raise
    return True


def quota_bytes(mount, uid):
    record = DiskQuota()
    read_quota(Q_GETQUOTA, mount, uid, record)
    if not record.valid & QIF_SPACE:
        raise ValueError("内核配额缺少占用字节数")
    return record.curspace, record.bhardlimit * 1024


def home_bytes(home, fd, mounts, timeout):
    if timeout <= 0:
        raise ValueError(f"本轮主目录扫描达到 {SCAN_BUDGET} 秒上限")

    args = ["/usr/bin/ionice", "-c", "3", "/usr/bin/nice", "-n", "19",
            "/usr/bin/du", "-sx", "-B1", "-P"]
    for mountpoint in mounts:
        if home in mountpoint.parents:
            relative = "./" + str(mountpoint.relative_to(home))
            pattern = re.sub(r"([\\*?\[])", r"\\\1", relative)
            args.append(f"--exclude={pattern}")


    result = subprocess.run([*args, "--", "."], cwd=f"/proc/self/fd/{fd}", pass_fds=(fd,),
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            env={"LC_ALL": "C"}, timeout=timeout)
    if result.returncode:
        raise ValueError(f"du 退出码 {result.returncode}")
    size, separator, directory = result.stdout.partition(b"\t")
    if not separator or directory != b".\n" or not size.isdigit():
        raise ValueError("du 未返回有效的占用字节数")
    return int(size)


def collect():
    deadline = time.monotonic() + SCAN_BUDGET
    mounts = mount_table()
    has_quota = {}
    accounts = {}
    warnings = []
    users = login_accounts()
    for index, account in enumerate(users):
        uid, name, home = account.pw_uid, account.pw_name, Path(account.pw_dir)
        entry = {"uid": uid, "diskBytes": None, "diskLimitBytes": None,
                 "diskScope": None, "diskObservedAt": None}
        accounts[name] = entry
        stage = "检查主目录"
        try:
            with open_local_home(home, mounts) as (fd, mount):
                stage = "读取内核用户配额"
                if mount.device not in has_quota:
                    has_quota[mount.device] = quota_enabled(mount)
                if has_quota[mount.device]:
                    used, limit = quota_bytes(mount, uid)
                    scope = "filesystem"
                else:
                    stage = "扫描主目录"
                    remaining = deadline - time.monotonic()
                    timeout = min(HOME_TIMEOUT, remaining / (len(users) - index))
                    used, limit = home_bytes(home, fd, mounts, timeout), None
                    scope = "home"
                entry.update(diskBytes=used, diskLimitBytes=limit, diskScope=scope,
                             diskObservedAt=iso_now())
        except subprocess.TimeoutExpired as exc:
            warnings.append(f"{name}：扫描主目录超时（{exc.timeout:.0f} 秒）")
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) else str(exc)
            warnings.append(f"{name}：{stage}失败（{detail}）")

    return {"observedAt": iso_now(), "accounts": accounts, "warnings": warnings}


def write_atomic(path, payload, gid):
    directory = path.parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or directory.st_mode & 0o022:
        raise ValueError(f"输出目录必须由 root 拥有且禁止组和其他用户写入：{path.parent}")
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".usage-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fchown(stream.fileno(), 0, gid)
            os.fchmod(stream.fileno(), 0o640)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="采集账户磁盘占用并生成 JSON。")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stdout", action="store_true", help="输出到标准输出")
    mode.add_argument("--output", type=Path, choices=(OUTPUT,), help="以 root 身份写入报告")
    args = parser.parse_args()
    if args.output and os.geteuid() != 0:
        parser.error("--output 需要 root 权限，请用 --stdout 试运行")

    try:
        gid = grp.getgrnam("gpu-ledger").gr_gid if args.output else None
        payload = json.dumps(collect(), separators=(",", ":")) + "\n"
        if args.output:
            write_atomic(args.output, payload.encode("utf-8"), gid)
        else:
            print(payload, end="")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"磁盘报告采集或写入失败：{exc}\n")


if __name__ == "__main__":
    main()
