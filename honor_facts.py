"""荣誉事实校验：蓄水池备货/转正的时效性荣誉数字对账（2026-12-14 事故）。

事故：备货稿《梅西7座金球压C罗5座，34岁美洲杯后才补上落差》经蓄水池转正直发
头条——梅西 2023-10 已拿下第 8 座金球，美洲杯有 2 座（2021、2024）。备货是
LLM 用过时知识写的，入库与转正两道闸门只查标题与话术，荣誉数字一路绿灯。
用户红线：**不能胡乱臆造**。

设计口径（与「信号/事实只作输入」硬纪律同源）：
- 事实唯一来源 ``config/honor_facts.yaml``，每格带人工核对来源，as_of 标口径截止日；
- 只拦「写了具体数字且与事实表不一致」的句子；不写数字、历史事件叙述
  （「第7次金球」= 指他拿第 7 座那一年）、差值表述（「少了一座」「差3球」）
  一律放行——**宁可漏报，不可错杀**；
- 归属判定用「同句内最近的球员别名」，跨句不归属；表里没有的球员/荣誉不校验。

三处共用：``reservoir.stock``（入库拒收）、``reservoir.fill_gap``（转正拒收）、
验收复盘（人工对账）。
"""
from __future__ import annotations

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
FACTS_PATH = PROJECT_ROOT / "config" / "honor_facts.yaml"

# 句内切分：正文按这些符号断句后再做「别名-数字-荣誉」归属
_SENT_SPLIT = re.compile(r"[。！？!?\n；;]+")

# 中文数字归一化（只支持荣誉总数常见量级 0-10）
_CN_NUM = {"零": 0, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

# 荣誉关键词 → 数字出现的写法。捕获组 1 = 数字（阿拉伯或中文）。
# 模式刻意保守：只认「数字紧跟荣誉词」的形态，松散表述宁可放过。
_HONOR_PATTERNS: dict[str, list[re.Pattern]] = {
    "金球奖": [
        re.compile(r"([0-9一二两三四五六七八九十]+)\s*座(?:个)?金球奖?"),
        re.compile(r"([0-9一二两三四五六七八九十]+)\s*次金球奖?"),
        re.compile(r"金球奖?\s*([0-9一二两三四五六七八九十]+)\s*座"),
    ],
    "欧冠冠军": [
        # 只认「数字紧邻欧冠」的形态。2026-12-14 教训：曾用「欧冠…{0,8}字…数字」
        # 的松散窗口，把《C罗梅西18年5座欧冠与8次金球落差》里梅西的金球数错配给
        # 欧冠、误杀全对稿。归属窗口跨荣誉词必错——宁可漏报，不可错杀。
        re.compile(r"([0-9一两二三四五六七八九十]+)\s*座欧冠"),
        re.compile(r"欧冠冠军\s*([0-9一两二三四五六七八九十]+)\s*(?:座|冠|次)"),
    ],
    "世界杯冠军": [
        re.compile(r"世界杯冠军\s*([0-9一两二三四五六七八九十]+)\s*座"),
        re.compile(r"([0-9一两二三四五六七八九十]+)\s*座世界杯冠军"),
    ],
    "美洲杯": [
        re.compile(r"美洲杯(?:冠军)?\s*([0-9一两二三四五六七八九十]+)\s*座"),
        re.compile(r"([0-9一两二三四五六七八九十]+)\s*座(?:个)?美洲杯"),
    ],
    "欧洲杯": [
        re.compile(r"欧洲杯(?:冠军)?\s*([0-9一两二三四五六七八九十]+)\s*座"),
        re.compile(r"([0-9一两二三四五六七八九十]+)\s*座(?:个)?欧洲杯"),
    ],
}

# 数字前缀若命中这些语境词，是差值/序数叙述而非总数，放行
_RELAX_PREFIX = re.compile(r"(第|少了?|差|缺|仅|只|再|又|还|追|拼|冲)$")


def _to_int(token: str) -> int | None:
    token = token.strip()
    if token.isdigit():
        return int(token)
    if len(token) == 1 and token in _CN_NUM:
        return _CN_NUM[token]
    return None


def load_facts(path: Path | str | None = None) -> dict:
    """读荣誉事实表。返回 {alias: {honor: count}}；文件缺失/坏表返回空 dict（放行）。"""
    p = Path(path) if path else FACTS_PATH
    try:
        import yaml
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    out: dict[str, dict[str, int]] = {}
    for _name, spec in (raw.get("players") or {}).items():
        honors = {str(k): int(v) for k, v in (spec.get("honors") or {}).items()
                  if isinstance(v, (int, float))}
        for alias in ([_name] + list(spec.get("aliases") or [])):
            out[str(alias)] = honors
    out["_as_of"] = str(raw.get("as_of") or "")   # 供 violation 文案标注口径截止日
    return out


def check_text(text: str, facts: dict | None = None) -> list[str]:
    """扫正文/标题，返回与事实表冲突的表述列表（空 = 通过）。"""
    if not (text or "").strip():
        return []
    facts = facts if facts is not None else load_facts()
    if not facts:
        return []
    violations: list[str] = []
    reported: set[tuple[str, str]] = set()       # 同句同 (球员,荣誉) 只报一次
    for sent in _SENT_SPLIT.split(text):
        if not sent:
            continue
        present = {alias: sent.find(alias) for alias in facts if not alias.startswith("_") and alias in sent}
        if not present:
            continue
        for honor, patterns in _HONOR_PATTERNS.items():
            for pat in patterns:
                for m in pat.finditer(sent):
                    num = _to_int(m.group(1))
                    if num is None:
                        continue
                    # 序数/差值叙述放行：数字前的紧邻语境词
                    prefix = sent[max(0, m.start(1) - 1):m.start(1)]
                    if prefix and _RELAX_PREFIX.search(prefix):
                        continue
                    # 归属：数字位置之前最近的别名（无归属不判）
                    before = [(pos, alias) for alias, pos in present.items()
                              if pos >= 0 and pos < m.start()]
                    if not before:
                        continue
                    _, alias = max(before, key=lambda x: x[0])
                    if (alias, honor) in reported:
                        break
                    # 一致性放行（2026-12-14 二次教训）：《C罗梅西18年5座欧冠与8次金球
                    # 落差》里「5座欧冠」按最近别名会错配给梅西（4）——多人同句时归属
                    # 天然歧义。数字只要与句内**任一**在场球员的事实相符就放行；
                    # 与所有在场球员都不符（如 7 座金球）才拦。宁可漏报，不可错杀。
                    if any(facts.get(a, {}).get(honor) == num for a in present):
                        continue
                    expected = facts.get(alias, {}).get(honor)
                    if expected is None:
                        continue
                    violations.append(
                        f"{alias}「{m.group(0)[:14]}」≠事实表{honor}{expected}"
                        f"（截至{facts.get('_as_of', '')}）")
                    reported.add((alias, honor))
                    break
    return violations


def check_article(article: dict, facts: dict | None = None) -> tuple[bool, str]:
    """蓄水池入库/转正的统一入口：标题+正文一起扫。返回 (ok, reason)。"""
    facts = facts if facts is not None else load_facts()
    if not facts:
        return True, ""                          # 表不可用=降级放行，不阻断生产
    text = f"{article.get('title', '')}\n{article.get('content', '')}"
    hits = check_text(text, facts)
    if not hits:
        return True, ""
    return False, "荣誉事实对账未过：" + "；".join(hits[:3])
