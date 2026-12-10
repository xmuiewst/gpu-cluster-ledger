#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    printf '%s\n' '请以 root 身份运行此脚本。' >&2
    exit 1
fi

limit=$((250 * 1024 * 1024))
for user in member1 member2 member3 member4 member5; do
    getent passwd "$user" >/dev/null
    /usr/sbin/setquota -u "$user" "$limit" "$limit" 0 0 /
done

for user in member1 member2 member3 member4 member5; do
    LC_ALL=C /usr/bin/quota -u -w -p -v --filesystem=/ -- "$user"
done

/usr/bin/systemctl start gpu-ledger-disk.service
