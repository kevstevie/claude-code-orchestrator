from pathlib import Path

from ccorch.agent import ClaudeAgent, fix_prompt, parse_json_output, task_prompt
from ccorch.config import AgentConfig
from ccorch.tasks import Task

from fakes import FakeRunner, claude_json


def test_build_args_defaults():
    agent = ClaudeAgent(AgentConfig(), FakeRunner())
    args = agent.build_args()
    assert args[:4] == ["claude", "-p", "--output-format", "json"]
    assert args[args.index("--permission-mode") + 1] == "acceptEdits"
    assert args[args.index("--allowedTools") + 1] == "Read,Edit,Write,Glob,Grep,Bash"
    assert "--model" not in args and "--resume" not in args


def test_build_args_options():
    cfg = AgentConfig(command=["npx", "claude"], model="sonnet", max_budget_usd=2.5, extra_args=["--verbose"])
    args = ClaudeAgent(cfg, FakeRunner()).build_args(
        resume="abc", allowed_tools=["Read"], permission_mode="plan", append_system_prompt="sys"
    )
    assert args[:2] == ["npx", "claude"]
    assert args[args.index("--model") + 1] == "sonnet"
    assert args[args.index("--max-budget-usd") + 1] == "2.5"
    assert args[args.index("--resume") + 1] == "abc"
    assert args[args.index("--allowedTools") + 1] == "Read"
    assert args[args.index("--permission-mode") + 1] == "plan"
    assert args[args.index("--append-system-prompt") + 1] == "sys"
    assert args[-1] == "--verbose"


def test_empty_tool_list_omits_flag():
    args = ClaudeAgent(AgentConfig(), FakeRunner()).build_args(allowed_tools=[])
    assert "--allowedTools" not in args


def test_run_parses_success(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (0, claude_json(result="all good", cost=0.25, turns=7)))
    result = ClaudeAgent(AgentConfig(timeout_seconds=99), runner).run("-starts with a dash", cwd=tmp_path)
    assert result.ok and result.text == "all good"
    # the prompt goes over stdin, never into argv
    assert runner.calls[0]["input"] == "-starts with a dash"
    assert "-starts with a dash" not in runner.calls[0]["args"]
    assert result.session_id == "sess-1"
    assert result.cost_usd == 0.25 and result.num_turns == 7
    assert runner.calls[0]["cwd"] == tmp_path
    assert runner.calls[0]["timeout"] == 99


def test_run_reports_agent_errors(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (1, claude_json(result="Authentication error", is_error=True)))
    result = ClaudeAgent(AgentConfig(), runner).run("p", cwd=tmp_path)
    assert not result.ok
    assert result.error == "Authentication error"


def test_error_result_without_text_keeps_its_reason(tmp_path):
    payload = '{"type": "result", "subtype": "error_max_budget_usd", "is_error": true, "errors": ["budget hit"]}'
    runner = FakeRunner(lambda args, cwd, input: (1, payload))
    result = ClaudeAgent(AgentConfig(), runner).run("p", cwd=tmp_path)
    assert not result.ok
    assert result.error == "error_max_budget_usd: budget hit"


def test_exit_code_and_is_error_disagree(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (2, claude_json(result="partial", is_error=False)))
    assert not ClaudeAgent(AgentConfig(), runner).run("p", cwd=tmp_path).ok
    runner = FakeRunner(lambda args, cwd, input: (0, claude_json(result="", is_error=True), "boom"))
    result = ClaudeAgent(AgentConfig(), runner).run("p", cwd=tmp_path)
    assert not result.ok and result.error == "boom"


def test_run_without_json_output(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (127, "", "claude: command not found"))
    result = ClaudeAgent(AgentConfig(), runner).run("p", cwd=tmp_path)
    assert not result.ok
    assert "command not found" in result.error


def test_parse_json_output_variants():
    assert parse_json_output("") is None
    assert parse_json_output("not json") is None
    assert parse_json_output("warning: x\n" + claude_json(result="r"))["result"] == "r"
    stream = '[{"type":"system"},{"type":"result","result":"last"}]'
    assert parse_json_output(stream)["result"] == "last"
    # a stray JSON log line after the result does not replace it
    noisy = claude_json(result="real") + '\n{"level": "debug", "msg": "hook ran"}'
    assert parse_json_output(noisy)["result"] == "real"


def test_prompts_include_task_details():
    task = Task(id="t1", title="Do it", prompt="Write code.", acceptance=("tests pass",))
    text = task_prompt(task, goal="Ship v1")
    assert "Ship v1" in text and "Task ID: t1" in text and "- tests pass" in text
    fix = fix_prompt(task, ["handle None"], summary="almost")
    assert "handle None" in fix and "almost" in fix and "t1" in fix


def test_fix_prompt_restates_the_task_without_a_session():
    from ccorch.agent import fix_prompt
    from ccorch.tasks import Task

    task = Task(id="t", title="T", prompt="build the thing")
    assert "build the thing" not in fix_prompt(task, ["x"])
    assert "build the thing" in fix_prompt(task, ["x"], include_task=True)


def test_isolated_runs_ignore_user_config_even_without_extra_args():
    agent = ClaudeAgent(AgentConfig(isolated=True, extra_args=["--verbose"]), FakeRunner())
    for args in (agent.build_args(), agent.build_args(include_extra_args=False)):
        assert args[args.index("--setting-sources") + 1] == "project,local"
        assert "--strict-mcp-config" in args
    default = ClaudeAgent(AgentConfig(), FakeRunner()).build_args()
    assert "--setting-sources" not in default and "--strict-mcp-config" not in default
