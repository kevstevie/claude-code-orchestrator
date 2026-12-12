import pytest

from ccorch.config import EXAMPLE_CONFIG, Config, ConfigError, config_from_dict, load_config


def test_defaults_when_default_file_missing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert load_config() == Config()


def test_explicit_missing_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")


def test_example_config_round_trips(tmp_path):
    path = tmp_path / "orchestrator.toml"
    path.write_text(EXAMPLE_CONFIG)
    config = load_config(path)
    assert config.max_parallel == 2
    assert config.agent.command == ("claude",)
    assert config.github.enabled is False
    assert config.review.max_fix_rounds == 2


def test_nested_values_override_defaults():
    config = config_from_dict(
        {"max_parallel": 4, "agent": {"model": "sonnet", "max_budget_usd": 3}, "github": {"enabled": True}}
    )
    assert config.max_parallel == 4
    assert config.agent.model == "sonnet"
    assert config.agent.max_budget_usd == 3.0
    assert config.agent.permission_mode == "acceptEdits"
    assert config.github.enabled is True


@pytest.mark.parametrize(
    "data, message",
    [
        ({"max_paralel": 2}, "unknown config key"),
        ({"agent": {"comand": ["x"]}}, "agent.comand"),
        ({"max_parallel": "2"}, "invalid value for max_parallel"),
        ({"max_parallel": True}, "invalid value for max_parallel"),
        ({"github": {"enabled": "yes"}}, "github.enabled"),
        ({"agent": {"allowed_tools": ["Read", 3]}}, "agent.allowed_tools"),
        ({"agent": "claude"}, "must be a table"),
        ({"max_parallel": 0}, "max_parallel must be >= 1"),
        ({"agent": {"command": []}}, "agent.command must not be empty"),
        ({"agent": {"permission_mode": "acceptedits"}}, "permission_mode must be one of"),
        ({"agent": {"timeout_seconds": 0}}, "timeout_seconds must be > 0"),
        ({"agent": {"max_budget_usd": 0}}, "max_budget_usd must be > 0"),
        ({"review": {"max_fix_rounds": -1}}, "max_fix_rounds must be >= 0"),
    ],
)
def test_invalid_config_is_rejected(data, message):
    with pytest.raises(ConfigError, match=message):
        config_from_dict(data)


def test_invalid_toml(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text("max_parallel = [")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(path)


def test_config_is_hashable_and_immutable():
    config = config_from_dict({"agent": {"allowed_tools": ["Read"]}})
    assert config.agent.allowed_tools == ("Read",)
    hash(config)
