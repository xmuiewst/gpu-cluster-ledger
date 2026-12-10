# GPU Cluster Ledger

A self-hosted dashboard for small NVIDIA GPU clusters. It combines node health, GPU telemetry, Slurm jobs, per-account process usage and storage usage in one mobile-friendly web interface.

This repository is a sanitized reference implementation. Addresses in the `192.0.2.0/24` range and names such as `gpu-a`, `gpu-b` and `gpu-ledger` are placeholders.

## Features

- Live CPU, memory, filesystem and GPU metrics for multiple nodes
- NVML or `nvidia-smi` GPU telemetry with process ownership
- Slurm queue, job state, partition and GPU allocation views
- Administrator and personal dashboard scopes
- Per-account process, GPU memory, disk and quota reporting
- Automatic GPU guard for non-Slurm GPU processes
- Dynamic provisioning for new Linux accounts
- Five-day downsampled history with CSV export
- System, light and dark themes
- Responsive desktop and mobile layouts
- HTTPS with local PAM authentication
- Optional Android WebView source and installable PWA support

## Architecture

The web process runs on the controller node and reads the local probe directly. A second node is queried over a restricted SSH connection while the dashboard is being viewed.

```text
Browser
  |
  | HTTPS + PAM session
  v
gpu-a: server.py + collector.py
  |                      \
  | local probe           \ restricted SSH
  v                        v
gpu-a probe             gpu-b probe
  \                        /
   \__ JSON snapshots ____/
             |
             v
       Slurm and NVML
```

The disk collector runs separately as a low-priority root service and publishes a local JSON report. The web process remains an unprivileged user.

## Requirements

- Linux with systemd
- Python 3.10 or newer
- NVIDIA driver and libnvidia-ml
- Slurm client and controller for queue data
- PAM and a local service account
- OpenSSL for local certificate generation

No Python package outside the standard library is required.

## Configuration

Copy [config.example.env](config.example.env) to `~/.config/gpu-ledger/ledger.env` and replace every placeholder before deployment.

Important variables:

| Variable | Purpose |
| --- | --- |
| `GPU_LEDGER_NODES` | Comma-separated node names, ordered with the controller first |
| `GPU_LEDGER_LOCAL_NODE` | Node running the web process |
| `GPU_LEDGER_REMOTE_NODE` | Second node |
| `GPU_LEDGER_ADDRESS` | LAN address used by the HTTPS listener |
| `GPU_LEDGER_PORT` | HTTPS port |
| `GPU_LEDGER_REMOTE_BIND` | Source address for the node-to-node SSH connection |
| `GPU_LEDGER_REMOTE_HOST` | Address of the second node |
| `GPU_LEDGER_REMOTE_USER` | SSH account on the second node |
| `GPU_LEDGER_REMOTE_KEY` | Dedicated read-only SSH key |
| `GPU_LEDGER_REMOTE_KNOWN_HOSTS` | Known-hosts file for that node |
| `GPU_LEDGER_SHARED_DATA_SOURCE` | Shared filesystem source string |
| `GPU_LEDGER_SHARED_DATA_OWNER` | Node that owns the shared filesystem metrics |
| `GPU_LEDGER_SERVICE_USER` | Linux user running the web and authentication processes |
| `GPU_LEDGER_ADMIN_USER` | Optional dashboard administrator account |
| `GPU_LEDGER_TARGET_NODE` | Node used for automatic per-user Slurm partitions |

The systemd unit files contain placeholders for the bind address and installation path. Update them for the target deployment.

## TLS

Generate a local CA and a private server certificate before starting the dashboard.

```bash
export GPU_LEDGER_ADDRESS=192.0.2.10
export GPU_LEDGER_PORT=8760
python3 deploy/issue-certificate.py ~/.config/gpu-ledger
```

The generator creates a short-lived CA key in the runtime directory and leaves these deployment files:

```text
tls.key
tls.crt
tls-ca.crt
gpu-ledger-ca.cer
gpu-ledger-ca.mobileconfig
tls.crl
```

Do not commit any of these files. The repository ignores all key, certificate, CRL and mobile configuration files.

## Local user service

The user-level installer expects the project at `~/services/gpu-ledger` unless `GPU_LEDGER_ROOT` is set.

```bash
mkdir -p ~/services
git clone https://github.com/xmuiewst/gpu-cluster-ledger.git ~/services/gpu-ledger
cd ~/services/gpu-ledger
bash deploy/install-dashboard.sh
```

Check the listener and health endpoint.

```bash
systemctl --user status gpu-ledger.service
systemctl --user status gpu-ledger-auth.socket
curl --cacert ~/.config/gpu-ledger/tls-ca.crt https://192.0.2.10:8760/healthz
```

## Remote node probe

Create a dedicated SSH key on the controller and restrict it on the remote node. The key used by this project is intended for command execution only and does not need agent or port forwarding.

The remote account does not need write access to dashboard state. It only needs permission to execute Python and read system metrics.

## Automatic account provisioning

The optional provisioning service watches `/etc/passwd`, creates a Slurm group and partition for each new login account, applies a 250 GiB quota and reloads Slurm.

```bash
sudo sh deploy/install-user-provisioning.sh
sudo systemctl status gpu-ledger-provision.path
```

Review `/etc/gpu-ledger-provision/excluded-users` and `GPU_LEDGER_TARGET_NODE` before enabling it. Existing accounts are captured as baseline records during the first installation.

## GPU guard

The GPU guard terminates target-account GPU processes that are outside a trusted Slurm job cgroup. Processes under a valid `slurmstepd` job remain untouched.

```bash
sudo sh deploy/install-gpu-guard.sh
DRY_RUN=1 sudo /usr/local/sbin/gpu-guard.sh
```

## Tests

```bash
python3 -m unittest discover -s tests -v
node --check web/app.js
node --check web/theme.js
```

## Repository privacy

This public tree intentionally excludes:

- TLS private keys, certificates, CRLs and Apple profiles
- Android signing keys and compiled APK files
- Dashboard state and history archives
- SSH private keys and known-hosts files
- Real hostnames, LAN addresses, user names and institutional identifiers

The source code in this repository contains no comments. Behavioral documentation is maintained in this README and in systemd unit descriptions.

## License

MIT
