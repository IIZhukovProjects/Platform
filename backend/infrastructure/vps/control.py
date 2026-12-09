"""Private backend control-route discovery; no agent token enters the VPN app."""
from dataclasses import dataclass,field
import hashlib
import ipaddress
import json
import re
import time
from typing import Callable
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from platform_backend.modules.vps import repository
from platform_backend.modules.vps import control_routes
from platform_backend.modules.vps.state_repository import agents


@dataclass(frozen=True)
class RelayRoute:
    credentials:dict=field(repr=False)
    state_dir:object=field(repr=False)
    target:tuple[str,int]
    fingerprint:str
    valid_until:float
    verify:Callable=field(repr=False)
    mode:str="icmp-control"
    gateway_id:str|None=None

    def __post_init__(self):
        if self.target[0]!="127.0.0.1" or not 1024<=self.target[1]<=65535:
            raise ValueError("Control relay target must be a reserved gateway loopback port")
        if not self.credentials.get("expected_fingerprint"):
            raise ValueError("Control gateway requires an independently verified SSH host key")


class AgentControlRoutes:
    def __init__(self,store,*,clock=time.time,http_factory=None):
        self.store,self.clock=store,clock
        self.http_factory=http_factory or (lambda:httpx.Client(timeout=5,follow_redirects=False,trust_env=False))

    def host(self,url):
        parsed=urlsplit(url)
        if (parsed.scheme!="http" or parsed.port!=1111 or parsed.username or parsed.password
                or parsed.path not in ("","/") or parsed.query or parsed.fragment):return None
        try:
            if not ipaddress.ip_address(parsed.hostname).is_private:return None
        except (ValueError,TypeError):return None
        with self.store.engine.connect() as connection:
            rows=connection.execute(select(repository.hosts).where(repository.hosts.c.mesh_ip==parsed.hostname,
                repository.hosts.c.status!="detached").limit(2)).mappings().all()
        if len(rows)!=1:return None
        host=dict(rows[0]);configured=urlsplit(json.loads(host["public"]).get("agentUrl") or "")
        return host if (configured.scheme,configured.hostname,configured.port)==("http",parsed.hostname,1111) else None

    def configured(self,url):
        host=self.host(url)
        return bool(host and control_routes.configured(self.store,host["id"]))

    def _agent(self,host_id):
        # Discovery reads existing enrollment; it must not initialize an agent
        # or queue FOR UPDATE behind the shared locks of native authorization.
        # The former ensure_agent transaction released its lock before returning
        # too; request guards and identity-proof commit still recheck authority.
        with self.store.engine.connect() as connection:
            row=connection.execute(select(agents).where(agents.c.host_id==host_id)).mappings().first()
        if row is None:raise ValueError('Native agent enrollment is missing')
        return dict(row)

    def routes(self,url):
        host=self.host(url)
        if not host:raise ValueError("No enrolled agent endpoint for control route")
        agent=self._agent(host["id"])
        if agent["status"]=="revoked" or agent["desired_status"]=="revoked":raise ValueError("Agent is revoked")
        foreign=self.store.decrypt(host["credential"])
        if not foreign.get("agent_token"):raise ValueError("Target agent credential missing")
        result=[]
        for row in control_routes.candidates(self.store,host["id"]):
            gateway=self.store.host(row["gateway"])
            public=json.loads(gateway["public"])
            pin=public.get("hostKeyFingerprint")
            state=self._agent(gateway["id"])
            if (not pin or state["status"]=="revoked" or state["desired_status"]=="revoked"):continue
            credentials=self.store.decrypt(gateway["credential"])
            credentials.update(ssh_host=public["sshHost"],ssh_port=public.get("sshPort",22),ssh_user=public.get("sshUser","root"))
            credentials["expected_fingerprint"]=pin
            destination={key:credentials[key] for key in ("ssh_host","ssh_port","ssh_user")}
            stamp=hashlib.sha256(json.dumps([row["id"],row["revision"],row["incarnation"],
                host["credential"],gateway["credential"],pin,destination],separators=(",",":")).encode()).hexdigest()
            expiry=row["verified_until"]
            expected_identity=agent["remote_identity"] or row["verified_identity"]
            if (row["verified_generation"] or 0)<agent["credential_generation"] or (
                    expected_identity and row["verified_identity"]!=expected_identity):expiry=0
            def verify(endpoint,*,row=row,gateway=gateway,pin=pin,expected=expected_identity,agent=agent,host=host,destination=destination):
                parsed=urlsplit(endpoint)
                if parsed.scheme!="http" or parsed.hostname!="127.0.0.1":raise ValueError("Invalid local relay endpoint")
                from .client import before_agent_request
                before_agent_request()
                with self.http_factory() as http:
                    with http.stream("GET",endpoint.rstrip("/")+"/v1/identity",
                            headers={"Authorization":"Bearer "+foreign["agent_token"]}) as response:
                        if response.status_code!=200:raise ValueError("Agent control identity probe rejected")
                        content=bytearray()
                        for chunk in response.iter_bytes():
                            content.extend(chunk)
                            if len(content)>65536:raise ValueError("Identity proof exceeds bound")
                identity=json.loads(content)
                ident=identity.get("identity")
                if (not isinstance(ident,str) or not re.fullmatch(r"agent_[a-f0-9]{32}",ident)
                        or identity.get("status")!="ready" or identity.get("version")!=agent["desired_version"]
                        or type(identity.get("credentialGeneration")) is not int
                        or identity["credentialGeneration"]<agent["credential_generation"]
                        or expected and ident!=expected):raise ValueError("Unexpected native agent identity")
                current=self.store.host(gateway["id"])
                if (not current or current["credential"]!=gateway["credential"]
                        or json.loads(current["public"]).get("hostKeyFingerprint")!=pin
                        or {"ssh_host":json.loads(current["public"]).get("sshHost"),"ssh_port":json.loads(current["public"]).get("sshPort",22),"ssh_user":json.loads(current["public"]).get("sshUser","root")}!=destination):
                    raise ValueError("Gateway credentials changed during probe")
                control_routes.record_verified(self.store,row,identity,host["credential"],gateway["credential"],pin,clock=self.clock)
                return self.clock()+30
            result.append(RelayRoute(credentials,self.store.state_dir,("127.0.0.1",row["port"]),stamp,expiry,verify,gateway_id=gateway['id']))
        return sorted(result,key=lambda route:(route.valid_until<=self.clock(),route.fingerprint))
