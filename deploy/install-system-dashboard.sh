#!/bin/sh
set -eu

PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH

if [ "$(id -u)" -ne 0 ]; then
    printf '%s\n' '请以 root 身份运行系统级台账安装脚本。' >&2
    exit 1
fi
stage=/home/gpu-ledger/services/gpu-ledger
for file in "$stage/server.py" "$stage/probe_transport.py" \
            /home/gpu-ledger/.config/gpu-ledger/gpu-b_probe \
            /home/gpu-ledger/.config/gpu-ledger/gpu-b_known_hosts; do
    [ -e "$file" ] || { printf '缺少文件：%s\n' "$file" >&2; exit 1; }
done

install -o root -g root -m 0644 "$stage/deploy/gpu-ledger-system.service" \
    /etc/systemd/system/gpu-ledger.service
install -o root -g root -m 0644 "$stage/deploy/gpu-ledger-system-auth.socket" \
    /etc/systemd/system/gpu-ledger-auth.socket
install -o root -g root -m 0644 "$stage/deploy/gpu-ledger-system-auth@.service" \
    /etc/systemd/system/gpu-ledger-auth@.service

if ! getent group gpu-ledger-admin >/dev/null; then
    groupadd --system gpu-ledger-admin
fi
if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != root ]; then
    usermod -a -G gpu-ledger-admin "$SUDO_USER"
fi

runuser -u gpu-ledger -- env XDG_RUNTIME_DIR=/run/user/1000 \
    DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
    systemctl --user disable --now gpu-ledger.service gpu-ledger-auth.socket >/dev/null

rollback() {
    status=$?
    if [ "$status" -ne 0 ]; then
        systemctl disable --now gpu-ledger.service gpu-ledger-auth.socket >/dev/null 2>&1 || true
        runuser -u gpu-ledger -- env XDG_RUNTIME_DIR=/run/user/1000 \
            DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
            systemctl --user enable --now gpu-ledger-auth.socket gpu-ledger.service >/dev/null 2>&1 || true
        printf '%s\n' '系统级台账启动失败，已回退到用户级服务。' >&2
    fi
    trap - EXIT
    exit "$status"
}
trap rollback EXIT

systemctl daemon-reload
systemctl enable --now gpu-ledger-auth.socket
systemctl enable --now gpu-ledger.service

for _ in $(seq 1 30); do
    if curl --noproxy '*' -fsS --cacert /home/gpu-ledger/.config/gpu-ledger/tls-ca.crt \
        https://192.0.2.10:8760/healthz >/dev/null 2>&1; then
        systemctl status gpu-ledger.service gpu-ledger-auth.socket --no-pager | sed -n '1,30p'
        trap - EXIT
        exit 0
    fi
    sleep 1
done

journalctl -u gpu-ledger.service -n 80 --no-pager >&2 || true
exit 1
