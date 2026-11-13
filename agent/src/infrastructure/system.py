import os
import subprocess
import tempfile
from pathlib import Path

from ..settings import Settings
from .errors import ConfigurationError


class System:
    def __init__(self, root=Path("/"), *, settings=None):
        self.root = Path(root)
        self.environment = (
            settings or Settings.load(require_token=False)
        ).system_environment

    def path(self, path):
        return self.root / str(path).lstrip("/")

    def read(self, path):
        p = self.path(path)
        return p.read_text() if p.exists() else None

    def write(self, path, value, mode=384):
        p = self.path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".platform-", dir=p.parent)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w") as stream:
                stream.write(value)
            os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def symlink(self, path, target):
        p = self.path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".platform-link-", dir=p.parent)
        os.close(fd)
        os.unlink(tmp)
        try:
            os.symlink(str(self.path(target)), tmp)
            os.replace(tmp, p)
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)

    def link_target(self, path):
        p = self.path(path)
        if not p.is_symlink():
            return None
        target = Path(os.readlink(p))
        if not target.is_absolute():
            target = p.parent / target
        try:
            return "/" + str(target.relative_to(self.root))
        except ValueError:
            return str(target)

    def remove(self, path):
        self.path(path).unlink(missing_ok=True)

    def run(self, argv, *, input=None):
        if argv[0] == "apt-get" and "install" in argv:
            argv = [
                argv[0],
                "-o",
                "Dpkg::Options::=--force-confdef",
                "-o",
                "Dpkg::Options::=--force-confold",
                *argv[1:],
            ]
        result = subprocess.run(
            argv,
            check=False,
            text=True,
            capture_output=True,
            **(
                {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
            ),
            timeout=600,
            env=self.environment,
        )
        if result.returncode:
            raise ConfigurationError("Host command failed: " + argv[0])
        return result.stdout

    def active(self, unit):
        try:
            return self.run(["systemctl", "is-active", unit]).strip() == "active"
        except ConfigurationError:
            return False
