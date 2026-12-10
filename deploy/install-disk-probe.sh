#!/bin/sh
set -eu

PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH

if [ "$(id -u)" -ne 0 ]; then
    printf '%s\n' '请以 root 身份运行磁盘探针安装脚本。' >&2
    exit 1
fi

stage=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
for file in disk_probe.py deploy/gpu-ledger-disk.service deploy/gpu-ledger-disk.timer; do
    if [ ! -f "$stage/$file" ]; then
        printf '缺少已暂存的文件：%s\n' "$stage/$file" >&2
        exit 1
    fi
done
if ! getent group gpu-ledger >/dev/null; then
    printf '%s\n' '找不到用于读取报告的 gpu-ledger 用户组。' >&2
    exit 1
fi

install -d -o root -g root -m 0755 /usr/local/libexec/gpu-ledger-disk
install -d -o root -g gpu-ledger -m 0710 /var/lib/gpu-ledger-disk
install -o root -g root -m 0644 "$stage/disk_probe.py" /usr/local/libexec/gpu-ledger-disk/disk_probe.py
install -o root -g root -m 0644 "$stage/deploy/gpu-ledger-disk.service" \
    "$stage/deploy/gpu-ledger-disk.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now gpu-ledger-disk.timer
