"""dw_telemetry 模块化后的独立单测（注入 IO，不触生产状态）。"""
import datetime
import json
import tempfile
import unittest
from pathlib import Path

import dw_telemetry


def _state(date="2026-12-25", cand=30, failed=0, duration_s=None):
    return {
        "run_at": f"{date}T12:00:00",
        "date": date,
        **({"duration_s": duration_s} if duration_s is not None else {}),
        "health": {"status": "healthy"},
        "search": {"status": "ok", "candidates": cand,
                   "failed_keywords": ["k"] * failed, "openalex": {"http": {"ok": 1}}},
        "eval": {"status": "ok", "candidates": 20, "keeps": 3, "skips": 5,
                 "unsure": 12, "top": [1, 2, 3],
                 "zotero": {"imported": 1, "exists": 2}},
    }


class TestTelemetry(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dw_tel_")
        self.path = Path(self._tmp.name) / "metrics.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_median(self):
        self.assertEqual(dw_telemetry.median([]), 0.0)
        self.assertEqual(dw_telemetry.median([3, 1, 2]), 2.0)
        self.assertEqual(dw_telemetry.median([4, 1, 2, 3]), 2.5)

    def test_append_and_retention(self):
        today = datetime.date(2026, 12, 25)
        old = _state("2026-01-01", duration_s=50.0)
        old["run_id"] = old["run_at"]
        self.path.write_text(json.dumps([old]), encoding="utf-8")
        logs = []
        alerts = dw_telemetry.append_metrics(
            _state(), 120, self.path, today=today, log_fn=logs.append)
        self.assertEqual(len(alerts), 0)  # 样本 <3 不下结论
        hist = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(hist), 1)    # 90 天外旧记录已淘汰
        self.assertEqual(hist[0]["zotero"]["imported"], 1)

    def test_duration_regression_alert(self):
        today = datetime.date(2026, 12, 25)
        base = [_state("2026-12-2" + str(i), duration_s=100.0) for i in (0, 1, 2)]
        for i, h in enumerate(base):
            h["run_id"] = f"r{i}"
        self.path.write_text(json.dumps(base), encoding="utf-8")
        alerts = dw_telemetry.append_metrics(_state(), 250, self.path, today=today)
        self.assertTrue(any("耗时" in a for a in alerts))


if __name__ == "__main__":
    unittest.main()
