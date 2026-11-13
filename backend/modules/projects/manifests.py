"""Manifest handlers. Never import or execute code from a repository."""

import json
from pathlib import PurePosixPath
from typing import Protocol

import yaml
from yaml.events import AliasEvent
from platform_backend.common.errors import DomainError
from .models import DiscoveredService
from platform_backend.common.models import Model

MAX_FILE_BYTES = 65536


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        if len(set(keys)) != len(keys):
            raise ValueError("Duplicate YAML keys")
        return super().construct_mapping(node, deep)


def _depth(value, level=0):
    if level > 32:
        raise ValueError("YAML nesting exceeds 32 levels")
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("YAML keys must be strings")
        for item in value.values():
            _depth(item, level + 1)
    elif isinstance(value, list):
        for item in value:
            _depth(item, level + 1)


class ManifestHandler(Protocol):
    filename: str
    resource_type: str

    def parse(self, path: str, content: bytes) -> Model | None: ...
    def validate(self, resources: list[Model]) -> None: ...


class ServiceManifest:
    filename = "service.yaml"
    section = "service"
    resource_type = "services"

    def validate(self, resources):
        keys = set()
        for service in resources:
            if service.key in keys:
                raise DomainError(
                    "invalid_input", f"Duplicate service key: {service.key}"
                )
            keys.add(service.key)

    def parse(self, path, content):
        try:
            if len(content) > MAX_FILE_BYTES:
                raise ValueError("Manifest exceeds 64 KiB")
            text = content.decode("utf-8")
            level = 0
            for event in yaml.parse(text):
                if isinstance(event, AliasEvent):
                    raise ValueError("YAML aliases are not supported")
                if isinstance(
                    event,
                    (yaml.events.MappingStartEvent, yaml.events.SequenceStartEvent),
                ):
                    level += 1
                    if level > 32:
                        raise ValueError("YAML nesting exceeds 32 levels")
                elif isinstance(
                    event, (yaml.events.MappingEndEvent, yaml.events.SequenceEndEvent)
                ):
                    level -= 1
            document = yaml.load(text, Loader=UniqueLoader)
            if document is None:
                return None
            _depth(document)
            json.dumps(document, allow_nan=False)
            service = document.get(self.section) if isinstance(document, dict) else None
            if not isinstance(service, dict):
                raise ValueError("Expected a service mapping")
            name = service.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("service.name must be a nonempty string")
            description = service.get("description", "")
            if not isinstance(description, str):
                raise ValueError("service.description must be a string")
            return DiscoveredService(
                key=name,
                name=name,
                description=description,
                sourcePath=str(PurePosixPath(path).parent),
                manifestPath=path,
                definition=document,
            )
        except (
            ValueError,
            TypeError,
            UnicodeError,
            yaml.YAMLError,
            RecursionError,
        ) as exc:
            # Avoid including manifest contents/secrets in errors.
            raise DomainError(
                "invalid_input", f"Invalid service manifest: {path}"
            ) from exc


class AppManifest(ServiceManifest):
    filename = "app.yaml"
    section = "app"

    def parse(self, path, content):
        component = super().parse(path, content)
        if component and component.definition.get("kind") != "App":
            raise DomainError("invalid_input", f"Invalid app manifest: {path}")
        return component


class ManifestScanner:
    def __init__(self, handlers=None):
        self.handlers = (
            [ServiceManifest(), AppManifest()] if handlers is None else handlers
        )
        if len({h.filename for h in self.handlers}) != len(self.handlers):
            raise ValueError("Duplicate manifest handlers")

    @property
    def filenames(self):
        return {handler.filename for handler in self.handlers}

    def scan(self, files):
        handlers = {handler.filename: handler for handler in self.handlers}
        resources, warnings = {}, []
        for path, content in sorted(files.items()):
            handler = handlers.get(PurePosixPath(path).name)
            if handler is None:
                continue
            service = handler.parse(path, content)
            if service is None:
                warnings.append(f"Empty manifest skipped: {path}")
                continue
            resources.setdefault(handler.resource_type, []).append(service)
        for handler in self.handlers:
            handler.validate(resources.get(handler.resource_type, []))
        return resources, warnings
