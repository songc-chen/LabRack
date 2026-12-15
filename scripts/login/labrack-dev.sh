# Source from /etc/profile.d and the interactive Bash startup snippet.
case $- in *i*) ;; *) return 0 ;; esac
[ -t 0 ] && [ -t 1 ] || return 0
[ "${_labrack_dev_seen:-}" != "$$" ] || return 0
_labrack_dev_seen=$$

# Also discover the default in a non-login terminal without an inherited URL.
if [ -r /etc/profile.d/labrack.sh ]; then
    . /etc/profile.d/labrack.sh
fi

[ -z "${SSH_ORIGINAL_COMMAND:-}${BASH_EXECUTION_STRING:-}" ] || return 0
if [ -n "${VSCODE_AGENT_FOLDER:-}${VSCODE_IPC_HOOK_CLI:-}" ] &&
    [ "${TERM_PROGRAM:-}" != vscode ]; then
    return 0
fi
[ -z "${SLURM_JOB_ID:-}${SLURM_JOBID:-}${LABRACK_DEV_ATTACHED:-}" ] || return 0
[ "${LABRACK_NO_AUTO_ATTACH:-}" != 1 ] || return 0

if [ -x /opt/labrack/.venv/bin/lab ]; then
    /opt/labrack/.venv/bin/lab dev auto-attach || :
fi
