"""Per-profile Slack slash listeners and payloads must agree on the umbrella name."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig, load_gateway_config
from plugins.platforms.slack.adapter import SlackAdapter
from plugins.platforms.slack.adapter_slash_payload import slash_command_text


def _load_adapter(tmp_path, monkeypatch, name, prefix):
    home = tmp_path / name
    home.mkdir()
    extra = f"    extra:\n      command_prefix: {prefix}\n" if prefix else ""
    (home / "config.yaml").write_text(
        "platforms:\n  slack:\n    enabled: true\n" + extra, encoding="utf-8"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    config = load_gateway_config().platforms[Platform.SLACK]
    adapter = SlackAdapter(config)
    adapter._app = MagicMock()
    adapter._register_bolt_handlers()
    return adapter, adapter._app.command.call_args.args[0]


@pytest.mark.asyncio
async def test_two_profile_listeners_and_dispatch_stay_isolated(tmp_path, monkeypatch):
    neo, neo_pattern = _load_adapter(tmp_path, monkeypatch, "neo", "neo")
    cortex, cortex_pattern = _load_adapter(tmp_path, monkeypatch, "cortex", "cortex")
    for adapter, pattern, prefix, other in (
        (neo, neo_pattern, "neo", "cortex"),
        (cortex, cortex_pattern, "cortex", "neo"),
    ):
        assert pattern.fullmatch(f"/{prefix}")
        for foreign in (other, "hermes", "help", "stop", f"{prefix}-extra"):
            assert not pattern.fullmatch(f"/{foreign}")
        adapter.handle_message = AsyncMock()
        adapter._resolve_channel_name = AsyncMock(return_value="test")
        adapter._resolve_user_name = AsyncMock(return_value="user")
        for text, expected in (("help", "/help"), ("hello there", "hello there")):
            await adapter._handle_slash_command({
                "command": f"/{prefix}", "text": text, "user_id": "U1", "channel_id": "C1",
            })
            assert adapter.handle_message.call_args.args[0].text == expected


def test_default_listener_keeps_native_commands(tmp_path, monkeypatch):
    _adapter, pattern = _load_adapter(tmp_path, monkeypatch, "default", None)
    for name in ("hermes", "help", "stop"):
        assert pattern.fullmatch(f"/{name}")
    assert not pattern.fullmatch("/neo")


@pytest.mark.parametrize(("text", "expected"), [
    ("help", "/help"), ("", "/help"), ("compact", "/compress"),
    ("model  example/model ", "/model example/model"),
    ("  hello  there  ", "hello  there"),
])
def test_custom_umbrella_payload_matches_legacy_semantics(text, expected):
    assert slash_command_text({"command": "/neo", "text": text}, command_prefix="neo") == expected
    assert slash_command_text({"command": "/hermes", "text": text}) == expected
    assert slash_command_text({"text": text}) == expected


def test_native_payload_keeps_raw_argument_spacing():
    assert slash_command_text({"command": "/model", "text": "  a  b "}) == "/model   a  b "


@pytest.mark.parametrize("prefix", ["", "/neo", "Neo", "neo bot", "neo.*", "n" * 33, "status", False, 123, []])
def test_invalid_runtime_prefix_is_rejected_instead_of_claiming_shared_slashes(prefix):
    adapter = SlackAdapter(PlatformConfig(enabled=True, extra={"command_prefix": prefix}))
    adapter._app = MagicMock()
    with pytest.raises(ValueError, match="command_prefix"):
        adapter._register_bolt_handlers()
    adapter._app.command.assert_not_called()
    with pytest.raises(ValueError, match="command_prefix"):
        slash_command_text({"command": "/neo", "text": "help"}, command_prefix=prefix)
