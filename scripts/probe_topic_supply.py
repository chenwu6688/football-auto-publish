#!/usr/bin/env python3
"""选题供给探针：拿**真实素材**跑一次 `select_topics`，看「数据型候选」是否真出。

## 它回答什么（2026-12-09）

12-09 改了四处：prompt 的 `content_type` 枚举补「数据对比」、`preferred_types` 真正
生效（按槽位反推候选结构）、LLM 自报 `key_numbers` 并回素材核对、`title_brief`
新增「过程型数字」组。四处都过了单测，但**单测用的是桩素材**，证明不了
「真素材进来，模型会不会真的给一条数据对比」。这个脚本就是补这一格。

## 为什么不是测试

- 真调 LLM（花钱、结果不稳定、要 Key）；
- 素材靠真抓（断网 / 源改版都会失败）；
- 它是一次性**诊断**，不是回归网。回归断言在
  `tests/test_topic_structure_supply.py`（桩素材、零网络、零费用）。

## 用法

    PYTHONPATH=. /usr/bin/python3 scripts/probe_topic_supply.py --date 2026-12-09
    ... --date 2026-12-09 --articles 3        # 模拟 3 篇批（main+data+main）
    ... --date 2026-12-09 --strip-digits      # 剔除带数字的素材：验证「没数字时如实不选」
    ... --file data/probe/xxx.json            # 用落盘的素材复跑（不再抓网）
    ... --dump data/probe/2026-12-09.json     # 把本次抓到的素材存下来，供复跑对比

**台账隔离**：`topic_funnel.LEDGER_PATH` 会被指到临时文件，跑完删掉 ——
探针不计入 `data/audit/topic_funnel.jsonl`（否则会污染真实漏斗的批次计数，
`verify_batch_mix` 的 MIN_BATCHES 口径会跟着变）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import batch_mix
import content_mix
import title_brief
import title_features
import topic_funnel


def load_real(date_str: str) -> dict:
    """真抓当日素材（和 batch.yml 走同一个采集函数）。"""
    import data_collector

    md = data_collector.collect_real_matches(date_str) or {}
    if md.get("transfer_news"):
        md.setdefault("news_articles", [])
    return md


def load_zhibo8(date_str: str, *, max_articles: int = 12, fetch_body: bool = True,
                report_only: bool = False) -> dict:
    """抓直播吧当日新闻列表（+ 正文），组成一组「球评/赛事快讯」素材。

    ## 为什么要专门一条通道（2026-12-09）

    懂球帝首页给的是「当时最新」的十几条（历史日期返回同一批），而直播吧新闻
    列表 URL 带日期，**能取到指定那天的列表** —— 这是唯一能按日期取素材的源。

    ## 战报优先（report_only）

    列表里混着快讯/转会/彩经，其中**只有战报带单场过程数据**
    （「比赛第90+2分钟…绝平」「第52分钟破门」），这才是能产出锚点的素材。
    实测 URL 规律：战报页是 `match{id}date{年}vnative.htm`，
    普通新闻是 `{hash}vnative.htm` —— 别只看标题，标题党的「补时绝杀」
    正文可能只是一篇赛前彩经。

    ## 彩经必须剔除

    「XX彩经：枪手客场难胜热刺」这类是博彩预测稿，正文里全是让球/盘口/推荐。
    绝不能进选题素材：①内容涉赌不合规；②它的「近10场4胜3平3负」看着像过程统计，
    但来源是博彩分析而不是赛事事实。宁可少几条候选，也不碰这条线。
    """
    from media_scraper import SportsScraper

    _BET = ("彩经", "推荐", "让球", "盘口", "亚指", "欧赔", "方案:", "北单", "竞彩")
    s = SportsScraper()
    arts = s.scrape_football_news(date_str, max_articles=max(max_articles * 8, 60)) or []

    def _is_report(a) -> bool:
        return "/match" in (a.get("url") or "")

    picked = []
    for a in arts:
        t = a.get("title") or ""
        if not t or any(k in t for k in _BET):
            continue
        if report_only and not _is_report(a):
            continue
        picked.append(a)

    out = []
    for a in picked[:max_articles]:
        body = ""
        if fetch_body:
            try:
                body = s.scrape_zhibo8_article_content(a.get("url")) or ""
            except Exception:
                body = ""
        out.append({"source": "zhibo8", "title": a.get("title") or "",
                    "url": a.get("url") or "", "article_text": body})

    reports = sum(1 for a in out if "/match" in a.get("url", ""))
    bodies = sum(1 for a in out if a.get("article_text"))
    print(f"  📥 直播吧({date_str}): {len(out)} 篇（其中战报 {reports} 篇，"
          f"带正文 {bodies} 篇；已剔彩经）")
    return {
        "date": date_str,
        "total_matches": len(out),
        "fixtures_by_league": {},
        "all_fixtures": [],
        "standings": {},
        "data_source": "zhibo8",
        "media_reports": {},
        "news_articles": out,
        "transfer_news": [],
    }


def strip_digit_material(md: dict) -> dict:
    """剔除标题里带数字的素材 —— 制造「素材确实没有可比数字」的场景。

    这一步是**反向验证**：如果模型在这种情况下还能给出数据对比候选，
    多半是它从记忆里编的（`_verify_topic_numbers` 会丢数字，但类型仍会被判为数据对比）。
    """
    import copy
    import re

    out = copy.deepcopy(md)
    _num = re.compile(r"\d")
    out["all_fixtures"] = [f for f in (out.get("all_fixtures") or [])
                           if not _num.search(str(f.get("article_title") or ""))]
    for key in ("news_articles",):
        out[key] = [a for a in (out.get(key) or [])
                    if not _num.search(str(a.get("title") or ""))]
    out["transfer_news"] = [a for a in (out.get("transfer_news") or [])
                            if not _num.search(str(a.get("title") or ""))]
    return out


def subselect(md: dict, keywords: list[str]) -> dict:
    """只保留标题含任一关键词的素材 —— 用来把同一批素材切成「只有比赛类」等场景。

    注意：换日期在这里**不产生新素材**（2026-12-09 实测：`collect_real_matches`
    对 12-08 / 12-09 返回的 15 条完全一样，日期没参与懂球帝列表过滤）。
    想造不同素材，只能切片或换源，不能靠改日期。
    """
    import copy

    out = copy.deepcopy(md)
    _hit = lambda s: any(k and k in str(s or "") for k in keywords)
    out["all_fixtures"] = [f for f in (out.get("all_fixtures") or [])
                           if _hit(f.get("article_title"))]
    out["news_articles"] = [a for a in (out.get("news_articles") or []) if _hit(a.get("title"))]
    out["transfer_news"] = [a for a in (out.get("transfer_news") or []) if _hit(a.get("title"))]
    return out


def run_group(label: str, md: dict, articles: int) -> dict:
    """对一组素材跑一次选题，返回结构化结果。"""
    import orchestrator

    print("\n" + "=" * 72)
    print(f"▸ 素材组：{label}   槽位={batch_mix.plan_slots(articles)}   "
          f"素材条数={len(md.get('all_fixtures') or [])}")
    print("=" * 72)

    target_types = batch_mix.required_types(articles)

    # 数字核对的前后对照：包装一层，把「丢了几个」精确记下来
    # （select_topics 只 print，不进返回值；探针要留证就必须自己抓）
    _orig_verify = orchestrator._verify_topic_numbers
    drop_log: list[dict] = []

    def _wrapped(topics, match_data):
        before = {id(t): list(t.get("key_numbers") or []) for t in topics if isinstance(t, dict)}
        kept, dropped = _orig_verify(topics, match_data)
        for t in topics:
            if not isinstance(t, dict):
                continue
            b = before.get(id(t), [])
            a = list(t.get("key_numbers") or [])
            for n in b:
                if n not in a:
                    drop_log.append({"title": (t.get("title") or "")[:40], "number": n})
        drop_log.append({"kept": kept, "dropped": dropped})
        return kept, dropped

    orchestrator._verify_topic_numbers = _wrapped
    try:
        topics = orchestrator.select_topics(
            md,
            topic_count=articles,
            season_label="新赛季进行期",
            preferred_types=target_types,
        )
    finally:
        orchestrator._verify_topic_numbers = _orig_verify

    # 候选结构：类型分布 + 数据型条数（和 category 层埋点同口径）
    dist: dict[str, int] = {}
    for t in topics:
        if isinstance(t, dict):
            k = content_mix.type_of(t, default="未分类")
            dist[k] = dist.get(k, 0) + 1

    # 槽位能不能填上
    chosen, report = batch_mix.assign(topics, articles)

    # 下游：这些候选拿去做标题，素材里到底有没有「过程型数字」
    briefs = []
    for t in chosen:
        if not isinstance(t, dict):
            continue
        c = title_brief.collect(t)
        feats = title_features.extract(t.get("title") or "")
        briefs.append({
            "title": t.get("title"),
            "content_type": content_mix.type_of(t, default="未分类"),
            "key_numbers": list(t.get("key_numbers") or []),
            "numbers": c.get("numbers") or [],
            "process": c.get("process") or [],
            "title_anchor_kinds": feats.anchor_kinds,
            "title_has_anchor": feats.has_anchor,
        })

    result = {
        "group": label,
        "articles": articles,
        "required_types": [list(g) for g in target_types],
        "material_count": len(md.get("all_fixtures") or []),
        "topics_returned": len(topics),
        "type_dist": dist,
        "data_candidates": dist.get("数据对比", 0) + dist.get("排行榜", 0),
        "number_check": drop_log,
        "assign_report": report,
        "chosen": briefs,
    }

    print(f"\n  ▸ LLM 返回 {len(topics)} 条候选，类型分布={dist}")
    print(f"  ▸ 数据型候选（数据对比+排行榜）= {result['data_candidates']}")
    print(f"  ▸ 槽位分配：选中 {len(chosen)}/{articles}，"
          f"report={ {k: v for k, v in (report or {}).items() if k != 'items'} }")
    for b in briefs:
        print(f"    - [{b['content_type']}] {b['title']}")
        print(f"        key_numbers={b['key_numbers']}")
        print(f"        numbers={b['numbers']}  process={b['process']}  "
              f"anchor={b['title_anchor_kinds'] or '无'}")
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="", help="抓取哪天的真实素材（懂球帝优先）")
    ap.add_argument("--zhibo8", default="",
                    help="抓直播吧指定日期的新闻列表 + 正文（唯一能按日期取素材的源）")
    ap.add_argument("--zhibo8-max", type=int, default=12, help="直播吧最多取几篇（含正文）")
    ap.add_argument("--zhibo8-report", action="store_true",
                    help="只取战报（URL 含 /match）：唯一带单场过程数据的素材")
    ap.add_argument("--file", default="", help="用落盘的素材 JSON 复跑（不再抓网）")
    ap.add_argument("--dump", default="", help="把抓到的素材存到该路径")
    ap.add_argument("--articles", type=int, default=2, help="模拟几篇批（默认 2=main+data）")
    ap.add_argument("--strip-digits", action="store_true",
                    help="额外跑一组「剔除带数字素材」的反向对照")
    ap.add_argument("--only", default="",
                    help="额外跑一组「只保留标题含这些关键词的素材」（逗号分隔），"
                         "例如 --only vs  → 只留下比赛类")
    ap.add_argument("--json", default="", help="把结果写到该 JSON 路径")
    args = ap.parse_args()

    # 台账隔离：漏斗写临时文件，绝不进 data/audit
    tmpdir = tempfile.mkdtemp(prefix="probe_topic_")
    real_ledger = topic_funnel.LEDGER_PATH
    topic_funnel.LEDGER_PATH = Path(tmpdir) / "topic_funnel.jsonl"

    results = []
    try:
        if args.file:
            md = json.loads(Path(args.file).read_text(encoding="utf-8"))
            base_label = Path(args.file).stem
        elif args.zhibo8:
            md = load_zhibo8(args.zhibo8, max_articles=args.zhibo8_max,
                             report_only=args.zhibo8_report)
            base_label = f"zhibo8:{args.zhibo8}"
            if args.dump:
                Path(args.dump).parent.mkdir(parents=True, exist_ok=True)
                Path(args.dump).write_text(
                    json.dumps(md, ensure_ascii=False, indent=1), encoding="utf-8")
                print(f"  素材已落盘: {args.dump}")
        elif args.date:
            md = load_real(args.date)
            base_label = f"real:{args.date}"
            if args.dump:
                Path(args.dump).parent.mkdir(parents=True, exist_ok=True)
                Path(args.dump).write_text(
                    json.dumps(md, ensure_ascii=False, indent=1), encoding="utf-8")
                print(f"  素材已落盘: {args.dump}")
        else:
            ap.error("必须给 --date 或 --file")

        results.append(run_group(base_label, md, args.articles))
        if args.strip_digits:
            results.append(run_group(f"{base_label} (无数字素材)", strip_digit_material(md),
                                     args.articles))
        if args.only:
            kws = [k.strip() for k in args.only.split(",") if k.strip()]
            results.append(run_group(f"{base_label} (只留含{'/'.join(kws)})",
                                     subselect(md, kws), args.articles))

        # 漏斗明细：确认 category 层的类型分布真的落了（这是生产判读的同一份证据）
        led = Path(tmpdir) / "topic_funnel.jsonl"
        if led.exists():
            print("\n▸ 漏斗记录（隔离台账，读完即删）:")
            for line in led.read_text(encoding="utf-8").splitlines()[-4:]:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                cat = ((rec.get("layers") or {}).get("category") or {})
                print(f"   {rec.get('batch') or rec.get('at')}: "
                      f"count={cat.get('count')} detail={cat.get('detail')}")
    finally:
        topic_funnel.LEDGER_PATH = real_ledger
        try:
            for p in Path(tmpdir).glob("*"):
                p.unlink()
            Path(tmpdir).rmdir()
        except OSError:
            pass

    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(
            json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n结果已写入: {args.json}")

    # 汇总判读（这一行是给人看的，不是闸门）
    print("\n" + "=" * 72)
    for r in results:
        flag = "✅ 数据型出" if r["data_candidates"] > 0 else "❌ 数据型 0"
        print(f"{flag}  {r['group']}: 候选{r['topics_returned']} / "
              f"数据型{r['data_candidates']} / 选中{len(r['chosen'])}/{r['articles']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
