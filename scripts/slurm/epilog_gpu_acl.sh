#!/usr/bin/env bash
# Slurm Epilog: Revoke per-job GPU device ACLs when no other active RUNNING job
# of SLURM_JOB_USER holds the same /dev/nvidia<idx>.
#
# Fails closed (revokes ACL) when squeue/scontrol shows no other active RUNNING
# job of SLURM_JOB_USER holding that GPU device.
#
# Install to: /etc/slurm/epilog_gpu_acl.sh (chown root:root, chmod 0755)
# Configure in slurm.conf: Epilog=/etc/slurm/epilog_gpu_acl.sh

set -euo pipefail
export LC_ALL=C

JOB_USER="${SLURM_JOB_USER:-}"
if [ -z "${JOB_USER}" ]; then
    echo "epilog_gpu_acl: SLURM_JOB_USER is required" >&2
    exit 1
fi

if ! [[ "${JOB_USER}" =~ ^[a-z_][a-z0-9_.-]*[$]?$ ]]; then
    echo "epilog_gpu_acl: invalid SLURM_JOB_USER '${JOB_USER}'" >&2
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
            echo "epilog_gpu_acl: invalid GPU device range '${tok}' in '${RAW_GPUS}'" >&2
            exit 1
        fi
        for ((i = start_i; i <= end_i; i++)); do
            GPU_INDICES+=("${i}")
        done
    elif [[ "${tok}" =~ ^[0-9]+$ ]]; then
        GPU_INDICES+=("$((10#${tok}))")
    else
        echo "epilog_gpu_acl: invalid GPU device index '${tok}' in '${RAW_GPUS}'" >&2
        exit 1
    fi
done

if [ "${#GPU_INDICES[@]}" -eq 0 ]; then
    exit 0
fi

declare -A HELD_INDICES=()
if command -v squeue >/dev/null 2>&1; then
    OTHER_JOBS="$(squeue -h -u "${JOB_USER}" -t RUNNING -o "%i" 2>/dev/null || true)"
    for other_jid in ${OTHER_JOBS}; do
        [ -n "${other_jid}" ] || continue
        if [ -n "${SLURM_JOB_ID:-}" ] && [ "${other_jid}" = "${SLURM_JOB_ID}" ]; then
            continue
        fi
        if ! [[ "${other_jid}" =~ ^[0-9]+(_[0-9]+)?$ ]]; then
            continue
        fi
        if command -v scontrol >/dev/null 2>&1; then
            JOB_INFO="$(scontrol show job -d -o "${other_jid}" 2>/dev/null || true)"
            if [ -n "${JOB_INFO}" ]; then
                while IFS= read -r idx_spec; do
                    [ -n "${idx_spec}" ] || continue
                    IFS=',' read -ra parts <<< "${idx_spec}"
                    for part in "${parts[@]}"; do
                        if [[ "${part}" =~ ^([0-9]+)-([0-9]+)$ ]]; then
                            start_i=$((10#${BASH_REMATCH[1]}))
                            end_i=$((10#${BASH_REMATCH[2]}))
                            if [ "${start_i}" -le "${end_i}" ]; then
                                for ((i = start_i; i <= end_i; i++)); do
                                    HELD_INDICES["${i}"]=1
                                done
                            fi
                        elif [[ "${part}" =~ ^[0-9]+$ ]]; then
                            HELD_INDICES["$((10#${part}))"]=1
                        fi
                    done
                done < <(printf '%s\n' "${JOB_INFO}" | grep -oE 'IDX:[0-9,-]+' | sed 's/^IDX://' || true)
            fi
        fi
    done
fi

DEV_DIR="${LABRACK_DEV_DIR:-${LABGPU_DEV_DIR:-/dev}}"
for idx in "${GPU_INDICES[@]}"; do
    if [ -n "${HELD_INDICES[${idx}]:-}" ]; then
        continue
    fi
    setfacl -x "u:${JOB_USER}" "${DEV_DIR}/nvidia${idx}" || true
done

# Revoke NVIDIA control-device ACLs only when the user holds no other active
# RUNNING GPU job on this node.
if [ "${#HELD_INDICES[@]}" -eq 0 ]; then
    for ctrl in nvidiactl nvidia-uvm nvidia-uvm-tools nvidia-modeset; do
        if [ -e "${DEV_DIR}/${ctrl}" ]; then
            setfacl -x "u:${JOB_USER}" "${DEV_DIR}/${ctrl}" || true
        fi
    done
fi
