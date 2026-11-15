"""The worker entry point handles shutdown and releases provider/DB resources."""

from platform_projects_worker import main as entry


def test_main_stops_cleanly(monkeypatch):
    handlers = {}
    closed = []

    class Engine:
        def dispose(self):
            closed.append("database")

    class Store:
        def __init__(self, **kwargs):
            self.engine = Engine()

    class Provider:
        def __init__(self, settings):
            pass

        def close(self):
            closed.append("provider")

    class Worker:
        def __init__(self, *args, **kwargs):
            pass

        def tick(self):
            handlers[entry.signal.SIGTERM](None, None)
            return True

    monkeypatch.setattr(entry, "Store", Store)
    monkeypatch.setattr(entry, "start_worker_tracing", lambda *_: None)
    monkeypatch.setattr(entry, "GitHubProvider", Provider)
    monkeypatch.setattr(entry, "ProjectSynchronizer", Worker)
    monkeypatch.setattr(
        entry.signal,
        "signal",
        lambda signum, handler: handlers.update({signum: handler}),
    )
    entry.main()
    assert closed == ["provider", "database"]
