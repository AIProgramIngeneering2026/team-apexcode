"""Проверка composition root и lifespan приложения."""

from fastapi.testclient import TestClient


def test_main_create_uses_environment_database_and_worker_settings(tmp_path, monkeypatch):
    from notify.storage.migrate import upgrade

    url = f"sqlite:///{(tmp_path / 'main.db').as_posix()}"
    upgrade(url)
    monkeypatch.setenv("NOTIFY_DATABASE_URL", url)
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "0.25")
    monkeypatch.setenv("WORKER_CONCURRENCY", "2")

    import notify.worker

    captured = {}

    class WorkerSpy:
        def __init__(self, repo, dispatcher, *, poll_interval, concurrency):
            captured["poll_interval"] = poll_interval
            captured["concurrency"] = concurrency

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(notify.worker, "Worker", WorkerSpy)
    from notify.main import create

    with TestClient(create()) as client:
        assert captured == {"poll_interval": 0.25, "concurrency": 2}
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 200
        channels = client.get("/channels").json()["channels"]
        assert {item["name"] for item in channels} == {"log", "webhook"}


def test_application_lifespan_starts_and_stops_background_service(sql_repo, registry):
    from notify.api.app import create_app

    class LifecycleSpy:
        starts = 0
        stops = 0

        def start(self):
            self.starts += 1

        def stop(self):
            self.stops += 1

    spy = LifecycleSpy()
    with TestClient(create_app(sql_repo, registry, background=spy)):
        assert spy.starts == 1
        assert spy.stops == 0
    assert spy.stops == 1
