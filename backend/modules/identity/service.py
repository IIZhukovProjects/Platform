"""Public identity module entry point; no HTTP, mocks or framework dependencies."""

from .accounts import Accounts
from .sessions import Sessions
from .permissions import PERMISSIONS, Principal


class IdentityService:
    def __init__(self, repository, settings, delivery=None):
        self.repository = repository
        self.accounts = Accounts(repository, settings, delivery)
        self.sessions = Sessions(repository, settings)
        self.accounts.seed_roles()

    def audit(self, actor):
        actor.require("identity.audit.read")
        return self.repository.all("audit")[-100:]
