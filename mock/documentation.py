"""Documentation fixtures without GitHub, OIDC or S3 network traffic."""

import threading

from platform_backend.modules.documentation.models import SourceInput
from platform_backend.modules.documentation.service import DocumentationBuilder
from platform_backend.modules.identity.permissions import Principal


class MemoryStorage:
    def __init__(self):
        self.values, self.lock = {}, threading.Lock()

    def put(self, key, content, content_type):
        with self.lock:
            self.values[key] = bytes(content)

    def get(self, key):
        with self.lock:
            return self.values[key]


class Provider:
    def repository_id(self, repository):
        return "1000001"

    def head(self, repository):
        return "d" * 40

    def directory(self, repository, commit, root):
        return {
            "docs.yaml": b"docs:\n  overview:\n    name: Overview\n    path: index.md\n  api:\n    name: API\n    children:\n      authentication:\n        name: Authentication\n        path: api/auth.md\n",
            "index.md": '# Lectify\n\nДокументация проекта из репозитория.\n\n[Авторизация](api/auth.md)\n\n!!! note "Пример блока"\n    Документация доступна только участникам с правом `documentation.read`.\n\n| Окружение | Адрес |\n|---|---|\n| test | test.internal |\n'.encode(),
            "api/auth.md": '# Авторизация\n\n```python\nheaders = {"Authorization": "Bearer <token>"}\n```\n\n- [x] Сессии\n- [ ] Интеграции\n\n[На главную](../index.md)'.encode(),
        }


def install(app, runtime):
    service = app.state.documentation
    app.state.documentation.provider = Provider()
    app.state.documentation.storage = MemoryStorage()
    repository = next(
        r for r in service.catalog.all("repositories") if "example/lectify" in r.url
    )
    source = service.configure(
        Principal("mock", True), SourceInput(repositoryId=repository.id)
    )
    actor = next(
        u["id"]
        for u in app.state.identity.repository.all("users")
        if u["login"] == "admin"
    )
    service.request_build(Principal(actor, True), source.id)
    runtime.documentation_worker = DocumentationBuilder(
        service.repository,
        service.catalog,
        service.provider,
        service.storage,
        app.state.identity.repository,
    )
    runtime.documentation_worker.tick()
