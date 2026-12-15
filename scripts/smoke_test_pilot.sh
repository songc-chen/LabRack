#!/usr/bin/env bash
# Seam 2: Real Pilot Workstation Smoke Test Suite (Non-Destructive)
#
# Verifies real Slurm kernel cgroup GPU isolation, whole-GPU exclusivity,
# interactive dev QOS, process-tree cleanup (proctrack/cgroup), anti-Agent
# MaxSubmitJobsPerUser cap, and (optionally) native Exclusive Reservations.
#
# Usage:
#   bash scripts/smoke_test_pilot.sh [--with-admin-tests] [--as-user <regular-user>]

set -euo pipefail
export LC_ALL=C

WITH_ADMIN=0
AS_USER=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --with-admin-tests)
            WITH_ADMIN=1
            shift
            ;;
        --as-user)
            if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
                echo "Error: --as-user requires a username" >&2
                exit 2
            fi
            AS_USER="$2"
            shift 2
            ;;
        -h|--help)
            sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Error: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

PASS=0
FAIL=0
SKIP=0
TMP_DIR="$(mktemp -d /tmp/slurm-smoke.XXXXXX)"
CREATED_JOBS=()

cleanup() {
    if [ "${#CREATED_JOBS[@]}" -gt 0 ]; then
        scancel "${CREATED_JOBS[@]}" >/dev/null 2>&1 || true
    fi
    rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1"; FAIL=$((FAIL + 1)); }
skip() { echo "[SKIP] $1"; SKIP=$((SKIP + 1)); }

echo "=== Seam 2 Pilot Smoke Test Suite (user=$(id -un), host=$(hostname -s)) ==="

# ---------------------------------------------------------------------------
# Test 1: Cluster health & non-admin cannot self-submit --qos=priority
# ---------------------------------------------------------------------------
if sinfo -h -o "%T" | grep -qE 'idle|mix|alloc'; then
    pass "T1a: sinfo reports active node state"
else
    fail "T1a: node is not in idle/mix/alloc state ($(sinfo -h -o '%T'))"
fi

if [ "$(id -u)" -ne 0 ]; then
    if sbatch --qos=priority --gpus=1 --time=00:01:00 --wrap="hostname" >/dev/null 2>&1; then
        fail "T1b: regular user unexpectedly allowed to self-submit --qos=priority"
    else
        pass "T1b: regular user rejected from self-submitting --qos=priority"
    fi
elif [ -n "${AS_USER}" ]; then
    if ! id "${AS_USER}" >/dev/null 2>&1; then
        fail "T1b: --as-user '${AS_USER}' does not exist"
    else
        if command -v runuser >/dev/null 2>&1; then
            if runuser -u "${AS_USER}" -- sbatch --qos=priority --gpus=1 --time=00:01:00 --wrap="hostname" >/dev/null 2>&1; then
                fail "T1b: regular user '${AS_USER}' unexpectedly allowed to self-submit --qos=priority"
            else
                pass "T1b: regular user '${AS_USER}' rejected from self-submitting --qos=priority"
            fi
        elif su -s /bin/bash "${AS_USER}" -c 'sbatch --qos=priority --gpus=1 --time=00:01:00 --wrap="hostname"' >/dev/null 2>&1; then
            fail "T1b: regular user '${AS_USER}' unexpectedly allowed to self-submit --qos=priority"
        else
            pass "T1b: regular user '${AS_USER}' rejected from self-submitting --qos=priority"
        fi
    fi
else
    skip "T1b: skipped priority self-submit check (running as root; pass --as-user <user> to test non-admin rejection)"
fi

# ---------------------------------------------------------------------------
# Test 2: task/cgroup GPU isolation (unset CUDA_VISIBLE_DEVICES still sees 1 GPU)
# ---------------------------------------------------------------------------
GPU_OUT="$(srun --qos=normal --gres=gpu:1 --cpus-per-task=2 --mem=2G --time=00:02:00 \
    bash -c 'unset CUDA_VISIBLE_DEVICES; nvidia-smi -L | wc -l' 2>/dev/null || echo "ERR")"
if [ "${GPU_OUT}" = "1" ]; then
    pass "T2: task/cgroup GPU device whitelist enforced (1 GPU visible even with CUDA_VISIBLE_DEVICES unset)"
else
    fail "T2: expected 1 visible GPU after unsetting CUDA_VISIBLE_DEVICES, got '${GPU_OUT}'"
fi

# ---------------------------------------------------------------------------
# Test 3: Whole-GPU exclusive allocation (2 concurrent 1-GPU jobs get distinct UUIDs)
# ---------------------------------------------------------------------------
TOTAL_GPUS="$(ls /dev/nvidia[0-9]* 2>/dev/null | wc -l)"
if [ "${TOTAL_GPUS}" -ge 2 ]; then
    J1="$(sbatch --parsable --qos=normal --gres=gpu:1 --cpus-per-task=2 --mem=2G --time=00:02:00 \
        --output="${TMP_DIR}/j1.out" \
        --wrap='unset CUDA_VISIBLE_DEVICES; nvidia-smi --query-gpu=uuid --format=csv,noheader; sleep 10')"
    J2="$(sbatch --parsable --qos=normal --gres=gpu:1 --cpus-per-task=2 --mem=2G --time=00:02:00 \
        --output="${TMP_DIR}/j2.out" \
        --wrap='unset CUDA_VISIBLE_DEVICES; nvidia-smi --query-gpu=uuid --format=csv,noheader; sleep 10')"
    CREATED_JOBS+=("${J1}" "${J2}")
    for _ in $(seq 1 30); do
        if [ -s "${TMP_DIR}/j1.out" ] && [ -s "${TMP_DIR}/j2.out" ]; then
            break
        fi
        sleep 1
    done
    U1="$(head -n 1 "${TMP_DIR}/j1.out" 2>/dev/null || true)"
    U2="$(head -n 1 "${TMP_DIR}/j2.out" 2>/dev/null || true)"
    scancel "${J1}" "${J2}" >/dev/null 2>&1 || true
    if [ -n "${U1}" ] && [ -n "${U2}" ] && [ "${U1}" != "${U2}" ]; then
        pass "T3: concurrent 1-GPU jobs received distinct exclusive GPUs (${U1} vs ${U2})"
    else
        fail "T3: concurrent GPU exclusivity check failed (U1='${U1}', U2='${U2}')"
    fi
else
    skip "T3: fewer than 2 GPUs detected"
fi

# ---------------------------------------------------------------------------
# Test 4: Interactive dev QOS lease (srun --qos=dev)
# ---------------------------------------------------------------------------
DEV_OUT="$(srun --qos=dev --gres=gpu:1 --cpus-per-task=2 --mem=2G --time=00:02:00 \
    bash -c 'echo DEV_OK' 2>&1 || true)"
if printf '%s\n' "${DEV_OUT}" | grep -qx 'DEV_OK'; then
    pass "T4: interactive dev QOS lease succeeded"
else
    fail "T4: interactive dev QOS lease failed (got '${DEV_OUT}')"
fi

# ---------------------------------------------------------------------------
# Test 5: proctrack/cgroup full process-tree cleanup on scancel
# ---------------------------------------------------------------------------
J_TREE="$(sbatch --parsable -p cpu --qos=normal --cpus-per-task=1 --mem=1G --time=00:02:00 \
    --output="${TMP_DIR}/tree.out" \
    --wrap='sleep 300 & echo $!; wait')"
CREATED_JOBS+=("${J_TREE}")
CHILD_PID=""
for _ in $(seq 1 20); do
    if [ -s "${TMP_DIR}/tree.out" ]; then
        CHILD_PID="$(head -n 1 "${TMP_DIR}/tree.out" | tr -d '[:space:]')"
        break
    fi
    sleep 1
done
if [ -n "${CHILD_PID}" ]; then
    scancel "${J_TREE}"
    sleep 3
    if kill -0 "${CHILD_PID}" 2>/dev/null; then
        fail "T5: spawned child PID ${CHILD_PID} survived scancel!"
    else
        pass "T5: proctrack/cgroup cleaned up spawned child PID ${CHILD_PID} on scancel"
    fi
else
    fail "T5: failed to capture child PID from test job ${J_TREE}"
fi

# ---------------------------------------------------------------------------
# Test 6: Anti-Agent MaxSubmitJobsPerUser=5 cap on normal QOS
# ---------------------------------------------------------------------------
HELD_JOBS=()
for i in 1 2 3 4 5; do
    HJ="$(sbatch --parsable -p cpu --hold --qos=normal --cpus-per-task=1 --mem=512M --time=00:01:00 \
        --output=/dev/null --wrap='sleep 10' 2>/dev/null || true)"
    if [ -n "${HJ}" ]; then
        HELD_JOBS+=("${HJ}")
        CREATED_JOBS+=("${HJ}")
    fi
done
if [ "${#HELD_JOBS[@]}" -eq 5 ]; then
    if SIXTH="$(sbatch --parsable -p cpu --hold --qos=normal --cpus-per-task=1 --mem=512M --time=00:01:00 \
        --output=/dev/null --wrap='sleep 10' 2>/dev/null)"; then
        CREATED_JOBS+=("${SIXTH}")
        fail "T6: 6th normal job was unexpectedly accepted (MaxSubmitJobsPerUser=5 not enforced)"
    else
        pass "T6: 6th concurrent submission rejected by MaxSubmitJobsPerUser=5"
    fi
else
    skip "T6: could not submit 5 held baseline jobs (user may already have active jobs)"
fi
if [ "${#HELD_JOBS[@]}" -gt 0 ]; then
    scancel "${HELD_JOBS[@]}" >/dev/null 2>&1 || true
fi

# ---------------------------------------------------------------------------
# Test 7 (Optional Admin): Native partial-GPU Exclusive Reservation + early release
# ---------------------------------------------------------------------------
if [ "${WITH_ADMIN}" -eq 1 ]; then
    RES_NAME="smoke_res_$(date +%s)"
    ME="$(id -un)"
    HOST_SHORT="$(hostname -s)"
    SCONTROL_ADMIN=(scontrol)
    if [ "$(id -u)" -ne 0 ]; then
        SCONTROL_ADMIN=(sudo scontrol)
    fi
    if "${SCONTROL_ADMIN[@]}" create reservation \
        ReservationName="${RES_NAME}" \
        StartTime=now \
        Duration=00:05:00 \
        Users="${ME}" \
        Nodes="${HOST_SHORT}" \
        TRES="gres/gpu=1" \
        Flags=IGNORE_JOBS >/dev/null 2>&1; then
        RES_OUT="$(srun --reservation="${RES_NAME}" --gres=gpu:1 --cpus-per-task=2 --mem=2G --time=00:01:00 \
            bash -c 'echo RES_OK' 2>/dev/null || true)"
        "${SCONTROL_ADMIN[@]}" delete ReservationName="${RES_NAME}" >/dev/null 2>&1 || true
        if [ "${RES_OUT}" = "RES_OK" ]; then
            pass "T7: native partial-GPU Exclusive Reservation (Flags=IGNORE_JOBS) created, used, and early-released"
        else
            fail "T7: reservation created but job inside --reservation=${RES_NAME} failed"
        fi
    else
        fail "T7: failed to create native partial-GPU reservation (check sudo or Slurm TRES reservation syntax)"
    fi
else
    skip "T7: admin Exclusive Reservation test skipped (pass --with-admin-tests to run)"
fi

# ---------------------------------------------------------------------------
# Test 8: Proactive GPU hard isolation (0660 root:gpu-monitor & non-setuid nvidia-modprobe)
# ---------------------------------------------------------------------------
PERM_BAD=()
for dev in /dev/nvidia[0-9]*; do
    [ -e "${dev}" ] || continue
    MODE_OWNER="$(stat -c '%a:%U:%G' "${dev}" 2>/dev/null || echo 'ERR')"
    if [ "${MODE_OWNER}" != "660:root:gpu-monitor" ]; then
        PERM_BAD+=("${dev}=${MODE_OWNER}")
    fi
done
MODPROBE_SETUID=0
if [ -e /usr/bin/nvidia-modprobe ] && [ -u /usr/bin/nvidia-modprobe ]; then
    MODPROBE_SETUID=1
fi
if [ "${#PERM_BAD[@]}" -eq 0 ] && [ "${MODPROBE_SETUID}" -eq 0 ]; then
    pass "T8: GPU devices locked at 0660 root:gpu-monitor and nvidia-modprobe has no setuid bit"
else
    fail "T8: GPU hard isolation drift (bad_devs='${PERM_BAD[*]:-none}', nvidia_modprobe_setuid=${MODPROBE_SETUID})"
fi

# ---------------------------------------------------------------------------
# Test 9 (Stage 2): labrack-agent NoNewPrivs=0 & /usr/local/bin/labrack symlink
# ---------------------------------------------------------------------------
if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet labrack-agent 2>/dev/null; then
    AGENT_PID="$(systemctl show -p MainPID --value labrack-agent 2>/dev/null || true)"
    NNP_LINE="$(grep -E '^NoNewPrivs:' "/proc/${AGENT_PID}/status" 2>/dev/null | tr -d '[:space:]' || true)"
    if [ "${NNP_LINE}" = "NoNewPrivs:0" ] && [ -x /usr/local/bin/labrack ]; then
        pass "T9: labrack-agent NoNewPrivs=0 and /usr/local/bin/labrack symlink present"
    else
        fail "T9: Stage-2 service check failed (pid=${AGENT_PID:-none}, ${NNP_LINE:-NoNewPrivs:unreadable}, symlink=$( [ -x /usr/local/bin/labrack ] && echo ok || echo missing ))"
    fi
else
    skip "T9: labrack-agent.service not active (Stage 1 Slurm-only run)"
fi

# ---------------------------------------------------------------------------
# Test 10 (Stage 2): Slurm Job Array deduplication in labrack status
# ---------------------------------------------------------------------------
LABRACK_BIN=""
if [ -x /usr/local/bin/labrack ]; then
    LABRACK_BIN="/usr/local/bin/labrack"
elif command -v labrack >/dev/null 2>&1; then
    LABRACK_BIN="$(command -v labrack)"
fi
probe_labrack_status() {
    "${LABRACK_BIN}" status 2>/dev/null \
        || "${LABRACK_BIN}" --url "${LABRACK_URL:-http://127.0.0.1:8000}" status 2>/dev/null \
        || true
}
if [ -n "${LABRACK_BIN}" ] && [ "${TOTAL_GPUS}" -ge 2 ] && [ -n "$(probe_labrack_status)" ]; then
    ARRAY_N=2
    if [ "${TOTAL_GPUS}" -ge 3 ]; then
        ARRAY_N=3
    fi
    ARR_JID="$(sbatch --parsable --qos=normal --array="1-${ARRAY_N}" --gres=gpu:1 --cpus-per-task=2 --mem=2G --time=00:02:00 \
        --output=/dev/null --wrap='sleep 30' 2>/dev/null || true)"
    if [ -n "${ARR_JID}" ]; then
        CREATED_JOBS+=("${ARR_JID}")
        ARR_READY=0
        for _ in $(seq 1 20); do
            CUR_ARR="$(squeue -h -j "${ARR_JID}" -t R 2>/dev/null | wc -l | tr -d '[:space:]')"
            if [ "${CUR_ARR}" -eq "${ARRAY_N}" ]; then
                ARR_READY=1
                break
            fi
            sleep 1
        done
        if [ "${ARR_READY}" -eq 1 ]; then
            SQ_RUN="$(squeue -h -t R 2>/dev/null | wc -l | tr -d '[:space:]')"
            LR_OUT="$(probe_labrack_status)"
            LR_RUN="$(printf '%s\n' "${LR_OUT}" | sed -nE 's/.*\| *([0-9]+) running.*/\1/p' | head -n 1)"
            scancel "${ARR_JID}" >/dev/null 2>&1 || true
            if [ -n "${LR_RUN}" ] && [ "${LR_RUN}" = "${SQ_RUN}" ]; then
                pass "T10: Job Array (--array=1-${ARRAY_N}) deduplicated cleanly in labrack status (${LR_RUN} running == squeue)"
            else
                fail "T10: Job Array count mismatch (squeue=${SQ_RUN} running, labrack='${LR_RUN:-parse_err}')"
            fi
        else
            scancel "${ARR_JID}" >/dev/null 2>&1 || true
            skip "T10: could not schedule ${ARRAY_N} concurrent array tasks within 20s (node busy)"
        fi
    else
        skip "T10: could not submit array job (user may be at submission cap)"
    fi
else
    skip "T10: labrack CLI/helper unreachable or fewer than 2 GPUs (Stage 1 Slurm-only run)"
fi

# ---------------------------------------------------------------------------
# Test 11: cpu partition rejects GPU requests at submission time (DenyOnLimit)
#          while pure CPU-only jobs without --qos succeed under cpu_pool
# ---------------------------------------------------------------------------
if sinfo -h -p cpu >/dev/null 2>&1 && [ -n "$(sinfo -h -p cpu 2>/dev/null || true)" ]; then
    BAD_CPU_GPU_JID="$(sbatch --parsable -p cpu --gres=gpu:1 --cpus-per-task=1 --mem=512M --time=00:01:00 \
        --output=/dev/null --wrap='hostname' 2>/dev/null || true)"
    if [ -n "${BAD_CPU_GPU_JID}" ]; then
        CREATED_JOBS+=("${BAD_CPU_GPU_JID}")
        scancel "${BAD_CPU_GPU_JID}" >/dev/null 2>&1 || true
        fail "T11a: GPU request on -p cpu was unexpectedly accepted as job ${BAD_CPU_GPU_JID} (expected DenyOnLimit rejection)"
    else
        pass "T11a: GPU request (--gres=gpu:1) on -p cpu rejected immediately at submission time"
    fi

    CPU_ONLY_OUT="$(srun -p cpu --cpus-per-task=1 --mem=512M --time=00:01:00 \
        bash -c 'echo CPU_POOL_OK' 2>&1 || true)"
    if printf '%s\n' "${CPU_ONLY_OUT}" | grep -qx 'CPU_POOL_OK'; then
        pass "T11b: pure CPU-only job on -p cpu (without --qos) succeeded under automatic cpu_pool QOS"
    else
        fail "T11b: pure CPU-only job on -p cpu failed (got '${CPU_ONLY_OUT}')"
    fi
else
    skip "T11: cpu partition not configured on this workstation"
fi

# ---------------------------------------------------------------------------
# Test 12: cgroup job accounting (sacct records non-zero TotalCPU & MaxRSS)
# ---------------------------------------------------------------------------
SLURM_CFG="$(scontrol show config 2>/dev/null || true)"
if grep -Eq 'JobAcctGatherType[[:space:]]*=[[:space:]]*jobacct_gather/cgroup' <<< "${SLURM_CFG}"; then
    ACCT_JID="$(sbatch --parsable -p cpu --qos=normal --cpus-per-task=1 --mem=512M --time=00:02:00 \
        --output=/dev/null \
        --wrap='python3 -c "import time; b=bytearray(64*1024*1024); b[0]=1; b[-1]=1; t=time.time(); s=0
while time.time()-t < 12: s += 1"' 2>/dev/null || true)"
    if [ -n "${ACCT_JID}" ]; then
        CREATED_JOBS+=("${ACCT_JID}")
        for _ in $(seq 1 30); do
            if [ -z "$(squeue -h -j "${ACCT_JID}" 2>/dev/null || true)" ]; then
                break
            fi
            sleep 1
        done
        sleep 2
        ACCT_ROWS="$(sacct -j "${ACCT_JID}" --noheader --parsable2 -o TotalCPU,MaxRSS 2>/dev/null || true)"
        HAS_CPU="$(printf '%s\n' "${ACCT_ROWS}" | awk -F'|' '$1 != "" && $1 != "00:00:00" && $1 != "00:00.000" {print $1; exit}')"
        HAS_RSS="$(printf '%s\n' "${ACCT_ROWS}" | awk -F'|' '$2 != "" && $2 != "0" {print $2; exit}')"
        if [ -n "${HAS_CPU}" ] && [ -n "${HAS_RSS}" ]; then
            pass "T12: jobacct_gather/cgroup recorded TotalCPU=${HAS_CPU} and MaxRSS=${HAS_RSS} for short job ${ACCT_JID}"
        else
            fail "T12: sacct missing TotalCPU/MaxRSS for job ${ACCT_JID} (rows='${ACCT_ROWS}')"
        fi
    else
        skip "T12: could not submit accounting test job (user may be at submission cap)"
    fi
else
    skip "T12: JobAcctGatherType=jobacct_gather/cgroup not enabled yet (pending maintenance window)"
fi

# ---------------------------------------------------------------------------
# Test 13: cgroup swap isolation (memory overrun OOM-killed instead of thrashing swap)
# ---------------------------------------------------------------------------
if [ -r /etc/slurm/cgroup.conf ] && grep -Eq '^[[:space:]]*ConstrainSwapSpace=yes' /etc/slurm/cgroup.conf; then
    OOM_OUT="$(srun -p cpu --qos=normal --cpus-per-task=1 --mem=128M --time=00:01:00 \
        python3 -c 'b = bytearray(400 * 1024 * 1024); b[-1] = 1; print("NO_OOM")' 2>&1 || true)"
    if printf '%s\n' "${OOM_OUT}" | grep -qx 'NO_OOM'; then
        fail "T13: 400 MB allocation inside 128 MB --mem cgroup unexpectedly completed (swap isolation not enforced)"
    else
        pass "T13: cgroup swap isolation OOM-killed 400 MB overrun inside 128 MB --mem allocation"
    fi
else
    skip "T13: ConstrainSwapSpace=yes not enabled in /etc/slurm/cgroup.conf yet (pending maintenance window)"
fi

echo ""
echo "=== Smoke Test Summary: PASS=${PASS} FAIL=${FAIL} SKIP=${SKIP} ==="
[ "${FAIL}" -eq 0 ]
