import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.jst import settings as st


def _manual(at: str, file: str, created: int = 1, failed: int = 0, ok: bool = True, window: str = "") -> dict:
    return {
        "at": at, "trigger": st.MANUAL_TRIGGER, "ok": ok,
        "warehouse": "wh01", "warehouse_name": "测试仓", "targets": [],
        "window": window or f"{at[:10]} ~ {at[:10]}",
        "files": [file], "stats": {"created": created, "failed": failed},
        "message": f"古法导入：「{file}」，新建出库单 {created} 张",
    }


class MergeManualRunsTests(unittest.TestCase):
    def test_same_day_manual_imports_merge_into_one(self):
        runs = [
            {"at": "2026-12-01 19:00:00", "trigger": "定时", "ok": True, "stats": {"created": 500}},
            _manual("2026-11-30 18:12:11", "a.xlsx", window="2026-11-29 ~ 2026-11-29"),
            _manual("2026-11-30 09:19:08", "b.xlsx", window="2026-11-20 ~ 2026-11-20"),
            _manual("2026-11-30 09:18:23", "c.xlsx", created=0, failed=1,
                    ok=False, window="2026-11-20 ~ 2026-11-20"),
        ]
        merged = st.merge_manual_runs(runs)

        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["trigger"], "定时")          # 定时记录原样保留、顺序不变
        day = merged[1]
        self.assertEqual(day["at"], "2026-11-30 18:12:11")    # 位置/时间取当天最后一次
        self.assertEqual(day["first_at"], "2026-11-30 09:18:23")
        self.assertEqual(day["count"], 3)
        self.assertEqual(day["stats"], {"created": 2, "failed": 1})
        self.assertEqual(day["files"], ["a.xlsx", "b.xlsx", "c.xlsx"])
        self.assertEqual(day["window"], "2026-11-20 ~ 2026-11-29")
        self.assertFalse(day["ok"])                            # 有一次失败 → 这天算失败
        self.assertIn("共 3 次", day["message"])

    def test_single_manual_import_keeps_its_message(self):
        run = _manual("2026-12-01 15:55:04", "a.xlsx")
        run["message"] += "，由「出库/销售 → 刷单出库」确认，回冲 1 单"
        merged = st.merge_manual_runs([run])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["count"], 1)
        self.assertIn("回冲 1 单", merged[0]["message"])

    def test_merge_is_idempotent(self):
        runs = [_manual("2026-11-30 10:00:00", "a.xlsx"), _manual("2026-11-30 09:00:00", "b.xlsx")]
        once = st.merge_manual_runs(runs)
        self.assertEqual(st.merge_manual_runs(once), once)

    def test_new_import_accumulates_into_existing_merged_record(self):
        old = st.merge_manual_runs([_manual("2026-11-30 09:00:00", "a.xlsx"),
                                    _manual("2026-11-30 10:00:00", "b.xlsx")])
        merged = st.merge_manual_runs([_manual("2026-11-30 11:00:00", "c.xlsx")] + old)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["count"], 3)
        self.assertEqual(merged[0]["stats"]["created"], 3)
        self.assertEqual(merged[0]["first_at"], "2026-11-30 09:00:00")


class RecordRunTests(unittest.TestCase):
    def test_manual_imports_do_not_push_out_auto_runs(self):
        """一天手动导很多张，也不能把自动出库的记录挤出 MAX_RUNS。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "jst_auto.json"
            with mock.patch.object(st, "FILE", path):
                st.record_run("wh01", {"at": "2026-11-01 19:30:00", "trigger": "定时", "ok": True})
                for i in range(30):
                    st.record_run("wh01", _manual(f"2026-11-30 09:{i:02d}:00", f"{i}.xlsx"),
                                  update_last=False)
                runs = st.wh_of(st.load(), "wh01")["runs"]
                self.assertEqual(len(runs), 2)
                self.assertEqual(runs[0]["trigger"], st.MANUAL_TRIGGER)
                self.assertEqual(runs[0]["count"], 30)
                self.assertEqual(runs[1]["trigger"], "定时")
                # 手动导入不覆盖「上次执行」（那个位置讲的是自动出库跑到哪了）
                self.assertEqual(st.wh_of(st.load(), "wh01")["last_run"].get("trigger"), "定时")


if __name__ == "__main__":
    unittest.main()
