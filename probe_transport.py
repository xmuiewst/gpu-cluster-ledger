
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import time

ROOT = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("GPU_LEDGER_CONFIG", Path.home() / ".config/gpu-ledger"))
LOCAL_NODE = os.environ.get("GPU_LEDGER_LOCAL_NODE", "gpu-a")
REMOTE_NODE = os.environ.get("GPU_LEDGER_REMOTE_NODE", "gpu-b")
PROBE_KEY = Path(os.environ.get("GPU_LEDGER_REMOTE_KEY", CONFIG / "node-b_probe"))
PROBE_KNOWN_HOSTS = Path(os.environ.get(
    "GPU_LEDGER_REMOTE_KNOWN_HOSTS", CONFIG / "node-b_known_hosts"))
SSH_BIND = os.environ.get("GPU_LEDGER_REMOTE_BIND", "192.0.2.11")
SSH_HOST = os.environ.get("GPU_LEDGER_REMOTE_HOST", "192.0.2.12")
SSH_USER = os.environ.get("GPU_LEDGER_REMOTE_USER", "gpu-ledger")
SSH_ALIAS = os.environ.get("GPU_LEDGER_REMOTE_ALIAS", REMOTE_NODE)
BOOTSTRAP = ("import sys; stream = sys.stdin.buffer; "
             "source = stream.read(int(stream.readline())); "
             "exec(compile(source, 'gpu-ledger-probe', 'exec'))")
SSH = ("/usr/bin/ssh", "-F", "/dev/null", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
       "-o", "StrictHostKeyChecking=yes", "-o", f"HostKeyAlias={SSH_ALIAS}", "-o", "ClearAllForwardings=yes",
       "-o", "ForwardAgent=no", "-o", "IdentitiesOnly=yes", "-i", str(PROBE_KEY),
       "-o", f"UserKnownHostsFile={PROBE_KNOWN_HOSTS}", "-o", "GlobalKnownHostsFile=/dev/null",
       "-o", "ServerAliveInterval=5",
       "-o", "ServerAliveCountMax=2", "-b", SSH_BIND, "-l", SSH_USER, SSH_HOST,
       "/usr/bin/nice", "-n", "10", "/usr/bin/python3", "-Bu", "-c", shlex.quote(BOOTSTRAP), "--stream")


def remote_source():
    probe = (ROOT / "probe.py").read_text()
    nvml = (ROOT / "nvml_probe.py").read_text()

    return ("import sys, types\n"
            "nvml = types.ModuleType('nvml_probe')\n"
            "sys.modules['nvml_probe'] = nvml\n"
            f"exec(compile({nvml!r}, 'nvml_probe.py', 'exec'), nvml.__dict__)\n"
            f"exec(compile({probe!r}, 'probe.py', 'exec'))\n").encode()


class ProbeConnection:
    def __init__(self, node, source):
        self.node = node
        self.source = source
        self.child = None
        self.buffer = bytearray()

    def sample(self):
        cold = self.child is None
        if cold:
            local = ("/usr/bin/python3", "-Bu", str(ROOT / "probe.py"), "--stream")
            self.child = subprocess.Popen(local if self.node == LOCAL_NODE else SSH,
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            if self.node != LOCAL_NODE:
                self.child.stdin.write(f"{len(self.source)}\n".encode() + self.source)
        self.child.stdin.write(b"sample\n")
        self.child.stdin.flush()
        deadline = time.monotonic() + (14 if cold else 4)
        fd = self.child.stdout.fileno()
        while (end := self.buffer.find(b"\n")) < 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                raise TimeoutError(f"{self.node} 采集回应超时")
            data = os.read(fd, 65536)
            if not data:
                raise EOFError(f"{self.node} 采集通道已关闭（退出码 {self.child.poll()}）")
            self.buffer.extend(data)
            if len(self.buffer) > 8 * 1024 * 1024:
                raise ValueError(f"{self.node} 采样回应超过 8 MiB")
        value = json.loads(self.buffer[:end])
        del self.buffer[:end + 1]
        return value

    def close(self):
        child, self.child = self.child, None
        self.buffer.clear()
        if child is None:
            return
        try:
            child.stdin.close()
        except BrokenPipeError:

            pass
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        finally:
            child.stdout.close()
