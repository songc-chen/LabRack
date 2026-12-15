# Source silently before any optional terminal attachment. Render the helper
# origin per host. An unrendered template or unavailable runtime does nothing.
if [ -z "${LABRACK_URL:-}" ] && [ -z "${LABGPU_URL:-}" ]; then
    case '@HELPER_ORIGIN@' in
        http://*:8000)
            # Only a confirmed absence of a saved URL permits a default.
            # Keep errors, Python startup and stdin out of the login session.
            if /opt/labrack/.venv/bin/python -ISB 2>/dev/null <<'PY'
import json
import os
from pathlib import Path
import stat

directory = os.environ.get("LABRACK_CONFIG_DIR") or os.environ.get("LABGPU_CONFIG_DIR")
if directory:
    base = Path(directory)
else:
    root = Path.home() / ".config"
    base = root / "labrack"
    try:
        base.lstat()
    except FileNotFoundError:
        base = root / "labgpu"

path = base / "config.json"
try:
    path.lstat()
except FileNotFoundError:
    raise SystemExit(0)
if not stat.S_ISREG(path.stat().st_mode):
    raise SystemExit(1)
settings = json.loads(path.read_text(encoding="utf-8"))
raise SystemExit(0 if isinstance(settings, dict) and settings.get("url", "") == "" else 1)
PY
            then
                export LABRACK_URL='@HELPER_ORIGIN@'
            fi
            ;;
    esac
fi
