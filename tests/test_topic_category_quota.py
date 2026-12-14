"""topic_category 轴选题配额提示（2026-12-14）。

置因：配比目标写在 config/ratio_config.yaml，但从未进入选题 prompt——
content_type 轴战报 0%、topic_category 轴战报 37%，verify_topic_mix 常年红。
本测试守住三件事：数字派生自 config（不是写死）、注入点真的接上、
提示词里不含可照抄的负例（「示例即模板」纪律）。
"""

import importlib
from pathlib import Path

import orchestrator as o

ROOT = Path(__file__).resolve().parent.parent


def _fresh_orchestrator(monkeypatch, ratio_text: str):
    """用临时 ratio_config 重新加载函数验证数字派生，不污染真实模块状态。"""
    import yaml
    cfg = yaml.safe_load(ratio_text)
    monkeypatch.setattr(o.yaml, "safe_load", lambda *a, **k: cfg)
    return o.load_topic_category_quota()


def test_quota_numbers_come_from_config(monkeypatch):
    """改 config 的目标占比，提示块里的数字必须跟着变（不是写死的 10/30）。"""
    text = """
选题类型配比:
  转会官宣: 42
  中国足球: 11
  冲突舆情: 7
  未分类: 5
  战报比分: 3
"""
    block = _fresh_orchestrator(monkeypatch, text)
    assert "战报比分≈3%" in block
    assert "转会官宣≈42%" in block
    assert "中国足球≈11%" in block
    assert "战报比分≈10%" not in block      # 没被写死的老数字


def test_single_batch_cap_from_config(monkeypatch):
    """单批上限从 topic_category.yaml 的 单批软上限 派生。"""
    # safe_load 收到的是 read_text() 的文本，不是路径——按文本内容区分两份 config
    def fake_load(text, *a, **k):
        if "选题类型配比" in text:
            return {"选题类型配比": {"战报比分": 10, "转会官宣": 30}}
        if "单批软上限" in text:
            return {"单批软上限": {"战报比分": 2}}
        return {}
    monkeypatch.setattr(o.yaml, "safe_load", fake_load)
    block = o.load_topic_category_quota()
    assert "每批最多 2 篇" in block


def test_soft_gate_wording_no_hard_ban():
    """必须明说是流量优化软目标，不许写成硬性禁发（0 篇批次是事故）。"""
    block = o.load_topic_category_quota()
    assert "不是硬性禁发" in block
    assert "不臆造" in block


def test_no_copyable_negative_example():
    """提示块里不许出现可照抄的具体标题负例（示例即模板纪律）。"""
    block = o.load_topic_category_quota()
    # 只允许类型名/占比/规则描述，不出现「标题示例 / 反例 / 比如：」这类可抄句式
    for bad in ("示例：", "反例：", "比如：「", "标题示例"):
        assert bad not in block


def test_injection_wired_into_topic_selector():
    """prompt 注入点必须真的接上，否则函数写了也白写（参数被接收就必须生效）。"""
    src = (ROOT / "orchestrator.py").read_text(encoding="utf-8")
    assert "_quota_block = load_topic_category_quota()" in src
    assert "topic_selector_prompt + \"\\n\\n\" + _quota_block" in src


def test_config_is_single_source():
    """config 里目标表确实存在且与验收线目标一致（战报10/转会30）。"""
    import yaml
    cfg = yaml.safe_load((ROOT / "config" / "ratio_config.yaml").read_text(encoding="utf-8"))
    pct = cfg["选题类型配比"]
    assert int(pct["战报比分"]) == 10
    assert int(pct["转会官宣"]) == 30
