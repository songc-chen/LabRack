#!/usr/bin/env bash
# Slurm Prolog: Grant per-job GPU device ACLs strictly to allocated /dev/nvidia<idx>.
#
# Paired with scripts/udev/99-labrack-permissions.rules (0660 root:gpu-monitor) and
# scripts/slurm/epilog_gpu_acl.sh so raw SSH sessions cannot access GPUs while
# active Slurm jobs (lab dev / lab run / srun / sbatch) retain normal CUDA access.
#
# Install to: /etc/slurm/prolog_gpu_acl.sh (chown root:root, chmod 0755)
# Configure in slurm.conf: Prolog=/etc/slurm/prolog_gpu_acl.sh

set -euo pipefail
export LC_ALL=C

JOB_USER="${SLURM_JOB_USER:-}"
if [ -z "${JOB_USER}" ]; then
    echo "prolog_gpu_acl: SLURM_JOB_USER is required" >&2
    exit 1
fi

if ! [[ "${JOB_USER}" =~ ^[a-z_][a-z0-9_.-]*[$]?$ ]]; then
    echo "prolog_gpu_acl: invalid SLURM_JOB_USER '${JOB_USER}'" >&2
    exit 1
fi

RAW_GPUS="${SLURM_JOB_GPUS:-}"
if [ -z "${RAW_GPUS}" ]; then
    RAW_GPUS="${CUDA_VISIBLE_DEVICES:-}"
fi
if [ -z "${RAW_GPUS}" ]; then
    RAW_GPUS="${GPU_DEVICE_ORDINAL:-}"
fi

if [ -z "${RAW_GPUS}" ]; then
    exit 0
fi

GPU_INDICES=()
IFS=',' read -ra RAW_TOKENS <<< "${RAW_GPUS}"
for raw_tok in "${RAW_TOKENS[@]}"; do
    tok="${raw_tok//[[:space:]]/}"
    case "${tok}" in
        ""|NoDevFiles|Void|-1)
            continue
            ;;
    esac
    if [[ "${tok}" =~ ^([0-9]+)-([0-9]+)$ ]]; then
        start_i=$((10#${BASH_REMATCH[1]}))
        end_i=$((10#${BASH_REMATCH[2]}))
        if [ "${start_i}" -gt "${end_i}" ]; then
            echo "prolog_gpu_acl: invalid GPU device range '${tok}' in '${RAW_GPUS}'" >&2
            exit 1
        fi
        for ((i = start_i; i <= end_i; i++)); do
            GPU_INDICES+=("${i}")
        done
    elif [[ "${tok}" =~ ^[0-9]+$ ]]; then
        GPU_INDICES+=("$((10#${tok}))")
    else
        echo "prolog_gpu_acl: invalid GPU device index '${tok}' in '${RAW_GPUS}'" >&2
        exit 1
    fi
done

if [ "${#GPU_INDICES[@]}" -eq 0 ]; then
    exit 0
fi

DEV_DIR="${LABRACK_DEV_DIR:-${LABGPU_DEV_DIR:-/dev}}"
for idx in "${GPU_INDICES[@]}"; do
    setfacl -m "u:${JOB_USER}:rw" "${DEV_DIR}/nvidia${idx}"
done

# Grant matching ACLs on NVIDIA control devices so Slurm GPU jobs continue to
# work when NVreg_DeviceFileMode=0660 / NVreg_DeviceFileGID=gpu-monitor is active.
for ctrl in nvidiactl nvidia-uvm nvidia-uvm-tools nvidia-modeset; do
    if [ -e "${DEV_DIR}/${ctrl}" ]; then
        setfacl -m "u:${JOB_USER}:rw" "${DEV_DIR}/${ctrl}" || true
    fi
done
