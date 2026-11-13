"""Synthetic schemas and values served by the production configuration API."""

from platform_backend.modules.identity.service import Principal


def install(service):
    catalog = service.catalog
    application = next(
        app
        for app in catalog.all("applications", project_id="lectify")
        if app.name == "Lectify"
    )
    api = next(
        row
        for row in catalog.all("services", application_id=application.id)
        if row.key == "api"
    )
    actor = Principal("user_admin", True)
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["enabled", "concurrency", "log_level"],
        "properties": {
            "enabled": {
                "type": "boolean",
                "default": True,
                "title": "Обработка включена",
            },
            "concurrency": {
                "type": "integer",
                "minimum": 1,
                "maximum": 32,
                "default": 4,
                "title": "Параллельные задачи",
                "description": "Максимум одновременно выполняемых задач.",
            },
            "log_level": {
                "type": "string",
                "enum": ["info", "debug", "warning"],
                "default": "info",
                "title": "Уровень логов",
            },
        },
    }
    for environment in catalog.all("environments", application_id=application.id):
        target = service.register(actor, api.id, environment.id, schema)
        service.publish(
            actor,
            target.id,
            0,
            values={
                "enabled": True,
                "concurrency": 4 if environment.kind == "prod" else 2,
                "log_level": "info" if environment.kind == "prod" else "debug",
            },
        )
