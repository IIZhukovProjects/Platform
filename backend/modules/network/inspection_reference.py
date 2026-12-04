"""Immutable public inspection preparation. Never grants native I/O authority."""
from dataclasses import dataclass,field
import json


@dataclass(frozen=True,init=False)
class InspectionReference:
    _encoded: str=field(repr=False)

    def __init__(self,authority):
        # No mutable command/authority alias survives preparation. Every view is
        # detached; the task and later comparison refer to one exact JSON grant.
        object.__setattr__(self,'_encoded',json.dumps(authority,sort_keys=True,
            separators=(',',':'),allow_nan=False))

    @property
    def authority(self):
        return json.loads(self._encoded)

    @property
    def operation(self):
        return 'inspect'

    @property
    def command(self):
        return {'operation':'inspect','grant':self.authority}

    def matches(self,authorized):
        return (authorized.operation=='inspect' and authorized.authority==self.authority
                and authorized.command==self.command)
