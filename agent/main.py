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
        from agent.src.modules.configuration import HostConfigurator

        try:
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
