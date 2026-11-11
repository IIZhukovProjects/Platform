"""HTTP authentication input; secrets are excluded from repr and validation output."""

from pydantic import Field, SecretStr
from platform_backend.common.models import Model


class Login(Model):
    login: str = Field(min_length=1, max_length=254)
    password: SecretStr = Field(min_length=1, max_length=128)


class AcceptInvitation(Model):
    token: SecretStr = Field(min_length=40, max_length=128)
    password: SecretStr = Field(min_length=12, max_length=128)
    name: str = Field(min_length=1, max_length=100)
    login: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{2,63}$")
    email: str = Field(min_length=3, max_length=254)


class ChangePassword(Model):
    currentPassword: SecretStr = Field(min_length=1, max_length=128)
    newPassword: SecretStr = Field(min_length=12, max_length=128)


class TelegramProof(Model):
    id: int = Field(gt=0)
    auth_date: int
    hash: str = Field(pattern="^[a-f0-9]{64}$")
    first_name: str = Field(max_length=200)
    last_name: str | None = Field(default=None, max_length=200)
    username: str | None = Field(default=None, max_length=100)
    photo_url: str | None = Field(default=None, max_length=2000)


class LinkTelegram(Model):
    currentPassword: SecretStr = Field(min_length=1, max_length=128)
    telegram: TelegramProof


class UnlinkTelegram(Model):
    currentPassword: SecretStr = Field(min_length=1, max_length=128)
