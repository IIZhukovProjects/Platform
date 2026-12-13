"""Run inside the isolated, project-pinned codegen venv, like export.py."""

import json
import sys
from pathlib import Path

from platform_codegen.generation.build import build
from platform_codegen.infrastructure.loader import load_project
from platform_codegen.infrastructure.requirements import requirements_manifest


def main():
    source = Path(sys.argv[1])
    targets = build(source, prepare_only=True)
    payload = {"services": targets, "requirements": requirements_manifest(load_project(source))}
    with Path(sys.argv[2]).open("x") as destination:
        json.dump(payload, destination, allow_nan=False)


if __name__ == "__main__":
    main()
