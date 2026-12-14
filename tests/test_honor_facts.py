"""荣誉事实校验（honor_facts）+ 蓄水池双钩子 + 发布器状态核验 的单测。

背景（2026-12-14 事故）：蓄水池备货稿《梅西7座金球压C罗5座》带着过时荣誉数据
直发头条。用户红线：不能胡乱臆造。本文件守住三道闸：
  1) check_text 数字对账（宁可漏报不可错杀——两次误杀教训都在这里固化成用例）
  2) reservoir.stock / fill_gap 拒收未过对账的稿（台账隔离：ITEMS_PATH 指 tempfile）
  3) publisher._query_pgc_status 平台状态解析（假阳性发布事故的核验地基）
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import honor_facts
import publisher
import reservoir


def _facts():
    return honor_facts.load_facts()


class TestCheckText(unittest.TestCase):
    """数字对账：拦错误数字，放过正确/序数/差值/歧义归属。"""

    def test_incident_title_rejected(self):
        ok, reason = honor_facts.check_article(
            {"title": "梅西7座金球压C罗5座，34岁美洲杯后才补上落差", "content": ""})
        self.assertFalse(ok)
        self.assertIn("金球奖8", reason)

    def test_copa_wrong_rejected(self):
        v = honor_facts.check_text(
            "梅西前些年决赛三连亚，直到2021年美洲杯、2022年世界杯才把柜子填满，"
            "世界杯冠军1座、美洲杯1座。")
        self.assertTrue(any("美洲杯2" in x for x in v))

    def test_correct_dual_comparison_passes(self):
        """《C罗梅西18年5座欧冠与8次金球落差》数据全对——曾被两次误杀，必须放过。"""
        self.assertEqual(honor_facts.check_text("C罗梅西18年5座欧冠与8次金球落差"), [])

    def test_ordinal_narrative_passes(self):
        """「第7次金球」是历史事件叙述（2021 年拿第 7 座），不是当前总数。"""
        self.assertEqual(
            honor_facts.check_text("梅西672球到800球，第7次金球后仍被叫体系球员"), [])

    def test_no_number_passes(self):
        self.assertEqual(honor_facts.check_text("齐达内06年世界杯决赛第7分钟被罚下"), [])

    def test_empty_passes_and_missing_table_passes(self):
        self.assertEqual(honor_facts.check_text(""), [])
        self.assertEqual(honor_facts.check_text("梅西7座金球", facts={}), [])

    def test_wrong_number_for_cro_rejected(self):
        v = honor_facts.check_text("C罗6座金球加5座欧冠，生涯完美")
        self.assertTrue(v)


class TestReservoirHooks(unittest.TestCase):
    """入库（stock）与转正（fill_gap）都必须拒收未过对账的稿。

    台账隔离（硬纪律）：ITEMS_PATH 指 tempfile，绝不碰真实 data/reservoir/items.json。
    """

    def setUp(self):
        import shutil
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="honor_facts_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.patcher = mock.patch.object(reservoir, "ITEMS_PATH", self.tmp / "items.json")
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def _write(self, items):
        reservoir.ITEMS_PATH.write_text(
            json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")

    def test_stock_rejects_bad_honor(self):
        rid = reservoir.stock({"title": "梅西7座金球压C罗5座，34岁美洲杯后才补上落差",
                               "content": "正文", "content_type": "数据对比"})
        self.assertEqual(rid, "")

    def test_stock_accepts_good_honor(self):
        rid = reservoir.stock({"title": "梅西8座金球压C罗5座，34岁美洲杯后才补上落差",
                               "content": "正文提到梅西8座金球。", "content_type": "数据对比"})
        self.assertTrue(rid)

    def test_fill_gap_rejects_and_marks(self):
        bad = {"id": "rsv-x", "status": "stocked", "content_type": "数据对比",
               "title": "梅西7座金球压C罗5座", "expires_at": "2099-01-01T00:00:00",
               "article": {"title": "梅西7座金球压C罗5座", "content": ""}}
        self._write([bad])
        picked = reservoir.fill_gap(1)
        self.assertEqual(picked, [])
        data = json.loads(reservoir.ITEMS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(data["items"][0]["status"], "rejected")
        self.assertIn("荣誉事实", data["items"][0]["reject_reason"])

    def test_fill_gap_accepts_good(self):
        good = {"id": "rsv-y", "status": "stocked", "content_type": "人物故事",
                "title": "梅西8座金球压C罗5座", "expires_at": "2099-01-01T00:00:00",
                "article": {"title": "梅西8座金球压C罗5座", "content": "梅西8座金球。"}}
        self._write([good])
        picked = reservoir.fill_gap(1)
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["id"], "rsv-y")


class _FakeResp:
    def __init__(self, payload, status=200):
        self._p = payload
        self.status_code = status

    def json(self):
        return self._p


class _FakeSession:
    def __init__(self, payload, status=200):
        self._p = payload
        self._s = status

    def get(self, *a, **k):
        return _FakeResp(self._p, self._s)


class TestQueryPgcStatus(unittest.TestCase):
    """平台状态解析：3=已发布、1=草稿——假阳性发布事故的核验地基。"""

    LIST = {"data": {"articles": [
        {"pgc_id": "111", "status": 3, "status_desc": "已发布"},
        {"pgc_id": "222", "status": 1, "status_desc": "草稿"},
    ]}}

    def test_published(self):
        st, desc = publisher._query_pgc_status(_FakeSession(self.LIST), "111")
        self.assertEqual((st, desc), (3, "已发布"))

    def test_draft(self):
        st, desc = publisher._query_pgc_status(_FakeSession(self.LIST), "222")
        self.assertEqual((st, desc), (1, "草稿"))

    def test_missing_and_error(self):
        self.assertEqual(publisher._query_pgc_status(_FakeSession(self.LIST), "999"), (-1, ""))
        self.assertEqual(publisher._query_pgc_status(_FakeSession(self.LIST, status=500), "111"),
                         (-1, ""))
        self.assertEqual(publisher._query_pgc_status(_FakeSession(self.LIST), ""), (-1, ""))

    def test_published_status_constant(self):
        self.assertEqual(publisher.PUBLISHED_STATUS, 3)


if __name__ == "__main__":
    unittest.main()
