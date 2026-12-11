#!/usr/bin/env bash
# Phase 0 Read-Only Workstation Audit Script
#
# Collects OS, cgroup v2, CPU/RAM/GPU hardware, NVIDIA driver, Slurm package
# availability, time-sync, and non-system Linux UID/GID facts from an Ubuntu
# workstation without modifying host state or requiring sudo.
#
# Usage:
#   bash scripts/inspect_node.sh [--redact-ip] [--out <report-file>]
#
# Security:
#   - Strictly read-only; never reads /etc/shadow, SSH keys, or user files.
#   - Generated reports contain local hostnames, usernames, and (unless
#     --redact-ip is passed) intranet IPs. NEVER commit reports to Git.

set -u
export LC_ALL=C

REDACT_IP=0
OUT_FILE=""

while [ "$#" -gt 0 ]; do
    case "$1" in
        --redact-ip)
            REDACT_IP=1
            shift
            ;;
        --out)
            if [ "$#" -lt 2 ]; then
                echo "Error: --out requires a file path" >&2
                exit 2
            fi
            OUT_FILE="$2"
            shift 2
            ;;
        -h|--help)
            sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Error: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

have_cmd() {
    command -v "$1" >/dev/null 2>&1
}

section() {
    printf '\n========================================================================\n'
    printf '## %s\n' "$1"
    printf '========================================================================\n'
}

run_audit() {
    printf '# Phase 0 Read-Only Node Audit Report\n'
    printf '# WARNING: Contains local host/user inventory. DO NOT commit to Git.\n'
    printf 'Timestamp (UTC): %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    printf 'Hostname (short): %s\n' "$(hostname -s 2>/dev/null || hostname)"
    printf 'Hostname (FQDN):  %s\n' "$(hostname -f 2>/dev/null || hostname)"
    printf 'Audit Runner:     %s (uid=%s)\n' "$(id -un)" "$(id -u)"

    section "1. OS, Kernel, Systemd & cgroups"
    if [ -r /etc/os-release ]; then
        grep -E '^(PRETTY_NAME|VERSION_ID|VERSION_CODENAME)=' /etc/os-release || true
    fi
    printf 'Kernel:           %s\n' "$(uname -srmo)"
    if have_cmd systemd-analyze || have_cmd systemctl; then
        printf 'Systemd:          %s\n' "$(systemctl --version 2>/dev/null | head -n 1 || echo 'unknown')"
    fi
    if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
        printf 'Cgroup Mode:      v2 (unified)\n'
        printf 'Cgroup Controllers: %s\n' "$(cat /sys/fs/cgroup/cgroup.controllers 2>/dev/null || echo 'unreadable')"
    else
        printf 'Cgroup Mode:      v1 or hybrid (/sys/fs/cgroup/cgroup.controllers not found)\n'
    fi
    if [ -r /proc/cmdline ]; then
        printf 'Kernel Cmdline (cgroup/iommu flags): %s\n' \
            "$(tr ' ' '\n' < /proc/cmdline | grep -iE 'cgroup|systemd\.unified' | tr '\n' ' ' || true)"
    fi

    section "2. CPU, Memory & Disk"
    if have_cmd lscpu; then
        lscpu | grep -E '^(Architecture|Model name|CPU\(s\)|Thread\(s\) per core|Core\(s\) per socket|Socket\(s\)|NUMA node\(s\)):' || true
    else
        printf 'nproc: %s\n' "$(nproc 2>/dev/null || echo 'unknown')"
    fi
    printf '\n-- Memory (MiB) --\n'
    if have_cmd free; then
        free -m
    fi
    if [ -r /proc/meminfo ]; then
        awk '/^MemTotal:/ { printf "MemTotal (MB, Slurm RealMemory reference): %d\n", int($2/1024) }' /proc/meminfo
    fi
    printf '\n-- Disk Space (/, /var, /home) --\n'
    df -h / /var /home 2>/dev/null | awk '!seen[$0]++' || df -h

    section "3. NVIDIA GPUs, Driver & Device Nodes"
    if have_cmd nvidia-smi; then
        printf '-- GPU Inventory (index, name, uuid, pci_bus_id, memory_total, power_limit, driver) --\n'
        nvidia-smi \
            --query-gpu=index,name,uuid,pci.bus_id,memory.total,power.limit,driver_version \
            --format=csv,noheader 2>&1 || true
        printf '\n-- GPU Device Files (/dev/nvidia*) --\n'
        ls -la /dev/nvidia* 2>/dev/null || echo "(no /dev/nvidia* found)"
        printf '\n-- Active Compute Processes (snapshot) --\n'
        nvidia-smi \
            --query-compute-apps=gpu_uuid,pid,process_name,used_memory \
            --format=csv 2>&1 || true
        printf '\n-- GPU Topology Matrix --\n'
        nvidia-smi topo -m 2>&1 || true
    else
        echo "nvidia-smi not found on PATH"
    fi

    section "4. Slurm & MUNGE Package Availability (Read-Only APT Cache)"
    for pkg in slurm-wlm slurmctld slurmd slurmdbd slurm-client munge mariadb-server; do
        if have_cmd apt-cache; then
            installed="$(dpkg-query -W -f='${Status} ${Version}' "$pkg" 2>/dev/null | grep '^install ok installed' | awk '{print $4}' || true)"
            candidate="$(apt-cache policy "$pkg" 2>/dev/null | awk '/Candidate:/ {print $2}' || true)"
            printf '%-16s installed=%-22s candidate=%s\n' \
                "$pkg" "${installed:-none}" "${candidate:-unavailable}"
        else
            printf '%-16s apt-cache not available\n' "$pkg"
        fi
    done
    printf '\n-- Existing Slurm/MUNGE Daemons & Ports (6817-6819) --\n'
    if have_cmd ss; then
        ss -tln 2>/dev/null | grep -E ':(6817|6818|6819)\b' || echo "(no listeners on 6817-6819)"
    fi
    for svc in slurmctld slurmd slurmdbd munge; do
        if have_cmd systemctl; then
            state="$(systemctl is-active "$svc" 2>/dev/null || true)"
            printf 'service %-10s %s\n' "$svc" "${state:-not-found}"
        fi
    done

    section "5. Linux Users & UID/GID Table (Route 1 vs Route 2 Gate)"
    printf '-- Service Accounts (slurm, munge) --\n'
    for acct in slurm munge; do
        line="$(getent passwd "$acct" 2>/dev/null || true)"
        printf '%-8s %s\n' "$acct" "${line:-not-present}"
    done
    printf '\n-- Human / Non-System Accounts (UID 1000..65533) --\n'
    printf '%-18s %-8s %-8s %-24s %s\n' "USERNAME" "UID" "GID" "HOME" "SHELL"
    awk -F: '$3 >= 1000 && $3 < 65534 { printf "%-18s %-8s %-8s %-24s %s\n", $1, $3, $4, $6, $7 }' /etc/passwd | sort -k2,2n
    printf '\n-- Key Group Memberships (sudo, docker, video, render) --\n'
    for grp in sudo docker video render; do
        gline="$(getent group "$grp" 2>/dev/null || true)"
        if [ -n "$gline" ]; then
            printf '%s\n' "$gline"
        fi
    done

    section "6. Network, Time Sync & Python Runtime"
    if have_cmd timedatectl; then
        timedatectl status 2>/dev/null | grep -E 'Local time|Universal time|Time zone|System clock synchronized|NTP service' || true
    fi
    printf '\n-- Network Interfaces --\n'
    if have_cmd ip; then
        if [ "$REDACT_IP" -eq 1 ]; then
            ip -o -4 addr show scope global 2>/dev/null | awk '{print $2, $3, "<REDACTED>"}'
        else
            ip -o -4 addr show scope global 2>/dev/null | awk '{print $2, $3, $4}'
        fi
    fi
    printf '\n-- Python & Tooling --\n'
    for bin in python3 pip3 uv docker git; do
        if have_cmd "$bin"; then
            ver="$("$bin" --version 2>&1 | head -n 1)"
            printf '%-10s %s\n' "$bin" "$ver"
        else
            printf '%-10s not-installed\n' "$bin"
        fi
    done
    if have_cmd python3; then
        pynvml_status="$(python3 -c 'import pynvml; print("available")' 2>/dev/null || echo 'not-installed')"
        printf '%-10s %s\n' "pynvml" "$pynvml_status"
    fi

    printf '\n# End of Phase 0 Read-Only Audit Report\n'
}

if [ -n "$OUT_FILE" ]; then
    run_audit > "$OUT_FILE"
    echo "Audit report written to: $OUT_FILE" >&2
else
    run_audit
fi
