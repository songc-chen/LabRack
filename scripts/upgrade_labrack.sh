#!/usr/bin/env bash
# Update a provisioned workstation or recover its existing services.
set -euo pipefail
umask 022
export LC_ALL=C GIT_OPTIONAL_LOCKS=0 UV_NO_CONFIG=1

repo=/opt/labrack
units=/etc/systemd/system
gpu=labrack-gpu-perms.service
apps=(labrack-agent.service)
preview=false
restore=false
role= base= rollback= revision= dist= digest=
extras=()

fail() { echo "Error: $*" >&2; exit 1; }
run() {
    printf '+'
    printf ' %q' "$@"
    printf '\n'
    if ! "$preview"; then "$@"; fi
}

usage() {
    cat <<'EOF'
Usage: upgrade_labrack.sh [--dry-run] --role worker|hub --python REAL_BASE
       --extra route2 [--extra mcp] [--extra jupyter] --rollback RECORD
       (--revision FULL_COMMIT --dist DIRECTORY --bundle-sha256 DIGEST | --restore-services)

Use the independently reviewed release commit and corresponding bundle digest.
Stage the commit locally and the link-free bundle outside the installation.
Digest from the bundle root (LC_ALL=C):
  find . -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum
The external rollback record must include revision=<current full commit>,
role=<current role> and backup=<verified recovery reference> on separate lines.
List all enabled profiles. This operation does not add or remove profiles.
Preview checks service access too. An unverified identity blocks the operation.
EOF
}

while (( $# )); do
    case "$1" in
        --dry-run) preview=true ;;
        --restore-services) restore=true ;;
        --role) role=${2:?Expected role}; shift ;;
        --python) base=${2:?Expected resolved interpreter}; shift ;;
        --extra) case ${2:-} in
                route2|mcp|jupyter) extras+=(--extra "$2"); shift ;;
                *) fail "Unsupported profile" ;;
            esac ;;
        --rollback) rollback=${2:?Expected recovery record}; shift ;;
        --revision) revision=${2:?Expected commit}; shift ;;
        --dist) dist=${2:?Expected bundle}; shift ;;
        --bundle-sha256) digest=${2:?Expected bundle digest}; shift ;;
        --help|-h) usage; exit 0 ;;
        *) fail "Unknown option: $1" ;;
    esac
    shift
done

check_role() {
    local helper=labrack-helper.service load enabled active
    load=$(systemctl show -p LoadState --value "$helper")
    enabled=$(systemctl show -p UnitFileState --value "$helper")
    active=$(systemctl show -p ActiveState --value "$helper")
    case "$role:$load:$enabled:$active" in
        worker:not-found::inactive|worker:loaded:disabled:inactive)
            [[ ! -L "$units/$helper" ]] || fail "Unexpected worker helper link" ;;
        hub:loaded:enabled:active) apps+=("$helper") ;;
        hub:loaded:enabled:inactive|hub:loaded:enabled:failed)
            "$restore" || fail "Hub helper is not active"
            apps+=("$helper") ;;
        *) fail "Helper state conflicts with role ($role, $load, $enabled, $active)" ;;
    esac
}

# Exercise the installed modules as the unit account, without starting daemons.
check_runtime() {
    local unit user profile pattern start
    local -a runner
    cd "$repo" || fail "Cannot access installation directory"
    [[ ! -L "$repo/.venv" && "$base" = /* && -x "$base" && "$(realpath -e "$repo/.venv/bin/python")" == "$base" ]] ||
        fail "Interpreter differs from the approved base"
    case "$base" in /home/*|/root/*|*conda*) fail "Private interpreter" ;; esac
    for profile in route2 mcp jupyter; do
        case "$profile" in
            route2) pattern=nvidia_ml_py ;;
            mcp) pattern=mcp ;;
            jupyter) pattern=jupyter_server ;;
        esac
        if compgen -G "$repo/.venv/lib/python*/site-packages/$pattern-*.dist-info" >/dev/null; then
            [[ " ${extras[*]} " == *" --extra $profile "* ]] || fail "Missing enabled extra: $profile"
        elif [[ "$profile" == route2 || " ${extras[*]} " == *" --extra $profile "* ]]; then
            fail "Missing installed profile: $profile"
        fi
    done
    for unit in "${apps[@]}"; do
        user=$(systemctl show -p User --value "$unit")
        [[ "$user" == labrack ]] || fail "Unexpected service identity for $unit"
        start=$(systemctl show -p ExecStart --value "$unit")
        [[ "$start" == *"path=$repo/.venv/bin/python ;"* ]] || fail "Unexpected interpreter for $unit"
        runner=()
        if [[ $EUID == 0 ]]; then
            runner=(runuser -u "$user" --)
        elif [[ $(id -un) != "$user" ]]; then
            fail "Cannot verify service access as $user"
        fi
        "${runner[@]}" uv run --no-project --no-cache --offline --python "$repo/.venv/bin/python" \
            python -IB -c '
import os, runpy, sys
from pathlib import Path
repo, base, unit, *profiles = sys.argv[1:]
if sys.version_info < (3, 11) or Path(sys.prefix) != Path(repo) / ".venv":
    sys.exit("Incompatible service environment")
if os.path.realpath(sys.executable) != base or not os.access(base, os.R_OK | os.X_OK):
    sys.exit("Inaccessible service interpreter")
import pynvml
if unit == "labrack-agent.service":
    runpy.run_module("labrack.node_agent", run_name="_probe")
else:
    import labrack.__main__, labrack.api.app
    dist = Path(repo) / "frontend/dist"
    (dist / "index.html").read_bytes()
    for path in dist.rglob("*"):
        if not os.access(path, os.R_OK | (os.X_OK if path.is_dir() else 0)):
            sys.exit("Unreadable dashboard asset")
if "mcp" in profiles:
    from mcp.server.fastmcp import FastMCP
    from labrack.mcp_server import serve
    if not os.access(Path(sys.prefix) / "bin/labrack-mcp", os.X_OK):
        sys.exit("Missing MCP launcher")
if "jupyter" in profiles:
    import jupyter_server.serverapp
' "$repo" "$base" "$unit" "${extras[@]}"
    done
}

bundle_hash() (
    cd -- "$1"
    [[ -f index.html && -s index.html ]] || fail "Missing bundle index"
    invalid=$(find . ! -type f ! -type d -print -quit)
    [[ -z "$invalid" ]] || fail "Bundle contains links or special files"
    find . -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1
)

check_bundle() {
    local actual
    [[ "$digest" =~ ^[0-9a-f]{64}$ && -d "$dist" && ! -L "$dist" ]] || fail "Invalid staged bundle"
    dist=$(realpath -e -- "$dist")
    [[ "$dist/" != "$repo/"* && "$repo/" != "$dist/"* ]] || fail "Stage the bundle outside $repo"
    [[ ! -L "$repo/frontend" && ! -L "$repo/frontend/dist" ]] || fail "Linked frontend destination"
    actual=$(bundle_hash "$dist")
    [[ "$actual" == "$digest" ]] || fail "Bundle digest mismatch"
}

read_template() {
    template=$(awk '/^GPU_PERMS_UNIT_CONTENT=/{copy=1; next} copy && /^EOF$/{exit} copy' "$1/scripts/setup_pilot_node.sh")
    [[ "$template" == *Before=slurmd.service* && "$template" == *nvidia-smi* && "$template" == *WantedBy=multi-user.target ]] ||
        fail "Missing or incomplete GPU permissions template"
}

align_gpu() {
    echo "Install $units/$gpu from setup_pilot_node.sh (root:root 0644)"
    if "$preview"; then return; fi
    install -o root -g root -m 0644 /dev/stdin "$units/$gpu" <<< "$template"
}

check_sync() {
    local sync_dir=$1 plan
    plan=$(uv --directory "$sync_dir" sync "${sync_args[@]}" --dry-run 2>&1) ||
        fail "Dependency preview failed: $plan"
    printf '%s\n' "$plan"
    # Editable project sync refreshes the labrack package entry itself (temp or in-place).
    if [[ "$plan" == *" + labrack @ file://$sync_dir"* && "$plan" == *" - labrack=="* ]]; then
        plan=$(sed -E '/^ - labrack==/d; /^Would uninstall 1 package$/d' <<< "$plan")
    fi
    if grep -Eiq 'would (re)?(create|remove|replace|uninstall)|^[[:space:]]*-[[:space:]]' <<< "$plan"; then
        fail "Review environment rebuild or package removal"
    fi
}

upgrade() (
    local source=$repo unit actual
    local -a sync_args=(--frozen --no-dev --python "$base" --inexact "${extras[@]}")
    export UV_PROJECT_ENVIRONMENT="$repo/.venv" UV_PYTHON_DOWNLOADS=never UV_NO_CONFIG=1
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail "Expected full commit ID"
    [[ $(git -C "$repo" cat-file -t "$revision") == commit ]] || fail "Expected a commit object"
    git -C "$repo" merge-base --is-ancestor "$current" "$revision" || fail "Not a local fast-forward"
    [[ $(git -C "$repo" branch --show-current) == main ]] || fail "Expected main"
    git -C "$repo" diff --cached --quiet || fail "Staged changes"
    git -C "$repo" diff --quiet || fail "Tracked changes including lockfile"
    command -v rsync >/dev/null || fail "Missing rsync"
    check_bundle
    if [[ "$current" != "$revision" ]]; then
        source=$(mktemp -d)
        # Leave the archive for inspection. Never recursively clean up from this runner.
        git -C "$repo" archive "$revision" | tar -x -C "$source"
    fi
    [[ ! -L "$source/frontend" && ! -L "$source/frontend/dist" ]] || fail "Linked candidate destination"
    for unit in "${apps[@]}"; do
        grep -Fxq User=labrack "$source/scripts/systemd/$unit" || fail "Unexpected target identity"
        grep -Fq "ExecStart=$repo/.venv/bin/python -m labrack" "$source/scripts/systemd/$unit" ||
            fail "Unexpected target interpreter"
    done
    read_template "$source"
    echo "Online target=$revision bundle=$digest"
    sha256sum "$source/uv.lock"
    check_sync "$source"
    if [[ "$current" != "$revision" ]]; then
        run git -C "$repo" merge --ff-only "$revision"
        if ! "$preview"; then
            [[ $(git -C "$repo" rev-parse HEAD) == "$revision" ]] || fail "Unexpected revision"
            check_sync "$repo"
        fi
    fi
    run uv --directory "$repo" sync "${sync_args[@]}"
    check_bundle
    run rsync -rtpog --delete --chown=root:root --chmod=D755,F644 -- "$dist/" "$repo/frontend/dist/"
    if ! "$preview"; then
        actual=$(bundle_hash "$repo/frontend/dist")
        [[ "$actual" == "$digest" ]] || fail "Installed bundle differs from target"
        check_runtime
    fi
    align_gpu
    run mkdir -p /usr/local/bin
    for bin_name in lab labrack labrack-mcp; do
        if [[ -x "$repo/.venv/bin/$bin_name" ]]; then
            run ln -sf "$repo/.venv/bin/$bin_name" "/usr/local/bin/$bin_name"
        fi
    done
    for unit in "${apps[@]}"; do
        run install -o root -g root -m 0644 "$repo/scripts/systemd/$unit" "$units/$unit"
    done
    run systemctl daemon-reload
    for unit in "$gpu" "${apps[@]}"; do
        run systemctl restart "$unit"
        run systemctl is-active "$unit"
    done
)

recover() {
    echo "Maintenance window only. Drain the node and wait for jobs to finish first."
    local path unit
    for path in /etc/slurm /etc/labrack /var/lib/mysql /var/lib/labrack; do
        [[ -d "$path" ]] || fail "Missing state directory: $path"
    done
    read_template "$repo"
    align_gpu
    run systemctl daemon-reload
    for unit in mariadb slurmdbd slurmctld "$gpu" slurmd "${apps[@]}"; do
        run systemctl unmask "$unit"
        run systemctl enable "$unit"
        run systemctl start "$unit"
        run systemctl is-active "$unit"
    done
    run sinfo
}

main() {
    local current
    "$preview" || [[ $EUID == 0 ]] || fail "Run as root or use --dry-run"
    current=$(git -C "$repo" rev-parse HEAD)
    [[ -f "$rollback" && ! -L "$rollback" && "$(realpath -e "$rollback")" != "$repo/"* ]] &&
        grep -Fxq "revision=$current" "$rollback" &&
        grep -Fxq "role=$role" "$rollback" &&
        grep -Eq '^backup=[^[:space:]]' "$rollback" || fail "Missing or stale rollback record"
    echo "Current=$current role=$role python=$base profiles=${extras[*]} rollback=$rollback"
    check_role
    check_runtime
    if "$restore"; then
        [[ -z "$dist$revision$digest" ]] || fail "Recovery does not accept release arguments"
        recover
    else
        upgrade
    fi
}
main
