"""User devices and audit contracts for access to the control plane."""

from pydantic import BaseModel


class Device(BaseModel):
    id: str
    userId: str
    name: str
    publicKey: str
    address: str
    revoked: bool
    expiresAt: float


class Connection(BaseModel):
    device: Device
    endpoint: str
    gatewayPublicKey: str
    gatewayAddress: str
    apiUrl: str
    dns: str
    allowedIps: list[str]


class AuditEvent(BaseModel):
    id: str
    actorUserId: str | None
    deviceId: str | None
    sourceIp: str | None
    method: str
    route: str
    targetId: str | None
    operationId: str | None
    status: int | None
    createdAt: float
    finishedAt: float | None
