"""Independent nodes must not share a network-I/O critical section."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
import pytest
from platform_backend.infrastructure.vps import endpoints


@pytest.fixture
def relays(monkeypatch):
    made = []
    class Relay:
        def __init__(self, client, target):
            self.client, self.target, self.closed = client, target, False
            self.server = SimpleNamespace(server_address=('127.0.0.1', 49001))
            made.append(self)
        def active(self): return not self.closed
        def close(self):
            self.closed = True
            self.client.close()
    monkeypatch.setattr(endpoints, 'Tunnel', Relay)
    return made


@pytest.mark.parametrize('phase', ['lookup', 'connect', 'configured', 'routes', 'verify'])
def test_slow_node_does_not_block_another_node(phase, relays):
    entered, release, other = Event(), Event(), Event()
    def block():
        entered.set()
        assert release.wait(5)
    def lookup(url):
        if phase == 'lookup' and 'slow' in url: block()
        return {'url': url}, '/state'
    def connector(credentials, state):
        if phase == 'connect' and 'slow' in credentials['url']: block()
        return SimpleNamespace(close=lambda: None), 'pin'
    class Control:
        def configured(self, url):
            if phase == 'configured' and 'slow' in url: block()
            return phase in ('configured', 'routes', 'verify')
        def routes(self, url):
            if phase == 'routes' and 'slow' in url: block()
            return [SimpleNamespace(fingerprint=url, credentials={'url': url}, state_dir='/state',
                target=('agent', 80), valid_until=0, mode='icmp-control',
                verify=lambda _: block() if phase == 'verify' and 'slow' in url else None)]
    resolver = endpoints.AgentEndpointResolver(lookup, enabled=True, connector=connector, control_lookup=Control())
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(resolver.resolve, 'http://slow:80')
        try:
            assert entered.wait(2)
            def resolve_other():
                result = resolver.resolve('http://other:80')
                other.set()
                return result
            fast = pool.submit(resolve_other)
            assert other.wait(1), 'Unrelated endpoint blocked behind slow endpoint'
        finally:
            release.set()
        slow.result(2)
        fast.result(2)
    resolver.close()
    assert all(t.closed for t in relays)


def test_same_node_serializes_but_rechecks_control_authority(relays):
    entered, release = Event(), Event()
    calls = []
    class Control:
        def configured(self, url): calls.append('configured'); return True
        def routes(self, url):
            calls.append('routes')
            return [SimpleNamespace(fingerprint='current', credentials={}, state_dir='/state',
                target=('agent', 80), valid_until=0, mode='icmp-control', verify=lambda _: calls.append('verify'))]
    def connector(*args):
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(close=lambda: None), 'pin'
    resolver = endpoints.AgentEndpointResolver(None, connector=connector, control_lookup=Control())
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(resolver.resolve, 'http://same')
        try:
            assert entered.wait(2)
            second = pool.submit(resolver.resolve, 'http://same')
        finally: release.set()
        first.result(2); second.result(2)
    assert len(relays) == 1
    assert calls.count('configured') == calls.count('routes') == calls.count('verify') == 2
    resolver.close()


def test_close_marks_closed_before_waiting_for_blocked_connect(relays):
    entered, release = Event(), Event()
    client = SimpleNamespace(closed=False)
    client.close = lambda: setattr(client, 'closed', True)
    def connector(*args):
        entered.set()
        assert release.wait(5)
        return client, 'pin'
    resolver = endpoints.AgentEndpointResolver(lambda _: ({}, '/state'), enabled=True, connector=connector)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(resolver.resolve, 'http://slow')
        try:
            assert entered.wait(2)
            closing = pool.submit(resolver.close)
            # Acquiring the metadata lock is bounded: close cannot retain it
            # while waiting for the endpoint's network operation.
            import time
            deadline = time.monotonic() + 1
            while not resolver._closed and time.monotonic() < deadline: time.sleep(.005)
            assert resolver._closed
            with pytest.raises(RuntimeError, match='closed'):
                resolver.resolve('http://other')
        finally: release.set()
        with pytest.raises(RuntimeError, match='closed'): pending.result(2)
        closing.result(2)
    assert client.closed
    assert not resolver._tunnels


def test_invalidating_slow_node_does_not_block_another_node(relays):
    entered, release, other = Event(), Event(), Event()
    resolver = endpoints.AgentEndpointResolver(lambda _: ({}, '/state'), enabled=True,
        connector=lambda *args: (SimpleNamespace(close=lambda: None), 'pin'))
    resolver.resolve('http://slow')
    slow = relays[0]
    original_close = slow.close
    def blocked_close():
        entered.set()
        assert release.wait(5)
        original_close()
    slow.close = blocked_close
    with ThreadPoolExecutor(max_workers=2) as pool:
        deleting = pool.submit(resolver.invalidate, 'http://slow')
        try:
            assert entered.wait(2)
            def resolve_other():
                resolver.resolve('http://other')
                other.set()
            fast = pool.submit(resolve_other)
            assert other.wait(1), 'Invalidation held the global lock during tunnel close'
        finally: release.set()
        deleting.result(2); fast.result(2)
    assert slow.closed and not relays[1].closed
    resolver.close()
    assert all(t.closed for t in relays)


def test_tunnel_construction_failure_closes_connected_client(monkeypatch):
    client = SimpleNamespace(closed=False)
    client.close = lambda: setattr(client, 'closed', True)
    def fail(*args): raise RuntimeError('tunnel failed')
    monkeypatch.setattr(endpoints, 'Tunnel', fail)
    resolver = endpoints.AgentEndpointResolver(lambda _: ({}, '/state'), enabled=True,
        connector=lambda *args: (client, 'pin'))
    with pytest.raises(RuntimeError, match='tunnel failed'):
        resolver.resolve('http://node')
    assert client.closed
    assert not resolver._tunnels
    resolver.close()
