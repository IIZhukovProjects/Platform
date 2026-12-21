"""Manual build, environment configuration, planning and confirmation."""

import hashlib
import json
import time

from platform_backend.common.errors import DomainError
from platform_backend.modules.projects.models import Service
from platform_backend.modules.projects.repository import now

from .contracts import ActiveEnvironment, Manifest, Plan, TargetSettings
from .planning import ZERO, add, amount, fits, placement, subtract, workload_resources
from .repository import identifier, jobs, plans, releases, snapshots


class DeploymentPreview(Plan):
    """Only the public plan response carries the preview, never persisted worker input."""
    migrationSteps: list[str]
    requiresSchemaConfirmation: bool


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


CANCELLABLE_KINDS = {"build", "deploy", "rollback"}


def can_cancel(operation, state):
    if operation["status"] != "failed" or operation["kind"] not in CANCELLABLE_KINDS:
        return False
    if not operation["environmentId"]:
        return operation["kind"] == "build"
    state = state or {}
    return (
        not state.get("needsAttention")
        and not state.get("operationId")
        and (state.get("active") or {}).get("deploymentId") != operation["id"]
    )


class Delivery:
    def __init__(self, repository, catalog, source, dependencies):
        self.repository, self.catalog = repository, catalog
        self.source, self.dependencies = source, dependencies

    def app(self, actor, ident, action):
        app = self.catalog.one("applications", ident)
        actor.require(action, [app.projectId])
        return app

    def environment(self, actor, application, ident, action):
        app = self.app(actor, application, action)
        env = self.catalog.one("environments", ident)
        if env.applicationId != app.id:
            raise DomainError("not_found", "Environment not found in application")
        return app, env

    def listing(self, actor, application):
        app = self.app(actor, application, "application.read")
        # Catalog reads use their own checkout. Complete them before holding a
        # delivery transaction, so concurrent page loads cannot exhaust the pool.
        environments = self.catalog.all("environments", application_id=app.id)
        with self.repository.transaction() as records:
            states = [
                records.environment(env.id)
                for env in environments
            ]
            return {
                "operations": records.list(jobs, app.id),
                "releases": records.list(releases, app.id),
                "environments": states,
                "canDeploy": actor.allows("application.deploy", [app.projectId]),
                "canConfigure": actor.allows("application.delivery.configure"),
                "canUndeploy": actor.admin,
                "canSuspend": actor.admin,
                "placementModes": ["auto", "manual"],
            }

    def overview(self, actor, project_id=None, application_id=None, vps_id=None):
        if project_id:
            actor.require('application.read', [project_id])
            if not application_id:
                self.catalog.one('projects', project_id)
        if application_id:
            selected = self.app(actor, application_id, 'application.read')
            if project_id and selected.projectId != project_id:
                raise DomainError('not_found', 'Application not found in project')
            candidates = [selected]
        else:
            candidates = self.catalog.all('applications', **({'project_id': project_id} if project_id else {}))
        apps = [a for a in candidates if actor.allows('application.read', [a.projectId])]
        ids = {a.id for a in apps}
        envs = self.catalog.for_applications('environments', ids)
        values = self.repository.overview(ids, [e.id for e in envs])
        deliveries = {}
        for app in apps:
            states = []
            for env in envs:
                if env.applicationId != app.id:
                    continue
                state = values['states'].get(env.id, {})
                active = state.get('active')
                states.append(dict(id=env.id, operationId=state.get('operationId'),
                    needsAttention=state.get('needsAttention', False),
                    suspendedPhase=(state.get("suspended") or {}).get("phase"), active=(dict(
                        releaseId=active['releaseId'], deploymentId=active.get('deploymentId'),
                        instances=[{k: i[k] for k in ('id', 'component', 'serviceId', 'vpsId', 'ip', 'port', 'resources') if k in i}
                            for i in active['instances'] if not vps_id or i.get('vpsId') == vps_id]) if active else None)))
            if vps_id:
                states = [s for s in states if s['active'] and s['active']['instances']]
                if not states:
                    continue
            operations = []
            for row in values['operations']:
                if row['applicationId'] != app.id:
                    continue
                public = {k: row.get(k) for k in ('id', 'applicationId', 'environmentId', 'kind',
                    'status', 'createdAt', 'startedAt', 'finishedAt', 'error')}
                public["canCancel"] = actor.allows(
                    "application.deploy", [app.projectId]
                ) and can_cancel(row, values["states"].get(row["environmentId"]))
                public['steps'] = [{k: s.get(k) for k in ('name', 'status', 'startedAt', 'finishedAt')}
                                   for s in row.get('steps', [])]
                public['result'] = (dict(releaseId=row['result'].get('releaseId'))
                                    if row.get('result') else None)
                operations.append(public)
            active_ids = {s['active']['releaseId'] for s in states if s['active']}
            deliveries[app.id] = dict(environments=states, operations=operations,
                releases=[r for r in values['releases'] if r['id'] in active_ids])
        if vps_id:
            apps = [a for a in apps if a.id in deliveries]
            env_ids = {e['id'] for d in deliveries.values() for e in d['environments']}
            envs = [e for e in envs if e.id in env_ids]
        names = self.catalog.names('projects', {a.projectId for a in apps
            if actor.allows('project.read', [a.projectId])})
        return dict(projects=[dict(id=k, name=v) for k, v in names.items()],
                    applications=apps, environments=envs, deliveries=deliveries)

    def operation(self, actor, application, ident):
        app = self.app(actor, application, "application.read")
        with self.repository.transaction() as records:
            operation = records.one(jobs, ident)
            if operation["applicationId"] != application:
                raise DomainError("not_found", "Operation not found in application")
            env_id = operation["environmentId"]
            state = (
                records.environment(env_id)
                if env_id and operation["status"] == "failed"
                else None
            )
        operation["canCancel"] = actor.allows(
            "application.deploy", [app.projectId]
        ) and can_cancel(operation, state)
        return operation

    def cancel_failed(self, actor, application, ident):
        self.app(actor, application, "application.deploy")
        with self.repository.transaction(write=True) as records:
            operation = records.one(jobs, ident)
            if operation["applicationId"] != application:
                raise DomainError("not_found", "Operation not found in application")
            if operation["status"] == "cancelled" and operation.get("cancelledAt") is not None:
                return {"id": ident, "status": "cancelled"}
            env_id = operation["environmentId"]
            state = records.environment(env_id) if env_id else None
            if not can_cancel(operation, state):
                raise DomainError(
                    "conflict",
                    "Only failed operations that no longer control an environment can be cancelled",
                )
            operation.update(
                status="cancelled", cancelledAt=time.time(), cancelledBy=actor.user_id
            )
            records.save(jobs, ident, operation, status="cancelled")
        return {"id": ident, "status": "cancelled"}

    def reconcile(self, actor, application, ident, key, *, expected_revision=None):
        app, env = self.environment(actor, application, ident, "application.deploy")
        idem = fingerprint([actor.user_id, app.id, env.id, "reconcile", key])
        with self.repository.transaction(write=True) as records:
            existing = records.by_key(idem)
            if existing:
                return existing
            state = records.environment(env.id)
            from .suspension import require_running
            require_running(state)
            if state["operationId"] or state["needsAttention"]:
                if expected_revision is not None:
                    return None
                raise DomainError("conflict", "An environment operation is in progress")
            if not state["active"]:
                raise DomainError("conflict", "Environment has no active deployment")
            if expected_revision is not None and state["revision"] != expected_revision:
                return None
            operation = records.queue(app.id, actor.user_id, "reconcile", {}, idem, env.id)
            operation["sequence"] = state.get("sequence", 0) + 1
            records.save(jobs, operation["id"], operation)
            state.update(operationId=operation["id"], sequence=operation["sequence"])
            records.save_environment(state)
            return operation

    def configure(self, actor, application, ident, configuration, expected):
        app, env = self.environment(actor, application, ident, "application.deploy")
        actor.require("application.delivery.configure")
        with self.repository.transaction() as records:
            from .suspension import require_running
            require_running(records.environment(env.id))
        self.dependencies.validate_settings(app, env, configuration)
        # Zone assignment uses the shared catalog transaction. Do it outside the
        # delivery write transaction, especially for SQLite local/test setups.
        if configuration.observabilityZoneId:
            self.dependencies.assign_observability(actor, app, configuration)
        with self.repository.transaction(write=True) as records:
            state = records.environment(env.id)
            from .suspension import require_running
            require_running(state)
            if state["operationId"]:
                raise DomainError("conflict", "An environment operation is in progress")
            if expected != state["configurationRevision"]:
                raise DomainError(
                    "revision_mismatch", "Environment configuration changed"
                )
            state.update(
                configuration=configuration.model_dump(),
                configurationRevision=expected + 1,
            )
            records.save_environment(state)
            return state

    def enqueue_build(self, actor, application, key):
        app = self.app(actor, application, "application.deploy")
        idem = fingerprint([actor.user_id, app.id, "build", key])
        with self.repository.transaction() as records:
            previous = records.by_key(idem)
            if previous:
                return previous
        repo = self.catalog.one("repositories", app.repositoryId)
        commit = self.source.resolve(repo)
        with self.repository.transaction(write=True) as records:
            previous = records.by_key(idem)
            if previous:
                return previous
            snapshot = {
                "id": identifier("src"),
                "applicationId": app.id,
                "repositoryId": repo.id,
                "provider": repo.provider,
                "url": repo.url,
                "ref": repo.ref,
                "commitSha": commit,
                "createdAt": time.time(),
            }
            records.add(snapshots, snapshot["id"], snapshot, application=app.id)
            return records.queue(
                app.id, actor.user_id, "build", {"snapshotId": snapshot["id"]}, idem
            )

    def register_components(self, application, manifest):
        with self.catalog.transaction() as records:
            records.one("applications", application)
            existing = {
                s.key: s for s in records.all("services", application_id=application)
            }
            for key, component in manifest.components.items():
                if key in existing:
                    old = existing[key]
                    if (
                        old.source != "manifest"
                        or old.manifestPath != component.manifestPath
                    ):
                        raise DomainError(
                            "conflict", f"{key}: component conflicts with the catalog"
                        )
                    if old.discoveryStatus == "missing":
                        records.save(
                            "services",
                            old.model_copy(
                                update={
                                    "discoveryStatus": "present",
                                    "revision": old.revision + 1,
                                    "updatedAt": now(),
                                }
                            ),
                            application_id=application,
                            key=key,
                        )
                    continue
                timestamp = now()
                service = Service(
                    id=identifier("svc"),
                    applicationId=application,
                    key=key,
                    name=key,
                    source="manifest",
                    manifestPath=component.manifestPath,
                    sourcePath=component.manifestPath.rpartition("/")[0],
                    definition={"deliveryKind": component.kind},
                    revision=1,
                    createdAt=timestamp,
                    updatedAt=timestamp,
                )
                records.save(
                    "services", service, new=True, application_id=application, key=key
                )

    def reserved_capacity(self, records, hosts, environment, previous):
        active, pending = {}, {}
        previous_endpoints = []
        for state in records.all_environments():
            if state.get("active"):
                deployed = ActiveEnvironment.model_validate(state["active"])
                manifest = Manifest.model_validate(
                    records.one(releases, deployed.releaseId)["manifest"]
                )
                kind = self.catalog.one("environments", state["id"], connection=records.connection).kind
                workloads = manifest.environments[kind].workloads
                for endpoint in deployed.instances:
                    resources = endpoint.resources or workload_resources(
                        manifest.components[endpoint.component],
                        workloads[endpoint.component],
                    )
                    active[endpoint.vpsId] = add(
                        active.get(endpoint.vpsId, ZERO), amount(resources)
                    )
                    if state["id"] == environment:
                        previous_endpoints.append(
                            endpoint.model_copy(update={"resources": resources})
                        )
            if state["id"] != environment:
                for host, quota in state.get("pendingReservations", {}).items():
                    pending[host] = add(
                        pending.get(host, ZERO),
                        (quota["cpu"], quota["memory"], quota["disk"]),
                    )
        for host in hosts:
            cpu, memory, disk = active.get(host.id, ZERO)
            remaining = (
                min(host.cpu, host.total_cpu - cpu)
                if host.total_cpu is not None
                else host.cpu,
                min(host.memory, host.total_memory - memory)
                if host.total_memory is not None
                else host.memory,
                min(host.disk, host.total_disk - disk)
                if host.total_disk is not None
                else host.disk - disk,
            )
            host.cpu, host.memory, host.disk = subtract(
                remaining, pending.get(host.id, ZERO)
            )
        if previous:
            previous = previous.model_copy(update={"instances": previous_endpoints})
        return hosts, previous

    @staticmethod
    def relocation_baseline(app, env, release, state):
        return fingerprint([app.model_dump(mode="json"), env.model_dump(mode="json"), release,
            state["active"], state["configuration"], state["revision"], state["configurationRevision"]])

    def prepare_relocation(self, actor, app, env, release_id, hosts):
        """Resolve modules and remote metadata with no delivery transaction held."""
        with self.repository.transaction() as records:
            state = records.environment(env.id)
            from .suspension import require_running
            require_running(state)
            release = records.one(releases, release_id)
            if not state["active"]:
                raise DomainError("conflict", "An active deployment is required")
            active_job = records.one(jobs, state["active"]["deploymentId"])
            active_revision = state["active"].get("configurationRevision")
            if active_revision is None:
                active_plan_id = active_job.get("request", {}).get("planId")
                if not active_plan_id:
                    raise DomainError("conflict", "Active configuration proof is unavailable")
                active_plan = Plan.model_validate(records.one(plans, active_plan_id))
                active_revision = active_plan.configurationRevision + int(active_plan.kind == "relocate"
                    and active_plan.targetHosts != active_plan.originalHosts)
            if active_revision != state["configurationRevision"]:
                raise DomainError("conflict", "Deploy changed bindings before relocating the active workload")
        manifest = Manifest.model_validate(release["manifest"])
        declared = manifest.environments.get(env.kind)
        if not declared or not declared.enabled or not state["configuration"]:
            raise DomainError("conflict", "An enabled configured environment is required")
        config = TargetSettings.model_validate({**state["configuration"], "hosts": hosts, "placementMode": "manual"})
        entries = self.catalog.all("services", application_id=app.id)
        services = {s.key: s.id for s in entries if s.discoveryStatus == "present" and s.key in manifest.components}
        _capacity, versions = self.dependencies.inspect(actor, app, env, manifest, declared, config, services, existing_only=True)
        if isinstance(versions, dict):
            resolved = {value[0] for key, value in versions.items() if key.startswith("existing-data:")}
            if resolved and resolved != set(active_job.get("dependencies", {}).get("resources", [])):
                raise DomainError("conflict", "Existing resources differ from the active deployment binding proof")
        return dict(baseline=self.relocation_baseline(app, env, release, state),
            services=services, versions=versions)

    def context(self, actor, records, app, env, release, state, *, target_hosts=None, prepared=None, auto_hosts=None, selection=None):
        if target_hosts is not None:
            app = self.catalog.one("applications", app.id, connection=records.connection)
            env = self.catalog.one("environments", env.id, connection=records.connection)
            actor.require("application.deploy", [app.projectId])
            if not prepared or prepared["baseline"] != self.relocation_baseline(app, env, release, state):
                raise DomainError("revision_mismatch", "Relocation inputs changed during inspection")
        if release["applicationId"] != app.id:
            raise DomainError("not_found", "Release not found in application")
        manifest = Manifest.model_validate(release["manifest"])
        declared = manifest.environments.get(env.kind)
        if not declared or not declared.enabled:
            raise DomainError(
                "conflict", "Environment is disabled in deploy.yaml for this release"
            )
        if not state["configuration"]:
            raise DomainError("conflict", "Configure placement and bindings first")
        config = TargetSettings.model_validate(state["configuration"])
        if target_hosts is not None:
            config = TargetSettings.model_validate({**config.model_dump(), "hosts": target_hosts, "placementMode": "manual"})
        elif config.placementMode == "auto":
            config, decisions = self.dependencies.resolve_hosts(
                actor, app, config, records.connection, auto_hosts
            )
            if selection is not None:
                selection.update(hosts=config.hosts, decisions=decisions)
        elif auto_hosts is not None:
            raise DomainError("revision_mismatch", "Placement mode changed; create a new plan")
        previous = (
            ActiveEnvironment.model_validate(state["active"])
            if state["active"]
            else None
        )
        relocation_versions = None
        if target_hosts is not None:
            from .relocation import validate_active
            if not previous or release["id"] != previous.releaseId:
                raise DomainError("revision_mismatch", "Active release changed; create a new relocation plan")
            validate_active(manifest, declared, previous, target_hosts)
            guard = getattr(self.dependencies, "relocation_guard", None)
            if guard is None:
                raise DomainError("conflict", "Relocation safety metadata is unavailable")
            relocation_snapshot = guard(app, env, target_hosts, records.connection)
            relocation_versions = relocation_snapshot["versions"]
        services = {
            s.key: s.id
            for s in self.catalog.all("services", application_id=app.id, connection=records.connection)
            if s.discoveryStatus == "present"
        }
        if (
            manifest.components.keys() != declared.workloads.keys()
            or manifest.components.keys() - services.keys()
        ):
            raise DomainError(
                "conflict",
                "Release components are not synchronized with the application catalog",
            )
        services = {key: services[key] for key in manifest.components}
        if target_hosts is not None:
            if services != prepared["services"]:
                raise DomainError("revision_mismatch", "Application services changed during inspection")
            capacity, versions = relocation_snapshot["capacity"], prepared["versions"]
            if isinstance(versions, dict) and versions.get("hosts") != relocation_snapshot["hosts"]:
                raise DomainError("revision_mismatch", "Destination host identity changed during inspection")
        else:
            capacity, versions = self.dependencies.inspect(
                actor, app, env, manifest, declared, config, services
            )
        capacity, previous = self.reserved_capacity(records, capacity, env.id, previous)
        return (
            manifest,
            declared,
            config,
            previous,
            services,
            capacity,
            fingerprint(
                [
                    app.revision,
                    env.revision,
                    state["revision"],
                    state["configurationRevision"],
                    release["id"],
                    versions,
                    services,
                    *([target_hosts, relocation_versions] if target_hosts is not None else []),
                ]
            ),
        )

    def relocation_plan(self, actor, application, ident, hosts, expected, *, gateway_target=None):
        app, env = self.environment(actor, application, ident, "application.deploy")
        # Validate duplicates and bounded hosts using the existing placement contract.
        if len(hosts) != len(set(hosts)):
            raise DomainError("invalid_input", "VPS selections must be unique")
        hosts = TargetSettings(hosts=hosts).hosts
        # Agent I/O must not hold the global delivery write lock or a DB checkout.
        with self.repository.transaction() as records:
            original = records.environment(env.id)
        if not original["active"]:
            raise DomainError("conflict", "An idle active environment is required")
        previous = ActiveEnvironment.model_validate(original["active"])
        proof_reader = getattr(self.dependencies, "relocation_proofs", None)
        if proof_reader is None:
            raise DomainError("conflict", "Source runtime proof provider is unavailable")
        proofs = proof_reader(previous.instances)
        from .relocation import validate_proofs
        validate_proofs(previous.instances, proofs)
        gateway_proof = None
        if gateway_target is not None:
            if gateway_target not in hosts or gateway_target == previous.gateway.vpsId:
                raise DomainError("invalid_input", "Gateway target must be a selected destination VPS")
            gateway_proof = self.dependencies.gateway_relocation_proof(env, previous)
        prepared = self.prepare_relocation(actor, app, env, previous.releaseId, hosts)
        with self.repository.transaction(write=True) as records:
            state = records.environment(env.id)
            from .suspension import require_running
            require_running(state)
            if state["revision"] != expected:
                raise DomainError("revision_mismatch", "Environment changed")
            if state["operationId"] or state["needsAttention"] or not state["active"]:
                raise DomainError("conflict", "An idle active environment is required")
            if state["active"] != original["active"]:
                raise DomainError("revision_mismatch", "Source environment changed during inspection")
            release = records.one(releases, state["active"]["releaseId"])
            manifest, declared, _, previous, services, capacity, signature = self.context(
                actor, records, app, env, release, state, target_hosts=hosts, prepared=prepared)
            assignments, reservations = placement(manifest, declared, capacity,
                previous.instances, include_reservations=True)
            if gateway_target:
                quota = reservations.setdefault(gateway_target, dict(cpu=0, memory=0, disk=0))
                for key, value in dict(cpu=0.25, memory=128 * 1024**2, disk=128 * 1024**2).items():
                    quota[key] += value
                host = next(h for h in capacity if h.id == gateway_target)
                if not fits((quota["cpu"], quota["memory"], quota["disk"]), (host.cpu, host.memory, host.disk)):
                    raise DomainError("conflict", "Destination lacks capacity for the private gateway")
            from .relocation import projections
            from platform_backend.modules.vps.migration_authority import current_migration
            plan = Plan(id=identifier("plan"), applicationId=app.id, environmentId=env.id,
                migrationId=current_migration(),
                releaseId=release["id"], baseRevision=state["revision"],
                configurationRevision=state["configurationRevision"], fingerprint=signature,
                previous=previous, placement=assignments, services=services, reservations=reservations,
                errors=[], expiresAt=time.time() + 600, kind="relocate", targetHosts=hosts,
                requestedBy=actor.user_id,
                sourceProofs=proofs,
                originalHosts=state["configuration"]["hosts"],
                originalPlacementMode=TargetSettings.model_validate(state["configuration"]).placementMode,
                residualGatewayVpsId=None if gateway_target else previous.gateway.vpsId,
                gatewayTargetVpsId=gateway_target, gatewaySourceProof=gateway_proof,
                warnings=[*([] if gateway_target else ["The private gateway remains on its current VPS; this plan moves HTTP replicas only."]),
                    "Container writable layers are recreated; only stateless workloads are supported."],
                candidates=projections(capacity, reservations))
            records.add(plans, plan.id, plan.model_dump(), application=app.id)
            return plan

    def relocation_plan_detail(self, actor, application, ident, identity):
        app, env = self.environment(actor, application, ident, "application.read")
        with self.repository.transaction() as records:
            plan = Plan.model_validate(records.one(plans, identity))
            if (plan.applicationId, plan.environmentId, plan.kind) != (app.id, env.id, "relocate"):
                raise DomainError("not_found", "Relocation plan not found in environment")
            return plan

    def plan(self, actor, application, ident, release_id, rollback, compatible):
        app, env = self.environment(actor, application, ident, "application.deploy")
        with self.repository.transaction(write=True) as records:
            state = records.environment(env.id)
            from .suspension import require_running
            require_running(state)
            if state["operationId"] or state["needsAttention"]:
                raise DomainError(
                    "conflict",
                    "Environment already has an operation or requires reconciliation",
                )
            release = records.one(releases, release_id)
            if release["applicationId"] != app.id:
                raise DomainError("not_found", "Release not found in application")
            if rollback and not self.successful_release(
                records, app.id, env.id, release_id
            ):
                raise DomainError(
                    "conflict",
                    "Rollback requires a previously successful release in this environment",
                )
            previous = (
                ActiveEnvironment.model_validate(state["active"])
                if state["active"]
                else None
            )
            errors, assignments, reservations, services, signature = [], [], {}, {}, ""
            migration_steps = []
            selection = {}
            requires_confirmation = False
            try:
                manifest, declared, _, previous, services, capacity, signature = (
                    self.context(actor, records, app, env, release, state, selection=selection)
                )
                if selection and not capacity:
                    raise DomainError("conflict", "No eligible application VPS; check pool, access and fresh observations")
                if not rollback:
                    migration_steps = [
                        f"migrate/{key}/{kind}"
                        for key, component in manifest.components.items()
                        for kind, dependency in component.resources.items() if dependency.migrations
                    ]
                if previous and not compatible:
                    active = Manifest.model_validate(
                        records.one(releases, previous.releaseId)["manifest"]
                    )
                    if any(
                        dep.migrations
                        for m in (manifest, active)
                        for c in m.components.values()
                        for dep in c.resources.values()
                    ):
                        requires_confirmation = True
                        raise DomainError(
                            "conflict",
                            "Confirm PostgreSQL schema compatibility with both releases",
                        )
                assignments, reservations = placement(
                    manifest,
                    declared,
                    capacity,
                    previous.instances if previous else (),
                    include_reservations=True,
                )
            except DomainError as exc:
                errors.append(str(exc))
            from platform_backend.modules.vps.migration_authority import current_migration
            plan = Plan(
                migrationId=current_migration(),
                id=identifier("plan"),
                applicationId=app.id,
                environmentId=env.id,
                releaseId=release_id,
                baseRevision=state["revision"],
                configurationRevision=state["configurationRevision"],
                fingerprint=signature,
                previous=previous,
                placement=assignments,
                services=services,
                reservations=reservations,
                errors=errors,
                expiresAt=time.time() + 600,
                placementMode="auto" if selection else "manual",
                autoHosts=selection.get("hosts"),
                hostDecisions=selection.get("decisions", []),
                rollback=rollback,
                schemaCompatible=compatible,
            )
            records.add(plans, plan.id, plan.model_dump(), application=app.id)
            return DeploymentPreview(**plan.model_dump(), migrationSteps=migration_steps,
                                     requiresSchemaConfirmation=requires_confirmation)

    @staticmethod
    def successful_release(records, application, environment, release):
        return any(
            job["environmentId"] == environment
            and job["status"] == "succeeded"
            and job["kind"] in {"deploy", "rollback"}
            and job["result"]["releaseId"] == release
            for job in records.list(jobs, application, limit=1000)
        )

    def confirm(self, actor, application, ident, plan_id, key, *, kind="deploy"):
        app, env = self.environment(actor, application, ident, "application.deploy")
        idem = fingerprint([actor.user_id, app.id, env.id, "deployment" if kind == "deploy" else kind, key])
        prepared = None
        if kind == "relocate":
            with self.repository.transaction() as records:
                existing = records.by_key(idem)
                candidate = Plan.model_validate(records.one(plans, plan_id)) if not existing else None
            if not existing:
                if ((candidate.applicationId, candidate.environmentId, candidate.kind)
                        != (app.id, env.id, "relocate")):
                    raise DomainError("not_found", "Relocation plan not found in environment")
                if candidate.requestedBy != actor.user_id:
                    raise DomainError("forbidden", "Relocation plan belongs to another actor")
                from .relocation import validate_proofs
                validate_proofs(candidate.previous.instances,
                    self.dependencies.relocation_proofs(candidate.previous.instances), candidate.sourceProofs)
                if candidate.gatewayTargetVpsId:
                    from .relocation import validate_gateway_proof
                    validate_gateway_proof(candidate.previous.gateway,
                        self.dependencies.gateway_relocation_proof(env, candidate.previous), candidate.gatewaySourceProof)
                prepared = self.prepare_relocation(actor, app, env, candidate.releaseId, candidate.targetHosts)
        with self.repository.transaction(write=True) as records:
            previous = records.by_key(idem)
            if previous:
                if previous["request"]["planId"] != plan_id:
                    raise DomainError(
                        "conflict", "Idempotency-Key belongs to another plan"
                    )
                return previous
            plan = Plan.model_validate(records.one(plans, plan_id))
            if (plan.applicationId, plan.environmentId) != (app.id, env.id):
                raise DomainError("not_found", "Plan not found in environment")
            if plan.kind != kind:
                raise DomainError("conflict", "Plan kind does not match this operation")
            if kind == "relocate" and plan.requestedBy != actor.user_id:
                raise DomainError("forbidden", "Relocation plan belongs to another actor")
            state = records.environment(env.id)
            from .suspension import require_running
            require_running(state)
            if state["operationId"] or state["needsAttention"]:
                raise DomainError(
                    "conflict",
                    "Environment already has an operation or requires reconciliation",
                )
            if plan.errors or plan.expiresAt <= time.time():
                raise DomainError("conflict", "Create a new deployable plan")
            release = records.one(releases, plan.releaseId)
            _, _, _, _, _, capacity, signature = self.context(
                actor, records, app, env, release, state, target_hosts=plan.targetHosts, prepared=prepared, auto_hosts=plan.autoHosts
            )
            if signature != plan.fingerprint:
                raise DomainError(
                    "revision_mismatch", "Environment inputs changed; create a new plan"
                )
            capacity = {
                host.id: (host.cpu, host.memory, host.disk) for host in capacity
            }
            for host, quota in plan.reservations.items():
                if not fits(
                    (quota.cpu, quota.memory, quota.disk), capacity.get(host, ZERO)
                ):
                    raise DomainError(
                        "conflict", "VPS quotas changed; create a new deployment plan"
                    )
            operation = records.queue(
                app.id,
                actor.user_id,
                "relocate" if plan.kind == "relocate" else "rollback" if plan.rollback else "deploy",
                {"planId": plan.id},
                idem,
                env.id,
            )
            operation["sequence"] = state.get("sequence", 0) + 1
            records.save(jobs, operation["id"], operation)
            state.update(
                operationId=operation["id"],
                sequence=operation["sequence"],
                pendingReservations={
                    host: quota.model_dump()
                    for host, quota in plan.reservations.items()
                },
            )
            records.save_environment(state)
            return operation

    def recover(self, actor, application, identity, key):
        self.app(actor, application, "application.deploy")
        idem = fingerprint([actor.user_id, application, identity, "recover", key])
        with self.repository.transaction(write=True) as records:
            existing = records.by_key(idem)
            if existing:
                return existing
            failed = records.one(jobs, identity)
            if failed["applicationId"] != application or not failed["environmentId"]:
                raise DomainError("not_found", "Deployment operation not found")
            environment = failed["environmentId"]
            state = records.environment(environment)
            from .suspension import require_running
            require_running(state)
            if (
                failed["status"] != "needs_attention"
                or not state["needsAttention"]
                or state["operationId"] != identity
            ):
                raise DomainError("conflict", "Operation does not require recovery")
            original = (
                failed["request"]["operationId"]
                if failed["kind"] == "recover"
                else identity
            )
            operation = records.queue(
                application,
                actor.user_id,
                "recover",
                {"operationId": original},
                idem,
                environment,
            )
            operation["sequence"] = state.get("sequence", 0) + 1
            records.save(jobs, operation["id"], operation)
            state.update(operationId=operation["id"], sequence=operation["sequence"])
            records.save_environment(state)
            return operation
