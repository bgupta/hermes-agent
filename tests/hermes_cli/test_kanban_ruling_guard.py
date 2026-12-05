"""Ruling guard: specify/decompose see a card's comments, refuse when one carries a ruling,
and never rewrite a card's title/body on ``fanout=false``.

The aux client is mocked — nothing here touches a provider. Covers the config switch
(``kanban.ruling_authors``, empty by default), the ``--force`` override, the prompt plumbing, and
the no-fan-out contract. Author names in the fixtures are generic on purpose.
"""

from __future__ import annotations

import json as jsonlib
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as decomp
from hermes_cli import kanban_specify as spec


RULING_AUTHORS = ["coordinator", "reviewer"]


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@contextmanager
def _ruled(authors=RULING_AUTHORS):
    """Config with the author guard on (it is off by default)."""
    with patch(
        "hermes_cli.config.load_config_readonly",
        return_value={"kanban": {"ruling_authors": list(authors)}},
    ):
        yield


def _aux(content: str):
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    mock_fn = MagicMock(return_value=resp)
    return patch("agent.auxiliary_client.call_llm", mock_fn), mock_fn


def _triage(title="route me", body="Initial body.") -> str:
    with kbc.connect() as conn:
        return kb.create_task(conn, title=title, body=body, triage=True)


def _comment(tid: str, author: str, body: str) -> None:
    with kbc.connect() as conn:
        kb.add_comment(conn, tid, author, body)


def _task(tid: str) -> kb.Task:
    with kbc.connect() as conn:
        t = kb.get_task(conn, tid)
    assert t is not None
    return t


def _prompt_text(mock_fn) -> str:
    messages = mock_fn.call_args.kwargs["messages"]
    return "\n".join(m["content"] for m in messages)


SPECIFY_REPLY = jsonlib.dumps({"title": "Routed", "body": "Spec body.", "assignee": None})


def test_the_guard_is_off_by_default():
    """No configured authors means no comment is a ruling: the card is rewritten normally."""
    tid = _triage()
    _comment(tid, "coordinator", "RULING: keep the incoming facing.")
    patcher, mock_fn = _aux(SPECIFY_REPLY)
    with patcher:
        outcome = spec.specify_task(tid, author="me")
    assert outcome.ok, outcome.reason
    assert mock_fn.call_count == 1


def test_specify_refuses_a_ruled_card_without_calling_the_model():
    tid = _triage()
    _comment(tid, "coordinator", "RULING: keep the incoming facing; keep the receipt variance.")
    patcher, mock_fn = _aux(SPECIFY_REPLY)
    with _ruled(), patcher:
        outcome = spec.specify_task(tid, author="me")
    assert outcome.ok is False
    assert "ruled by coordinator" in outcome.reason
    assert mock_fn.call_count == 0, "a ruled card must not be sent to the model at all"
    assert _task(tid).title == "route me"


def test_specify_force_overrides_the_ruling():
    tid = _triage()
    _comment(tid, "coordinator", "RULING: keep the incoming facing.")
    patcher, mock_fn = _aux(SPECIFY_REPLY)
    with _ruled(), patcher:
        outcome = spec.specify_task(tid, author="me", force=True)
    assert outcome.ok, outcome.reason
    assert mock_fn.call_count == 1
    assert _task(tid).title == "Routed"


def test_specify_passes_comments_into_the_prompt():
    tid = _triage()
    _comment(tid, "operator", "keep the cap of 40 cells")
    patcher, mock_fn = _aux(SPECIFY_REPLY)
    with patcher:
        spec.specify_task(tid, author="me")
    text = _prompt_text(mock_fn)
    assert "keep the cap of 40 cells" in text
    assert "Recent comments" in text


def test_specify_ruling_authors_is_configurable():
    tid = _triage()
    _comment(tid, "coordinator", "RULING: keep the incoming facing.")
    patcher, _mock = _aux(SPECIFY_REPLY)
    with _ruled(authors=[]), patcher:
        outcome = spec.specify_task(tid, author="me")
    assert outcome.ok, outcome.reason


def test_decompose_refuses_a_ruled_card_without_calling_the_model():
    tid = _triage()
    _comment(tid, "reviewer", "RULING: approve one held view and no header edits.")
    fanout = jsonlib.dumps({"fanout": True, "rationale": "x", "tasks": [
        {"title": "a", "body": "b", "assignee": None, "parents": []}]})
    patcher, mock_fn = _aux(fanout)
    with _ruled(), patcher:
        outcome = decomp.decompose_task(tid, author="me")
    assert outcome.ok is False
    assert "ruled by reviewer" in outcome.reason
    assert mock_fn.call_count == 0


def test_decompose_passes_comments_into_the_prompt():
    tid = _triage()
    _comment(tid, "operator", "park until the manifest lands")
    fanout = jsonlib.dumps({"fanout": True, "rationale": "x", "tasks": [
        {"title": "a", "body": "b", "assignee": None, "parents": []}]})
    patcher, mock_fn = _aux(fanout)
    with patcher:
        outcome = decomp.decompose_task(tid, author="me")
    assert outcome.ok, outcome.reason
    assert "park until the manifest lands" in _prompt_text(mock_fn)


def test_decompose_fanout_false_keeps_the_card_text_and_records_the_suggestion():
    tid = _triage(title="manifest card", body="Original body kept verbatim.")
    payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Rewritten title",
        "body": "Rewritten body.",
        "assignee": "made_up",
    })
    patcher, mock_fn = _aux(payload)
    with patcher:
        outcome = decomp.decompose_task(tid, author="me")
    assert mock_fn.call_count == 1
    assert outcome.ok is False, "nothing was promoted or rewritten"
    assert "no fanout" in outcome.reason
    task = _task(tid)
    assert task.title == "manifest card"
    assert task.body == "Original body kept verbatim."
    assert task.status == "triage"
    with kbc.connect() as conn:
        comments = kb.list_comments(conn, tid)
    assert comments, "the suggestion must survive as a comment"
    recorded = "\n".join(c.body for c in comments)
    assert "suggested body" in recorded and "Rewritten body." in recorded
    assert "suggested title: Rewritten title" in recorded
