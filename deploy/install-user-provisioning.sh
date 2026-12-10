#!/bin/sh
set -eu

PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH

if [ "$(id -u)" -ne 0 ]; then
    printf '%s\n' '请以 root 身份运行新账户自动配置安装脚本。' >&2
    exit 1
fi

stage=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
for file in deploy/provision-users.py deploy/gpu-ledger-provision.service \
            deploy/gpu-ledger-provision.path deploy/gpu-ledger-provision.timer; do
    if [ ! -f "$stage/$file" ]; then
        printf '缺少已暂存的文件：%s\n' "$stage/$file" >&2
        exit 1
    fi
done

install -d -o root -g root -m 0755 /usr/local/libexec/gpu-ledger-provision
install -d -o root -g root -m 0755 /var/lib/gpu-ledger-provision
install -d -o root -g root -m 0755 /etc/gpu-ledger-provision
install -o root -g root -m 0755 "$stage/deploy/provision-users.py" \
    /usr/local/libexec/gpu-ledger-provision/provision-users.py
install -o root -g root -m 0644 "$stage/deploy/gpu-ledger-provision.service" \
    "$stage/deploy/gpu-ledger-provision.path" "$stage/deploy/gpu-ledger-provision.timer" \
    /etc/systemd/system/

/usr/bin/python3 - <<'PY'
from datetime import datetime, timezone
import os
from pathlib import Path
import pwd
import shutil
import tempfile

slurm = Path('/etc/slurm/slurm.conf')
lua = Path('/etc/slurm/job_submit.lua')
state = Path('/var/lib/gpu-ledger-provision/state.tsv')
excluded = Path('/etc/gpu-ledger-provision/excluded-users')
backup_dir = Path('/var/lib/gpu-ledger-provision/pre-automation')
partition_begin = '# ---- BEGIN GPU LEDGER AUTO USERS ----'
partition_end = '# ---- END GPU LEDGER AUTO USERS ----'
lua_begin = '    -- BEGIN GPU LEDGER AUTO USERS'
lua_end = '    -- END GPU LEDGER AUTO USERS'

def atomic(path, text):
    mode = path.stat()
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fchown(stream.fileno(), mode.st_uid, mode.st_gid)
            os.fchmod(stream.fileno(), mode.st_mode & 0o777)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)

slurm_text = slurm.read_text()
if partition_begin not in slurm_text:
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(slurm, backup_dir / 'slurm.conf')
    shutil.copy2(lua, backup_dir / 'job_submit.lua')
    end_marker = '# ---- End auto-managed partitions ----'
    if end_marker not in slurm_text:
        raise SystemExit('slurm.conf 缺少分区结束标记')
    slurm_text = slurm_text.replace(
        end_marker,
        f'{partition_begin}\n{partition_end}\n{end_marker}',
        1,
    )
    atomic(slurm, slurm_text)

lua_text = lua.read_text()
if lua_begin not in lua_text:
    opening = 'local restricted_users = {\n'
    closing = '\n}\n\nlocal function gpu_count'
    if opening not in lua_text or closing not in lua_text:
        raise SystemExit('job_submit.lua 结构无法识别')
    lua_text = lua_text.replace(opening, opening + lua_begin + '\n', 1)
    lua_text = lua_text.replace(closing, '\n' + lua_end + '\n' + closing.lstrip('\n'), 1)
    atomic(lua, lua_text)

if not excluded.exists():
    excluded.write_text('# 不参与新账户自动 GPU/配额开通的账户\ngpu-ledger\nresearcher\nscp_only\n')
    excluded.chmod(0o644)

if not state.exists():
    lines = ['# uid\tusername\tpartition\tprovisioned_at\n']
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    for entry in pwd.getpwall():
        if not 1000 <= entry.pw_uid < 60000:
            continue
        if os.path.basename(entry.pw_shell) in {'nologin', 'false'}:
            continue
        lines.append(f'{entry.pw_uid}\t{entry.pw_name}\tbaseline\t{now}\n')
    state.write_text(''.join(lines))
    state.chmod(0o600)
PY

systemctl daemon-reload
systemctl enable --now gpu-ledger-provision.path gpu-ledger-provision.timer
systemctl start gpu-ledger-provision.service
