#!/usr/bin/env python3
"""发布冻结闸门（publish_freeze）单测。

12-14 信用分 55 事故：停发养分至信用分回 100。本文件钉住：
  ① frozen=true 且未人工确认解冻 → 拦，reason 含恢复条件；
  ② frozen=false → 放行；
  ③ resume_confirmed=true 且今天 ≥ resume_not_before → 放行（解冻窗口）；
  ④ confirmed=true 但未到 resume_not_before → 仍拦（提前解冻无效）；
  ⑤ 配置缺失 → fail-open 放行但 reason 写明降级（不许静默）；
  ⑥ 平铺解析器：引号/行内注释/bool/int。
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import publish_freeze  # noqa: E402


def _write(text: str) -> Path:
    f = Path(tempfile.mkdtemp()) / "freeze.yaml"
    f.write_text(text, encoding="utf-8")
    return f


def test_frozen_blocks_with_resume_instructions():
    p = _write(
        "frozen: true\n"
        'reason: "信用分 55，停发养分"\n'
        'frozen_at: "2026-12-14"\n'
        'resume_not_before: "2027-02-01"\n'
        "resume_requires_credit_score: 100\n"
        "resume_confirmed: false\n")
    hit, why = publish_freeze.blocked(today="2026-12-20", path=p)
    assert hit
    assert "信用分 55" in why and "2027-02-01" in why and "100" in why
    print("  PASS test_frozen_blocks_with_resume_instructions")


def test_not_frozen_passes():
    p = _write("frozen: false\nreason: x\n")
    hit, why = publish_freeze.blocked(today="2026-12-20", path=p)
    assert not hit and why == ""
    print("  PASS test_not_frozen_passes")


def test_resume_window_passes_after_date():
    p = _write('frozen: true\nresume_not_before: "2027-02-01"\n'
               "resume_confirmed: true\n")
    hit, _ = publish_freeze.blocked(today="2027-02-03", path=p)
    assert not hit
    print("  PASS test_resume_window_passes_after_date")


def test_resume_confirmed_before_date_still_blocks():
    p = _write('frozen: true\nresume_not_before: "2027-02-01"\n'
               "resume_confirmed: true\n")
    hit, _ = publish_freeze.blocked(today="2027-01-15", path=p)
    assert hit
    print("  PASS test_resume_confirmed_before_date_still_blocks")


def test_missing_file_fails_open_with_evidence():
    hit, why = publish_freeze.blocked(
        today="2026-12-20", path=Path(tempfile.mkdtemp()) / "nope.yaml")
    assert not hit and "不可读" in why and "按未冻结继续" in why
    print("  PASS test_missing_file_fails_open_with_evidence")


def test_flat_parser_handles_quotes_comments_types():
    p = _write(
        "# 注释行\n"
        "frozen: true\n"
        'reason: "带 # 井号的理由"   # 行内注释\n'
        "count: 42\n"
        'name: \'单引号\'\n')
    d = publish_freeze._parse_flat(p.read_text(encoding="utf-8"))
    assert d["frozen"] is True
    assert d["reason"] == "带 # 井号的理由"
    assert d["count"] == 42
    assert d["name"] == "单引号"
    print("  PASS test_flat_parser_handles_quotes_comments_types")


def test_real_freeze_config_is_active():
    """仓库内现行配置必须处于冻结态——停发养分期的保险丝。"""
    hit, _ = publish_freeze.blocked()
    assert hit
    print("  PASS test_real_freeze_config_is_active")
