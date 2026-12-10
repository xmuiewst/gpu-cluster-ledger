#!/usr/bin/env bash
set -eu
umask 077
base="${GPU_LEDGER_ROOT:-$HOME/services/gpu-ledger}"
config="${GPU_LEDGER_CONFIG:-$HOME/.config/gpu-ledger}"
state="${GPU_LEDGER_STATE:-$HOME/.local/state/gpu-ledger}"
units="$HOME/.config/systemd/user"
address="${GPU_LEDGER_ADDRESS:-192.0.2.10}"
install -d -m 0700 "$config" "$state"
mkdir -p "$units"
if [ ! -s "$config/tls-ca.crt" ] || [ ! -s "$config/gpu-ledger-ca.cer" ] ||
    [ ! -s "$config/gpu-ledger-ca.mobileconfig" ] || [ ! -s "$config/tls.crl" ] ||
    ! /usr/bin/openssl verify -x509_strict -crl_check -purpose sslserver -verify_ip "$address" \
        -CRLfile <(/usr/bin/openssl crl -inform DER -in "$config/tls.crl") \
        -CAfile "$config/tls-ca.crt" "$config/tls.crt" >/dev/null 2>&1; then
    /usr/bin/python3 "$base/deploy/issue-certificate.py" "$config"
fi
install -m 0644 "$base/deploy/gpu-ledger.service" "$base/deploy/gpu-ledger-auth.socket" \
    "$base/deploy/gpu-ledger-auth@.service" "$units/"
/usr/bin/systemctl --user daemon-reload
/usr/bin/systemctl --user enable --now gpu-ledger-auth.socket
/usr/bin/systemctl --user enable gpu-ledger.service
/usr/bin/systemctl --user restart gpu-ledger.service
