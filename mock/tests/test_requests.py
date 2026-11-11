import inspect
from pydantic import BaseModel
from platform_backend.api.auth import requests as auth
from platform_backend.api.users import requests as users
from platform_backend.api.vps import requests as vps


def test_current_request_models_are_strict_and_export_schema():
    for module in (auth, users, vps):
        for value in vars(module).values():
            if (
                inspect.isclass(value)
                and issubclass(value, BaseModel)
                and value.__module__ == module.__name__
            ):
                assert value.model_json_schema()["additionalProperties"] is False
