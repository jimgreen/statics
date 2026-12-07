"""Statics 按天运行日志文件、90 天清理与检索回归测试。"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from report_portal.runtime_log import configure_runtime_logger, render_runtime_log_viewer_html


class StaticsRuntimeLogTests(unittest.TestCase):
    def test_daily_log_and_90d_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            rlog = configure_runtime_logger(log_dir)
            self.assertEqual(rlog.get_retention_days(), 90)
            rlog.log("WARNING", "formula", "formula_eval_error", "公式求值失败")
            rlog.log("ERROR", "scheduler", "scheduler_loop_error", "后台调度循环异常")

            old_day = (datetime.now() - timedelta(days=95)).strftime("%Y%m%d")
            old_file = log_dir / f"statics-runtime-{old_day}.log"
            old_file.write_text("2025-01-01 00:00:00.000 [ERROR] [scheduler] [old] expired\n", encoding="utf-8")

            res = rlog.read_logs(log_type="formula", keyword="公式")
            self.assertEqual(res["matched_lines"], 1)
            self.assertEqual(res["items"][0]["level"], "WARNING")

            cleaned = rlog.cleanup_expired(force=True)
            self.assertEqual(cleaned["removed_files"], 1)
            self.assertFalse(old_file.exists())

            html_doc = render_runtime_log_viewer_html(module_title="Statics 运行日志", api_prefix="/api/logs")
            self.assertIn("/api/logs", html_doc)


if __name__ == "__main__":
    unittest.main()
