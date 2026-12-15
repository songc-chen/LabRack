"""Exercise login and integrated terminals without SSH, Slurm or a live helper."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest


pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("script"), reason="Linux PTY required"
)
LOGIN = Path(__file__).resolve().parents[1] / "scripts" / "login"


@pytest.fixture
def hooks(tmp_path):
    lab = tmp_path / "lab"
    lab.write_text(
        '#!/bin/sh\nprintf "%s=%s\\n" "$*" "${LABRACK_URL:-}" >> "$HOME/calls"\nexit 1\n'
    )
    lab.chmod(0o755)
    discovery = (LOGIN / "labrack.sh").read_text().replace(
        "@HELPER_ORIGIN@", "http://hub.example.test:8000"
    ).replace("/opt/labrack/.venv/bin/python", shlex.quote(sys.executable))
    (tmp_path / "labrack.sh").write_text(discovery)
    for name in ("labrack-dev.sh", "bashrc-labrack-dev"):
        source = (LOGIN / name).read_text().replace(
            "/etc/profile.d", str(tmp_path)
        ).replace("/opt/labrack/.venv/bin/lab", str(lab))
        (tmp_path / name).write_text(source)
    return tmp_path


def terminal(home, startup, **overrides):
    rc = home / "rc"
    rc.write_text(
        'PROMPT_COMMAND="printf existing"\n' + startup + '\nPS1="user> "\n'
    )
    result = subprocess.run(
        ["script", "-qec", "bash --noprofile --rcfile ./rc -i", "/dev/null"],
        cwd=home, env={"HOME": str(home), "PATH": "/usr/bin:/bin", **overrides},
        input=":\nexit 23\n", text=True, capture_output=True, timeout=5,
    )
    assert result.returncode == 23, result.stdout
    assert not result.stderr
    return result.stdout


PROFILE = ". ./labrack-dev.sh"
BASHRC = ". ./bashrc-labrack-dev"
BOTH = BASHRC + "\n" + PROFILE


@pytest.mark.parametrize("startup", [PROFILE, BASHRC, BOTH])
@pytest.mark.parametrize("discovery", [True, False])
def test_discover_once_before_attach_and_fall_back(hooks, startup, discovery):
    if not discovery:
        (hooks / "labrack.sh").unlink()
    output = terminal(hooks, startup, TERM_PROGRAM="vscode", VSCODE_AGENT_FOLDER="/fixture")
    url = "http://hub.example.test:8000" if discovery else ""
    assert (hooks / "calls").read_text() == f"dev auto-attach={url}\n"
    assert "[Dev]" not in output and "user> " in output


def test_keep_url_and_prompt_opt_out_during_lookup(hooks):
    terminal(hooks, BOTH, LABRACK_URL="https://user.example.test", LABRACK_DEV_PROMPT="off")
    assert (hooks / "calls").read_text() == "dev auto-attach=https://user.example.test\n"


@pytest.mark.parametrize("env", [
    {"SLURM_JOB_ID": "12"}, {"LABRACK_NO_AUTO_ATTACH": "1"},
    {"VSCODE_AGENT_FOLDER": "/fixture"}, {"SSH_ORIGINAL_COMMAND": "rsync --server"},
    {"LABRACK_DEV_ATTACHED": "1"},
    {"SLURM_JOB_ID": "12", "LABRACK_DEV_ATTACHED": "1", "LABRACK_DEV_PROMPT": "off"},
])
def test_skip_before_lookup(hooks, env):
    output = terminal(hooks, BOTH + '\nprintf "discovered=%s" "$LABRACK_URL"', **env)
    assert "discovered=http://hub.example.test:8000" in output
    assert "[Dev]" not in output and not (hooks / "calls").exists()


def test_only_attached_child_decorates_the_final_user_prompt(hooks):
    output = terminal(
        hooks, BOTH + "\n" + BASHRC, SLURM_JOB_ID="12", LABRACK_DEV_ATTACHED="1",
    )
    assert output.count("existing[Dev] user> ") == 2
    assert not (hooks / "calls").exists()


@pytest.mark.parametrize("command", [
    "scp -t target", "rsync --server", "internal-sftp", "vscode-server", "labrack-mcp",
])
def test_noninteractive_commands_keep_protocol_and_exit_status(hooks, command):
    def run(startup):
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-euc", startup + "\ncat; echo error >&2; exit 23"],
            cwd=hooks, env={"HOME": str(hooks), "SSH_ORIGINAL_COMMAND": command},
            input=b"fixture\x00payload\n", capture_output=True, timeout=5,
        )
        return result.returncode, result.stdout, result.stderr

    assert run(BOTH) == run("") == (23, b"fixture\x00payload\n", b"error\n")
    assert not (hooks / "calls").exists()


@pytest.mark.parametrize("missing", ["lab", "labrack-dev.sh"])
def test_missing_integration_keeps_ordinary_shell(hooks, missing):
    (hooks / missing).unlink()
    output = terminal(hooks, BASHRC)
    assert "user> " in output and "[Dev]" not in output
    assert not (hooks / "calls").exists()


@pytest.mark.parametrize("redirect", ["</dev/null", ">/dev/null"])
def test_interactive_mode_requires_both_ttys(hooks, redirect):
    terminal(hooks, "{\n" + BOTH + "\n} " + redirect)
    assert not (hooks / "calls").exists()


def test_nested_bash_cannot_inherit_attachment_marker(hooks):
    output = terminal(
        hooks, BOTH + "\n" + r"""bash -c 'echo marker=${LABRACK_DEV_ATTACHED:-absent}'""",
        SLURM_JOB_ID="12", LABRACK_DEV_ATTACHED="1",
    )
    assert "marker=absent" in output
    assert not (hooks / "calls").exists()
