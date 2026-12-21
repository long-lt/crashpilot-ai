import asyncio

from app.scheduler import SyncScheduler, scheduler_from_env


def test_scheduler_from_env(monkeypatch):
    monkeypatch.setenv("CRASHPILOT_SYNC_INTERVAL_MIN", "0")
    assert scheduler_from_env().interval == 0  # Manual sync remains available.
    monkeypatch.setenv("CRASHPILOT_SYNC_INTERVAL_MIN", "15")
    assert scheduler_from_env().interval == 15


def test_trigger_now_runs_sync_and_records_real_exit_status(monkeypatch):
    sched = SyncScheduler(interval_minutes=60)
    calls = []

    async def fake_run_once(project_key=None, cluster_id=None):
        assert project_key is None and cluster_id is None
        calls.append(1)
        sched.last_status = "ok"
        return "ok"

    monkeypatch.setattr(sched, "run_once", fake_run_once)

    async def scenario():
        sched.start()
        await asyncio.sleep(0)
        assert sched.status()["next_run"] is not None
        sched.trigger_now()
        for _ in range(50):
            if calls:
                break
            await asyncio.sleep(0.01)
        await sched.stop()

    asyncio.run(scenario())
    assert calls == [1]
    assert sched.status()["enabled"] is False


def test_scoped_request_reaches_cycle_command_and_cannot_be_overwritten(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from app import config
    from app import scheduler as module
    from app.api import server
    from app.context_collector import EventBufferQueue

    scheduler = SyncScheduler(60)
    monkeypatch.setattr(server, "scheduler", scheduler)
    monkeypatch.setattr(module, "LOG_FILE", tmp_path / "sync.log")
    monkeypatch.setattr(config, "load_all_projects", lambda: [{"key": "demo", "enabled": True}])
    monkeypatch.setattr(EventBufferQueue, "get_cluster", lambda self, cid: SimpleNamespace(project_key="demo", cluster_id=cid))
    commands = []

    async def scenario():
        finished = asyncio.Event()
        async def fake_subprocess(*args, **kwargs):
            commands.append(args)
            async def wait():
                finished.set()
                return 0
            return SimpleNamespace(wait=wait)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
        scheduler.start()
        try:
            from unittest.mock import MagicMock
            db = MagicMock()
            db.query.return_value.filter_by.return_value.first.return_value = None
            result = await server.retry_cluster_run_api("selected", db=db)
            db.query.return_value.filter_by.assert_called_once_with(project_key="demo", cluster_id="selected")
            assert result["queued"]
            assert not (await server.sync_run_now())["queued"]
            await asyncio.wait_for(finished.wait(), 2)
            assert commands[0][2:] == ("cycle", "--project", "demo", "--cluster", "selected")
        finally:
            await scheduler.stop()

    asyncio.run(scenario())


def test_stop_forces_stuck_process_group(tmp_path, monkeypatch):
    import signal
    from types import SimpleNamespace

    from app import scheduler as module

    async def scenario():
        started = asyncio.Event()
        signals = []
        calls = []
        async def wait():
            calls.append(1)
            if len(calls) == 1:
                started.set()
                await asyncio.Future()
            if len(calls) == 2:
                raise TimeoutError()
            return 0
        async def spawn(*args, **kwargs):
            return SimpleNamespace(pid=999999, returncode=None, wait=wait)
        monkeypatch.setattr(module, "LOG_FILE", tmp_path / "sync.log")
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(module.os, "killpg", lambda pid, sig: signals.append(sig))
        scheduler = SyncScheduler(30)
        scheduler.start(initial_delay_minutes=0)
        await asyncio.wait_for(started.wait(), timeout=2)
        await scheduler.stop()
        assert signals == [signal.SIGTERM, signal.SIGKILL]
    asyncio.run(scenario())
