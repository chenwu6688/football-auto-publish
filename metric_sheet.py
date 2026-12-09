#!/usr/bin/env python3
"""指标口径表读取器 —— `config/metric_sheet.yaml` 的唯一入口（2026-12-09）。

## 为什么要一个模块而不是各处 `yaml.safe_load`

「同一量只一处定义」这条纪律的反面教材就在这个文件里：指标名一旦在
选题 prompt、数据图标题、正文小标题里各写一份，三处迟早对不上
（11-09 那次「板块≠content_type」就是同一类问题）。所以指标名只从
这份配置读，任何地方要指标名都走这里。

## 它不做什么

- **不提供数值**：本模块只统一「这个指标叫什么、算不算成对」，
  数值一律来自素材。拿不到就是拿不到，这里不补默认值。
- **不参与锚点判定**：锚点口径唯一来源是 `title_features.PROCESS_ANCHOR_PATTERNS`。
  本模块只统一「这个指标叫什么」。2026-12-09 起「指标 + A 对 B」算过程锚点
  （`控球率35%-65%`），但**判定在 title_features**（词表内联、基准冻结）；
  在这里加一个指标**不得**被视为放松尺子，两边一致性由
  `verify_title_anchor` 的 A3 项（告警）与单测双向核对。

命令行：
    python3 metric_sheet.py --selftest
"""

from __future__ import annotations

import argparse
from pathlib import Path

import yaml

CFG_PATH = Path(__file__).resolve().parent / "config" / "metric_sheet.yaml"

# 配置读不到时的**空表**，不是默认指标表。
# 为什么不是内置一份兜底指标：兜底表会在配置丢失时悄悄生效，
# 于是「改了配置没生效」和「配置丢了」两种情况看起来一模一样。
_CACHE: dict | None = None


def load(path: Path | str | None = None) -> dict:
    """读配置；读不到返回空结构（调用方据此跳过指标段落，不造假数据）。"""
    global _CACHE
    p = Path(path) if path else CFG_PATH
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {"metrics": [], "quiet_metrics": [], "scope_note": ""}
    if not isinstance(data, dict):
        return {"metrics": [], "quiet_metrics": [], "scope_note": ""}
    data.setdefault("metrics", [])
    data.setdefault("quiet_metrics", [])
    data.setdefault("scope_note", "")
    if path is None:
        _CACHE = data
    return data


def metrics(path: Path | str | None = None) -> list[dict]:
    out = []
    for m in load(path).get("metrics") or []:
        if isinstance(m, dict) and m.get("key") and m.get("name"):
            out.append(m)
    return out


def names(path: Path | str | None = None) -> list[str]:
    """指标标准名（顺序即配置顺序，用来生成 prompt 里的可选指标清单）。"""
    return [m["name"] for m in metrics(path)]


def scope_note(path: Path | str | None = None) -> str:
    """正文口径声明。配置缺失时返回空串 —— 宁可不写，也不瞎写一个来源。"""
    return str(load(path).get("scope_note") or "").strip()


def match(text: str, path: Path | str | None = None) -> list[dict]:
    """从一段文本里认出出现了哪些指标（按别名匹配，长别名优先）。

    只用于「这段素材里到底有哪几个指标」这类判断，不解析数值。
    返回顺序按配置顺序，保证同一段文本每次结果一致。
    """
    low = str(text or "")
    hit: list[dict] = []
    for m in metrics(path):
        aliases = [str(a) for a in (m.get("aliases") or []) if a]
        if m["name"] not in aliases:
            aliases.append(m["name"])
        if any(a in low for a in sorted(aliases, key=len, reverse=True)):
            hit.append(m)
    return hit


def prompt_block(path: Path | str | None = None) -> str:
    """渲染进选题 prompt 的「指标口径」段。

    有两个用途：①让模型用**同一个名字**（控球率不写成球权）；
    ②给出「哪些指标可以成对写、哪些别单独写」的边界。
    配置为空时返回空串（不注入半截提示词）。
    """
    ms = metrics(path)
    if not ms:
        return ""
    pair = [m["name"] for m in ms if m.get("pair")]
    quiet = [str(x) for x in (load(path).get("quiet_metrics") or [])]
    lines = ["## 📐 指标口径（同一个指标只用一个名字）",
             "- 可写成 A 对 B 的指标：" + "、".join(pair)]
    if quiet:
        lines.append("- **不要单独写进标题**（单场看没有解释力，要写先有联赛均值）："
                     + "、".join(quiet))
    lines.append("- 素材里没有的指标不要补，也不要自己换算（射正不等于射门）。")
    return "\n".join(lines)


def selftest() -> list[tuple[str, bool]]:
    cases: list[tuple[str, bool]] = []
    ms = metrics()
    cases.append(("配置能读到指标", len(ms) >= 10))
    cases.append(("指标名唯一", len({m["name"] for m in ms}) == len(ms)))
    cases.append(("key 唯一", len({m["key"] for m in ms}) == len(ms)))
    cases.append(("红牌在表里", "红牌" in names()))
    cases.append(("口径声明非空且不提预测", bool(scope_note()) and "预测" not in scope_note()))
    cases.append(("别名匹配命中控球率",
                  any(m["key"] == "possession" for m in match("主队控球占优，球权在脚"))))
    cases.append(("不出现时返回空", match("今天天气不错") == []))
    cases.append(("prompt 段含成对指标", "控球率" in prompt_block()))
    cases.append(("空配置不注入 prompt", prompt_block("/nonexistent.yaml") == ""))
    return cases


def main() -> int:
    ap = argparse.ArgumentParser(description="指标口径表自检")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if not args.selftest:
        ap.print_help()
        return 0
    bad = 0
    for name, ok in selftest():
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        bad += 0 if ok else 1
    print(f"\n自检 {len(selftest())} 项，失败 {bad} 项")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
