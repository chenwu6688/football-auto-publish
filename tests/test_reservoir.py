import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import reservoir


class TestReservoir(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._orig_dir = reservoir.RESERVOIR_DIR
        self._orig_items = reservoir.ITEMS_PATH
        reservoir.RESERVOIR_DIR = self.tmp / "reservoir"
        reservoir.ITEMS_PATH = reservoir.RESERVOIR_DIR / "items.json"
        self.now = datetime(2026, 10, 10, 12, 0)

    def tearDown(self):
        reservoir.RESERVOIR_DIR = self._orig_dir
        reservoir.ITEMS_PATH = self._orig_items

    def test_stock_and_available(self):
        reservoir.stock({"title": "老将的最后一舞？", "content": "x" * 300,
                         "content_type": "人物故事"}, section="人物故事", now=self.now)
        self.assertEqual(len(reservoir.available(self.now)), 1)

    def test_fill_gap_fifo_and_used(self):
        for i in range(3):
            reservoir.stock({"title": f"t{i}", "content": "x" * 300}, now=self.now)
        picked = reservoir.fill_gap(2, today=self.now)
        self.assertEqual([p["title"] for p in picked], ["t0", "t1"])
        self.assertEqual(len(reservoir.available(self.now)), 1)
        # 再取只剩 1 条
        self.assertEqual(len(reservoir.fill_gap(5, today=self.now)), 1)
        self.assertEqual(len(reservoir.available(self.now)), 0)

    def test_expire(self):
        reservoir.stock({"title": "old", "content": "x" * 300}, ttl_days=1, now=self.now)
        later = self.now + timedelta(days=3)
        self.assertEqual(reservoir.expire(later), 1)
        self.assertEqual(reservoir.available(later), [])
        # 过期条目不会被 fill_gap 取用
        self.assertEqual(reservoir.fill_gap(1, today=later), [])

    def test_stats(self):
        reservoir.stock({"title": "a", "content": "x" * 300}, now=self.now)
        s = reservoir.stats(self.now)
        self.assertEqual(s["total"], 1)
        self.assertEqual(s["available"], 1)
        self.assertEqual(s["by_status"].get("stocked"), 1)

    def test_accept_gate_rejects_before_marking_used(self):
        """2026-11-05：蓄水池旧条目标题不过闸门 → 留池标 rejected，绝不发出去。"""
        reservoir.stock({"title": "老将还能踢几年？", "content": "x" * 300,
                         "content_type": "人物故事"}, now=self.now)
        reservoir.stock({"title": "皇马3-1巴萨，第94分钟绝杀", "content": "x" * 300,
                         "content_type": "热点球评"}, now=self.now)

        def accept(item):
            bad = item["article"]["title"].endswith("？")
            return (not bad), "标题以疑问收尾"

        picked = reservoir.fill_gap(2, today=self.now, accept=accept)
        self.assertEqual([p["title"] for p in picked], ["皇马3-1巴萨，第94分钟绝杀"])
        items = reservoir._load()["items"]
        rejected = [i for i in items if i.get("status") == "rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["reject_reason"], "标题以疑问收尾")
        self.assertFalse(rejected[0].get("used_at"))
        # 被拒的条目不占配额、也不会被下一批重复重试
        self.assertEqual(reservoir.available(self.now), [])

    def test_accept_gate_exception_is_not_a_pass(self):
        reservoir.stock({"title": "x", "content": "x" * 300}, now=self.now)

        def boom(item):
            raise RuntimeError("闸门炸了")

        self.assertEqual(reservoir.fill_gap(1, today=self.now, accept=boom), [])
        self.assertEqual(reservoir._load()["items"][0]["status"], "rejected")

    def test_accept_gate_fills_remaining_slots_from_later_items(self):
        """拒了第一条要继续往后取，不能因为一条不合格就少补一篇。"""
        reservoir.stock({"title": "坏标题？", "content": "x" * 300}, now=self.now)
        reservoir.stock({"title": "好标题", "content": "x" * 300}, now=self.now)
        picked = reservoir.fill_gap(2, today=self.now,
                                    accept=lambda it: (not it["article"]["title"].endswith("？"),
                                                       "疑问收尾"))
        self.assertEqual([p["title"] for p in picked], ["好标题"])

    def test_want_types_skips_earlier_items_without_consuming(self):
        """data 槽定向补位：跳过前面的人物故事，取到数据对比；被跳过的仍 stocked。

        12-14 根因：池子 FIFO 里 4 人物+1 榜单挡住 3 篇数据对比，data 槽永远补不上。
        """
        for i in range(4):
            reservoir.stock({"title": f"人物{i}", "content": "x" * 300,
                             "content_type": "人物故事"}, now=self.now)
        reservoir.stock({"title": "榜单1", "content": "x" * 300,
                         "content_type": "榜单"}, now=self.now)
        reservoir.stock({"title": "数据A", "content": "x" * 300,
                         "content_type": "数据对比"}, now=self.now)
        picked = reservoir.fill_gap(1, today=self.now, want_types=("数据对比", "排行榜"))
        self.assertEqual([p["title"] for p in picked], ["数据A"])
        items = {it["title"]: it["status"] for it in reservoir._load()["items"]}
        self.assertEqual(items["人物0"], "stocked")   # 类型不符不消耗库存
        self.assertEqual(items["榜单1"], "stocked")
        self.assertEqual(items["数据A"], "used")

    def test_want_types_no_match_returns_empty(self):
        """没有目标类型时如实返回空，不用别的类型凑数。"""
        reservoir.stock({"title": "人物", "content": "x" * 300,
                         "content_type": "人物故事"}, now=self.now)
        self.assertEqual(reservoir.fill_gap(2, today=self.now,
                                            want_types=("数据对比",)), [])
        self.assertEqual(reservoir._load()["items"][0]["status"], "stocked")

    def test_want_types_still_passes_accept_gate(self):
        """定向补位不绕过准入闸门：数据型但标题违规仍被拒。"""
        reservoir.stock({"title": "数据标题？", "content": "x" * 300,
                         "content_type": "数据对比"}, now=self.now)
        picked = reservoir.fill_gap(1, today=self.now, want_types=("数据对比",),
                                    accept=lambda it: (not it["article"]["title"].endswith("？"),
                                                       "疑问收尾"))
        self.assertEqual(picked, [])
        self.assertEqual(reservoir._load()["items"][0]["status"], "rejected")


class TestDataSlotWiring(unittest.TestCase):
    """orchestrator 必须真的把 data 槽降级接到定向补位上（12-14 接线守卫）。

    没有这个守卫，fill_gap 的参数加了但调用处没传，测试照样全绿、线上照旧 58/92 批
    降级——「参数被接收就必须生效」的同类事故。用文本守卫（与 verify_rule_coverage
    H 项一致），不硬造 orchestrator 集成环境。
    """

    def test_orchestrator_passes_want_types_on_data_slot_shortage(self):
        src = (Path(__file__).resolve().parent.parent / "orchestrator.py").read_text(encoding="utf-8")
        self.assertIn('want_types=_DATA_TYPES', src)
        # 判据与 verify_batch_mix._data_slot_degraded 完全同源（都认 "data" 前缀）
        self.assertIn('startswith("data")', src)
        vbm = (Path(__file__).resolve().parent.parent / "scripts" /
               "verify_batch_mix.py").read_text(encoding="utf-8")
        self.assertIn('startswith("data")', vbm)


if __name__ == "__main__":
    unittest.main()
