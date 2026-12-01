"""Slack apps can own one namespaced slash without claiming shared native commands."""

import argparse
import json

import pytest

from hermes_cli.commands_platforms import slack_app_manifest, slack_native_slashes
from hermes_cli.slack_cli import slack_manifest_command
from hermes_cli.subcommands.slack import build_slack_parser


def _parse_args(*argv):
    parser = argparse.ArgumentParser()
    build_slack_parser(parser.add_subparsers(), cmd_slack=lambda _args: None)
    return parser.parse_args(["slack", "manifest", *argv])


@pytest.mark.parametrize("slashes_only", [False, True])
def test_custom_prefix_manifest_registers_only_its_own_command(capsys, slashes_only):
    flags = ["--slashes-only"] if slashes_only else []
    args = _parse_args("--name", "Neo", "--no-assistant", "--command-prefix", "neo", *flags)
    assert slack_manifest_command(args) == 0
    manifest = json.loads(capsys.readouterr().out)
    slashes = manifest if slashes_only else manifest["features"]["slash_commands"]
    assert [entry["command"] for entry in slashes] == ["/neo"]
    assert slashes[0]["usage_hint"] == "[subcommand] [args]"
    if not slashes_only:
        assert manifest["display_information"]["name"] == "Neo"
        assert "assistant_view" not in manifest["features"]


def test_default_manifest_preserves_native_commands():
    slashes = slack_app_manifest()["features"]["slash_commands"]
    names = {entry["command"] for entry in slashes}
    assert {"/hermes", "/help", "/stop"} <= names
    assert [entry["command"] for entry in slashes] == [
        f"/{name}" for name, _desc, _usage in slack_native_slashes()
    ]


@pytest.mark.parametrize("prefix", ["", "/neo", "Neo", "neo bot", "neo.*", "n" * 33, "status", "mé"])
@pytest.mark.parametrize("slashes_only", [False, True])
def test_invalid_prefix_cli_fails_without_writing(prefix, slashes_only, tmp_path, capsys):
    target = tmp_path / "manifest.json"
    target.write_text("keep existing artifact", encoding="utf-8")
    flags = ["--slashes-only"] if slashes_only else []
    args = _parse_args("--command-prefix", prefix, "--write", str(target), *flags)
    assert slack_manifest_command(args) == 2
    output = capsys.readouterr()
    assert "command_prefix" in output.err
    assert output.out == ""
    assert target.read_text(encoding="utf-8") == "keep existing artifact"


@pytest.mark.parametrize("prefix", ["neo", "neo-bot_2", "n" * 32, "hermes"])
def test_explicit_prefix_is_the_only_slash_even_when_named_hermes(prefix):
    assert [name for name, _desc, _hint in slack_native_slashes(prefix)] == [prefix]
