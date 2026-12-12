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


def test_concurrent_updates_are_not_lost(tmp_path):
    ids = [f"t{i}" for i in range(4)]
    store = StateStore(tmp_path / "s.json")
    store.sync(ids)
    errors = []

    def bump(task_id):
        try:
            for n in range(1, 51):
                store.update(task_id, attempts=n)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=bump, args=(i,)) for i in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    reloaded = StateStore(tmp_path / "s.json")
    assert [reloaded.get(i).attempts for i in ids] == [50, 50, 50, 50]


def test_corrupt_state_file_is_reported(tmp_path):
    from ccorch.state import StateError

    path = tmp_path / "s.json"
    path.write_text("{not json")
    try:
        StateStore(path)
    except StateError as exc:
        assert "corrupt" in str(exc)
    else:
        raise AssertionError("expected StateError")


def test_finished_statuses():
    assert TaskStatus.SUCCEEDED.finished and TaskStatus.SKIPPED.finished
    assert not TaskStatus.PENDING.finished and not TaskStatus.RUNNING.finished


def test_get_returns_a_snapshot(tmp_path):
    store = StateStore(tmp_path / "s.json")
    before = store.get("a")
    store.update("a", attempts=3)
    assert before.attempts == 0
    assert store.get("a").attempts == 3
