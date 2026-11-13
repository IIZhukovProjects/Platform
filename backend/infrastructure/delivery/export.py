"""Entry point in the isolated toolchain venv, without platform dependencies."""

import json
import sys
from pathlib import Path

# Import only the trusted adjacent translator, without adding checkout to sys.path.
sys.path.insert(0, str(Path(__file__).parent))
from manifest import export_manifest

root = Path(sys.argv[1])
result = json.loads((root / ".local/build-result.json").read_text())
images = json.loads(Path(sys.argv[2]).read_text())
print(json.dumps(export_manifest(root, result, images), allow_nan=False))
