"""Durable ordered PostgreSQL cutover journal, including promotion/abort barrier.

Not a host driver or authorization mechanism. The authorized caller supplies
actual host actions and fresh domain observers; this component enforces order,
stable operation keys and lost-response handling. No API/VPS call is made here.
Only observation hashes are stored, never credentials or request contents.
"""

from hashlib import sha256
import json
from pathlib import Path
import re

from .postgres_promotion import PromotionBarrier
from .postgres_runtime import _read, _write


STEPS = ('writers-quiesced', 'source-fenced', 'source-stopped', 'wal-replayed',
         'target-promoted', 'volume-adopted', 'managed-primary-running', 'catalog-adopted',
         'endpoints-reconciled', 'target-logins-open', 'writers-resumed', 'accepted')
PROMOTION = STEPS.index('target-promoted')
# Only explicit recovery is offered. Drivers must use the SAME key with their
# existing CAS/inode/native-task/catalog-receipt idempotency, never a new RPC ID.
RECOVERABLE = set(STEPS) - {'target-promoted', 'wal-replayed', 'accepted'}


class CutoverError(RuntimeError):
    pass


class CutoverJournal:
    def __init__(self, path, *, plan_hash, system_identifier, source_timeline):
        self.path = Path(path).absolute()
        self.guard = PromotionBarrier(self.path, plan_hash=plan_hash,
                                       system_identifier=system_identifier, source_timeline=source_timeline)
        self.scope = self.guard.scope
        self.promotion = PromotionBarrier(self.path.parent / (self.path.name + '.promotion'),
            plan_hash=plan_hash, system_identifier=system_identifier, source_timeline=source_timeline)

    def _read(self):
        try:
            raw = _read(self.path, limit=32768)
        except FileNotFoundError:
            return {**self.scope, 'completed': [], 'pending': None, 'attempts': {},
                    'aborting': False, 'aborted': False, 'abortProofHash': None}
        try:
            state = json.loads(raw)
            if (set(state) != set(self.scope) | {'completed', 'pending', 'attempts', 'aborting', 'aborted', 'abortProofHash'}
                    or any(type(state[k]) is not type(v) or state[k] != v for k, v in self.scope.items())
                    or type(state['aborting']) is not bool or type(state['aborted']) is not bool
                    or state['aborted'] and not state['aborting']):
                raise ValueError()
            done = state['completed']
            if not isinstance(done, list) or len(done) > len(STEPS):
                raise ValueError()
            for index, item in enumerate(done):
                if (set(item) != {'step', 'proofHash'} or item['step'] != STEPS[index]
                        or not isinstance(item['proofHash'], str) or not re.fullmatch(r'[a-f0-9]{64}', item['proofHash'])):
                    raise ValueError()
            pending = state['pending']
            if pending is not None and (len(done) == len(STEPS) or pending != STEPS[len(done)]):
                raise ValueError()
            if state['aborting'] and (len(done) > PROMOTION or pending == 'target-promoted'):
                raise ValueError()
            if not isinstance(state['attempts'], dict) or any(
                    k not in STEPS or type(v) is not int or not 1 <= v <= 100 for k, v in state['attempts'].items()):
                raise ValueError()
            expected_attempts = {item['step'] for item in done} | ({pending} if pending is not None else set())
            if set(state['attempts']) != expected_attempts:
                raise ValueError()
            if state['aborted']:
                if not isinstance(state['abortProofHash'], str) or not re.fullmatch(r'[a-f0-9]{64}', state['abortProofHash']):
                    raise ValueError()
            elif state['abortProofHash'] is not None:
                raise ValueError()
            return state
        except (ValueError, KeyError, TypeError, AttributeError):
            raise CutoverError('Cutover journal is corrupt or belongs to another plan') from None

    def _write(self, state):
        _write(self.path, json.dumps(state, sort_keys=True, separators=(',', ':'), allow_nan=False).encode())

    def _key(self, step):
        return sha256((self.scope['planHash'] + ':' + step).encode()).hexdigest()

    def state(self):
        """Observational status only; not permission to start any database."""
        with self.guard._locked():
            return self._read()

    def _finish(self, state, observe):
        step = state['pending']
        proof = observe()
        if not isinstance(proof, dict) or proof.get('verified') is not True:
            raise CutoverError('Fresh domain observation did not verify the pending step')
        raw = json.dumps(proof, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(raw) > 65536:
            raise CutoverError('Cutover observation exceeds expected size')
        if step == 'target-promoted':
            self.promotion.confirm(system_identifier=proof.get('systemIdentifier'),
                                   in_recovery=proof.get('inRecovery'), timeline=proof.get('timeline'))
        state['completed'].append({'step': step, 'proofHash': sha256(raw).hexdigest()})
        state['pending'] = None
        self._write(state)

    def advance(self, step, action, observe):
        with self.guard._locked():
            state = self._read()
            if (state['aborting'] or state['pending'] is not None or len(state['completed']) == len(STEPS)
                    or step != STEPS[len(state['completed'])]):
                raise CutoverError('Inspect pending work or follow the next cutover step')
            state['pending'] = step
            state['attempts'][step] = 1
            self._write(state)  # Must precede every external action.
            key = self._key(step)
            if step == 'target-promoted':
                self.promotion.request(lambda: action(key))
            else:
                action(key)
            self._finish(state, observe)

    def reconcile(self, observe):
        """Observe an unknown outcome without resending the external action."""
        with self.guard._locked():
            state = self._read()
            if state['aborting'] or state['pending'] is None:
                raise CutoverError('No forward step can be reconciled')
            self._finish(state, observe)

    def recover(self, action, observe):
        """Explicit, bounded recovery using a driver's existing idempotency key.

        Not an automatic retry loop. Promotion is NEVER resent here. The driver
        must implement the documented stage-specific idempotency before calling.
        """
        with self.guard._locked():
            state = self._read()
            step = state['pending']
            if state['aborting'] or step not in RECOVERABLE or state['attempts'].get(step, 0) >= 100:
                raise CutoverError('This pending step requires observation or manual reconciliation')
            state['attempts'][step] += 1
            self._write(state)
            action(self._key(step))
            self._finish(state, observe)

    def abort(self, restore, observe):
        with self.guard._locked():
            state = self._read()
            if state['aborting'] or len(state['completed']) > PROMOTION or state['pending'] == 'target-promoted':
                # Conservative at the promotion boundary, even if a crash
                # occurred between outer intent and the inner promotion journal.
                raise CutoverError('Automatic old-writer restoration is forbidden at this boundary')
            state['aborting'] = True
            self._write(state)
            self.promotion.restore_source(lambda: restore(self._key('abort')))
            self._abort_finish(state, observe)

    def _abort_finish(self, state, observe):
        proof = observe()
        if not isinstance(proof, dict) or proof.get('verified') is not True:
            raise CutoverError('Source restoration has not been freshly verified')
        raw = json.dumps(proof, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(raw) > 65536:
            raise CutoverError('Restoration observation exceeds expected size')
        state['abortProofHash'] = sha256(raw).hexdigest()
        state['aborted'] = True
        self._write(state)

    def reconcile_abort(self, observe):
        """Observe a lost restoration reply, never resend restoration."""
        with self.guard._locked():
            state = self._read()
            if not state['aborting'] or state['aborted']:
                raise CutoverError('No unknown source restoration')
            barrier = self.promotion.state()
            if barrier is None or barrier['phase'] != 'source-restore-requested':
                raise CutoverError('No durable source-restoration reservation')
            self._abort_finish(state, observe)
