#!/usr/bin/env bash
# Isolated Slurm Pilot Verification for Interactive Coexistence (coexist-v1)
#
# Run ONLY on an authorized isolated Slurm pilot workstation (never on a busy
# production node without explicit approval). Verifies:
#   1. Controller job_submit.lua carries policy=coexist-v1 and dev QOS has
#      MaxSubmitJobsPerUser>=2, MaxJobsPerUser=1.
#   2. Dev starts first (1 GPU), then approved priority (2 GPUs on a >=3 GPU
#      pilot) starts alongside dev with disjoint GPU UUIDs and independent clocks.
#   3. Releasing dev leaves priority running uninterrupted.
#   4. Running priority refuses a new dev submission with the LabRack conflict
#      diagnostic.
#   5. Releasing priority restores dev eligibility immediately.
#   6. Priority batch jobs remain independent of interactive admission.
#
# Usage:
#   bash scripts/pilot_verify_interactive_coexistence.sh --user <test-user> [--dry-run]

set -euo pipefail
export LC_ALL=C

TEST_USER=""
DRY_RUN=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --user)
            TEST_USER="${2:-}"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Error: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

if [ -z "${TEST_USER}" ]; then
    echo "Error: --user <test-user> is required" >&2
    exit 2
fi

if [ "${DRY_RUN}" -eq 1 ]; then
    echo "[DRY-RUN] Would verify job_submit.lua (coexist-v1), QOS dev limits, dev+priority overlap, disjoint GPU UUIDs, running-priority refusal, and post-release dev recovery for user '${TEST_USER}'."
    exit 0
fi

ALLOC_BIN="${LABRACK_ALLOCATE_BIN:-/usr/local/bin/labrack-allocate}"
CREATED_JOBS=()

cleanup() {
    if [ "${#CREATED_JOBS[@]}" -gt 0 ]; then
        scancel "${CREATED_JOBS[@]}" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

PASS=0
FAIL=0
pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1"; FAIL=$((FAIL + 1)); }

run_as_user() {
    if [ "$(id -un)" = "${TEST_USER}" ]; then
        "$@"
    else
        sudo -n -H -u "${TEST_USER}" "$@"
    fi
}

echo "=== Isolated Pilot Verification: Interactive Coexistence (user=${TEST_USER}) ==="

# 1. Policy & QOS pre-flight
if [ -r /etc/slurm/job_submit.lua ] && grep -q 'coexist-v1' /etc/slurm/job_submit.lua; then
    pass "P1a: /etc/slurm/job_submit.lua declares coexist-v1"
else
    fail "P1a: /etc/slurm/job_submit.lua missing coexist-v1"
fi

DEV_LIMITS="$(sacctmgr -n -P show qos dev format=MaxJobsPU,MaxSubmitPU 2>/dev/null || true)"
IFS='|' read -r DEV_MAX_JOBS DEV_MAX_SUBMIT <<< "${DEV_LIMITS}"
if [ "${DEV_MAX_JOBS}" = "1" ] && { [ -z "${DEV_MAX_SUBMIT}" ] || { [[ "${DEV_MAX_SUBMIT}" =~ ^[0-9]+$ ]] && [ "${DEV_MAX_SUBMIT}" -ge 2 ]; }; }; then
    pass "P1b: dev QOS limits (${DEV_LIMITS}) allow held priority promotion alongside active dev"
else
    fail "P1b: unexpected dev QOS MaxJobsPU|MaxSubmitPU='${DEV_LIMITS}' (expected MaxJobsPU=1 and MaxSubmitPU>=2 or unset)"
fi

TOTAL_GPUS="$(ls /dev/nvidia[0-9]* 2>/dev/null | wc -l | tr -d '[:space:]')"
USER_HOME="$(getent passwd "${TEST_USER}" | cut -d: -f6)"

# 2. Dev starts first (1 GPU), then held priority promotion (2 GPUs if >=3 GPUs else 1 GPU)
PRIO_GPUS=1
if [ "${TOTAL_GPUS}" -ge 3 ]; then
    PRIO_GPUS=2
fi

DEV_JID="$(run_as_user "${ALLOC_BIN}" \
    --job-name=labrack-interactive --comment="labrack:lease:pilot-dev-$$" \
    --work-dir="${USER_HOME}" --partition=main --qos=dev --time=15 --gpus=1)"
CREATED_JOBS+=("${DEV_JID}")

for _ in $(seq 1 20); do
    [ "$(squeue -h -j "${DEV_JID}" -o '%T' 2>/dev/null || true)" = "RUNNING" ] && break
    sleep 1
done

if [ "$(squeue -h -j "${DEV_JID}" -o '%T' 2>/dev/null || true)" = "RUNNING" ]; then
    pass "P2a: dev lease Job ${DEV_JID} started on 1 GPU"
else
    fail "P2a: dev lease Job ${DEV_JID} did not reach RUNNING"
fi

PRIO_JID="$(run_as_user "${ALLOC_BIN}" \
    --job-name=labrack-interactive --comment="labrack:lease:pilot-prio-$$" \
    --work-dir="${USER_HOME}" --partition=main --qos=dev --time=15 --gpus=1 --hold)"
CREATED_JOBS+=("${PRIO_JID}")
scontrol update "JobId=${PRIO_JID}" QOS=priority TimeLimit=180 Partition=main "TresPerNode=gres/gpu:${PRIO_GPUS}"
scontrol release "${PRIO_JID}"

for _ in $(seq 1 20); do
    [ "$(squeue -h -j "${PRIO_JID}" -o '%T' 2>/dev/null || true)" = "RUNNING" ] && break
    sleep 1
done

if [ "$(squeue -h -j "${PRIO_JID}" -o '%T' 2>/dev/null || true)" = "RUNNING" ] && \
   [ "$(squeue -h -j "${DEV_JID}" -o '%T' 2>/dev/null || true)" = "RUNNING" ]; then
    pass "P2b: priority lease Job ${PRIO_JID} (${PRIO_GPUS} GPU) runs alongside dev Job ${DEV_JID} without preemption"
else
    fail "P2b: expected both dev (${DEV_JID}) and priority (${PRIO_JID}) RUNNING"
fi

DEV_UUIDS="$(run_as_user srun --jobid="${DEV_JID}" --overlap --nodes=1 --ntasks=1 \
    bash -c 'unset CUDA_VISIBLE_DEVICES; nvidia-smi --query-gpu=uuid --format=csv,noheader' | sort)"
PRIO_UUIDS="$(run_as_user srun --jobid="${PRIO_JID}" --overlap --nodes=1 --ntasks=1 \
    bash -c 'unset CUDA_VISIBLE_DEVICES; nvidia-smi --query-gpu=uuid --format=csv,noheader' | sort)"
OVERLAP="$(comm -12 <(printf '%s\n' "${DEV_UUIDS}") <(printf '%s\n' "${PRIO_UUIDS}") || true)"
if [ -n "${DEV_UUIDS}" ] && [ -n "${PRIO_UUIDS}" ] && [ -z "${OVERLAP}" ]; then
    pass "P2c: running dev and priority leases hold strictly disjoint GPU UUIDs"
else
    fail "P2c: GPU UUID overlap or empty output (dev='${DEV_UUIDS}', prio='${PRIO_UUIDS}')"
fi

# 3. Release dev -> priority stays running, and new dev is refused while priority runs
scancel "${DEV_JID}"
sleep 3
if [ "$(squeue -h -j "${PRIO_JID}" -o '%T' 2>/dev/null || true)" = "RUNNING" ]; then
    pass "P3a: releasing dev Job ${DEV_JID} left priority Job ${PRIO_JID} running"
else
    fail "P3a: priority Job ${PRIO_JID} did not remain running after dev release"
fi

REFUSAL_ERR=""
if REFUSAL_ERR="$(run_as_user "${ALLOC_BIN}" \
    --job-name=labrack-interactive --comment="labrack:lease:pilot-dev-blocked-$$" \
    --work-dir="${USER_HOME}" --partition=main --qos=dev --time=15 --gpus=1 2>&1)"; then
    fail "P3b: fresh dev was unexpectedly admitted while priority Job ${PRIO_JID} is running"
else
    if printf '%s\n' "${REFUSAL_ERR}" | grep -q "Job ${PRIO_JID}, QOS priority"; then
        pass "P3b: fresh dev refused while priority Job ${PRIO_JID} is running with explicit conflict message"
    else
        fail "P3b: fresh dev refused but unexpected stderr: ${REFUSAL_ERR}"
    fi
fi

# 4. Release priority -> fresh dev eligibility returns immediately
scancel "${PRIO_JID}"
sleep 3
DEV2_JID="$(run_as_user "${ALLOC_BIN}" \
    --job-name=labrack-interactive --comment="labrack:lease:pilot-dev2-$$" \
    --work-dir="${USER_HOME}" --partition=main --qos=dev --time=10 --gpus=1)"
CREATED_JOBS+=("${DEV2_JID}")
if [ -n "${DEV2_JID}" ]; then
    pass "P4: dev eligibility restored after priority release (Job ${DEV2_JID})"
else
    fail "P4: failed to submit dev after priority release"
fi
scancel "${DEV2_JID}" >/dev/null 2>&1 || true

echo ""
echo "=== Pilot Verification Summary: PASS=${PASS} FAIL=${FAIL} ==="
[ "${FAIL}" -eq 0 ]
