"""Durable promotion barrier for an explicitly authorized offline switchover.

This component neither quiesces nor fences hosts. Its caller must finish and
verify fencing and WAL replay before request(). A lost promotion response never
permits automatic restoration of the old writer. Journal scope contains no
credentials, and this module performs no network or PostgreSQL calls itself.
"""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile


class PromotionError(RuntimeError):
    pass


class PromotionBarrier:
    def __init__(self, path, *, plan_hash, system_identifier, source_timeline):
        self.path=Path(path).absolute()
        if (not isinstance(plan_hash,str) or not re.fullmatch(r'[0-9a-f]{64}',plan_hash)
                or not isinstance(system_identifier,str) or not re.fullmatch(r'[1-9][0-9]{0,19}',system_identifier)
                or int(system_identifier)>=2**64 or type(source_timeline) is not int
                or not 0<source_timeline<2**32):
            raise PromotionError('Invalid promotion scope')
        self.scope=dict(version=1,planHash=plan_hash,systemIdentifier=system_identifier,sourceTimeline=source_timeline)

    @contextmanager
    def _locked(self):
        # Parent belongs to the surrounding private switchover journal; never
        # create it or silently follow a relocated/symlinked operator directory.
        parent=self.path.parent
        if parent.resolve()!=parent.absolute() or not parent.is_dir():
            raise PromotionError('A real private journal directory is required')
        info=parent.stat()
        if info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)&0o077:
            raise PromotionError('Journal directory must be owned and private')
        flags=os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW
        fd=os.open(str(self.path)+'.lock',flags,0o600)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)&0o077:
                raise PromotionError('Invalid journal lock')
            fcntl.flock(fd,fcntl.LOCK_EX)
            yield
        finally:os.close(fd)

    def _read(self):
        try:fd=os.open(self.path,os.O_RDONLY|os.O_NOFOLLOW)
        except FileNotFoundError:return None
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)&0o077:
                raise PromotionError('Invalid promotion journal permissions')
            with os.fdopen(fd,'r') as stream:
                fd=None;raw=stream.read(8193)
            if len(raw)>8192:raise PromotionError('Promotion journal is oversized')
            value=json.loads(raw)
            phase=value.get('phase');expected=set(self.scope)|{'phase'}
            if phase=='promoted':expected|={'promotedTimeline'}
            if (set(value)!=expected or any(type(value.get(k)) is not type(v) or value.get(k)!=v for k,v in self.scope.items())
                    or phase not in ('requested','promoted','source-restore-requested')
                    or phase=='promoted' and (type(value['promotedTimeline']) is not int
                        or not self.scope['sourceTimeline']<value['promotedTimeline']<2**32)):
                raise PromotionError('Promotion journal scope or state differs')
            return value
        except (ValueError,TypeError,AttributeError):
            raise PromotionError('Invalid promotion journal') from None
        finally:
            if fd is not None:os.close(fd)

    def _write(self, value):
        fd,name=tempfile.mkstemp(prefix='.'+self.path.name+'-',dir=self.path.parent)
        try:
            with os.fdopen(fd,'w') as stream:
                json.dump(value,stream,sort_keys=True,separators=(',',':'))
                stream.flush();os.fsync(stream.fileno())
            os.replace(name,self.path)
            directory=os.open(self.path.parent,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(directory)
            finally:os.close(directory)
        finally:
            try:os.unlink(name)
            except FileNotFoundError:pass

    def request(self, promote):
        """Record intent durably, then call promote once. Never replay on reopen."""
        with self._locked():
            if self._read() is not None:raise PromotionError('Inspect existing promotion; automatic replay is forbidden')
            self._write({**self.scope,'phase':'requested'})
            return promote()

    def confirm(self, *, system_identifier, in_recovery, timeline):
        """Commit an observed promotion without resending the promotion RPC.

        The surrounding coordinator must obtain this observation freshly from
        the assigned target over its authenticated channel, never from a cache.
        """
        with self._locked():
            old=self._read()
            if old is None or old['phase']=='source-restore-requested':raise PromotionError('No durable promotion request')
            if (system_identifier!=self.scope['systemIdentifier'] or in_recovery is not False
                    or type(timeline) is not int or not self.scope['sourceTimeline']<timeline<2**32):
                raise PromotionError('Target has not proved the expected promotion')
            if old['phase']=='promoted' and old['promotedTimeline']!=timeline:
                raise PromotionError('Confirmed timeline changed')
            if old['phase']!='promoted':self._write({**self.scope,'phase':'promoted','promotedTimeline':timeline})

    def state(self):
        """Read status only; it is never permission to start an old writer."""
        with self._locked():return self._read()

    def restore_source(self, restore):
        """Reserve a pre-promotion abort durably, then restore once under lock.

        The caller must independently verify its source fencing/restore inputs.
        An abort reservation permanently rejects later promotion for this plan,
        including after a lost restore response or coordinator process restart.
        """
        with self._locked():
            if self._read() is not None:raise PromotionError('A recorded promotion or restore cannot be replayed')
            self._write({**self.scope,'phase':'source-restore-requested'})
            return restore()
