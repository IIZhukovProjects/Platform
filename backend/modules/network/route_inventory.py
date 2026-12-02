"""Controller-only metadata for recorded logical HTTP route sessions.

A stored pin is not evidence of an active TCP connection or a usable path.
No subject/affinity, credential, destination URL or request data is returned.
"""
import re

from sqlalchemy import select

from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.control_routes import transaction
from .egress_contracts import InternetConfiguration
from .egress_repository import Records, sessions
from .transport_controller import current_scope

PATH = '/api/v1/network/internet/controller/routes'


class ControllerRoutes:
    def __init__(self, service):
        self.service = service

    def inventory(self, workload, *, cursor=None, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise DomainError('invalid_input', 'Route page limit must be between 1 and 100')
        if cursor is not None and (not isinstance(cursor, str) or not re.fullmatch(r'route_[a-f0-9]{32}', cursor)):
            raise DomainError('invalid_input', 'Invalid route page cursor')
        with transaction(self.service.store, read_authority=True) as connection:
            scope = current_scope(self.service, connection, workload)
            revision, raw = Records(connection).config()
            config = InternetConfiguration.model_validate(raw)
            bindings = {}
            for binding in config.bindings:
                if not binding.enabled:
                    continue
                try:
                    self.service._catalog_scope(binding, connection)
                except DomainError as error:
                    if error.code not in ('not_found', 'forbidden'):
                        raise
                    continue
                bindings[binding.id] = binding
            now = self.service.clock()
            # Deliberately do not SELECT the affinity or subject columns. These
            # rows are control metadata, not request/credential diagnostics.
            query = select(sessions.c.id, sessions.c.binding, sessions.c.proxy_id,
                           sessions.c.exit_id, sessions.c.valid_until).where(
                sessions.c.binding.in_(tuple(bindings)), sessions.c.valid_until > now)
            if cursor is not None:
                query = query.where(sessions.c.id > cursor)
            rows = connection.execute(query.order_by(sessions.c.id).limit(limit + 1)).mappings().all()
            items = []
            for row in rows[:limit]:
                binding = bindings[row['binding']]
                items.append(dict(id=row['id'], bindingId=binding.id, bindingName=binding.name,
                    projectId=binding.projectId, applicationId=binding.applicationId,
                    environmentId=binding.environmentId, serviceId=binding.serviceId,
                    destinationProfileId=binding.destinationProfileId,
                    proxyId=row['proxy_id'], exitId=row['exit_id'],
                    sessionValidUntil=row['valid_until']))
            return dict(revision=revision, generation=scope['generation'], issuedAt=now,
                validUntil=now + 30, items=items,
                nextCursor=rows[limit - 1]['id'] if len(rows) > limit else None)
