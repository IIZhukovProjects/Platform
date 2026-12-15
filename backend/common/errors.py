class ResourceNotFound(LookupError):
    pass


class DomainError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class AgentApplyFailed(DomainError):
    """The agent reported a terminal failure. Partial resources may remain."""
