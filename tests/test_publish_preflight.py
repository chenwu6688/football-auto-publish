#!/usr/bin/env python3
"""站内查重闸门（preflight_duplicate_check）单测。

2026-12-14 信用分 55 事故的根源修复：同一篇稿被「发布→删→重发」多轮，
头条按次审核按次扣分（官方规则：发布过一次后再发相同/实质性相似作品、
删除重发，认定违规）。本文件钉住三件事：
  ① 规范化同题（已发布或草稿）必须拦，reason 点名 pgc_id；
  ② 标题相似度 ≥ _TITLE_SIM_RATIO 必须拦（72h 站内相似内容同样扣分）；
  ③ 站内列表不可查时降级放行（校验器不可用不阻断发布），reason 留降级证据。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import publisher  # noqa: E402


class _FakePage:
    """最小 page 桩：只提供 preflight 用得到的 context.cookies()。"""

    def __init__(self, cookies=None):
        self.context = type("Ctx", (), {"cookies": cookies or []})()

    def wait_for_timeout(self, _ms):
        pass


def _patch_list(monkeypatch, articles):
    monkeypatch.setattr(publisher, "_platform_article_list",
                        lambda page, count=50: articles)


def test_normalize_title_strips_punct_and_space():
    assert publisher._normalize_title("梅西 8座金球，压C罗5座！") == "梅西8座金球压c罗5座"
    assert publisher._normalize_title("") == ""
    print("  PASS test_normalize_title_strips_punct_and_space")


def test_blocks_same_title_published(monkeypatch):
    _patch_list(monkeypatch, [
        {"pgc_id": "111", "title": "梅西8座金球压C罗5座，34岁美洲杯后才补上落差",
         "status": 3},
    ])
    ok, reason = publisher.preflight_duplicate_check(
        _FakePage(), "梅西8座金球压C罗5座，34岁美洲杯后才补上落差")
    assert not ok
    assert "111" in reason and "status=3" in reason
    print("  PASS test_blocks_same_title_published")


def test_blocks_same_title_draft(monkeypatch):
    """草稿也算：再发布一次就是第二个实例（今天的扣分循环起点）。"""
    _patch_list(monkeypatch, [
        {"pgc_id": "222", "title": "罗纳尔多2002年8球封王，如今发福慢走让人鼻酸",
         "status": 1},
    ])
    ok, reason = publisher.preflight_duplicate_check(
        _FakePage(), "罗纳尔多2002年8球封王，如今发福慢走让人鼻酸")
    assert not ok
    assert "222" in reason and "status=1" in reason
    print("  PASS test_blocks_same_title_draft")


def test_blocks_high_similarity_title(monkeypatch):
    """同题不同字：相似度超阈同样拦（72h 站内相似内容）。"""
    _patch_list(monkeypatch, [
        {"pgc_id": "333", "title": "梅西8座金球压C罗5座，34岁美洲杯后才补上落差",
         "status": 3},
    ])
    ok, reason = publisher.preflight_duplicate_check(
        _FakePage(), "梅西8座金球压C罗5座，34岁美洲杯后才补上落差不小")
    assert not ok
    assert "333" in reason
    print("  PASS test_blocks_high_similarity_title")


def test_allows_different_topic(monkeypatch):
    _patch_list(monkeypatch, [
        {"pgc_id": "444", "title": "第2分钟破门，尤文5-1贝尔谢巴夏普尔", "status": 3},
        {"pgc_id": "445", "title": "C罗5次世界杯进球后，历史射手榜仍差梅西一截",
         "status": 3},
    ])
    ok, reason = publisher.preflight_duplicate_check(
        _FakePage(), "皇马大巴撞墙 vs 伦敦酒店倒车，发布会推迟")
    assert ok, reason
    print("  PASS test_allows_different_topic")


def test_degrades_open_when_list_unreachable(monkeypatch):
    """列表拉不到 → 降级放行，但 reason 必须写明降级（留证不装死）。"""
    _patch_list(monkeypatch, [])
    ok, reason = publisher.preflight_duplicate_check(_FakePage(), "任意标题")
    assert ok
    assert "降级" in reason
    print("  PASS test_degrades_open_when_list_unreachable")


def test_skipped_duplicate_in_status_keys():
    """新状态必须登记进 STATUS_KEYS，否则台账恒等式（I1）永远破。"""
    assert "skipped_duplicate" in publisher.ledger_funnel.STATUS_KEYS
    counts = {"published": 1, "failed": 0, "skipped_prediction": 0,
              "skipped_already_published": 0, "skipped_duplicate": 2}
    ident = publisher.ledger_funnel.identity(counts, 3)
    assert ident["records_identity_ok"] and ident["unaccounted_status"] == 0
    print("  PASS test_skipped_duplicate_in_status_keys")


def test_publish_all_counts_skipped_duplicate():
    """write_publish_ledger 的 counts 必须带上 skipped_duplicate 字段。

    台账隔离纪律：AUDIT_DIR/OUTPUT_BASE 指到 tempfile，绝不碰 data/audit。
    """
    import tempfile
    import json as _json
    from publisher import write_publish_ledger, AUDIT_DIR, OUTPUT_BASE
    old_audit, old_out = AUDIT_DIR, OUTPUT_BASE
    tmp = Path(tempfile.mkdtemp())
    publisher.AUDIT_DIR = tmp / "audit"
    publisher.OUTPUT_BASE = tmp / "output"
    try:
        records = [
            {"status": "skipped_duplicate", "title": "同题稿A", "slug": "a",
             "batch_name": "午间", "platform_id": "", "reason": "站内已存在同题作品"},
            {"status": "published", "title": "新稿B", "slug": "b",
             "batch_name": "午间", "platform_id": "999", "images": 3, "reason": ""},
        ]
        p = write_publish_ledger("2026-12-14", records, batch_filter="noon")
        day = _json.loads(p.read_text(encoding="utf-8"))
        assert day["counts"]["skipped_duplicate"] == 1
        assert day["counts"]["published"] == 1
        assert day["counts"]["total"] == 2
    finally:
        publisher.AUDIT_DIR, publisher.OUTPUT_BASE = old_audit, old_out
    print("  PASS test_publish_all_counts_skipped_duplicate")
