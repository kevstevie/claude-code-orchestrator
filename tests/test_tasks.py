import json

import pytest

from ccorch.tasks import Plan, PlanError, Task, load_plan, save_plan


def make_plan(*specs):
    return Plan.from_dict(
        {
            "goal": "g",
            "tasks": [
                {"id": i, "title": i, "prompt": f"do {i}", "depends_on": list(deps)} for i, deps in specs
            ],
        }
    )


def test_topological_order_respects_dependencies_and_declaration_order():
    plan = make_plan(("api", ["models"]), ("models", []), ("docs", []), ("cli", ["api", "models"]))
    order = [t.id for t in plan.topological_order()]
    assert order == ["models", "docs", "api", "cli"]


def test_ready_tasks():
    plan = make_plan(("a", []), ("b", ["a"]), ("c", ["a", "b"]), ("d", []))
    assert [t.id for t in plan.ready_tasks(done=[], excluded=[])] == ["a", "d"]
    assert [t.id for t in plan.ready_tasks(done=["a"], excluded=["d"])] == ["b"]
    assert [t.id for t in plan.ready_tasks(done=["a", "b", "d"], excluded=[])] == ["c"]


def test_dependents_are_transitive():
    plan = make_plan(("a", []), ("b", ["a"]), ("c", ["b"]), ("d", []))
    assert sorted(plan.dependents("a")) == ["b", "c"]
    assert plan.dependents("d") == []


@pytest.mark.parametrize(
    "specs, message",
    [
        ((("a", ["b"]), ("b", ["a"])), "cycle"),
        ((("a", ["a"]),), "itself"),
        ((("a", ["zzz"]),), "unknown task"),
        ((("a", []), ("a", [])), "duplicate"),
        ((("Bad_ID", []),), "invalid task id"),
        ((("abc\n", []),), "invalid task id"),
        ((("a", []), ("b", ["a", "a"])), "more than once"),
    ],
)
def test_invalid_plans(specs, message):
    with pytest.raises(PlanError, match=message):
        make_plan(*specs)


@pytest.mark.parametrize(
    "data, message",
    [
        ({"goal": "g", "tasks": []}, "non-empty 'tasks'"),
        ({"gaol": "g", "tasks": [{"id": "a", "title": "t", "prompt": "p"}]}, "unknown plan field"),
        ({"goal": "g", "tasks": [{"id": "a", "title": "", "prompt": "p"}]}, "'title'"),
        ({"goal": "g", "tasks": [{"id": "a", "title": "t", "prompt": "p", "deps": []}]}, "unknown field"),
        ({"goal": "g", "tasks": [{"id": "a", "title": "t", "prompt": "p", "depends_on": "b"}]}, "list of strings"),
    ],
)
def test_invalid_plan_data(data, message):
    with pytest.raises(PlanError, match=message):
        Plan.from_dict(data)


def test_load_toml_and_json_round_trip(tmp_path):
    toml = tmp_path / "plan.toml"
    toml.write_text(
        'goal = "build"\n\n[[tasks]]\nid = "a"\ntitle = "A"\nprompt = "do a"\n'
        'acceptance = ["tests pass"]\n\n[[tasks]]\nid = "b"\ntitle = "B"\nprompt = "do b"\ndepends_on = ["a"]\n'
    )
    plan = load_plan(toml)
    assert plan.get("b").depends_on == ("a",)
    assert plan.get("a").acceptance == ("tests pass",)

    out = tmp_path / "plan.json"
    save_plan(plan, out)
    assert json.loads(out.read_text())["tasks"][1]["depends_on"] == ["a"]
    assert load_plan(out) == plan


def test_load_errors(tmp_path):
    with pytest.raises(PlanError, match="not found"):
        load_plan(tmp_path / "missing.toml")
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    with pytest.raises(PlanError, match="could not parse"):
        load_plan(bad)
    with pytest.raises(PlanError, match="could not read"):
        load_plan(tmp_path)
    binary = tmp_path / "bin.toml"
    binary.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(PlanError, match="could not read"):
        load_plan(binary)
    with pytest.raises(PlanError, match="JSON"):
        save_plan(make_plan(("a", [])), tmp_path / "plan.toml")


def test_task_is_hashable_and_immutable():
    task = Task(id="a", title="A", prompt="p")
    assert {task}
    with pytest.raises(AttributeError):
        task.id = "b"
