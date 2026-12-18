#!/usr/bin/env bash
# Native Local Source Build for Standard Slurm 23.11 (Ubuntu 20.04 / 22.04)
#
# Builds unmodified Standard Slurm 23.11 natively against host libraries
# (never copy binaries across Ubuntu releases) so Ubuntu 20.04 and 22.04
# workstations match Ubuntu 24.04 on Slurm 23.11 without OS upgrades or reboots.
#
# Usage:
#   # Preview build plan and configure flags without modifying the host:
#   bash scripts/build_slurm_2311.sh --dry-run
#
#   # Download, compile, and install Slurm 23.11.10 locally (requires sudo):
#   sudo bash scripts/build_slurm_2311.sh
#
#   # Use a pre-downloaded local tarball (offline / mirror):
#   sudo bash scripts/build_slurm_2311.sh --tarball /tmp/slurm-23.11.10.tar.bz2
#
# After installation, run:
#   sudo bash scripts/setup_pilot_node.sh --skip-slurm-apt --gpu-type <type> ...

set -euo pipefail
export LC_ALL=C

# Sanitize Anaconda/Miniconda/Mamba paths and linker overrides so host-native
# Ubuntu libraries are always used during ./configure and make.
CLEAN_PATH="$(printf '%s\n' "${PATH}" | tr ':' '\n' | grep -viE '(anaconda|miniconda|mambaforge|miniforge|conda)' | paste -sd: - || true)"
if [ -n "${CLEAN_PATH}" ]; then
    export PATH="${CLEAN_PATH}"
fi
unset LD_LIBRARY_PATH LIBRARY_PATH CPATH C_INCLUDE_PATH CONDA_PREFIX CONDA_DEFAULT_ENV CONDA_SHLVL

SLURM_VERSION="23.11.10"
TARBALL_PATH=""
DRY_RUN=0
BUILD_JOBS="$(nproc 2>/dev/null || echo 4)"
BUILD_ROOT="/tmp/slurm-build"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --version)
            SLURM_VERSION="$2"
            shift 2
            ;;
        --tarball)
            TARBALL_PATH="$2"
            shift 2
            ;;
        --jobs)
            BUILD_JOBS="$2"
            shift 2
            ;;
        -h|--help)
            sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Error: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

if ! [[ "${SLURM_VERSION}" =~ ^23\.11\.[0-9]+$ ]]; then
    echo "Error: --version must match 23.11.x, got '${SLURM_VERSION}'" >&2
    exit 2
fi

if ! [[ "${BUILD_JOBS}" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: --jobs must be a positive integer, got '${BUILD_JOBS}'" >&2
    exit 2
fi

if [ "$DRY_RUN" -eq 0 ] && [ "$(id -u)" -ne 0 ]; then
    echo "Error: run with sudo (or pass --dry-run to preview without root)." >&2
    exit 1
fi

OS_VERSION_ID="unknown"
if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    OS_VERSION_ID="${VERSION_ID:-unknown}"
fi

CGROUP_MODE="cgroup/v1"
if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
    CGROUP_MODE="cgroup/v2"
fi

BASE_DEPS=(
    build-essential
    bzip2
    curl
    pkg-config
    python3
    munge
    libmunge-dev
    libmariadb-dev
    libmariadb-dev-compat
    libpam0g-dev
    libssl-dev
    libhwloc-dev
    libnuma-dev
    libreadline-dev
    libjson-c-dev
    libyaml-dev
    liblua5.3-dev
    libsystemd-dev
)

EXTRA_DEPS=()
if [ "${CGROUP_MODE}" = "cgroup/v2" ] || [ "${OS_VERSION_ID}" = "22.04" ]; then
    EXTRA_DEPS+=(libdbus-1-dev)
fi

TARBALL_URL="https://download.schedmd.com/slurm/slurm-${SLURM_VERSION}.tar.bz2"
CONFIGURE_FLAGS=(
    --prefix=/usr
    --sysconfdir=/etc/slurm
    --localstatedir=/var
    --runstatedir=/run
    --libdir=/usr/lib
    --with-munge=/usr
    --with-systemdsystemunitdir=/etc/systemd/system
)

echo "==> Slurm ${SLURM_VERSION} native build plan:"
echo "    Host OS:         Ubuntu ${OS_VERSION_ID} (${CGROUP_MODE})"
echo "    Source:          ${TARBALL_PATH:-${TARBALL_URL}}"
echo "    Parallel jobs:   -j${BUILD_JOBS}"
echo "    APT build deps:  ${BASE_DEPS[*]} ${EXTRA_DEPS[*]}"
echo "    Configure flags: ${CONFIGURE_FLAGS[*]}"

if [ "$DRY_RUN" -eq 1 ]; then
    echo "Dry-run complete. No packages were installed and no source was compiled."
    exit 0
fi

# Guard against mixing APT slurm packages with source-compiled /usr binaries
if dpkg-query -W -f='${Status}\n' slurm-wlm 2>/dev/null | grep -q "install ok installed"; then
    echo "Error: APT package 'slurm-wlm' is installed. Remove APT slurm-* packages before source-installing Slurm ${SLURM_VERSION}." >&2
    exit 1
fi

echo "==> Installing build dependencies..."
apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get install -y "${BASE_DEPS[@]}" "${EXTRA_DEPS[@]}"

# Optional libbpf-dev for Ubuntu 22.04+ eBPF cgroup/v2 device constraints
if [ "${CGROUP_MODE}" = "cgroup/v2" ]; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y libbpf-dev || true
fi

echo "==> Provisioning slurm system user and standard directories..."
if ! getent group slurm >/dev/null 2>&1; then
    groupadd -r slurm
fi
if ! id slurm >/dev/null 2>&1; then
    useradd -r -g slurm -s /usr/sbin/nologin -d /var/spool/slurm slurm
fi
mkdir -p /etc/slurm /var/spool/slurm/ctld /var/spool/slurm/d /var/log/slurm
chown -R slurm:slurm /var/spool/slurm /var/log/slurm

rm -rf "${BUILD_ROOT}"
mkdir -p "${BUILD_ROOT}"
cd "${BUILD_ROOT}"

if [ -n "${TARBALL_PATH}" ]; then
    if [ ! -f "${TARBALL_PATH}" ]; then
        echo "Error: tarball not found at '${TARBALL_PATH}'" >&2
        exit 1
    fi
    ARCHIVE="${TARBALL_PATH}"
else
    ARCHIVE="${BUILD_ROOT}/slurm-${SLURM_VERSION}.tar.bz2"
    echo "==> Downloading ${TARBALL_URL}..."
    curl -fSL "${TARBALL_URL}" -o "${ARCHIVE}"
fi

echo "==> Extracting ${ARCHIVE}..."
tar -xjf "${ARCHIVE}" -C "${BUILD_ROOT}"
SRC_DIR="$(find "${BUILD_ROOT}" -maxdepth 1 -mindepth 1 -type d -name 'slurm-*' | head -n 1)"
if [ -z "${SRC_DIR}" ] || [ ! -x "${SRC_DIR}/configure" ]; then
    echo "Error: could not locate extracted Slurm source directory with ./configure" >&2
    exit 1
fi

cd "${SRC_DIR}"
echo "==> Running ./configure..."
./configure "${CONFIGURE_FLAGS[@]}"

echo "==> Compiling Slurm ${SLURM_VERSION} (make -j${BUILD_JOBS})..."
make -j"${BUILD_JOBS}"

echo "==> Installing Slurm ${SLURM_VERSION}..."
make install

echo "==> Installing systemd unit files..."
for unit in slurmctld.service slurmd.service slurmdbd.service; do
    if [ -f "${SRC_DIR}/etc/${unit}" ]; then
        install -m 0644 "${SRC_DIR}/etc/${unit}" "/etc/systemd/system/${unit}"
    fi
done
systemctl daemon-reload
ldconfig

echo "==> Verifying installed Slurm binaries and critical plugins..."
slurmctld -V
for bin in /usr/sbin/slurmctld /usr/sbin/slurmd /usr/sbin/slurmdbd /usr/bin/sbatch /usr/bin/srun /usr/bin/scontrol /usr/bin/sacctmgr; do
    if [ ! -x "${bin}" ]; then
        echo "Error: expected executable '${bin}' not found after make install" >&2
        exit 1
    fi
done
for plugin in auth_munge.so accounting_storage_mysql.so cli_filter_lua.so job_submit_lua.so; do
    if [ ! -f "/usr/lib/slurm/${plugin}" ]; then
        echo "Error: required Slurm plugin '/usr/lib/slurm/${plugin}' was not built (check libmunge-dev / libmariadb-dev / liblua5.3-dev)" >&2
        exit 1
    fi
done

echo ""
echo "Slurm ${SLURM_VERSION} built and installed cleanly."
echo "Next: sudo bash scripts/setup_pilot_node.sh --skip-slurm-apt --gpu-type <type> ..."
