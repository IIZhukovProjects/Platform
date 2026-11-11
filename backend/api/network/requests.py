from pydantic import BaseModel, ConfigDict, Field


class RegisterDevice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100, pattern=r"^[^\r\n]+$")
    publicKey: str = Field(min_length=44, max_length=44)
