"""Durable file CAS for an authorized PostgreSQL endpoint cutover.

The caller owns installation maintenance and verifies the assigned host/path.
Only existing regular files are replaced. Originals stay on this same host in
an owned private receipt directory. Individual Docker file binds require an
explicit inode-preserving write followed by validation and graceful reload.
This module does not reload services, authorize a cutover or log file contents.
"""
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import socket
import tempfile
import time

from .postgres_runtime import _read, _write
from .postgres_host import capture_container,inspect_container,command


class EndpointHostError(RuntimeError):
    pass


def _directory(path, *, private):
    path=Path(path)
    if not path.is_absolute() or path.resolve()!=path or not path.is_dir():
        raise EndpointHostError('Expected an existing canonical directory')
    info=path.stat()
    if info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)&(0o077 if private else 0o022):
        raise EndpointHostError('Unsafe endpoint or receipt directory ownership/permissions')
    return path


def _sync(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def _read_target(fd):
    info=os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid()
            or stat.S_IMODE(info.st_mode)&0o022 or info.st_size>2*1024**2):
        raise EndpointHostError('Unsafe endpoint file ownership, permissions or size')
    os.lseek(fd,0,os.SEEK_SET)
    raw=bytearray()
    while True:
        block=os.read(fd,65536)
        if not block:break
        raw.extend(block)
        if len(raw)>2*1024**2:raise EndpointHostError('Endpoint file exceeds expected size')
    return info,bytes(raw)


def replace_existing(path, *, expected_hash, desired, receipt_directory, plan_hash,
                     preserve_inode=False, expected_identity=None):
    """Apply once; a lost completed reply reconciles without rewriting bytes.

    Partial in-place writes are deliberately unknown outcomes, never accepted
    or overwritten automatically. The original, durable intent and inode remain
    available for an explicit operator recovery. No restart/reload is sent here.
    """
    if (not all(isinstance(v,str) and re.fullmatch(r'[a-f0-9]{64}',v) for v in (expected_hash,plan_hash))
            or not isinstance(desired,bytes) or not desired or len(desired)>2*1024**2
            or type(preserve_inode) is not bool
            or preserve_inode and (not isinstance(expected_identity,tuple) or len(expected_identity)!=2
                or any(type(v) is not int or v<0 for v in expected_identity))):
        raise EndpointHostError('Invalid endpoint CAS scope')
    path=Path(path)
    _directory(path.parent,private=False)
    receipts=_directory(receipt_directory,private=True)
    if not path.is_absolute() or path.resolve()!=path:
        raise EndpointHostError('Endpoint file must not traverse symlinks')
    name=sha256(str(path).encode()).hexdigest()
    intent,backup=receipts/(name+'.json'),receipts/(name+'.original')
    scope=dict(version=1,planHash=plan_hash,path=str(path),beforeHash=expected_hash,
        afterHash=sha256(desired).hexdigest(),preserveInode=preserve_inode,
        expectedIdentity=list(expected_identity) if preserve_inode else None)
    encoded=json.dumps(scope,sort_keys=True,separators=(',',':')).encode()
    fd=os.open(path,os.O_RDWR|os.O_NOFOLLOW)
    temporary=None
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        info,current=_read_target(fd)
        if preserve_inode and (info.st_dev,info.st_ino)!=expected_identity:
            raise EndpointHostError('Bound endpoint inode changed since capture')
        def same_path():
            actual=path.lstat()
            if not stat.S_ISREG(actual.st_mode) or (actual.st_dev,actual.st_ino)!=(info.st_dev,info.st_ino):
                raise EndpointHostError('Endpoint path changed while applying its captured update')
        same_path()
        try:recorded=_read(intent,limit=8192)
        except FileNotFoundError:recorded=None
        if recorded is not None and recorded!=encoded:
            raise EndpointHostError('Endpoint receipt belongs to a different plan or content')
        current_hash=sha256(current).hexdigest()
        if current_hash not in (expected_hash,scope['afterHash']):
            raise EndpointHostError('Endpoint bytes changed or a partial write needs inspection')
        try:original=_read(backup,limit=2*1024**2)
        except FileNotFoundError:original=None
        if original is not None and sha256(original).hexdigest()!=expected_hash:
            raise EndpointHostError('Retained endpoint original differs')
        if current_hash==scope['afterHash']:
            if recorded!=encoded or original is None:
                raise EndpointHostError('Matching replacement has no owned original/intent receipt')
            # The earlier reply may have been lost before its final fsync.
            os.fsync(fd);_sync(path.parent)
            return dict(hash=scope['afterHash'],alreadyMatched=True,preservedInode=preserve_inode)
        if original is None:_write(backup,current)
        _write(intent,encoded) # file+directory durable before first target mutation
        same_path()
        if preserve_inode:
            written=0
            while written<len(desired):
                count=os.pwrite(fd,desired[written:],written)
                if count<=0:raise EndpointHostError('Endpoint write did not finish')
                written+=count
            os.ftruncate(fd,len(desired));os.fsync(fd)
            same_path()
            if _read_target(fd)[1]!=desired:
                raise EndpointHostError('Inode-preserving endpoint write was not verified')
        else:
            temp_fd,temporary=tempfile.mkstemp(prefix='.pg-endpoint-',dir=path.parent)
            with os.fdopen(temp_fd,'wb') as stream:
                os.fchmod(stream.fileno(),stat.S_IMODE(info.st_mode))
                os.fchown(stream.fileno(),info.st_uid,info.st_gid)
                stream.write(desired);stream.flush();os.fsync(stream.fileno())
            same_path();os.replace(temporary,path);temporary=None;_sync(path.parent)
            check=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
            try:
                if _read_target(check)[1]!=desired:raise EndpointHostError('Endpoint replacement not verified')
            finally:os.close(check)
        return dict(hash=scope['afterHash'],alreadyMatched=False,preservedInode=preserve_inode)
    finally:
        if temporary is not None:
            try:os.unlink(temporary)
            except FileNotFoundError:pass
        os.close(fd)


def reload_bound_nginx(path, *, expected, expected_hash, receipt_directory, plan_hash,
                       runner=command, timeout=15):
    """Signal one captured container; return bounded host-side observations.

    A fresh worker PID alone is insufficient: an unrelated worker crash can
    respawn from an old master configuration. The coordinator MUST separately
    authenticate through this listener and verify the actual PG system/timeline
    before accepting its endpoint stage. Physical IDENTIFY_SYSTEM can do so
    while ordinary DB logins remain fenced. This host result has no verified flag.
    A lost signal reply is observed, never automatically signalled again.
    """
    if (not all(isinstance(v,str) and re.fullmatch(r'[a-f0-9]{64}',v) for v in (expected_hash,plan_hash))
            or not 0<timeout<=60):
        raise EndpointHostError('Invalid nginx reload scope')
    path=Path(path);receipts=_directory(receipt_directory,private=True)
    if path.resolve()!=path or sha256(path.read_bytes()).hexdigest()!=expected_hash:
        raise EndpointHostError('Host nginx configuration differs')
    immutable=('id','imageId','createdAt','startedAt','configHash','hostConfigHash','mountsHash','restartPolicy')
    def unchanged():
        captured=capture_container(expected['id'],runner)
        if any(captured[k]!=expected[k] for k in immutable):
            raise EndpointHostError('Captured nginx container changed')
        row=inspect_container(expected['id'],runner)
        if not row['State']['Running'] or row['State']['Paused'] or row['State']['Restarting']:
            raise EndpointHostError('Captured nginx container is not steadily running')
        mounts=[m for m in row['Mounts'] if m.get('Destination')=='/etc/nginx/nginx.conf']
        if len(mounts)!=1 or mounts[0].get('Type')!='bind' or mounts[0].get('Source')!=str(path) or mounts[0].get('RW') is not False:
            raise EndpointHostError('Nginx must retain the assigned read-only file bind')
        mounted=runner('docker','exec',expected['id'],'sha256sum','/etc/nginx/nginx.conf').split()
        if not mounted or mounted[0]!=expected_hash:
            raise EndpointHostError('Mounted nginx inode does not contain the desired configuration')
        return row['State']['Pid']
    def workers(master):
        rows=runner('docker','top',expected['id'],'-eo','pid,ppid,args').splitlines()[1:]
        found=[]
        for line in rows:
            parts=line.split(None,2)
            if len(parts)==3 and parts[0].isdigit() and parts[1].isdigit() and int(parts[1])==master and parts[2].startswith('nginx: worker process'):
                found.append(int(parts[0]))
        return sorted(found)
    master=unchanged()
    scope=dict(version=1,planHash=plan_hash,containerId=expected['id'],path=str(path),
               configHash=expected_hash,masterPid=master)
    intent=receipts/('nginx-reload-'+sha256((expected['id']+str(path)+expected_hash).encode()).hexdigest()+'.json')
    try:record=json.loads(_read(intent,limit=8192))
    except FileNotFoundError:record=None
    if record is None:
        before=workers(master)
        if not before:raise EndpointHostError('Captured nginx has no observable worker')
        runner('docker','exec',expected['id'],'nginx','-t')
        _write(intent,json.dumps(dict(scope=scope,beforeWorkerPids=before),sort_keys=True,separators=(',',':')).encode())
        runner('docker','kill','--signal','HUP',expected['id'])
    else:
        if (set(record)!= {'scope','beforeWorkerPids'} or record.get('scope')!=scope
                or not isinstance(record.get('beforeWorkerPids'),list) or not record['beforeWorkerPids']
                or any(type(pid) is not int or pid<=0 for pid in record['beforeWorkerPids'])):
            raise EndpointHostError('Nginx reload receipt belongs to a different process/plan')
        before=record['beforeWorkerPids']
    deadline=time.monotonic()+timeout
    while True:
        current=unchanged()
        if current!=master:raise EndpointHostError('Nginx master restarted during graceful reload')
        fresh=sorted(set(workers(master))-set(before))
        if fresh:
            return dict(containerId=expected['id'],masterPid=master,configHash=expected_hash,
                        newWorkerPids=fresh,newWorkerObserved=True,routeProofRequired=True)
        if time.monotonic()>=deadline:
            raise EndpointHostError('Nginx reload remains unconfirmed; inspect the same intent')
        time.sleep(.1)


def nginx_upstream_observed(*, expected, master_pid, worker_pids, address, port, runner=command):
    """Observe an established socket owned by the captured fresh nginx worker.

    Call while the coordinator holds its authenticated IDENTIFY_SYSTEM probe
    open. No socket data, unrelated endpoints, request contents or SQL are read.
    This distinguishes a direct new upstream from a working old compatibility
    hop. It is not proof of PG identity without the coordinator's paired probe.
    """
    try:socket.inet_aton(address)
    except (OSError,TypeError):raise EndpointHostError('Expected an IPv4 upstream') from None
    if (type(port) is not int or not 1024<=port<=65535 or type(master_pid) is not int or master_pid<=0
            or not isinstance(worker_pids,list) or not worker_pids
            or any(type(pid) is not int or pid<=0 for pid in worker_pids)):
        raise EndpointHostError('Invalid nginx worker/upstream scope')
    current=capture_container(expected['id'],runner)
    if any(current[k]!=expected[k] for k in ('id','imageId','createdAt','startedAt','configHash','hostConfigHash','mountsHash')):
        raise EndpointHostError('Captured nginx changed before upstream observation')
    row=inspect_container(expected['id'],runner)
    if not row['State']['Running'] or row['State']['Pid']!=master_pid:
        raise EndpointHostError('Captured nginx master changed before upstream observation')
    rows=runner('docker','top',expected['id'],'-eo','pid,ppid,args').splitlines()[1:]
    active=set()
    for line in rows:
        parts=line.split(None,2)
        if (len(parts)==3 and parts[0].isdigit() and parts[1].isdigit()
                and int(parts[1])==master_pid and parts[2].startswith('nginx: worker process')):
            active.add(int(parts[0]))
    if not set(worker_pids).issubset(active):
        raise EndpointHostError('A newly observed nginx worker changed before routing proof')
    matches=0
    for pid in worker_pids:
        inodes=set()
        try:
            for entry in Path('/proc',str(pid),'fd').iterdir():
                try:target=os.readlink(entry)
                except FileNotFoundError:continue
                match=re.fullmatch(r'socket:\[(\d+)\]',target)
                if match:inodes.add(match[1])
            table=Path('/proc',str(pid),'net/tcp').read_text().splitlines()[1:]
        except FileNotFoundError:
            raise EndpointHostError('Nginx worker exited while checking its upstream') from None
        for line in table:
            fields=line.split()
            if fields[3]!='01' or fields[9] not in inodes:continue
            remote_ip,remote_port=fields[2].split(':')
            observed=socket.inet_ntoa(bytes.fromhex(remote_ip)[::-1])
            if observed==address and int(remote_port,16)==port:matches+=1
    return dict(upstreamObserved=matches>0,matchingEstablishedSockets=matches)
