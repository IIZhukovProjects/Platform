import hashlib
import json
import time

import pytest
from sqlalchemy import select

from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_contracts import NodeApplyRequest
from platform_backend.modules.vps.repository import jobs
from platform_vps_worker.internet_nodes import apply_node
from .test_egress_discovery import system, ADMIN, wg_ingress, assert_error


def request(system):
    ingress, _ = wg_ingress()
    config = {**system.config, "ingresses": [ingress]}
    system.service.configure(ADMIN, config, 1, "node-ingress")
    system.node_config = config
    ident = "dev_"+"1"*32
    catalog = dict(schemaVersion=1, revision=1, addressSpace=["10.203.0.0/16", "fd42:203::/64"],
        devices=[dict(id=ident, publicKey=wg_ingress()[0]["publicKey"], ipv4="10.203.0.2", ipv6="fd42:203::2",
            enabled=True, deleted=False, exitPool=["de"], preferredExitId=None, revision=1)])
    catalog["policyHash"] = "sha256:"+hashlib.sha256(json.dumps(catalog, sort_keys=True,
        separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
    return NodeApplyRequest(nodeId="ru1", revision=2, generation=1, sequence=1,
                            catalog=catalog, selections={ident: "de"})


class Missing(RuntimeError):
    status_code = 404


class Agent:
    def __init__(self):
        self.tasks = {}
        self.posts = []
        self.closed = False
        self.feature = True

    def request(self, method, path, body=None):
        if path.endswith("/capabilities"):
            return dict(version=1, features=["internet-wg-v1"] if self.feature else [])
        if method == "GET":
            if path.split("/")[-1] not in self.tasks: raise Missing()
            return self.tasks[path.split("/")[-1]]
        self.posts.append(body)
        payload = json.loads(body["payload"])
        view = payload["controllerView"]
        receipt = dict(nodeId=payload["nodeId"], revision=view["revision"],
            generation=view["configuration"]["ownerGeneration"], deviceRevision=payload["catalog"]["revision"],
            devicePolicyHash=payload["catalog"]["policyHash"], peers=1,
            validUntil=view["issuedAt"]+view["configuration"]["deviceLeaseSeconds"])
        result = dict(taskId=body["taskId"], status="succeeded", result=receipt)
        self.tasks[body["taskId"]] = result
        return result

    def close(self): self.closed = True


def queued(system):
    body = request(system)
    controller, token = system.identity(host="ru1", service_id="svc-vpn")
    operation = system.service.submit_node(controller, body, "node-1")
    job = system.store.claim("node-worker", lane="control")
    assert job["id"] == operation["operationId"]
    return body, controller, job


def test_node_operation_is_scoped_idempotent_and_cannot_submit_raw_root_commands(system):
    body = request(system)
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    first = system.service.submit_node(controller, body, "node")
    assert system.service.submit_node(controller, body, "node")["operationId"] == first["operationId"]
    assert_error("forbidden", lambda: system.service.submit_node(system.workload, body, "untrusted"))
    replica, _ = system.identity(service_id="svc-vpn")
    assert_error("forbidden", lambda: system.service.submit_node(replica, body, "wrong-host"))
    assert_error("forbidden", lambda: system.service.submit_node(controller, body.model_copy(update={"nodeId":"ru2"}), "wrong-node"))
    changed = body.model_copy(update={"sequence":2})
    assert_error("conflict", lambda: system.service.submit_node(controller, changed, "node"))
    from pydantic import ValidationError
    with pytest.raises(ValidationError): NodeApplyRequest.model_validate({**body.model_dump(), "argv":["sh"]})


def test_revoked_or_superseded_controller_is_rechecked_before_external_effect(system):
    body, controller, job = queued(system)
    agent = Agent()
    system.workloads.repository.revoke(controller["id"])
    assert_error("forbidden", lambda: apply_node(system.store, job, service=system.service,
        client_factory=lambda node: agent))
    assert agent.posts == []


def test_immutable_dispatch_retry_reuses_agent_receipt_without_extending_authority(system):
    body, controller, job = queued(system)
    agent = Agent()
    first = apply_node(system.store, job, service=system.service, client_factory=lambda node: agent)
    with system.service.repository.transaction() as records: frozen = records.dispatch(job["id"])
    system.service.clock = lambda: frozen["controllerView"]["issuedAt"] + 20
    second = apply_node(system.store, job, service=system.service, client_factory=lambda node: agent)
    assert first == second and len(agent.posts) == 1
    assert agent.closed and system.key not in agent.posts[0]["payload"]
    with system.service.repository.transaction() as records: assert records.dispatch(job["id"]) == frozen
    system.store.finish(job, "succeeded", first)
    result = system.service.node_operation(controller, job["id"])
    assert result["result"]["devicePolicyHash"] == body.catalog.policyHash


def test_expired_frozen_dispatch_does_not_issue_a_fresh_root_grant(system):
    body, controller, job = queued(system)
    frozen = system.service.node_dispatch(job)
    system.service.clock = lambda: frozen["controllerView"]["validUntil"] + 1
    agent = Agent()
    assert_error("unavailable", lambda: apply_node(system.store, job, service=system.service,
        client_factory=lambda node: agent))
    assert not agent.posts


def test_new_config_blocks_effects_but_current_controller_can_read_historical_status(system):
    body, controller, job = queued(system)
    system.service.configure(ADMIN, system.node_config, 2, "new-config")
    agent = Agent()
    assert_error("revision_mismatch", lambda: apply_node(system.store, job, service=system.service,
        client_factory=lambda node: agent))
    assert not agent.posts
    assert system.service.node_operation(controller, job["id"])["operationId"] == job["id"]


def test_missing_agent_capability_has_no_command_or_direct_fallback(system):
    body, controller, job = queued(system)
    agent = Agent(); agent.feature = False
    assert_error("unavailable", lambda: apply_node(system.store, job, service=system.service,
        client_factory=lambda node: agent))
    assert not agent.posts and agent.closed


def test_unauthorized_exit_selection_and_wrong_job_actor_are_rejected(system):
    body, controller, job = queued(system)
    ident = next(iter(body.selections))
    changed = body.model_copy(update={"selections":{ident:"nl"}})
    assert_error("forbidden", lambda: system.service.submit_node(controller, changed, "wrong-pool"))
    forged = {**job, "actor_user_id":"some-user"}
    assert_error("forbidden", lambda: system.service.authorize_node_job(forged))


def test_http_node_operations_use_workload_identity_not_user_or_agent_credentials(system):
    from types import SimpleNamespace
    from fastapi import FastAPI, HTTPException
    from fastapi.exception_handlers import http_exception_handler
    from fastapi.testclient import TestClient
    from platform_backend.api.network.egress import create_router
    from platform_backend.api.common.security import install_security
    from platform_backend.api.common.errors import install_domain_errors
    from platform_backend.modules.network.repository import NetworkRepository
    from platform_backend.modules.identity.repository import IdentityRepository
    from platform_backend.modules.identity.service import IdentityService

    body=request(system)
    controller,token=system.identity(host="ru1",service_id="svc-vpn")
    _,replica_token=system.identity(service_id="svc-vpn")
    app=FastAPI()
    app.add_exception_handler(HTTPException,http_exception_handler)
    app.state.observability_workloads=system.workloads
    app.state.network_access=SimpleNamespace(repository=NetworkRepository(system.store.engine))
    app.router.routes.extend(create_router(system.service).routes)
    install_domain_errors(app)
    identity=IdentityService(IdentityRepository(system.store.engine),system.store.config)
    install_security(app,identity,system.store,system.store.config,"test-control-token-not-a-secret")
    path="/api/v1/network/internet/node-operations"
    with TestClient(app) as client:
        assert client.post(path,json=body.model_dump(mode="json"),headers={"Idempotency-Key":"http-node"}).status_code==401
        headers={"Authorization":token,"Idempotency-Key":"http-node"}
        created=client.post(path,json=body.model_dump(mode="json"),headers=headers)
        assert created.status_code==202,created.text
        operation=created.json()["operationId"]
        assert created.headers["Cache-Control"]=="no-store"
        assert created.headers["X-Platform-Operation-Id"]==operation
        read=client.get(path+"/"+operation,headers={"Authorization":token})
        assert read.status_code==200,read.text
        assert read.headers["Cache-Control"]=="no-store"
        for credential in (system.authorization,replica_token):
            denied={**headers,"Authorization":credential}
            assert client.post(path,json=body.model_dump(mode="json"),headers=denied).status_code==403
            assert client.get(path+"/"+operation,headers=denied).status_code==403
        raw={**body.model_dump(mode="json"),"argv":["sh"]}
        assert client.post(path,json=raw,headers=headers).status_code==422
        system.workloads.repository.revoke(controller["id"])
        assert client.get(path+"/"+operation,headers={"Authorization":token}).status_code==401


def test_completed_peer_idempotent_post_contains_original_receipt(system):
    body,controller,job=queued(system);agent=Agent()
    result=apply_node(system.store,job,service=system.service,client_factory=lambda node:agent)
    system.store.finish(job,'succeeded',result)
    replay=system.service.submit_node(controller,body,'node-1')
    assert replay['operationId']==job['id'] and replay['status']=='succeeded'
    assert replay['result']['devicePolicyHash']==result['receipt']['devicePolicyHash']
    assert replay['result']['validUntil']==result['receipt']['validUntil'] and len(agent.posts)==1
