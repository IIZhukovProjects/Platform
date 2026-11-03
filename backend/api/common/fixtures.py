"""Static example data shared by HTTP mocks and existing VPS serializers.

No mutable store, command execution or scenario lifecycle is implemented here.
"""
from importlib.resources import files
import json

EXAMPLES = json.loads(files("platform_backend.api.common").joinpath("examples.json").read_text())
