#!/usr/bin/env python3
"""标题锚点验收（P0-1，2026-11-01 头部账号对标）。

病根与口径全部来自 ``docs/benchmark/2026-11-01-头部账号对标与综合改进计划.md``：

    账号            粉丝    中位阅读  过千率  锚点覆盖  疑问句
    英超那些事     15.0万    5,526    100%   35.7%     0%
    我爱英超       10.3万    1,090     56%   13.1%    20.2%
    西甲二人转     23.0万       77     10%    7.2%     8.4%
    我方（~0 粉）      —          8      0%    2.6%    85.5%

本脚本把「标题改没改」变成可验收的硬项：

  A. 词表与自检（硬项）—— 锚点词表非空、title_features/title_gate 自检全过、
     配置声明的类别与代码里的类别**一一对应**（防两处口径漂移）
  A2. 尺子基准冻结（硬项，2026-12-09 立）—— 冻结语料（头部 181 条）的指纹/命中篇数/
     分类计数必须与冻结值一致；一致时目标值由头部最优账号派生。**词表每加一类都会让
     覆盖率更易达标**，不冻结基准就等于「补规则顺便降标准」，而报告里看不出区别。
  A3. 指标表与锚点口径一致（**告警**）—— 「指标+双值」用的指标名内联在
     title_features（尺子要可冻结），可能与 config/metric_sheet.yaml 分叉，只提示不阻断
  B. 事实层能提供锚点（硬项）—— 锚点不能靠模型编。事实卡必须能给出「第几分钟」，
     否则生成侧只能写空泛标题。用合成战报 topic 跑纯函数验证，不需要网络
  C. 锚点覆盖率（硬项，**三态**）—— 生效日后近 7 天成稿锚点覆盖率 ≥ 派生目标
     （当前 45% = ceil(头部最优 42.9% ÷ 5) × 5，同一条规则复现过 11-01 的 40%）。
     样本 <5 篇 → `ok=None`「未判定」，**既不算通过也不算失败**（改造首日没样本，判＝假警）；
     5~9 篇 → 照判但标「样本偏薄」，结论只用于看趋势；
     生效日累计 ≥30 篇且从未达标 → 直接 FAIL（堵「永远样本不足」的自我豁免）。
  D. 疑问收尾限额（硬项）—— 生效日后 14 天窗口内疑问收尾 ≤2 篇
  E. 已接入生成侧（硬项）—— 两个评分器都真的调用 title_gate、存在「只重写标题」
     的 repick_title、且 prompt 里已经不再硬性要求「以疑问收尾」。
     只看代码里有没有 ≠ 真的生效，10-25 那次「预测稿靠字段缺失挡发布」就是教训

生效日 ``TITLE_SINCE``：拿改造前的稿判新规则等于永远 FAIL，闸门就成了噪音
（同 content_mix.MIX_SINCE 的处理）。此日之前的成稿只作基线展示，不进判定。

产出 ``data/audit/title_anchor_<date>.md`` + ``title_anchor_latest.json``；硬项 FAIL 退出码 1。

用法：python3 scripts/verify_title_anchor.py [--days 7] [--quiet]
"""

import argparse
import hashlib
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import title_features  # noqa: E402
import title_gate  # noqa: E402

AUDIT_DIR = PROJECT_ROOT / "data" / "audit"
OUTPUT_DIR = PROJECT_ROOT / "output"
ORCHESTRATOR = PROJECT_ROOT / "orchestrator.py"
FROZEN_CORPUS_DIR = AUDIT_DIR / "benchmark_raw"
CST = timezone(timedelta(hours=8))

# 改造生效日：从这一天起生成的成稿才按新口径验收（此前的稿是旧公式产物）。
TITLE_SINCE = "2026-11-02"

# 疑问收尾限额的判定生效日——第三次后移，每次都有具体机制补齐，不是「红了就推」：
#   11-02 → 11-05：11-02~11-04 那 3 篇是从**根本没接限额的生成路径**漏出去的
#                  （紧急球评/预测稿没传 recent_titles；兜底放行不复判），11-04 补齐。
#   11-05 → 11-11：11-05 那 2 篇是蓄水池旧稿转正（标题写在 10 月），11-05 补了
#                  转正准入；11-09 那 1 篇是**出口从未复核**——生成侧 4 处 check
#                  是按通道接的，漏一条通道就漏一篇，而 save_articles_local
#                  （所有通道唯一汇聚点）此前根本没有 title_gate 判定，
#                  metadata 里的 title_gate.pass 还是「不传 recent_titles」的裸分。
#                  11-11 补了出口复核 + 限额用量落 metadata，此后不再后移。
# 旧样本在报告里单列留证——不删、不藏，也不让它们把新链路永远判红。
# 唯一权威在 title_gate.EXPORT_GATE_SINCE（verify_publish_gate 也从那里取）。
# 同一生效日写两处必然只改一处 —— 这条纪律 10-24 已经用一次熔断换过。
QUESTION_CAP_SINCE = title_gate.EXPORT_GATE_SINCE

# ---------------------------------------------------------------- 尺子基准冻结
# 锚点是**尺子**：每往词表里加一类，覆盖率这个数字都会变得更容易达标。
# 若基准不冻结，「补规则」就等于「降标准」，而日报上两者长得一模一样。
#
# 2026-12-09 纳入「指标+双值」时，第一次把基准冻成**可复算的指纹**：
#   · 语料：`data/audit/benchmark_raw/*.txt`（三账号 181 条图文，unit=阅读）；
#   · 指纹：标题排序后 sha1 —— 语料换了必须先重新冻结，不能拿旧数字硬比；
#   · 计数：命中篇数 + 分类计数 —— 词表一改这里就对不上，判定转红。
# 来源与前后对照：docs/audit/2026-12-09-锚点口径纳入指标双值.md
FROZEN_AT = "2026-12-09"
FROZEN_HEAD_N = 181
FROZEN_HEAD_SHA1 = "461da6e101b4d3d4d692fb2648d2c8c3e287189a"
FROZEN_HEAD_ANCHORS = 28            # 28/181 = 15.5%
FROZEN_HEAD_ANCHOR_KINDS = {
    "N分钟N球": 1, "N轮不胜/连败": 3, "伤退/赛季报销": 3, "积分/分差": 5,
    "第N分钟": 3, "红牌/罚下": 6, "补时/读秒": 3, "让球逆转": 1,
    "连丢/连进N球": 1, "追平/逆转": 6, "退场/离场": 4, "门将扑救": 1,
}
# 头部最优账号（对标对象，中位阅读 5,526，锚点覆盖全账号最高）
HEAD_BEST_ACCOUNT = "英超那些事"
FROZEN_HEAD_BEST = {"n": 14, "anchors": 6, "coverage": 42.9}

# 「指标+双值」单条规则在冻结语料上的命中数 = 0。
#
# 为什么单独冻这一个数字：它被并进 `anchor_kinds` 后，「整体 28 篇」这个总数**看不出**
# 它是否被悄悄放宽（放宽到能认单值陈述时，总数会涨，但如果同时删了别的词就会互相抵消）。
# 冻结语料里有 5 条标题含指标名（`25次丢球权` / `15次射正` / `10次扑救`…），
# 全部是**值在名前或单值陈述**，所以「命中 0」是个有料的负数，不是空集碰巧。
FROZEN_METRIC_PAIR_HITS = 0
FROZEN_METRIC_WORD_TITLES = 5      # 参照值：语料里含指标名的条数（只展示，不断言）

# 目标锚点覆盖率 = 头部最优账号覆盖率**向上取最近 5 的倍数**。
#
# 这条派生规则能复现历史值，所以不是拍脑袋：11-01 测得英超那些事 35.7%，
# ceil(35.7/5)×5 = 40 —— 当时的 40% 正是这么来的；今天同一把尺子下它升到 42.9%
# （11-03/11-11/12-09 三次补词表各多认了一篇），同一规则自然给出 45。
#
# **不许改成「我方当前通过率 + N」**：我方是被改造对象，通过率随供给侧注入上涨，
# 拿它当基准会把改造成功反过来判成「尺子做紧」（11-23 起真红过一次）。
TARGET_ANCHOR_COVERAGE = float(math.ceil(FROZEN_HEAD_BEST["coverage"] / 5) * 5)
# 疑问收尾限额（计划 P0-1 第 3 条原文：任意 14 天内 ≤2 篇）
MAX_QUESTION_PER_WINDOW = 2
# 样本下限：少于这个数就**不下结论**（不是「判通过」——见 check_anchor_coverage 的三态）
MIN_SAMPLE = 5
# 低于此数仍判，但结论标「样本偏薄」：n=5 时 40% 目标对应「至少 2 篇」，
# 单篇翻转 20 个百分点；若真实达标率恰好 40%，n=5 仍有 0.6^5≈7.8% 概率零命中被判失败，
# n=10 降到 0.6%。所以 n<10 的结论只用于看趋势，不用于下判断。
ROBUST_SAMPLE = 10
# 累计硬线：生效日起累计样本达此数、且**从未达标过一次** → 直接 FAIL。
# 这条是为了堵住「窗口内永远样本不足 → 永久豁免」的自我豁免路径。
# 依据：3.9 篇/天 × 7 天 ≈ 27 篇，30 篇即「至少跑满一周还没达标」。
CUM_MIN_SAMPLE = 30


def _today() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d")


def _window(days: int, since_str: str | None = None):
    """返回 (since, until)；若生效日还没到（since > today）返回 None。

    直接拿 max(生效日, 窗口起点) 会在生效日尚未到时算出一个**倒置窗口**
    （2026-11-02 ~ 2026-11-01），报告里读起来像 bug，判定也必然空转。
    """
    today = datetime.now(CST).date()
    start = today - timedelta(days=days - 1)
    since = max(datetime.strptime(since_str or TITLE_SINCE, "%Y-%m-%d").date(), start)
    if since > today:
        return None
    return since.strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")


def check_wordlist() -> dict:
    """A. 词表非空、自检全过、配置与代码口径一致。"""
    detail, ok = [], True

    n_kinds = len(title_features.PROCESS_ANCHOR_PATTERNS)
    if n_kinds < 10:
        ok = False
        detail.append(f"❌ 锚点类别只有 {n_kinds} 类（应 ≥10；头部靠过程反常制造点开理由）")
    else:
        detail.append(f"✅ 锚点类别 {n_kinds} 类")

    for name, cases in (("title_features", title_features.selftest()),
                        ("title_gate", title_gate.selftest())):
        bad = [n for n, good in cases if not good]
        if bad:
            ok = False
            detail.append(f"❌ {name} 自检 {len(bad)} 项未过：" + "；".join(bad[:3]))
        else:
            detail.append(f"✅ {name} 自检 {len(cases)} 项全过")

    declared = set(title_gate.anchors_declared())
    available = set(title_gate.available_anchor_kinds())
    missing = available - declared
    extra = declared - available
    if missing:
        ok = False
        detail.append(f"❌ 配置未声明但代码里有的类别：{'、'.join(sorted(missing))}")
    if extra:
        ok = False
        detail.append(f"❌ 配置声明了但代码里没有的类别（已失效）：{'、'.join(sorted(extra))}")
    if not missing and not extra:
        detail.append(f"✅ config 与代码类别一一对应（{len(declared)} 类）")

    # 负向验证：词表清空后「锚点可识别」必须失败——否则说明判定走的是别的路径
    _orig = title_features.PROCESS_ANCHOR_PATTERNS
    title_features.PROCESS_ANCHOR_PATTERNS = ()
    try:
        emptied = title_gate.has_anchor("第94分钟丢球遭读秒绝杀")
    finally:
        title_features.PROCESS_ANCHOR_PATTERNS = _orig
    if emptied:
        ok = False
        detail.append("❌ 负向验证失败：清空词表后仍判为「有锚点」，判定不可信")
    else:
        detail.append("✅ 负向验证：清空词表 → 锚点判定失败（说明判定真的在读词表）")

    return {"item": "锚点词表与自检", "ok": ok, "detail": detail}


def _head_corpus() -> tuple[list[str], dict[str, list[str]]]:
    """读冻结语料（头部三账号图文标题，unit=阅读）。抽不到就返回空，不编。

    `benchmark_peers` 在 scripts/ 下：命令行跑时 sys.path[0] 就是它，
    但被 importlib 加载（测试）时不是 —— 所以这里显式补一下，
    否则「读不到语料」会被误当成「语料为空」，判定一路 pending。
    """
    sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
    import benchmark_peers as bp

    per: dict[str, list[str]] = {}
    for f in sorted(FROZEN_CORPUS_DIR.glob("*.txt")):
        try:
            rows = bp.parse_home_text(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        per[f.stem] = [str(r.get("title") or "") for r in rows
                       if r.get("unit") == "阅读" and (r.get("title") or "").strip()]
    titles = [t for ts in per.values() for t in ts]
    return titles, per


def check_ruler_frozen() -> dict:
    """A2. 尺子基准冻结（硬项）—— 同语料、同计数；变了就必须重新校准。

    为什么必须硬：锚点覆盖率是「≥目标值」的达标型指标，词表每加一类都会让这个数字
    变容易。「加一条规则 + 什么都不说」在报告里看起来和「标题真的变好了」完全一样。
    所以把**语料指纹 + 命中篇数 + 分类计数**一起冻住：
      · 语料换了（篇数/sha1 变）→ 先重新冻结，不许拿旧数字硬比；
      · 命中数变了（同一份语料）→ 尺子动了，必须走「重新校准 + 更新冻结值 + 记录来源」。
    这条检查的失败**不代表改坏了**，只代表「还没走流程」。
    """
    try:
        titles, per = _head_corpus()
    except Exception as e:                                   # pragma: no cover
        return {"item": "尺子基准冻结", "ok": None, "pending": True,
                "detail": [f"⏸ 读不到冻结语料（{e}）—— 未判定（非通过）"]}
    if not titles:
        return {"item": "尺子基准冻结", "ok": None, "pending": True,
                "detail": [f"⏸ 冻结语料为空（{FROZEN_CORPUS_DIR}）—— 未判定（非通过）"]}

    sha = hashlib.sha1("\n".join(sorted(titles)).encode("utf-8")).hexdigest()
    cov = title_gate.coverage(titles)
    anchors = cov["anchors"] or 0
    detail, ok = [], True

    if len(titles) != FROZEN_HEAD_N or sha != FROZEN_HEAD_SHA1:
        ok = False
        detail.append(f"❌ 冻结语料变了：{len(titles)} 篇 / sha1 {sha[:12]}…，"
                      f"冻结值 {FROZEN_HEAD_N} 篇 / {FROZEN_HEAD_SHA1[:12]}… —— "
                      f"语料更新后必须重新冻结，否则「尺子有没有变」无从判断")
    else:
        detail.append(f"✅ 语料指纹一致（{FROZEN_HEAD_N} 篇 / sha1 {sha[:12]}…，"
                      f"冻结于 {FROZEN_AT}）")

    if anchors != FROZEN_HEAD_ANCHORS:
        ok = False
        detail.append(f"❌ 尺子漂移：同一份语料命中 {anchors} 篇（{cov['anchor_coverage']}%），"
                      f"冻结值 {FROZEN_HEAD_ANCHORS} 篇 —— 词表改动必须走"
                      f"「重新校准 → 更新 FROZEN_HEAD_* → docs/audit 记录来源」")
    else:
        detail.append(f"✅ 命中篇数与冻结值一致（{anchors}/{len(titles)} = "
                      f"{cov['anchor_coverage']}%）")

    got = dict(cov["anchor_kinds"] or {})
    added = sorted(set(got) - set(FROZEN_HEAD_ANCHOR_KINDS))
    removed = sorted(set(FROZEN_HEAD_ANCHOR_KINDS) - set(got))
    changed = sorted(k for k in set(got) & set(FROZEN_HEAD_ANCHOR_KINDS)
                     if got[k] != FROZEN_HEAD_ANCHOR_KINDS[k])
    if added or removed or changed:
        ok = False
        bits = []
        if added:
            bits.append("新增命中 " + "、".join(f"{k}×{got[k]}" for k in added))
        if removed:
            bits.append("不再命中 " + "、".join(removed))
        if changed:
            bits.append("计数变化 " + "、".join(
                f"{k} {FROZEN_HEAD_ANCHOR_KINDS[k]}→{got[k]}" for k in changed))
        detail.append("❌ 分类计数与冻结值不一致：" + "；".join(bits))
    else:
        detail.append(f"✅ 分类计数一致（{len(FROZEN_HEAD_ANCHOR_KINDS)} 类）")

    # 单条规则的负向指纹：「指标+双值」不许在冻结语料上认单值陈述
    _pat = dict(title_features.PROCESS_ANCHOR_PATTERNS).get("指标+双值")
    _tok = re.compile("|".join(title_features._METRIC_TOKENS))
    word_titles = sum(1 for t in titles if _tok.search(t))
    pair_hits = sum(1 for t in titles if _pat and re.search(_pat, t))
    if pair_hits != FROZEN_METRIC_PAIR_HITS:
        ok = False
        detail.append(f"❌「指标+双值」在冻结语料上命中 {pair_hits} 篇（冻结值 "
                      f"{FROZEN_METRIC_PAIR_HITS}）：语料里含指标名的 {word_titles} 篇全是"
                      f"「值在名前/单值」，被认出来说明规则放宽到不要求 A 对 B 了")
    else:
        detail.append(f"✅「指标+双值」负向指纹一致：语料含指标名 {word_titles} 篇"
                      f"（参照值 {FROZEN_METRIC_WORD_TITLES}），命中 "
                      f"{pair_hits} 篇（冻结值 {FROZEN_METRIC_PAIR_HITS}）")

    best = per.get(HEAD_BEST_ACCOUNT) or []
    if best:
        bc = title_gate.coverage(best)
        cur = bc["anchor_coverage"]
        if (bc["n"], bc["anchors"]) != (FROZEN_HEAD_BEST["n"], FROZEN_HEAD_BEST["anchors"]):
            ok = False
            detail.append(f"❌ 头部最优账号（{HEAD_BEST_ACCOUNT}）覆盖变了："
                          f"{bc['anchors']}/{bc['n']} = {cur}%，冻结值 "
                          f"{FROZEN_HEAD_BEST['anchors']}/{FROZEN_HEAD_BEST['n']} = "
                          f"{FROZEN_HEAD_BEST['coverage']}% —— 目标值由它派生，必须同步重算")
        else:
            detail.append(f"✅ 头部最优账号 {HEAD_BEST_ACCOUNT}：{bc['anchors']}/{bc['n']} = "
                          f"{cur}%（冻结值 {FROZEN_HEAD_BEST['coverage']}%）")
    else:
        detail.append(f"⚠️ 冻结语料里没有 {HEAD_BEST_ACCOUNT}，目标值无法复核（不算通过）")

    detail.append(f"目标值 {TARGET_ANCHOR_COVERAGE:.0f}% = ceil(头部最优 "
                  f"{FROZEN_HEAD_BEST['coverage']}% ÷ 5) × 5"
                  f"（同一规则复现 11-01 的 40% = ceil(35.7÷5)×5）")
    return {"item": "尺子基准冻结", "ok": ok, "detail": detail,
            "value": anchors, "frozen": FROZEN_HEAD_ANCHORS,
            "target": TARGET_ANCHOR_COVERAGE}


def check_metric_sync() -> dict:
    """A3. 指标表与锚点口径一致（**告警**，不阻断）。

    「指标+双值」这条锚点用的指标名内联在 `title_features._METRIC_TOKENS`（尺子必须
    可冻结，不能现读配置）。代价是可能和 `config/metric_sheet.yaml` 悄悄分叉：
    配置里新加一个成对指标，锚点却认不出来 —— 那是能力没接上，不是尺子变松。
    所以做成告警级双向核对：漏了会提示，但不拦发布。
    """
    try:
        import metric_sheet
    except Exception as e:                                   # pragma: no cover
        return {"item": "指标表与锚点口径一致（告警）", "ok": None, "advisory": True,
                "detail": [f"⏸ 读不到 metric_sheet（{e}）—— 未判定"]}
    ms = metric_sheet.metrics()
    if not ms:
        return {"item": "指标表与锚点口径一致（告警）", "ok": None, "advisory": True,
                "detail": ["⏸ 指标表为空 —— 未判定"]}
    alias = set()
    for m in ms:
        alias.add(str(m["name"]))
        alias.update(str(a) for a in (m.get("aliases") or []) if a)
    tokens = set(title_features._METRIC_TOKENS)
    pair_names = [str(m["name"]) for m in ms if m.get("pair")]
    missing = [n for n in pair_names if n not in tokens]
    extra = sorted(tokens - alias)
    detail = [f"指标表 {len(ms)} 项，其中成对 {len(pair_names)} 项；锚点词表 {len(tokens)} 个写法"]
    detail.append(("✅ 成对指标全部能被锚点识别" if not missing else
                   f"⚠️ 成对指标未纳入锚点口径：{'、'.join(missing)}"
                   f"（要纳入就走校准流程；不想纳入就把它标成 pair: false）"))
    if extra:
        detail.append(f"⚠️ 锚点里有指标表未定义的写法（可能已改名）：{'、'.join(extra)}")
    return {"item": "指标表与锚点口径一致（告警）", "ok": not missing and not extra,
            "advisory": True, "detail": detail}


def check_fact_layer() -> dict:
    """B. 锚点必须能从事实层取到（不许模型编）。"""
    detail, ok = [], True
    try:
        import orchestrator
    except Exception as e:
        return {"item": "事实层可提供锚点", "ok": False,
                "detail": [f"❌ orchestrator 导入失败：{e}"]}

    topic = {
        "competition": "英超", "home_zh": "阿森纳", "away_zh": "曼城",
        "kickoff_cst": "2026-11-01 23:30",
        "score": {"home": 1, "away": 2, "ht_home": 1, "ht_away": 0},
        # 字段口径照抄 football-data 解析后的真实结构（scorer_zh / has_zh_name / type），
        # 不是随手起的名字——否则这条检查测的是我想象中的事实卡。
        "goals": [
            {"minute": 12, "scorer_zh": "萨卡", "team_zh": "阿森纳",
             "has_zh_name": True, "type": "REGULAR"},
            {"minute": 78, "scorer_zh": "哈兰德", "team_zh": "曼城",
             "has_zh_name": True, "type": "REGULAR"},
            {"minute": 90, "injury_time": 4, "scorer_zh": "福登", "team_zh": "曼城",
             "has_zh_name": True, "type": "PENALTY"},
        ],
        "winner_zh": "曼城", "goal_diff": 1,
    }
    try:
        card = orchestrator._build_recap_fact_card(topic)
    except Exception as e:
        return {"item": "事实层可提供锚点", "ok": False,
                "detail": [f"❌ 生成战报事实卡异常：{e}"]}

    if "分钟" not in card and "12'" not in card:
        ok = False
        detail.append("❌ 战报事实卡里没有任何「分钟」信息——生成侧想写锚点也无据可写")
    else:
        detail.append("✅ 战报事实卡含进球时间（可支撑「第X分钟」类锚点）")
    missing = [g["scorer_zh"] for g in topic["goals"] if g["scorer_zh"] not in card]
    if missing:
        ok = False
        detail.append(f"❌ 事实卡缺进球者：{'、'.join(missing)}")
    else:
        detail.append("✅ 进球者姓名全在卡里（锚点可点名，不必编）")
    if "90+4" not in card:
        ok = False
        detail.append("❌ 补时进球未标出「90+4」——「补时/读秒」类锚点会写不准确")
    else:
        detail.append("✅ 补时进球按「90+4」标出（补时/读秒锚点有据）")

    return {"item": "事实层可提供锚点", "ok": ok, "detail": detail}


def _cumulative_titles(until: str) -> list[str]:
    """生效日 ~ until 的**全部**成稿标题（不受窗口天数限制）。"""
    try:
        span = (datetime.strptime(until, "%Y-%m-%d").date()
                - datetime.strptime(TITLE_SINCE, "%Y-%m-%d").date()).days + 1
    except Exception:
        return []
    if span <= 0:
        return []
    return title_gate.recent_titles(OUTPUT_DIR, until, days=span, since=TITLE_SINCE)


def check_anchor_coverage(days: int) -> dict:
    """C. 生效日后近 N 天成稿的锚点覆盖率。

    三态判定（2026-11-03 复盘修正）：
      - ``ok is False`` → 硬项失败；
      - ``ok is None``  → **样本不足，未判定**（既不是通过也不是失败）；
      - ``ok is True``  → 达标。

    为什么必须区分 None 与 True：旧实现样本不足时返回 ``ok=True``，而 ``verify()`` 把
    advisory 项整个排除，于是「4 篇 → 判通过、5 篇 → 判失败」——同一份真相，判定方向随
    样本量翻转。这种不单调会让门禁变成噪音，也会让人误以为「没报错就是没问题」。
    """
    win = _window(days)
    if win is None:
        return {"item": "锚点覆盖率", "ok": None, "pending": True,
                "detail": [f"⏸ 生效日 {TITLE_SINCE} 尚未到，无生效后样本（未判定，非通过）；"
                           f"目标 {TARGET_ANCHOR_COVERAGE:.0f}%"]}
    since, until = win
    try:
        titles = title_gate.recent_titles(OUTPUT_DIR, until, days=days, since=TITLE_SINCE)
        cum_titles = _cumulative_titles(until)
    except Exception as e:
        return {"item": "锚点覆盖率", "ok": None, "pending": True,
                "detail": [f"⏸ 读取成稿标题失败（{e}），未判定（非通过）"]}
    cov = title_gate.coverage(titles)
    cum = title_gate.coverage(cum_titles)
    head = f"窗口 {since} ~ {until}（生效日 {TITLE_SINCE} 起）"

    # 累计硬线：样本够了却一次都没达标 → 失败。放在窗口判定之前，
    # 否则窗口内样本永远 <MIN_SAMPLE 时，这条检查会永远「未判定」。
    if (cum["n"] or 0) >= CUM_MIN_SAMPLE and (cum["anchor_coverage"] or 0) < TARGET_ANCHOR_COVERAGE:
        return {"item": "锚点覆盖率", "ok": False,
                "detail": [f"❌ 生效日累计 {cum['n']} 篇，锚点覆盖仅 {cum['anchor_coverage']}%"
                           f"（目标 ≥{TARGET_ANCHOR_COVERAGE:.0f}%）——样本已足够，是真没达标，"
                           f"不能再以「窗口样本不足」搁置",
                           f"   {head}：{cov['anchors']}/{cov['n']} = {cov['anchor_coverage']}%"],
                "value": cum["anchor_coverage"], "target": TARGET_ANCHOR_COVERAGE}

    if cov["n"] < MIN_SAMPLE:
        return {"item": "锚点覆盖率", "ok": None, "pending": True,
                "detail": [f"⏸ {head}：样本仅 {cov['n']} 篇（<{MIN_SAMPLE}），**未判定（非通过）**；"
                           f"目标 {TARGET_ANCHOR_COVERAGE:.0f}%，"
                           f"累计已 {cum['n']}/{CUM_MIN_SAMPLE} 篇（累计达标线）"]}

    pct = cov["anchor_coverage"]
    detail = [f"样本 {cov['n']} 篇，锚点覆盖 {cov['anchors']}/{cov['n']} = {pct}%"
              f"（目标 ≥{TARGET_ANCHOR_COVERAGE:.0f}%，由头部最优账号 "
              f"{HEAD_BEST_ACCOUNT} {FROZEN_HEAD_BEST['coverage']}% 派生）"]
    if cov["anchor_kinds"]:
        top = sorted(cov["anchor_kinds"].items(), key=lambda kv: -kv[1])
        detail.append("命中类别：" + "、".join(f"{k}×{v}" for k, v in top))
    if cov["n"] < ROBUST_SAMPLE:
        detail.append(f"⚠️ 样本偏薄（{cov['n']} < {ROBUST_SAMPLE}）：单篇即翻转 "
                      f"{round(100 / cov['n'], 1)} 个百分点，本结论仅供趋势，不足以定论")
    ok = pct >= TARGET_ANCHOR_COVERAGE
    return {"item": "锚点覆盖率", "ok": ok, "detail": detail,
            "value": pct, "target": TARGET_ANCHOR_COVERAGE, "thin": cov["n"] < ROBUST_SAMPLE}


def _legacy_question_titles() -> list[str]:
    """限额生效日之前的疑问收尾篇：只留证，不参与判定。"""
    end = (datetime.strptime(QUESTION_CAP_SINCE, "%Y-%m-%d").date()
           - timedelta(days=1)).strftime("%Y-%m-%d")
    if end < TITLE_SINCE:
        return []
    try:
        ts = title_gate.recent_titles(OUTPUT_DIR, end, days=title_gate.WINDOW_DAYS,
                                      since=TITLE_SINCE)
    except Exception:
        return []
    return [t for t in ts if title_gate.is_question_ending(t)]


def check_question_quota() -> dict:
    """D. 限额生效日后 14 天窗口内疑问收尾 ≤2 篇。"""
    legacy = _legacy_question_titles()
    pre_note = (f"留证：限额补全前（{TITLE_SINCE} 起）疑问收尾 {len(legacy)} 篇，"
                f"均出自未接限额的生成路径，不计入判据" if legacy else "")
    win = _window(title_gate.WINDOW_DAYS, QUESTION_CAP_SINCE)
    if win is None:
        return {"item": "疑问收尾限额", "ok": None, "pending": True,
                "detail": ([f"⏸ 限额生效日 {QUESTION_CAP_SINCE} 尚未到，无生效后样本"
                            f"（未判定，非通过）；限额 {MAX_QUESTION_PER_WINDOW} 篇"]
                           + ([pre_note] if pre_note else []))}
    since, until = win
    try:
        titles = title_gate.recent_titles(OUTPUT_DIR, until,
                                         days=title_gate.WINDOW_DAYS,
                                         since=QUESTION_CAP_SINCE)
    except Exception as e:
        return {"item": "疑问收尾限额", "ok": None, "pending": True,
                "detail": [f"⏸ 读取成稿标题失败（{e}），未判定（非通过）"]}
    if not titles:
        return {"item": "疑问收尾限额", "ok": None, "pending": True,
                "detail": ([f"⏸ 窗口 {since} ~ {until}：生效后无成稿，未判定（非通过）"]
                           + ([pre_note] if pre_note else []))}
    used = title_gate.count_question_endings(titles)
    # 样本下限与锚点覆盖率同口径：生效后只有 1~2 篇就宣布「限额达标」，
    # 那是拿「今天没写几篇」冒充「规则守住了」（同 C 项 n<5 判未判定的理由）。
    if len(titles) < MIN_SAMPLE:
        return {"item": "疑问收尾限额", "ok": None, "pending": True,
                "detail": ([f"⏸ 窗口 {since} ~ {until}：生效后样本仅 {len(titles)} 篇"
                            f"（<{MIN_SAMPLE}），**未判定（非通过）**；"
                            f"当前疑问收尾 {used} 篇 / 限额 {MAX_QUESTION_PER_WINDOW} 篇"]
                           + ([pre_note] if pre_note else []))}
    ok = used <= MAX_QUESTION_PER_WINDOW
    detail = [f"窗口 {since} ~ {until}：样本 {len(titles)} 篇，"
              f"疑问收尾 {used} 篇（限额 {MAX_QUESTION_PER_WINDOW} 篇）"]
    if used:
        qs = [t for t in titles if title_gate.is_question_ending(t)][:3]
        detail += [f"  · {t[:40]}" for t in qs]
    if pre_note:
        detail.append(pre_note)
    return {"item": "疑问收尾限额", "ok": ok, "detail": detail,
            "value": used, "limit": MAX_QUESTION_PER_WINDOW}


def _export_gate_wired(path: Path) -> bool:
    """save_articles_local 的函数体里是否真的调用了 title_gate.check。"""
    import ast
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "save_articles_local":
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "check"
                        and isinstance(sub.func.value, ast.Name)
                        and sub.func.value.id == "title_gate"):
                    return True
    return False


def check_wired() -> dict:
    """E. 生成侧真的接了（不是只多了一个模块）。"""
    detail, ok = [], True
    if not ORCHESTRATOR.exists():
        return {"item": "已接入生成侧", "ok": False,
                "detail": ["❌ 找不到 orchestrator.py"]}
    text = ORCHESTRATOR.read_text(encoding="utf-8")

    if "import title_gate" not in text:
        ok = False
        detail.append("❌ orchestrator 未 import title_gate")
    else:
        detail.append("✅ orchestrator 已 import title_gate")

    n_calls = text.count("title_gate.check(")
    if n_calls < 2:
        ok = False
        detail.append(f"❌ title_gate.check 只被调用 {n_calls} 处"
                      f"（score_title_plan 与 score_fixture_title 两处都要）")
    else:
        detail.append(f"✅ title_gate.check 在 {n_calls} 个评分器里生效")

    if "def repick_title" not in text:
        ok = False
        detail.append("❌ 缺 repick_title：标题不过只能重跑全文，白白浪费额度并重新掷骰子")
    else:
        detail.append("✅ 存在 repick_title（只重写标题，正文不动）")

    # 出口复核（2026-11-11）：所有生成通道都汇聚到 save_articles_local，
    # 那里必须再判一次 title_gate —— 生成侧 4 处 check 是按通道接的，
    # 漏一条通道就漏一篇（11-09「多古补时救主还是遮羞？」就是这样出去的）。
    # 用 AST 找真实 Call，不用文本匹配：注释里写一句「title_gate.check(...)」
    # 也能让文本匹配变绿，那正是 10-25「判据在 ≠ 判据有数据」的同一类假绿。
    if _export_gate_wired(ORCHESTRATOR):
        detail.append("✅ 出口（save_articles_local）复核 title_gate")
    else:
        ok = False
        detail.append("❌ save_articles_local 出口未复核 title_gate"
                      "（生成侧按通道接，漏一条通道就漏一篇）")

    # 供给侧是否还硬性要求疑问收尾（这是 85.5% 的根源，必须已铲掉）
    leftovers = [ln.strip() for ln in text.splitlines()
                 if "以疑问『？』收尾" in ln or "必须以疑问？收尾" in ln]
    if leftovers:
        ok = False
        detail.append("❌ prompt 仍在硬性要求「以疑问收尾」（这正是 85.5% 空问标题的根源）：")
        detail += [f"   - {s[:70]}" for s in leftovers[:3]]
    else:
        detail.append("✅ prompt 已不再硬性要求「以疑问收尾」")

    return {"item": "已接入生成侧", "ok": ok, "detail": detail}


def _fixture_supply_by_day() -> dict:
    """{日期: 赛程供给篇数}（确定性供给 + 战报），来自 topic_funnel 的 slot 层。

    为什么需要它：锚点是「场上发生了什么」，**没有比赛就没有过程可写**。
    2026-11-10~11-15 连续 6 天锚点 0%，同期 slot 层「确定性/战报」全为 0 ——
    那是国际比赛日没有俱乐部赛程，不是标题写坏了。逐日告警必须带上这一列，
    否则每个国际比赛日都会报一次假警，然后所有人都学会忽略它。
    """
    out: dict = {}
    path = PROJECT_ROOT / "data" / "audit" / "topic_funnel.jsonl"
    if not path.exists():
        return out
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            day = str(rec.get("date") or "")
            if not day:
                continue
            sl = ((rec.get("stages") or {}).get("slot") or {}).get("detail") or {}
            n = 0
            for k in ("确定性", "战报"):
                try:
                    n += int(sl.get(k) or 0)
                except (TypeError, ValueError):
                    pass
            out[day] = out.get(day, 0) + n
    except Exception:
        return out
    return out


def _day_anchor_stats(meta: dict) -> dict | None:
    """单日锚点统计：全体 + 战报子集（`is_recap`）。空日返回 None，不补 0。

    逐篇用 `has_anchor` 判，同时和 `coverage()` 的合计对一次账：两处口径必须相等，
    不等就说明判定层内部已经分叉（例如某一处改了正则、另一处没改），
    宁可把分叉显式报出来，也不拿其中一个数糊过去。
    """
    arts = [a for a in (meta.get("articles") or [])
            if isinstance(a, dict) and not a.get("is_prediction")
            and str(a.get("title") or "").strip()]
    if not arts:
        return None
    titles = [str(a.get("title") or "") for a in arts]
    cov = title_gate.coverage(titles)
    hits = [bool(title_gate.has_anchor(t)) for t in titles]
    recap = [i for i, a in enumerate(arts) if a.get("is_recap")]
    return {"anchors": cov["anchors"] or 0, "n": cov["n"],
            "recap_anchors": sum(1 for i in recap if hits[i]), "recap_n": len(recap),
            "mismatch": sum(hits) != (cov["anchors"] or 0)}


def _date_gap(a: str, b: str) -> int:
    """相隔天数；任一侧解析失败返回 -1（调用方据此跳过比较，不硬凑相邻）。"""
    try:
        return (datetime.strptime(b, "%Y-%m-%d") - datetime.strptime(a, "%Y-%m-%d")).days
    except Exception:
        return -1


def check_anchor_trend(days: int = 7) -> dict:
    """E. 逐日锚点覆盖（**告警项**）：防「累计值还行、其实连续几天归零」。

    2026-11-02~11-15 的教训：累计 30.7%、看起来「离 40% 不远」，
    但拆到逐日是 11-10 起连续 6 天 0%。累计口径把这个断崖完全掩盖了。

    刻意不是硬项：锚点覆盖率是流量优化项（平台不因此扣分），且**受赛程供给
    支配**——国际比赛日没有比赛，过程锚点天然写不出来。做成硬项等于每个国家队
    比赛窗口都把 CI 刷红，红几次之后就没人看了。

    告警条件：**有赛程供给**（slot 层确定性/战报 ≥1）的日期里，连续 2 天覆盖率 <20%。
    没有赛程的日子照常列出来，但标「无赛程」并且不计入连续计数。

    2026-12-09 增补「战报稿命中率」观察列（不改告警判据）：
      12-05 的 17% 是 6 篇里只有 1 篇 is_recap 稿撑着的——分母混着赛前/转会/名单稿，
      覆盖率天然被稀释，看不出「标题到底会不会写过程」。所以把 is_recap 稿单独算一份：
        · 全体覆盖率 = 当天产出里有多少篇带过程锚点（受供给结构支配）；
        · 战报命中率 = 有素材可写过程的那几篇，写出来了没有（能归因到标题写法）。
      两个都列，**不合并、也不互相替代**；没有战报稿的日子给「—」，不写 0%。
    """
    since = TITLE_SINCE
    try:
        floor = (datetime.now(CST) - timedelta(days=days)).strftime("%Y-%m-%d")
    except Exception:
        floor = since
    floor = max(floor, since)
    supply = _fixture_supply_by_day()
    per_day: list[dict] = []
    if OUTPUT_DIR.exists():
        for d in sorted(p for p in OUTPUT_DIR.iterdir() if p.is_dir()):
            if not (floor <= d.name <= datetime.now(CST).strftime("%Y-%m-%d")):
                continue
            f = d / "metadata.json"
            if not f.exists():
                continue
            try:
                meta = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            st = _day_anchor_stats(meta)
            if not st:
                continue
            per_day.append({"date": d.name, **st, "supply": supply.get(d.name, 0)})
    if not per_day:
        return {"item": "逐日锚点覆盖（告警）", "ok": None, "advisory": True,
                "detail": [f"窗口 {floor} 起无成稿 → 未判定（不写 0）"]}

    rows, streak, flagged = [], 0, []
    for r in per_day:
        day, anchors, n = r["date"], r["anchors"], r["n"]
        pct = 100.0 * anchors / n if n else 0.0
        had_match = r["supply"] > 0
        flag = ""
        if had_match:
            streak = streak + 1 if pct < 20.0 else 0
            if streak >= 2:
                flag = " ⚠️ 连续低覆盖"
                flagged.append(day)
        else:
            streak = 0
        rec = ("—（当日无战报稿）" if not r["recap_n"] else
               f"{r['recap_anchors']}/{r['recap_n']} = "
               f"{100.0 * r['recap_anchors'] / r['recap_n']:.0f}%")
        rows.append(f"{day} 全体 {anchors}/{n} = {pct:.0f}%"
                    f"｜战报 {rec}（赛程供给 {r['supply']}）"
                    + (" 无赛程" if not had_match else "") + flag)
    detail = ["逐日（全体覆盖率 / 战报稿命中率 / 赛程供给篇数）："] + [f"- {r}" for r in rows]

    # ---- 战报稿命中率：分母只取有素材可写过程的那几篇（见函数 docstring）
    RA = sum(r["recap_anchors"] for r in per_day)
    RN = sum(r["recap_n"] for r in per_day)
    with_recap = [r for r in per_day if r["recap_n"]]
    detail.append("")
    detail.append("战报稿命中率（分母只取 is_recap 稿，剔除赛前/转会/名单对分母的稀释）：")
    if not RN:
        detail.append("- 窗口内无战报稿 → 目标值缺失，未判定（不写 0%）")
    else:
        detail.append(f"- 合计 {RA}/{RN} = {100.0 * RA / RN:.0f}%"
                      f"（{len(with_recap)}/{len(per_day)} 天有战报稿）")
        # 逐日变化：只比**日历相邻且都有样本**的两天；中间断了就不硬凑，否则会把
        # 「隔了三天的回升」写成「昨天的进步」，趋势就成了编的。
        for prev, cur in zip(per_day, per_day[1:]):
            if not (prev["recap_n"] and cur["recap_n"]):
                continue
            if _date_gap(prev["date"], cur["date"]) != 1:
                continue
            p0 = 100.0 * prev["recap_anchors"] / prev["recap_n"]
            p1 = 100.0 * cur["recap_anchors"] / cur["recap_n"]
            detail.append(f"- {prev['date']} → {cur['date']}："
                          f"{prev['recap_anchors']}/{prev['recap_n']} = {p0:.0f}% → "
                          f"{cur['recap_anchors']}/{cur['recap_n']} = {p1:.0f}%"
                          f"（{p1 - p0:+.0f}pp）")
        na = sum(r["anchors"] - r["recap_anchors"] for r in per_day)
        nn = sum(r["n"] - r["recap_n"] for r in per_day)
        if nn:
            detail.append(f"- 参照·非战报稿 {na}/{nn} = {100.0 * na / nn:.0f}%"
                          f"（赛前/转会/名单稿有没有过程可写，由供给结构决定，"
                          f"不能拿来判标题写法）")
    _mm = [r["date"] for r in per_day if r.get("mismatch")]
    if _mm:
        detail.append(f"⚠️ 逐篇 has_anchor 合计与 coverage() 不一致：{_mm} —— "
                      f"判定层内部口径已分叉，先查实现再读数")

    if flagged:
        detail.append(f"⚠️ 有赛程却连续 2 天覆盖率 <20%：{flagged} —— 这是标题问题，不是没比赛")
    else:
        detail.append("未出现「有赛程且连续 2 天 <20%」的组合 ✅")
    return {"item": "逐日锚点覆盖（告警）", "ok": not flagged, "advisory": True,
            "flagged_days": flagged, "daily": per_day,
            "recap_total": {"anchors": RA, "n": RN}, "detail": detail}


def verify(days: int = 7) -> dict:
    checks = [check_wordlist(), check_ruler_frozen(), check_metric_sync(),
              check_fact_layer(), check_anchor_coverage(days),
              check_question_quota(), check_wired(), check_anchor_trend(min(days, 7))]
    # 三态：ok is False → 失败；ok is None → 未判定（非通过）；ok is True → 通过。
    # 旧实现用 advisory 把「未判定」整个排除，结果样本不足被当成通过——
    # 于是 4 篇判通过、5 篇判失败（同一份真相，方向随样本量翻转）。
    hard = [c for c in checks if not c.get("advisory")]
    failed = [c["item"] for c in hard if c["ok"] is False]
    pending = [c["item"] for c in hard if c["ok"] is None]
    status = "fail" if failed else ("pending" if pending else "pass")
    return {"generated_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M"),
            "window_days": days, "since": TITLE_SINCE,
            "ok": not failed, "status": status, "checks": checks,
            "hard_failed": failed, "pending": pending}


def _mark(ok) -> str:
    return "✅" if ok is True else ("❌" if ok is False else "⏸")


def render_md(rep: dict) -> str:
    verdict = {"pass": "通过 ✅", "fail": "未通过 ❌",
               "pending": "部分未判定 ⏸（未判定 ≠ 通过）"}[rep.get("status", "pass")]
    L = ["# 标题锚点验收（P0-1）", "",
         f"- 生成时间：{rep['generated_at']}｜窗口 {rep['window_days']} 天｜生效日 {rep['since']}",
         f"- 验收结论：**{verdict}**",
         "- 口径出处：docs/benchmark/2026-11-01-头部账号对标与综合改进计划.md（P0-1）", ""]
    if rep.get("hard_failed"):
        L += [f"> 未通过硬项：{'、'.join(rep['hard_failed'])}", ""]
    if rep.get("pending"):
        L += [f"> 未判定硬项（样本不足，非通过，不计为达标）：{'、'.join(rep['pending'])}", ""]
    for c in rep["checks"]:
        L.append(f"## {c['item']}：{_mark(c['ok'])}"
                 + ("（跳过/告警）" if c.get("advisory") else ""))
        L += [f"- {d}" for d in c.get("detail", [])]
        L.append("")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description="标题锚点验收（P0-1）")
    ap.add_argument("--days", type=int, default=7, help="锚点覆盖率统计窗口（默认 7）")
    ap.add_argument("--quiet", action="store_true", help="只写报告，不打印详情")
    args = ap.parse_args()
    rep = verify(args.days)
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CST).strftime("%Y-%m-%d")
    (AUDIT_DIR / f"title_anchor_{stamp}.md").write_text(render_md(rep), encoding="utf-8")
    (AUDIT_DIR / "title_anchor_latest.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.quiet:
        print(render_md(rep))
    if rep.get("pending"):
        # 未判定 ≠ 通过：在 CI 日志里显式留痕，避免「绿色=已验收」的误读。
        print(f"::warning::标题锚点验收有未判定硬项（样本不足，非通过）：{'、'.join(rep['pending'])}")
    for _c in rep.get("checks") or []:
        for _d in (_c.get("flagged_days") or []):
            print(f"::warning::锚点逐日告警：{_d} 有赛程但覆盖率 <20%（连续 2 天以上）")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
