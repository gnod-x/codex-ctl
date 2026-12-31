"""Shared isolation for tests launched from a checkout or an arbitrary cwd."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "codex-ctl"
FAKE = ROOT / "tests" / "fake_app_server.py"
sys.path.insert(0, str(ROOT / "src"))


class OfflineCase(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.trace = self.work / "requests.jsonl"
        self.sessions = self.work / "sessions"
        self.sessions.mkdir()
        self.socket = self.work / "test.sock"
        self.socket.touch()
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith(("CODEX_CTL_", "FAKE_")):
                del os.environ[key]
        os.environ.update(
            CODEX_CTL_BIN=str(FAKE),
            CODEX_CTL_SESSIONS_ROOT=str(self.sessions),
            CODEX_CTL_SOCKET=str(self.socket),
            FAKE_LOG=str(self.trace),
            PYTHONDONTWRITEBYTECODE="1",
        )

    def records(self):
        if not self.trace.exists():
            return []
        return [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]

    def params(self, method):
        return next(row["params"] for row in self.records() if row.get("method") == method)

    def cli(self, *args, scenario="success", stdin="", code=0, **environment):
        result = subprocess.run(
            [CLI, *args],
            cwd=self.work,
            env={**os.environ, "FAKE_SCENARIO": scenario, **environment},
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        return result
