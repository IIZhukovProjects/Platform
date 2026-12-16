"""Single entrypoint for local execution, systemd and host configuration."""

import argparse
import json
import sys
from pathlib import Path

# Direct execution from any working directory uses the same package as installation.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.src.settings import Settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command", nargs="?", choices=("serve", "configure"), default="serve"
    )
    parser.add_argument("--file", type=Path)
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args()
    if args.command == "configure" and args.file is None:
        parser.error("configure requires --file")
    settings = Settings.load(args.state_dir, require_token=args.command == "serve")
    if args.command == "configure":
        from agent.src.infrastructure.software_gate import shared_software_gate
        from agent.src.modules.configuration import HostConfigurator

        try:
            settings.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with shared_software_gate(settings.state_dir) as admitted:
                if not admitted:
                    raise RuntimeError("Agent software update in progress")
                result = HostConfigurator(settings.state_dir, settings=settings).apply(
                    json.loads(args.file.read_text())
                )
            print(json.dumps(result))
            return 0
        except Exception:
            print(
                json.dumps(
                    {"phase": "failed", "errorCode": "HOST_CONFIGURATION_FAILED"}
                )
            )
            return 1
    import uvicorn

    from agent.src.app import create_app

    uvicorn.run(
        create_app(settings=settings),
        host=settings.host,
        port=settings.port,
        workers=1,
        proxy_headers=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
