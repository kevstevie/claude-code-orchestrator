import json
import threading

from ccorch.state import StateStore, TaskStatus


def test_persists_and_reloads(tmp_path):
    path = tmp_path / ".ccorch" / "state.json"
    store = StateStore(path)
    store.sync(["a", "b"])
    store.update("a", status=TaskStatus.SUCCEEDED, cost_usd=1.5, pr_number=7)
    reloaded = StateStore(path)
    assert reloaded.get("a").status is TaskStatus.SUCCEEDED
    assert reloaded.get("a").pr_number == 7
    assert reloaded.get("b").status is TaskStatus.PENDING
    assert json.loads(path.read_text())["tasks"][0]["status"] == "succeeded"
    assert reloaded.get("a").updated_at


def test_sync_keeps_existing_records(tmp_path):
    store = StateStore(tmp_path / "s.json")
    store.sync(["a"])
    store.update("a", status=TaskStatus.FAILED)
    store.sync(["a", "c"])
    assert store.get("a").status is TaskStatus.FAILED
    assert store.get("c").status is TaskStatus.PENDING


def test_unknown_fields_are_rejected_and_ignored_on_load(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"tasks": [{"id": "a", "status": "running", "future_field": 1}]}))
    store = StateStore(path)
    assert store.get("a").status is TaskStatus.RUNNING
    try:
        store.update("a", nope=1)
    except AttributeError as exc:
        assert "nope" in str(exc)
    else:
        raise AssertionError("expected AttributeError")


def test_concurrent_updates(tmp_path):
    store = StateStore(tmp_path / "s.json")
    store.sync(["a"])

    def bump():
        for _ in range(50):
            store.update("a", cost_usd=store.get("a").cost_usd)

    threads = [threading.Thread(target=bump) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert StateStore(tmp_path / "s.json").get("a").id == "a"


def test_finished_statuses():
    assert TaskStatus.SUCCEEDED.finished and TaskStatus.SKIPPED.finished
    assert not TaskStatus.PENDING.finished and not TaskStatus.RUNNING.finished
