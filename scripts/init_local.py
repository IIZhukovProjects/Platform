"""Create private local configuration outside Git. Never overwrite existing keys."""

import os
from pathlib import Path
import secrets
from cryptography.fernet import Fernet

root = Path(
    os.getenv("PLATFORM_CONFIG_DIR", str(Path.home() / ".config/platform/local"))
).expanduser()
root.mkdir(parents=True, exist_ok=True, mode=0o700)
path = root / "config.env"
if path.exists():
    raise SystemExit(str(path) + " already exists; retained unchanged")
state = root / "state"
(state / "network").mkdir(parents=True, exist_ok=True, mode=0o700)
values = {
    "PLATFORM_CONTROL_TOKEN": secrets.token_urlsafe(48),
    "PLATFORM_ENCRYPTION_KEY": Fernet.generate_key().decode(),
    "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
    "PLATFORM_STATE_DIRECTORY": str(state),
}
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as stream:
    for key, value in values.items():
        stream.write(key + "=" + value + "\n")
print("Created private configuration: " + str(path))
print("Use docker compose --env-file " + str(path) + " up -d --build")
