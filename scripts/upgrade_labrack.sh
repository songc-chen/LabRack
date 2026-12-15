#!/usr/bin/env bash
# Update a provisioned workstation or recover its existing services.
set -euo pipefail
umask 022

repo=/opt/labrack
units=/etc/systemd/system
preview=false
restore=false
dist=

fail() { echo "Error: $*" >&2; exit 1; }
run() {
    printf '+'
    printf ' %q' "$@"
    printf '\n'
    if ! "$preview"; then "$@"; fi
}

while (( $# )); do
    case "$1" in
        --dry-run) preview=true ;;
        --restore-services) restore=true ;;
        --dist) dist=${2:?Expected a prebuilt frontend directory}; shift ;;
        --help|-h) echo "Usage: $0 [--dry-run] [--dist DIRECTORY | --restore-services]"; exit 0 ;;
        *) fail "Unknown option: $1" ;;
    esac
    shift
done

apps=(labrack-agent.service)
for dir in "$units" /run/systemd/system /usr/local/lib/systemd/system /usr/lib/systemd/system /lib/systemd/system; do
    if [[ -e "$dir/labrack-helper.service" || -L "$dir/labrack-helper.service" ]]; then
        apps+=(labrack-helper.service)
        break
    fi
done
gpu=labrack-gpu-perms.service

upgrade() {
    echo "Online upgrade (Slurm and MariaDB stay running)"
    local git_cmd=(git -C "$repo")
    if ! "$preview"; then
        [[ -n "$dist" && -f "$dist/index.html" && ! -L "$dist/index.html" ]] ||
            fail "Supply --dist DIRECTORY containing a regular index.html"
        command -v rsync >/dev/null || fail "Install rsync first"
        dist=$(realpath -e -- "$dist")
        [[ "$dist/" != "$repo/"* ]] || fail "Stage the bundle outside $repo"
        [[ ! -L "$repo/frontend" && ! -L "$repo/frontend/dist" ]] || fail "Refusing a linked frontend destination"
        [[ "$("${git_cmd[@]}" branch --show-current)" == main ]] || fail "Expected main"
        "${git_cmd[@]}" diff --cached --quiet || fail "Review staged changes first"
        "${git_cmd[@]}" diff --quiet -- . ':(exclude)uv.lock' || fail "Review tracked changes outside uv.lock first"
    fi
    echo "Discard only unstaged uv.lock drift after checking the branch and tracked changes"
    run "${git_cmd[@]}" restore --worktree -- uv.lock
    run "${git_cmd[@]}" pull --ff-only origin main
    export UV_PYTHON_INSTALL_DIR=/usr/local/share/uv/python
    # Preserve optional dependencies such as the MCP server on provisioned hosts.
    run uv --directory "$repo" sync --frozen --extra route2 --inexact
    run rsync -rtpog --delete --chown=root:root --chmod=D755,F644 -- "${dist:-<prebuilt-dist>}/" "$repo/frontend/dist/"
}

align_gpu() {
    # Reuse the provisioning template without executing the provisioning script.
    echo "Install $units/$gpu from setup_pilot_node.sh (root:root 0644)"
    if "$preview"; then return; fi
    local template
    template=$(awk '/^GPU_PERMS_UNIT_CONTENT=/{copy=1; next} copy && /^EOF$/{exit} copy' "$repo/scripts/setup_pilot_node.sh")
    [[ "$template" == *Before=slurmd.service* && "$template" == *nvidia-smi* && "$template" == *WantedBy=multi-user.target ]] ||
        fail "Missing or incomplete GPU permissions template"
    install -o root -g root -m 0644 /dev/stdin "$units/$gpu" <<< "$template"
}

recover() {
    echo "Maintenance window only. Drain the node and wait for jobs to finish first."
    local path unit
    for path in /etc/slurm /etc/labrack /var/lib/mysql /var/lib/labrack; do
        run test -d "$path" || fail "Missing state directory: $path"
    done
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

# Parse the entire operation before git pull can replace this file.
main() {
    local unit
    "$preview" || [[ $EUID == 0 ]] || fail "Run as root or use --dry-run"
    if "$restore"; then
        [[ -z "$dist" ]] || fail "--dist is only valid for online upgrades"
        recover
        return
    fi
    upgrade
    align_gpu
    for unit in "${apps[@]}"; do
        run install -o root -g root -m 0644 "$repo/scripts/systemd/$unit" "$units/$unit"
    done
    run systemctl daemon-reload
    for unit in "$gpu" "${apps[@]}"; do
        run systemctl restart "$unit"
        run systemctl is-active "$unit"
    done
}
main
