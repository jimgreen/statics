"""Statics Report Portal 后台脱离启动集成回归测试。"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

PORTAL_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = PORTAL_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from report_portal import app as portal_app


class TestStaticsWebDaemonIntegration(unittest.TestCase):
    def test_cli_help_contains_daemon_and_foreground(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(PORTAL_DIR / "app.py"), "--help"],
            cwd=str(PORTAL_DIR),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        out = proc.stdout + proc.stderr
        self.assertIn("--daemon", out)
        self.assertIn("--foreground", out)

    def test_main_exits_early_when_daemonized(self) -> None:
        with (
            mock.patch.object(portal_app, "_maybe_daemonize_portal", return_value=True) as daemon_mock,
            mock.patch.object(portal_app, "init_db") as init_mock,
        ):
            portal_app.main(["--host", "127.0.0.1", "--port", "0", "--daemon"])
            daemon_mock.assert_called_once()
            init_mock.assert_not_called()

    def test_start_ps1_supports_daemon_and_foreground(self) -> None:
        ps1 = (PORTAL_DIR / "start.ps1").read_text(encoding="utf-8")
        self.assertIn("[switch]$Foreground", ps1)
        self.assertIn("--daemon", ps1)
        self.assertIn("--foreground", ps1)


if __name__ == "__main__":
    unittest.main()
