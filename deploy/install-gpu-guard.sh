#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    printf '%s\n' '请以 root 身份运行 GPU Guard 安装脚本。' >&2
    exit 1
fi

stage=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
for file in deploy/slurm-gpu-guard.sh deploy/gpu-guard.service deploy/gpu-guard.timer; do
    [ -f "$stage/$file" ] || { printf '缺少文件：%s\n' "$stage/$file" >&2; exit 1; }
done

install -o root -g root -m 0755 "$stage/deploy/slurm-gpu-guard.sh" /usr/local/sbin/gpu-guard.sh
install -o root -g root -m 0644 "$stage/deploy/gpu-guard.service" \
    "$stage/deploy/gpu-guard.timer" /etc/systemd/system/

DRY_RUN=1 /usr/local/sbin/gpu-guard.sh
systemctl daemon-reload
systemctl start gpu-guard.service

for timer in /etc/systemd/system/gpu-guard-*.timer; do
    [ -e "$timer" ] || continue
    systemctl disable --now "$(basename "$timer")" >/dev/null 2>&1 || true
done

systemctl enable --now gpu-guard.timer
