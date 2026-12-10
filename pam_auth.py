
import os
import pwd
import re
import subprocess
import sys

SERVICE_USER = os.environ.get("GPU_LEDGER_SERVICE_USER", "").strip()
MAX_PASSWORD_BYTES = 512
MAX_USERNAME_BYTES = 64


def local_user(username):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", username):
        return None
    try:
        entry = pwd.getpwnam(username)
    except KeyError:
        return None
    if not 1000 <= entry.pw_uid < 60000 or username == "scp_only":
        return None
    if os.path.basename(entry.pw_shell) in {"nologin", "false"}:
        return None
    return entry


def main():
    current_user = pwd.getpwuid(os.getuid()).pw_name
    if SERVICE_USER and current_user != SERVICE_USER:
        raise RuntimeError(f"台账认证服务需要以 {SERVICE_USER} 运行")
    username_bytes, separator, password = sys.stdin.buffer.read(
        MAX_USERNAME_BYTES + MAX_PASSWORD_BYTES + 1).partition(b"\0")
    if not separator or not 0 < len(password) <= MAX_PASSWORD_BYTES:
        sys.stdout.buffer.write(b"N")
        return
    try:
        username = username_bytes.decode("ascii")
    except UnicodeDecodeError:
        sys.stdout.buffer.write(b"N")
        return
    if local_user(username) is None:
        sys.stdout.buffer.write(b"N")
        return
    environment = {"LC_ALL": "C", "LANG": "C", "TERM": "dumb"}
    try:
        result = subprocess.run(
            ["/usr/bin/su", "-s", "/bin/true", username, "-c", "true"],
            input=password + b"\n", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=environment, timeout=7,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"系统账户认证失败: {exc}", file=sys.stderr)
        sys.stdout.buffer.write(b"E")
        return
    sys.stdout.buffer.write(b"Y" if result.returncode == 0 else b"N")


if __name__ == "__main__":
    main()
