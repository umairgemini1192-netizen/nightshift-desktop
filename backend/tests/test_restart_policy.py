import json
import threading

import pytest

from nightshift.bridge import BridgeAPI
from nightshift.events import EventBus
from nightshift.modules.registry import ModuleRegistry
from nightshift.store import Store


def setup_bridge(tmp_path, engine):
    store = Store(tmp_path / "restart.db")
    store.migrate()
    store.create_project("p", "Project", "owner/repo", str(tmp_path))
    store.create_plan("plan", "p", "Plan")
    store.upsert_phase("phase", "plan", "Phase", "feat/phase")
    return store, BridgeAPI(store, EventBus(), ModuleRegistry(), engine)


def test_crash_mid_stage_restarts_and_app_restart_recovers(tmp_path):
    calls = []

    class Engine:
        is_running = False

        async def execute_plan(self, project, phases, *, plan_id, reset_breaker=False):
            calls.append((project.id, phases[0].id))
            if len(calls) == 1:
                raise RuntimeError("fake mid-stage crash")

    store, bridge = setup_bridge(tmp_path, Engine())
    assert bridge.call("engine.start", {"projectId": "p"})["ok"]
    bridge._run_thread.join(5)
    assert calls == [("p", "phase"), ("p", "phase")]
    assert json.loads(store.get_setting("restart.count"))["count"] == 1
    store.set_setting("restart.active", json.dumps({"projectId": "p", "planId": "plan"}))
    bridge.recover_interrupted_run()
    bridge._run_thread.join(5)
    assert len(calls) == 3
    assert store.get_setting("restart.active") == ""
    store.close()


@pytest.mark.parametrize("reason", ["daily_ci_guard", "quota_cooldown", "internet_down"])
def test_pause_waits_without_spending_restart(tmp_path, reason, monkeypatch):
    store, bridge = setup_bridge(tmp_path, object())
    blocked = [{"block_reason": reason}]
    monkeypatch.setattr(store, "list_tasks", lambda **kwargs: blocked)
    waiting = threading.Event()
    release = threading.Event()

    def wait(_seconds):
        waiting.set()
        release.wait(5)
        blocked.clear()
        return False

    monkeypatch.setattr(bridge._shutdown, "wait", wait)
    worker = threading.Thread(target=bridge._wait_for_restart, args=("p",))
    worker.start()
    assert waiting.wait(5)
    assert store.get_setting("restart.count") is None
    release.set()
    worker.join(5)
    assert store.get_setting("restart.count") is None
    store.close()


def test_daily_cap_waits_without_increment(tmp_path, monkeypatch):
    from datetime import datetime

    store, bridge = setup_bridge(tmp_path, object())
    store.set_setting("restart.count", json.dumps({"date": datetime.now().date().isoformat(), "count": 3}))
    monkeypatch.setattr(bridge._shutdown, "wait", lambda seconds: bridge._shutdown.set())
    assert not bridge._wait_for_restart("p")
    assert json.loads(store.get_setting("restart.count"))["count"] == 3
    store.close()

def test_breaker_reset_only_on_owner_start_not_crash_recovery(tmp_path):
    resets = []

    class Engine:
        is_running = False

        async def execute_plan(self, project, phases, *, plan_id, reset_breaker=False):
            resets.append(reset_breaker)
            if len(resets) == 1:
                raise RuntimeError("fake crash")

    store, bridge = setup_bridge(tmp_path, Engine())
    assert bridge.call("engine.start", {"projectId": "p"})["ok"]
    bridge._run_thread.join(5)
    assert resets == [True, False]
    store.close()

