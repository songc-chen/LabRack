#!/usr/bin/env bash
# Phase 1 Single-Node Pilot Setup Script (Route 2 — Ubuntu / Standard Slurm)
#
# Installs and pins unmodified Ubuntu Slurm + MUNGE + localhost MariaDB/slurmdbd,
# writes cgroup and explicit GPU GRES configs, initializes 4-tier QOS
# (dev, normal, long, priority), configures proactive hard enforcement
# (GPU udev 0660 + Prolog/Epilog setfacl + user-.slice SSH headroom caps),
# provisions the `gpu-monitor` group and `labrack` Operator account, and
# registers existing local human users.
#
# Usage:
#   # Preview generated configs without modifying the host:
#   bash scripts/setup_pilot_node.sh --dry-run --reserve-cores 4 --reserve-mem-mb 25600
#
#   # Preview on a host/CI runner without physical NVIDIA GPUs:
#   bash scripts/setup_pilot_node.sh --dry-run --gpu-count 4
#
#   # Apply on a workstation with source-compiled Slurm 23.11 (Ubuntu 20.04 / 22.04):
#   sudo bash scripts/setup_pilot_node.sh --skip-slurm-apt --reserve-cores 2 --reserve-mem-mb 32768
#
#   # Apply on an Ubuntu 24.04 workstation (requires sudo):
#   sudo bash scripts/setup_pilot_node.sh --reserve-cores 4 --reserve-mem-mb 25600
#   # Note: --gpu-type is only used for static gres.conf fallback when gpu_nvml.so is absent.
#
# Rollback:
#   sudo systemctl stop slurmd slurmctld slurmdbd munge
#   sudo systemctl disable labrack-gpu-perms.service 2>/dev/null || true
#   sudo rm -f /etc/udev/rules.d/99-labrack-permissions.rules /etc/modprobe.d/nvidia-labrack.conf /etc/systemd/system/labrack-gpu-perms.service /etc/systemd/system/user-.slice.d/lab-headroom.conf
#   sudo rm -f /etc/slurm/prolog_gpu_acl.sh /etc/slurm/epilog_gpu_acl.sh /usr/local/bin/labrack /usr/local/bin/lab /usr/local/bin/labrack-mcp
#   sudo dpkg-statoverride --remove /usr/bin/nvidia-modprobe 2>/dev/null || true
#   sudo chmod 4755 /usr/bin/nvidia-modprobe 2>/dev/null || true
#   sudo chown root:root /dev/nvidia[0-9]* 2>/dev/null || true
#   sudo chmod 0666 /dev/nvidia[0-9]* 2>/dev/null || true
#   sudo systemctl daemon-reload && sudo udevadm control --reload-rules
#   sudo apt-mark unhold slurm-wlm slurmctld slurmd slurmdbd slurm-client munge
#   sudo apt-get remove --purge -y slurm-wlm slurmctld slurmd slurmdbd slurm-client munge

set -euo pipefail
export LC_ALL=C

# Sanitize Anaconda/Miniconda/Mamba paths and linker overrides so host-native
# Ubuntu mysql/Slurm tools are always used (prevents conda mysql hitting /tmp/mysql.sock).
CLEAN_PATH="$(printf '%s\n' "${PATH}" | tr ':' '\n' | grep -viE '(anaconda|miniconda|mambaforge|miniforge|conda)' | paste -sd: - || true)"
if [ -n "${CLEAN_PATH}" ]; then
    export PATH="${CLEAN_PATH}"
fi
unset LD_LIBRARY_PATH LIBRARY_PATH CPATH C_INCLUDE_PATH CONDA_PREFIX CONDA_DEFAULT_ENV CONDA_SHLVL

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UDEV_RULE_SRC="${SCRIPT_DIR}/udev/99-labrack-permissions.rules"
PROLOG_SRC="${SCRIPT_DIR}/slurm/prolog_gpu_acl.sh"
EPILOG_SRC="${SCRIPT_DIR}/slurm/epilog_gpu_acl.sh"
HEADROOM_SRC="${SCRIPT_DIR}/systemd/user-.slice.d/lab-headroom.conf"
SCOPE_DROPIN_SRC="${SCRIPT_DIR}/systemd/slurmstepd.scope.d/lab-memory-pool.conf"
CLI_FILTER_SRC="${SCRIPT_DIR}/../config/slurm/cli_filter.lua.example"
JOB_SUBMIT_SRC="${SCRIPT_DIR}/../config/slurm/job_submit.lua.example"
ALLOCATE_SRC="${SCRIPT_DIR}/labrack_allocate.c"

DRY_RUN=0
SKIP_SLURM_APT=0
GPU_TYPE="gpu"
GPU_TYPE_SET=0
GPU_COUNT_OVERRIDE=""
RESERVE_CORES=4
RESERVE_MEM_MB=25600
PARTITION_NAME="main"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --skip-slurm-apt)
            SKIP_SLURM_APT=1
            shift
            ;;
        --gpu-type)
            GPU_TYPE="$2"
            GPU_TYPE_SET=1
            shift 2
            ;;
        --gpu-count)
            GPU_COUNT_OVERRIDE="$2"
            shift 2
            ;;
        --reserve-cores)
            RESERVE_CORES="$2"
            shift 2
            ;;
        --reserve-mem-mb)
            RESERVE_MEM_MB="$2"
            shift 2
            ;;
        --partition)
            PARTITION_NAME="$2"
            if [[ ! "${PARTITION_NAME}" =~ ^[a-zA-Z0-9_.-]+$ || "${PARTITION_NAME}" == cpu ]]; then
                echo "Error: --partition expects a distinct GPU partition name." >&2
                exit 2
            fi
            shift 2
            ;;
        -h|--help)
            sed -n '2,28p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Error: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

if [ -n "${GPU_COUNT_OVERRIDE}" ] && ! [[ "${GPU_COUNT_OVERRIDE}" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: --gpu-count must be a positive integer, got '${GPU_COUNT_OVERRIDE}'" >&2
    exit 2
fi

if [ "$DRY_RUN" -eq 0 ] && [ "$(id -u)" -ne 0 ]; then
    echo "Error: run with sudo (or pass --dry-run to preview configs without root)." >&2
    exit 1
fi

# 1. Detect local hardware facts
HOSTNAME_SHORT="$(hostname -s)"
CLUSTER_NAME="lab-${HOSTNAME_SHORT,,}"

SOCKETS="$(lscpu 2>/dev/null | awk -F: '/^Socket\(s\):/ {gsub(/ /,"",$2); print $2}' || true)"
CORES_PER_SOCKET="$(lscpu 2>/dev/null | awk -F: '/^Core\(s\) per socket:/ {gsub(/ /,"",$2); print $2}' || true)"
THREADS_PER_CORE="$(lscpu 2>/dev/null | awk -F: '/^Thread\(s\) per core:/ {gsub(/ /,"",$2); print $2}' || true)"
REAL_MEM_MB="$(awk '/^MemTotal:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || true)"

SOCKETS="${SOCKETS:-1}"
CORES_PER_SOCKET="${CORES_PER_SOCKET:-8}"
THREADS_PER_CORE="${THREADS_PER_CORE:-1}"
REAL_MEM_MB="${REAL_MEM_MB:-65536}"

if [ -n "${GPU_COUNT_OVERRIDE}" ]; then
    GPU_COUNT="${GPU_COUNT_OVERRIDE}"
else
    GPU_DEVICES=(/dev/nvidia[0-9]*)
    if [ ! -e "${GPU_DEVICES[0]}" ]; then
        if [ "$DRY_RUN" -eq 1 ]; then
            echo "Warning: no /dev/nvidia[0-9]* found; defaulting to GPU_COUNT=1 for --dry-run (pass --gpu-count N to override)." >&2
            GPU_COUNT=1
        else
            echo "Error: no /dev/nvidia[0-9]* GPU device files found (pass --gpu-count N only for dry-run previews)." >&2
            exit 1
        fi
    else
        GPU_COUNT="${#GPU_DEVICES[@]}"
    fi
fi

GPU_MAX_IDX=$((GPU_COUNT - 1))
if [ "$GPU_COUNT" -eq 1 ]; then
    GPU_FILE_SPEC="/dev/nvidia0"
else
    GPU_FILE_SPEC="/dev/nvidia[0-${GPU_MAX_IDX}]"
fi

USE_NVML_AUTODETECT=0
for nvml_so in "${SLURM_GPU_NVML_SO:-}" /usr/lib/slurm/gpu_nvml.so /usr/lib/x86_64-linux-gnu/slurm-wlm/gpu_nvml.so /usr/local/lib/slurm/gpu_nvml.so /usr/lib64/slurm/gpu_nvml.so; do
    if [ -n "${nvml_so}" ] && [ -f "${nvml_so}" ]; then
        USE_NVML_AUTODETECT=1
        break
    fi
done

if [ "${USE_NVML_AUTODETECT}" -eq 1 ]; then
    if [ "${GPU_TYPE_SET}" -eq 1 ]; then
        echo "Warning: ignoring --gpu-type '${GPU_TYPE}' because gpu_nvml.so is present (AutoDetect=nvml uses untyped Gres=gpu:${GPU_COUNT} to avoid NVML model-name mismatch)." >&2
    fi
    SLURM_NODE_GRES="gpu:${GPU_COUNT}"
    GRES_MODE_DESC="AutoDetect=nvml"
else
    SLURM_NODE_GRES="gpu:${GPU_TYPE}:${GPU_COUNT}"
    GRES_MODE_DESC="${GPU_FILE_SPEC}"
fi

if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
    CGROUP_PLUGIN="cgroup/v2"
else
    CGROUP_PLUGIN="cgroup/v1"
fi

# Slurm 23.11 native resource defaults & asymmetric CPU-only ceiling
TOTAL_CPUS=$(( SOCKETS * CORES_PER_SOCKET * THREADS_PER_CORE ))
RESERVED_CPUS=$(( RESERVE_CORES * THREADS_PER_CORE ))
ALLOC_CPUS=$(( TOTAL_CPUS - RESERVED_CPUS ))
if [ "${ALLOC_CPUS}" -lt 1 ]; then ALLOC_CPUS=1; fi
ALLOC_MEM_MB=$(( REAL_MEM_MB - RESERVE_MEM_MB ))
if [ "${ALLOC_MEM_MB}" -lt 1024 ]; then ALLOC_MEM_MB=1024; fi

# ~80% of allocatable CPU/RAM divided by GPU count (~20% elastic headroom at full GPU occupancy)
# Align DefCpuPerGPU down to a whole physical core multiple when SMT (ThreadsPerCore > 1) is enabled
# so CR_Core_Memory does not unexpectedly round odd logical-CPU requests up by one thread.
DEF_CPU_PER_GPU=$(( ALLOC_CPUS * 80 / 100 / GPU_COUNT ))
if [ "${THREADS_PER_CORE}" -gt 1 ] && [ "${DEF_CPU_PER_GPU}" -ge "${THREADS_PER_CORE}" ]; then
    DEF_CPU_PER_GPU=$(( (DEF_CPU_PER_GPU / THREADS_PER_CORE) * THREADS_PER_CORE ))
fi
if [ "${DEF_CPU_PER_GPU}" -lt 1 ]; then DEF_CPU_PER_GPU=1; fi
DEF_MEM_PER_GPU_MB=$(( ALLOC_MEM_MB * 80 / 100 / GPU_COUNT ))
if [ "${DEF_MEM_PER_GPU_MB}" -lt 1024 ]; then DEF_MEM_PER_GPU_MB=1024; fi
DEF_MEM_PER_CPU_MB=$(( ALLOC_MEM_MB / ALLOC_CPUS ))
if [ "${DEF_MEM_PER_CPU_MB}" -lt 512 ]; then DEF_MEM_PER_CPU_MB=512; fi

# Asymmetric CPU-only partition ceiling (~45% of allocatable CPU/RAM, within 40%-50% target)
CPU_PART_MAX_CPUS=$(( ALLOC_CPUS * 45 / 100 ))
if [ "${CPU_PART_MAX_CPUS}" -lt 1 ]; then CPU_PART_MAX_CPUS=1; fi
CPU_PART_MAX_MEM_MB=$(( ALLOC_MEM_MB * 45 / 100 ))
if [ "${CPU_PART_MAX_MEM_MB}" -lt 1024 ]; then CPU_PART_MAX_MEM_MB=1024; fi

echo "==> Detected workstation hardware:"
echo "    Hostname:      ${HOSTNAME_SHORT} (ClusterName=${CLUSTER_NAME})"
echo "    CPU Topology:  Sockets=${SOCKETS}, CoresPerSocket=${CORES_PER_SOCKET}, ThreadsPerCore=${THREADS_PER_CORE}"
echo "    Reserved OS:   CoreSpecCount=${RESERVE_CORES} physical cores, MemSpecLimit=${RESERVE_MEM_MB} MB"
echo "    RealMemory:    ${REAL_MEM_MB} MB (Allocatable: ${ALLOC_CPUS} CPUs, ${ALLOC_MEM_MB} MB)"
echo "    GPUs:          ${GPU_COUNT}x (${SLURM_NODE_GRES}, ${GRES_MODE_DESC})"
echo "    Slurm Defaults: DefCpuPerGPU=${DEF_CPU_PER_GPU}, DefMemPerGPU=${DEF_MEM_PER_GPU_MB}M, DefMemPerCPU=${DEF_MEM_PER_CPU_MB}M"
echo "    CPU Pool Cap:  Partition=cpu QOS=cpu_pool GrpTRES=cpu=${CPU_PART_MAX_CPUS},mem=${CPU_PART_MAX_MEM_MB}M,gres/gpu=0 (MaxTime=1-00:00:00, Flags=DenyOnLimit)"
echo "    CgroupPlugin:  ${CGROUP_PLUGIN}"

SLURM_CONF_CONTENT="$(cat <<EOF
# Managed by Lab GPU Pilot Setup (Route 2 Standalone Slurm)
ClusterName=${CLUSTER_NAME}
SlurmctldHost=${HOSTNAME_SHORT}(127.0.0.1)

SlurmUser=slurm
SlurmctldPort=6817
SlurmdPort=6818
AuthType=auth/munge
StateSaveLocation=/var/spool/slurm/ctld
SlurmdSpoolDir=/var/spool/slurm/d
SlurmctldPidFile=/run/slurmctld.pid
SlurmdPidFile=/run/slurmd.pid
SlurmctldLogFile=/var/log/slurm/slurmctld.log
SlurmdLogFile=/var/log/slurm/slurmd.log

ProctrackType=proctrack/cgroup
TaskPlugin=task/cgroup,task/affinity
ReturnToService=2

# Per-job dynamic GPU ACL grant/revoke (paired with udev 0660 root:gpu-monitor)
CliFilterPlugins=cli_filter/lua
JobSubmitPlugins=lua
Prolog=/etc/slurm/prolog_gpu_acl.sh
Epilog=/etc/slurm/epilog_gpu_acl.sh

SchedulerType=sched/backfill
SelectType=select/cons_tres
SelectTypeParameters=CR_Core_Memory
GresTypes=gpu
PreemptMode=OFF
EnforcePartLimits=ALL
KillWait=60

# PriorityWeightQOS=10000 math: default priority (10,000) > normal + max 7d Age (7,000);
# dev (4,000) bounded; signed Nice (-10,000..+10,000) covers the 8,000 gap so
# peer-consented yield/swap and Yield & Re-queue take precedence without altering QOS.
PriorityType=priority/multifactor
PriorityDecayHalfLife=3-0
PriorityMaxAge=7-0
PriorityWeightAge=5000
PriorityWeightQOS=10000
# Cross-node Fairshare is applied via capped Nice (0..+2000) in the helper; disable native single-node factor.
PriorityWeightFairshare=0
PriorityFavorSmall=NO

AccountingStorageType=accounting_storage/slurmdbd
AccountingStorageHost=127.0.0.1
AccountingStoragePort=6819
AccountingStorageEnforce=limits,qos
AccountingStorageTRES=gres/gpu
JobAcctGatherType=jobacct_gather/cgroup
JobAcctGatherFrequency=task=10
JobCompType=jobcomp/none
PrivateData=none

NodeName=${HOSTNAME_SHORT} NodeAddr=127.0.0.1 Sockets=${SOCKETS} CoresPerSocket=${CORES_PER_SOCKET} ThreadsPerCore=${THREADS_PER_CORE} CoreSpecCount=${RESERVE_CORES} RealMemory=${REAL_MEM_MB} MemSpecLimit=${RESERVE_MEM_MB} Gres=${SLURM_NODE_GRES} State=UNKNOWN
PartitionName=${PARTITION_NAME} Nodes=${HOSTNAME_SHORT} Default=YES MaxTime=7-00:00:00 State=UP OverSubscribe=NO SelectTypeParameters=CR_Core DefCpuPerGPU=${DEF_CPU_PER_GPU} QOS=main_gpu_only
PartitionName=cpu Nodes=${HOSTNAME_SHORT} Default=NO MaxTime=1-00:00:00 State=UP OverSubscribe=NO SelectTypeParameters=CR_Core_Memory DefMemPerCPU=${DEF_MEM_PER_CPU_MB} MaxCPUsPerNode=${CPU_PART_MAX_CPUS} QOS=cpu_pool
EOF
)"

CGROUP_CONF_CONTENT="$(cat <<EOF
CgroupPlugin=${CGROUP_PLUGIN}
ConstrainCores=yes
ConstrainRAMSpace=yes
ConstrainDevices=yes
ConstrainSwapSpace=yes
AllowedRAMSpace=100
AllowedSwapSpace=5
MaxRAMPercent=100
EOF
)"

if [ "${USE_NVML_AUTODETECT}" -eq 1 ]; then
    GRES_CONF_CONTENT="AutoDetect=nvml"
else
    GRES_CONF_CONTENT="$(cat <<EOF
NodeName=${HOSTNAME_SHORT} Name=gpu Type=${GPU_TYPE} File=${GPU_FILE_SPEC}
EOF
)"
fi

UDEV_RULE_CONTENT="$(cat "${UDEV_RULE_SRC}")"
PROLOG_CONTENT="$(cat "${PROLOG_SRC}")"
CLI_FILTER_CONTENT="$(sed \
    -e 's/^local qos_limits = {}$/local qos_limits = {dev = 120, normal = 4320, long = 10080, priority = 10080}/' \
    -e 's/^local default_qos = nil$/local default_qos = "normal"/' \
    -e "s/^local partition_limits = {}$/local partition_limits = {['${PARTITION_NAME}'] = 10080, cpu = 1440}/" \
    -e "s/^local default_partition = nil$/local default_partition = '${PARTITION_NAME}'/" \
    -e 's/^local main_shared_ram = false$/local main_shared_ram = true/' \
    "${CLI_FILTER_SRC}")"
JOB_SUBMIT_CONTENT="$(sed \
    -e "s/^local GPU_PARTITION = \"main\"$/local GPU_PARTITION = \"${PARTITION_NAME}\"/" \
    "${JOB_SUBMIT_SRC}")"
EPILOG_CONTENT="$(cat "${EPILOG_SRC}")"
HEADROOM_CONTENT="$(cat "${HEADROOM_SRC}")"
if [ "${CGROUP_PLUGIN}" = "cgroup/v1" ]; then
    HEADROOM_CONTENT="$(printf '%s\n' "${HEADROOM_CONTENT}" \
        | sed 's/^MemoryMax=/# MemoryMax=/' \
        | sed 's/^# MemoryLimit=/MemoryLimit=/')"
fi

GPU_PERMS_UNIT_CONTENT="$(cat <<'EOF'
[Unit]
Description=Enforce Lab GPU compute device permissions (0660 root:gpu-monitor)
After=local-fs.target systemd-udev-settle.service nvidia-persistenced.service
Before=slurmd.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c '/usr/bin/nvidia-smi -L >/dev/null 2>&1 || true; if [ -x /usr/bin/nvidia-modprobe ]; then /usr/bin/nvidia-modprobe -u -c=0 || true; fi; if ls /dev/nvidia[0-9]* >/dev/null 2>&1; then chown root:gpu-monitor /dev/nvidia[0-9]* && chmod 0660 /dev/nvidia[0-9]*; fi'

[Install]
WantedBy=multi-user.target
EOF
)"

GPU_MONITOR_GID_PREVIEW="$(getent group gpu-monitor 2>/dev/null | cut -d: -f3 || true)"
if [ -z "${GPU_MONITOR_GID_PREVIEW}" ]; then
    GPU_MONITOR_GID_PREVIEW="<gpu-monitor-gid>"
fi
NVIDIA_MODPROBE_CONF_PREVIEW="$(cat <<EOF
# Managed by LabRack pilot setup: persist 0660 root:gpu-monitor on /dev/nvidia* creation
options nvidia NVreg_DeviceFileGID=${GPU_MONITOR_GID_PREVIEW} NVreg_DeviceFileMode=0660
EOF
)"

if [ "$DRY_RUN" -eq 1 ]; then
    echo ""
    echo "--- [DRY-RUN] /etc/slurm/slurm.conf ---"
    echo "${SLURM_CONF_CONTENT}"
    echo ""
    echo "--- [DRY-RUN] /etc/slurm/cli_filter.lua ---"
    echo "${CLI_FILTER_CONTENT}"

    echo "--- [DRY-RUN] /etc/slurm/cgroup.conf ---"
    echo "${CGROUP_CONF_CONTENT}"
    echo ""
    echo "--- [DRY-RUN] /etc/slurm/gres.conf ---"
    echo "${GRES_CONF_CONTENT}"
    echo ""
    echo "--- [DRY-RUN] /etc/udev/rules.d/99-labrack-permissions.rules ---"
    echo "${UDEV_RULE_CONTENT}"
    echo ""
    echo "--- [DRY-RUN] /etc/modprobe.d/nvidia-labrack.conf ---"
    echo "${NVIDIA_MODPROBE_CONF_PREVIEW}"
    echo ""
    echo "--- [DRY-RUN] /etc/slurm/prolog_gpu_acl.sh ---"
    echo "${PROLOG_CONTENT}"
    echo ""
    echo "--- [DRY-RUN] /etc/slurm/epilog_gpu_acl.sh ---"
    echo "${EPILOG_CONTENT}"
    echo ""
    echo "--- [DRY-RUN] /etc/systemd/system/user-.slice.d/lab-headroom.conf ---"
    echo "${HEADROOM_CONTENT}"
    echo ""
    echo "--- [DRY-RUN] /etc/systemd/system/labrack-gpu-perms.service ---"
    echo "${GPU_PERMS_UNIT_CONTENT}"
    echo ""
    echo "--- [DRY-RUN] QOS & Service Account Plan ---"
    echo "    GPU Hardening: /etc/modprobe.d/nvidia-labrack.conf (NVreg_DeviceFileMode=0660) + strip setuid on /usr/bin/nvidia-modprobe (dpkg-statoverride 0755) + enable labrack-gpu-perms.service"
    echo "    CLI Symlinks:  /usr/local/bin/labrack -> /opt/labrack/.venv/bin/labrack, /usr/local/bin/lab -> /opt/labrack/.venv/bin/lab, /usr/local/bin/labrack-mcp -> /opt/labrack/.venv/bin/labrack-mcp"
    echo "    Groups/Users: group 'gpu-monitor', service user 'labrack' (in gpu-monitor)"
    echo "    Slurm QOS:    dev (Prio=2000, 2h), normal (Prio=1000, 72h, MaxSubmit=5),"
    echo "                  long (Prio=1000, unlimited, PartitionTimeLimit, MaxSubmit=5, admin-only), priority (Prio=5000, unlimited, PartitionTimeLimit, admin-only),"
    echo "                  cpu_pool (Partition QOS on 'cpu', GrpTRES=cpu=${CPU_PART_MAX_CPUS},mem=${CPU_PART_MAX_MEM_MB}M,gres/gpu=0, MaxWall=24h, Flags=DenyOnLimit)"
    echo "    Slurm Admin:  labrack registered with AdminLevel=Operator (supports signed Nice -10000..+10000 & reservations)"
    if [ "${SKIP_SLURM_APT}" -eq 1 ]; then
        echo "    Slurm Pkg:    --skip-slurm-apt (using locally source-compiled Slurm 23.11)"
    else
        echo "    Slurm Pkg:    Ubuntu APT slurm-wlm (pinned via apt-mark hold)"
    fi
    echo ""
    echo "Dry-run complete. No host files or packages were modified."
    exit 0
fi

# 2. Install & version-pin official Ubuntu Slurm (or skip if source-compiled), MUNGE, MariaDB, and ACL tools
apt-get update -y
if [ "${SKIP_SLURM_APT}" -eq 1 ]; then
    echo "==> Skipping APT Slurm packages (--skip-slurm-apt); verifying local Slurm binaries..."
    for bin in slurmctld slurmd slurmdbd sacctmgr; do
        if ! command -v "${bin}" >/dev/null 2>&1; then
            echo "Error: '${bin}' not found on PATH. Run scripts/build_slurm_2311.sh first." >&2
            exit 1
        fi
    done
    slurmctld -V
    echo "==> Installing MUNGE, MariaDB, and acl packages..."
    DEBIAN_FRONTEND=noninteractive apt-get install -y munge mariadb-server acl
    apt-mark hold munge
    if ! getent group slurm >/dev/null 2>&1; then
        groupadd -r slurm
    fi
    if ! id slurm >/dev/null 2>&1; then
        useradd -r -g slurm -s /usr/sbin/nologin -d /var/spool/slurm slurm
    fi
else
    echo "==> Installing official Ubuntu Slurm, MUNGE, MariaDB, and acl packages..."
    DEBIAN_FRONTEND=noninteractive apt-get install -y \
        slurm-wlm slurmctld slurmd slurmdbd slurm-client slurm-wlm-basic-plugins munge mariadb-server acl

    echo "==> Pinning Slurm & MUNGE packages via apt-mark hold..."
    apt-mark hold slurm-wlm slurmctld slurmd slurmdbd slurm-client munge
fi

# Require both Lua plugins from the selected installation before writing slurm.conf.
if [ "${SKIP_SLURM_APT}" -eq 1 ]; then
    CLI_FILTER_PLUGIN=/usr/lib/slurm/cli_filter_lua.so
    JOB_SUBMIT_PLUGIN=/usr/lib/slurm/job_submit_lua.so
else
    CLI_FILTER_PLUGIN="$(dpkg-query -L slurm-wlm-basic-plugins | grep '/cli_filter_lua\.so$' || true)"
    JOB_SUBMIT_PLUGIN="$(dpkg-query -L slurm-wlm-basic-plugins | grep '/job_submit_lua\.so$' || true)"
fi
if [ ! -f "${CLI_FILTER_PLUGIN}" ]; then
    echo "Error: ${CLI_FILTER_PLUGIN} is missing. Install the matching Slurm plugin or build Slurm with Lua." >&2
    exit 1
fi
if [ ! -f "${JOB_SUBMIT_PLUGIN}" ]; then
    echo "Error: ${JOB_SUBMIT_PLUGIN} is missing. Install the matching Slurm plugin or build Slurm with Lua." >&2
    exit 1
fi

# 3. Provision gpu-monitor group and non-root labrack service account
echo "==> Provisioning gpu-monitor group and labrack service account..."
if ! getent group gpu-monitor >/dev/null 2>&1; then
    groupadd -r gpu-monitor
fi
if ! id labrack >/dev/null 2>&1; then
    useradd -r -s /usr/sbin/nologin -G gpu-monitor labrack
else
    usermod -aG gpu-monitor labrack
fi

# 4. Configure local MUNGE
if [ ! -f /etc/munge/munge.key ]; then
    echo "==> Generating local /etc/munge/munge.key..."
    dd if=/dev/urandom bs=1 count=1024 of=/etc/munge/munge.key status=none
fi
chown munge:munge /etc/munge/munge.key
chmod 400 /etc/munge/munge.key
systemctl enable --now munge
munge -n | unmunge >/dev/null
echo "==> MUNGE verified."

# 5. Configure localhost MariaDB for slurmdbd
systemctl enable --now mariadb
DB_PASS_FILE="/etc/slurm/.slurmdbd_db_pass"
mkdir -p /etc/slurm /var/spool/slurm/ctld /var/spool/slurm/d /var/log/slurm
if [ -f "${DB_PASS_FILE}" ]; then
    DB_PASS="$(cat "${DB_PASS_FILE}")"
else
    DB_PASS="$(openssl rand -hex 24)"
    printf '%s' "${DB_PASS}" > "${DB_PASS_FILE}"
    chmod 600 "${DB_PASS_FILE}"
fi

mysql -u root <<SQL
CREATE DATABASE IF NOT EXISTS slurm_acct_db;
CREATE USER IF NOT EXISTS 'slurm'@'127.0.0.1' IDENTIFIED BY '${DB_PASS}';
CREATE USER IF NOT EXISTS 'slurm'@'localhost' IDENTIFIED BY '${DB_PASS}';
ALTER USER 'slurm'@'127.0.0.1' IDENTIFIED BY '${DB_PASS}';
ALTER USER 'slurm'@'localhost' IDENTIFIED BY '${DB_PASS}';
GRANT ALL PRIVILEGES ON slurm_acct_db.* TO 'slurm'@'127.0.0.1';
GRANT ALL PRIVILEGES ON slurm_acct_db.* TO 'slurm'@'localhost';
FLUSH PRIVILEGES;
SQL

# 6. Write Slurm configs, Lua plugins, systemd memory-pool drop-in, and labrack-allocate helper
printf '%s\n' "${CLI_FILTER_CONTENT}" > /etc/slurm/cli_filter.lua
chown root:root /etc/slurm/cli_filter.lua
chmod 644 /etc/slurm/cli_filter.lua
printf '%s\n' "${JOB_SUBMIT_CONTENT}" > /etc/slurm/job_submit.lua
chown root:root /etc/slurm/job_submit.lua
chmod 644 /etc/slurm/job_submit.lua
if [ -f "${SCOPE_DROPIN_SRC}" ]; then
    mkdir -p /etc/systemd/system/slurmstepd.scope.d
    install -m 0644 "${SCOPE_DROPIN_SRC}" /etc/systemd/system/slurmstepd.scope.d/lab-memory-pool.conf
    systemctl daemon-reload
fi
if [ -f "${ALLOCATE_SRC}" ] && command -v gcc >/dev/null 2>&1; then
    echo "==> Building /usr/local/bin/labrack-allocate against local Slurm headers..."
    TMP_ALLOC="/usr/local/bin/labrack-allocate.new"
    if gcc -O2 -Wall -Wextra -I/usr/include "${ALLOCATE_SRC}" -lslurm -o "${TMP_ALLOC}" && "${TMP_ALLOC}" --version; then
        mv -f "${TMP_ALLOC}" /usr/local/bin/labrack-allocate
        chmod 0755 /usr/local/bin/labrack-allocate
    else
        rm -f "${TMP_ALLOC}"
        echo "Error: failed to build/verify labrack-allocate (previous binary retained if present)." >&2
        exit 1
    fi
fi
printf '%s\n' "${SLURM_CONF_CONTENT}" > /etc/slurm/slurm.conf
printf '%s\n' "${CGROUP_CONF_CONTENT}" > /etc/slurm/cgroup.conf
printf '%s\n' "${GRES_CONF_CONTENT}" > /etc/slurm/gres.conf
printf '%s\n' "${PROLOG_CONTENT}" > /etc/slurm/prolog_gpu_acl.sh
printf '%s\n' "${EPILOG_CONTENT}" > /etc/slurm/epilog_gpu_acl.sh

cat > /etc/slurm/slurmdbd.conf <<EOF
AuthType=auth/munge
DbdHost=${HOSTNAME_SHORT}
DbdAddr=127.0.0.1
DbdPort=6819
SlurmUser=slurm
LogFile=/var/log/slurm/slurmdbd.log
PidFile=/var/spool/slurm/slurmdbd.pid
StorageType=accounting_storage/mysql
StorageHost=127.0.0.1
StoragePort=3306
StorageUser=slurm
StoragePass=${DB_PASS}
StorageLoc=slurm_acct_db
EOF

chown -R slurm:slurm /var/spool/slurm /var/log/slurm
chown slurm:slurm /etc/slurm/slurmdbd.conf
chmod 600 /etc/slurm/slurmdbd.conf
chmod 644 /etc/slurm/slurm.conf /etc/slurm/cgroup.conf /etc/slurm/gres.conf
chown root:root /etc/slurm/prolog_gpu_acl.sh /etc/slurm/epilog_gpu_acl.sh
chmod 755 /etc/slurm/prolog_gpu_acl.sh /etc/slurm/epilog_gpu_acl.sh

# 7. Install proactive GPU permissions (0660 root:gpu-monitor) & systemd user-.slice headroom cap
echo "==> Installing proactive GPU permissions (0660 root:gpu-monitor) and user-.slice headroom drop-in..."
GPU_MONITOR_GID="$(getent group gpu-monitor | cut -d: -f3)"
mkdir -p /etc/modprobe.d
cat > /etc/modprobe.d/nvidia-labrack.conf <<EOF
# Managed by LabRack pilot setup: persist 0660 root:gpu-monitor on /dev/nvidia* creation
options nvidia NVreg_DeviceFileGID=${GPU_MONITOR_GID} NVreg_DeviceFileMode=0660
EOF
chmod 644 /etc/modprobe.d/nvidia-labrack.conf
if command -v update-initramfs >/dev/null 2>&1; then
    echo "==> Updating initramfs so /etc/modprobe.d/nvidia-labrack.conf takes effect on reboot..."
    update-initramfs -u || true
fi

printf '%s\n' "${UDEV_RULE_CONTENT}" > /etc/udev/rules.d/99-labrack-permissions.rules
chmod 644 /etc/udev/rules.d/99-labrack-permissions.rules
udevadm control --reload-rules
udevadm trigger --sysname-match='nvidia[0-9]*' || true

# Strip setuid from nvidia-modprobe so unprivileged users cannot reset /dev/nvidia* back to 0666
# when NVreg_ModifyDeviceFiles=1 is active in the NVIDIA kernel driver.
if [ -e /usr/bin/nvidia-modprobe ]; then
    if command -v dpkg-statoverride >/dev/null 2>&1; then
        if ! dpkg-statoverride --list /usr/bin/nvidia-modprobe >/dev/null 2>&1; then
            dpkg-statoverride --update --add root root 0755 /usr/bin/nvidia-modprobe
        fi
    fi
    chmod 0755 /usr/bin/nvidia-modprobe
fi

# Apply 0660 root:gpu-monitor immediately and persist across reboots (covers drivers without sysfs uevent)
if ls /dev/nvidia[0-9]* >/dev/null 2>&1; then
    chown root:gpu-monitor /dev/nvidia[0-9]*
    chmod 0660 /dev/nvidia[0-9]*
fi
printf '%s\n' "${GPU_PERMS_UNIT_CONTENT}" > /etc/systemd/system/labrack-gpu-perms.service
chmod 644 /etc/systemd/system/labrack-gpu-perms.service

mkdir -p /etc/systemd/system/user-.slice.d
printf '%s\n' "${HEADROOM_CONTENT}" > /etc/systemd/system/user-.slice.d/lab-headroom.conf
chmod 644 /etc/systemd/system/user-.slice.d/lab-headroom.conf
systemctl daemon-reload
systemctl enable --now labrack-gpu-perms.service

# Expose labrack / lab / labrack-mcp CLIs on default non-login PATH (/usr/local/bin)
mkdir -p /usr/local/bin
ln -sf /opt/labrack/.venv/bin/labrack /usr/local/bin/labrack
ln -sf /opt/labrack/.venv/bin/lab /usr/local/bin/lab
ln -sf /opt/labrack/.venv/bin/labrack-mcp /usr/local/bin/labrack-mcp

# 8. Start slurmdbd -> initialize cluster, 4-tier QOS, Operator account, and local human users -> start slurmctld & slurmd
echo "==> Starting slurmdbd..."
systemctl enable --now slurmdbd
for _ in $(seq 1 15); do
    if sacctmgr -n show cluster >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

echo "==> Configuring Slurm cluster, 4-tier QOS (dev/normal/long/priority), and lab account..."
sacctmgr -i add cluster "${CLUSTER_NAME}" || true

# dev: short interactive GPU lease (1 GPU, 1 active job, 2h max, elevated priority)
# Note: MaxTRESPerJob=gres/gpu=1 is applied after slurmctld registers the gres/gpu TRES with slurmdbd.
sacctmgr -i add qos dev || true
sacctmgr -i modify qos dev set \
    Priority=2000 \
    MaxWall=02:00:00 \
    MaxJobsPerUser=1 \
    MaxSubmitJobsPerUser=2 \
    Flags=DenyOnLimit

# normal: default batch training (72h max, MaxSubmitJobsPerUser=5 anti-Agent cap)
sacctmgr -i add qos normal || true
sacctmgr -i modify qos normal set \
    Priority=1000 \
    MaxWall=3-00:00:00 \
    MaxSubmitJobsPerUser=5

# long: admin-granted extended walltime (unlimited via PartitionTimeLimit, same Priority=1000 as normal so no queue jump)
sacctmgr -i add qos long || true
sacctmgr -i modify qos long set \
    Priority=1000 \
    MaxWall=-1 \
    Flags=PartitionTimeLimit \
    MaxSubmitJobsPerUser=5

# priority: admin-granted urgent exception (unlimited via PartitionTimeLimit, non-preemptive, not in user default QOS list)
sacctmgr -i add qos priority || true
sacctmgr -i modify qos priority set \
    Priority=5000 \
    MaxWall=-1 \
    Flags=PartitionTimeLimit

# main_gpu_only: Partition QOS attached to PartitionName=main rejecting 0-GPU bypass
sacctmgr -i add qos main_gpu_only || true
sacctmgr -i modify qos main_gpu_only set \
    Flags=DenyOnLimit

# cpu_pool: Partition QOS attached to PartitionName=cpu enforcing asymmetric 45% CPU/RAM ceiling
# Flags=DenyOnLimit rejects GPU requests on `-p cpu` immediately at submission time instead of queuing forever.
sacctmgr -i add qos cpu_pool || true
sacctmgr -i modify qos cpu_pool set \
    GrpTRES=cpu=${CPU_PART_MAX_CPUS},mem=${CPU_PART_MAX_MEM_MB}M \
    MaxWall=1-00:00:00 \
    Flags=DenyOnLimit

sacctmgr -i add account lab Description="Lab Shared Account" Organization="Lab" || true
sacctmgr -i modify account lab set QOS=dev,normal DefaultQOS=normal
sacctmgr -i modify account root set QOS=dev,normal,long,priority DefaultQOS=normal || true

# Grant labrack Slurm AdminLevel=Operator so Route-2 scontrol can apply signed Nice (-10000..+10000),
# QOS promotions (long/priority), and native Exclusive Reservations without running as root.
sacctmgr -i add user labrack Account=lab DefaultAccount=lab AdminLevel=Operator || true
sacctmgr -i modify user labrack set AdminLevel=Operator QOS=dev,normal,long,priority DefaultQOS=normal || true

# Register all existing local human users (UID 1000..65533)
echo "==> Registering existing local users into Slurm account 'lab' (QOS=dev,normal)..."
while IFS=: read -r username _ uid _ _ _ _; do
    if [ "${uid}" -ge 1000 ] && [ "${uid}" -lt 65534 ]; then
        sacctmgr -i add user "${username}" Account=lab DefaultAccount=lab || true
        sacctmgr -i modify user "${username}" set QOS=dev,normal DefaultQOS=normal || true
    fi
done < /etc/passwd

echo "==> Starting slurmctld to register gres/gpu TRES with slurmdbd..."
systemctl enable --now slurmctld
for _ in $(seq 1 15); do
    if sacctmgr -n show tres 2>/dev/null | grep -qE 'gres[[:space:]]+gpu'; then
        break
    fi
    sleep 1
done

echo "==> Applying MaxTRESPerJob=gres/gpu=1 to dev QOS, MinTRESPerJob=gres/gpu=1 to main_gpu_only QOS, and gres/gpu=0 ceiling to cpu_pool QOS..."
sacctmgr -i modify qos dev set MaxTRESPerJob=gres/gpu=1
sacctmgr -i modify qos main_gpu_only set MinTRESPerJob=gres/gpu=1 Flags=DenyOnLimit
sacctmgr -i modify qos cpu_pool set GrpTRES=cpu=${CPU_PART_MAX_CPUS},mem=${CPU_PART_MAX_MEM_MB}M,gres/gpu=0 Flags=DenyOnLimit

echo "==> Starting slurmd..."
systemctl enable --now slurmd
sleep 2

echo ""
echo "==> Pilot Node Health Check:"
sinfo -N -l
echo ""
sacctmgr show qos format=Name%10,Priority%8,MaxWall%12,MaxJobsPU%10,MaxSubmitPU%12,MaxTRES%16
echo ""
if [ -r /proc/driver/nvidia/params ]; then
    LOADED_DEV_MODE="$(awk '/^DeviceFileMode:/ {print $2}' /proc/driver/nvidia/params 2>/dev/null || true)"
    LOADED_DEV_GID="$(awk '/^DeviceFileGID:/ {print $2}' /proc/driver/nvidia/params 2>/dev/null || true)"
    if [ "${LOADED_DEV_MODE}" != "432" ] || [ "${LOADED_DEV_GID}" != "${GPU_MONITOR_GID}" ]; then
        echo "WARNING: Loaded NVIDIA kernel module still reports DeviceFileMode=${LOADED_DEV_MODE:-unknown} DeviceFileGID=${LOADED_DEV_GID:-unknown}"
        echo "         (expected DeviceFileMode=432 [octal 0660] DeviceFileGID=${GPU_MONITOR_GID})."
        echo "         Reboot the workstation in a maintenance window so /etc/modprobe.d/nvidia-labrack.conf"
        echo "         takes effect and root nvidia-smi/nvidia-modprobe calls never drift /dev/nvidia* back to 0666."
        echo ""
    fi
fi
echo "Pilot setup completed cleanly. Next: run scripts/smoke_test_pilot.sh"
