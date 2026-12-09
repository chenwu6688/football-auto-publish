"""发布结果台账与 platform_id 绑定单测（2026-11-01 月度分析落地）。

背景（月度分析查出的最大的洞）：10 月成稿 242 篇，实际发布只有 93 篇，
而这件事**一个月都没人发现**——因为 `publish_all` 只把结果拼成一段人话发
WxPusher，从不落库。同时 `publish_article` 把响应里现成的 pgc_id 丢掉了，
导致 platform_id 只能靠「下次导出按标题反查」补，而导出只回溯 7 天。

本文件钉死三件事：
  A. `_first_pgc_id` 能取到 ID，且不把占位符（-1/0/None）当 ID；
  B. `bind_platform_ids` 按 slug/title 绑定，**匹配不上不猜**，且不覆盖为非法值；
  C. `write_publish_ledger` 的计数口径正确，published_without_id 必须单独计。
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import publisher  # noqa: E402


class TestFirstPgcId(unittest.TestCase):
    def test_picks_first_valid(self):
        self.assertEqual(publisher._first_pgc_id([{"code": 0, "pgc_id": "770123"}]), "770123")

    def test_empty_returns_blank(self):
        self.assertEqual(publisher._first_pgc_id([]), "")
        self.assertEqual(publisher._first_pgc_id(None), "")

    def test_placeholder_not_treated_as_id(self):
        """负向：占位符「-1」/「0」/「None」不是作品 ID，必须跳过取下一个。"""
        rows = [{"code": 0, "pgc_id": "-1"}, {"code": 0, "pgc_id": "0"},
                {"code": 0, "pgc_id": "None"}, {"code": 0, "pgc_id": "770456"}]
        self.assertEqual(publisher._first_pgc_id(rows), "770456")

    def test_all_placeholder_returns_blank(self):
        self.assertEqual(publisher._first_pgc_id([{"code": 0, "pgc_id": ""},
                                                  {"code": -1, "pgc_id": "-1"}]), "")

    def test_none_value_skipped(self):
        self.assertEqual(publisher._first_pgc_id([{"code": 0, "pgc_id": None},
                                                  {"code": 0, "pgc_id": " 770789 "}]), "770789")


class TestBindPlatformIds(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.out = self.tmp / "out"
        d = self.out / "2026-11-01"
        d.mkdir(parents=True)
        (d / "metadata.json").write_text(json.dumps({"date": "2026-11-01", "articles": [
            {"index": 1, "title": "甲队崩了？", "slug": "jia-beng-abc123"},
            {"index": 2, "title": "乙队赢了？", "slug": "yi-ying-def456"},
        ]}, ensure_ascii=False), encoding="utf-8")
        self._orig = publisher.OUTPUT_BASE
        publisher.OUTPUT_BASE = self.out

    def tearDown(self):
        publisher.OUTPUT_BASE = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _meta(self):
        return json.loads((self.out / "2026-11-01" / "metadata.json").read_text(encoding="utf-8"))

    def test_bind_by_slug(self):
        r = publisher.bind_platform_ids("2026-11-01", [
            {"slug": "jia-beng-abc123", "title": "甲队崩了？",
             "platform_id": "7700000000000000001", "source": "publish_response"}])
        self.assertEqual(r["bound"], 1)
        art = self._meta()["articles"][0]
        self.assertEqual(art["platform_id"], "7700000000000000001")
        self.assertEqual(art["platform_id_source"], "publish_response")

    def test_bind_falls_back_to_title(self):
        """slug 缺失时按标题兜底（老成稿可能没写 slug）。"""
        r = publisher.bind_platform_ids("2026-11-01", [
            {"slug": "", "title": "乙队赢了？", "platform_id": "7700000000000000002"}])
        self.assertEqual(r["bound"], 1)
        self.assertEqual(self._meta()["articles"][1]["platform_id"], "7700000000000000002")

    def test_unmatched_reported_not_guessed(self):
        """负向核心：匹配不上要报出来，**绝不**按 index 乱绑（index 会重复串号）。"""
        r = publisher.bind_platform_ids("2026-11-01", [
            {"slug": "不存在的", "title": "也不存在", "platform_id": "770999"}])
        self.assertEqual(r["bound"], 0)
        self.assertEqual(r["unmatched"], ["不存在的"])
        for a in self._meta()["articles"]:
            self.assertNotIn("platform_id", a)

    def test_blank_id_skipped(self):
        r = publisher.bind_platform_ids("2026-11-01", [
            {"slug": "jia-beng-abc123", "title": "甲队崩了？", "platform_id": ""}])
        self.assertEqual(r["bound"], 0)

    def test_missing_metadata_reports(self):
        r = publisher.bind_platform_ids("2026-12-31", [
            {"slug": "x", "title": "x", "platform_id": "1"}])
        self.assertTrue(r["missing_meta"])


class TestPublishLedger(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._orig = publisher.AUDIT_DIR
        publisher.AUDIT_DIR = self.tmp / "audit"
        # 2026-11-16 改动点 6：台账会读当天 metadata 算成稿侧计数。
        # 不把 OUTPUT_BASE 指到临时目录，测试就会去读仓库里真实的 output/ —— 
        # 断言会随真实数据变化而漂，而且违反「落台账路径先指 tempfile」的纪律。
        self._orig_out = publisher.OUTPUT_BASE
        publisher.OUTPUT_BASE = self.tmp / "output"

    def tearDown(self):
        publisher.AUDIT_DIR = self._orig
        publisher.OUTPUT_BASE = self._orig_out
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _recs(self):
        return [
            {"status": "published", "title": "甲", "slug": "a",
             "batch_name": "晨读", "platform_id": "770001", "reason": ""},
            {"status": "published", "title": "乙", "slug": "b",
             "batch_name": "晨读", "platform_id": "", "reason": "平台未返回 pgc_id"},
            {"status": "failed", "title": "丙", "slug": "c",
             "batch_name": "午间", "platform_id": "", "reason": "未找到发布确认按钮"},
            {"status": "skipped_prediction", "title": "丁", "slug": "d",
             "batch_name": "晚间", "platform_id": "", "reason": "预测稿不发布"},
        ]

    def test_counts(self):
        p = publisher.write_publish_ledger("2026-11-01", self._recs(), batch_filter="morning")
        d = json.loads(p.read_text(encoding="utf-8"))
        c = d["counts"]
        self.assertEqual(c["total"], 4)
        self.assertEqual(c["published"], 2)
        self.assertEqual(c["failed"], 1)
        self.assertEqual(c["skipped_prediction"], 1)
        # 关键：发布成功但没 ID 必须单列，否则「发布成功」会掩盖数据断链
        self.assertEqual(c["published_without_id"], 1)

    def test_latest_alias_written(self):
        publisher.write_publish_ledger("2026-11-01", self._recs())
        self.assertTrue((publisher.AUDIT_DIR / "publish_ledger_latest.json").exists())

    def test_records_preserved_verbatim(self):
        p = publisher.write_publish_ledger("2026-11-01", self._recs())
        d = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(len(d["records"]), 4)
        self.assertEqual([r["status"] for r in d["records"]],
                         ["published", "published", "failed", "skipped_prediction"])

    def test_binding_embedded(self):
        p = publisher.write_publish_ledger("2026-11-01", self._recs(),
                                           binding={"bound": 1, "unmatched": ["x"]})
        d = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(d["platform_id_binding"]["bound"], 1)

    def test_empty_records_still_writes(self):
        """空批次也要落盘——否则「这天没发东西」和「台账没跑」分不清。"""
        p = publisher.write_publish_ledger("2026-11-01", [])
        d = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(d["counts"]["total"], 0)



class TestReconcileDayDrafts(unittest.TestCase):
    """成稿侧字段必须在 metadata 跨批合并之后重算（2026-12-09）。

    事故：publish 时刻取的 drafts 是最后一批的瞬时值（12-03 记 1 篇、实际 5 篇），
    lost_upstream 变成 -4，验收 I2「成稿 ≥ 台账记录」连续 5 天误红。
    """

    DATE = "2026-12-03"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._orig_audit = publisher.AUDIT_DIR
        self._orig_out = publisher.OUTPUT_BASE
        publisher.AUDIT_DIR = self.tmp / "audit"
        publisher.OUTPUT_BASE = self.tmp / "output"
        publisher.AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        self.ledger = publisher.AUDIT_DIR / f"publish_ledger_{self.DATE}.json"

    def tearDown(self):
        publisher.AUDIT_DIR = self._orig_audit
        publisher.OUTPUT_BASE = self._orig_out
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_ledger(self, drafts=1, n_records=5):
        self.ledger.write_text(json.dumps({
            "version": 2, "date": self.DATE,
            "generated_at": "2026-12-03 18:04:50",
            "batch_filter": "evening+morning+noon",
            "counts": {"total": n_records, "published": n_records, "failed": 0,
                       "skipped_prediction": 0, "skipped_already_published": 0,
                       "published_without_id": 0, "published_without_cover": 0,
                       "drafts": drafts, "dropped_compliance": 1,
                       "lost_upstream": (drafts - n_records) if drafts is not None else None,
                       "published_with_title_gate_issue": 0},
            "records": [{"status": "published", "title": f"稿{i}", "batch": "noon"}
                        for i in range(n_records)],
            "note": "成稿数 ≠ 发布数。",
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    def _write_meta(self, n_articles=5):
        d = publisher.OUTPUT_BASE / self.DATE
        d.mkdir(parents=True, exist_ok=True)
        (d / "metadata.json").write_text(json.dumps({
            "articles": [{"title": f"稿{i}"} for i in range(n_articles)],
            "compliance_dropped": [],
        }, ensure_ascii=False), encoding="utf-8")

    def test_recomputes_drafts_after_metadata_merge(self):
        self._write_ledger(drafts=1)
        self._write_meta(5)
        rep = publisher.reconcile_day_drafts(self.DATE)
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["changed"])
        self.assertEqual(rep["drafts_before"], 1)
        self.assertEqual(rep["drafts_after"], 5)
        d = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(d["counts"]["drafts"], 5)
        self.assertEqual(d["counts"]["lost_upstream"], 0)
        self.assertEqual(len(d["records"]), 5, "records 是发布事实，一条都不许动")

    def test_records_untouched_and_titles_preserved(self):
        self._write_ledger(drafts=1, n_records=3)
        before = [r["title"] for r in json.loads(self.ledger.read_text(encoding="utf-8"))["records"]]
        self._write_meta(3)
        publisher.reconcile_day_drafts(self.DATE)
        after = [r["title"] for r in json.loads(self.ledger.read_text(encoding="utf-8"))["records"]]
        self.assertEqual(before, after)

    def test_does_not_duplicate_records(self):
        """回归：日级 records 已带 batch 标签，重算若走 _merge_day 会把记录翻倍。

        12-09 实测：直接重跑 _merge_day 让 4 条变 8 条（去重键按聚合串重新打标）。
        重算只能动派生量，records 与 total 必须原样。
        """
        self._write_ledger(drafts=1, n_records=5)
        self._write_meta(5)
        publisher.reconcile_day_drafts(self.DATE)
        d = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(len(d["records"]), 5, "记录数必须不变")
        self.assertEqual(d["counts"]["total"], 5, "total 必须等于记录数（恒等式）")

    def test_leaves_audit_trail(self):
        """派生字段被重算必须留痕：改前值、时间、原因都要能查。"""
        self._write_ledger(drafts=1)
        self._write_meta(5)
        publisher.reconcile_day_drafts(self.DATE)
        d = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(d["drafts_before_reconcile"], 1)
        self.assertTrue(d.get("drafts_reconciled_at"))
        self.assertIn("重算", d.get("note") or "")

    def test_idempotent_second_call_is_noop(self):
        self._write_ledger(drafts=1)
        self._write_meta(5)
        publisher.reconcile_day_drafts(self.DATE)
        rep2 = publisher.reconcile_day_drafts(self.DATE)
        self.assertTrue(rep2["ok"])
        self.assertFalse(rep2["changed"], "重算两次结果必须一致，不能反复改写")

    def test_missing_ledger_is_not_a_silent_pass(self):
        self._write_meta(5)
        rep = publisher.reconcile_day_drafts(self.DATE)
        self.assertFalse(rep["ok"])
        self.assertIn("无日级台账", rep.get("reason", ""))

    def test_missing_metadata_keeps_drafts_unknown_not_zero(self):
        """metadata 读不到时 drafts 必须是 None（未判定），不能写成 0 冒充「没成稿」。"""
        self._write_ledger(drafts=None, n_records=5)
        rep = publisher.reconcile_day_drafts(self.DATE)
        d = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertIsNone(d["counts"]["drafts"])
        self.assertIsNone(rep.get("drafts_after"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
