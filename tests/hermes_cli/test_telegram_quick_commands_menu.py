"""Telegram BotCommand menu includes dispatchable user quick commands."""

from hermes_cli.commands_platforms import telegram_menu_commands


def _isolate_menu(monkeypatch, quick_commands, core=()):
    monkeypatch.setattr(
        "hermes_cli.commands_platforms.telegram_bot_commands",
        lambda **_kwargs: list(core),
    )
    monkeypatch.setattr(
        "hermes_cli.commands_platforms._collect_gateway_skill_entries",
        lambda **_kwargs: ([], 0),
    )
    monkeypatch.setattr(
        "hermes_cli.commands_platforms._telegram_command_menu_config",
        lambda: {"max_commands": 100, "priority_mode": "prepend", "priority": []},
    )
    monkeypatch.setattr(
        "hermes_cli.config.read_raw_config",
        lambda: {"quick_commands": quick_commands},
    )


def test_menu_includes_quick_commands_and_telegram_names(monkeypatch):
    _isolate_menu(
        monkeypatch,
        {
            "sweep": {
                "type": "exec",
                "command": "sweepctl.sh start",
                "description": "Start sweep",
            },
            "sweep-stop": {
                "type": "alias",
                "target": "/status",
                "description": "Stop sweep",
            },
        },
    )

    menu, _hidden = telegram_menu_commands(max_commands=100)

    assert ("sweep", "Start sweep") in menu
    assert ("sweep_stop", "Stop sweep") in menu


def test_quick_command_does_not_replace_builtin(monkeypatch):
    _isolate_menu(
        monkeypatch,
        {"status": {"type": "exec", "command": "false", "description": "Quick status"}},
        core=[("status", "Core status")],
    )

    menu, _hidden = telegram_menu_commands(max_commands=100)

    assert menu == [("status", "Core status")]


def test_quick_commands_survive_menu_cap(monkeypatch):
    _isolate_menu(
        monkeypatch,
        {"sweep": {"type": "exec", "command": "sweepctl.sh start"}},
        core=[(f"core_{index:03d}", "Core command") for index in range(100)],
    )

    menu, _hidden = telegram_menu_commands(max_commands=60)

    assert "sweep" in {name for name, _description in menu}


def test_explicit_quick_commands_skip_launch_config(monkeypatch):
    _isolate_menu(monkeypatch, {})

    def _fail_launch_read():
        raise AssertionError("launch config must not be read for an explicit profile catalog")

    monkeypatch.setattr("hermes_cli.config.read_raw_config", _fail_launch_read)
    menu, _hidden = telegram_menu_commands(
        max_commands=100,
        quick_commands={"sweep": {"type": "exec", "command": "sweepctl.sh start"}},
    )

    assert [name for name, _description in menu] == ["sweep"]
