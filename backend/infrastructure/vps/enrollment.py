"""Existing agent installer rendered as a private SSH-stdin enrollment artifact."""
import base64
from dataclasses import dataclass,field
import gzip
import hashlib
import io
import json
from pathlib import Path,PurePosixPath
import shlex
import tarfile

from platform_backend.infrastructure.ssh import SSHError as BootstrapError


def agent_archive(source):
    source = Path(source)
    if not (source / "main.py").is_file():
        source = source / "agent"
    if not (source / "main.py").exists():
        raise BootstrapError("Agent source is unavailable")
    import gzip

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for path in sorted(source.rglob("*.py")):
            if (
                not path.is_file()
                or path.is_symlink()
                or set(path.parts).intersection({"__pycache__", "tests", "build"})
            ):
                continue
            data = path.read_bytes()
            info = tarfile.TarInfo("agent/" + str(path.relative_to(source)))
            info.size = len(data)
            info.mode = 384
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            archive.addfile(info, io.BytesIO(data))
    return gzip.compress(raw.getvalue(), mtime=0)

def remote_installer(bundle, archive_digest):
    """SSH's sole executor installs Python agent, then delegates host management."""
    quoted = shlex.quote(bundle)
    return f"""#!/bin/sh\nset -eu\numask 077\nBUNDLE={quoted}\ntrap 'rm -rf -- "$BUNDLE"' EXIT\nLOG=/var/log/platform-agent-install.log\ninstall -d -m 700 /etc/platform-agent /opt/platform-agent /var/lib/platform-agent\nprintf '%s  %s\\n' '{archive_digest}' "$BUNDLE/source.tgz" | sha256sum -c - >>"$LOG" 2>&1\nexport DEBIAN_FRONTEND=noninteractive\napt-get update -qq >>"$LOG" 2>&1\napt-get -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold install -y -qq python3-venv >>"$LOG" 2>&1\npython3 -m venv /opt/platform-agent/venv >>"$LOG" 2>&1\n/opt/platform-agent/venv/bin/pip install --disable-pip-version-check fastapi==0.162.0 uvicorn==0.54.0 psutil==7.2.2 cryptography==44.0.0 opentelemetry-sdk==1.45.2 opentelemetry-exporter-otlp-proto-common==1.45.2 "websockets==16.1.1; python_version < '3.11'" "websockets==17.4; python_version >= '3.11'" >>"$LOG" 2>&1\ntar --no-same-owner -xzf "$BUNDLE/source.tgz" -C /opt/platform-agent\n# Fixed archive mtimes can leave valid-looking bytecode across upgrades.\nfind /opt/platform-agent/agent -type d -name __pycache__ -prune -exec rm -rf -- {{}} +\ninstall -m 600 "$BUNDLE/configuration.json" /etc/platform-agent/bootstrap.json\nPYTHON=/opt/platform-agent/venv/bin/python\n"$PYTHON" /opt/platform-agent/agent/main.py configure --file /etc/platform-agent/bootstrap.json --state-dir /var/lib/platform-agent > /var/lib/platform-agent/bootstrap-result.json\n# A separate supervisor restarts only after the agent CLI journal is durable.\nsystemctl restart platform-agent.service\n"$PYTHON" /opt/platform-agent/agent/main.py configure --file /etc/platform-agent/bootstrap.json --state-dir /var/lib/platform-agent > /var/lib/platform-agent/bootstrap-result.json\nfor attempt in $(seq 1 20); do\n  if systemctl is-active --quiet platform-agent.service; then break; fi\n  sleep 1\ndone\nsystemctl is-active --quiet platform-agent.service\ncat /var/lib/platform-agent/bootstrap-result.json\nrm -rf -- "$BUNDLE"\n"""

@dataclass(frozen=True)
class EnrollmentArtifact:
    host_id:str
    generation:int
    sha256:str
    content:bytes=field(repr=False)


def validate_archive(archive):
    if len(archive)>16*1024*1024:raise ValueError("Agent archive exceeds bound")
    size=0
    with tarfile.open(fileobj=io.BytesIO(archive),mode="r:gz") as source:
        members=source.getmembers()
        if not members or len(members)>4096:raise ValueError("Invalid agent archive")
        names=set()
        for item in members:
            path=PurePosixPath(item.name)
            size+=item.size
            if (not item.isfile() or path.is_absolute() or ".." in path.parts or not path.parts
                    or path.parts[0]!="agent" or path.suffix!=".py" or item.name in names
                    or size>32*1024*1024):raise ValueError("Unsafe agent archive member")
            names.add(item.name)
        if "agent/main.py" not in names:raise ValueError("Agent entrypoint is missing")


def render_enrollment(configuration,archive):
    from agent.src.modules.configuration import HostConfiguration
    configuration=HostConfiguration.model_validate(configuration).model_dump(mode="json")
    validate_archive(archive)
    payload=dict(configuration=configuration,archive=base64.b64encode(archive).decode(),
        archiveSha256=hashlib.sha256(archive).hexdigest())
    encoded=base64.b64encode(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).decode()
    # Keep the actual normal SSH installer identical: only delivery is wrapped.
    installer_source=__import__('inspect').getsource(remote_installer)
    program=ENROLLMENT_PROGRAM.replace("__REMOTE_INSTALLER__",installer_source).replace("__PAYLOAD__",encoded)
    script=("#!/bin/sh\nset -eu\numask 077\nexport PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
        "[ $(id -u) -eq 0 ] || exit 1\n"
        "command -v python3 >/dev/null 2>&1 || { apt-get update -qq; DEBIAN_FRONTEND=noninteractive apt-get install -y python3-minimal; }\n"
        "python3 -I - <<'PLATFORM_ENROLLMENT_PY'\n"+program+"\nPLATFORM_ENROLLMENT_PY\n").encode()
    return EnrollmentArtifact(configuration["hostId"],configuration["generation"],hashlib.sha256(script).hexdigest(),script)


ENROLLMENT_PROGRAM=r'''
import base64,hashlib,json,os,pathlib,shlex,shutil,signal,stat,subprocess,sys,tempfile
os.umask(0o077)
__REMOTE_INSTALLER__
bundle=None
try:
 if os.geteuid()!=0 or sys.platform!='linux':raise ValueError('Linux root required')
 payload=json.loads(base64.b64decode('__PAYLOAD__',validate=True))
 config=payload['configuration']
 digest=hashlib.sha256(json.dumps(config,sort_keys=True,separators=(',',':')).encode()).hexdigest()
 archive=base64.b64decode(payload['archive'],validate=True)
 if hashlib.sha256(archive).hexdigest()!=payload['archiveSha256']:raise ValueError('Checksum mismatch')
 journal=pathlib.Path('/var/lib/platform-agent/configuration/status.json')
 if journal.exists() or journal.is_symlink():
  fd=os.open(journal,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
  with os.fdopen(fd,'rb') as stream:
   info=os.fstat(stream.fileno())
   if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022 or info.st_size>1024*1024:raise ValueError('Untrusted host journal')
   prior=json.load(stream)
  if prior.get('hostId')!=config['hostId']:raise ValueError('Host identity mismatch')
  if prior.get('desiredGeneration',0)>config['generation']:raise ValueError('Stale enrollment generation')
  if prior.get('desiredGeneration')==config['generation'] and prior.get('digest')!=digest:
   raise ValueError('Enrollment generation digest differs')
 lifecycle=pathlib.Path('/var/lib/platform-agent/lifecycle.sqlite3')
 if lifecycle.exists() or lifecycle.is_symlink():
  info=lifecycle.lstat()
  if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022:raise ValueError('Untrusted lifecycle journal')
  import sqlite3
  database=sqlite3.connect('file:'+str(lifecycle)+'?mode=ro',uri=True,timeout=5)
  try:row=database.execute('SELECT data FROM identity WHERE id=1').fetchone()
  finally:database.close()
  current=json.loads(row[0]) if row else None
  if not current:raise ValueError('Missing current identity')
  if not config['agent'].get('reenroll') and (current.get('revoked')
      or current.get('activeHash')!=hashlib.sha256(config['agent']['token'].encode()).hexdigest()):
   raise ValueError('Fresh explicit reenrollment required')
 bundle=pathlib.Path(tempfile.mkdtemp(prefix='platform-enrollment-',dir='/tmp'))
 (bundle/'source.tgz').write_bytes(archive)
 (bundle/'configuration.json').write_text(json.dumps(config))
 installer=bundle/'install.sh';installer.write_text(remote_installer(str(bundle),payload['archiveSha256']))
 process=subprocess.Popen(['/bin/sh',str(installer)],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
 try:output,error=process.communicate(timeout=1800)
 except subprocess.TimeoutExpired:
  os.killpg(process.pid,signal.SIGTERM)
  try:output,error=process.communicate(timeout=5)
  except subprocess.TimeoutExpired:
   os.killpg(process.pid,signal.SIGKILL);output,error=process.communicate()
  raise ValueError('Installer timed out') from None
 if process.returncode or len(output)>1024*1024:raise ValueError('Installer did not confirm configuration')
 result=json.loads(output)
 if (result.get('hostId')!=config['hostId'] or result.get('phase')!='applied'
     or result.get('appliedGeneration')!=config['generation'] or result.get('digest')!=digest):
  raise ValueError('Configuration receipt differs from enrollment')
 print(json.dumps({key:result[key] for key in ('hostId','phase','appliedGeneration','digest')}))
except Exception:
 print('Platform enrollment failed; inspect private host install log',file=sys.stderr)
 raise SystemExit(1) from None
finally:
 if bundle is not None:shutil.rmtree(bundle,ignore_errors=True)
'''
