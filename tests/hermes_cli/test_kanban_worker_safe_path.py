"""A card workspace file must not shadow stdlib modules in the kanban worker.

``python -m`` puts the cwd at ``sys.path[0]`` and workers are spawned with
``cwd=<card workspace>``, so a workspace ``inspect.py`` used to crash the worker at bootstrap.
``_worker_argv`` passes ``-P`` (before ``-m``) so the cwd is not prepended.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from hermes_cli import kanban_db_dispatch as dispatch
from hermes_cli.kanban_db import Task

ROOT = str(Path(__file__).resolve().parents[2])


def _task() -> Task:
    return Task(
        id="t_safe_path",
        title="t",
        body="",
        assignee="worker",
        status="running",
        priority=0,
        created_by=None,
        created_at=1,
        started_at=None,
        completed_at=None,
        workspace_kind="scratch",
        workspace_path=None,
        claim_lock=None,
        claim_expires=None,
        tenant=None,
    )


def _decoy_workspace(tmp_path):
    (tmp_path / "inspect.py").write_text(
        'raise RuntimeError("decoy inspect imported")\n'
    )
    return tmp_path


def _env(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"}
    env["PYTHONPATH"] = ROOT
    env["HERMES_HOME"] = str(tmp_path / "home")
    return env


def test_worker_argv_puts_safe_path_flag_before_module():
    argv = dispatch._worker_argv(_task(), "worker", None)
    assert argv == [sys.executable, "-P", "-m", "hermes_cli.kanban_worker_client"]


def test_workspace_inspect_py_does_not_shadow_stdlib(tmp_path):
    (tmp_path / "ws").mkdir()
    ws = _decoy_workspace(tmp_path / "ws")
    argv = dispatch._worker_argv(_task(), "worker", None)
    prefix = argv[: argv.index("-m")]
    proc = subprocess.run(
        prefix + ["-c", "import inspect; assert hasattr(inspect, 'signature')"],
        cwd=ws,
        env=_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr


def test_worker_module_gets_past_bootstrap_with_decoy_workspace(tmp_path):
    (tmp_path / "ws").mkdir()
    ws = _decoy_workspace(tmp_path / "ws")
    proc = subprocess.run(
        dispatch._worker_argv(_task(), "worker", None),
        cwd=ws,
        env=_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    # No task env, so the client exits with its own refusal; the point is it got that far.
    assert "decoy inspect imported" not in proc.stderr + proc.stdout, proc.stderr
    assert "kanban-worker-exit" in proc.stderr + proc.stdout
