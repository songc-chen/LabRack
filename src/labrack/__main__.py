"""Launch the Thin Helper Layer server (`--config` production or `--demo` mode)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Optional, Sequence

import uvicorn


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default=os.getenv("LABRACK_CONFIG") or os.getenv("LAB_HELPER_CONFIG"),
        help="Path to HelperConfig YAML for production Route-2 mode",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        default=os.getenv("LABRACK_DEMO") == "1" or os.getenv("LABGPU_DEMO") == "1",
        help="Run in-memory demo mode backed by Seam 1 fakes",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind host (defaults to 127.0.0.1 for --demo, 0.0.0.0 for --config)",
    )
    parser.add_argument("--port", type=int, default=8000, help="HTTP listen port")
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate --config YAML and exit without starting the HTTP server",
    )
    args = parser.parse_args(argv)

    config_arg = str(args.config).strip() if args.config else ""
    if args.demo and config_arg:
        parser.error("Cannot combine --demo and --config.")
    if args.check_config and not config_arg:
        parser.error("--check-config requires --config <path.yaml>.")
    if not args.demo and not config_arg:
        parser.error(
            "Select production mode with --config <path.yaml> or in-memory demo with --demo."
        )

    if args.check_config:
        from labrack.config import load_config

        load_config(str(Path(config_arg).resolve()))
        return

    if config_arg:
        from labrack.logging_setup import configure_logging
        from labrack.main import build_app_from_config

        configure_logging()
        resolved_path = str(Path(config_arg).resolve())
        os.environ["LABRACK_CONFIG"] = resolved_path
        os.environ["LAB_HELPER_CONFIG"] = resolved_path
        app = build_app_from_config(resolved_path)
        host = args.host or "0.0.0.0"
        uvicorn.run(app, host=host, port=args.port)
        return

    from labrack.logging_setup import configure_logging

    configure_logging()
    host = args.host or "127.0.0.1"
    uvicorn.run("labrack.main:app", host=host, port=args.port)


if __name__ == "__main__":
    main()
