#!/usr/bin/env python3
"""足球自媒体 - 文章生成编排器 (独立版，无 Flask 依赖)

Usage: python orchestrator.py [YYYY-MM-DD]
"""

import os, json, sys, subprocess, requests, time, re, signal, threading, yaml, hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from collections import defaultdict

from file_writer import FileWriter
from image_service import ImageService
from constants import (PROJECT_ROOT, OUTPUT_DIR,
                       HY3_API_KEY, HY3_BASE_URL,
                       # HY3_MODEL_FLASH/PRO 已于 2026-11-03 移除：hy3 后台「已停止」，
                       # 且这两个常量本就没有调用点（生成全走 LLM_JSON_CANDIDATES）。
                       # DASHSCOPE_KEY/URL 已于 2026-12-09 删除：qwen-plus 兜底移除后
                       # 已无调用点，留着就是「有 key 无人用」的休眠口子。
                       UNSPLASH_KEY, FOOTBALL_DATA_KEY,
                       FOOTBALL_DATA_BASE,
                       WXPUSHER_APPTOKEN, WXPUSHER_UID,
                       WIKI_PLAYERS, WIKI_TEAMS, FOOTYRENDERS_PLAYERS,
                       BATCH_CONFIG, LLM_JSON_CANDIDATES)
from utils import (retry, call_llm, safe_json_loads, load_prompt_template,
                   call_llm_json, QuotaExhaustedError)
import gen_budget
from logger import log
import degrade
import wxpusher_notify
import supply_mix
import batch_mix
import content_mix  # 内容类型归一（唯一口径）：判定「这一型是否已经写过」必须走它
import dedup      # 选题去重：两道硬判据（同场/同事件）+ 一道告警（关键词重叠）
import topic_funnel  # 选题漏斗台账（S2 前置度量）：只记录每层剩多少，不判定不阻断
import failure_taxonomy  # 主稿失败原因归类：漏斗 generated 层的「为什么」
import rumor_wording
import title_antipattern
import title_positive
import title_gate
import title_elements
import title_brief
import metric_sheet  # 指标口径唯一来源（config/metric_sheet.yaml）：名称/成对性/口径声明
import source_images
import wiki_media as _wmedia  # 维基共享署名（CC BY 要求写进正文）
import content_stats
import team_names  # 队名清洗（赛果动词剥离）：采集层与校验层共用一份词表
import gate_v2  # 闸门分级（v2：矛盾才拦、缺失只记分；GATE_MODE=strict 回滚）
import cover_card
import data_chart        # 正文事实重绘成图（零版权，且与正文同源）
import image_relevance   # 配图相关性闸门：图里的队/数字必须在正文出现过
import interaction_bait
# 合规审核唯一入口（2026-11-06）：出口那道闸门的判据必须与发布前、每日层
# **完全同一份实现**，否则又是「两处判定只改一处」。规则清单也从它的
# config/toutiao_rules.yaml 读，本文件不再列一遍合规条款。
# 把项目根塞进 sys.path 再按包名导入：`scripts/` 没有 `__init__.py`（命名空间包），
# 只有在根目录可导入时才拿得到。不做 try/except 兜底——导不进来就该当场炸，
# 否则「出口审核悄悄没装上」正是今天要消灭的那类沉默失效。
_PROJ_ROOT = Path(__file__).resolve().parent
if str(_PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJ_ROOT))
from scripts import verify_compliance as compliance_gate  # noqa: E402
import topic_category
import content_reference
import template_gate
from data_collector import (collect_real_matches, collect_transfer_news, collect_future_matches,
                             search_images, search_wikipedia, search_footyrenders,
                             extract_search_entities, get_topic_history,
                             build_match_signature, is_event_duplicate,
                             collect_fixture_topics, gather_fixture_facts,
                             collect_recap_topics,
                             TEAM_ALIASES)


def _funnel(key, remaining, **detail):
    """漏斗埋点（非阻断）：记录「走完 key 这一层还剩多少候选」。

    为什么要包一层：`topic_funnel.stage()` 对拼错的层级名**故意抛 ValueError**
    （静默忽略拼写错误正是 11-04「假接线」的成因），但埋点绝不能因此让发布中断。
    所以这里捕获异常并**大声**打出来——日志里看得见，稿子照发。
    """
    try:
        topic_funnel.stage(key, remaining, detail=detail or None)
    except Exception as e:
        print(f"   ⚠️ 漏斗埋点异常（{key}，不影响发布）: {e}")


def print_daily_summary(date_str, batch_mode):
    """Print a daily summary of all batches completed so far."""
    meta_path = OUTPUT_DIR / date_str / "metadata.json"
    if not meta_path.exists():
        print(f"\n{'='*60}\n  今日摘要: {date_str} — 尚无批次完成\n{'='*60}")
        return

    try:
        meta = json.loads(meta_path.read_text())
        batches = meta.get("batches_completed", [])
        articles = meta.get("articles", [])

        print(f"\n{'='*60}")
        print(f"  今日摘要: {date_str}")
        print(f"  批次: {', '.join(batches) if batches else '无'}")
        print(f"  文章数: {len(articles)}")
        for a in articles:
            ct = a.get("content_type", "?")
            title = a.get("title", "?")[:45]
            perf = a.get("performance", {})
            reads = perf.get("reads", "?") if isinstance(perf, dict) else "?"
            print(f"    [{ct}] {title}")
            if reads and reads != "?":
                print(f"        阅读:{reads}")
        print(f"{'='*60}")
    except Exception as e:
        print(f"   ⚠️  摘要生成失败: {e}")


def load_season_weights(date_str=None):
    """Load season weights from config.yaml for the current month.
    Returns (weights_dict, label) tuple. Weight > 1.0 = preferred, < 1.0 = deprioritized."""
    config_path = PROJECT_ROOT / "config" / "config.yaml"
    if not config_path.exists():
        return None, ""

    try:
        cfg = yaml.safe_load(config_path.read_text())
        season_weights = cfg.get("season_weights", [])
        if not season_weights:
            return None, ""

        dt = datetime.strptime(date_str, "%Y-%m-%d") if date_str else datetime.now(ZoneInfo("Asia/Shanghai"))
        month = dt.month

        for period in season_weights:
            if month in period.get("months", []):
                weights = period.get("weights", {})
                label = period.get("label", "未知")
                # 叠加历史效果反馈：如果 performance_log.json 有数据，自动调整权重
                perf_adjusted = _apply_performance_boost(weights.copy())
                if perf_adjusted != weights:
                    diffs = {k: f"{v:.1f}→{perf_adjusted.get(k, v):.1f}" for k, v in weights.items()
                             if perf_adjusted.get(k, v) != v}
                    if diffs:
                        print(f"   📊 效果反馈调权: {diffs}")
                    weights = perf_adjusted
                print(f"   📅 赛季节奏: {label} (月份{month}, 权重: {weights})")
                return weights, label

        # Default: balanced
        return {"热点球评": 1.0, "转会资讯": 1.0, "排行榜": 1.0, "八卦趣事": 1.0, "战术解析": 1.0}, "常规赛季"
    except Exception as e:
        print(f"   ⚠️  加载赛季权重失败: {e}")
        return None, ""


# ============================================================
# 品牌手册（单一事实源）加载与渲染
# 所有"球评人老六"的人设/口吻/立场/红线/受众/栏目/钩子/配比集中维护在
# config/brand_manual.yaml，本模块读取后渲染成文本，注入到选题与改写 prompt，
# 根治"AI 偷懒/无魂"——人设定义只改一处即可全局生效。
# ============================================================
_BRAND_MANUAL_DATA = None  # 缓存原始 dict，避免每次调用重复读盘


def _get_brand_manual_data():
    """读取 config/brand_manual.yaml，返回 dict（带模块级缓存）。文件缺失/解析失败返回 {}。"""
    global _BRAND_MANUAL_DATA
    if _BRAND_MANUAL_DATA is not None:
        return _BRAND_MANUAL_DATA
    path = PROJECT_ROOT / "config" / "brand_manual.yaml"
    data = {}
    if path.exists():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                data = {}
        except Exception as e:
            log.warning(f"品牌手册加载失败，跳过注入: {e}")
            data = {}
    _BRAND_MANUAL_DATA = data
    return data


def _render_brand_manual_node(node, indent):
    """递归渲染品牌手册节点为可读文本（LLM 上下文友好）。"""
    pad = "  " * indent
    lines = []
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, (dict, list)):
                lines.append(f"{pad}- {k}：")
                lines.extend(_render_brand_manual_node(v, indent + 1))
            else:
                lines.append(f"{pad}- {k}：{v}")
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                lines.extend(_render_brand_manual_node(item, indent))
            else:
                lines.append(f"{pad}- {item}")
    else:
        lines.append(f"{pad}{node}")
    return lines


def _render_brand_manual(data):
    """将品牌手册 dict 渲染为带分节标题的文本块。"""
    out = []
    for section, body in data.items():
        title = section.replace("_", " ").strip()
        out.append(f"### {title}")
        out.extend(_render_brand_manual_node(body, 1))
        out.append("")
    return "\n".join(out).strip()


def load_brand_manual():
    """返回渲染后的品牌手册文本块；无内容时返回空串（调用方据此决定是否注入）。"""
    data = _get_brand_manual_data()
    if not data:
        return ""
    return _render_brand_manual(data)


def load_topic_category_quota():
    """从 config/ratio_config.yaml 派生 topic_category 轴的选题配额提示（2026-12-14）。

    为什么需要：content_type（content_mix）与 topic_category（ratio_tuner）是**两个
    不相交的轴**。prompt 原本只约束 content_type（每批 1 篇数据对比），配比目标
    （战报 10% / 转会 30%）只写在 config 里、从未进入选题决策——于是 content_type
    轴上战报 0%、topic_category 轴上战报 37%，`verify_topic_mix` 常年 FAIL。

    数字全部从 config 派生，不写死（守「同一量一处定义」）：目标占比来自
    `选题类型配比`，单批上限来自 `config/topic_category.yaml` 的 `单批软上限`。
    只读不写、不缓存：调参器改了 config 后下次选题即生效。
    """
    try:
        rc = yaml.safe_load((PROJECT_ROOT / "config" / "ratio_config.yaml").read_text(
            encoding="utf-8")) or {}
        tc = yaml.safe_load((PROJECT_ROOT / "config" / "topic_category.yaml").read_text(
            encoding="utf-8")) or {}
    except Exception as e:
        log.warning(f"topic_category 配额加载失败，跳过注入: {e}")
        return ""
    pct = rc.get("选题类型配比") or {}
    caps = tc.get("单批软上限") or {}
    if not isinstance(pct, dict) or not pct:
        return ""

    scoreline = int(pct.get("战报比分") or 0)
    transfer = int(pct.get("转会官宣") or 0)
    lines = [
        "## 选题类型配额（topic_category 轴 · 与内容类型分开的另一个维度）",
        "同一篇稿子既有「内容类型」（热点球评/数据对比…）也有「选题类型」"
        "（战报比分/转会官宣/中国足球/冲突舆情/未分类）。两者是不同维度，都要满足。",
        f"- 按近 14 天的滚动视角，选题类型占比向目标靠拢：战报比分≈{scoreline}%、"
        f"转会官宣≈{transfer}%、中国足球≈{int(pct.get('中国足球') or 0)}%、"
        f"冲突舆情≈{int(pct.get('冲突舆情') or 0)}%、未分类≈{int(pct.get('未分类') or 0)}%。",
    ]
    if scoreline:
        lines.append(f"- 战报比分 CTR 最低且无爆款，**每批最多 {int(caps.get('战报比分') or 1)} 篇**；"
                     "有比赛日也只挑最值得写的一场，其余比赛改用「数据对比」或人的角度，"
                     "不要每场都写成比分播报。")
    if transfer:
        lines.append(f"- 转会官宣 CTR 最高，优先给够配额：无比赛日或转会窗期，"
                     f"每批尽量含 1 篇转会；素材不足时如实少写，不编造官宣。")
    lines.append("- 以上是流量优化目标，不是硬性禁发：拿不到真实素材时按实际情况写，"
                 "宁可少一篇也不凑数、不臆造。")
    return "\n".join(lines)


def get_brand_style_guide():
    """从品牌手册的 columns 派生 style_guide（content_type → 风格引导），
    保留三大核心类型的兜底文案，新增栏目自动纳入。"""
    defaults = {
        "热点球评": "像赛后和球友喝酒复盘——先讲最刺激的瞬间，再拆关键战术细节，最后给个不带套路的结论。",
        "转会资讯": "像球迷群里的八卦——重点是「为什么」和「影响」。有趣不编造，有逻辑不学术。",
        "八卦趣事": "聚焦一个侧面、一个瞬间、一个画面。用细节和情绪让读者有代入感。",
    }
    data = _get_brand_manual_data()
    columns = data.get("columns", {}) if isinstance(data, dict) else {}
    style_guide = dict(defaults)
    if isinstance(columns, dict):
        for ct, c in columns.items():
            if isinstance(c, dict) and c.get("style"):
                style_guide[ct] = c["style"]
    return style_guide


def get_brand_series():
    """从品牌手册的 series_playbook 派生 (id->series_dict, max_per_batch)。

    用于维度2 连载引擎：改写环节按 series_id 查系列名/主题注入追更提示，
    监控环节校验同批同系列不超过上限。
    """
    data = _get_brand_manual_data()
    sp = data.get("series_playbook", {}) if isinstance(data, dict) else {}
    if not isinstance(sp, dict):
        sp = {}
    series = sp.get("series", []) if isinstance(sp, dict) else []
    max_per = sp.get("max_per_batch", 1)
    by_id = {}
    if isinstance(series, list):
        for s in series:
            if isinstance(s, dict) and s.get("id"):
                by_id[s["id"]] = s
    return by_id, max_per


def _apply_performance_boost(weights):
    """根据 performance_log.json 的历史阅读数据，自动微调选题权重。

    规则：
    - 读取最近7天的效果数据
    - 计算每篇 content_type 的平均阅读量
    - 如果某 content_type 平均阅读 > 全局均值 20%，权重 +0.3
    - 如果某 content_type 平均阅读 < 全局均值 20%，权重 -0.2
    - 权重范围限制在 [0.3, 3.0] 之间
    """
    perf_path = OUTPUT_DIR / "performance_log.json"
    if not perf_path.exists():
        return weights

    try:
        perf = json.loads(perf_path.read_text())
        articles_data = perf.get("articles", {})
        if not articles_data:
            return weights

        # Group by content_type: need to read metadata to map article index -> content_type
        type_stats = {}  # content_type -> [reads]
        for key, p in articles_data.items():
            reads = p.get("reads", 0)
            if reads <= 0:
                continue
            date_str = p.get("date", "")
            idx = p.get("index", 0)
            # Read metadata to get content_type
            meta_path = OUTPUT_DIR / date_str / "metadata.json"
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text())
                    for a in meta.get("articles", []):
                        if a.get("index") == idx:
                            ct = a.get("content_type", "")
                            if ct:
                                type_stats.setdefault(ct, []).append(reads)
                            break
                except Exception:
                    pass

        if not type_stats:
            return weights

        # Calculate per-type average
        type_avg = {ct: sum(vs)/len(vs) for ct, vs in type_stats.items()}
        global_avg = sum(type_avg.values()) / len(type_avg)

        # Apply boost/reduction
        for ct, avg_reads in type_avg.items():
            if ct in weights:
                ratio = avg_reads / global_avg if global_avg > 0 else 1.0
                if ratio > 1.2:
                    weights[ct] = min(3.0, weights[ct] + 0.3)
                elif ratio < 0.8:
                    weights[ct] = max(0.3, weights[ct] - 0.2)

        return weights
    except Exception:
        return weights


def send_wxpusher(title, content):
    """生成结果通知。统一走 wxpusher_notify，与 publisher.py 完全同口径。

    2026-12-09：自检落盘证据 code=1001「appToken不正确」证明推送一直被拒收，
    旧实现只判 HTTP 200 把凭证失效藏成「成功」。统一模块负责 code 校验、
    失败分类（凭证不重试/网络退避重试）与送达留证；失败不改主任务退出码。
    """
    return wxpusher_notify.send(WXPUSHER_APPTOKEN, WXPUSHER_UID, title, content)


def _resolve_batch_quota(batch_mode, date_str):
    """解析本批篇数上限（策略手册第五章 / 计划 12.1）。

    常态每批 2 篇；仅周四或 S 级事件可加发（加发原因可用环境变量
    FOOTBALL_UPLIFT_REASON 显式指定，取值须落在白名单内）。
    非阻断（计划九）：解析异常一律回落到常态上限，绝不中断发布。
    """
    fallback = {"batch": batch_mode, "max_articles": 2, "uplifted": False,
                "reason": None, "requested_reason": None, "normal_max": 2,
                "uplift_max": 2, "weekly_limit": 0, "weekly_used": 0,
                "detail": "常态 2 篇（篇数纪律不可用，按保守值继续）", "source": ""}
    try:
        import batch_quota
        reason = (os.environ.get("FOOTBALL_UPLIFT_REASON") or "").strip() or None
        try:
            weekday = datetime.strptime(date_str, "%Y-%m-%d").weekday()
        except Exception:
            weekday = None
        return batch_quota.decide(
            batch_mode, weekday=weekday, uplift_reason=reason,
            weekly_uplifted=batch_quota.weekly_uplifted(date_str))
    except Exception as e:
        print(f"   ⚠️ 篇数纪律解析异常（按常态 {fallback['max_articles']} 篇继续）: {e}")
        return fallback


def get_batch_columns(batch_mode):
    """Get column configs for a given batch from BATCH_CONFIG.

    Returns list of column dicts (one per article slot), each containing
    full column metadata: column_id, column_name, writing_style, word_count, etc.
    Returns None if batch_mode is not a valid batch name.
    """
    if batch_mode not in BATCH_CONFIG:
        return None
    return BATCH_CONFIG[batch_mode]



def get_cross_batch_covered(date_str):
    """Check what earlier batches today have already published.

    Returns dict with covered content_types, teams, players, keywords, and titles
    so the current batch can avoid duplication.
    """
    covered = {"content_types": set(), "teams": set(), "players": set(),
               "keywords": set(), "titles": set(), "batch_count": 0,
               "event_signatures": set(), "title_prefixes": set(),
               "fixture_pairs": set(), "hot_event_keys": set()}
    meta_path = OUTPUT_DIR / date_str / "metadata.json"
    if not meta_path.exists():
        return covered
    try:
        meta = json.loads(meta_path.read_text())
        for a in meta.get("articles", []):
            ct = a.get("content_type", "")
            if ct:
                covered["content_types"].add(ct)
            title = a.get("title", "")
            if title:
                covered["titles"].add(title[:30])
                covered["title_prefixes"].add(title[:6])
                sig = build_match_signature(title)
                if sig:
                    covered["event_signatures"].add(sig)
            for kw in a.get("keywords", []):
                covered["keywords"].add(kw.lower())
            for tag in a.get("tags", []):
                covered["keywords"].add(tag.lower())
            # 队名两路取并集：标题走中文最长匹配（「米兰」不吃「国际米兰」），
            # 关键词/标签走跨语言归一（keywords 常是英文 "Napoli"，标题是中文
            # 「那不勒斯」，只认中文就会漏掉整条已发记录）。
            #
            # 这里原先用 constants.WIKI_TEAMS 做 `team in title`——那张表只有 15 支队，
            # 那不勒斯/拉齐奥/科莫/朗斯都不在里面。2026-11-06 同一场 Lazio vs Napoli
            # 在晨读与午间各写了一篇，`covered["teams"]` 全程是空的，这是直接原因。
            ents = set(data_chart.alive_owners(title.lower())) if title else set()
            ents |= team_names.teams_in_tokens(
                list(a.get("keywords") or []) + list(a.get("tags") or []))
            covered["teams"] |= ents
            # 「今天写过哪几场」：两队同时出现即记为一场对阵，供确定性供给按对阵去重
            if len(ents) >= 2:
                covered["fixture_pairs"].add(frozenset(ents))
            # 热点事件键（零级·热点）：同一件热搜事件当天只写一次，
            # 否则「C罗退役」会在晨读、午间、晚间各写一遍。
            if a.get("hot_event_key"):
                covered["hot_event_keys"].add(str(a["hot_event_key"]))
            for player in WIKI_PLAYERS:
                if player in title:
                    covered["players"].add(player)
        # 「今天跑过几批」要算上**生成过但没发出去**的批次：completed 现在只记
        # 发布成功的批次（2026-11-06 起），只用它会让配额判断误以为今天只跑了一批。
        covered["batch_count"] = len(set(meta.get("batches_completed") or [])
                                      | set(meta.get("batches_generated") or []))
    except Exception:
        pass
    if covered["content_types"]:
        print(f"   跨批次去重: 今日已有 {len(meta.get('articles', []))} 篇, "
              f"覆盖品类: {', '.join(covered['content_types'])}")
    return covered


def get_yesterday_keywords(date_str):
    """Get yesterday's article keywords for cross-day dedup.

    Returns set of lowercase keywords/tags from the previous day's metadata.
    Used by select_topics() as a hard filter to prevent same-match repeat across days.
    """
    yesterday_kw = set()
    try:
        from datetime import timedelta
        dt = datetime.strptime(date_str, "%Y-%m-%d") - timedelta(days=1)
        meta_path = OUTPUT_DIR / dt.strftime("%Y-%m-%d") / "metadata.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text())
            for a in meta.get("articles", []):
                for kw in a.get("keywords", []):
                    yesterday_kw.add(kw.lower())
                for tag in a.get("tags", []):
                    yesterday_kw.add(tag.lower())
            if yesterday_kw:
                print(f"   跨天去重: 昨日的 {len(meta.get('articles', []))} 篇覆盖 "
                      f"{len(yesterday_kw)} 个关键词，将过滤今日同类选题")
    except Exception:
        pass
    return yesterday_kw


def save_batch_state(date_str, batch_name, articles_saved):
    """记录「本批**已生成**」，刻意**不**写 ``batches_completed``。

    2026-11-06 事故：这里原本写 ``batches_completed``，生成一成功就把批次标成完成。
    当天 noon 批次因为配图相关性硬项失败，发布步骤被整段跳过，可 metadata 早在
    步骤 28「生成完成元数据回写」时就把 noon 提交进了仓库（本函数在保存成稿时
    就已写入）。幂等保护据此认定「noon 今日已完成」：兜底 cron 不重跑、人工补发
    被跳过——当批两篇稿永久丢失。

    所以「已生成」与「已完成」必须是两个字段：
    * ``batches_generated`` —— 本函数写，只说明这批跑过、成稿落盘，供审计；
    * ``batches_completed`` —— 只由发布成功后的 ``scripts/mark_batch_completed.py``
      写入（batch.yml「回写批次状态」步骤），也是幂等保护的唯一依据。

    代价：生成成功但发布失败的批次，兜底 cron 会重新生成一遍（多烧一次额度）。
    这比静默丢批好——稿子没发出去，本来就必须重来。
    """
    meta_path = OUTPUT_DIR / date_str / "metadata.json"
    existing = {}
    if meta_path.exists():
        try:
            existing = json.loads(meta_path.read_text())
        except Exception:
            pass
    generated = existing.get("batches_generated") or []
    if batch_name not in generated:
        generated.append(batch_name)
    existing["batches_generated"] = generated
    existing["last_batch"] = batch_name
    existing["last_updated"] = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    try:
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2))
        print(f"   批次生成记录已更新: generated={', '.join(generated)}"
              f" / completed={', '.join(existing.get('batches_completed') or []) or '（无）'}")
    except Exception as e:
        print(f"   ⚠️  批次状态保存失败: {e}")


def get_column_for_date(date_str, content_type=None):
    """Get the weekly column for a given date.

    Returns (column_dict, is_match) where column_dict is the column config
    and is_match indicates whether the column suits the given content_type.
    """
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    weekday = dt.weekday()  # 0=Mon, 6=Sun
    column = WEEKLY_COLUMNS.get(weekday)
    if not column:
        return None, False
    if content_type:
        is_match = content_type in column.get("best_with", [])
        return column, is_match
    return column, True


def _assign_columns_to_topics(topics, batch_mode):
    """Assign each topic its corresponding column based on slot position.

    Each topic gets its column metadata (column_id, column_name, writing_style,
    style_detail, word_count, interaction_type, etc.) injected directly into
    the topic dict. This replaces the old single-column assignment — now ALL
    topics get their batch-specific column.

    When batch_mode is 'auto' or not in BATCH_CONFIG, this is a no-op.
    """
    if not topics or batch_mode not in BATCH_CONFIG:
        return

    batch_cfg = BATCH_CONFIG[batch_mode]
    slots = batch_cfg["slots"]

    n_slots = len(slots)
    for i, topic in enumerate(topics):
        # 动态条数可能超过固定栏目数：循环复用栏目，避免越界导致后续话题缺失栏目元数据
        slot = slots[i % n_slots]
        topic["_column_id"] = slot["column_id"]
        topic["_column_name"] = slot["column_name"]
        topic["_column_icon"] = slot["icon"]
        topic["_writing_style"] = slot["writing_style"]
        topic["_style_detail"] = slot["style_detail"]
        topic["_word_count_range"] = slot["word_count"]
        topic["_interaction_type"] = slot["interaction_type"]
        topic["_interaction_guidance"] = slot["interaction_guidance"]
        topic["_topic_domain"] = slot["topic_domain"]
        topic["_topic_guidance"] = slot["topic_guidance"]
        topic["_data_source_hint"] = slot["data_source_hint"]
        topic["_batch_name"] = batch_cfg["name"]
        topic["_batch_time"] = batch_cfg["time"]
        topic["_reader_scenario"] = batch_cfg["reader_scenario"]
        topic["_overall_tone"] = batch_cfg["overall_tone"]
        # Map column to legacy content_type for metadata compatibility
        topic["content_type"] = topic.get("content_type", "八卦趣事")

    column_names = [t.get("_column_name", "?") for t in topics[:len(slots)]]
    print(f"   📰 栏目分配: {', '.join(column_names)} ({batch_cfg['name']}·{batch_cfg['time']})")


def select_topics(match_data, topic_history=None, preferred_types=None, season_weights=None, cross_batch_covered=None, season_label="", topic_count=3, yesterday_keywords=None):
    print(f"\n[2/5] LLM 话题筛选 (TokenHub 多模型轮换, target={topic_count}篇)...")
    lines = []
    for league, matches in sorted(match_data.get("fixtures_by_league", {}).items()):
        lines.append(f"\n## {league}")
        for m in matches:
            hg, ag = m.get("home_score"), m.get("away_score")
            # Convert UTC match time to Beijing time for the prompt
            utc_date = m.get("utc_date", "")
            cst_time = ""
            if utc_date:
                try:
                    from datetime import datetime, timezone, timedelta
                    dt_utc = datetime.fromisoformat(utc_date.replace("Z", "+00:00"))
                    dt_cst = dt_utc + timedelta(hours=8)
                    cst_time = dt_cst.strftime("(%m-%d %H:%M 开球)")
                except Exception:
                    pass
            lines.append(f"  {m['home_team']} {hg}-{ag if hg is not None else 'vs'} {m['away_team']} {cst_time}")

    # 新闻/转会/花边文章标题：始终展示，作为非比赛话题的选题素材
    #
    # 2026-12-09 补正文摘要：此前**只喂标题**，于是模型能摘的数字只剩标题里的
    # 裁判统计（近20场4红102黄）——而「36战16球10助攻」「近10场4胜3平3负」
    # 「场均9891人」这些真正能当过程锚点的数字全在正文里，模型根本看不见。
    # 这就是数据对比稿「手里没数字、只能写静态量、锚点 0」的结构性原因：
    # 不是它不会写，是喂料时把过程数据过滤掉了。
    #
    # 只摘**含数字的句子**（不是整段正文）：标题素材只需要数字上下文，
    # 整段灌进去既涨 token 又给模型编造的余地。总字数硬上限 1500 字。
    news_lines = []
    _snippet_budget = {"chars": 1500, "articles": 0}
    news_articles = match_data.get("news_articles", [])
    if news_articles:
        news_lines.append("\n## 📰 今日足球新闻（含转会/花边/战报，选材重要来源）")
        for art in news_articles[:20]:
            title = art.get("title", "")
            if title:
                news_lines.append(f"  - {title}")
                _sn = _take_digit_snippets(art.get("article_text") or "",
                                           budget=_snippet_budget)
                if _sn:
                    news_lines.append(f"      正文数据：{' / '.join(_sn)}")
    elif match_data.get("data_source") == "dongqiudi":
        # 懂球帝降级路径：文章在 all_fixtures 中
        news_lines.append("\n## 📰 今日懂球帝文章（选材来源）")
        for f in match_data.get("all_fixtures", [])[:20]:
            title = f.get("article_title", "")
            if title:
                news_lines.append(f"  - {title}")
                _sn = _take_digit_snippets(f.get("article_text") or "",
                                           budget=_snippet_budget)
                if _sn:
                    news_lines.append(f"      正文数据：{' / '.join(_sn)}")
    if _snippet_budget["articles"]:
        print(f"   📊 素材正文进 prompt：{_snippet_budget['articles']} 篇带数字句子，"
              f"共 {1500 - _snippet_budget['chars']} 字（上限 1500）")

    history_text = ""
    if topic_history and (topic_history.get("titles") or topic_history.get("teams") or topic_history.get("players")):
        history_text = "\n## ⚠️ 过去7天已报道（必须避开，不可重复）\n"
        if topic_history.get("titles"):
            sampled = list(topic_history["titles"])[:6]
            history_text += "已写标题: " + " | ".join(sampled) + "\n"
        if topic_history.get("teams"):
            history_text += "已覆盖球队: " + ", ".join(sorted(list(topic_history["teams"])[:10])) + "\n"
        if topic_history.get("players"):
            history_text += "已覆盖球员: " + ", ".join(sorted(list(topic_history["players"])[:10])) + "\n"

    # Cross-day dedup: emphasize yesterday's content so LLM avoids suggesting the same match
    if yesterday_keywords:
        yesterday_sample = list(yesterday_keywords)[:20]
        history_text += "\n## 🚫 昨日已报道的赛事（严禁今日再次选择相同比赛）\n"
        history_text += "昨日关键词: " + ", ".join(sorted(yesterday_sample)) + "\n"
        history_text += "如果今日的比赛数据中包含昨日已报道的同一场比赛，必须选择其他比赛。同一场比赛连续两天报道是绝对禁止的。\n"

    # Cross-batch dedup: tell LLM what today's earlier batches already published
    cross_batch_text = ""
    if cross_batch_covered and (cross_batch_covered.get("titles") or cross_batch_covered.get("keywords")):
        cross_batch_text = "\n## 🚫 今日已发布（严禁任何重复或变体）\n"
        if cross_batch_covered.get("titles"):
            today_titles = list(cross_batch_covered["titles"])[:5]
            cross_batch_text += "今日已发标题: " + " | ".join(today_titles) + "\n"
        if cross_batch_covered.get("keywords"):
            today_kw = list(cross_batch_covered["keywords"])[:15]
            cross_batch_text += "今日覆盖关键词: " + ", ".join(today_kw) + "\n"
        cross_batch_text += "禁止选择与上述标题或关键词重叠的新选题。\n"

    # Season weights hint
    weight_hint = ""
    if season_weights:
        high_types = [f"{ct}({w:.1f})" for ct, w in sorted(season_weights.items(), key=lambda x: -x[1]) if w >= 1.2]
        low_types = [f"{ct}({w:.1f})" for ct, w in sorted(season_weights.items(), key=lambda x: x[1]) if w < 0.8]
        if high_types or low_types:
            weight_hint = "\n## 赛季权重指引\n"
            if high_types:
                weight_hint += f"优先选择: {', '.join(high_types)}\n"
            if low_types:
                weight_hint += f"降低频率: {', '.join(low_types)}\n"

    # Season-aware guidance: 不同赛季节奏给 LLM 不同的选题侧重
    season_guidance = ""
    if season_label == "休赛期过渡":
        season_guidance = """
## 📌 休赛期选题指引（新赛季未开始）
当前是赛程空窗期，注意：
1. ✅ 夏季/冬季转会窗是最大热点 — 优先选转会相关话题
2. ✅ 球员场外花边、经典回顾、赛季前瞻正当其时
3. ✅ 中超/中甲/中乙等中国联赛可选 — 前提是懂球帝/直播吧当日有相关源文章
4. ✅ **2034杯（全国青少年足球锦标赛）** — 近期热度高，如懂球帝/直播吧有相关文章可选
5. ❌ 不要从比赛比分中"创造"话题 — 所有话题必须有对应源文章
6. ⚠️ 2034杯等青少年赛事：只能写赛事氛围、感人故事、整体趋势，**绝对不能对具体小球员做"天赋""前途""技术"等断言**
"""
    elif season_label == "新赛季进行期":
        season_guidance = """
## 📌 新赛季选题指引（五大联赛 + 欧联/欧冠进行中）
当前新赛季已开打，内容应多维覆盖，避免单一维度堆砌：
1. ✅ 赛程赛况：当日/近期比赛结果、积分榜变化、争冠/保级/出线形势
2. ✅ 转会动态：关窗前后签约、租借、续约、解约（结合夏窗/冬窗节点）
3. ✅ 球员八卦：场外花边、伤病、更衣室、个人生活
4. ✅ 比赛分析：战术解读、数据复盘、关键球员表现与趋势
5. ⚠️ 同一场比赛不要既写"赛果"又写"分析"两篇雷同稿——换角度或换比赛
6. ❌ 不要从比赛比分中"创造"话题——所有话题必须有对应源文章
"""

    # Season-aware diversity hint（注入到"内容多样性铁律"中，替换原先写死的休赛期文案）
    if season_label == "休赛期过渡":
        season_focus_text = "- 非比赛话题（转会传闻、球员趣事、经典回顾）优先选择——休赛期读者更爱看这些"
    elif season_label == "新赛季进行期":
        season_focus_text = ("- 新赛季进行中：多维覆盖赛程赛况、转会动态、球员八卦、比赛分析（战术/数据），"
                             "避免只写单一维度；有真实比赛的优先写赛果与看点，无比赛的用转会/八卦/前瞻填充")
    else:
        season_focus_text = ("- 比赛话题与非比赛话题按当日素材质量自然配比，优先选最具话题性的事件；"
                             "转会/八卦类素材丰富时适当提高其占比")

    # P1-6 内容类型再平衡指引（赛季感知，动态注入，非阻断由 warn_type_balance 监控）
    type_balance_hint = ""
    if season_label == "新赛季进行期":
        type_balance_hint = """
## 📌 内容类型再平衡（P1-6）
新赛季进行期：热点球评设下限（≥40%）、转会资讯+八卦趣事设上限（合计 ≤50%），
避免场外话题霸屏；同一批 ≥3 篇至少覆盖 2 个不同品类。
"""
    elif season_label == "休赛期过渡":
        type_balance_hint = """
## 📌 内容类型再平衡（P1-6）
休赛期：转会资讯+八卦趣事为主力，热点球评为辅；不要硬凑比赛稿。
"""

    # 槽位驱动的候选结构要求（2026-12-09）。这是 preferred_types 第一次真正生效：
    # 此前参数被接收、函数体一次没用过，等于 data 槽从来没被「点名要过候选」。
    # 措辞刻意留了退路 —— 素材没有就少给，绝不允许为了填槽位编数字。
    type_structure_hint = ""
    if preferred_types:
        _groups = [tuple(g) for g in preferred_types if g]
        if _groups:
            _rows = "\n".join(f"- 槽位{i}：{' / '.join(g)}"
                              for i, g in enumerate(_groups, 1))
            type_structure_hint = f"""
## 📌 本批类型结构要求（槽位驱动 · 优先满足）
本批的槽位需要覆盖下列类型，**每个槽位至少给 1 条对应类型的候选**：
{_rows}

- 「数据对比」的判据：素材里有**可对比的数字**（两队积分/排名、两名球员同期数据、
  两个时期的战绩），能写出 A 与 B 的落差。
- **优先选含过程统计的素材**：近 N 轮战绩、连丢/连进几球、积分分差、替补贡献、
  补时绝杀、半场比分被改写、门将扑救次数——这类才能写出读者还不知道的过程；
  纯静态对比（身价、年龄、历史总榜）也能写，但标题只能走对照，
  不许硬塞「第几分钟」「连败几场」。
- **槽位之间互相独立**：某一型素材不足时，只少给这一型，其他槽位照常给满。
  绝不允许因为一个槽位凑不齐就整批不给候选（12-09 实测：素材里抽掉带数字的标题后，
  模型直接返回 0 条，连带把能写的热点球评也一起放弃了）。
- 素材里确实没有可对比数字时，**如实不选这一型**，宁可少一条候选，**不许编数字**。
"""

    # 数字写法（2026-12-09，对标虎扑 [流言板] 的「指标+双值」写法）：
    # 一直生效，不挂在 preferred_types 上 —— 这是**所有**类型的标题都适用的
    # 写法要求，挂在槽位块里会让「没传 preferred_types 的调用」完全看不到。
    number_rule_hint = """
## 📐 数字写法（写标题和 key_numbers 时遵守）
- **带参照系**：素材里同时给了联赛均值/排名/对手同项时，写成「本值（参照）」；
  素材没给参照就**只写本值**，不许自己求平均、不许按印象估联赛水平。
- **反差优先**：多个数字里优先选**和读者预期相反**的那个（少打一人却控球占优、
  射门少一半却赢了），不要选最顺手的比分。
- **不写无信息量的数字**：开球时间、轮次、日期单独出现时不要写进标题。
"""

    prompt = f"""你是头条号足球博主"球评人老六"。以下是 {match_data['date']} 的选题素材。

{metric_sheet.prompt_block()}

## 📰 今日懂球帝/直播吧文章（主要选题来源）
❗ 核心规则：必须从下方文章列表中选话题，不能从比赛比分中自创话题。{"".join(news_lines)}

## 📊 今日比赛结果（仅作背景参考，不是选题来源）
{"".join(lines)}

⚠️ 注意：只显示了已结束的比赛(FT/AET/PEN)。进行中的比赛显示为"vs"，不要选作选题。

{history_text}
{cross_batch_text}
{weight_hint}
{season_guidance}
{type_balance_hint}
{type_structure_hint}
{number_rule_hint}

📌 **内容多样性铁律（最重要规则）**：
- {topic_count} 个话题必须是 {topic_count} 个不同的事件——不能都是同一场比赛或同一转会故事
{season_focus_text}
- 如果当日素材中有转会新闻或场外话题，优先选择非比赛内容

⚠️ 去重铁律：
- 禁止2个话题围绕同一核心事件/同一核心球员/同一转会故事展开
- 举例：如果第1篇写"姆巴佩去皇马"，第2篇就不能再写"姆巴佩的薪资谈判"
- {topic_count}个话题的核心关键词集合交集必须为空
- 如果当日素材不够{topic_count}个完全不同的主题，宁可减少话题数也不要凑近似话题

风格要求：像老球迷喝酒聊天一样自然，有明确立场和情绪，不骑墙、不套模板。
避免：任何过去7天已报道过的球队/球员/话题。

⚠️ 选题时效性（必读）：
当前日期：{match_data['date']}
- 如果选题是关于"转会传闻""某球员可能离开某队""某球队有意收购"等，必须判断该事件是否已经过时。
- 例如：如果某球员2-3年前就被传转会且很可能已经完成了转会，不应再炒冷饭写"传闻该球员将转会"——这是过时信息。
- ✅ 可以从"事后复盘"角度写已完成的转会（如"XX当初加盟XX后改变了什么"），但不能写"即将转会/有望加盟"等正在进行时。
- ✅ 如果不确定该事件是否最新，写"此前有报道称"并用过去时表述。

输出纯JSON数组：
[{{"title": "标题(15-25字)", "angle": "切入角度+明确态度", "keywords": ["英文关键词"], "keywords_cn": ["中文关键词"], "content_type": "热点球评/数据对比/排行榜/转会资讯/八卦趣事/战术解析", "key_numbers": ["从上面素材（**包括「正文数据」行**）里摘的、可直接写进标题的数字。**先摘过程型，再考虑静态量**：过程型 = 第N分钟 / 连丢或连进N球 / 近N轮N胜 / 补时绝杀 / 半场X-X后被改写 / N次扑救 / 染红罚下 / 点球大战比分；静态量 = 身价 / 年龄 / 历史总榜 / 总场次。只给素材里真有的，摘不到给空数组，绝不编"], "title_number": "从 key_numbers 里挑 **1 个反差最大的**（读者看到会觉得「居然是这样」的那个），原样复制不得改写；摘不到给空字符串", "score": 90, "controversy_level": "high/medium/low", "target_emotion": "愤怒/骄傲/怀旧/震惊/感动/好奇", "resonance_angle": "国足情结/老球迷身份认同/世界杯经典时刻/名帅名宿沉浮/无", "series_id": "guozu-chronicle/wc-classics/old-fan-night/无", "why_pick": "为什么选这个角度(20字)"}}]
只输出JSON。"""

    topic_selector_prompt = load_prompt_template("topic_selector.txt")
    if not topic_selector_prompt:
        topic_selector_prompt = "你是头条号足球博主'球评人老六'，有态度、有人味、不骑墙。严格按要求分配内容类型，避开历史话题。只输出JSON。"

    # 维度1：品牌手册单一事实源——注入人设/口吻/立场/红线/栏目/钩子/配比
    brand_manual_block = load_brand_manual()
    if brand_manual_block:
        topic_selector_prompt = (
            topic_selector_prompt
            + "\n\n## 品牌手册（球评人老六 · 单一事实源，选题须遵循）\n"
            + brand_manual_block
        )

    # 维度2：topic_category 轴配额（2026-12-14）。此前配比目标只在 config 里、
    # 从未进入选题 prompt，导致战报 37% / 转会 10% 长期超标（verify_topic_mix 红）。
    # 数字全部从 config 派生，不在这里写死；软闸门，不阻断发布、不交 0 篇。
    _quota_block = load_topic_category_quota()
    if _quota_block:
        topic_selector_prompt = topic_selector_prompt + "\n\n" + _quota_block

    messages = [
        {"role": "system", "content": topic_selector_prompt},
        {"role": "user", "content": prompt}
    ]
    # Multi-model rotation on JSON parse failure / empty response.
    # Default order = constants.LLM_JSON_CANDIDATES（deepseek > kimi > hy/mimo/step > glm）
    try:
        topics, _model_used = call_llm_json(messages, LLM_JSON_CANDIDATES, temperature=0.7, max_tokens=2048)
    except ValueError as e:
        print(f"   ❌ 所有 LLM 候选均未能返回可用 JSON: {e}")
        print("   跳过LLM选题")
        return []
    if topics and isinstance(topics, dict) and "title" in topics:
        topics = [topics]  # LLM returned single object instead of array
    if not isinstance(topics, list):
        topics = []
    # R11 选题分类（类别优先级前置）：判定不了的一律「未分类」，绝不猜
    for _t in topics:
        if isinstance(_t, dict):
            _t["_category"] = topic_category.classify(_t)
    # 漏斗第 1 层：LLM 原始候选（去重之前的口径 —— 去重吃掉多少要能单独看见）
    _funnel("llm", len(topics))

    # ============================================================
    # 去重：两道硬判据 + 一道告警（2026-11-06 收敛，见 dedup.py）
    # ============================================================
    # 原来这里串了 5 道（批内 40% / 跨批次 4 判据 / 昨日 40% / 7天指纹 / 7天 50%），
    # 其中 3 道是「关键词重叠率」—— LLM 自由生成的词，换个说法就绕过、同队不同事
    # 就误杀。供给本来就窄，错杀的代价比漏放高得多。
    # 现在硬判据只剩两条，都与措辞无关：**同一场比赛**（对阵键）与**同一件事**
    # （event_key = 实体 + 事件族）。关键词重叠改为只告警、不删题，并记进漏斗，
    # 以便日后用数据判断「到底该不该恢复硬拦」。
    topics, _dd = dedup.apply(
        topics,
        dedup.build_context(cross_batch_covered=cross_batch_covered,
                            topic_history=topic_history,
                            yesterday_keywords=yesterday_keywords))
    # 漏斗第 2 层：去重之后（detail 分「同场 / 同事件 / 同标题 / 弱判据告警」）
    _funnel("dedup", len(topics), **_dd)

    print(f"   筛选出 {len(topics)} 个话题:")
    for i, t in enumerate(topics):
        print(f"   {i+1}. [{t.get('content_type', 'N/A')}] {t['title'][:50]}")

    # 选题自报数字回素材核对（2026-12-09）：只有真出现过的数字才准进标题素材。
    # 放在去重之后、素材充分性之前 —— 前一步会删题（不必为被删的题核数字），
    # 后一步要按素材判够不够写（这时 key_numbers 已经干净）。
    try:
        _nk, _nd = _verify_topic_numbers(topics, match_data)
        if _nk or _nd:
            print(f"   🔢 选题数字核对：保留 {_nk} 个、丢弃 {_nd} 个"
                  f"（未在素材中出现的一律不算）")
    except Exception as e:
        print(f"   ⚠️ 选题数字核对异常（清空数字，不影响选题）: {e}")
        for _t in topics:
            if isinstance(_t, dict):
                _t["key_numbers"] = []

    # Check topic material sufficiency — reject topics that match_data can't support
    _n_mat = len(topics)
    topics = _check_topic_material_sufficiency(topics, match_data)
    # 漏斗第 3 层：素材充分性（事实层）
    _funnel("material", len(topics), 剔除=max(0, _n_mat - len(topics)))

    # 禁发类型前移（2026-11-09）：`content_mix.is_banned` 是「禁发」的唯一判据入口。
    # 此前只有出口闸门拦（save_articles_local → content_mix 项），一条历史回顾要跑完
    # dedup → material → batch_mix → 生成（花配额、花 token、花配图）才在出口被丢。
    # 出口那道**必须保留**：它防的是新通道绕过本层（11-06「闸门收口在出口」）。
    # 这不是新增规矩，是把已有的规矩提前一层执行。
    _keep, _banned = [], []
    for _t in topics:
        # 非法元素照旧交下游（prioritize 会过滤），这里不许因为一个脏元素整批崩
        if not isinstance(_t, dict):
            _keep.append(_t)
            continue
        _ct = _t.get("content_type")
        if content_mix.is_banned(_ct):
            _banned.append((_t.get("title", ""), _ct))
        else:
            _keep.append(_t)
    topics = _keep
    for _bt, _bct in _banned:
        print(f"   🚫 禁发类型: 丢弃「{_bt[:40]}」— content_type={_bct}（目标占比 0）")

    # R11 结论落地：有效选题（转会官宣/冲突舆情/中国足球）优先，战报比分减产
    topics, _cat_dropped = topic_category.prioritize(topics)
    # 漏斗第 4 层：类别层过滤（禁发类型 + topic_category 的战报比分软上限）
    #
    # 2026-12-09：加「类型分布」与「数据型候选」。此前这一层只记剩余条数，
    # 于是「data 槽降级」只能看到结果（本批少写 1 篇），看不到原因——
    # 53/82 批降级的排查被迫靠重跑复现。候选池里到底有没有数据型，
    # 必须在**过滤之后**留一个数，否则「没供给」和「被规则砍了」分不清。
    _type_dist: dict[str, int] = {}
    for _t in topics:
        _k = content_mix.type_of(_t, default="未分类")
        _type_dist[_k] = _type_dist.get(_k, 0) + 1
    _funnel("category", len(topics), 禁发=len(_banned),
            战报比分软上限=len(_cat_dropped or []),
            类型分布=_type_dist,
            数据型候选=_type_dist.get("数据对比", 0) + _type_dist.get("排行榜", 0))

    # ── P1-4 / P1-6 / 维度4 / 维度2: 非阻断监控（标题钩子 / 类型平衡 / 共鸣角度 / 系列连载）──
    warn_title_hook_distribution(topics)
    topic_category.warn_category_distribution(topics)
    title_positive.warn_adoption(topics)
    warn_type_balance(topics, season_label=season_label)
    warn_resonance_coverage(topics)
    warn_series_continuity(topics)

    return topics


_RE_DIGITS = re.compile(r"\d+")

# 参照系标记（2026-12-09）：出现这些词的数字项，读者会当成「与某个基准的比较」，
# 所以每个数字串都必须能在素材里找到。**这是核对清单，不是文案黑名单** ——
# 用来判断「要不要逐串核」，不禁止模型写参照（对标懂球帝的写法正需要它）。
_REF_MARKERS = ("平均", "场均", "联赛", "排第", "高于", "低于", "相比", "对比", "整体")

#: 过程词：句子命中即视为「过程型」（会被优先放进 prompt 的「正文数据」行）。
#: 与 `title_features.PROCESS_ANCHOR_PATTERNS` **不是同一张表**，也不试图一致：
#: 这里只是给「喂料排序」用的粗筛（宁可多收），判定锚点仍只走 title_features。
_PROC_HINT = re.compile(
    r"分钟|补时|绝杀|绝平|扳平|反超|破门|染红|红牌|罚下|扑救|"
    r"连(丢|进|失)\s?\d|轮(不胜|连败|不败|全胜)|半场|替补|伤退")


def _take_digit_snippets(text: str, *, budget: dict, max_n: int = 3,
                         max_chars: int = 48) -> list[str]:
    """从素材正文里抽「含数字的句子」，供选题 prompt 里的「正文数据」行。

    ## 为什么是句子而不是全文（2026-12-09）

    真机试跑时数据对比稿的锚点恒为 0，查下来不是模型不会写，而是**喂料就缺**：
    `select_topics` 只把 `article_title` 放进 prompt，正文里的
    「36战16球10助攻」「近10场4胜3平3负」「场均9891人」一条都没进去。
    模型手里只有标题上的裁判统计（近20场4红102黄），这类是静态区间量，
    `title_features` 不认它是过程锚点 —— 于是永远是 0。

    ## 为什么只取含数字的句子

    标题素材需要的只是「数字 + 它修饰什么」这层上下文，整段正文灌进去会
    ①涨 token（20 篇 × 上千字），②给模型编造的余地（正文里没数字的叙述
    它最容易顺手补一个）。`budget` 是共享的剩余字数（dict，跨篇累计），
    上限由调用方定，抽满即停 —— 宁可少喂，不许把 prompt 撑爆。
    """
    out: list[str] = []
    proc_buf: list[str] = []      # 含过程词的句子：先进 prompt（模型注意力优先给它们）
    static_buf: list[str] = []
    for sent in re.split(r"[。！？；\n]", text or ""):
        s = sent.strip()
        # 剥掉新闻电头（「直播吧12月6日讯」）：这里的日期不是可写进标题的事实，
        # 留着会让模型摘出「12月6日」这种既核对得过、又毫无信息量的数字。
        s = re.sub(r"^直播吧\s*\d{1,2}月\d{1,2}日讯[，,]?\s*", "", s)
        if not s or not re.search(r"\d", s):
            continue
        # 纯时间/轮次句（「15:00，J联赛第18轮」）信息量太低：模型会把它摘成
        # key_numbers，写进标题就是「15:00」这种没人点开的数字。判据是
        # 「去掉数字与标点后还剩几个字」，剩得少说明这句只是在报时间。
        # （开奖/赔率那类内容在**采集侧**剥掉，见 `SportsScraper.strip_betting_block`；
        #  本文件里不许出现那类词，提示词守卫零容忍 —— 见 verify_rule_coverage.H）
        if len(re.sub(r"[\d\s:：，,。、年月日第轮场次分秒＋+/／·.\-–—()（）]", "", s)) < 6:
            continue
        # 长句不能整句丢（2026-12-09 第二次试跑抓到的）：战报里最值钱的过程句
        # 「比赛第90+2分钟，0-1落后的町田泽维亚获得角球，门将谷晃生前插…」
        # 恰恰都是长句，按「超长就跳过」处理只剩「15:00」「0-0」这种废话数字，
        # 锚点永远是 0。改为**以第一个数字为中心截窗**：保留数字和它修饰的动作。
        if len(s) > max_chars:
            _m = re.search(r"\d", s)
            _start = max(0, _m.start() - 12)
            s = s[_start:_start + max_chars].strip()
        (proc_buf if _PROC_HINT.search(s) else static_buf).append(s)

    # 过程句先占位（上限内能放几句放几句），再回填静态句
    for s in proc_buf + static_buf:
        if len(out) >= max_n or len(s) > budget["chars"]:
            break
        out.append(s)
        budget["chars"] -= len(s)
    if out:
        budget["articles"] += 1
    return out


def _verify_topic_numbers(topics, match_data) -> tuple[int, int]:
    """选题自报的 ``key_numbers`` 必须在素材里真实出现过，否则丢弃。

    ## 为什么需要这道校验（2026-12-09）

    数据对比类 12 篇标题锚点 0 命中，根因不是标题不会写，是**它手里没有数字**：
    这类选题来自新闻而不是比赛，没有事实卡，`title_brief` 的 numbers 恒为空，
    模型只能写「21年后再拿分」这种静态量。让 LLM 从素材里摘数字是唯一合法来源，
    但它也会顺手从记忆里补一个 —— 「标题编造比正文编造更危险，因为不带上下文」。

    所以摘完之后必须回到素材核对：数字串在素材文本里找不到，就当它没说过。

    ## 判据

    只看「数字串是否在素材里出现」，不做语义匹配（语义匹配会引入第二套口径）。
    取该项里**最长的数字串**核对；整项都是单数字时要求每个都出现。
    这是**必要条件而非充分条件** —— 它保证数字不是模型凭空想的，
    至于这个数字用在该场比赛上对不对，由正文层的 fact_assert 兜。

    Returns:
        (保留条数, 丢弃条数)；素材读不到时全部丢弃并标 ``_numbers_unverified``
        （未判定按「不可用」处理，绝不当作「都核对过了」）。
    """
    chunks: list[str] = []
    for a in (match_data.get("news_articles") or []):
        if isinstance(a, dict):
            chunks.append(str(a.get("title") or ""))
            chunks.append(str(a.get("summary") or "")[:200])
            # 正文必须进核对语料（2026-12-09）：prompt 里已经喂了正文的
            # 「正文数据」行，若这里还只核对标题，模型从正文摘出的数字会被
            # 判成「素材里没出现过」全部丢弃 —— 改供给侧必须同步改核对侧。
            chunks.append(str(a.get("article_text") or "")[:800])
    for f in (match_data.get("all_fixtures") or []):
        if isinstance(f, dict):
            chunks.append(f"{f.get('home_team', '')} {f.get('home_score', '')} "
                          f"{f.get('away_score', '')} {f.get('away_team', '')}")
            chunks.append(str(f.get("article_text") or "")[:800])
            chunks.append(str(f.get("article_title") or ""))
    for _lg, _ms in (match_data.get("fixtures_by_league") or {}).items():
        for m in (_ms or []):
            if isinstance(m, dict):
                chunks.append(f"{m.get('home_team_zh') or m.get('home_team', '')} "
                              f"{m.get('home_score', '')} {m.get('away_score', '')} "
                              f"{m.get('away_team_zh') or m.get('away_team', '')}")
    corpus = " ".join(chunks)
    verified = bool(corpus.strip())

    kept = dropped = 0
    for t in topics or []:
        if not isinstance(t, dict):
            continue
        raw = t.get("key_numbers")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            raw = []
        good: list[str] = []
        ref_dropped: list[str] = []
        for n in raw:
            # 脏输入先挡掉：LLM 偶尔把 dict/list/None 塞进来，非整数浮点
            # （3.5）也不是「可写进标题的数字」——比分/轮次/排名都是整数。
            if n is None or isinstance(n, (bool, dict, list, tuple)):
                dropped += 1
                continue
            if isinstance(n, float) and not float(n).is_integer():
                dropped += 1
                continue
            s = str(n).strip()
            if not s:
                continue
            digs = _RE_DIGITS.findall(s)
            if not digs:
                dropped += 1                      # 一个数字都没有，不叫「可引用数字」
                continue
            if not verified:
                dropped += 1
                continue
            longest = max(digs, key=len)
            hit = all(d in corpus for d in digs) if len(longest) == 1 else longest in corpus
            # 带参照系的项要**逐串**核对（2026-12-09）。只核最长那串会漏掉参照：
            # 「场均1.43张，中甲整体1.9张」只要 1.43 在素材里就放行，
            # 那个 1.9 是模型按印象补的也照样过 —— 而恰恰是参照最容易编
            # （读者没法验证「联赛平均多少」）。参照系是我们**新增**的要求，
            # 新增要求就要新增核对，否则等于用新字段开了一条编造通道。
            if hit and any(m in s for m in _REF_MARKERS) and not all(d in corpus for d in digs):
                hit = False
                ref_dropped.append(s)
            if hit:
                good.append(s)
                kept += 1
            else:
                dropped += 1
        t["key_numbers"] = good
        if ref_dropped:
            t["_numbers_ref_dropped"] = ref_dropped
        # 主数字走同一道核对：模型自报的 `title_number` 必须真在已核对清单里。
        # 这一层清空，`title_brief.collect` 还会再拒一次（两道都在，任一道生效即可）。
        _tn = str(t.get("title_number") or "").strip()
        if _tn and not any(_tn == g or _tn in g or g in _tn for g in good):
            t["_title_number_dropped"] = _tn
            t["title_number"] = ""
        if not verified:
            t["_numbers_unverified"] = True
    return kept, dropped


def _check_topic_material_sufficiency(topics, match_data):
    """Filter out topics that match_data cannot support with enough facts.

    match_data only contains: team names, scores, league name, status, utc_date.
    If a topic requires details beyond these (e.g., goalscorer names, possession stats),
    it will inevitably lead to hallucination.

    Strategy: extract team names from topic title/keywords, check if those teams
    appear in match_data with a FINISHED score. If a topic references teams not
    in match_data, or references match_data teams but the topic angle requires
    details beyond basic scores, mark it for review.

    Returns filtered list of topics.
    """
    if not topics:
        return topics

    # Collect all teams in today's match_data that have FINISHED scores
    finished_teams = set()
    finished_matches = {}  # (home, away) -> fixture dict
    all_fixtures = match_data.get("all_fixtures", [])
    for m in all_fixtures:
        status = m.get("status", "")
        if status in ("FT", "AET", "PEN"):
            home = m.get("home_team", "").lower()
            away = m.get("away_team", "").lower()
            if home:
                finished_teams.add(home)
            if away:
                finished_teams.add(away)
            finished_matches[(m.get("home_team", "").lower(), m.get("away_team", "").lower())] = m
            finished_matches[(away, home)] = m  # reverse lookup

    # 素材充分性的判据换口径（2026-11-09）。
    #
    # 旧判据问的是「这支球队在不在 WIKI_TEAMS 这 15 支里」，而不是「这篇稿要不要
    # 具体比赛数据」。后果是**表内球队被过度丢弃**：只要今天没有它已完赛的比赛，
    # 连「拜仁的中场结构该怎么改」这种根本不需要比赛数据的分析稿也一并丢掉，
    # 而表外球队（那不勒斯/勒沃库森）走的是「无已知球队」分支，判断反而正确。
    # 也就是说：错的是「拿球队白名单当素材判据」这件事本身，不是词表太短。
    # （补词表只会把同一个错误施加到更多球队上。）
    #
    # 所以判据收敛成两条，且不再持有任何球队白名单：
    #   ① 今天有这支队的已完赛数据 → 放行；
    #   ② 否则只要选题要素里要比赛细节（进球/点球/控球…）就丢，转会/八卦豁免。
    # 「是不是提到了球队」仍需要一张词典，但改用 data_chart.alive_owners —— 它扫
    # 全局 entity_map 并做最长匹配消解，与配图相关性共用同一实现（不许各写一套）。
    from data_chart import alive_owners

    non_match_types = ("转会资讯", "八卦趣事")
    match_detail_kw = ("点球", "绝杀", "帽子戏法", "进球", "射门", "控球", "红牌", "黄牌")
    #: 已完赛球队的规范名：成稿侧的实体识别走同一套归一，才能和 alive_owners 对上。
    from team_names import canonical_team
    finished_canon = {(canonical_team(t) or t) for t in finished_teams if t}

    filtered = []
    dropped = []
    for t in topics:
        title = t.get("title", "")
        angle = t.get("angle", "")
        text = (title + " " + angle).lower()

        has_finished_team = (bool(alive_owners(text) & finished_canon)
                             # 未登记球队（不在 entity_map）退回字面包含，
                             # 但只认长度 ≥2 的整串，避免单词串味放大成误放行。
                             or any(len(team) >= 2 and team in text
                                    for team in finished_teams))
        needs_match_facts = any(kw in text for kw in match_detail_kw)
        ct = t.get("content_type", "")

        # 已核对数字的选题 = 素材充足（2026-12-09 真机试跑抓出来的一处误杀）。
        #
        # 真实素材（12-09 新闻源）跑出来的唯一一条数据对比候选
        # 「没想到梅莱尔20场4红，马竞客战PSV要过心理关」就是死在这一层的，理由是
        # 「正文要素要比赛细节，素材中无对应的已结束比赛数据」——它命中的是
        # match_detail_kw 里的「红牌/黄牌/点球」，可这三个词在**裁判数据**
        # （近20场4红102黄4点）里天天出现，与「要进球者名单/控球率」根本不是一回事；
        # 而 has_finished_team 只认已完赛球队，**赛前数据对比天然永远不满足**。
        # 结果：「数据对比」刚在选题阶段被点名要出来，转头就在这一层被砍，
        # data 槽照样降级 —— 供给改了，闸门没改，等于没改。
        #
        # 判据补一条前置豁免：key_numbers 非空即放行。这不是放宽，而是换更硬的证据：
        # 这些数字刚被 `_verify_topic_numbers` 逐串核对过「真在素材文本里出现过」，
        # 比「文本里提到了某支已完赛球队」更能证明素材撑得住这篇稿；
        # 正文层的 fact_assert 仍然兜底。素材读不到时 key_numbers 已被清空
        # （_numbers_unverified 只留标记），自然不豁免 —— 未判定不许当通过。
        _verified_numbers = bool(t.get("key_numbers")) and not t.get("_numbers_unverified")

        if has_finished_team or _verified_numbers:
            filtered.append(t)
        elif needs_match_facts and ct not in non_match_types:
            dropped.append(t)
            print(f"   🗑️ 素材不足: 丢弃「{title[:40]}」— 正文要素要比赛细节，"
                  f"素材中无对应的已结束比赛数据")
        else:
            filtered.append(t)

    if dropped:
        print(f"   📉 素材充足性检查: {len(topics)} → {len(filtered)} 个话题 (丢弃 {len(dropped)} 个)")
    else:
        print(f"   ✅ 素材充足性检查: 全部 {len(topics)} 个话题素材充足")

    return filtered


def _build_data_confidence_block(match_context):
    """Build a prompt block about data reliability for matches.

    Scans fixture data for data_confidence fields set by Wikipedia cross-validation.
    Returns a string that tells the LLM which match scores are reliable and which aren't.
    Returns empty string if no match_context or no confidence issues.
    """
    if not match_context:
        return ""

    all_fixtures = match_context.get("all_fixtures", [])
    if not all_fixtures:
        return ""

    conflicts = []
    mediums = []
    for f in all_fixtures:
        conf = f.get("data_confidence", "")
        home = f.get("home_team", "")
        away = f.get("away_team", "")
        if conf == "conflict":
            conflicts.append(f"{home} vs {away}")
        elif conf == "medium":
            mediums.append(f"{home} vs {away}")

    blocks = []
    if conflicts:
        conflicts_str = "、".join(conflicts[:5])
        blocks.append(f"""⚠️ ⚠️ ⚠️ 数据可信度警告（必读）：
以下比赛的数据来源存在比分冲突：{conflicts_str}
这些比赛的比分通过Wikipedia交叉验证后发现与API数据不符。
🔴 严禁在文章中使用这些比赛的具体比分。如果必须提及这些比赛，只能写「XX队与XX队进行了比赛」这样的笼统描述，不能说「X-X战胜/击败」。
🔴 严禁将API中的比分当作事实写入文章——这些比分已被证明不准确。""")

    if mediums and not conflicts:
        blocks.append("""📊 数据来源说明：部分比赛比分未经第三方验证，使用时建议避免过度强调具体比分数字的精确性。""")

    if blocks:
        return "\n".join(blocks) + "\n\n"
    return ""


def _extract_chinese_words(text):
    """从文本中提取有意义的2+字中文词序列用于匹配。"""
    return re.findall(r'[一-鿿]{2,}', text)


def _calculate_topic_article_match(topic, art_title, article_text=""):
    """计算 topic 与 article 的匹配度。

    从 topic title/angle 中提取每个中文词，与 article title 做部分匹配。
    返回 > 0 表示有匹配，值越大匹配越强；返回 0 表示不匹配。
    """
    topic_title = topic.get("title", "") or ""
    topic_angle = topic.get("angle", "") or ""
    topic_kw = set(k.lower() for k in (topic.get("keywords", []) or []) + (topic.get("keywords_cn", []) or []))
    cn_words = set(_extract_chinese_words(topic_title + " " + topic_angle))
    all_match_words = topic_kw | cn_words
    if not all_match_words:
        return 0

    art_title_lower = art_title.lower()
    title_matches = sum(1 for w in all_match_words if len(w) >= 2 and w.lower() in art_title_lower)

    if title_matches >= 2:
        return title_matches
    if title_matches >= 1 and any(len(w) >= 4 and w.lower() in art_title_lower for w in all_match_words):
        return 1

    if article_text:
        text_lower = article_text.lower()[:500]
        text_matches = sum(1 for w in all_match_words if len(w) >= 2 and w.lower() in text_lower)
        if text_matches >= 2:
            return text_matches
    return 0


def _find_source_article(topic, match_context):
    """从 match_context 中找到与话题关联的源文章。

    按 content_type 路由：
    - "转会资讯"/"八卦趣事"：优先在 news_articles/transfer_news 中搜索，跳过比赛战报
    - 其他：先匹配比赛战报（按球队名），再匹配新闻文章

    关键词匹配使用 _calculate_topic_article_match() 提取中文词做部分匹配。
    """
    if not match_context:
        return None
    if match_context.get("data_source") not in ("zhibo8", "dongqiudi"):
        return None

    content_type = topic.get("content_type", "")
    is_news_content = content_type in ("转会资讯", "八卦趣事")

    # ── 转会资讯/八卦趣事 → 优先在新闻文章中搜索（跳过比赛战报） ──
    if is_news_content:
        # 1. 在 transfer_news 中搜索（已标记的转会文章）
        for art in match_context.get("transfer_news", []):
            article_text = art.get("article_text", "") or art.get("_content", "")
            if not article_text or len(article_text) < 100:
                continue
            art_title = art.get("title", "").lower()
            if _calculate_topic_article_match(topic, art_title, article_text) > 0:
                return {"article_text": article_text, "fixture": {
                    "source": "zhibo8", "home_team": "", "away_team": "",
                    "league": content_type, "article_text": article_text,
                    "source_images": art.get("source_images", [])}}

        # 2. 在 news_articles 中搜索
        for art in match_context.get("news_articles", []):
            article_text = art.get("article_text", "") or art.get("_content", "")
            if not article_text or len(article_text) < 100:
                continue
            art_title = art.get("title", "").lower()
            if _calculate_topic_article_match(topic, art_title, article_text) > 0:
                return {"article_text": article_text, "fixture": {
                    "source": "zhibo8", "home_team": "", "away_team": "",
                    "league": content_type, "article_text": article_text,
                    "source_images": art.get("source_images", [])}}

    # ── 先匹配比赛战报（按球队名） ──
    topic_text = (topic.get("title", "") + " " + topic.get("angle", "")).lower()
    for f in match_context.get("all_fixtures", []):
        article_text = f.get("article_text", "")
        if not article_text or len(article_text) < 100:
            continue
        home = f.get("home_team", "").lower()
        away = f.get("away_team", "").lower()
        if home and home in topic_text:
            return {"article_text": article_text, "fixture": f}
        if away and away in topic_text:
            return {"article_text": article_text, "fixture": f}

    # ── 再匹配新闻文章（按关键词，适用于无比赛日/转会/八卦类无战报匹配时） ──
    for art in match_context.get("news_articles", []):
        article_text = art.get("article_text", "") or art.get("_content", "")
        if not article_text or len(article_text) < 100:
            continue
        art_title = art.get("title", "").lower()
        if _calculate_topic_article_match(topic, art_title, article_text) > 0:
            return {"article_text": article_text, "fixture": {"source": "zhibo8",
                "home_team": "", "away_team": "", "league": topic.get("content_type", ""),
                "article_text": article_text}}

    # 再匹配懂球帝 NEWS 状态文章（按标题关键词，懂球帝降级路径）
    for f in match_context.get("all_fixtures", []):
        if f.get("status") != "NEWS":
            continue
        article_text = f.get("article_text", "")
        if not article_text or len(article_text) < 100:
            continue
        art_title = f.get("article_title", "").lower()
        topic_kw = set(k.lower() for k in (topic.get("keywords", []) or []) + (topic.get("keywords_cn", []) or []))
        if not topic_kw:
            continue
        kw_match = any(kw in art_title for kw in topic_kw if len(kw) >= 2)
        topic_title_words = set(topic.get("title", "").lower().split())
        art_title_words = set(art_title.split())
        if kw_match or len(topic_title_words & art_title_words) >= 1:
            return {"article_text": article_text, "fixture": f}

    return None


def rewrite_article(topic, match_context, index, temperature=0.5, retry_hint="", date_str="", source=None):
    """将已核实的源文章改写为老六风格。

    输入：来自直播吧/懂球帝的记者核实报道
    输出：老六风格文章（完全相同的事实，不同的文笔）
    """
    # 优先使用调用方已匹配/懒加载（含爬取全文）的 source；
    # 否则回退到从 match_context 重新查找。这样转会/八卦类话题在
    # generate_article_with_retry 里懒加载到完整正文后，不会被 rewrite_article
    # 重新用短文本查询而误判为「无源文章」导致整篇改写失败。
    source = source or _find_source_article(topic, match_context)
    if not source:
        return None

    source_text = source["article_text"]
    fixture = source["fixture"]

    content_type = topic.get("content_type", "热点球评")
    print(f"\n[3.{index}] [改写-{content_type}] {topic['title'][:40]}...")

    # 风格引导（维度1：由品牌手册 columns 派生，单一事实源）
    style_guide = get_brand_style_guide()
    style = style_guide.get(content_type, "自然口语化中文写作")

    # 字数
    word_range = topic.get("_word_count_range", [500, 800])
    word_min = word_range[0]
    word_max = word_range[1] if len(word_range) > 1 else word_min + 200

    # 列信息
    column_name = topic.get("_column_name", "")
    column_block = f"\n栏目：{column_name}\n" if column_name else ""

    retry_block = ""
    if retry_hint:
        retry_block = f"\n⚠️ 上次改写失败！问题：{retry_hint}\n这次必须修正。\n"

    # 加载 prompt 模板
    prompt_template_path = os.path.join(os.path.dirname(__file__), "prompts", "rewrite_article.txt")
    base_prompt = ""
    if os.path.exists(prompt_template_path):
        with open(prompt_template_path, "r", encoding="utf-8") as f:
            base_prompt = f.read()

    if not base_prompt:
        base_prompt = f"""你是头条号足球博主"球评人老六"。今天的任务是将一篇真实的体育新闻报道改写成你的个人风格。

## 核心原则
1. 事实零改动：来源文章中的所有比分、球队名、球员名、关键事件必须完全保留。
2. 风格全换：把原文的客观新闻报道语气 → 老六的个人风格。
3. 结构重组：用自己的叙事重新组织。

输出JSON: {{{{ "title": "标题(15-25字)", "content": "Markdown正文({word_min}-{word_max}字，含≥2个##小标题)", "summary": "摘要", "keywords": [], "keywords_cn": [], "golden_lines": [], "interaction_type": "共鸣式", "interaction_bait": "互动问题", "content_type": "{content_type}" }}}}"""

    # 计划 11.3 素材边界·物理隔离：生成器只能看到抽取器产出的「结构化事实块」，
    # 绝不接触正文原文。抽取器允许看原文，但其输出在离开抽取器前已过逐字比对闸门。
    from extractor import build_source_facts_block
    try:
        facts_block, _extracted = build_source_facts_block(source, call_llm=call_llm_json)
    except Exception as _e:
        facts_block, _extracted = "（抽取器不可用）", []
        print(f"   ⚠️ 抽取器失败，降级为无源文事实块: {type(_e).__name__}")
    print(f"   🧩 抽取器：{len(_extracted)} 条结构化事实（生成器对原文不可见）")

    prompt = base_prompt.format(
        source_text=facts_block,
        content_type=content_type,
        style=style,
        word_min=word_min,
        word_max=word_max,
        index=index,
        column_block=column_block,
        retry_block=retry_block,
    )

    # 维度4：共鸣角度闭环——选题锁定的共鸣角度，改写时自然融入
    prompt = prompt + _build_resonance_hint(topic)
    # 维度2：系列连载闭环——选题锁定的 series_id，改写时注入追更引导
    prompt = prompt + _build_series_hint(topic)
    # P1-2 标题三要素（2026-11-04）：把本条选题已有的数字/专名/对照摊给模型，再让它组句。
    # 追加在末尾而不是改模板：模板文件是 prompts/*.txt，改模板要同步 4 个占位符，易漏。
    prompt = prompt + "\n\n" + _title_block(topic)

    # 维度1：品牌手册注入系统提示（单一事实源，避免无魂/偷懒）
    system_content = ("你是一个足球文章改写助手。你必须保留所有事实（比分、球员、事件），只改变文风和叙述角度。\n")
    brand_manual_block = load_brand_manual()
    if brand_manual_block:
        system_content += "\n## 品牌手册（球评人老六 · 单一事实源，本篇写作须遵循）\n" + brand_manual_block

    messages = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": prompt},
    ]

    # 多模型轮换 + 免费额度管理（空响应/解析失败自动切换，避免单模型空响应导致改写失败）
    try:
        article, _model_used = call_llm_json(messages, LLM_JSON_CANDIDATES,
                                             temperature=temperature, max_tokens=8192)
    except ValueError as e:
        print(f"   ❌ 改写：所有 LLM 候选均失败: {e}")
        return {}

    if article and isinstance(article, dict):
        article["content_type"] = content_type
        article["_source_fixture"] = fixture
        # Inject column metadata（P2-7：消除元数据空字段，保证栏目/风格/互动齐全）
        for _f in ("_column_id", "_column_name", "_writing_style", "_style_detail",
                   "_interaction_type", "_topic_domain", "_batch_name",
                   "_batch_time", "_reader_scenario", "_overall_tone"):
            v = topic.get(_f, "")
            if v:
                article[_f] = v
        # ⚠️ 注意：_batch_name 必须独立于 _column_name 写入。
        # 应急/预测文章没有 _column_name，但仍有批次归属，否则发布器按批次过滤会漏掉。
        print(f"   改写完成: {article.get('title','?')}, {len(article.get('content',''))}字")
    return article


# ============================================================
# 事实校验辅助：队名/球员名脏数据识别 + 多渠道校准
# ============================================================
# 含这些结果/动作词的字符串不是纯队名（如 "客胜曼联"、"十人曼城"）
_TEAM_DIRTY_TOKENS = ("胜", "负", "平", "赢", "输", "绝杀", "逆转", "爆冷",
                      "晋级", "淘汰", "出局", "点球", "加时", "帽子戏法",
                      "梅开二度", "上演", "破门", "进球", "十人", "九人",
                      "八人", "七人", "十一人", "十二人",
                      # 阵容/轮换类词：赛程数据常把「首发阵容」粘连进队名
                      # （2026-10-13 真实熔断：away_team='大田市民首发'）
                      "首发", "替补", "阵容", "轮换", "出战", "名单",
                      "报名", "登场", "伤缺", "伤退", "停赛", "复出")
# 球员名尾部常见的动作/描述词，出现说明抽取到了片段而非纯名字
_PLAYER_DIRTY_TOKENS = ("上演", "破门", "进球", "帽子戏法", "梅开二度", "独中两元",
                        "绝杀", "助攻", "头球", "远射", "抽射", "推射", "点射",
                        "补射", "铲射", "垫射", "完成", "帮助", "传中", "传出",
                        "梅开", "独中", "独造", "分钟", "第", "连下", "双响",
                        "扳平", "反超", "扳回")


def _looks_like_team(name):
    """判断字符串是否像一个干净的球队名（用于过滤脏数据）。

    含结果/红牌描述词（如 '客胜曼联'、'十人曼城'）的不是纯队名；
    纯拉丁队名（如 'Manchester City FC'，不含中文描述词）也视为有效。

    2026-11-05 起先过 `team_names.clean_team_name`：赛果动词是开放集合，
    只靠 `_TEAM_DIRTY_TOKENS` 逐个补词必然漏（真实漏网：「科莫血洗」——
    「血洗」不在脏词表里，被判为合法队名，校验硬要求正文出现「血洗」，
    同篇打回 5 次触发熔断）。清洗后「科莫血洗」→「科莫」，仍按干净队名校验；
    「血洗」这种整体就是动词的清洗成空串，调用方据此跳过校验。
    """
    if not isinstance(name, str):
        return False
    s = team_names.clean_team_name(name)
    if not (2 <= len(s) <= 30):
        return False
    if any(tok in s for tok in _TEAM_DIRTY_TOKENS):
        return False
    return True


def _clean_team(name) -> str:
    """校验用队名：清洗到最小干净值（救不回来返回空串）。

    与 `_looks_like_team` 的分工：那个回答「是不是队名」，这个回答「用哪个字符串去比」。
    「科莫血洗」两个答案不同——像队名（清洗后是科莫），但绝不能用原串去要求正文提及。
    """
    return team_names.clean_team_name(name)


# ------------------------------------------------------------
# 计划 7.3 · 队名「别名感知」判定
# ------------------------------------------------------------
# 事实校验必须要求「同一支球队」，而不是「同一个字符串」。事实层队名来自
# entity_map（规范名，如「拜仁」），而来源/正文可能用全称或俗称（「拜仁慕尼黑」
# 已作为 entity_map 别名登记）。此前按字面包含判定，一旦两处用不同写法即误报
# 「缺少客队名」，累积 5 次还会触发第十章自动熔断（2026-10-12 的真实熔断即由
# 「缺少客队名: 拜仁慕尼黑」这一误报引起）。故这里按**实体等价**判定。
_ENTITY_TEAM_FORMS_CACHE = None


def _load_entity_team_forms():
    """config/entity_map.json（仅 club）→ {表面形式: frozenset(同实体全部表面形式)}。"""
    global _ENTITY_TEAM_FORMS_CACHE
    if _ENTITY_TEAM_FORMS_CACHE is not None:
        return _ENTITY_TEAM_FORMS_CACHE
    idx = {}
    try:
        data = json.loads((PROJECT_ROOT / "config" / "entity_map.json")
                          .read_text(encoding="utf-8"))
        for e in (data.get("entities") or {}).values():
            if e.get("category") != "club":
                continue
            raw = [e.get("name_zh"), e.get("name_en")] + list(e.get("aliases") or [])
            forms = frozenset(str(x).strip() for x in raw if isinstance(x, str) and len(str(x).strip()) >= 2)
            if not forms:
                continue
            for f in forms:
                idx.setdefault(f.lower(), set()).update(forms)
    except Exception:
        idx = {}
    _ENTITY_TEAM_FORMS_CACHE = {k: frozenset(v) for k, v in idx.items()}
    return _ENTITY_TEAM_FORMS_CACHE


def _team_forms(name):
    """返回同一支球队的**全部可接受写法**（规范名 + entity_map 别名 + TEAM_ALIASES 同组）。

    精确到实体：``AC米兰`` 的别名含「米兰」，而 ``国际米兰`` 的别名只有「国米 /
    国际米兰 / 蓝黑军团」——因此正文写「米兰」不会让「国际米兰」蒙混过关。
    """
    if not isinstance(name, str) or not name.strip():
        return frozenset()
    name = name.strip()
    forms = {name}
    ent = _load_entity_team_forms().get(name.lower())
    if ent:
        forms |= set(ent)
    canon = TEAM_ALIASES.get(name, name)
    group = {k for k, v in TEAM_ALIASES.items() if v == canon}
    group.add(canon)
    forms |= group
    return frozenset(f for f in forms if isinstance(f, str) and len(f) >= 2)


def _team_in_content(name, content):
    """正文是否提到该球队（任一可接受写法命中即算）。"""
    if not content:
        return False
    return any(f in content for f in _team_forms(name))


def _team_registered(name) -> bool:
    """队名是否登记了别名集合（entity_map club ∪ TEAM_ALIASES 同组）。

    未登记 → 我们**无法知道它的合法简称集合**，此时硬性「全称字面包含」判定必然误杀：
    2026-10-13 的真实熔断即由此引起（赛程 away_team='大田市民首发'，正文按中文习惯
    写简称「大田」，字面不含全称 → 判「缺少客队名」→ 同批打回 5 次 → 自动熔断）。
    """
    return len(_team_forms(name)) > 1


def _relaxed_team_mention(name, content, other: str = "") -> bool:
    """未登记球队的**简称命中**判定（放宽，不拦截）。

    中文队名通常是「地名 + 昵称」（大田市民 = 大田 + 市民），正文写地名简称是正常写法。
    取队名前 2 字作为地名核心，要求：
      ① 该核心出现在正文；
      ② 不与同场另一队的地名核心相同——否则「上海海港 / 上海申花」会互相放行，
         那就真成了漏检。冲突时返回 False，交回严格判定。
    """
    if not content or not isinstance(name, str):
        return False
    core = name.strip()[:2]
    if len(core) < 2 or core not in content:
        return False
    if other and isinstance(other, str) and other.strip()[:2] == core:
        return False
    return True


def _same_team(a, b):
    """两个队名是否指同一支球队（写法差异不算不同队）。"""
    if not a or not b:
        return False
    if a == b:
        return True
    return bool(_team_forms(a) & _team_forms(b))


def _teams_in_content(content, teams):
    """正文中出现的球队（**取最长匹配**，消除子串串味）。

    反向补一个真实误报源：``_KNOWN_TEAMS`` 含「米兰」，而正文写「国际米兰」时
    ``"米兰" in content`` 为真，会被误判成「出现事实卡外的球队实体: 米兰」。
    这里按跨度取最长匹配，命中「国际米兰」后即不再把其中的「米兰」算作另一队。
    """
    spans = []
    for t in teams:
        for f in _team_forms(t):
            start = content.find(f)
            while start != -1:
                spans.append((start, start + len(f), t))
                start = content.find(f, start + 1)
    spans.sort(key=lambda s: (-(s[1] - s[0]), s[0]))
    kept, covered = set(), []
    for a, b, t in spans:
        if any(a >= x and b <= y for x, y in covered):
            continue
        kept.add(t)
        covered.append((a, b))
    return kept


# ── 比分口径归一化（2026-10-24 晚间熔断根因）────────────────────────
# 正文写比分的写法不止「0-1」：0比1 / 0：1 / 0—1 / ０－１ 说的都是同一件事。
# 旧实现三个判定点各写各的正则（check_rewrite_fidelity /
# validate_article_vs_match_data / check_consistency_plan），且都只认 ASCII
# 的「-」「:」，于是「蓉城0比1英博」被判成「文中未出现该比分」，单篇改写反复
# 打回 5 次触发自动熔断。这里统一成一个抽取器：先剔除日期 / 时间 / 轮次（避免
# 「2026-10-1」「15:30」被误认成比分），再做全角→半角归一，最后抽数字对。
_DATE_LIKE = re.compile(r"\d{2,4}\s*[-–—－/.]\s*\d{1,2}\s*[-–—－/.]\s*\d{1,2}")
_TIME_LIKE = re.compile(r"\d{1,2}\s*[:：]\s*\d{2}")
_ROUND_LIKE = re.compile(r"第\s*\d+\s*轮")
_SCORE_RE = re.compile(
    r"(?<![\d.])(\d{1,2})\s*(?:-|–|—|－|~|～|:|：|比|vs\.?)\s*(\d{1,2})(?![\d.])")
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


def _normalize_score_text(text):
    """归一成适合抽比分的形态：去日期/时间/轮次，全角数字转半角。"""
    if not isinstance(text, str):
        return ""
    s = text.translate(_FULLWIDTH_DIGITS)
    s = _DATE_LIKE.sub(" ", s)
    s = _TIME_LIKE.sub(" ", s)
    s = _ROUND_LIKE.sub(" ", s)
    return s


def _extract_scores(text):
    """抽出文中所有比分形态的数字对（去重保序）。"""
    out = []
    for a, b in _SCORE_RE.findall(_normalize_score_text(text)):
        pair = (int(a), int(b))
        if pair not in out:
            out.append(pair)
    return out


def _score_mentioned(content, hg, ag):
    """正文是否写出了该比分（主客顺序可颠倒，写法不限）。"""
    try:
        hg, ag = int(hg), int(ag)
    except (TypeError, ValueError):
        return True
    return any(pair in ((hg, ag), (ag, hg)) for pair in _extract_scores(content))


def _clean_player_name(raw):
    """清理被动作片段污染的球员名（如 '内利上演' -> '内利'）。

    返回 (cleaned, was_dirty)：was_dirty 表示原始串含动作词、可信度低。
    """
    if not isinstance(raw, str):
        return "", False
    s = raw.strip()
    was_dirty = any(tok in s for tok in _PLAYER_DIRTY_TOKENS)
    changed = True
    while changed:
        changed = False
        for tok in _PLAYER_DIRTY_TOKENS:
            if s.endswith(tok) and len(s) > len(tok):
                s = s[: -len(tok)]
                changed = True
                break
    if not s or len(s) < 2:
        return "", was_dirty
    if any(tok in s for tok in _PLAYER_DIRTY_TOKENS):
        return "", was_dirty
    return s, was_dirty


def _build_match_reference(fixture, match_context):
    """从多渠道 fixtures 中为该场比赛中提取校准后的队名与球员名。

    返回 {'home_team','away_team','scorers'}：优先采用同场不同源的干净值，
    作为事实校验的"共识基准"，从而用多个渠道交叉验证而非依赖单一脏数据。
    """
    ref = {"home_team": "", "away_team": "", "scorers": set()}
    if not fixture or not match_context:
        return ref
    hg, ag = fixture.get("home_score"), fixture.get("away_score")
    ht0, at0 = fixture.get("home_team", ""), fixture.get("away_team", "")
    siblings = []
    for f in match_context.get("all_fixtures", []) or []:
        if f is fixture:
            continue
        if f.get("home_score") is None or f.get("away_score") is None:
            continue
        if (f.get("home_score"), f.get("away_score")) != (hg, ag):
            continue
        fh, fa = f.get("home_team", ""), f.get("away_team", "")
        if not fh or not fa:
            continue
        if any(x and x in (fh + fa) for x in (ht0, at0) if x) or \
           any(x and x in (ht0 + at0) for x in (fh, fa) if x):
            siblings.append(f)
    home_cands = [t for t in [ht0] + [s.get("home_team", "") for s in siblings] if _looks_like_team(t)]
    away_cands = [t for t in [at0] + [s.get("away_team", "") for s in siblings] if _looks_like_team(t)]
    # 返回**清洗后**的队名：「科莫血洗」→「科莫」。不清洗的话下游会拿原串去要求
    # 正文提及，而正文永远不会把「血洗」当队名写（2026-11-05 熔断直接成因）。
    ref["home_team"] = _clean_team(ht0) if _looks_like_team(ht0) else (
        _clean_team(home_cands[0]) if home_cands else "")
    ref["away_team"] = _clean_team(at0) if _looks_like_team(at0) else (
        _clean_team(away_cands[0]) if away_cands else "")
    scorers = set()
    all_goals = list(fixture.get("goals", []) or [])
    for s in siblings:
        all_goals.extend(s.get("goals", []) or [])
    for g in all_goals:
        if not isinstance(g, dict):
            continue
        cleaned, _ = _clean_player_name(g.get("scorer_name", g.get("scorer", "")))
        if cleaned:
            scorers.add(cleaned)
    ref["scorers"] = scorers
    return ref


def check_rewrite_fidelity(source_fixture, rewritten_article, match_context=None):
    """检查改写文是否忠实于来源文章。

    对比关键事实（比分、球员名、球队名）是否被改动。
    返回 (passed, issues)。
    """
    issues = []
    content = rewritten_article.get("content", "") + rewritten_article.get("title", "")
    source_text = source_fixture.get("article_text", "")

    # 检查1：比分一致
    # 注意：正文可能含日期「2026-07-03」、时间「15:30」，抽取器已先剔除这些形态。
    # 只在「文中出现了比分但都不对」时判不一致——前瞻类内容可以完全不写比分，
    # 不出现不等于失真（是否必须写由 validate_article_vs_match_data 按文种要求）。
    expected_hg = source_fixture.get("home_score")
    expected_ag = source_fixture.get("away_score")
    if expected_hg is not None and expected_ag is not None:
        found_scores = _extract_scores(content)
        if found_scores and not _score_mentioned(content, expected_hg, expected_ag):
            issues.append(f"比分不一致: 来源 {expected_hg}-{expected_ag}")

    # 检查2：球员名出现在改写文中（多渠道校准：自身清理 + 兄弟源干净名）
    ref = _build_match_reference(source_fixture, match_context) if match_context else None
    cand = []  # (name, confident)
    for g in source_fixture.get("goals", []) or []:
        raw = g.get("scorer_name", g.get("scorer", ""))
        if not raw:
            continue
        cleaned, was_dirty = _clean_player_name(raw)
        if cleaned:
            cand.append((cleaned, not was_dirty))
    if ref:
        for s in ref["scorers"]:
            cand.append((s, True))
    # 去重保序
    seen, unique = set(), []
    for name, conf in cand:
        if name in seen:
            continue
        seen.add(name)
        unique.append((name, conf))
    for name, confident in unique:
        if name in content:
            continue  # 改写文已包含该球员，通过
        if name in source_text:
            if confident:
                issues.append(f"缺少球员: {name}")
            else:
                print(f"   ⚠️ 球员名 '{name}' 源自脏数据片段且改写文未出现，放宽校验（不拦截）")
        # 源文章中也没有该名字（多为清理产物），跳过

    # 检查3：禁止新增断言表达，但需对照结构化进球数据做语义判断
    # 先用 goals[] 数据统计每个球员的进球数，用于验证"梅开二度""帽子戏法"
    from collections import defaultdict
    source_goals = source_fixture.get("goals", []) or []
    goals_by_scorer = defaultdict(int)
    for g in source_goals:
        name = g.get("scorer_name", g.get("scorer", ""))
        if name:
            goals_by_scorer[name] += 1
    has_double = any(c == 2 for c in goals_by_scorer.values())
    has_hattrick = any(c >= 3 for c in goals_by_scorer.values())

    # 强事实断言（帽子戏法/梅开二度/独造X球）：与结构化进球数据语义校验，硬拦截
    banned_patterns = [
        (r'帽子戏法', '新增编造: 帽子戏法'),
        (r'梅开二度', '新增编造: 梅开二度'),
        (r'独造\d+球', '新增编造: 独造X球'),
    ]
    for pattern, desc in banned_patterns:
        if not re.search(pattern, content):
            continue
        # 通过结构化进球数据验证语义正确性，而非死板比对文章字面
        if pattern == r'梅开二度' and has_double:
            continue  # 球员确实进了2球，语义正确
        if pattern == r'帽子戏法' and has_hattrick:
            continue  # 球员确实进了3+球，语义正确
        # 退回到字面比对：仅当 source_text 也没有时才判定为编造
        if re.search(pattern, source_text):
            continue  # 源文章本身用了这个词，没问题
        issues.append(desc)

    # 具体时间（第N分钟）：足球叙述常用，且单一源文未必含；多渠道核验而非一刀切拦截。
    # 仅当多源文章与结构化进球数据都核不到该分钟时，降级为告警（不拦截），
    # 避免琐碎时间细节误杀整篇——这也是"从多个渠道去验证"的体现。
    minute_pattern = re.compile(r'第(\d+)分钟')
    content_minutes = set(int(m) for m in minute_pattern.findall(content))
    if content_minutes:
        # 结构化进球数据的分钟
        struct_minutes = set()
        all_goals = list(source_fixture.get("goals", []) or [])
        if match_context:
            for f in match_context.get("all_fixtures", []) or []:
                all_goals.extend(f.get("goals", []) or [])
        for g in all_goals:
            if isinstance(g, dict) and isinstance(g.get("minute"), int):
                struct_minutes.add(g["minute"])
        # 多源文章正文（含源文章自身）
        source_texts = [t for t in [source_text] if t] or []
        if match_context:
            for f in match_context.get("all_fixtures", []) or []:
                t = f.get("article_text", "")
                if t:
                    source_texts.append(t)
        corroborated = set()
        for n in content_minutes:
            if any(f"第{n}分钟" in t or f"{n}分钟" in t or f"{n}'" in t or f"{n}’" in t
                   for t in source_texts):
                corroborated.add(n)
            elif n in struct_minutes:
                corroborated.add(n)
        uncorroborated = content_minutes - corroborated
        if uncorroborated:
            names = "、".join(f"第{n}分钟" for n in sorted(uncorroborated))
            print(f"   ⚠️ 具体时间 {names} 未在多渠道源文中核到，放宽校验（不拦截）")

    return len(issues) == 0, issues


def validate_article_vs_match_data(source_fixture, rewritten_article, match_context=None):
    """验证改写文中的关键比赛信息是否与结构化比赛数据一致。

    与 check_rewrite_fidelity 不同，此函数直接对比比赛数据（而非源文章），
    可检测 LLM 编造的、源文章中也不存在的虚假细节。
    返回 (passed, issues)。
    """
    issues = []
    content = rewritten_article.get("content", "") + rewritten_article.get("title", "")

    # 多渠道校准：优先用同场不同源的干净队名，避免单一脏数据（如 '客胜曼联'）误拦截
    ref = _build_match_reference(source_fixture, match_context) if match_context else None
    ht_raw = str((ref or {}).get("home_team") or source_fixture.get("home_team") or "")
    at_raw = str((ref or {}).get("away_team") or source_fixture.get("away_team") or "")
    # 清洗赛果动词后再校验（2026-11-05：「朗斯1-9被科莫血洗」被切成 away='科莫血洗'，
    # 判成合法队名 → 硬要求正文出现「血洗」→ 同篇打回 5 次 → 全批熔断）。
    # 「科莫血洗」救回成「科莫」继续校验；「血洗」这种纯动词清洗成空串才跳过校验。
    ht, at = _clean_team(ht_raw), _clean_team(at_raw)
    if not _looks_like_team(ht):
        if ht_raw:
            print(f"   ⚠️ 主队名 '{ht_raw}' 疑似脏数据（清洗后 '{ht}'），跳过主队名校验")
        ht = ""
    if not _looks_like_team(at):
        if at_raw:
            print(f"   ⚠️ 客队名 '{at_raw}' 疑似脏数据（清洗后 '{at}'），跳过客队名校验")
        at = ""
    hg = source_fixture.get("home_score")
    ag = source_fixture.get("away_score")

    # 检查1：主客队名出现在文中（别名感知：全称/简称/俗称视为同一队）
    # 未登记别名的球队走「简称放宽」：中文正文写地名简称是正常写法，硬性全称包含
    # 必然误杀（2026-10-13 熔断根因）。放宽仅豁免「没提到该地名」，不豁免张冠李戴
    # ——后者由事实卡外球队校验（_teams_in_content）负责。
    if ht and not _team_in_content(ht, content):
        if not _team_registered(ht) and _relaxed_team_mention(ht, content, at):
            print(f"   ⚠️ 主队名 '{ht}' 未登记别名表，正文以简称出现，放宽校验（不拦截）")
        else:
            issues.append(f"缺少主队名: {ht}")
    if at and not _team_in_content(at, content):
        if not _team_registered(at) and _relaxed_team_mention(at, content, ht):
            print(f"   ⚠️ 客队名 '{at}' 未登记别名表，正文以简称出现，放宽校验（不拦截）")
        else:
            issues.append(f"缺少客队名: {at}")

    # 检查2：比分一致性
    # 口径统一到 _score_mentioned：0-1 / 0比1 / 0：1 / 0—1 / ０－１ 等价，
    # 主客顺序可颠倒；日期、时间、轮次不会被误认成比分（2026-10-24 熔断根因）。
    if hg is not None and ag is not None:
        if not _score_mentioned(content, hg, ag):
            issues.append(f"比分不一致: 比赛数据 {ht} {hg}-{ag} {at}，但文中未出现该比分"
                          f"（正文需写出比分，0-1／0比1／0：1 均可）")

    # 检查3：结构化进球数据的球员断言验证
    from collections import defaultdict
    goals = source_fixture.get("goals", [])
    goals_by_scorer = defaultdict(int)
    for g in goals:
        raw = g.get("scorer_name", g.get("scorer", ""))
        name = _clean_player_name(raw)[0] if raw else ""
        if name:
            goals_by_scorer[name] += 1

    # 3a: 如果进球数据明确，检查禁区断言
    if goals_by_scorer:
        # LLM 常用但易编造的球员表现断言模式
        # 验证策略：断言级别短语必须在 goals 数据中有对应依据
        for player, goal_count in goals_by_scorer.items():
            # 检查"梅开二度"：需要进2球
            if re.search(rf'{re.escape(player)}.*?梅开二度', content):
                if goal_count < 2:
                    issues.append(f"编造数据: {player} 实际进{goal_count}球，但文中称'梅开二度'")
            # 检查"帽子戏法"：需要进3+球
            if re.search(rf'{re.escape(player)}.*?帽子戏法', content):
                if goal_count < 3:
                    issues.append(f"编造数据: {player} 实际进{goal_count}球，但文中称'帽子戏法'")
            # 检查"独造X球"：通常指进球+助攻≥X
            dm = re.search(rf'{re.escape(player)}.*?独造(\d+)球', content)
            if dm:
                claimed = int(dm.group(1))
                # 保守估计：如果没有助攻数据，只算进球
                if goal_count < claimed:
                    issues.append(f"编造数据: {player} 实际进{goal_count}球，但文中称'独造{claimed}球'")

    return len(issues) == 0, issues


# ============================================================
# Quality Validation & Retry
# ============================================================

def check_cross_day_duplicate(title, content, date_str):
    """Check if the generated article is too similar to any article in the past 7 days.

    Returns (is_duplicate, matched_title, similarity_score).
    Uses title substring overlap and longest-common-subsequence ratio.
    """
    from difflib import SequenceMatcher

    today = datetime.strptime(date_str, "%Y-%m-%d")
    for i in range(1, 8):
        dt = today - timedelta(days=i)
        meta_path = OUTPUT_DIR / dt.strftime("%Y-%m-%d") / "metadata.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text())
            for a in meta.get("articles", []):
                hist_title = a.get("title", "")
                if not hist_title or len(hist_title) < 8:
                    continue

                # Check 1: long common substring (15+ chars) = likely duplicate
                shorter = title if len(title) <= len(hist_title) else hist_title
                longer = hist_title if len(title) <= len(hist_title) else title
                for start in range(len(shorter) - 14):
                    sub = shorter[start:start + 15]
                    if sub in longer:
                        return True, hist_title, 100

                # Check 2: title similarity via SequenceMatcher
                title_ratio = SequenceMatcher(None, title[:40], hist_title[:40]).ratio()
                if title_ratio > 0.65:
                    return True, hist_title, round(title_ratio * 100)

                # Check 3: content overlap — first 100 chars of new vs old content
                hist_content = a.get("content", "")
                if hist_content and len(content) > 50 and len(hist_content) > 50:
                    content_ratio = SequenceMatcher(
                        None, content[:100], hist_content[:100]).ratio()
                    if content_ratio > 0.7:
                        return True, hist_title, round(content_ratio * 100)

        except Exception:
            pass

    return False, "", 0


def _downgrade_topic(topic):
    """计划九·一致性校验打回：把选题降级为低风险板块（无硬事实/时效依赖）。"""
    try:
        section = degrade.pick_low_risk_section()
    except Exception:
        section = "人物故事"
    topic["content_type"] = section
    topic["_column_name"] = section
    topic["_degraded"] = True
    return topic


# ── 计划第十章 · 自动熔断钩子 ───────────────────────────────────
# 同批次一致性校验打回次数是「事实层是否整体失真」的早期信号。
# 超过阈值即主动熔断（宁停勿错），避免在事实层失真的情况下继续批量产出。
_CONSISTENCY_REJECTS = {"count": 0, "subjects": [], "suspended": False, "evidence": []}
_CONSISTENCY_REJECT_LOCK = threading.Lock()
#: 熔断证据保留条数（供人工复盘是哪几篇触发）
_CONSISTENCY_EVIDENCE_MAX = 8
#: 打回提示的固定前缀「[选题标题] …」，用于按选题去重计数
_RE_REJECT_SUBJECT = re.compile(r"^\[([^\]]{1,60})\]")


def _reject_subject(hint: str, subject: str = "") -> str:
    """从打回提示里取「哪一篇」。显式传了就用传入值，否则解析 ``[标题]`` 前缀。"""
    if isinstance(subject, str) and subject.strip():
        return subject.strip()[:60]
    m = _RE_REJECT_SUBJECT.match(str(hint or "").strip())
    return (m.group(1).strip() if m else "")[:60]


def _note_consistency_reject(hint: str, subject: str = "") -> None:
    """登记一次一致性打回；超阈值触发合规自动熔断（计划第十章）。

    同时累积**打回证据**（选题 + 具体问题）写进熔断 history，避免事后只看到
    最后一条提示、无法定位触发批次（2026-10-12 熔断即缺此证据）。

    **阈值按「篇」计，不按「次」计**（2026-11-05 修正）。原实现把每次重试都记一次，
    于是「一篇稿子被同一条错规则拦住、重试 3 次 + 降级重生成 1 次 + 补位 1 次」
    就能把计数堆到阈值，熔断语义从「同批多篇疑似系统性失真」退化成「某一篇卡住了」。
    11-05 熔断的 5 条证据全是同一标题同一原因，正是这种放大。
    现在同一选题重复打回只算 1 篇；解析不出选题标识时退回旧的按次数口径
    （宁可仍然停，也不因为解析失败而静默放宽）。
    """
    try:
        import compliance_guard
    except Exception:
        return
    with _CONSISTENCY_REJECT_LOCK:
        if _CONSISTENCY_REJECTS["suspended"]:
            return
        _CONSISTENCY_REJECTS["count"] += 1
        n = _CONSISTENCY_REJECTS["count"]
        subjects = _CONSISTENCY_REJECTS.setdefault("subjects", [])
        subj = _reject_subject(hint, subject)
        if subj and subj not in subjects:
            subjects.append(subj)
        articles = len(subjects) or n
        _CONSISTENCY_REJECTS["evidence"].append(str(hint or "")[:120])
        evidence = list(_CONSISTENCY_REJECTS["evidence"][-_CONSISTENCY_EVIDENCE_MAX:])
    rate = f"{n} 次、涉及 {articles} 篇选题" if articles != n else f"{n} 次"
    if compliance_guard.auto_suspend_if_systemic(
            articles, detail=f"同批次一致性校验打回 {rate}，疑事实层失真：{hint[:80]}",
            evidence="\n".join(f"{i + 1}. {e}" for i, e in enumerate(evidence))):
        _CONSISTENCY_REJECTS["suspended"] = True
        try:
            send_wxpusher("足球自媒体 ⛔ 自动熔断",
                          f"一致性校验打回 {rate}，疑似事实层失真，已暂停自动发布")
        except Exception:
            pass


def _breaker_active() -> bool:
    """当前批次是否已处于合规熔断状态（进程内已触发 or 状态文件已熔断）。

    计划第十章「回到人工审核模式直至定位原因」。2026-10-13 事故谱系：
    熔断在生成阶段触发，但生成与发布都未停下，当晚照样发文，故障延后一整批。
    生成侧发现熔断立即中止后续产出——宁停勿错，也省下后续话题的 LLM 额度。
    """
    if _CONSISTENCY_REJECTS.get("suspended"):
        return True
    try:
        import compliance_guard
        return bool(compliance_guard.is_suspended())
    except Exception:
        # 状态不可读时不臆断——由发布边界（publisher）与 CI 复核步骤兜底
        return False


def check_interaction_bait(art: dict) -> dict:
    """互动引导生成后校验（R11 2026-10-13 建议5 / 计划 13.5 评论区运营）。

    **2026-11-06 起语义变了**：不再要求「关注引导」（索要关注＝诱导交互 20 分，
    是扣分项不是达标项），只要求「给读者留下可回复的入口」。缺了也只记分 + 兜底注入。
    合规方向的那一半拆到 :func:`check_inducement`。
    """
    return interaction_bait.check((art or {}).get("content", ""),
                                  bait_field=(art or {}).get("interaction_bait", ""))


def check_inducement(art: dict) -> dict:
    """诱导话术硬校验（2026-11-06 新增，对应信用分扣分表）。

    命中即打回重写：诱导交互 20 ｜ 违规涨粉 20 ｜ 引导互粉 20 ｜ 宣扬赌博 70。
    这是**唯一一条从增长指标翻转为合规红线**的闸门：旧口径反过来强制写「关注我」，
    等于批量生产扣分话术（11-06 实测有稿 `interaction_bait_source=template_fallback`）。
    配置不可用 → 放行（degraded），不阻塞发布。
    """
    return interaction_bait.check_inducement((art or {}).get("content", ""))


def _bait_retry_hint(res: dict) -> str:
    return (f"互动引导未达标（缺 {'、'.join(res.get('missing') or [])}）：" +
            str(res.get("hint") or "") +
            " 请在正文或文末补足，且不得编造事实。")


def _rewrite_with_retry(topic, match_context, index, source, max_retries, date_str):
    """Rewrite a verified source article with retry on fidelity failure.

    The rewrite path is simpler than standard generation because:
    - No need for hallucination detection (facts come from verified source)
    - No need for LLM fact-checking (fidelity check is regex-based)
    - Requires fewer retries (the task is easier)
    """
    fixture = source["fixture"]
    last_hint = ""

    for attempt in range(max_retries + 1):
        temp = max(0.3, 0.5 - attempt * 0.1)
        try:
            art = rewrite_article(topic, match_context, index, temperature=temp,
                                  retry_hint=last_hint, date_str=date_str or "",
                                  source=source)
            if not art or not isinstance(art, dict):
                last_hint = "改写返回空结果，请确保输出完整的JSON"
                continue

            # Basic content check
            content = art.get("content", "")
            word_range = topic.get("_word_count_range", [500, 800])
            min_words = word_range[0] if isinstance(word_range, (list, tuple)) else 500
            if len(content) < max(200, int(min_words * 0.6)):
                last_hint = f"正文仅{len(content)}字，需要至少{min_words}字"
                continue

            # ── 闸门分级（2026-11-05 v2：「矛盾才拦，缺失只记分」）──────────
            # 旧实现把下面几道判据串成与门，任一不过就整篇重写，其中「一致性」
            # 还会写熔断计数。10-12 起 4 次熔断**全是解析误报、零真实违规**
            # （拜仁全称/大田简称/0比1/血洗），而真正该拦的「比分写反」旧判据
            # 反而放过（_score_mentioned 允许主客颠倒）。判据与诉求不是同一件事。
            #
            # v2 只留两道硬闸门：事实矛盾（真正违反「不臆造」）与合规。
            # 其余（名字缺失/反洗稿/标题/互动/字数）只记分，写进 _gate 供复盘。
            # 旧判据照跑、结果落 _gate.legacy：**放松必须有对照数据**，
            # 「新判据放过了谁、旧判据本来会拦谁」每天可查。
            passed, issues = check_rewrite_fidelity(fixture, art, match_context)
            match_passed, match_issues = validate_article_vs_match_data(
                fixture, art, match_context)
            _subject = str(topic.get("title") or topic.get("label")
                           or topic.get("话题") or "未命名选题")[:40]
            _g = gate_v2.fact_gate(
                art, fixture, match_context, subject=_subject,
                legacy=(match_passed and passed, list(match_issues)))
            gate_v2.attach(art, _g["record"])
            # 计划 7.3：**v2 硬闸门自己必须入台账**。2026-11-05 v2 首日暴露：
            # 改写路径（Pipeline A）只在被拦时走 _note_consistency_reject，通过时一条不记，
            # 于是台账里 events=2 全是 warn-only、blocking_checks=0 → 拦截率「未接入」
            # → verify_publish_gate 的硬项永久红。那不是「没违规」，是**没观测**。
            # blocking=True 的语义是「这是一道硬校验」（不等于它拦了），passed 表是否通过。
            try:
                import consistency_stats as _cs
                _cs.record(
                    blocking=True, passed=not _g["block"],
                    issues=(_g["record"].get("contradictions") or [])[:5],
                    tier="v2_fact", title=art.get("title", ""), subject=_subject)
            except Exception:
                pass        # 埋点不是闸门：炸了只丢观测，绝不阻断生成
            # 保真度里的「缺少球员/缺少队名」是**存在性**判据：正文用「他」「主队」
            # 指代是正常写法，不是篡改。只记分——这正是 10-12 / 10-13 两次熔断的形态。
            art["_fidelity"] = {"ok": passed, "issues": list(issues)}
            if _g["block"]:
                last_hint = _g["hint"]
                _note_consistency_reject(f"[{_subject}] {last_hint}")
                if attempt < max_retries:
                    print(f"   🔁 事实矛盾(attempt {attempt+1}/{max_retries+1})：{last_hint[:80]}")
                    continue
                if not topic.get("_degraded"):
                    _downgrade_topic(topic)
                    # 阶段名仍用「一致性校验」：它是 degrade.py 的统计维度，
                    # 改名会让历史降级数据断档。性质写在 detail 里。
                    degrade.note("一致性校验", f"事实矛盾·连续冲突: {last_hint[:60]}",
                                 action=f"降级为低风险板块（{topic.get('content_type')}）后重生成一次")
                    return _rewrite_with_retry(topic, match_context, index, source, 1, date_str)
                degrade.note("一致性校验", f"事实矛盾·降级后仍冲突: {last_hint[:60]}",
                             action="丢弃该选题，交由候选池补位")
                return {}, f"事实矛盾: {last_hint}"

            # 计划 11.3 / 12.3 反洗稿。2026-12-14 信用分事故后**两者分道**：
            # 平台对「站内相似内容」按次真扣分（信用分 90→55，权益全停），
            # 洗稿型指标（连续重合 / gram 重合率）升级为**阻断**——重生成一次，
            # 仍不过丢该篇（合规方向，配得上阻断项资格）；
            # 信息增量（事实点数 parity）是流量优化项，维持只记分不阻断——
            # 纪律：流量优化项不配当发布阻断项，为它丢整篇是本末倒置。
            _src_texts = extract_source_texts(source)
            if _src_texts:
                _sim_ok, _sim_issues, _sim_metrics = check_similarity_gate(art, _src_texts)
                _inc_ok, _inc_issues, _inc_metrics = check_information_increment(art, _src_texts)
                art["_similarity"] = _sim_metrics
                art["_increment"] = _inc_metrics
                if not _sim_ok:
                    _ac_hint = "；".join(_sim_issues)
                    art["_anti_copy"] = {"ok": False, "issues": _sim_issues,
                                         "blocking": True}
                    last_hint = (_ac_hint + "。请用全新表达重写、切勿复述源文句子，"
                                 "并补充源文没有的事实（数据补充 / 历史对比 / 双源交叉）。")
                    if attempt < max_retries:
                        print(f"   🔁 洗稿型相似度未过(attempt {attempt+1}/{max_retries+1}):"
                              f" {_ac_hint[:80]}")
                        continue
                    return {}, f"反洗稿相似度检查未过: {last_hint}"
                if not _inc_ok:
                    art["_anti_copy"] = {"ok": False, "issues": _inc_issues}
                    degrade.note("反洗稿记分", "；".join(_inc_issues)[:60],
                                 action="不阻断发布，已记入 metadata 的 _anti_copy"
                                        "（信息增量为流量优化项）")

            # 计划合规·标题评分（及格线 60）：v2 只记分 + 机械兜底，不再因分数丢弃成稿。
            # 旧逻辑「重拟→仍不过→丢弃」是 11-04 那篇「大罗VS C罗」绕道出口的由来，
            # 而丢弃换来的不是质量，是当天少一篇。
            _ct = topic.get("content_type", "热点球评")
            _recent = recent_titles_for_gate(date_str or "")
            # 走安全入口：评分器崩了只记「未判定」，不让它把整篇稿子带走
            _sc, _sc_pass, _sc_reasons, _sc_judged = _safe_title_score(
                topic, art.get("title", ""), _ct, date_str or "",
                recent_titles=_recent, stage="首次评分")
            if not _sc_pass:
                # 重拟是「增量」环节：它崩了只能保留原标题，**绝不能连带丢掉整篇**。
                # 2026-11-05 晚间 title_brief 的 score 字段撞车（选题排序分 int 被当成
                # 比分 dict）就是从这一行冒出去的：每条稿重试 3 次、3 次全崩，整篇丢弃，
                # 本批 3 篇只活下 1 篇预测稿（而预测稿又不发头条）→ 0 篇发布。
                # 越界/类型错属于「我们自己的 bug」，不该由稿子承担代价。
                try:
                    _new_title = repick_title(topic, art, _sc_reasons, date_str or "",
                                              recent_titles=_recent)
                except Exception as _e:
                    import traceback as _tb
                    _tb.print_exc()
                    degrade.note("标题重拟异常", f"{type(_e).__name__}: {str(_e)[:60]}",
                                 action="保留原标题继续成稿（只影响增量，不丢整篇）")
                    _new_title = ""
                if _new_title:
                    art["title"] = _new_title
                    _sc, _sc_pass, _sc_reasons, _sc_judged = _safe_title_score(
                        topic, _new_title, _ct, date_str or "",
                        recent_titles=_recent, stage="重拟后复评")
            # 锚点重拟（2026-11-16 改动点 4）：**只在标题已经过关时**做。
            # 标题没过关的走上面那条重拟路径（它按分数缺口重写，优先级更高）；
            # 这里治的是「标题够分但读者不知道场上发生了啥」——11-10 起锚点归零的
            # 直接形态。素材里没有过程就跳过，绝不为了覆盖率编时间点。
            if _sc_pass:
                _at = repick_for_anchor(topic, art, date_str or "", recent_titles=_recent)
                if _at:
                    art["title"] = _at
                    art["_anchor_repick"] = True
            art["_title_score"] = {"score": _sc, "ok": _sc_pass, "reasons": _sc_reasons,
                                   "judged": _sc_judged}
            if not _sc_pass:
                # 三要素兜底仍保留：它只用事实卡已有数字/队名机械拼接，不新增事实，
                # 且只影响「增量」，所以是兜底而不是放水。
                _el_ok, _el_judged = _safe_elements_ok(art.get("title", ""))
                if not _el_ok:
                    _fb = _safe_title_candidates(topic)
                    if _fb:
                        art["title"] = _fb[0]
                        art["_title_fallback"] = "elements"
                if gate_v2.blocking("title_score"):        # strict 回滚口径
                    last_hint = (f"标题未达及格线({_sc}分): " + "; ".join(_sc_reasons) +
                                 "。请按公式重拟：具体球队/球员 + 一个可核对数字 + 一处对比/落差，"
                                 "字数18-30，不要以疑问句收尾，不要用「豪门/劲旅」这类代称。")
                    if attempt < max_retries:
                        continue
                    return {}, f"标题评分未过: {last_hint}"
                degrade.note("标题评分记分", f"{_sc}分：{'；'.join(_sc_reasons)[:50]}",
                             action="不阻断发布，已尝试重拟与三要素兜底（v2 只记分）")
            note_generated_title(art.get("title", ""))


            # 诱导话术硬校验（2026-11-06 新增）：命中即打回，**不放行**。
            # 对应信用分 20 分档三条（诱导交互/违规涨粉/引导互粉）与 70 分档（宣扬赌博）。
            # 与下面的「互动引导」方向相反：那个查「缺不缺讨论入口」（质量），
            # 这个查「有没有索要关注/博彩话术」（合规）。两者不能合成一道。
            _ind = check_inducement(art)
            if not _ind["ok"]:
                last_hint = _ind["hint"]
                art["_inducement"] = {"ok": False, "hits": _ind["hits"]}
                if attempt < max_retries:
                    print(f"   🚫 诱导话术(attempt {attempt+1}/{max_retries+1})："
                          f"{_ind['detail'][0][:80]}")
                    continue
                return {}, f"诱导话术未过: {_ind['detail'][0]}"

            # 互动引导（质量项）：给读者留一个可回复的入口；缺了只记分，不丢整篇。
            # 2026-11-06 起不再要求「关注引导」（索要关注属诱导交互，已由上一道拦）。
            _ib = check_interaction_bait(art)
            if not _ib["ok"]:
                last_hint = _bait_retry_hint(_ib)
                art["_interaction"] = {"ok": False, "missing": list(_ib["missing"])}
                if gate_v2.blocking("interaction") and attempt < max_retries:
                    print(f"   🔁 互动引导未达标(attempt {attempt+1}/{max_retries+1})："
                          f"缺 {'、'.join(_ib['missing'])}")
                    continue
                degrade.note("互动引导未达标", f"缺 {'、'.join(_ib['missing'])}",
                             action="保存侧模板兜底注入（不丢弃成稿）")

            # 计划合规·AI 生成标注（7.2，发布前强制；改写路径的一致性校验由上方 fidelity 承担）
            append_ai_annotation(art, art.get("ai_perspective"))
            return art, None

        except Exception as e:
            last_hint = f"异常: {e}"
            # 打印完整栈：原先只留一句 str(e)，2026-11-05 晚间「'int' object has
            # no attribute 'get'」因此完全无法定位（日志里只有这一句）。
            import traceback
            traceback.print_exc()
            if attempt >= max_retries:
                degrade.note("标题评分", f"改写异常: {type(e).__name__}: {str(e)[:60]}",
                             action="按上一版配比直接生成，不阻塞发布")
                return {}, f"改写异常: {e}"

    degrade.note("评分连续不过", "重生成次数耗尽", action="丢弃该选题并由候选池补位")
    return {}, "改写失败"


def generate_article_with_retry(topic, match_context, index, max_retries=2, date_str=None):
    """改写路径：从直播吧/懂球帝源文章改写为老六风格（Pipeline A）。"""
    if not match_context or match_context.get("data_source") not in ("zhibo8", "dongqiudi"):
        return {}, "Pipeline A 不可用：数据源非直播吧/懂球帝"

    source = _find_source_article(topic, match_context)
    if not source:
        # 如果没匹配到战报，尝试去 news_articles / transfer_news 中懒加载正文
        all_news = list(match_context.get("news_articles", [])) + \
                   list(match_context.get("transfer_news", []))
        if all_news:
            topic_text = (topic.get("title", "") + " " + topic.get("angle", "")).lower()
            topic_kw = set(k.lower() for k in (topic.get("keywords", []) or []) + (topic.get("keywords_cn", []) or []))
            for art in all_news:
                art_title = art.get("title", "").lower()
                # 检查标题是否包含话题关键词
                kw_match = any(kw in art_title for kw in topic_kw) if topic_kw else False
                title_word_match = any(word in topic_text for word in art_title.split())
                if kw_match or title_word_match or len(topic_kw) == 0:
                    # 懒加载正文
                    article_text = art.get("article_text", "")
                    if not article_text or len(article_text) < 100:
                        from media_scraper import SportsScraper
                        try:
                            scraper = SportsScraper()
                            article_text = scraper.scrape_zhibo8_article_content(art.get("url", ""))
                        except Exception:
                            article_text = ""
                    if article_text and len(article_text) >= 100:
                        source = {"article_text": article_text, "fixture": {
                            "source": "zhibo8", "home_team": "", "away_team": "",
                            "league": topic.get("content_type", ""),
                            "article_text": article_text, "source_images": []}}
                        break

    if not source:
        return {}, f"Pipeline A：未找到与话题「{topic.get('title','')[:20]}」匹配的源文章"

    return _rewrite_with_retry(topic, match_context, index, source,
                               max_retries, date_str)


# ============================================================
# Hupu Data Collection & Article Generation
# ============================================================

# ── 溯源标注（计划第十章：提高溯源覆盖率）─────────────────────────────
# LLM 改写路径此前不写 sources_used/source_post，导致溯源覆盖率长期偏低
# （实测 793 篇仅 38 篇有值）。而真实来源其实一直挂在
# article["_source_fixture"] 上（直播吧/懂球帝源文），只是没有落成标注。
# 这里把它显式写进 metadata（**只写元数据，不改正文**，符合「信号/事实不入正文」）。
_SOURCE_DISPLAY = {
    "zhibo8": "直播吧 zhibo8.cc",
    "dongqiudi": "懂球帝 dongqiudi.com",
}


def _source_display_name(key) -> str:
    k = str(key or "").strip()
    return _SOURCE_DISPLAY.get(k.lower(), k)


def resolve_provenance(art: dict) -> tuple:
    """从成稿解析可信来源标注，返回 (sources_used, source_post)。

    - sources_used：确定性供给已填则原样保留；否则从 `_source_fixture` 的媒体来源派生。
    - source_post：源文标题（供 data_collector 跨日同题去重）；取不到就留空，
      **绝不编造**（诚实原则：没有的来源不冒充）。
    """
    used = [str(s).strip() for s in (art.get("sources_used") or [])
            if s and str(s).strip()]
    fx = art.get("_source_fixture") or {}
    if not isinstance(fx, dict):
        fx = {}
    media = _source_display_name(fx.get("source"))
    if media and media not in used:
        used.append(media)
    post = str(art.get("source_post") or "").strip()
    if not post:
        post = str(fx.get("article_title") or fx.get("title") or "").strip()
    return used, post


def ensure_batch_attribution(articles, batch_name, batch_time=""):
    """给漏写批次归属的成稿补齐 batch_name / batch_time（就地修改）。

    为什么必须补：publisher.py 用 ``--batch`` 过滤文章，而过滤依据是 frontmatter
    的 batch_name。任何追加路径（突发球评/确定性供给/节点事件/赛前预测）只要漏写
    这一项，文章就会被当成「其他批次」静默跳过——生成了、入库了，却永远发不出去
    （2026-10-25 晚间预测稿实证：batch_name 为空、is_prediction 也没落，纯靠
    「空值被过滤」意外挡住）。

    ⚠️ 预测稿同样补归属，但保留 ``_is_prediction``：publisher 会显式跳过预测稿
    （R13 决策④），所以补 batch_name 不会让它被发出去；反而消除了「批次过滤 0
    命中 → 降级发布全部 → 预测稿漏发」这条隐患。

    返回补齐的篇数（供调用方打日志/验收）。
    """
    filled = 0
    for a in articles or []:
        if not isinstance(a, dict):
            continue
        if not a.get("_batch_name") and batch_name:
            a["_batch_name"] = batch_name
            filled += 1
        if not a.get("_batch_time") and batch_time:
            a["_batch_time"] = batch_time
    return filled


# ——————————————————————————————————————————————
# 配图下限（2026-11-05 用户要求：单篇至少 3 张相关配图）
# ——————————————————————————————————————————————
MIN_ARTICLE_IMAGES = 3

# 生效日：验收只对这一天（含）之后生成的批次判「每篇 3 张」。
# 存量批次是 0~1 张，拿来判等于天生 FAIL，真正的退化反而看不见。
IMAGE_FLOOR_SINCE = "2026-11-05"

# 正文插图的尺寸闸门比封面宽：头条正文渲染宽度 ~640px，600×400 已经够清晰；
# 封面（第一张）必须 800×600。混用同一个闸门会把新闻源图床的 720×480 整批拒掉
# （2026-11-05 实测：那条链路本来能拿 3 张，却因为闸门一张都落不了盘）。
BODY_IMG_MIN_W, BODY_IMG_MIN_H = 600, 400


def _inject_images(content: str, downloaded: list) -> str:
    """把已下载的图按 `## ` 分节插进正文，**一张都不丢**。

    旧实现是 `if si < len(downloaded)`：稿子只有 2 节、图有 3 张时，第 3 张既不进正文
    也不报错——图下载了，读者看不见，台账却记了 3 张。这正是「配图数上去了、观感没变」
    的典型形态。现在多出来的图追加到文末，保证「下载了几张，正文里就有几张」。
    """
    if not downloaded:
        return content
    refs = [f"\n![{img.get('description') or f'配图{i + 1}'}](images/{img['filename']})\n"
            for i, img in enumerate(downloaded)]

    sections = content.split("\n## ")
    if len(sections) > 1:
        head, secs = sections[0], sections[1:]
        parts = [head]
        for si, sec in enumerate(secs):
            parts.append("## " + sec)
            if si < len(refs):
                parts.append(refs[si])
        out = "\n".join(parts)
        rest = refs[len(secs):]
        if rest:
            out = out.rstrip() + "\n" + "".join(rest)
        return out
    return content.rstrip() + "\n" + "".join(refs)


def _try_sentence_repair(art, date_str, cmpl):
    """命中「话术类 20 分档」时删句重判；能救就返回通过的结果，救不了原样返回。

    为什么值得单独一层（2026-11-11 晚间）：一句结尾的「…关注…」让本批 2 篇全部
    被丢掉、发布集合 0 篇、`batches_completed` 不写 evening，第二天心跳报
    「缺失批次」。扣 20 分和交 0 篇不是同一个量级的账 —— 删掉那一句照发才对。

    边界靠 `compliance_gate.repairable_by_sentence` 卡（判据从规则表读：
    只有 `judge=inducement` 且 `credit<=20` 才修；不实/侵权/赌博 70 分档一律不修，
    那些删句等于抹掉错误证据）。删完**必须重判**，仍不干净就返回原结果。
    """
    if not isinstance(cmpl, dict) or not cmpl.get("drop"):
        return cmpl
    try:
        if not compliance_gate.repairable_by_sentence(cmpl.get("blocked_by")):
            return cmpl
        fixed, cut = interaction_bait.strip_inducement(art.get("content") or "")
        if not cut:
            return cmpl
        recheck = compliance_gate.audit_article(art, date_str, body=fixed)
    except Exception as exc:                       # 修复链自己炸了 → 按原判丢弃
        print(f"   ⚠️ 删句修复异常（按原判丢弃）：{type(exc).__name__}: {exc}")
        return cmpl
    if recheck.get("drop"):
        print(f"   ⚠️ 删句后仍命中 {recheck.get('blocked_by')}，按原判丢弃")
        return cmpl
    art["content"] = fixed
    # 删了哪几句要留证：不落这一项，「这篇收尾为什么变短了」永远查不到
    art["_compliance_sentence_removed"] = {
        "removed": [s[:80] for s in cut],
        "blocked_by": list(cmpl.get("blocked_by") or []),
    }
    print(f"   ✂️ 合规删句后放行（删 {len(cut)} 句，其余照发）："
          f"{art.get('title', '')[:26]}")
    degrade.note("合规删句", "；".join(s[:40] for s in cut[:2]),
                 action="删掉违规话术句后照发（20 分档不值得交 0 篇）")
    return recheck


def _append_scope_note(art: dict) -> bool:
    """给「用了一堆数字」的稿子补一句数据口径声明。

    ## 为什么要这句（2026-12-09，对标懂球帝技术统计页）

    读者看到一串数字，第一个疑问永远是「这数据哪来的、可不可信」。头部做法是
    每条数据稿固定带一句口径说明（懂球帝：「只陈述已经发生的比赛数据」）。

    ## 只写能如实兑现的那半句

    素材来自公开赛事报道与赛果统计，就写这个。**不写**「不构成投注建议」一类的
    表述 —— 我们要回答的是「数据来源」，不是「这不是赌球」；后一种写法把
    敏感语境主动引进来，平台侧风险大于收益。也不写「据某数据商」：我们没有
    任何数据商的授权数据，写了就是虚假引用。

    ## 位置与形式

    - 写成**独立的句子**，不写成括号：`publisher.strip_ai_parentheticals`
      会把「（数据来源…）」整段删掉，括号形式等于白写；
    - 用配置里的唯一文本（`metric_sheet.scope_note`），不在这里另写一份 ——
      两份文案迟早对不上。

    ## 触发条件为什么收得紧

    只有「数据对比」型、或选题带了已核对数字、或正文真的出现 ≥3 个标准指标
    才加。这句话一旦篇篇都有就变成新的模板化收尾（11-01 已把「每篇结尾
    一模一样」定过性）。配置缺失时**不加**，宁可不写也不瞎写来源。

    Returns:
        是否真的加上了（便于测试与留证，不参与发布判定）。
    """
    if not isinstance(art, dict):
        return False
    note = metric_sheet.scope_note()
    if not note:
        return False
    content = art.get("content") or ""
    if not content or note in content:
        return False
    ctype = str(art.get("content_type") or "")
    has_numbers = bool(art.get("key_numbers") or [])
    metric_hits = metric_sheet.match(content)
    if not (ctype == "数据对比" or has_numbers or len(metric_hits) >= 3):
        return False
    # 若稿子已经带了 AI 标注块（生成通道先加的），声明插在它**前面**：
    # 平台要求标注留在文末，声明挤到它后面等于把标注顶上去。
    mark = "\n---\n> 🤖 **本文由 AI 生成**"
    if mark in content:
        head, tail = content.split(mark, 1)
        # 多补一个换行：`---` 紧贴正文行会被 Markdown 解析成「把上一行变成标题」，
        # 声明那句就变成了小标题 —— 排在它前面的正是这句声明。
        art["content"] = head.rstrip() + "\n\n" + note + "\n" + mark + tail
    else:
        art["content"] = content.rstrip() + "\n\n" + note
    art["_scope_note_added"] = note
    return True


def save_articles_local(date_str, articles, images_map, topics, match_data, extra=None,
                        pre_downloaded_images=None):
    """Save articles directly to filesystem (no Flask dependency).

    pre_downloaded_images: dict mapping article index (0-based in articles list)
                           to list of already-downloaded image info dicts.
                           When present, skips URL download for that article.
    """
    print(f"\n[4/5] 保存文章...")
    image_service = ImageService(config={
        "images": {"min_width": 800, "min_height": 600, "max_size_bytes": 5242880,
                   "min_size_bytes": 51200, "max_per_article": 5, "required_per_article": 3}})
    file_writer = FileWriter(base_dir=str(OUTPUT_DIR))

    date_dir = OUTPUT_DIR / date_str
    date_dir.mkdir(parents=True, exist_ok=True)
    images_dir = date_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    saved = []
    compliance_dropped = []
    all_hashes = set()
    pre_downloaded = pre_downloaded_images or {}

    for i, art in enumerate(articles):
        idx = i + 1
        # P2-7: 补全栏目/风格/互动字段，避免 metadata 出现空字段（垂直锚点缺失）
        fill_article_defaults(art)

        # 出口最后一道（P0-1）：三要素在**所有**生成路径上都要生效。
        # 各条生成路径都有自己的「重试几次后兜底放行」，口子就留在这里——11-04 那篇
        # 「大罗VS C罗巅峰数据对决，谁才是真正的锋线之王？」正是这样出去的。
        # 这里用 title_brief.candidates（纯本地、只用事实卡已有数字）兜一道；
        # 拼不出来就如实留证，不丢整篇：三要素只影响「增量」（这篇大概率没人点），
        # 硬违规才影响「存量」（伤信任），两者不能同等处置。
        _tel_now = title_elements.check(art.get("title", ""))
        if not _tel_now["ok"]:
            _fixed = next((c for c in title_brief.candidates(art)
                           if title_elements.check(c)["ok"]), "")
            if _fixed:
                art["original_title"] = art.get("title", "")
                art["_title_fallback"] = "save_side"
                print(f"   🔧 三要素出口兜底：{art['original_title'][:26]} → {_fixed[:26]}")
                art["title"] = _fixed
                degrade.note("标题三要素", "出口兜底换机械模板",
                             action="只换标题，正文不动")
            else:
                print(f"   ⚠️ 三要素不足且拼不出模板标题，保留原题并留证："
                      f"{art.get('title', '')[:30]}")
                degrade.note("标题三要素", "缺可用数字/专名，拼不出兜底标题",
                             action="保留原题发布，metadata 记 title_elements.count")

        # 标题闸门出口复核（2026-11-11）：生成侧有 4 处 title_gate.check，但它们是
        # **按通道**接的——漏一条通道就漏一篇。11-09「曼联4-4维拉，多古补时救主还是遮羞？」
        # 就是这样出去的（当天窗口内疑问收尾已 32 篇，本篇仍按 64 分放行）。
        # save_articles_local 是所有生成通道的唯一汇聚点，所以在这里再判一次。
        #
        # 判出来不过时**不阻断发布**：疑问收尾是流量优化项，头条不因它扣分，
        # 拿它卡发布等于用一个 CTR 指标决定「今天发不发」——那是 11-10/11-11 那次
        # 0 篇事故的同一类错误。这里只做两件事：能换就换机械模板，换不了就留证。
        _tg_exp = title_gate.check(art.get("title", ""),
                                   recent_titles_for_gate(date_str or ""))
        if not _tg_exp["ok"]:
            _tg_fixed = ""
            try:
                _tg_fixed = next(
                    (c for c in title_brief.candidates(art)
                     if title_gate.check(c, recent_titles_for_gate(date_str or ""))["ok"]
                     and title_elements.check(c)["ok"]), "")
            except Exception as e:
                _unjudged(e, "标题闸门出口兜底")
            if _tg_fixed:
                art["original_title"] = art.get("title", "")
                art["title"] = _tg_fixed
                art["_title_fallback"] = "export_gate"
                print(f"   🔧 标题闸门出口兜底：{art['original_title'][:24]} → {_tg_fixed[:24]}")
                degrade.note("标题闸门", _tg_exp["reason"] or "结构违规",
                             action="出口换机械模板标题，正文不动")
            else:
                # 留证到 metadata（art 上的下划线字段由保存层挑字段时带走）
                art["_title_gate_blocked"] = _tg_exp["reason"] or "结构违规"
                print(f"   ⚠️ 标题闸门出口判不合格且拼不出替代标题，"
                      f"保留原题发布并留证：{art.get('title', '')[:26]}"
                      f"（{_tg_exp['reason']}）")
                degrade.note("标题闸门", _tg_exp["reason"] or "结构违规",
                             action="保留原题发布，metadata.articles[].title_gate_blocked 留证")

        prefix = f"article-{idx}-img"

        downloaded = []

        # —— 数据图（2026-11-05，优先级最高）——
        # 用户要求「每篇至少 3 张相关配图」，但两类图源都不够用：爬新闻站有版权
        # 风险（见 docs/audit/2026-11-05-配图版权与替代方案.md），免费图库在足球
        # 题材上结构性为空（球员肖像权不在图库手里）。
        #
        # 数据图换个思路：把正文**已经写出来**的事实重绘一遍。图里的队、比分、
        # 积分全部来自正文，相关性由 image_relevance 逐条核验；版权上完全干净，
        # 因为是自己算、自己画。放在最前面还有两个正向副作用：第一张会被头条
        # 选作封面，而数据图不怕被投诉；它也不会因为图源断线而消失。
        #
        # 被闸门拒掉的图必须**从磁盘删掉**——file_writer 是扫 images 目录得出
        # image_paths 的，留在盘上就会被当成已配图，台账记 3 张、读者看到 2 张。
        _chart_dropped: list[dict] = []
        if not pre_downloaded:
            try:
                _cands = data_chart.candidates(art, match_data, out_dir=images_dir,
                                               prefix=f"{prefix}-src")
                _kept, _chart_dropped = image_relevance.filter_candidates(_cands, art)
                for _c in _kept:
                    if len(downloaded) >= MIN_ARTICLE_IMAGES:
                        break
                    _dst = images_dir / f"{prefix}-{len(downloaded) + 1:03d}.jpg"
                    try:
                        os.replace(_c["path"], _dst)
                        _md5 = hashlib.md5(_dst.read_bytes()).hexdigest()
                    except OSError as _exc:
                        degrade.note("数据图", f"落盘失败：{_exc}", action="跳过该图")
                        continue
                    all_hashes.add(_md5)
                    downloaded.append({"local_path": str(_dst), "filename": _dst.name,
                                       "url": "", "md5": _md5,
                                       "width": _c.get("width", data_chart.W),
                                       "height": _c.get("height", data_chart.H),
                                       "description": _c.get("caption") or "数据图",
                                       "source": f"chart:{_c.get('kind', '')}",
                                       "anchor": _c.get("anchor"),
                                       "relevance": _c.get("relevance")})
            except Exception as _exc:
                degrade.note("数据图", f"生成异常：{type(_exc).__name__}: {_exc}",
                             action="跳过数据图，继续用网络图/信息图兜底")
            finally:
                for _p in images_dir.glob(f"{prefix}-src-*.jpg"):
                    try:
                        _p.unlink()
                    except OSError:
                        pass
        if _chart_dropped:
            degrade.note("配图相关性",
                         "；".join(f"{d.get('kind')}：{d.get('reject_reason')}"
                                  for d in _chart_dropped[:3]),
                         action="这些图与正文不符，已弃用（宁缺毋滥）")

        if i in pre_downloaded:
            # Use pre-downloaded (already cropped) images
            for img_info in pre_downloaded[i]:
                if len(downloaded) >= 3:
                    break
                if img_info.get("md5"):
                    all_hashes.add(img_info["md5"])
                downloaded.append(img_info)
        else:
            # Download images from URLs
            _attr_by_url = {img["url"]: img.get("attribution")
                            for img in (images_map.get(i) or [])
                            if isinstance(img, dict) and img.get("attribution")}
            _fallback_by_url = {img["url"]: img.get("fallback")
                                for img in (images_map.get(i) or [])
                                if isinstance(img, dict) and img.get("fallback")}
            _source_by_url = {img["url"]: img.get("source")
                              for img in (images_map.get(i) or [])
                              if isinstance(img, dict) and img.get("source")}
            # 溯源（2026-11-06）：这张图是从哪篇报道里抠出来的、按哪个实体搜到的。
            # 只记 "source=news_body" 说明不了任何问题 —— 用户说「图片还是有问题」时，
            # 需要的正是「这张来自哪篇报道」「搜的是哪支队」这两个信息，
            # 否则只能靠肉眼猜（而图在 runner 上，跑完就没了）。
            _origin_by_url = {img["url"]: {"article_url": img.get("article_url", ""),
                                           "query": img.get("query", ""),
                                           "alt": str(img.get("alt") or "")[:60]}
                              for img in (images_map.get(i) or [])
                              if isinstance(img, dict) and img.get("url")}
            img_urls = [img["url"] for img in images_map.get(i, [])[:5]]
            for j, url in enumerate(img_urls):
                if len(downloaded) >= MIN_ARTICLE_IMAGES:
                    break
                if not url or not url.startswith("http"):
                    continue
                # 第一张会被头条选作封面 → 走 800×600；其余是正文插图 → 600×400
                _is_cover = not downloaded
                result = image_service.download_image(
                    url=url, target_dir=images_dir,
                    prefix=prefix, index=len(downloaded)+1,
                    existing_hashes=all_hashes,
                    min_width=800 if _is_cover else BODY_IMG_MIN_W,
                    min_height=600 if _is_cover else BODY_IMG_MIN_H,
                    fallback_url=_fallback_by_url.get(url))
                if result:
                    all_hashes.add(result["md5"])
                    # 署名信息随下载结果透传：只有真的落盘的图才署名。
                    # 在 metadata 里记 attribution 而正文不写 = 许可违规（CC BY 要求署名）。
                    if _attr_by_url.get(url):
                        result["attribution"] = _attr_by_url[url]
                    result["source"] = _source_by_url.get(url, "")
                    if _origin_by_url.get(url):
                        result["origin"] = _origin_by_url[url]
                    downloaded.append(result)

        if not downloaded:
            # —— P0-3 封面兜底（2026-11-04）——
            # 图源全断时（维基超时熔断 / Unsplash 无 Key / DuckDuckGo 被挡 / footyrenders 停用）
            # 即使实体识别 100% 正确也是 0 图，而 0 图 ⇒ 头条主动点「无封面」⇒ 聚合 CTR
            # 0.52%（有封面 2.07%）。数据卡是原创信息图（标题 + 标题里已有的数字 + 来源标注），
            # 不引版权素材，也不碰计划 2.2 禁用的「随机图库图文不符」红线。
            _card = cover_card.render({"title": art.get("title", ""),
                                       "column": art.get("column_name") or art.get("content_type", "")},
                                      out_dir=images_dir,
                                      filename=f"{prefix}-{1:03d}.jpg")
            if _card:
                _cpath = Path(_card)
                _cmd5 = hashlib.md5(_cpath.read_bytes()).hexdigest()
                all_hashes.add(_cmd5)
                downloaded.append({"local_path": _card, "filename": _cpath.name,
                                   "url": "", "md5": _cmd5,
                                   "width": cover_card.W, "height": cover_card.H,
                                   "description": "原创信息图·标题卡",
                                   "source": "card:title", "theme": "navy"})
                degrade.note("封面兜底", "图源全断，改用标题数据卡",
                             action="已配图发布；数据卡只兜底观感，不替代真实图")
            else:
                # 2026-11-05：数据卡生成失败必须带上**真实原因**。此前的「字体/PIL 不可用」
                # 是一句猜测——实际是 CI 没有中文字体、卡片画出一排方框还当成成功。
                degrade.note("封面兜底", f"数据卡生成失败：{cover_card.LAST_ERROR or '未知原因'}",
                             action="照旧不配图发布，该篇计入无封面台账")

        # —— 每篇至少 3 张（2026-11-05 用户硬条件）——
        # 真实图源（新闻站爬取 / Commons / 图库）能拿几张就拿几张，缺口用**原创信息图**
        # 补。版式库有 7 种（标题/要点/数字/金句/问答/结构/对比）× 4 套配色，全部从
        # 这篇稿子自己的标题与正文派生——「相关」是结构性的，不靠检索碰运气，也没有
        # 版权问题。
        #
        # 为什么必须排到「换配色」这一档：实测存在正文只有一句话、标题没有数字的稿子，
        # 内容类版式全都抽不到素材。过去这时只出 1 张标题卡，「每篇 3 张」直接落空；
        # 现在退到同版式换配色，至少读者看到的是三张不同的图。
        if len(downloaded) < MIN_ARTICLE_IMAGES:
            # 已经用过的（版式, 配色）组合，精确到组合而不是整类版式。
            # 封面兜底那张是 title+navy；如果整类跳过 title，正文只有一句话的稿子
            # 就只剩金句卡一条路，只能补到 2 张——「每篇 3 张」当场落空。
            _used_cards = {
                (str(d.get("source", "")).split(":", 1)[1], d.get("theme") or "navy")
                for d in downloaded
                if isinstance(d, dict) and str(d.get("source", "")).startswith("card:")}
            _cards = cover_card.fill(
                art, out_dir=images_dir, prefix=prefix,
                start_index=len(downloaded) + 1,
                need=MIN_ARTICLE_IMAGES - len(downloaded),
                used_hashes=all_hashes,
                used_cards=_used_cards)
            if _cards:
                # 真实图源的张数要在 extend 之前数，而且要排除信息图自己——
                # 否则文案会变成「真实图源拿到 1 张」，而那张其实是刚刚的封面兜底卡
                _real = sum(1 for d in downloaded
                            if not str(d.get("source", "")).startswith("card:"))
                downloaded.extend(_cards)
                degrade.note("配图补齐", f"真实图源只拿到 {_real} 张",
                             action=f"用 {len(_cards)} 张原创信息图补到 {len(downloaded)} 张")
            if len(downloaded) < MIN_ARTICLE_IMAGES:
                # 这是**硬条件未达成**，不是可以默默接受的降级：
                # 「少一张图」在过去被 degrade.note 记一笔就过去了，没人会去看台账。
                # 现在同时写进 article 记录（image_shortfall），验收脚本据此报红。
                _short = MIN_ARTICLE_IMAGES - len(downloaded)
                art["_image_shortfall"] = {
                    "got": len(downloaded), "need": MIN_ARTICLE_IMAGES,
                    "reason": cover_card.LAST_ERROR or "信息图未产出",
                }
                degrade.note("配图不足",
                             f"仅 {len(downloaded)} 张（目标 {MIN_ARTICLE_IMAGES}），差 {_short} 张",
                             action=f"信息图也补不上：{cover_card.LAST_ERROR or '未知原因'}")
                print(f"   ❌《{art.get('title', '')[:20]}》配图 {len(downloaded)} 张 "
                      f"< {MIN_ARTICLE_IMAGES}（{cover_card.LAST_ERROR or '未知原因'}）")

        content = art.get("content", "")
        # Strip auto-generated markers first to sync with actual downloaded count
        content = re.sub(r'!\[配图\d+\]\(images/article-\d+-img-\d+\.jpg\)\n?', '', content)
        # 按节均匀插入；节数少于图数时多出来的图补到文末（`_inject_images` 里说明）
        content = _inject_images(content, downloaded)
        # —— 图片来源署名（合规硬要求，2026-11-04 补）——
        # 此前维基配图**完全没有署名**，而 CC BY / CC BY-SA 要求署名作者+许可，
        # 只在 metadata 里记一笔等于没署名。这里只署"真的进了正文的图"：
        # 从 downloaded 读 attribution（下载环节已透传），不署未落盘的候选。
        _credit_lines = []
        for _d in downloaded:
            _a = _d.get("attribution") if isinstance(_d, dict) else None
            _ln = _wmedia.credit_line(_a) if _a else ""
            if _ln and _ln not in _credit_lines:
                _credit_lines.append(_ln)
        if _credit_lines:
            content = _wmedia.append_credit(content, _credit_lines[:2])

        art["content"] = content

        # ————————————————————————————————————————————
        # 内容互动增强（不改动事实，只优化表达）
        # ————————————————————————————————————————————

        # 1. 标题优选：从 title + backup_title 中选点击率更高的
        title = art.get("title", "")
        backup = art.get("backup_title", "")
        if title and backup and backup != title:
            def _title_score(t):
                # 用闸门自己的尺子比 title / backup。
                #
                # 此前这里是**第七套**独立启发式：含数字 +3、含巨星 +2、
                # **含「?」+2**、含冒号 +1…… 而 title_gate 明令禁止疑问收尾。
                # 两套规则直接对撞：保存侧在奖励加问号，闸门在拦问号，
                # 谁赢取决于 backup_title 有没有问号 —— 这正是「闸门说违规、
                # 稿子还是疑问收尾发出去」的一条隐蔽通路。
                # 标题体系宁可少一套尺子，也不要两套相反的。
                try:
                    return score_title_plan({}, t, art.get("content_type", ""),
                                            recent_titles=recent_titles_for_gate(""))[0]
                except Exception:
                    return 0
            score_t, score_b = _title_score(title), _title_score(backup)
            if score_b > score_t:
                art["title"] = backup
                art["original_title"] = title
                print(f"   📝 标题优选: 「{title}」({score_t}分) → 「{backup}」({score_b}分)")
            elif title != backup:
                print(f"   📝 标题优选: 「{title}」({score_t}分) 保持 (备选「{backup}」{score_b}分)")

        # 2. 金句高亮：在正文中标记 golden_lines
        golden = art.get("golden_lines", [])
        if golden and isinstance(golden, list):
            content = art.get("content", "")
            # 只在正文中确实出现了的金句才做高亮
            for g in golden:
                g_clean = g.strip().strip('"').strip('"').strip("'")
                if g_clean and len(g_clean) > 8 and g_clean in content:
                    # 加粗+引号包裹，让它更显眼
                    content = content.replace(g_clean, f"**「{g_clean}」**", 1)
            # 如果有2+金句，文末加一个金句回顾框（类似"🎙️ 老六金句"）
            valid_golden = [g for g in golden if len(g.strip().strip('"')) > 8]
            if len(valid_golden) >= 2 and "老六金句" not in content:
                golden_block = "\n\n---\n🎙️ **老六金句**\n"
                for g in valid_golden[:3]:
                    gd = g.strip().strip('"')
                    golden_block += f"> *{gd}*\n\n"
                content += golden_block
            art["content"] = content

        # 2.5 数据口径声明（2026-12-09，对标懂球帝技术统计页）
        _append_scope_note(art)

        # 3. 互动钩子注入：把 LLM 自己写的 interaction_bait 落到文末
        bait = art.get("interaction_bait", "")
        if bait and len(bait) > 5 and bait not in art.get("content", ""):
            bait_clean = bait.strip().strip('"').strip('"')
            i_type = art.get("interaction_type", "")
            # 2026-11-01：**不再套模板外壳**。此前一律包成
            #   `---\n**💬 各位老铁：{bait}**\n👇 评论区见分晓！`
            # 每篇结尾一模一样，读者一眼看出是机器在收尾，比没有钩子更伤信任。
            # 现在只追加 LLM 自己写的那句话，让收尾读起来像人写的。
            art["content"] = f"{art.get('content', '')}\n\n{bait_clean}"
            print(f"   🎣 互动钩子: [{i_type}] {bait_clean[:40]}")

        # 4. 互动引导硬落地复核（R11 建议5 / 计划 13.5）：LLM 没给足关注/互动引导时，
        #    用模板兜底注入并复核——绝不因此丢弃整篇成稿（正文事实才是主体）。
        _ib = check_interaction_bait(art)
        if not _ib["ok"]:
            _inj = interaction_bait.inject(art)
            if _inj["changed"]:
                print(f"   🎣 互动引导兜底注入：缺 {'、'.join(_inj['injected'])}"
                      f" → {'已达标' if _inj['result']['ok'] else '仍未达标'}")
                degrade.note("互动引导兜底", f"缺 {'、'.join(_inj['injected'])}",
                             action="保存侧模板兜底注入")
            else:
                degrade.note("互动引导未达标", f"缺 {'、'.join(_ib['missing'])}",
                             action="模板兜底未生效，放行并留痕（不阻塞发布）")

        # ————————————————————————————————————————————
        # 出口统一合规审核（P0-1，2026-11-06）
        # ————————————————————————————————————————————
        # 起因：合规闸门原先只装在 `_rewrite_with_retry` 一条通道上。AST 扫过
        # 全部 `generate_*`，其余 6 条（一级确定性供给 4 个 + 紧急球评 + 前瞻）
        # 一个闸门都没有 ——「一半稿件从生成到发布，合规判定为零」，全压到发布前
        # 的 batch.yml 那一步；而那一层命中就是**停发整批**。
        #
        # 为什么收口在这里而不是逐个生成函数：出口是所有通道的唯一汇聚点，上面
        # 三要素兜底就是这么解的（注释写着「口子就留在这里」）。6 个生成函数逐个
        # 挂 = 6 处要记得改，而今天已经漏了 5 处 ——「规矩只写在一处，新通道不
        # 知道它存在」，与「同一规矩写两处只改一处」同源。
        #
        # 判据不重写：一律调 compliance_gate 的 j_*，规则清单也从规则表读。
        # 处置分档：block/rewrite → **丢这一篇**（不是停整批）；warn → 保留并留证。
        # 「少发一篇」可以补发，「停一整批」就是 0 篇 —— 两者代价差一个数量级。
        # 审核本身炸了**不阻断发布**（与埋点同一纪律），但必须 loud + 留痕。
        try:
            _cmpl = compliance_gate.audit_article(art, date_str,
                                                  body=art.get("content") or "")
        except Exception as _exc:
            _cmpl = {"drop": False, "blocked_by": [], "risk_score": 0,
                     "judged": 0, "total": 0, "verdicts": [],
                     "error": f"{type(_exc).__name__}: {_exc}"}
            print(f"   ⚠️ 出口合规审核异常（不阻断发布）：{_cmpl['error']}")
            degrade.note("合规审核", f"出口审核异常：{_cmpl['error']}",
                         action="放行并留痕；发布前那一层仍会审")
        # 2026-11-12：命中「话术类 20 分档」时，先做**句级修复**再决定丢不丢。
        # 11-11 晚间实证：两篇稿子结尾各带一句「…关注…」（来自当时还在强制要求
        # 账号引导的蓄水池提示词），TT-07/TT-08 各判 20 分 → 整篇丢 → 0 篇 →
        # 批次未完成 → 心跳告警。**扣 20 分与交 0 篇代价差一个数量级**，
        # 所以这一档的正确处置是「删掉那一句再发」。事实类判据（不实/侵权/赌博，
        # 70 分档）不在此列：删句等于抹掉错误证据，必须整篇丢。
        _cmpl = _try_sentence_repair(art, date_str, _cmpl)
        if _cmpl["drop"]:
            _blk = [v for v in _cmpl["verdicts"] if v["id"] in _cmpl["blocked_by"]]
            _by = "、".join(f"{v['id']}({v['credit']}分)" for v in _blk)
            print(f"   ⛔ 合规拦截，丢该篇（其余篇照常发布）：{_by}"
                  f" → {art.get('title', '')[:26]}")
            for _v in _blk:
                print(f"      {_v['id']} {_v['name']}：{_v['detail'][:78]}")
            degrade.note("合规审核", _by, action="丢弃该篇成稿，不停整批")
            compliance_dropped.append({"index": idx, "title": art.get("title", ""),
                                       "blocked_by": _cmpl["blocked_by"],
                                       "risk_score": _cmpl["risk_score"],
                                       "verdicts": _blk})
            # 已落盘的图一并删掉：file_writer 是扫 images 目录得出 image_paths 的，
            # 孤儿图会被后续统计当成「这篇有图」，台账与读者看到的又对不上。
            for _p in images_dir.glob(f"{prefix}*.jpg"):
                try:
                    _p.unlink()
                except OSError:
                    pass
            continue
        # 证据落盘契约：**成功也要写**。原先生成侧用「成功就不写字段」表示 ok，
        # 审核侧把「没有」读成「证据不足」——同一个「缺失」在两边含义相反，
        # 正是 11-06 认定「审核空转」的根因。
        art["_compliance"] = _cmpl

        # Save article
        art_data = {**art, "downloaded_images": downloaded,
                     "tags": art.get("keywords", []), "category": "足球",
                     "column_id": art.get("_column_id", ""),
                     "column_name": art.get("_column_name", ""),
                     "batch_name": art.get("_batch_name", ""),
                     "batch_time": art.get("_batch_time", "")}
        result = file_writer.save_article(date_str=date_str, index=idx, article_data=art_data)
        # 溯源标注（计划第十章）：从 _source_fixture 派生真实来源，只写元数据、不动正文
        _prov_sources, _prov_post = resolve_provenance(art)
        _rec = {"index": idx, "title": art.get("title", ""), "path": result["article_path"],
                "slug": result["slug"], "tags": art.get("keywords", []),
                "keywords": art.get("keywords", []), "images": result["image_paths"],
                # 每张数据图的「相关性证据」：图里画了谁、哪个数字、置信档。
                # 存**完整 anchor** 而不是摘要，验收脚本才能拿产物＋正文重跑一遍
                # 闸门做闭环复验；只存一句人读的 probe 就等于只留了个说法。
                "image_anchors": [{"file": d.get("filename"),
                                   "kind": d.get("source", ""),
                                   "anchor": d.get("anchor"),
                                   "confidence": (d.get("relevance") or {}).get("confidence", "")}
                                  for d in downloaded
                                  if isinstance(d, dict) and d.get("anchor")],
                # 每张原创信息图的版式与配色。没有这一栏，事后就无法回答
                # 「这篇为什么三张都是标题卡」——而版式单调正是用户最直接的观感。
                "image_cards": [{"file": d.get("filename"),
                                 "variant": str(d.get("source", "")).split(":", 1)[-1],
                                 "theme": d.get("theme", "")}
                                for d in downloaded
                                if isinstance(d, dict)
                                and str(d.get("source", "")).startswith("card:")],
                # 配图不足的硬记录（正常情况下不该出现；出现即验收报红）
                "image_shortfall": art.get("_image_shortfall"),
                # 每张图的来源溯源（2026-11-06 用户反馈「图片还是有问题」时加的）。
                # 原先只记 source=news_body / card:points，等于只说了「哪一类」，
                # 说不出「哪一篇报道、按哪个实体搜的」。图在 runner 上、跑完即销毁，
                # 不落这一栏就再也查不回来了。
                "image_provenance": [{"file": d.get("filename"),
                                      "kind": d.get("source", "") or "unknown",
                                      "url": d.get("url", ""),
                                      "origin": d.get("origin") or {},
                                      "width": d.get("width"), "height": d.get("height")}
                                     for d in downloaded if isinstance(d, dict)],
                # 闸门记录（2026-11-05 v2 闸门分级）：只在矛盾时拦，其余判据的
                # 分值与旧判据的对照结果全部落盘。没有这一栏，「放松了多少」就
                # 只能靠回忆——而「有结论没留证据」正是 38% 发布率一月无人发现的原因。
                "_gate": art.get("_gate"),
                "_title_score": art.get("_title_score"),
                "_anti_copy": art.get("_anti_copy"),
                "_fidelity": art.get("_fidelity"),
                "_interaction": art.get("_interaction"),
                "_consistency": art.get("_consistency"),
                # 出口合规审核留证（P0-1）：逐条规则的判定结果。成功也会写，
                # 判不了写 status=not_judged（不是省略）。没有这一栏，复盘时
                # 无法回答「这篇到底审过没有」——而「有结论没留证据」是本项目
                # 38% 发布率一个月无人发现的原因。
                "_compliance": art.get("_compliance"),
                # 删句修复留证（2026-11-12）：删了哪几句、因为哪条规则。
                # 不落这一项，「这篇为什么读起来收尾变短了」永远查不到。
                # 只在真删过时写（成功也不写空字段会让「没修」与「修了0句」混为一谈）。
                **({"compliance_sentence_removed": art["_compliance_sentence_removed"]}
                   if art.get("_compliance_sentence_removed") else {}),
                "sources_used": _prov_sources,
                "source_post": _prov_post,
                "originality_note": art.get("originality_note", ""),
                "content_type": art.get("content_type", ""),
                # 选题类型（计划 5.1 / R11）：落盘到批次 metadata，供看板按「选题类型」
                # 分组统计效果、供 ratio_tuner 以选题类型为调参轴（而非栏目）。
                # 形态优先于主题（见 topic_category 模块），判定不了即「未分类」，不猜。
                "topic_category": topic_category.classify(
                    {"title": art.get("title", ""),
                     "content_type": art.get("content_type", ""),
                     "keywords_cn": art.get("keywords", [])}),
                "column_id": art.get("_column_id", ""),
                "column_name": art.get("_column_name", ""),
                "batch_name": art.get("_batch_name", ""),
                # 晚间赛前预测稿：按**依据**分级决定发不发（唯一口径 prediction_gate）。
                # 只写 is_prediction 不够了：有据前瞻（basis≥2 项）是要发布的，
                # 看板/配额如果继续按体裁一律剔除，就会少算一篇发布量。
                "is_prediction": bool(art.get("_is_prediction")),
                "prediction_basis": (len(art.get("_prediction_basis") or [])
                                     if art.get("_is_prediction") else 0),
                "prediction_basis_items": list(art.get("_prediction_basis") or []),
                # 隔夜战报（P0-1）：跨批 match_id 去重的唯一依据，也是
                # 14 天后定向观测「这条通道值不值得留」的标记。
                # 必须落进 metadata —— 只在文章对象上留着下划线标记，
                # 一旦保存层挑字段就丢，导致同一场比赛被写两遍（同 10-25 预测稿漏标）。
                "is_recap": bool(art.get("_is_recap")),
                # 计划 12.1：三层供给打标（一级·确定性 / 二级·突发 / 三级·软性）
                "supply_layer": supply_mix.tag(art),
                # 标题三要素留证（P0-1）：发布后 CTR 回流要能按「数字/对比/专名」分层归因。
                # 只落判据结果，不落「合格与否」——合格线会随复盘调整，判据不会。
                "title_elements": title_elements.extract(art.get("title", "")).to_row(),
                # 标题闸门判据留证：分数 + 是否疑问收尾 + 限额用量 + 走的哪条兜底
                "title_gate": _title_gate_row(art, date_str),
                # 正文摘要指标（P1-2 观测基础）：正文 .md 只在 CI 临时目录，
                # 不落这几项，「压字数到 300-500」这类建议永远无法复算。
                "content_stats": content_stats.summarize(art.get("content") or "")}
        # 标题闸门出口判不合格且换不掉时的留证：不落这一项，「这个月有几篇标题
        # 是明知结构违规还发出去的」就永远查不到（与 11-09 那篇同形）。
        if art.get("_title_gate_blocked"):
            _rec["title_gate_blocked"] = art["_title_gate_blocked"]
        if art.get("_recap_match_id") not in (None, ""):
            _rec["recap_match_id"] = str(art["_recap_match_id"])
        # 热点来源（2026-11-06）：hot_event_key 是跨批次去重的唯一依据。
        # 与战报/事件结果同理 —— 只留在文章对象上会随保存层挑字段而丢。
        if art.get("_hot_event_key"):
            _rec["hot_event_key"] = str(art["_hot_event_key"])
            _rec["hot_rank"] = art.get("_hot_rank")
            _rec["hot_source"] = art.get("_hot_source")
            _rec["hot_channel"] = art.get("_hot_channel")
        # 标题兜底留痕（P0-1）：elements=评分侧 / gate=结构侧 / save_side=出口侧。
        # 不落这项，复盘时看不出「有多少篇标题是被机器换过的」，也就无法判断
        # 闸门是不是变成了「批量改标题」的流水线。
        if art.get("_title_fallback"):
            _rec["title_fallback"] = str(art["_title_fallback"])
            if art.get("original_title"):
                _rec["original_title"] = str(art["original_title"])
        # 事件结果稿（揭晓型节点）：跨批/跨天去重的唯一依据。
        # 与战报同理——只在文章对象上留 `_event_result_key`，一旦保存层挑字段就丢，
        # 结果就是同一场颁奖被写两遍（10-25 预测稿漏标是同款事故）。
        if art.get("_event_result_key"):
            _rec["is_event_result"] = True
            _rec["event_result_key"] = str(art["_event_result_key"])
            _rec["event_winner"] = art.get("_event_winner", "")
            _rec["event_sources"] = art.get("_event_sources") or []
        # 互动引导兜底留痕（R11 建议5）：仅当命中模板兜底时才落盘，便于事后统计覆盖率
        if art.get("interaction_bait_source"):
            _rec["interaction_bait_source"] = art["interaction_bait_source"]
        saved.append(_rec)

    meta = {"total_articles": len(saved), "articles": saved, "topics": topics, "data_sources": {}}
    # 选题类型配比守卫（2026-11-16 改动点 3，**软闸门**）。
    # 只做一件事：把「本批让窗口配比超到哪」写进 metadata 留证，**不改变发布决定**。
    # 配比是流量优化项，平台不因此扣分；11-11 晚间就是拿一个 CTR 指标卡发布，
    # 结果整批 0 篇。超配时可换题就换（选题侧），换不了照发并留证。
    try:
        import mix_guard
        _mix = mix_guard.check([a for a in saved if not a.get("is_prediction")], date_str)
        meta["mix_guard"] = {"window": _mix.get("window"), "n": _mix.get("n"),
                             "batch_n": _mix.get("batch_n"), "ok": _mix.get("ok"),
                             "table": _mix.get("table")}
        if _mix.get("overshoot"):
            meta["mix_overshoot"] = _mix["overshoot"]
            print("   📐 配比超配留证：" + "、".join(
                f"{o['type']} {o['actual']:.1f}%（目标 {o['target']:.0f}%）"
                for o in _mix["overshoot"]))
        elif _mix.get("ok") is None:
            print(f"   ℹ️ 配比未判定（{_mix.get('reason', '')}），不阻断发布")
    except Exception as _e:      # 守卫炸了不影响发布，但必须看得见
        _unjudged(_e, "选题类型配比守卫")
    # 配图下限的生效日（2026-11-05）：验收脚本据此区分「老批次不达标」与「新批次退化」。
    # 不写这一项，`verify_article_images` 就只能对全部历史产物判 FAIL——那等于把
    # 「改动之前就是这样」当成「改动之后坏了」，没人会看第二次。
    meta["image_floor"] = {"since": IMAGE_FLOOR_SINCE, "min_per_article": MIN_ARTICLE_IMAGES}
    # 本批未达配图下限的篇数：这是**硬条件**，验收脚本直接看这个数。
    # 只在生效日之后统计，否则历史批次会把验收永远钉在红灯上。
    _below = [r.get("title", "")[:24] for r in saved
              if len(r.get("images") or []) < MIN_ARTICLE_IMAGES]
    meta["image_floor"]["articles_below"] = len(_below)
    if _below:
        meta["image_floor"]["below_titles"] = _below
        print(f"   ❌ 本批 {len(_below)} 篇配图不足 {MIN_ARTICLE_IMAGES} 张：{_below}")
    # 出口合规拦截记录（P0-1，2026-11-06）：丢了几篇、为什么丢，必须落盘。
    # 只在 print 里说一句「已拦截」，等于事后无法回答「这篇为什么没发」。
    if compliance_dropped:
        meta["compliance_dropped"] = compliance_dropped
        print(f"   ⛔ 合规拦截 {len(compliance_dropped)} 篇（其余照常发布，不停整批）："
              f"{[d['title'][:18] for d in compliance_dropped]}")
    # 「全丢」必须显式报出来：它和「本来就没选题」在结果上都是 0 篇，
    # 但处置完全相反（一个要补发/查规则，一个是正常空批）。
    #
    # 2026-11-11：风险闸门整体移除后，保存层只剩一条「丢稿」通道——出口合规审核。
    # 所以这里只有两档：合规剔除（有明细）/ 未分类（有稿但一篇没进集合，属程序问题）。
    # 归因必须与真实来源一致：11-10/11-11 那次曾一律写「被合规审核拦下」，
    # 真实原因是风险闸门，照着文案去改合规判据永远改不到点。
    if articles and not saved:
        _n_all = len(articles)
        if len(compliance_dropped) >= _n_all:
            _why = "合规审核"
            _detail = f"本批 {_n_all} 篇全部被合规规则剔除，发布集合 0 篇"
            _action = "按 compliance_dropped 逐条复核规则是否过严；如需补发走补发 cron"
        else:
            _why = "出口闸门"
            _detail = (f"本批 {_n_all} 篇全部未进入发布集合"
                       f"（合规剔除 {len(compliance_dropped)} 篇，其余未落盘——属程序问题）")
            _action = "按 metadata 的 compliance_dropped 与生成侧日志逐条复核"
        print(f"   ❌ {_detail}（这是「全丢」，不是「正常空批」→ 需人工处理）")
        degrade.note(_why, _detail, action=_action)
        meta["zero_publish_reason"] = f"{_why}：{_detail}"
    # 计划 12.1：记录本批三层供给构成（供 scripts/verify_supply_mix.py 汇总验收）。
    # 预测稿不发布到头条，不进配比口径（与看板/配额验收同口径，R13 决策④）。
    _supply = supply_mix.summarize(
        [a for a in articles if not a.get("_is_prediction")])
    meta["supply_layers"] = _supply
    if _supply["unclassified"]:
        print(f"   ⚠️ 三层供给存在未分层成稿 {_supply['unclassified']} 篇"
              f"（上游缺来源标志，验收将判失败）")
    _degrade_events = degrade.drain()
    if _degrade_events:
        meta["degrade_events"] = _degrade_events
        print(f"   🧯 本次降级事件 {len(_degrade_events)} 条（详见 metadata.degrade_events）")
    if extra:
        meta.update(extra)
    file_writer.save_index(date_str, saved)
    file_writer.save_metadata(date_str, meta)

    output_path = OUTPUT_DIR / date_str
    print(f"   保存至: {output_path}")
    return {"success": True, "date": date_str, "total_articles": len(saved),
            "articles": saved, "output_dir": str(output_path)}


# ============================================================
# Major Event Detection & Emergency Article Trigger
# ============================================================

def detect_major_events(match_data, gzh_articles=None):
    """Detect significant football events that warrant immediate coverage.

    Scans match data for comebacks, red cards, high-scoring games, upsets,
    and checks GZH trends for breaking news with viral potential.

    Returns list of events sorted by urgency (highest first).
    """
    events = []

    # 1. Scan match data for significant events
    for league, fixtures in match_data.get("fixtures_by_league", {}).items():
        for m in fixtures:
            home = m.get("home_team", "")
            away = m.get("away_team", "")
            hg = m.get("home_score")
            ag = m.get("away_score")
            status = m.get("status", "")

            # Skip unfinished matches — don't treat in-progress data as final results
            if status not in ("FT", "AET", "PEN"):
                continue

            if hg is None or ag is None:
                continue

            total_goals = hg + ag

            # High-scoring thriller (5+ goals)
            if total_goals >= 5:
                events.append({
                    "type": "进球大战",
                    "title_hint": f"{home} {hg}-{ag} {away}，{total_goals}球对攻大战",
                    "urgency": min(90, 60 + total_goals * 5),
                    "league": league,
                    "detail": f"{league}: {home} {hg}-{ag} {away} (共{total_goals}球)",
                })

            # One-sided blowout (4+ goal difference)
            if abs(hg - ag) >= 4:
                winner = home if hg > ag else away
                events.append({
                    "type": "惨案",
                    "title_hint": f"{winner}血洗对手，{abs(hg-ag)}球大胜震惊{league}",
                    "urgency": min(85, 55 + abs(hg - ag) * 7),
                    "league": league,
                    "detail": f"{league}: {home} {hg}-{ag} {away} ({abs(hg-ag)}球差距)",
                })

            # Major upset: use standings to detect (low-ranked beating high-ranked)
            # Simplified: flag any match where both teams scored 3+
            if hg >= 3 and ag >= 3:
                events.append({
                    "type": "神仙打架",
                    "title_hint": f"{home}和{away}互捅刀子，{total_goals}球神仙打架",
                    "urgency": 75,
                    "league": league,
                    "detail": f"{league}: {home} {hg}-{ag} {away}",
                })

            # Clean sheet blowout by underdog (simplified heuristic)
            if (hg >= 3 and ag == 0) or (ag >= 3 and hg == 0):
                big_team = home if hg >= 3 else away
                shutout_team = away if hg >= 3 else home
                events.append({
                    "type": "碾压局",
                    "title_hint": f"{big_team}{'主场' if hg >= 3 else '客场'}碾压{shutout_team}",
                    "urgency": 65,
                    "league": league,
                    "detail": f"{league}: {home} {hg}-{ag} {away}",
                })

    # 2. Scan GZH trends for breaking news
    if gzh_articles:
        breaking_keywords = ["重磅", "官宣", "下课", "突发", "绝杀", "逆转", "冲突", "红牌",
                            "解雇", "签约", "宣布", "确诊", "重伤", "退役", "告别"]
        for a in gzh_articles:
            title = a.get("title", "")
            summary = a.get("summary", "") or ""
            text = title + summary
            matched_kws = [kw for kw in breaking_keywords if kw in text]
            if matched_kws:
                reads = a.get("clicksCount", 0)
                # Viral potential: high reads + breaking keywords
                viral_score = min(95, 60 + len(matched_kws) * 5 + (reads // 10000) * 2)
                events.append({
                    "type": "突发新闻",
                    "title_hint": title[:60],
                    "urgency": min(95, viral_score),
                    "source": "GZH trending",
                    "detail": f"公众号爆款: {title[:60]} (阅读:{reads})",
                    "gzh_article": a,
                })

    # Deduplicate by title_hint
    seen = set()
    unique = []
    for e in sorted(events, key=lambda x: -x["urgency"]):
        hint = e.get("title_hint", "")[:40]
        if hint not in seen:
            seen.add(hint)
            unique.append(e)

    if unique:
        top = unique[:3]
        print(f"   ⚡ 检测到 {len(unique)} 个重大事件，前{len(top)}个:")
        for i, e in enumerate(top):
            print(f"   {i+1}. [{e['type']}][urg={e['urgency']}] {e['detail'][:60]}")

    return unique


def generate_emergency_article(event, match_data, index, temperature=0.8):
    """Generate a focused emergency article for a major event.

    计划合规：标题评分(60及格, 未过打回最多2次) + 一致性校验(卡外实体/比分即打回)
    + AI 生成标注（7.2）。第 3 次兜底发布并标注告警。
    """
    event_type = event.get("type", "突发新闻")
    title_hint = event.get("title_hint", "")
    detail = event.get("detail", "")
    print(f"\n[紧急] [{event_type}] 快速生成突发球评: {title_hint[:40]}...")

    fixtures = match_data.get("fixtures_by_league", {})
    context_str = json.dumps({
        "event_type": event_type,
        "event_detail": detail,
        "matches": fixtures,
        "urgency_level": event.get("urgency", 70),
    }, ensure_ascii=False)

    style = "突发新闻快评风格：开篇直接冲事件核心，节奏快，短句多，像第一条推送。300-400字即可，有冲击力，有明确态度。"

    base_prompt = f"""你是头条号足球博主"球评人老六"，10万粉丝。刚刚发生了一件大事，需要你立刻写一篇快评！

⚠️ 重大事件：{title_hint}
事件详情：{detail}
事件类型：{event_type}

背景数据：
{context_str[:2000]}

写作要求：
{style}

结构：开篇事件核心（一句话出态度）→ 快速分析为什么重要 → 收尾观点（抛给读者讨论）

硬性规范：
- 标题按三要素写（下方规则），**不要用「震惊/炸了」这类无信息形容词**撑标题
- 正文 300-500 字（快评，不要求长文，但要够犀利）
- 必须包含 ≥2 个 ## 二级标题
- 文末至少1张配图标记：![配图1](images/article-{index}-img-001.jpg)
- 态度要鲜明，不要骑墙

{_TITLE_ELEMENTS_RULE}

禁用词：震惊、吓尿、看傻了、众所周知、值得一提的是、从某种意义上说、不得不说

输出JSON:
{{"title": "标题(15-25字，有冲击力)", "backup_title": "备选标题", "content": "Markdown正文(300-500字，含≥2个##小标题，文末配图)", "summary": "50字摘要", "keywords": ["英文关键词"], "keywords_cn": ["中文关键词"], "golden_lines": ["金句1", "金句2"], "interaction_type": "判断式/预测式/共鸣式/反驳式/调侃式", "interaction_bait": "互动问题", "content_type": "紧急球评", "event_type": "{event_type}", "ai_perspective": "基于上述事实的一句独立判断（老六视角，≤40字，犀利有态度不骑墙）"}}
只输出JSON。"""

    # 事实卡：事件实际比分 + 事件涉及球队（用于一致性校验）
    # 口径与正文判定共用 _extract_scores：事件文本可能是「蓉城0比1英博」或全角写法，
    # 旧正则只认 ASCII「-」「:」，会把 allowed_scores 抽成空 → 事实卡失去比分约束。
    _det_scores = _extract_scores(detail or "")
    _fw_tier = rumor_wording.tier_of(event)   # 计划 4.1：事件若带分级则据此措辞（未知不判定）
    facts = {
        "allowed_scores": [f"{_det_scores[0][0]}-{_det_scores[0][1]}"] if _det_scores else [],
        "allowed_teams": [t for t in _KNOWN_TEAMS if t in (detail or "") or t in (title_hint or "")],
    }
    if _fw_tier:
        facts["可信度"] = _fw_tier
        base_prompt += (
            f"\n\n⚠️ 该事件分级为「{_fw_tier}」："
            + ("标题与正文都不得使用肯定语气，须写「传闻」「有消息称」「或将」「据悉」等模糊措辞；"
               "正文须明确标注消息来源。"
               if _fw_tier == rumor_wording.CONF_RUMOR else
               "标题与正文须写明来源（如「据某媒体报道」）。")
            + "\n"
        )

    last_hint = ""
    max_retries = 2
    for attempt in range(max_retries + 1):
        prompt = base_prompt
        if last_hint:
            prompt += f"\n⚠️ 上次未达标：{last_hint}\n这次必须修正。\n"
        messages = [
            {"role": "system", "content": f"你是头条号足球博主'球评人老六'，擅长突发事件快评。{style} 只输出JSON。"},
            {"role": "user", "content": prompt}
        ]
        try:
            article, _model_used = call_llm_json(messages, LLM_JSON_CANDIDATES,
                                                 temperature=temperature, max_tokens=4096)
        except ValueError as e:
            print(f"   ❌ 紧急球评：所有 LLM 候选均失败: {e}")
            return {}

        if not isinstance(article, dict) or not article.get("title"):
            if attempt < max_retries:
                last_hint = "模型未返回有效JSON/标题"
                continue
            print(f"   ❌ 紧急球评解析失败 (3次)")
            return {}

        content = article.get("content", "")
        if len(content) < 200:
            if attempt < max_retries:
                last_hint = f"正文仅{len(content)}字，需≥300字"
                continue

        # 计划合规·一致性校验（卡外实体/比分即打回）
        cons_ok, cons_issues = check_consistency_plan(article, facts, blocking=True)
        # 计划合规·标题评分（及格线 60；传闻级断言式标题直接 0 分，计划 4.1）
        # recent_titles 必须传：不传就等于这条路径不判疑问收尾限额（14 天 ≤2 篇），
        # 而紧急球评是会发布的——漏传就是限额在它身上完全失效。
        # fact_tier 必须显式传：传闻级断言式标题要靠它判 0 分（计划 4.1）
        sc, sc_pass, sc_reasons, sc_judged = _safe_title_score(
            {"content_type": "紧急球评"}, article.get("title", ""), "紧急球评",
            fact_tier=_fw_tier, recent_titles=recent_titles_for_gate(""),
            stage="紧急球评评分")
        article["_title_score"] = {"score": sc, "ok": sc_pass, "reasons": sc_reasons,
                                   "judged": sc_judged}
        article["_consistency"] = {"ok": cons_ok, "issues": list(cons_issues)}
        # v2：标题分只记分（丢弃只会让当天少一条突发）；「卡外比分/卡外实体」
        # 属矛盾类判据，仍阻断——那是「臆造」，不是「没按预期写法写」。
        if not cons_ok or (not sc_pass and gate_v2.blocking("title_score")):
            if not cons_ok:
                _note_consistency_reject(
                    f"[{(article.get('title') or title_hint or '紧急球评')[:40]}] "
                    + "; ".join(cons_issues))
            if attempt < max_retries:
                parts = []
                if cons_issues:
                    parts.append("一致性:" + "; ".join(cons_issues))
                if not sc_pass:
                    parts.append(f"标题{sc}分:" + "; ".join(sc_reasons))
                last_hint = "；".join(parts)
                print(f"   🔁 紧急球评合规未过(attempt {attempt+1}/{max_retries+1}): {last_hint}")
                continue
            print(f"   ⚠️ 紧急球评合规末次仍未过(标题{sc}分/一致性{'OK' if cons_ok else 'FAIL'})，兜底发布并标注告警")

        # 计划合规·AI 生成标注（7.2）
        append_ai_annotation(article, article.get("ai_perspective"))
        print(f"   紧急球评标题: {article.get('title','?')}, 正文: {len(article.get('content',''))}字")
        return article

    return {}


# ============================================================
# Main
# ============================================================

def _has_source_for_topic(topic, match_data):
    """快速预检：该话题是否能在源文章/转会/新闻中找到可改写素材。

    逻辑与 generate_article_with_retry 的匹配保持一致（fixture 匹配 或 新闻标题关键词匹配），
    用于生成前提前跳过注定失败的话题，避免浪费 LLM 调用（优化②：减少无谓失败与耗时）。
    """
    if _find_source_article(topic, match_data):
        return True
    # 退路：新闻/转会标题与话题关键词匹配（generate_article_with_retry 会懒加载正文）
    news = list(match_data.get("news_articles", [])) + list(match_data.get("transfer_news", []))
    if not news:
        return False
    topic_kw = set(k.lower() for k in (topic.get("keywords", []) or []) + (topic.get("keywords_cn", []) or []))
    topic_text = (topic.get("title", "") + " " + topic.get("angle", "")).lower()
    for art in news:
        art_title = art.get("title", "").lower()
        if not art_title:
            continue
        if topic_kw and any(kw in art_title for kw in topic_kw):
            return True
        if any(word in topic_text for word in art_title.split()):
            return True
    # 话题无关键词时，generate_article_with_retry 会按"匹配任意"处理，视为可尝试
    return len(topic_kw) == 0


def _ranker_llm_call(messages):
    """ranker L3 模型打分的调用适配器。

    复用全局 LLM 轮换与额度管理（call_llm_json）；温度压低以保证量表打分的稳定性。
    """
    return call_llm_json(messages, LLM_JSON_CANDIDATES,
                         temperature=0.3, max_tokens=1024, timeout=60)


def _topic_card(t, cid, date_str):
    """把选题适配为事实卡形式，供 ranker 择优（L1 预筛 / L3 五维打分）使用。"""
    kw = t.get("keywords_cn") or t.get("keywords") or []
    return {
        "id": cid,
        "主体": (kw[0] if kw else ""),
        "动作": t.get("content_type", ""),
        "发生时间": date_str,
        "可用角度": [t.get("angle")] if t.get("angle") else [],
        "生命周期": "进行中",
    }


def _merge_media_into_news(news, media):
    """把媒体头条（懂球帝）并进新闻池，按标题去重。

    两处都要它：
      1. 热点候选配对支撑报道时，媒体稿本身就可以是支撑（有正文、有 URL）；
      2. 主稿预检 ``_find_source_article`` 只在 ``news_articles`` 里找源文章，
         不并进来就会出现「候选出来了、正文也在手边、却被判无源文章」。
    正文保持空串（懒加载口径不变），由 ``_attach_hot_source_text`` 按需补。
    """
    out = list(news or [])
    seen = {str((n or {}).get("title") or "") for n in out if isinstance(n, dict)}
    for m in media or []:
        title = str((m or {}).get("word") or "").strip()
        if not title or title in seen:
            continue
        seen.add(title)
        out.append({"title": title, "url": str((m or {}).get("url") or ""),
                    "source": str((m or {}).get("source") or "media"),
                    "article_text": "",
                    "_from_hot_media": True})
    return out


def _select_main_draft(topics, articles, main_slots):
    """主稿该写哪几条：跳过「已由确定性供给/战报填掉的类型」。

    结构是「一型一篇」（`batch_mix` 定的 main + data）。确定性供给先占位之后，
    如果主稿还按 `topics[:n]` 取，就会出现两种错：

      - 确定性稿填的是 data 槽，主稿又把同型的候选写一遍 → 两篇同型，缺热点；
      - 或者反过来，data 槽被确定性稿顶掉后直接消失（11-06 漏斗 `slot 1 → generated 1`）。

    返回 (候选池, 主稿篇数) 而不是直接切片 —— 篇数由池子和槽位**同时**决定，
    调用方拿到的数字必须和真正会写出去的篇数一致（否则漏斗记 2、实际写 1）。
    """
    provided = {content_mix.normalize((a or {}).get("content_type"))
                for _i, a in (articles or [])}
    pool = [t for t in (topics or [])
            if content_mix.normalize((t or {}).get("content_type")) not in provided]
    return pool, min(len(pool), max(0, int(main_slots)))


def _hot_topic_cards(date_str, match_data, covered, limit=1, pool=None):
    """取「今日热点」候选并转成选题卡（零级·热点）。

    ## 为什么不在 select_topics 的 prompt 里加一句「优先选热点」

    2026-11-06 之前，选题完全靠 LLM 从「赛程 + 15 条新闻」里挑。热搜里
    「C罗退出国家队」排第 21，但 LLM 看到的是「有比分、有开球时间」的赛程，
    自然不会去写一条只有短语的热搜。**靠提示词约束概率，不如把候选直接摆上去。**

    所以这里做的是「供给侧新增一条通道」：热搜（或同题报道聚合）产出候选，
    排在最前，占掉本批一个槽位。``limit=1`` 是刻意的 —— 一批两篇里最多给
    热点一篇，否则整批变成热榜搬运。

    ## 返回 None 的三种情形都要留痕

    抓不到榜 / 榜上无足球 / 有足球但都没报道支撑 —— 三种都不是「今天没热点」，
    而是「这条通道这次没出东西」，台账里分得清，看板才判得出是坏了还是空着。
    """
    try:
        import hot_topics
    except Exception as e:
        print(f"   ⚠️ 热点通道不可用（import 失败，不影响发布）: {e}")
        return []

    news = list(match_data.get("news_articles") or [])
    covered_keys = set((covered or {}).get("hot_event_keys") or set())

    # 多源抓取（2026-11-06）：榜单（百度/微博/贴吧）+ 媒体头条（懂球帝）。
    # 抓取与时效闸门都在 hot_sources 里，这里只消费结果 —— 加源改 PROVIDERS 一处。
    # `pool` 由调用方传入复用（同一批只抓一次）：素材池与热点通道看的是同一份数据，
    # 各抓一次会出现「LLM 看到的素材」与「热点通道据此配对」不是同一时刻的快照。
    if pool is None:
        try:
            import hot_sources
            pool = hot_sources.collect()
        except Exception as e:
            pool = {"board": [], "media": [],
                    "diag": {"errors": [f"hot_sources.collect: {e}"]}}
    board = pool.get("board") or []
    media = pool.get("media") or []
    diag = dict(pool.get("diag") or {})

    # 媒体头条并入新闻池：热点候选要靠它配对支撑报道，主稿预检也靠它找源文章。
    # 不并进去的话，懂球帝本来能当事实底本，却会因为「不在 news_articles 里」
    # 被判「未找到匹配的源文章」而整篇跳过。
    news = _merge_media_into_news(news, media)
    # 必须写回 match_data：_attach_hot_source_text 是按 match_data["news_articles"]
    # 原地补正文的，不写回就变成「并进了一个临时列表」，媒体稿照样找不到源文章。
    match_data["news_articles"] = news

    hits = hot_topics.football_hits(board) if board else []

    cands, channel = hot_topics.pick_candidates(
        board, media, news, covered_keys=covered_keys, limit=limit)

    try:
        hot_topics.write_ledger(date_str, board=board, hits=hits,
                                candidates=cands, diag=diag)
    except Exception as e:
        print(f"   ⚠️ 热点台账写入失败（不影响发布）: {e}")

    if not cands:
        why = ("全部源抓取失败" if not board and not media
               else ("榜上无足球热点" if not hits and board
                     else "热点都缺报道支撑/今日已写"))
        _src_state = "、".join(
            f"{k}:{v.get('status')}" for k, v in
            (diag.get("providers") or {}).items() if isinstance(v, dict))
        print(f"   ℹ️ 热点通道本批无候选：{why}"
              f"（榜 {len(board)} 条 / 媒体 {len(media)} 条 / 足球 {len(hits)} 条）")
        if _src_state:
            print(f"      源状态：{_src_state}")
        if diag.get("stale_dropped"):
            print(f"      ⏳ 时效闸门剔除 {diag['stale_dropped']} 条媒体稿"
                  f"（示例：{(diag.get('stale_samples') or [{}])[0].get('title', '')[:24]}）")
        return []

    cards = []
    for c in cands:
        word = str(c.get("word") or "").strip()
        # 热搜词常带尾巴（「C罗退出国家队 甲亢哥痛哭流涕弹钢琴」），
        # 取第一段当选题名，剩下的当角度素材 —— 尾巴多半是围观反应，不是事本身。
        head = re.split(r"[\s,，、|｜]+", word)[0] if word else ""
        if len(head) < 4:
            head = word
        cards.append({
            "title": head,
            "angle": f"热点事件「{head}」，从球迷情绪与争议点切入",
            "keywords": [],
            "keywords_cn": [head] + [e for e in (c.get("entities") or []) if e not in head],
            "content_type": "热点球评",
            "score": 100,
            "controversy_level": "high",
            "why_pick": (f"榜单第 {c.get('rank')} 位（{c.get('source')}）"
                         if c.get("channel") == "board"
                         else f"媒体头条（{c.get('source')}）"),
            # 供给层级用既有的「二级·突发」而不是自造「零级」：supply_mix 只有
            # 三层口径，自造一层会被判 unclassified、把配比验收打成失败。
            # 「是不是热点通道来的」由 _hot_channel 表达，两件事别混在一个字段里。
            "_supply_layer": "二级·突发",
            "_hot_event_key": c.get("event_key") or "",
            "_hot_rank": c.get("rank"),
            "_hot_source": c.get("source"),
            "_hot_channel": channel,
            "_hot_providers": list(c.get("providers") or []),
            "_hot_support": [str(s.get("title") or "") for s in (c.get("support") or [])],
            # 完整支撑报道（含 url）：_attach_hot_source_text 要靠它按需抓正文。
            # 只留标题的话抓不了正文，热点稿会在源文章预检里被跳过。
            "_hot_support_raw": [s for s in (c.get("support") or []) if isinstance(s, dict)],
        })
        print(f"   🔥 热点候选：{head}（{c.get('source')} 第 {c.get('rank')} 位，"
              f"来源 {len(c.get('providers') or [])} 个，"
              f"支撑报道 {len(c.get('support') or [])} 篇，通道 {channel}）")
    return cards


def _attach_hot_source_text(match_data, cards):
    """给热点候选的支撑报道补正文（原地写回 ``match_data["news_articles"]``）。

    ## 为什么必须补

    ``news_articles`` 是**懒加载**的：``scrape_football_news`` 只返回标题/URL，
    ``article_text`` 是空串。而 ``_find_source_article`` 对新闻条目的要求是
    ``len(article_text) >= 100``。

    于是不补正文时，热点稿会在 ``_has_source_for_topic`` 预检里被判
    「未找到匹配的源文章」直接跳过 —— **不仅少一篇，还白占一个槽位**
    （batch_mix 已经按 2 篇分配好了）。这比不加热点更糟，所以必须在这里补齐。

    只抓第一篇支撑报道：抓多篇既慢又没必要，热点稿只需要一个事实底本。

    返回**补成功的 card 列表**（不是计数）：抓不到正文的热点不能塞进 topics ——
    那会让它占掉一个槽位再被预检跳过，结果比不加热点还少一篇。
    """
    news = match_data.get("news_articles")
    if not isinstance(news, list):
        return []
    ready = []
    for card in cards:
        support = card.get("_hot_support_raw") or []
        for s in support:
            url = str(s.get("url") or "")
            title = str(s.get("title") or "")
            if not url or not title:
                continue
            # 已经在 news_articles 里（LLM 选题时就见过）→ 直接补正文，不重复插入
            target = next((n for n in news
                           if isinstance(n, dict) and n.get("title") == title), None)
            try:
                # 按域名派发解析器：直播吧与懂球帝是两套 DOM，调用方不该关心
                import hot_sources
                text = hot_sources.article_text_of(url)
            except Exception as e:
                print(f"   ⚠️ 热点报道正文抓取失败（该热点本批不用）: {e}")
                text = None
            if not text:
                continue
            if target is None:
                target = {"title": title, "url": url,
                          "source": str(s.get("source") or "media")}
                news.append(target)
            target["article_text"] = text
            target["_hot_support"] = True
            ready.append(card)
            print(f"   📄 热点报道正文已补：{title[:32]}（{len(text)} 字，{target.get('source')}）")
            break                    # 一条正文够用来改写，别多抓
        else:
            print(f"   ℹ️ 热点「{str(card.get('title') or '')[:20]}」抓不到正文，"
                  f"本批不用（不占槽位，不编）")
    return ready


def _rank_topics(topics, match_data, date_str, *, use_llm=True):
    """计划 11.2 择优 L1→L2→L3→L4：信号增强 + 模型五维打分重排（非阻断）。

    纪律：
      - 仅重排、不删题——L1 剔除或未进入排名的候选按原序追加到末尾，发布集合不变；
      - 模型不可用 / 无信号 / 单日 token 超限 → 由 ranker 自动降级为规则排序（计划九）；
      - 全部异常都不影响发布（调用方 try/except 包裹）。
    """
    import ranker
    import source_watch

    # 计划 13.4 信源前移：原始信源只作信号（谁在谈），不进正文
    _signals = source_watch.signals_from_match_data(match_data)
    # 计划 11.2 L2：并入社媒/搜索等可得信号（缺失时保持缺省，绝不假装有信号）
    try:
        import signal_sources
        _signals = signal_sources.merge_with_forwarded(_signals, signal_sources.load_external())
    except Exception:
        pass

    cands = []
    for i, t in enumerate(topics):
        cid = f"topic-{i}"
        t["_rank_id"] = cid
        cands.append({
            "id": cid,
            "card": _topic_card(t, cid, date_str),
            "板块": t.get("column_name") or t.get("content_type", ""),
            "keywords_cn": t.get("keywords_cn"),
            "title": t.get("title"),
            "_topic": t,
        })

    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    res = ranker.rank_candidates(
        cands, ctx={"now": now, "max_age_hours": 72}, signals=_signals,
        call_llm=_ranker_llm_call if use_llm else None,
        now=now, target_max=max(len(cands), ranker.DEFAULT_TARGET_MAX))

    order = {r["id"]: i for i, r in enumerate(res["ranking"])}
    topics.sort(key=lambda t: order.get(t.get("_rank_id"), 10_000))
    print(f"   🎯 择优（{res['mode']} 模式）：{len(res['ranking'])} 条进入排名；"
          f"{'；'.join(res['notes'][:2])}")
    return res


def _generate_articles_from_topics(topics, count, match_data, images_map, stats,
                                    articles_out, date_str=None, max_workers=3,
                                    index_offset=0):
    """Pipeline A：对每个话题从直播吧/懂球帝源文章改写为老六风格（并行生成以缩短耗时）。

    配图优先级：① 源文章战报图片 → ② Unsplash/Wikipedia 搜索。
    生成前先做源文章存在性预检，跳过注定失败的话题（优化②）；
    各话题并行改写，wall-clock 时间随并发数下降（优化③）。

    index_offset：本批文章在最终 articles 列表中的起始位置。P0 修法 A 后
    确定性供给先于主稿生成并占用配额，主稿必须从 offset 之后编号，
    否则 images_map / articles 元组索引会与确定性文章相撞（配图错位）。
    """
    selected = topics[:count]
    if not selected:
        return
    # 开批清空闸门 v2 的批内矛盾配额（同进程连跑多批时不能互相累计）
    try:
        gate_v2.reset_batch()
    except Exception:
        pass

    def _gen_one(i, topic):
        ct = topic.get("content_type", "N/A")
        print(f"\n--- 第{index_offset + i + 1}/{index_offset + count}篇 [{ct}] ---")

        # 计划第十章：本批已熔断（一致性打回超阈值）→ 不再继续生成（宁停勿错）
        if _breaker_active():
            print(f"   ⛔ 合规熔断中，本篇不再生成（待人工定位原因）")
            return i, None, "合规熔断中，本篇不再生成（计划第十章·宁停勿错）", []

        # 优化②：源文章存在性预检，提前跳过注定失败的话题
        if not _has_source_for_topic(topic, match_data):
            return i, None, f"未找到与话题「{topic.get('title','')[:20]}」匹配的源文章（预检跳过）", []

        # 优先用源文章的配图（比赛相关，不重复）
        source_imgs = []
        source = None
        if match_data and match_data.get("data_source") in ("zhibo8", "dongqiudi"):
            source = _find_source_article(topic, match_data)
            source_imgs = source_images.images_of(source or {})
            if source_imgs:
                print(f"   📷 使用源文章配图: {len(source_imgs)} 张")

        # 配图统一走 _img_topic：源文图取不到时，它还会按队名二元组去本批采集结果里
        # 找「这场比赛」的战报正文图（2026-11-04 起），再取不到才落到图库。
        img_topic = _img_topic(topic, source if source_imgs else {}, match_data=match_data)
        imgs = source_imgs or search_images(img_topic, count=5)

        art, error = generate_article_with_retry(topic, match_data, index_offset + i + 1,
                                                  max_retries=2, date_str=date_str)
        return i, (art if not error else None), error, imgs

    results = {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(selected))) as ex:
        futures = [ex.submit(_gen_one, i, topic) for i, topic in enumerate(selected)]
        for fut in as_completed(futures):
            i, art, error, imgs = fut.result()
            results[i] = (art, error, imgs)

    # 按原顺序汇总，保证文章/配图索引一致（main 末尾会按 index 排序，这里顺序不影响最终输出）
    for i in sorted(results.keys()):
        art, error, imgs = results[i]
        images_map[index_offset + i] = imgs
        ct = selected[i].get("content_type", "N/A")
        stats["generated"] += 1
        if error:
            print(f"   ❌ 第{index_offset + i + 1}篇失败: {error}")
            stats["failed"] += 1
            stats["issues"].append(f"第{index_offset + i + 1}篇({ct}): {error}")
            # 原始 error 串单独留一份：`issues` 里加了「第N篇(类型): 」前缀，
            # 拿去做原因归类会被前缀带偏。漏斗 detail 用这份（2026-11-09）。
            stats.setdefault("failure_errors", []).append(error)
        else:
            stats["valid"] += 1
            # 热点来源留痕（2026-11-06）：把 topic 上的热点标记带到文章对象，
            # 保存层才落得了 `hot_event_key` —— 它是「同一件热搜当天只写一次」
            # 的唯一依据。只在文章对象上留 `_` 标记就会丢（10-25 预测稿同款事故）。
            for _k in ("_hot_event_key", "_hot_rank", "_hot_source", "_hot_channel",
                       "publish_by"):
                _v = selected[i].get(_k)
                if _v not in (None, "", []):
                    art[_k] = _v
            if selected[i].get("_supply_layer"):
                art["_supply_layer"] = selected[i]["_supply_layer"]
            # P0-3: 信息增量非阻断告警
            warn_if_low_info_increment(art)
            articles_out.append((index_offset + i, art))


# ============================================================
# Info-increment check (P0-3: 信息增量 · 非阻断告警)
# ============================================================
import re as _re

_INFO_NUM_RE = _re.compile(r"(\d{1,3}(?:\.\d+)?\s*(?:%|％|万|亿|岁|分|球|场|次|连|名|位|米|kg|KG|磅|′|’|\'|’))")
_INFO_DATE_RE = _re.compile(r"(\d{4}年|\d{1,2}月\d{1,2}日|第\d+[届次轮])")
_INFO_PROPER_RE = _re.compile(r"([一-鿿]{2,5}(?:杯|联赛|纪录|冠军|赛季|转会|德比|德比战|战|大战))")


def count_info_points(content):
    """粗略统计正文中的「信息点」数量（非阻断，仅用于告警）。

    信息点 = 具体数值/单位 + 时间锚点 + 专有赛事/纪录名词。
    低于阈值说明文章可能只是复述核心事实、缺乏增量，有被限流风险。
    """
    if not content:
        return 0
    # 去重计数：同一数字/名词只算一次
    nums = set(_INFO_NUM_RE.findall(content))
    dates = set(_INFO_DATE_RE.findall(content))
    props = set(_INFO_PROPER_RE.findall(content))
    # 球员/球队专有名词（来自别名词典）也算信息点
    teams = set()
    try:
        from data_collector import extract_match_teams
        teams = set(extract_match_teams(content))
    except Exception:
        teams = set()
    return len(nums) + len(dates) + len(props) + len(teams)


def warn_if_low_info_increment(article):
    """对单篇文章做信息增量告警（非阻断）。"""
    content = (article or {}).get("content", "")
    pts = count_info_points(content)
    title = (article or {}).get("title", "?")[:30]
    if pts < 4:
        print(f"   ⚠️ 信息增量偏低: 「{title}」仅检出 {pts} 个信息点"
              f"（数值/时间/专有名词偏少，限流风险↑，建议补充数据或背景）")
    else:
        print(f"   ✅ 信息增量 OK: 「{title}」检出 {pts} 个信息点")
    return pts


# ============================================================
# P1-4 / P1-6 非阻断监控：标题钩子分布 / 内容类型再平衡
# ============================================================
_TITLE_Q_RE = re.compile(r"[?？]|(吗|呢|凭什么|凭啥|为啥|为什么|怎么|究竟|到底)[\s，。！!]")
# 注意：本文件唯一的 _TITLE_CONFLICT_KW 定义在「计划合规层」(score_title_plan 使用的 29 词版)，
# 此处为早期 P1-4 监控遗留的 25 词副本，运行期已被下方同名下定义遮蔽，删除为行为无副作用。
_TITLE_NUM_RE = re.compile(r"\d+")


def _classify_title_hook(title):
    """把标题归类为 (是否疑问钩子, 是否冲突钩子, 是否数据钩子)。三类可重叠。"""
    t = title or ""
    is_q = bool(_TITLE_Q_RE.search(t))
    has_conflict = any(k in t for k in _TITLE_CONFLICT_KW)
    has_num = bool(_TITLE_NUM_RE.search(t))
    return is_q, has_conflict, has_num


def warn_title_hook_distribution(topics):
    """非阻断：检查选题标题的钩子分布。

    ▼ 2026-11-01 头部对标后改为「锚点优先」：
    原目标「疑问 ≥60%」正是把 85.5% 标题做成「他到底图个啥」的直接推手——头部 4 个
    足球号的疑问句只占 0%~20.2%，靠的是过程锚点（让我方中位阅读停在 8 的那一维）。
    现在：锚点 ≥40% 为好，疑问收尾超过 30% 反而告警（与 title_gate 的硬限额同向）。
    """
    if not topics:
        return
    n = len(topics)
    q = c = num = anchor = 0
    for t in topics:
        is_q, has_conflict, has_num = _classify_title_hook(t.get("title", ""))
        if is_q:
            q += 1
        if has_conflict:
            c += 1
        if has_num:
            num += 1
        if title_gate.has_anchor(t.get("title", "")):
            anchor += 1
    qp, cp, np_ = q / n, c / n, num / n
    ap = anchor / n
    print(f"   📊 标题钩子分布: 锚点 {anchor}/{n} ({ap:.0%}) | 疑问 {q}/{n} ({qp:.0%}) "
          f"| 冲突 {c}/{n} ({cp:.0%}) | 数据 {num}/{n} ({np_:.0%})")
    if ap < 0.4:
        print(f"   ⚠️ 过程锚点偏低（{ap:.0%} < 40%）——标题缺「过程反常」，"
              f"建议写第几分钟/连进几球/谁被换下（头部覆盖 7.2%~35.7%，我方长期 2.6%）")
    if cp < 0.3:
        print(f"   ⚠️ 冲突钩子偏低（{cp:.0%} < 30%）——缺乏戏剧张力，建议增加反差/爆冷/绝杀类标题")
    if qp > 0.3:
        print(f"   ⚠️ 疑问句式过多（{qp:.0%} > 30%）——头部只占 0%~20.2%，"
              f"疑问收尾 14 天硬限额 2 篇，超限会被打回")
    if ap >= 0.4 and cp >= 0.3 and qp <= 0.3:
        print(f"   ✅ 标题钩子分布达标")


def warn_type_balance(topics, season_label=""):
    """非阻断：检查内容类型分布（P1-6 破同质化）。"""
    if not topics:
        return
    cnt = {}
    for t in topics:
        ct = t.get("content_type", "未知")
        cnt[ct] = cnt.get(ct, 0) + 1
    n = len(topics)
    print(f"   📊 内容类型分布: " + ", ".join(f"{k} {v}/{n}" for k, v in sorted(cnt.items(), key=lambda x: -x[1])))
    ball = cnt.get("热点球评", 0)
    tf = cnt.get("转会资讯", 0) + cnt.get("八卦趣事", 0)
    if season_label == "新赛季进行期":
        if n >= 3 and ball / n < 0.4:
            print(f"   ⚠️ 热点球评占比偏低（{ball / n:.0%} < 40%）——新赛季进行期应保球评下限")
        if tf / n > 0.5:
            print(f"   ⚠️ 转会+八卦占比偏高（{tf / n:.0%} > 50%）——应设上限，避免场外霸屏")
    if n >= 3 and len(cnt) < 2:
        print(f"   ⚠️ 品类单一（仅 {len(cnt)} 类）——建议覆盖 ≥2 个品类破同质化")


# 维度4（情绪共鸣升级）：选题须标注共鸣角度，以下为"无共鸣"判定值
_RESONANCE_NONE = ("无", "无（确实难共鸣时）", "无（确实难共鸣）", "")


def _build_resonance_hint(topic):
    """根据选题锁定的共鸣角度，生成改写环节的自然融入提示（维度4 闭环）。

    返回追加到改写 prompt 的文本；若无可共鸣角度则返回空串。
    """
    ra = (topic or {}).get("resonance_angle", "")
    if ra and ra not in _RESONANCE_NONE:
        return (
            f"\n\n## 本篇共鸣角度提示（来自选题）\n"
            f"本篇选题已锁定共鸣角度：{ra}。改写时自然融入，用老球迷聊球的口吻带出具体画面或回忆，"
            f"不强行煽情、不脱离事实（详见品牌手册「共鸣剧本」的切入与 framing 示例）。"
        )
    return ""


def warn_resonance_coverage(topics):
    """非阻断：检查选题共鸣角度覆盖率（维度4 情绪共鸣升级，目标 ≥60% 带真实共鸣角度）。"""
    if not topics:
        return
    n = len(topics)
    hit = 0
    for t in topics:
        ra = (t or {}).get("resonance_angle", "")
        if ra and ra not in _RESONANCE_NONE:
            hit += 1
    cov = hit / n
    print(f"   📊 共鸣角度覆盖: {hit}/{n} ({cov:.0%}) 带真实共鸣角度")
    if cov < 0.6:
        print(f"   ⚠️ 共鸣角度覆盖偏低（{cov:.0%} < 60%）——建议选题优先挑能用『国足情结/老球迷身份/世界杯经典/名宿沉浮』切入的事件")
    else:
        print(f"   ✅ 共鸣角度覆盖达标")


# 维度2（连载栏目引擎）：选题可标注 series_id，以下为"无系列"判定
_SERIES_NONE = ("无", "无(不适配系列时)", "无（不适配系列时）", "")


def _build_series_hint(topic):
    """根据选题锁定的 series_id，生成改写环节的追更引导提示（维度2 闭环）。

    返回追加到改写 prompt 的文本；若 series_id 为空或不在品牌手册系列库中则返回空串。
    不臆造『第N期』具体数字，避免与已发内容事实冲突。
    """
    sid = (topic or {}).get("series_id", "")
    if not sid or sid in _SERIES_NONE:
        return ""
    by_id, _ = get_brand_series()
    s = by_id.get(sid)
    if not s:
        return ""
    name = s.get("name", sid)
    theme = s.get("theme", "")
    return (
        f"\n\n## 本篇系列归属提示（来自选题）\n"
        f"本篇归属系列：《{name}》（主题：{theme}）。改写时可在文末自然交代"
        f"『这个系列会接着往下写』（**不要索取关注/追更/订阅**）；若确系承接前文，可加『上集我们聊了…』，"
        f"但必须确保与已发内容事实一致，不编造未发生的『上一集』。"
    )


def warn_series_continuity(topics):
    """非阻断：检查系列连载分布（维度2 连载引擎）。

    同一批同系列不超过 max_per_batch（默认1），避免系列扎堆导致同质化；
    并汇报本批归属系列的篇数（系列并非每批都要开，0 篇属正常）。
    """
    if not topics:
        return
    n = len(topics)
    by_id, max_per = get_brand_series()
    counts = {}
    for t in topics:
        sid = (t or {}).get("series_id", "")
        if sid and sid not in _SERIES_NONE:
            counts[sid] = counts.get(sid, 0) + 1
    total = sum(counts.values())
    if counts:
        parts = ", ".join(f"{by_id.get(s, {}).get('name', s)}×{c}" for s, c in sorted(counts.items()))
        print(f"   📊 系列连载分布: {total}/{n} 篇归属系列（{parts}）")
    else:
        print(f"   📊 系列连载分布: 0/{n} 篇归属系列（本批无系列选题，正常）")
    for sid, c in counts.items():
        if c > max_per:
            print(f"   ⚠️ 系列『{by_id.get(sid, {}).get('name', sid)}』同批 {c} 篇 > 上限 {max_per}——同质化风险，建议同批只续 1 篇")


# ============================================================
# Article field fill (P2-7: 消除元数据空字段)
# ============================================================
# 按 content_type 给文章补齐默认栏目/风格/互动字段，保证发布器与算法
# 拿到完整的结构化信号（栏目=行为锚点，互动=涨粉钩子）。
_COLUMN_DEFAULTS_BY_TYPE = {
    "热点球评": ("hot-take", "老六辣评", "脱口秀吐槽体",
                "像足球吐槽大会单人版：开篇直接开火，用事实当子弹，有情绪更要有依据；结尾让人想截图转发。"),
    "转会资讯": ("transfer-radar", "转会雷达", "内幕分析体",
                "像球队经理评估交易：消息来源→球员分析→球队需求→转会可能性→影响评估，不确定的就说不知道。"),
    "八卦趣事": ("fan-life", "球迷众生相", "人间观察体",
                "像在球场边观察人间百态，用细节和画面说话，少评论多展示，让读者有共鸣。"),
    "战术解析": ("tactics-board", "战术黑板", "教书体",
                "先抛一个反常识的战术发现，用生活类比解释，最后给一个能记住的结论。"),
    "排行榜": ("data-rank", "数据盘点", "排名体",
                "每个条目3-5句话，毒舌但不刻薄，用对比制造笑点，最后一句是让人截图转发的吐槽。"),
    "紧急球评": ("breaking", "突发直击", "快讯体",
                "第一时间犀利点评，直击最刺激的瞬间，观点锋利不留余地。"),
    # —— 计划 6.2 固定四板块（赛程确定性供给落位到此）——
    "战术榜单": ("tactics-board", "战术黑板", "教书体",
                "先抛一个反常识的战术发现，用生活类比解释，最后给一个能记住的结论。"),
    "人物故事": ("fan-life", "球迷众生相", "人间观察体",
                "像在球场边观察人间百态，用细节和画面说话，少评论多展示，让读者有共鸣。"),
    "中国足球": ("china-football", "中国足球", "本土视角体",
                "深耕本土赛事，做全国媒体覆盖不到的本土视角。"),
}


def fill_article_defaults(art):
    """为单篇文章补齐缺失的栏目/风格/互动字段（非阻断，原地修改 art）。

    主稿经 _assign_columns_to_topics + rewrite_article 透传后通常已齐全；
    预测/Hupu/应急稿原本没有栏目，这里按 content_type 给默认，
    确保 metadata 不再出现『栏目/风格/互动为空』，强化算法垂直锚点。
    """
    if not isinstance(art, dict):
        return art
    ct = art.get("content_type", "") or "八卦趣事"
    cid, cname, style, detail = _COLUMN_DEFAULTS_BY_TYPE.get(
        ct, _COLUMN_DEFAULTS_BY_TYPE["八卦趣事"])
    if not art.get("_column_id"):
        art["_column_id"] = cid
    if not art.get("_column_name"):
        art["_column_name"] = cname
    if not art.get("_writing_style"):
        art["_writing_style"] = style
    if not art.get("_style_detail"):
        art["_style_detail"] = detail
    if not art.get("_interaction_type"):
        art["_interaction_type"] = "共鸣式"
    return art


# ============================================================
# 计划合规层（评分器 / AI 标注 / 一致性校验）
# 来源：《足球自媒体自动化选题与内容生产完善计划》v1.0
#   - 5.1 评分器是「及格线」(60分)：低于打回重生成，高于放行，不做择优漏斗
#   - 3.3 / 462 标题公式：具体人名或球队 + 冲突/反差动作 + 字数 26-30
#     （「疑问收尾」于 2026-11-01 头部对标后改为限额：见 title_gate 与计划 P0-1）
#   - 7.2 发布前强制加入 AI 生成标注
#   - 7.3 一致性校验：成稿专有名词/数字比对事实卡，卡外实体即打回
# 覆盖：主稿 Pipeline A（改写）、突发层（紧急球评）、预测层（赛前预测）
# ============================================================

# 标题字数合理区间（按内容类型；计划 3.3 公式化标题 26-30，快评/预测放宽）
_TITLE_LEN_BAND = {
    "紧急球评": (12, 28),
}
_TITLE_LEN_DEFAULT = (18, 30)

# 本进程内已生成的标题（含尚未落盘的）——疑问收尾限额必须在**批内**也累计，
# 否则同一批两篇都写成「他到底图个啥？」时，第二篇查磁盘看不到第一篇，限额形同虚设。
_SESSION_TITLES: list[str] = []


def note_generated_title(title: str) -> None:
    """记一条本进程已生成标题（供 title_gate 限额累计）。"""
    t = (title or "").strip()
    if t and t not in _SESSION_TITLES:
        _SESSION_TITLES.append(t)


def reset_session_titles() -> None:
    """清空进程内标题记录（单测与调试用）。"""
    _SESSION_TITLES.clear()


def recent_titles_for_gate(date_str: str = "") -> list[str]:
    """近 14 天已发标题 + 本进程已生成标题；读不到历史就只返回本进程的。

    读盘失败返回空列表（不猜、不补），闸门据此只按进程内累计判限额，不阻塞。

    读盘结果按 (产物目录, 日期) 缓存：保存阶段的标题优选每篇要问一次历史，
    86 篇就是 86 次 glob 14 个 metadata.json，实测把全量单测从 42 秒拖到 4 分钟。
    本进程新增的标题由 ``_SESSION_TITLES`` 补上，所以缓存不会漏当天的新稿。
    """
    key = f"{OUTPUT_DIR}|{date_str or time.strftime('%Y-%m-%d')}"
    if key in _HIST_CACHE:
        return list(_HIST_CACHE[key]) + list(_SESSION_TITLES)
    try:
        hist = title_gate.recent_titles(OUTPUT_DIR, date_str or None)
    except Exception:
        hist = []
    _HIST_CACHE[key] = list(hist)
    return list(hist) + list(_SESSION_TITLES)


# 标题历史缓存（见 recent_titles_for_gate 说明）；键含产物目录，测试 patch 即隔离
_HIST_CACHE: dict[str, list[str]] = {}


# 冲突/反差动作词（计划 3.3：冲突或反差动作）
_TITLE_CONFLICT_KW = ["却", "反而", "逆袭", "惨败", "绝杀", "爆冷", "反转", "下课", "翻盘",
                       "打脸", "暴跌", "血洗", "横扫", "复仇", "意外", "离谱", "掀翻",
                       "不过", "然而", "反超", "绝平", "苦涩", "尴尬", "崩盘", "硬仗",
                       "生死战", "点球", "红牌", "德比", "逆转", "翻车"]

# 三要素口径的统一 prompt 片段（P1-2：先把事实卡里的数字摊出来，再让模型组句）。
# 生成侧有 6 处 prompt 各自写标题要求，这里收敛成一份，避免「三处各写各的」旧病。
_TITLE_ELEMENTS_RULE = """标题（2026-11-04 三要素口径，命中不足会被闸门打回重写）：
- **先从「标题素材」里挑 1 个数字 + 1 个专名（有对照再加 1 个），再组句**；
  三项至少落地 2 项，且**必须含专名**。
- 数字只能用素材里给出的（比分/积分/排名/轮次/出场数/进球数），**不得自己造**；
- 对比写成「A 分对 B 分」「近 N 轮 X 胜」「从第 3 掉到第 9」「甩开一倍」，
  不要用「很惨/太强」这类形容词代替；
- 专名用球队/球员/教练/赛事，**不要用「豪门/劲旅/这支球队」代称**；
- **有过程就先写过程**：第几分钟进的、谁换下谁、门将扑了几次、半场比分怎么变的、
  补时谁救的——这是读者点开的真正理由。素材里没有过程事实就别硬凑，把事实写清即可；
- 不以疑问句（？/吗/呢）收尾，不用「XX前瞻」这类固定栏目前缀。"""


def _title_gate_row(art: dict, date_str: str = "") -> dict:
    """把标题闸门判定落进 metadata —— 让「这批稿子为什么过 / 没过」事后可查。

    2026-11-04 复盘暴露的洞：metadata 里落了三要素判据（数字/对比/专名），
    却没有闸门分数。于是 11-03/11-04 那 4 篇疑问收尾稿的 score 全空，
    复盘时只能按「今天的历史标题」重算 —— 输入跟当时不一致，
    同一标题能算出 74 分（过）和 0 分（不过）两个结论。

    2026-11-11 补：这里原来调 ``score_title_plan`` **不传 recent_titles**，于是
    「疑问收尾限额」根本没参与判定，metadata 里写 ``pass: true`` 而验收侧判它违规
    （11-09「多古补时救主还是遮羞？」64 分 pass，窗口内疑问收尾 32 篇）。
    同一份数据在两侧结论相反，比没有记录更坏。现在把 quota 一并落进来：
    看 ``quota.used / quota.limit`` 就知道这篇是「差额用光」还是「压根没判」。
    """
    t = (art.get("title") or "").strip()
    if not t:
        return {}
    row = {"question_ending": title_gate.is_question_ending(t),
           "fallback": art.get("_title_fallback") or ""}
    # 锚点分项（改动点 4 第 3 步）：只落「总覆盖率」看不出「哪一类锚点在掉」。
    # 判不了写 None 而不是 [] —— 「没有锚点」和「没判」是两件事。
    try:
        row["anchor_kinds"] = list(title_gate.anchor_kinds(t))
    except Exception:
        row["anchor_kinds"] = None
    # 锚点重拟留痕：True=机器换过一次带过程锚点的标题；False=试过/没试过（都不改正文）
    row["anchor_repick"] = bool(art.get("_anchor_repick"))
    try:
        recent = recent_titles_for_gate(date_str or "")
    except Exception:
        recent = []
    try:
        sc, ok, reasons = score_title_plan({}, t, art.get("content_type", ""),
                                           recent_titles=recent)
        row.update({"score": int(sc), "pass": bool(ok),
                    "reasons": [r[:60] for r in reasons[:2]]})
    except Exception:
        pass
    try:
        q = title_gate.check(t, recent).get("quota")
        if q:
            row["quota"] = q
    except Exception:
        pass
    return row


def _img_text(topic, *cands) -> str:
    """把一段配图 topic 拼成「用于队名二元组匹配」的文本。

    只收**结构化字段**（标题 / 关键词 / 主客队 / 赛事），不做整段正文——
    正文里「下轮对阵皇马」这种句子会让图配到别的比赛上去。
    """
    parts: list[str] = []
    t = topic if isinstance(topic, dict) else {}
    if t.get("title"):
        parts.append(str(t["title"]))
    for k in ("keywords_cn", "keywords", "teams"):
        v = t.get(k)
        if isinstance(v, (list, tuple)):
            parts.extend(str(x) for x in v if x)
        elif isinstance(v, str) and v:
            parts.append(v)
    for c in cands:
        if not isinstance(c, dict):
            continue
        for k in ("title", "title_hint", "label", "name", "event", "home_zh", "away_zh",
                  "home_team", "away_team", "competition", "league"):
            v = c.get(k)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
        for k in ("keywords_cn", "keywords", "teams"):
            v = c.get(k)
            if isinstance(v, (list, tuple)):
                parts.extend(str(x) for x in v if x)
    return " ".join(parts)


def _img_topic(topic, *cands, match_data=None):
    """构造配图 topic，并把「新闻源正文图」透传进去。

    media_scraper 抓直播吧战报时已经把正文 `<img>` 抽成 ``source_images``，但 2026-11-04
    之前只有 `_find_source_article` 那一条路径用过它，其余 6 处 `img_topic` 都是从 LLM
    产出里重建的、根本拿不到这个字段 —— 抓了等于没抓。

    两步走（**顺序不能反**）：
      ① 直接取——候选对象自己身上就有正文图（fixture / source 结构 / facts 嵌套）；
      ② 关联取——候选只是选题（事件节点 / 赛程稿 / 预测稿），身上没有图，但它说的
         就是本批抓过的某场比赛，于是按**队名二元组**去 `match_data` 里找回那场的图。
         两支队缺一不可，只命中一支就不配（配错图是事实错误，无图有 cover_card 兜底）。

    `search_images` 拿到 ``source_images`` 后会用 `news_source` 层（零网络、零 Key、
    图文天然一致）并排在所有图库之前，所以这里只管把字段带上。
    """
    out = dict(topic or {})
    for c in cands:
        imgs = source_images.images_of(c)
        if imgs:
            out["source_images"] = imgs
            break

    if not out.get("source_images") and isinstance(match_data, dict):
        idx = source_images.get_index(match_data)
        if idx:
            hit = source_images.lookup(idx, _img_text(topic, *cands), _team_forms)
            if hit:
                out["source_images"] = hit
    return out


def _title_block(topic, facts=None) -> str:
    """标题要求 + 本条的可用素材（数字/专名/对照），供各生成 prompt 直接插入。"""
    try:
        return _TITLE_ELEMENTS_RULE + "\n\n" + title_brief.brief_text(topic, facts)
    except Exception:
        return _TITLE_ELEMENTS_RULE

# 知名球队/国家队（一致性校验「卡外实体」候选识别，仅球队；误漏不误杀）
_KNOWN_TEAMS = {
    "曼城", "曼联", "利物浦", "切尔西", "阿森纳", "热刺", "纽卡", "埃弗顿", "西汉姆", "维拉",
    "皇马", "巴萨", "马竞", "塞维利亚", "瓦伦西亚", "毕尔巴鄂", "国米", "米兰", "尤文", "那不勒斯",
    "罗马", "拉齐奥", "拜仁", "多特", "勒沃库森", "莱比锡", "法兰克福", "巴黎", "马赛", "里昂",
    "葡萄牙", "西班牙", "英格兰", "法国", "德国", "巴西", "阿根廷", "荷兰", "意大利", "比利时",
    "克罗地亚", "日本", "韩国", "中超", "国足", "广州", "申花", "海港", "国安", "泰山", "蓉城",
    "浙江", "三镇", "亚泰", "玉昆",
}
# 知名球员（仅用于标题「具体人物」加分，不参与一致性实体拦截，避免误杀）
_KNOWN_PLAYERS = {"梅西", "C罗", "姆巴佩", "哈兰德", "内马尔", "贝林厄姆", "凯恩", "萨拉赫"}


def score_title_plan(topic, title, content_type, batch_mode=None, *, fact_tier=None,
                     recent_titles=None):
    """计划合规·标题评分器（及格线 60）。

    维度（计划 5.1/3.3/462）：字数、过程锚点、疑问钩子、具体对阵/球队/人物、冲突反差动作、
    板块对齐、自指惩罚、R11 标题正向规则（悬念词 +87% / 21-30 字最优 / 赛事名词垫底 /
    情绪词 -15%，见 title_positive.evaluate，只加分减分不阻塞）。返回
    (score:int 0-100, passed:bool, reasons:list[str])。
    reasons 用于在打回时回灌给 LLM 作为 retry_hint。

    传闻硬校验（计划 4.1：严重标题党扣 30 分 →「传闻类标题禁用肯定语气」）：
    ``fact_tier`` 未显式给出时从 ``topic`` 自动解析（可信度／fact_tier 字段）。
    命中传闻级断言式标题 → 直接 0 分并打回，不参与其余维度加分。

    赛果播报式硬校验（计划 3.3 标题公式 / 第十章内容质量，见 title_antipattern.py）：
    头条 869 条真实回测显示「以比分/赛果开场 + 无具体人物 + 无悬念钩子」是最典型的
    亏损形态（该组 0 爆款、最高阅读仅 67）。命中 → 直接 0 分并打回重写。

    纯赛事名词式硬校验（R11 内容诊断 2026-10-13 建议4，同 title_antipattern.check）：
    同一模块的规则二——「以世界杯/决赛/小组赛等赛事泛指名词开场 + 无具体人物/球队 + 无钩子」
    此前只在 title_positive 减 12 分（及格线 60 → 不扣也及格、采用率 0%），现升级为同级
    硬打回（真实回测命中组零百阅读）。两条规则任一命中即 0 分打回。

    ▼ 2026-11-01 头部对标后的口径调整（P0-1，见 docs/benchmark/2026-11-01-…md）
    原公式把「疑问收尾」当第一优先级（+20 分，且 prompt 里写死「必须以？收尾」），
    实测把我方 85.5% 的标题做成了「他到底图个啥」这类**没有过程的空问**，中位阅读 8；
    而头部 4 个账号疑问句只占 0%～20.2%，靠的是「让3追4」「第94分钟」这种**过程锚点**。
    故：
      - 新增「过程锚点」维度 +15（唯一口径 title_features，命中即给，**不设必要条件**）；
      - 疑问钩子从 +20 降为 +5，不再是最优解；
      - ``recent_titles`` 给出时启用**疑问收尾限额**（title_gate：14 天 ≤2 篇），
        超限即以疑问收尾 → 直接 0 分打回。
    """
    title = (title or "").strip()
    reasons = []
    if not title:
        return 0, False, ["标题为空"]

    # 计划 4.1：传闻类标题硬校验（先判，命中即 0 分打回）
    _tier = fact_tier if fact_tier is not None else rumor_wording.tier_of(topic)
    _rw = rumor_wording.check(_tier, title, "")
    if not _rw["ok"]:
        return 0, False, _rw["hard"] + [_rw["hint"]]

    # 计划 3.3/第十章：赛果播报式硬校验（同前，命中即 0 分打回）
    _ta = title_antipattern.check(title)
    _ta_penalty = 0
    if not _ta["ok"]:
        _ta_penalty = int(_ta.get("penalty_score") or 0)
        if _ta_penalty <= 0:
            return 0, False, list(_ta["reasons"]) + [_ta["hint"]]

    # P0-1 疑问收尾限额（title_gate，14 天 ≤2 篇）：给 history 才判，不给不判
    _tg = title_gate.check(title, recent_titles)
    if not _tg["ok"]:
        return 0, False, [_tg["reason"], _tg["hint"]]

    # P0-1 三要素硬闸门（2026-11-04 阅读量诊断）：数字 / 对比 / 专名，命中 <2 项或
    # 无专名 → 0 分打回。判据唯一口径在 title_elements（回测与阈值见该模块 docstring）。
    # 打回原因固定加「[三要素]」前缀：调用方据此区分「只因信息量不足」与硬违规
    # （传闻断言/赛果播报），后者不能走兜底保留。
    _tel = title_elements.check(title)
    if not _tel["ok"]:
        return 0, False, ["[三要素] " + _tel["hint"]] + \
            ["[三要素] " + d for d in _tel["detail"]]

    L = len(title)
    lo, hi = _TITLE_LEN_BAND.get(content_type, _TITLE_LEN_DEFAULT)
    if lo <= L <= hi:
        score = 25
    elif L < lo:
        score = max(0, 25 - (lo - L) * 3)
        reasons.append(f"标题偏短({L}字<{lo})")
    else:
        score = max(0, 25 - (L - hi) * 2)
        reasons.append(f"标题偏长({L}字>{hi})")

    # 过程锚点（P0-1 新增）：标题里有「过程反常」就给分——不设必要条件，
    # 因为头部 4.2 万阅读爆款就没有锚点（「11战仅2胜」是战绩不是过程）。
    _kinds = title_gate.anchor_kinds(title)
    if _kinds:
        score += 15
        reasons.append(f"过程锚点：{'、'.join(_kinds)}")
    else:
        reasons.append("无过程锚点(建议写第几分钟/连进几球/谁被换下)")

    # 疑问钩子（原优先级第一，现降为次要：头部疑问句占比 0%~20%，空问是最大垫底形态）
    has_q = bool(re.search(r"[?？]$", title)) or any(
        w in title for w in ("吗", "呢", "凭什么", "凭啥", "为啥", "为什么", "怎么", "究竟", "到底"))
    if has_q:
        score += 5
        reasons.append("疑问句式(头部占比 0%~20%，不宜作为主力)")
    else:
        score += 8

    # 具体对阵/球队/人物
    has_specific = bool(re.search(r"(vs|VS|对阵|大战|德比|\b:\b|：)", title)) or any(
        t in title for t in (_KNOWN_TEAMS | _KNOWN_PLAYERS))
    if has_specific:
        score += 20
    else:
        score += 3
        reasons.append("缺具体对阵/球队/人物")

    # 冲突/反差动作
    if any(k in title for k in _TITLE_CONFLICT_KW):
        score += 20
    else:
        score += 6
        reasons.append("缺冲突/反差动作")

    # 板块对齐（计划 5.1：板块）
    board_kw = {
        "转会资讯": ("转会", "签约", "官宣", "加盟", "离队", "续约", "转会费"),
        "战术解析": ("战术", "阵型", "数据", "打法", "复盘"),
        "排行榜": ("榜", "排名", "排行", "数据", "盘点"),
    }.get(content_type)
    if board_kw:
        if any(k in title for k in board_kw):
            score += 10
        else:
            score += 2
            reasons.append(f"与板块[{content_type}]关键词不匹配")
    else:
        score += 8  # 通用板块（热点球评/紧急球评/八卦）给基础分

    # R11 数据结论：标题正向规则（悬念词 +87% / 21-30 字最优 / 赛事名词垫底 / 情绪词 -15%）
    # 放在「板块对齐」之后、「自指惩罚/模板前缀」之前：模板前缀规则后续会把 score 归零，
    # 故本块绝不能把已被模板前缀归零的标题「复活」成通过分。
    _tp = title_positive.evaluate(title, known_teams=_KNOWN_TEAMS, has_specific=has_specific)
    if not _tp["degraded"]:
        score += _tp["bonus"]
        reasons.extend(_tp["reasons"])

    # 自指惩罚
    if any(w in title for w in ("老六", "小编", "我们")):
        score -= 10
        reasons.append("标题自指(老六/小编/我们)扣10")

    # 模板前缀惩罚（计划 P0-2：预测禁用固定前缀）
    for bad in ("老六精准预测：", "老六精准预测:", "老六预测：", "老六预测:"):
        if title.startswith(bad):
            score = 0
            reasons.append("命中禁用模板前缀(老六精准预测)")
            break

    # 赛果播报式（配置判罚分 >0 时按扣分处理；=0 时已在上方硬返回）
    if _ta_penalty:
        score -= _ta_penalty
        reasons.append(f"赛果播报式标题扣{_ta_penalty}：" + str(_ta.get("hint", "")))

    score = max(0, min(100, int(score)))
    passed = score >= 60
    if not passed and not reasons:
        reasons.append("综合得分未达60及格线")
    return score, passed, reasons


def _unjudged(exc, stage):
    """统一的「未判定」留痕：打印栈 + degrade.note，返回 None。

    单独抽出来是因为它被 6 处调用：日志格式不一致的时候，事后 grep 会漏。
    """
    import traceback as _tb
    _tb.print_exc()
    _why = f"{type(exc).__name__}: {str(exc)[:80]}"
    print(f"   ⚠️ {stage}异常 → 记未判定，不拦稿：{_why}")
    try:
        degrade.note(f"{stage}未判定", _why[:60], action="该项按未判定处理（不阻断）")
    except Exception:
        pass
    return None


def _safe_title_score(topic, title, content_type, batch_mode=None, *, recent_titles=None,
                      stage="", **kw):
    """标题评分的**唯一安全入口**：评分器崩了 = 这一项没判定，不等于稿子不合格。

    ## 为什么要包一层（2026-11-05 晚间的教训）

    那天 `title_brief` 的 `score` 字段撞车（选题排序分 int 被当成比分 dict），
    异常从 `repick_title` 里冒出来，一路穿到 `_rewrite_with_retry` 的重试循环外：
    每篇 3 次重试、3 次全崩、整篇丢弃，本批 3 篇只活下 1 篇预测稿 → 0 篇发布。

    当时只给 `repick_title` 包了 try/except，**评分器和三要素判定本身还是裸的**。
    这就是"修了一半"：下一次崩在重拟之后的第二次评分（同一段代码里的 6 行之后），
    失败形态和那天一模一样，但 degrade 名字换了，排查要重新从零开始。

    ## 为什么是「未判定 → 放行」而不是「未判定 → 打回」

    v2 已经把标题评分降级成**只记分**（`gate_v2.blocking("title_score")` 只为 strict
    回滚保留），它本来就是 advisory 项。advisory 项的异常绝不能升级成 hard 阻断——
    那等于让"我们自己的代码 bug"决定"这篇稿子要不要发"。
    未判定 ≠ 通过：`judged=False` 会落进 metadata 的 `_title_score`，
    所以"今天有几篇没判定出来"是查得到的，不是静默放水。

    Returns:
        (score:int, passed:bool, reasons:list[str], judged:bool)
    """
    try:
        sc, ok, rs = score_title_plan(topic, title, content_type, batch_mode,
                                      recent_titles=recent_titles, **kw)
        return int(sc), bool(ok), list(rs or []), True
    except Exception as e:
        import traceback as _tb
        _tb.print_exc()
        _why = f"{type(e).__name__}: {str(e)[:80]}"
        print(f"   ⚠️ 标题评分异常（{stage or '未知环节'}）→ 记未判定，不拦稿：{_why}")
        try:
            degrade.note(f"标题评分未判定({stage})" if stage else "标题评分未判定", _why[:60],
                         action="该项按未判定处理（不阻断），已记入 _title_score")
        except Exception:
            pass
        return 0, True, [f"[未判定] 标题评分异常：{_why}"], False


def _safe_elements_ok(title):
    """三要素判定的安全入口（口径同 `_safe_title_score`：未判定不拦）。

    Returns:
        (ok:bool, judged:bool)
    """
    try:
        return bool(title_elements.check(title)["ok"]), True
    except Exception as e:
        import traceback as _tb
        _tb.print_exc()
        _why = f"{type(e).__name__}: {str(e)[:80]}"
        print(f"   ⚠️ 三要素判定异常 → 记未判定，不拦稿：{_why}")
        try:
            degrade.note("三要素未判定", _why[:60],
                         action="该项按未判定处理（不阻断）")
        except Exception:
            pass
        return True, False


def _safe_title_candidates(topic):
    """三要素兜底候选的安全入口：拿不到候选就退回原标题，绝不因此丢稿。"""
    try:
        return [c for c in title_brief.candidates(topic)
                if title_elements.check(c)["ok"]]
    except Exception as e:
        print(f"   ⚠️ 三要素兜底候选生成异常（保留原标题）: {type(e).__name__}: {str(e)[:60]}")
        return []


def _anchor_material(topic) -> bool:
    """素材里有没有可写成**过程锚点**的东西（第几分钟 / 换人 / 红牌 / 补时…）。

    判据复用 `title_gate.has_anchor` 扫 `title_brief.brief_text` —— **不另写一套词表**
    （锚点口径的唯一来源是 `title_features.PROCESS_ANCHOR_PATTERNS`，10-24 比分口径
    三处各写各的已经熔断过一次）。

    只用来决定「值不值得再花一次标题调用」，**不用来决定发不发**。
    """
    try:
        return bool(title_gate.has_anchor(title_brief.brief_text(topic) or ""))
    except Exception as e:
        _unjudged(e, "锚点素材探测")
        return False


def repick_for_anchor(topic, article, date_str="", *, recent_titles=None):
    """标题没有过程锚点、但素材里确有过程 → 只重写一次标题。

    返回新标题，或 ""（保留原题）。**只接受真的带锚点的结果**：换了但还是没锚点，
    等于多花一次调用没解决问题，不如保留原题并如实在 metadata 记 anchor_repick=False。

    为什么必须设「素材里确有过程」这道门：没有比赛数据的稿子（帅位/转会/人物）
    强行要求过程锚点，模型只能编「第几分钟」——标题编造比正文编造更危险，
    因为它不带上下文。宁可锚点覆盖率低，不许造假。
    """
    old = (article or {}).get("title") or ""
    if not old or title_gate.has_anchor(old):
        return ""
    if not _anchor_material(topic):
        return ""
    try:
        new = repick_title(topic, article,
                           ["标题缺过程锚点：素材里有可写的过程（时间/换人/连进几球），标题没写出来"],
                           date_str, recent_titles=recent_titles)
    except Exception as e:
        _unjudged(e, "锚点重拟")
        return ""
    if new and new != old and title_gate.has_anchor(new):
        print(f"   🎯 锚点重拟：{old[:24]} → {new[:24]}")
        return new
    return ""


def repick_title(topic, article, reasons, date_str="", *, recent_titles=None,
                 max_try=2, temperature=0.6):
    """**只重写标题**，正文一字不动（P0-1 计划的打回策略）。

    为什么单独做一条链路：标题没过闸门时重跑整篇是三重浪费——
      · 额度：正文 600-900 字要几千 token，标题只要几十；
      · 风险：正文本来已经过了忠实度/反洗稿/一致性三道闸门，重跑会重新掷一次骰子，
        有概率越改越差甚至被判不忠实，把一篇能用的稿子改废；
      · 时间：整篇重生成是最慢的一步。

    事实边界（硬）：标题只能重排**原标题与选题里已有**的人名/球队/数字，
    不得引入新的比分、进球者、时间点——标题编造比正文编造更危险，因为它不带上下文。

    返回新标题字符串；重拟失败或新标题仍不过闸门时返回 None（调用方按原逻辑兜底）。
    """
    old = (article or {}).get("title", "") or ""
    if not old:
        return None
    # 调用方没给历史时自己读——否则「限额满了」这个打回原因会在重拟环节被忘掉，
    # 模型随手又给一个空问标题，而这一版还会因为其他维度够分被采用。
    if recent_titles is None:
        recent_titles = recent_titles_for_gate(date_str or "")
    topic_hint = " / ".join(str(x) for x in (
        topic.get("home_zh"), topic.get("away_zh"), topic.get("conflict"),
        topic.get("title"), topic.get("label")) if x)
    reason_txt = "；".join(str(r) for r in (reasons or []) if str(r).strip()) or "标题未达及格线"
    # P1-2 供给侧：先把事实卡里**现成的**数字摊出来，让模型「挑两个」而不是「想两个」。
    # 重拟时最容易发生的编造是「从记忆里补一个比分」，所以可用数字必须显式限定。
    brief = title_brief.brief_text(topic)

    prompt = f"""你是头条号足球博主"球评人老六"的标题编辑。下面这条标题被打回，**只重写标题，正文不动**。

原标题：{old}
选题信息（可用的既有事实，不得超出）：{topic_hint or '（无）'}
打回原因：{reason_txt}
今天是 {date_str or '今日'}。

{brief}

硬要求（按顺序执行，不要先写句子再塞数字）：
1. **先从上面「可引用数字」里挑 1 个、从「可检索专名」里挑 1 个**，有「可写对照」就再加 1 个；
   三项里至少落地 2 项，且专名必须有。
2. 26~30 字（含标点）。数字只能来自上方素材，**不得编造新的比分/进球/时间/身价**。
3. 必须含具体的人（球员/教练）或具体球队名——不要用「豪门/劲旅/这支球队」这类代称。
4. 必须写出一处**对比或落差**（A 分 vs B 分、近 5 轮 1 胜、从第 3 掉到第 9、甩开一倍）；
   没有可比数据就写「A vs B」明示对阵，不要用形容词替代。
5. **不要以疑问句（？/吗/呢）收尾**；要设问就放中段。
6. 不得以比分或「大胜/血洗/绝杀/爆冷」这类赛果词开场（会命中硬规则被打回）。
7. 不得用固定栏目前缀（「老六前瞻：」「赛前分析：」）。
8. 素材里若有**过程**（第几分钟 / 连进几球 / 谁被换下 / 哪张牌 / 几比几追平），
   标题要写进去——过程是点开的理由。素材里没有过程就**不要硬凑**，不许编时间点。

只输出 JSON：{{"title": "..."}}"""

    messages = [
        {"role": "system", "content": "你是体育媒体标题编辑，只输出 JSON，不解释。"},
        {"role": "user", "content": prompt},
    ]
    for attempt in range(max(1, int(max_try))):
        try:
            data, _model = call_llm_json(messages, LLM_JSON_CANDIDATES,
                                         temperature=temperature, max_tokens=200)
        except QuotaExhaustedError:
            print("   ⚠️ 标题重拟跳过：LLM 额度已耗尽")
            return None
        except Exception as e:
            print(f"   ⚠️ 标题重拟异常 (attempt {attempt + 1}/{max_try}): {e}")
            continue
        new = (data or {}).get("title", "") if isinstance(data, dict) else ""
        new = (new or "").strip().strip("《》").strip()
        if not new or new == old:
            continue
        # 新标题必须自己过闸门，否则等于把问题原样搬回来
        sc, ok, why = score_title_plan(topic, new, topic.get("content_type", "热点球评"),
                                       date_str or "", recent_titles=recent_titles)
        if ok:
            print(f"   ✏️ 标题已单独重拟（{sc}分）：{new[:40]}")
            return new
        print(f"   ⚠️ 重拟标题仍未过闸门（{sc}分：{'；'.join(why)[:60]}）")

    # LLM 重拟失败后的机械兜底（P1-2）：用选题里**已有**的积分/排名拼一个合规标题，
    # 保证「正文已经过关、只是标题没写好」的稿子不被丢掉。候选全部来自 title_brief
    # 的机械模板，不新增事实；一个都拼不出来才返回 None。
    for cand in title_brief.candidates(topic):
        sc, ok, why = score_title_plan(topic, cand, topic.get("content_type", "热点球评"),
                                       date_str or "", recent_titles=recent_titles)
        if ok:
            print(f"   🧩 标题走机械兜底（{sc}分）：{cand[:40]}")
            return cand
        print(f"   ⚠️ 兜底标题仍未过闸门（{sc}分：{'；'.join(why)[:40]}）")
    return None


def append_ai_annotation(article, perspective=None):
    """计划合规·AI 生成标注（7.2）。

    文末强制加入「本文由 AI 生成」显式标识 + 「老六视角」独立判断段落
    （计划 4.1/4.2：主动标注并让判断力可见，满足实质人工介入判定）。
    幂等：已注入则跳过，避免重试时重复追加。
    """
    if not isinstance(article, dict):
        return article
    content = article.get("content", "") or ""
    if "本文由 AI 生成" in content:
        return article
    persp = (perspective or article.get("ai_perspective") or "").strip()
    block = (
        "\n\n---\n"
        "> 🤖 **本文由 AI 生成**。内容由「球评人老六」人设创作模型基于公开赛事数据自动撰写，"
        "观点仅为个人看法，**不构成任何投资、投注或决策建议**。\n"
    )
    if persp:
        block += f"\n**老六视角**（基于上述事实的独立判断）：{persp}\n"
    else:
        block += ("\n**老六视角**（基于上述事实的独立判断）：以上纯属老六一家之言，"
                  "欢迎评论区拍砖，赛后见真章。\n")
    article["content"] = content + block
    article["ai_generated"] = True
    article["ai_annotation_added"] = True
    return article


def check_consistency_plan(article, facts=None, *, blocking=True):
    """计划合规·一致性校验（7.3）。

    抽取成稿中的数字（比分）与知名实体（球队/球星），比对事实卡：
    - 比分：若 facts 提供 allowed_scores，出现卡外比分即打回（高 precision，针对不实内容）。
    - 球队实体：若 facts 提供 allowed_teams，正文中出现的知名球队不在允许集即打回（卡外实体）。
      blocking=False 时仅记录 issues、不阻断（用于前瞻类内容，避免误杀）。
    返回 (passed:bool, issues:list[str])。issues 用于 retry_hint / 告警日志。
    """
    facts = facts or {}
    content = (article or {}).get("content", "") or ""
    issues = []

    allowed_scores = set(facts.get("allowed_scores", []) or [])
    if allowed_scores:
        # 与事实层校验共用同一比分口径（0-1 / 0比1 / 0：1 等价，日期时间不算比分）
        norm = {f"{a}-{b}" for a, b in _extract_scores(content)}
        stray = norm - allowed_scores
        if stray:
            issues.append(f"出现事实卡外的比分: {', '.join(sorted(stray))}")

    allowed_teams = [t for t in (facts.get("allowed_teams", []) or []) if t]
    if allowed_teams:
        hit = any(_team_in_content(t, content) for t in allowed_teams)
        if not hit:
            issues.append("未提及任何事实卡内球队（疑似编造对阵/事件）")
        # strict 实体拦截：仅在 blocking 且来源为中文事实卡时启用，避免跨语言误杀。
        # 别名感知 + 最长匹配：写法差异（拜仁/拜仁慕尼黑）与子串串味（国际米兰/米兰）
        # 都不再误杀（计划 7.3 误杀率<5%）。
        if blocking:
            for t in sorted(_teams_in_content(content, _KNOWN_TEAMS)):
                if not any(_same_team(t, at) for at in allowed_teams):
                    issues.append(f"出现事实卡外的球队实体: {t}")
                    break

    # 计划 4.1：传闻分级措辞系统（失实表述扣 10 分）
    # 分级由 facts 携带（fact_tier／可信度，或嵌套事实卡），未携带则不判定（不误杀）。
    _tier = rumor_wording.tier_of(facts)
    if _tier:
        _rw = rumor_wording.check(_tier, (article or {}).get("title", ""), content)
        issues.extend(_rw["hard"])

    if not blocking:
        # warn-only：永远放行，但 issues 仍回传供日志
        _res = True
    else:
        _res = (len(issues) == 0)
    # 计划 7.3：一致性校验台账（拦截率可统计 / 误杀率留待人工标注）。失败不阻断。
    try:
        import consistency_stats
        consistency_stats.record(
            blocking=blocking, passed=_res, issues=issues, tier=_tier,
            title=(article or {}).get("title", ""),
            subject=facts.get("主体") or "、".join(list(allowed_teams)[:3]) or facts.get("subject", ""))
    except Exception:
        pass
    return _res, issues


# ------------------------------------------------------------
# 计划 11.3 / 12.3：相似度闸门 + 信息增量强制（反洗稿双保险）
#   第二道防线：成稿与源文 n-gram 重叠检测
#   第三道防线：成稿事实点数须不少于最强源文，且至少新增 2 条源文没有的事实
# ------------------------------------------------------------
_SIM_MAX_RUN = 12            # 连续重合字数上限（超过即判洗稿）
_SIM_GRAM_N = 8              # n-gram 长度
_SIM_MAX_GRAM_RATIO = 0.15   # 8-gram 重合率上限

# 信息增量强制（计划 11.3 / 12.3）
_INCREMENT_MIN_NEW = 2                  # 至少新增的「源文没有」的事实条数
_INCREMENT_REQUIRE_COUNT_PARITY = True  # 成稿事实点数须不少于最强源文


def _normalize_for_sim(text):
    """相似度比对前的归一化：去图片标记/markdown 符号/空白，只留实义字符。"""
    t = text or ""
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)          # 配图标记
    t = re.sub(r"\]\([^)]*\)", "", t)                   # 残留链接
    t = re.sub(r"[#>*`\-—|\[\]（）()【】「」《》！？。，、；：“”‘’…\s]+", "", t)
    return t


def _longest_shared_run(a, b, n_gram=None):
    """a、b 的最长公共子串长度（13-gram 命中后左右扩展，O(n) 级别）。"""
    n = n_gram or (_SIM_MAX_RUN + 1)
    if not a or not b or len(a) < n or len(b) < n:
        return 0
    idx = {}
    for j in range(len(b) - n + 1):
        idx.setdefault(b[j:j + n], j)
    best = 0
    for i in range(len(a) - n + 1):
        j = idx.get(a[i:i + n])
        if j is None:
            continue
        x, y = i, j
        while x > 0 and y > 0 and a[x - 1] == b[y - 1]:
            x -= 1
            y -= 1
        e1, e2 = i + n, j + n
        while e1 < len(a) and e2 < len(b) and a[e1] == b[e2]:
            e1 += 1
            e2 += 1
        run = e1 - x
        if run > best:
            best = run
    return best


def _gram_overlap_ratio(article_text, source_text, n=_SIM_GRAM_N):
    """成稿的 n-gram 有多少比例出现在源文中（重合率）。"""
    if not article_text or not source_text or len(article_text) < n:
        return 0.0
    A = {article_text[i:i + n] for i in range(len(article_text) - n + 1)}
    S = {source_text[i:i + n] for i in range(len(source_text) - n + 1)}
    if not A:
        return 0.0
    return len(A & S) / len(A)


def extract_source_texts(source):
    """从改写路径的 source 结构里收集全部源文文本（去重）。"""
    texts = []

    def _grab(d):
        if not isinstance(d, dict):
            return
        for k in ("article_text", "content", "text", "raw_text"):
            v = d.get(k)
            if isinstance(v, str) and len(v) >= 50:
                texts.append(v)

    if isinstance(source, dict):
        _grab(source)
        _grab(source.get("fixture"))
    out, seen = [], set()
    for t in texts:
        key = t[:80]
        if key not in seen:
            seen.add(key)
            out.append(t)
    return out


def check_similarity_gate(article, source_texts, *, max_run=_SIM_MAX_RUN,
                          gram_n=_SIM_GRAM_N, max_gram_ratio=_SIM_MAX_GRAM_RATIO):
    """计划 11.3 第二道防线：n-gram 相似度闸门。

    连续重合 > max_run 字，或 gram_n 元组重合率 > max_gram_ratio → 判洗稿。
    返回 (passed:bool, issues:list[str], metrics:dict)。source_texts 为空时放行。
    """
    content = _normalize_for_sim((article or {}).get("content", ""))
    if not content or not source_texts:
        return True, [], {"max_run": 0, "gram_ratio": 0.0}
    worst_run, worst_ratio = 0, 0.0
    for st in source_texts:
        s = _normalize_for_sim(st)
        if not s:
            continue
        run = _longest_shared_run(content, s)
        if run > worst_run:
            worst_run = run
        ratio = _gram_overlap_ratio(content, s, gram_n)
        if ratio > worst_ratio:
            worst_ratio = ratio
    issues = []
    if worst_run > max_run:
        issues.append(f"与源文连续重合 {worst_run} 字（>{max_run}，疑似洗稿）")
    if worst_ratio > max_gram_ratio:
        issues.append(f"{gram_n}-gram 重合率 {worst_ratio:.1%}（>{max_gram_ratio:.0%}，疑似洗稿）")
    return (len(issues) == 0), issues, {"max_run": worst_run, "gram_ratio": round(worst_ratio, 4)}


def _extract_fact_points(text):
    """抽取事实点：数字（带常见单位）+ 知名球队/球员实体。"""
    t = text or ""
    nums = set(re.findall(
        r"\d+(?:\.\d+)?(?:亿|万)?(?:欧元|英镑|镑|万|岁|年|%|球|分|场|次|连胜|连败|名|位|人)?", t))
    nums = {x for x in nums if x}
    ents = {e for e in _KNOWN_TEAMS if e in t}
    ents |= {e for e in _KNOWN_PLAYERS if e in t}
    return nums | ents


def check_information_increment(article, source_texts, *, min_new=_INCREMENT_MIN_NEW,
                                require_count_parity=_INCREMENT_REQUIRE_COUNT_PARITY):
    """计划 11.3 / 12.3 第三道防线：信息增量强制。

    成稿事实点数须不少于最强源文，且至少新增 min_new 条源文没有的事实。
    返回 (passed:bool, issues:list[str], metrics:dict)。
    """
    content = (article or {}).get("content", "") or ""
    if not source_texts:
        return True, [], {"article_facts": 0, "source_max": 0, "new_facts": 0}
    a_facts = _extract_fact_points(content)
    source_union, source_max = set(), 0
    for st in source_texts:
        f = _extract_fact_points(st)
        source_union |= f
        source_max = max(source_max, len(f))
    new_facts = a_facts - source_union
    issues = []
    if require_count_parity and len(a_facts) < source_max:
        issues.append(f"事实点数少于最强源文（{len(a_facts)} < {source_max}）")
    if len(new_facts) < min_new:
        issues.append(f"信息增量不足：仅新增 {len(new_facts)} 条源文没有的事实（需≥{min_new}）")
    return (len(issues) == 0), issues, {
        "article_facts": len(a_facts), "source_max": source_max, "new_facts": len(new_facts)}


# ============================================================
# Prediction Article — 赛前预测
# ============================================================

_EN2ZH_TEAM = {}


def _en2zh_team_map():
    """football-data 的英文队名 → 中文队名（读 config/entity_map.json，失败返回空表）。

    只做**精确**匹配（name_en 全等，忽略大小写），不做模糊/包含匹配：
    "Manchester City" 与 "Manchester United" 互相包含，模糊匹配会把对手的事实
    安到主队头上 —— 那是比没有事实更糟的一种「编造」。
    """
    global _EN2ZH_TEAM
    if _EN2ZH_TEAM:
        return _EN2ZH_TEAM
    try:
        raw = json.loads((PROJECT_ROOT / "config" / "entity_map.json").read_text(encoding="utf-8"))
        for ent in (raw.get("entities") or {}).values():
            zh = (ent.get("name_zh") or "").strip()
            if not zh:
                continue
            for key in ("name_en", "fd_tla"):
                en = (ent.get(key) or "").strip().lower()
                if en:
                    _EN2ZH_TEAM.setdefault(en, zh)
    except Exception as e:
        print(f"   ⚠️ 队名对照表读取失败（预测稿将无事实依据）: {e}")
    return _EN2ZH_TEAM


def _prediction_basis(match_data, future_matches):
    """给明日赛程配**可核对事实**（积分排名 / 积分 / 净胜球 / 已赛场次）。

    这是「预测稿能不能发」的前置条件（判据见 prediction_gate）：
    只拿对阵名单写出来的稿子必然是模型观点，发出去等于拿账号可信度赌运气。

    返回：
        ({matches_index: {"line": 事实行文本, "facts": [事实串]}}, 事实总数)

    **拿不到就是 0，不补、不猜**。空 basis 会让调用方直接跳过生成（省额度），
    而不是生成一篇注定不发的稿。
    """
    standings = (match_data or {}).get("standings") or {}
    if not standings or not future_matches:
        return {}, 0
    en2zh = _en2zh_team_map()
    if not en2zh:
        return {}, 0

    # 中文队名 → (联赛, 行) 索引；只在同一联赛内匹配
    index = {}
    for league, table in standings.items():
        for row in table or []:
            zh = en2zh.get((row.get("team") or "").strip().lower())
            if zh:
                index.setdefault((league, zh), row)

    out = {}
    total = 0
    for i, m in enumerate(future_matches):
        league = (m.get("league") or "").strip()
        home = (m.get("home_team") or "").strip()
        away = (m.get("away_team") or "").strip()
        if not home or not away:
            continue
        h = index.get((league, home))
        a = index.get((league, away))
        if not h or not a:
            continue
        facts = []
        for zh, row in ((home, h), (away, a)):
            pos, pts = row.get("position"), row.get("points")
            gd, played = row.get("goal_diff"), row.get("played")
            bits = []
            if isinstance(pos, int) and isinstance(pts, int):
                bits.append(f"第{pos}名{pts}分")
            elif isinstance(pts, int):
                bits.append(f"{pts}分")
            if isinstance(gd, int):
                bits.append(f"净胜球{gd:+d}")
            if isinstance(played, int):
                bits.append(f"已赛{played}场")
            if bits:
                facts.append(f"{zh}{'、'.join(bits)}")
        if len(facts) >= 2:
            out[i] = {"line": f"[{league}] {home} vs {away}：" + "；".join(facts),
                      "facts": facts}
            total += len(facts)
    return out, total


def generate_prediction_article(future_matches, date_str=None, recent_prefixes=None,
                               basis=None):
    """根据未来比赛数据生成一篇赛前预测文章。

    用 LLM 对每场明日比赛做 2-3 句分析 + 预测结果，
    文末带互动引导："评论区说说你的判断，明天赛后回来打我脸！"

    ⚠️ P0-2 改造：赛前预测**禁止**使用固定栏目前缀（如"老六精准预测："），
    并要求标题每日各不相同、不与近 7 天已发标题同前缀，破除模板化复读。

    Args:
        future_matches: list[dict]，由 collect_future_matches 返回
        date_str: 当前日期 YYYY-MM-DD（用于配图搜索）
        recent_prefixes: set[str]，近 7 天已发布标题的前 6 字集合（用于防重）
        basis: dict，`_prediction_basis()` 的结果（index → {line, facts}）。
               有它才叫"有据前瞻"（publisher 只放行这种，见 prediction_gate）

    Returns:
        dict or None: 文章 dict（含 title, content, content_type 等），
                     或 None（失败时）
    """
    if not future_matches:
        return None

    print(f"\n[预测] 生成赛前预测文章 ({len(future_matches)} 场)...")

    match_lines = []
    for i, m in enumerate(future_matches, 1):
        league = m.get("league", "未知赛事")
        home = m.get("home_team", "?")
        away = m.get("away_team", "?")
        utc = m.get("utc_date", "")
        match_lines.append(f"{i}. [{league}] {home} vs {away} {'(' + utc + ')' if utc else ''}")

    matches_text = "\n".join(match_lines)
    max_matches = min(len(future_matches), 8)

    # 事实层（2026-11-05）：把积分榜事实上桌，没有就不许写数字。
    # 此前 prompt 只有对阵名单，模型只能写"从近期表现来看"——那篇稿子必然
    # 判 opinion_only 不发（prediction_gate），等于每天白烧一次调用。
    basis = basis or {}
    _basis_lines = [v["line"] for _, v in sorted(basis.items()) if v.get("facts")]
    _all_facts = [f for _, v in sorted(basis.items()) for f in v.get("facts") or []]
    if _basis_lines:
        basis_block = ("\n以下是本场可核对的**事实**（来自积分榜，只能引用这些数字，不得另造）：\n"
                       + "\n".join(_basis_lines) +
                       "\n每场分析至少引用 1 个上述数字；上面没有的比赛不要写任何数据，"
                       "也不要写「近5轮」这类拿不到的说法。\n")
    else:
        basis_block = "\n⚠️ 本批没有任何可核对数据：全篇禁止出现任何具体数字/战绩/排名。\n"

    # P0-2：把近 7 天已用标题前缀作为禁忌，明确禁止复读
    prefix_hint = ""
    if recent_prefixes:
        sample = list(recent_prefixes)[:12]
        prefix_hint = (
            "\n⚠️ 标题防重铁律（最重要）：\n"
            f"- 禁止以任何固定栏目前缀开头（尤其严禁『老六精准预测：』这类每天重复的模板）。\n"
            f"- 近 7 天已用过的标题开头（前 6 字）不可再用：{sample}\n"
            "- 今天这篇预测标题必须全新、独立，和上面任何一条都不重样；"
            "用具体的比赛/看点做开头，而不是固定口号。\n"
        )

    prompt = f"""你是头条号足球博主"球评人老六"，10万粉丝，以犀利预测和毒舌分析著称。

你的任务是写一篇"明日赛程预测"——分析明天的足球比赛，给出你的预测结果。
今天是 {date_str or '今日'}。

以下是明天的赛程（{len(future_matches)} 场），请选择最有话题性的 {max_matches} 场进行分析：

{matches_text}
{prefix_hint}{basis_block}
写作要求：
{_TITLE_ELEMENTS_RULE}
1. 标题按上面的三要素写：具体对阵/队名（专名）+ 一个可核对数字（近 5 轮战绩、积分差、
   伤停人数）+ 一处对比；严禁任何固定栏目前缀模板，**不要用疑问句收尾**
   （旧示例「曼城主场能否啃下铁桶阵？」这类空问正是要淘汰的写法）
2. 为每场选中的比赛写 2-3 句话分析，给出明确预测结果（XX胜/平局/谁赢面大）
3. 语气要自信但不狂妄，像老球迷在群里吹水
4. 文末带互动引导：🔥 评论区说说你的判断，明天赛后回来打我脸！

风格：自信、犀利、有数据感但不堆砌。不编造球员具体数据。
只许引用上面给出的事实数字；某项没有就从那句里拿掉，改用判断语气，
**不要用"从近期表现来看"这类空话替代数据**（那是观点稿，不发）。

输出纯JSON:
{{"title": "标题(18-30字，全新且非模板化)", "content": "Markdown正文(含##小标题，600-900字)", "summary": "50字摘要", "keywords": ["英文关键词"], "keywords_cn": ["中文关键词"], "golden_lines": ["金句1", "金句2"], "interaction_type": "预测式", "interaction_bait": "互动问题，如'明天最看好哪场？说说你的判断'", "content_type": "热点球评", "ai_perspective": "基于上述事实的一句独立判断（老六视角，≤40字，犀利有态度不骑墙）"}}
只输出JSON。"""

    messages = [
        {"role": "system", "content": "你是头条号足球博主'球评人老六'，以犀利预测和毒舌分析著称。风格自信、有数据感。不编造球员级别数据。标题必须自然不套模板。只输出JSON。"},
        {"role": "user", "content": prompt}
    ]

    for attempt in range(3):
        try:
            # 多模型轮换 + 免费额度管理（空响应/解析失败自动切换，避免单模型空响应导致预测生成失败）
            article, _model_used = call_llm_json(messages, LLM_JSON_CANDIDATES,
                                                 temperature=0.7, max_tokens=4096)
            if not isinstance(article, dict) or not article.get("title"):
                if attempt < 2:
                    print(f"   ⚠️ 预测文章解析失败 (attempt {attempt+1}/3)，重试...")
                    continue
                print(f"   ❌ 预测文章解析失败 (3次均失败)")
                return None

            content = article.get("content", "")
            if len(content) < 200:
                if attempt < 2:
                    print(f"   ⚠️ 预测文章正文仅{len(content)}字 (attempt {attempt+1}/3)")
                    continue
                return None

            title = article.get("title", "")

            # ── P0-2：标题前缀防重拦截 ──
            # 若生成标题开头(前6字)与近7天已发标题重复，先重试；
            # 末次仍冲突则剥离违规前缀兜底，避免模板化复读上线。
            if recent_prefixes and title[:6] in recent_prefixes:
                if attempt < 2:
                    print(f"   ⚠️ 预测标题前缀复读「{title[:6]}」，重试换标题 (attempt {attempt+1}/3)...")
                    continue
                # 兜底：剥离固定前缀
                stripped = title
                for bad in ("老六精准预测：", "老六精准预测:", "老六预测：", "老六预测:"):
                    if stripped.startswith(bad):
                        stripped = stripped[len(bad):]
                        break
                else:
                    stripped = title[6:].lstrip("：:，, -—")
                stripped = stripped.strip("：:，, -— ")
                if stripped:
                    title = stripped
                    print(f"   🛠️ 预测标题前缀剥离兜底: →「{title[:30]}」")
                else:
                    print(f"   ⚠️ 预测标题剥离后为空，保留原样:「{article.get('title','')[:30]}」")

            article["title"] = title

            # 计划合规·一致性校验（前瞻内容：以赛程团队范围为软校验，warn-only 不阻断）
            pred_facts = {"allowed_teams": [m.get("home_team", "") for m in future_matches]
                          + [m.get("away_team", "") for m in future_matches]}
            _cons_ok, _cons_issues = check_consistency_plan(article, pred_facts, blocking=False)
            if _cons_issues:
                print(f"   ⚠️ 预测一致性软告警: {'; '.join(_cons_issues)}")
            # 计划合规·标题评分（及格线 60，未过打回重生成，最多 2 次）
            # 预测稿不发布，但标题仍要过闸门：否则它会以「已用过」的身份进
            # template_gate 的句式池与进程内标题表，把真正要发的稿子挤掉。
            _p_sc, _p_sc_pass, _p_sc_reasons, _ = _safe_title_score(
                {"content_type": "热点球评"}, article.get("title", ""), "热点球评",
                recent_titles=recent_titles_for_gate(date_str or ""), stage="预测稿评分")
            if not _p_sc_pass:
                if attempt < 2:
                    _hint = (f"标题未过及格线({_p_sc}分): " + "; ".join(_p_sc_reasons) +
                             "。按公式重拟：具体对阵+过程锚点（第几分钟/连进几球/谁被换下）"
                             "+冲突反差，不要以疑问句收尾。")
                    messages[1]["content"] += f"\n⚠️ {_hint}\n"
                    print(f"   🔁 预测标题未过及格线({_p_sc}分): {'; '.join(_p_sc_reasons)}，重试换标题...")
                    continue
                print(f"   ⚠️ 预测标题末次未过({_p_sc}分)，兜底发布并标注告警")

            # 计划合规·AI 生成标注（7.2，发布前强制）
            append_ai_annotation(article, article.get("ai_perspective"))

            article["content_type"] = "热点球评"
            article["interaction_type"] = article.get("interaction_type", "预测式")
            article["_is_prediction"] = True
            # 事实条数进成稿：publisher 的 prediction_gate 只认这个字段，
            # 且条数与明细一起落（自报一个裸数字等于没有依据）。
            article["_prediction_basis"] = list(_all_facts)
            print(f"   ✅ 预测文章生成成功: {article['title'][:50]} ({len(content)}字)")
            return article

        except Exception as e:
            if attempt < 2:
                print(f"   ⚠️ 预测文章生成异常 (attempt {attempt+1}/3): {e}")
                continue
            print(f"   ❌ 预测文章生成失败: {e}")
            return None


# ============================================================
# Fixture Article — 确定性供给（赛程冲突点选题）
# ============================================================
FIXTURE_PER_BATCH = 1  # 每批最多生成的确定性供给篇数（计划：确定性供给占内容~30%）
# 零级·热点每批上限。刻意是 1：批内常态只有 2 篇，热点占掉一半就到顶了；
# 再放宽会让整批变成「热榜搬运」——那是另一个极端（用户要的是紧跟热点，
# 不是只写热搜）。落点在 ``_hot_topic_cards(limit=)`` 唯一处，别在别处再写一个数。
HOT_TOPIC_PER_BATCH = 1
# P0 修法 A 配套（R13）：确定性供给改为**占用批次配额**后，若每批都发 1 篇，
# 日 6 篇下确定性将占 50%，偏离计划 12.1 的 ~30% 配比。故设每日预算：
# 日配额 6~8 篇 × 30% ≈ 2 篇/日，先到先得（晨/午优先，晚间预测稿日本身有预测稿）。
DETERMINISTIC_DAILY_BUDGET = 2

# ---- 隔夜战报（P0-1，二级·突发）----
# 每批最多 1 篇；只允许晨读与午间批产出（晚间批已有「明日赛前预测」占位，
# 再塞一篇战报会把晚报做成「早上那场球的复盘」，选题更闷）。
# 晨读批必发：赛果是晨读最硬的供给，赛事少就照常降级为「无战报」，
# 但**不允许**再拿蓄水池软性内容顶替（P0-2，见 supply_gap 处批次守卫）。
RECAP_PER_BATCH = 1
RECAP_BATCHES = ("auto", "morning", "noon")

# ---- 软性内容（三级）日上限（P0-2）----
# 计划 12.1 目标 20%，日 6 篇下约 1.2 篇。给 2 篇上限是留余量，
# 但晨读批硬性 0 篇（早晨必须吃隔夜赛果/硬新闻）。
SOFT_DAILY_LIMIT = 2


def _deterministic_used_today(date_str) -> int:
    """今日已保存批次中「一级·确定性」供给的篇数（每日预算计数，P0 修法 A 配套）。

    计数口径必须**跨批累计**：CI 的 batch.yml 回写步骤会把当日各批 articles
    合并进同一份 metadata（批次级 supply_layers 却只留当批），故按**成稿级
    `supply_layer`** 计数（合并后 articles 即当日累计，可靠）；
    成稿级标签缺失（改造前数据）时回落批次级汇总。读不到按 0 计——
    缺数据时放行而非冒充已用满（与「缺失标待接入」同思路）。
    """
    try:
        meta_path = OUTPUT_DIR / date_str / "metadata.json"
        if not meta_path.exists():
            return 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        n = sum(1 for a in (meta.get("articles") or [])
                if str(a.get("supply_layer") or "").startswith("一级·确定性"))
        if n:
            return n
        counts = (meta.get("supply_layers") or {}).get("counts") or {}
        return int(counts.get("一级·确定性", 0) or 0)
    except Exception:
        return 0


def _soft_used_today(date_str) -> int:
    """今日已发「三级·软性」成稿篇数（跨批累计，P0-2 单日上限判定）。

    口径同 `_deterministic_used_today`：读当日 metadata 的**成稿级** supply_layer，
    而不是批次级汇总（批次汇总只留当批，跨批会重复或漏算）。
    """
    try:
        meta_path = OUTPUT_DIR / date_str / "metadata.json"
        if not meta_path.exists():
            return 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return sum(1 for a in (meta.get("articles") or [])
                   if str(a.get("supply_layer") or "").startswith("三级·软性"))
    except Exception:
        return 0


def _fixture_content_type(topic):
    """赛程／节点选题 → **内容类型**（content_mix 口径）。

    2026-11-09 修：此前实现是 ``return topic.get("板块", "战术榜单")`` —— 读的是
    **板块**（头条栏目：转会动态／人物故事／中国足球／战术榜单），而 batch_mix 分槽、
    content_mix 配比、verify_batch_mix 结构验收统计的都是 **content_type**
    （热点球评／数据对比／排行榜／战术榜单…）。两个轴不是一回事，混用有三层后果：

      1. BC 型（suggested_column=数据对照）被记成战术榜单 → 战术榜单超上限、数据型恒缺；
      2. 中超赛程稿记成「中国足球」—— TARGET_PCT 里没有这一型，是**未登记类型**，
         既不进 data 槽、也不受 DAILY_CAP 约束；
      3. 更根本的是**选题侧**：``batch_mix._norm`` 读 ``topic["content_type"]``，而赛程
         topic 本来没有这个字段 → 全部判「未分类」→ data 槽永远没有候选，只能走
         「次优类型补位」。这一层已在 fixture_library / deterministic_supply 补字段修掉，
         本函数是第二道（存量 topic 与外部注入的 topic 仍要能正确落型）。

    取值顺序见 ``content_mix.type_of``（content_type → suggested_column，归一后必须
    落在 TARGET_PCT 里）。兜底用「战术榜单」而不是「未分类」：落进 metadata 与提示词的
    类型必须是登记过的。**绝不把「板块」当兜底返回值** —— 那是另一个轴的词表
    （转会动态／人物故事／中国足球／战术榜单），返回出去就是未登记类型，正是本次要修的病。
    """
    return content_mix.type_of(topic, default="战术榜单")


def _recap_sent_today(date_str) -> set:
    """今日已发隔夜战报的 match_id 集合（P0-1 跨批去重）。

    战报的发布窗口是「完赛 + 14h」，凌晨结束的比赛会横跨晨读与午间两批；
    若不用 match_id 去重，同一场国家德比会被写两遍。
    赛程稿按球队去重、战报按 match_id 去重 —— 两套口径**不能混用**
    （赛前分析 + 赛后复盘是两篇文章，不是重复）。
    """
    try:
        meta_path = OUTPUT_DIR / date_str / "metadata.json"
        if not meta_path.exists():
            return set()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return {str(a.get("recap_match_id")) for a in (meta.get("articles") or [])
                if a.get("recap_match_id")}
    except Exception:
        return set()


def _event_result_sent(date_str) -> set:
    """已发过的「事件结果稿」key 集合（node_id|获奖者）。

    结果窗可跨天（03:00 揭晓 → 12h 窗），所以当天与前一天都要查，
    否则跨日的两道批次会把同一场颁奖写成两篇。
    """
    keys = set()
    try:
        base = datetime.strptime(date_str, "%Y-%m-%d").date()
    except Exception:
        return keys
    for delta in (0, -1):
        d = (base + timedelta(days=delta)).strftime("%Y-%m-%d")
        p = OUTPUT_DIR / d / "metadata.json"
        if not p.exists():
            continue
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for a in meta.get("articles") or []:
            if a.get("event_result_key"):
                keys.add(str(a["event_result_key"]))
    return keys


def _add_event_result_articles(*, articles, topics, images_map, stats, added, det_cap,
                               date_str, batch_mode, topic_history, avoid_sigs,
                               match_data=None):
    """取用「揭晓型事件结果稿」并追加进本批，返回新增篇数。

    独立成函数而不是内嵌进 poc，理由很直接：这是全链路里唯一一处
    **机器自己认定事实**的地方（谁获奖是它从两家媒体的标题里对出来的），
    错一次就是编造 —— 把预测当结果，或把 A 写成 B。
    埋在 4000 行的 poc 里既没法单测，也没法在 code review 时被看见。

    门槛全部前置在这里，任一条不过就只是「本次不发」，不阻塞发布主流程：
      · 已发过同节点（跨批/跨天去重）→ 跳过；
      · event_result.resolve 未通过（时间/句式/多源/冲突任一）→ 跳过；
      · 生成稿不点名获奖者 → generate_event_result_article 内部已丢弃。
    """
    import event_result
    import deterministic_supply

    n = 0
    sent_keys = _event_result_sent(date_str)
    for rt in deterministic_supply.result_topics():
        if added + n >= det_cap:
            break
        node_prefix = f"{rt.get('node_id')}|"
        if any(k.startswith(node_prefix) for k in sent_keys):
            print(f"   🔁 结果稿已发过（{rt.get('node_label')}），跳过")
            continue
        verdict = event_result.resolve(rt, min_sources=int(rt.get("min_sources", 2)))
        if not verdict.get("ok"):
            print(f"   ⏳ 结果稿取证未通过（{rt.get('node_label')}）：{verdict.get('reason')}")
            continue
        print(f"   ✅ 结果稿取证通过：{verdict['winner']}"
              f"（源 {len(verdict['sources'])} 个：{'/'.join(verdict['sources'])}）")
        art = generate_event_result_article(
            rt, verdict, date_str=date_str,
            recent_prefixes=(topic_history or {}).get("title_prefixes"),
            batch_mode=batch_mode, avoid_signatures=avoid_sigs)
        if not art:
            continue
        img_topic = _img_topic({
            "title": art.get("title", ""),
            "keywords_cn": art.get("keywords", []),
            "keywords": art.get("keywords", ["football"]),
        }, rt, art, match_data=match_data)
        images_map[len(articles)] = search_images(img_topic, count=3)
        stats["generated"] += 1
        stats["valid"] += 1
        articles.append((len(articles), art))
        topics.append({
            "title": art.get("title", ""),
            "content_type": art.get("content_type", ""),
            "_is_fixture": True,
            "_supply_layer": "一级·确定性·事件结果",
        })
        sent_keys.add(art.get("_event_result_key", ""))
        n += 1
        print(f"   🏆 事件结果稿已追加: {art['title'][:50]}")
    return n


def _add_event_angle_articles(*, articles, topics, images_map, stats, added, cap,
                              date_str, batch_mode, topic_history, avoid_sigs,
                              match_data=None):
    """S 级事件的多切口编排（P0-2）：同一事件出 3 篇不同角度，返回新增篇数。

    为什么单独成函数：这段逻辑要能被单测，也要在 code review 时一眼看清
    「今天为什么同一个事件会出 3 篇」——埋在 4000 行 poc 里没人看得见。

    与「事件结果稿」的区别：
      - 结果稿是**取证**（谁获奖必须两家媒体对得上），一次事件只有一篇；
      - 多切口是**编排**（同一批已核实事实，换 3 个切口各写一篇）。

    四条硬约束（缺一不可，任一不满足就只是「本批不多切口」，不阻塞主流程）：
      1. 仅 ``level: S`` 事件（event_cluster.s_events 判定，A 级不算）；
      2. 事件必须有已核实 facts（没事实的多角度＝三个角度说三遍空话）；
      3. 占用批次配额 ``cap``，不额外超发（10 月超发的教训）；
      4. 同事件各篇标题句式/开头互不重复（event_cluster.distinct_enough）。
    """
    import event_cluster

    n = 0
    plan_log: list[dict] = []
    try:
        events = event_cluster.s_events(date_str)
    except Exception as e:
        print(f"   ⚠️ S 级事件识别异常（跳过，不影响发布）: {e}")
        return 0
    if not events:
        return 0
    if cap <= 0:
        print(f"   🎯 S 级事件 {len(events)} 个，但本批无配额（cap={cap}），不做多切口")
        return 0

    for ev in events:
        if added + n >= cap:
            break
        # 本事件当日已发/本批已生成的标题：用于避开已用角度 + 保证句式不撞
        sibling_titles: list[str] = []
        try:
            sibling_titles = [t.get("title", "") for t in topics
                              if event_cluster.event_key_of(t) == ev["event_key"]]
        except Exception:
            sibling_titles = []
        plan = event_cluster.plan_angles(ev, sibling_titles,
                                        max_angles=min(event_cluster.MAX_ANGLES_PER_EVENT,
                                                       cap - added - n))
        if not plan:
            print(f"   🎯 S 级事件「{ev['label']}」角度已用尽或事实不足，不再多切口")
            plan_log.append({"event": ev["label"], "planned": [], "reason": "角度已用尽/事实不足"})
            continue

        gen_titles: list[str] = []
        for p in plan:
            if added + n >= cap:
                break
            art = generate_node_angle_article(
                {**ev, **p}, date_str=date_str,
                recent_prefixes=(topic_history or {}).get("title_prefixes"),
                batch_mode=batch_mode, avoid_signatures=avoid_sigs,
                sibling_titles=sibling_titles + gen_titles)
            if not art:
                continue
            # 硬约束 4：同事件各篇标题句式/开头不得重复，撞了就丢这一篇重排
            chk = event_cluster.distinct_enough(gen_titles + [art.get("title", "")])
            if not chk["ok"]:
                print(f"   ⚠️ 多切口标题撞车（{chk['dups'] or chk['heads']}），丢弃本篇")
                degrade.note("多切口", f"{ev['label']}·{p['angle']} 标题与同事件其他篇撞车",
                             action="丢弃该角度，本批少发一篇（绝不改标题凑数）")
                continue
            # 首图也必须错开：同事件三篇用同一张图，读者一眼看出来是同一篇
            img_topic = _img_topic({
                "title": art.get("title", ""),
                "keywords_cn": [ev["label"], p["angle"]] + list(art.get("keywords_cn") or [])[:2],
                "keywords": ["football", ev["node_id"] or "event"],
            }, ev, p, art, match_data=match_data)
            images_map[len(articles)] = search_images(img_topic, count=3)
            art["_batch_name"] = batch_cfg_name(batch_mode)
            stats["generated"] += 1
            stats["valid"] += 1
            warn_if_low_info_increment(art)
            articles.append((len(articles), art))
            topics.append({
                "title": art.get("title", ""),
                "content_type": art.get("content_type", ""),
                "_is_fixture": True,
                "_supply_layer": "一级·确定性·事件多切口",
                "node_id": ev["node_id"],
                "_event_key": ev["event_key"],
            })
            gen_titles.append(art.get("title", ""))
            n += 1
            print(f"   🎯 多切口已追加[{p['angle']}]: {art['title'][:46]}")
        plan_log.append({"event": ev["label"], "event_key": ev["event_key"],
                         "planned": [p["angle"] for p in plan], "generated": len(gen_titles)})

    if plan_log:
        try:
            event_cluster.audit({"generated_at": datetime.now().isoformat(timespec="seconds"),
                                 "date": date_str, "cap": cap, "added": n,
                                 "events": plan_log})
        except Exception:
            pass
    return n


def batch_cfg_name(batch_mode):
    """批次显示名（供留痕字段用；取不到就原样返回 batch_mode）。"""
    try:
        return (BATCH_CONFIG.get(batch_mode) or {}).get("name", batch_mode)
    except Exception:
        return batch_mode


def _build_fixture_fact_card(facts):
    """事实层：把积分榜/射手榜/站位组装成 LLM 唯一可引用的事实卡（中文）。"""
    lines = [
        f"赛事：{facts.get('competition', '')}",
        f"开赛（北京时间）：{facts.get('kickoff_cst', '')}",
        f"对阵：{facts.get('home_zh', '')} vs {facts.get('away_zh', '')}",
        f"认知度组合：{facts.get('awareness_pair', '')}",
        f"核心冲突点：{facts.get('conflict', '')}",
    ]
    standings = facts.get("standings") or []
    if standings:
        lines.append("\n积分榜（前5）：")
        for r in standings[:5]:
            lines.append(f"  {r['position']}. {r['team_zh']} {r['points']}分（净胜球{r['gd']}）")
    hs, aw = facts.get("home_standing"), facts.get("away_standing")
    if hs or aw:
        lines.append("\n两队站位：")
        if hs:
            lines.append(f"  {facts['home_zh']}：第{hs['position']}位 {hs['points']}分 净胜球{hs['gd']}")
        if aw:
            lines.append(f"  {facts['away_zh']}：第{aw['position']}位 {aw['points']}分 净胜球{aw['gd']}")
    scorers = facts.get("scorers") or []
    if scorers:
        lines.append("\n射手榜（前5）：")
        for s in scorers[:5]:
            lines.append(f"  {s['player_zh']}（{s['team_zh']}）{s['goals']}球")
    hts, ats = facts.get("home_top_scorer"), facts.get("away_top_scorer")
    if hts or ats:
        lines.append("\n两队射手王：")
        if hts:
            lines.append(f"  {facts['home_zh']}：{hts['player_zh']} {hts['goals']}球")
        if ats:
            lines.append(f"  {facts['away_zh']}：{ats['player_zh']} {ats['goals']}球")
    if not standings and not scorers:
        lines.append("\n（注：积分榜/射手榜接口暂不可用，仅基于赛程与认知度冲突点创作，禁止编造数据）")
    return "\n".join(lines)


def _build_recap_fact_card(topic):
    """隔夜战报事实卡：比分 / 半场 / 进球明细，全部来自 football-data 原值。

    **比分口径唯一**：卡里写「主队 2 - 1 客队」这一种顺序（football-data 的
    score.fullTime.home/away），下游校验（_extract_scores / _score_mentioned）
    已统一支持「2-1」「2比1」「2：1」等写法，但方向必须与卡一致。
    """
    # score 同名字段撞车：选题里是排序分（int），事实卡里才是比分 dict。
    # 不是 dict 一律当缺失（-1/None 口径一致），绝不用排序分冒充比分。
    sc = topic.get("score")
    sc = sc if isinstance(sc, dict) else {}
    hg, ag = sc.get("home"), sc.get("away")
    lines = [
        f"赛事：{topic.get('competition', '')}",
        f"比赛（北京时间）：{topic.get('kickoff_cst', '')} 开球",
        f"对阵：{topic.get('home_zh', '')}（主队） vs {topic.get('away_zh', '')}（客队）",
        "",
        f"★ 最终比分：{topic.get('home_zh', '')} {hg} - {ag} {topic.get('away_zh', '')}",
    ]
    ht_h, ht_a = sc.get("ht_home"), sc.get("ht_away")
    if ht_h is not None and ht_a is not None:
        lines.append(f"半场比分：{topic.get('home_zh', '')} {ht_h} - {ht_a} {topic.get('away_zh', '')}")
    else:
        lines.append("半场比分：接口未提供（不得自行编造）")
    if topic.get("winner_zh"):
        lines.append(f"结果：{topic['winner_zh']}取胜，净胜 {topic.get('goal_diff')} 球")
    else:
        lines.append("结果：双方打平")

    goals = topic.get("goals") or []
    if goals:
        lines.append("")
        lines.append("进球明细（按发生顺序，全部为接口原值）：")
        for g in goals:
            minute = g.get("minute")
            inj = g.get("injury_time")
            mtxt = f"第 {minute} 分钟" if minute is not None else "补时阶段"
            if inj:
                mtxt = f"第 {minute}+{inj} 分钟"
            kind = {"OWN": "乌龙球", "PENALTY": "点球"}.get(g.get("type"), "")
            name = g.get("scorer_zh") or ""
            if not g.get("has_zh_name"):
                # 无中文译名：原样给出，并在共享提示里要求正文照抄，禁止自行音译
                lines.append(f"  {mtxt} {name}（{g.get('team_zh', '')}）{kind}"
                             f"  ← 该球员无中文译名，正文请照抄此原文写法")
                continue
            lines.append(f"  {mtxt} {name}（{g.get('team_zh', '')}）{kind}")
    else:
        lines.append("")
        lines.append("进球明细：接口未提供（只能写比分与走势，不得虚构进球者）")
    lines.append("")
    lines.append("数据来源：football-data.org v4（赛果接口）")
    return "\n".join(lines)


def score_fixture_title(topic, title, batch_mode="auto", *, recent_titles=None):
    """管道内规则评分器（计划 5.1/7.2）：及格线 60 分，低于阈值打回重生成。

    评分维度（计划 5.1：字数、板块、时段 —— 只判格式合规，不作择优漏斗）：
      - 字数 25 分：26~30 字达标；22~34 字给 18；其余 0（计划 3.3：字数落在 26 至 30 字）。
      - 过程锚点 30 分：命中 title_features 的 15 类过程锚点给满分；无锚点但含具体数字给 12。
        **不设必要条件**——头部 4.2 万阅读爆款没有锚点（「11战仅2胜」是战绩不是过程），
        按必要条件判会误杀整类战绩型标题。
      - 具体对阵 25 分：标题含主客队双方各 25；含一方 15；否则 0。
      - 板块保底 15 分：赛程确定性选题默认给到（避免误杀）。
    疑问收尾不再计分（原为 30 分，权重最高的一维）：2026-11-01 对标显示那是我方
    85.5% 标题变成「他到底图个啥」空问的直接成因，头部只占 0%~20%。
    ``recent_titles`` 给出时启用疑问收尾限额（title_gate，14 天 ≤2 篇），超限即 0 分。
    返回 (score 0~100, reasons)。
    """
    t = (title or "").strip()
    n = len(t)
    reasons = []
    score = 0

    # P0-1 疑问收尾限额（先判，命中即 0 分打回，不吃后续加分）
    _tg = title_gate.check(t, recent_titles)
    if not _tg["ok"]:
        return 0, [_tg["reason"], _tg["hint"]]

    # P0-1 三要素硬闸门（同 score_title_plan；口径唯一在 title_elements）
    _tel = title_elements.check(t)
    if not _tel["ok"]:
        return 0, ["[三要素] " + _tel["hint"]] + ["[三要素] " + d for d in _tel["detail"]]

    if 26 <= n <= 30:
        score += 25; reasons.append("字数达标")
    elif 22 <= n <= 34:
        score += 18; reasons.append(f"字数略偏({n})")
    else:
        reasons.append(f"字数偏差({n})")

    # 过程锚点（P0-1 新增，替代原「疑问收尾 30 分」的位置）
    _kinds = title_gate.anchor_kinds(t)
    if _kinds:
        score += 30; reasons.append(f"过程锚点：{'、'.join(_kinds)}")
    elif re.search(r"\d", t):
        score += 12; reasons.append("无锚点但含具体数字")
    else:
        reasons.append("无过程锚点(建议写第几分钟/连进几球/谁被换下)")

    home, away = topic.get("home_zh", ""), topic.get("away_zh", "")
    if home and home in t and away and away in t:
        score += 25; reasons.append("含主客队")
    elif (home and home in t) or (away and away in t):
        score += 15; reasons.append("含一方队名")
    else:
        reasons.append("未含对阵队名")
    score += 15; reasons.append("板块保底")


    # R11 数据结论：标题正向规则（确定性供给同口径；主客队名已知即视为「具体」）
    _tp = title_positive.evaluate(
        t,
        known_teams={x for x in (topic.get("home_zh", ""), topic.get("away_zh", "")) if x},
        has_specific=bool(topic.get("home_zh", "") and topic.get("home_zh", "") in t)
                     or bool(topic.get("away_zh", "") and topic.get("away_zh", "") in t),
    )
    if not _tp["degraded"]:
        score += _tp["bonus"]
        reasons.extend(_tp["reasons"])

    return min(100, score), reasons


def _swap_to_template_title(topic, article, current, recent, batch_mode="auto"):
    """结构违规的最后一招：换成本地模板标题（只换标题、正文不动、不花额度）。

    只对「疑问收尾超限 / 无过程锚点空问式」这类**结构违规**生效。分数不够不换——
    那是内容信息量的问题，换个标题治不好，只会让标题和正文脱节。
    返回 (title, score, reasons)；拼不出候选返回 None，调用方据此保留原稿。
    """
    if not current or title_gate.check(current, recent)["ok"]:
        return None
    for cand in title_brief.candidates(topic):
        if not (title_gate.check(cand, recent)["ok"] and title_elements.check(cand)["ok"]):
            continue
        article["original_title"] = current
        article["title"] = cand
        article["_title_fallback"] = "gate"
        degrade.note("标题结构兜底", "疑问收尾超限/结构违规，换机械模板",
                     action="只换标题，正文不动")
        s, r = score_fixture_title(topic, cand, batch_mode, recent_titles=recent)
        return cand, s, r
    return None


def ensure_fixture_title(topic, article, date_str="", *, batch_mode="auto"):
    """确定性/战报/结果稿共用的标题处理：算分 → 不过 60 就先只重写标题再复算。

    返回 (title, score, reasons)。**不改变失败处理策略**——是否打回、兜底还是丢弃，
    仍由各调用方自己的 attempt 循环决定；这里只负责「尽量在不重跑正文的前提下把标题修好」。
    正文（content）一律不动。
    """
    recent = recent_titles_for_gate(date_str or "")
    title = (article or {}).get("title", "") or ""
    # 三条路径（确定性供给/战报/结果稿/多切口）都要经过这里，所以这里的 try/except
    # 比分枝调用更关键：一个评分函数的 bug 会顺着这条公共路径把当批大部分稿子带走。
    try:
        score, reasons = score_fixture_title(topic, title, batch_mode, recent_titles=recent)
    except Exception as e:
        _unjudged(e, "战报标题评分")
        return title, -1, [f"[未判定] 标题评分异常：{type(e).__name__}"]
    if score >= 60:
        # 锚点重拟（2026-11-16 改动点 4）：分数够了但没写过程、而素材里有过程 →
        # 只重写一次标题；拿不到带锚点的结果就保留原题（不丢稿、不编数字）。
        _at = repick_for_anchor(topic, article, date_str or "", recent_titles=recent)
        if _at:
            article["title"] = _at
            article["_anchor_repick"] = True
            try:
                _s2, _r2 = score_fixture_title(topic, _at, batch_mode, recent_titles=recent)
                return _at, _s2, _r2
            except Exception as e:
                _unjudged(e, "锚点重拟复评")
                return _at, score, reasons
        return title, score, reasons
    try:
        new = repick_title(topic, article, reasons, date_str or "", recent_titles=recent)
    except Exception as e:
        # 重拟崩了只影响「增量」：保住原标题，继续走本地模板兜底
        _unjudged(e, "战报标题重拟")
        new = ""
    if not new:
        # 重拟失败（LLM 不可用 / 返回空）时不能直接放行：原题若是疑问收尾超限，
        # 放行就等于限额从未存在。先试本地模板，再退回原题。
        return (_swap_to_template_title(topic, article, title, recent, batch_mode)
                or (title, score, reasons))
    article["title"] = new
    try:
        score2, reasons2 = score_fixture_title(topic, new, batch_mode, recent_titles=recent)
    except Exception as e:
        _unjudged(e, "战报复评")
        return new, -1, [f"[未判定] 标题复评异常：{type(e).__name__}"]
    if score2 >= 60:
        return new, score2, reasons2
    # 「重试几次不过就兜底放行」是个真实的口子：11-04 那篇
    # 「大罗VS C罗巅峰数据对决，谁才是真正的锋线之王？」就是从这类放行里漏出去的——
    # 它不是分数不够，是结构违规（疑问收尾超限）。这类不该放行，而是换一个陈述式模板标题。
    return (_swap_to_template_title(topic, article, new, recent, batch_mode)
            or (new, score2, reasons2))


def generate_fixture_article(topic, facts, date_str=None, recent_prefixes=None, topic_history=None, batch_mode="auto", avoid_signatures=None):
    """确定性供给文章：基于赛程冲突点 + 积分榜/射手榜事实层，由 LLM 生成表达层。

    事实层/表达层隔离：LLM 只能基于下方事实卡表达，禁止编造任何具体数据
    （比分、转会、伤病等卡外信息）。失败返回 None（非阻断）。
    """
    if not topic:
        return None
    content_type = _fixture_content_type(topic)
    fact_card = _build_fixture_fact_card(facts)

    prefix_hint = ""
    if recent_prefixes:
        sample = list(recent_prefixes)[:12]
        prefix_hint = (
            "\n⚠️ 标题防重铁律：\n"
            f"- 禁止任何固定栏目前缀/模板（尤其『老六前瞻：』『赛前分析：』这类每天重复的）。\n"
            f"- 近7天已用过的标题开头（前6字）不可再用：{sample}\n"
            "- 标题必须全新、独立，用具体对阵/看点开头；赛程类选题严禁写『XX前瞻』做标题"
            "（可用战术/数据/人物角度）。\n"
        )

    angle_type = topic.get("angle_type", "")
    # 角度指引按**建议栏目**取。此前按 angle_type 取，而 angle_type 取值是「强强对话/强弱反差」
    # 等分型名、与「战术榜单/数据对照/人物故事」这套键对不上 → 指引恒走兜底分支，
    # R11「写人 > 写事」的人视角要求实际从未生效（建议3 顺带修）。
    column_key = topic.get("suggested_column") or ""
    angle_guidance = {
        "战术榜单": "从战术层面拆解这场较量的胜负手，但**落点在人的选择**"
                    "（主帅怎么排、谁先变阵、球员怎么执行），用生活类比解释一个反常识发现。",
        "数据对照": "用数据对比呈现两队的境遇落差，每个数据点配一句毒舌点评，"
                    "最后把落差归结到**具体的人**身上。",
        "人物故事": "聚焦弱势一方（或弱侧）的主帅/关键球员故事，写他的处境与变数，"
                    "有人味、有细节、少评论多展示。",
    }.get(column_key or angle_type, "围绕核心冲突点做有态度的分析，落点在人的处境。")
    # 人视角叙事要求（R11「写人 > 写事」）——由 fixture_library.ANGLE_RULES 随选题下发
    person_hint = topic.get("angle_hint", "") or "落点在人的处境（主帅/核心球员），不写成纯对阵分析。"

    prompt = f"""你是头条号足球博主"球评人老六"，10万粉丝，犀利、有数据感、不骑墙。

今天要写一篇「赛程确定性选题」——不是赛果复盘，而是基于即将到来的比赛，从冲突点出发做战术/数据/人物分析。

## 事实卡（唯一事实来源，严禁编造卡外数据）
{fact_card}

{title_brief.brief_text(topic, facts)}

## 选题角度
类型：{angle_type}（建议栏目：{topic.get('suggested_column', '')}）
核心冲突：{topic.get('conflict', '')}
写法指引：{angle_guidance}
人视角要求（R11：写人 > 写事，同线索点击差 3-10 倍）：{person_hint}

## 内容参照层（计划 13.3：只抄方法论，不抄选题）
{content_reference.exclusion_guidance()}
- 可参照的方法论（借方法、不搬选题）：标题内携带信源（如「罗马诺：」）、
  信源+动作+数字/人名的信息结构、话题时效判断、固定栏目形态。

今天是 {date_str or '今日'}，比赛在北京时间 {topic.get('kickoff_cst', '')} 开球。
{prefix_hint}
写作硬规则（严格按计划 v1.0 第三章/第五章/第七章）：
1. 标题（2026-11-04 三要素口径，已覆盖旧的「疑问收尾」与「过程锚点」公式）：
   **先从上方「标题素材」里挑 1 个数字 + 1 个专名（有对照再加 1 个），再组句**；
   三项至少落地 2 项且必须含专名，否则会被闸门打回重写。
   - 数字：比分、积分、排名、轮次、出场数、进球数（只能取素材里的）；
   - 对比：A 分 vs B 分、近 N 轮 X 胜、第 3 掉到第 9、净胜球差距；
   - 专名：球队/球员/教练/赛事，**不要用「豪门/劲旅/这支球队」代称**。
   字数严格落在 26~30 字（含标点）。**不要以疑问句收尾**：近 14 天「？/吗/呢」收尾限额仅 2 篇。
   **严禁写成「A队 vs B队」的对阵前瞻或纯战术罗列**——同一条赛程线索「写人」比「写事」
   高 3-10 倍点击；把镜头对准主帅/核心球员的处境与选择，而不是两队的强弱对比。
   严禁『XX前瞻』『赛前分析』等模板化标题（赛事前瞻已停发，计划 7.1 验收：前瞻体占比为零）。
2. 所有数据只能来自上方事实卡；卡里没有的（具体比分、转会、伤病、历史交锋、合同金额）一律不写，宁可不提也不编造。
3. 语气像老球迷喝酒聊天，有明确立场和情绪，不套模板。
4. 内容类型：{content_type}（选题已定型，正文写法要贴合这一型，**不许改类型**）；
   发布板块：{topic.get('板块', '')}。类型与板块是两个轴，不要混用。
5. 文末必须包含两类固定内容：
   (a) 互动钩子，引评论区讨论；
   (b) 一段「老六视角」——基于上述事实卡给出的独立判断（只做判断、不编造任何卡外数据），
       既是计划 4.2 要求的「基于事实的独立判断」（满足实质人工介入判定、形成账号人设），
       也体现计划 13.5「观点增量」差异化方向。
6. 文末另须显式标注（计划 4.1 失实表述对策、4.2 反向利好）：
   「⚠️ 本文由 AI 生成，数据来源：football-data.org / 聚合数据，赛程与数据以官方为准；文中观点为基于公开数据的独立分析，仅供参考。」

输出纯JSON:
{{"title": "标题(26-30字，具体人名/对阵+过程锚点+数字或感叹，禁止以疑问句收尾)", "content": "Markdown正文(含##小标题，600-900字，结尾含老六视角与AI生成标注)", "summary": "50字摘要", "keywords": ["英文关键词"], "keywords_cn": ["中文关键词"], "golden_lines": ["金句1", "金句2"], "interaction_type": "判断式/预测式/反驳式/共鸣式", "interaction_bait": "互动问题", "content_type": "{content_type}"}}
只输出JSON。"""

    messages = [
        {"role": "system", "content": "你是头条号足球博主'球评人老六'，犀利、有数据感。事实层/表达层隔离：只基于给定事实卡表达，不编造任何卡外数据。标题必须自然不套模板。只输出JSON。"},
        {"role": "user", "content": prompt}
    ]

    for attempt in range(3):
        try:
            article, _model = call_llm_json(messages, LLM_JSON_CANDIDATES,
                                            temperature=0.7, max_tokens=4096)
            if not isinstance(article, dict) or not article.get("title"):
                if attempt < 2:
                    print(f"   ⚠️ 确定性供给解析失败 (attempt {attempt + 1}/3)，重试...")
                    continue
                return None
            content = article.get("content", "")
            if len(content) < 200:
                if attempt < 2:
                    print(f"   ⚠️ 确定性供给正文仅{len(content)}字 (attempt {attempt + 1}/3)")
                    continue
                return None
            title = (article.get("title", "") or "").strip()
            # 句式闸门（P0-3）：近 14 天某句式已满额 → 不许再写同款。
            # 源头已改成「每型 3 条模板按日轮换」，这里再兜一层出口检查：
            # 模型仍可能自己收敛回「主帅压力体」，那种标题读者一眼就腻。
            _sig = template_gate.signature_of(title)
            if _sig and avoid_signatures and _sig in avoid_signatures:
                if attempt < 2:
                    print(f"   ⚠️ 确定性供给标题命中已满句式「{_sig}」（14天≥"
                          f"{template_gate.MAX_PER_SIGNATURE}篇），重生成 (attempt {attempt + 1}/3)...")
                    continue
                degrade.note("标题句式满额", f"{_sig} 已用满 {template_gate.MAX_PER_SIGNATURE} 篇",
                             action="兜底放行，记入待复盘（不阻塞发布）")
            # 评分器及格线（计划 5.1/7.2）：低于 60 分打回重生成，最多两次（attempt 0,1 重试，第 3 次兜底放行）
            title, s_score, s_reasons = ensure_fixture_title(topic, article, date_str,
                                                             batch_mode=batch_mode)
            if s_score != -1 and s_score < 60:   # -1 = 未判定，不当作不合格
                if attempt < 2:
                    print(f"   ⚠️ 确定性供给标题评分 {s_score} 未过及格线(60) [{','.join(s_reasons)}] (attempt {attempt + 1}/3)，重生成...")
                    continue
                print(f"   ⚠️ 确定性供给标题评分 {s_score} 仍不过，兜底放行（不阻塞发布）")
            if recent_prefixes and title[:6] in recent_prefixes:
                if attempt < 2:
                    print(f"   ⚠️ 确定性供给标题前缀复读「{title[:6]}」，重试 (attempt {attempt + 1}/3)...")
                    continue
                stripped = title[6:].lstrip("：:，, -—").strip("：:，, -— ")
                title = stripped or title
            # 互动引导硬校验（R11 建议5 / 计划 13.5）：缺关注/互动引导 → 打回重写；
            # 最后一轮仍缺则放行，交由保存侧模板兜底注入
            _ib = check_interaction_bait(article)
            if not _ib["ok"]:
                if attempt < 2:
                    print(f"   ⚠️ 确定性供给互动引导未达标（缺 {'、'.join(_ib['missing'])}）"
                          f"(attempt {attempt + 1}/3)，重生成...")
                    continue
                degrade.note("互动引导未达标", f"缺 {'、'.join(_ib['missing'])}",
                             action="保存侧模板兜底注入（不丢弃成稿）")
            article["title"] = title
            note_generated_title(title)
            article["content_type"] = content_type
            article["板块"] = topic.get("板块", content_type)
            article["_is_fixture"] = True
            src = ("聚合数据 juhe.cn (中超赛程)" if topic.get("competition") == "中超"
                   else "football-data.org/v4 (赛程/积分榜/射手榜)")
            article["sources_used"] = [src]
            article["topic_id"] = topic.get("topic_id", "")
            print(f"   ✅ 确定性供给生成成功(score={s_score}): {article['title'][:50]} ({len(content)}字)")
            return article
        except Exception as e:
            if attempt < 2:
                print(f"   ⚠️ 确定性供给生成异常 (attempt {attempt + 1}/3): {e}")
                continue
            print(f"   ❌ 确定性供给生成失败: {e}")
            return None


def generate_recap_article(topic, date_str=None, recent_prefixes=None, batch_mode="auto",
                           avoid_signatures=None):
    """隔夜战报：已完赛赛果 → 赛后复盘稿（二级·突发，P0-1）。

    与 generate_fixture_article 的根本区别：
      - fixture 是**赛前**（未开赛，讲「会发生什么」），事实层只有积分榜/射手榜；
      - recap 是**赛后**（已完赛，讲「为什么是这个结果」），事实层有确切比分与进球。
    两者共用配额与评分器，但提示词、事实卡、板块都不同，不能合并。

    事实层/表达层隔离：比分、半场、进球者、进球时间只能来自事实卡；
    卡里没有的（控球率、射门数、伤停、红黄牌、教练发言）一律不写。
    """
    if not topic:
        return None
    sc = topic.get("score")
    sc = sc if isinstance(sc, dict) else {}
    if sc.get("home") is None or sc.get("away") is None:
        print("   ⚠️ 战报选题缺比分，跳过（不用 0 冒充）")
        return None
    content_type = topic.get("板块") or "战术榜单"
    fact_card = _build_recap_fact_card(topic)

    prefix_hint = ""
    if recent_prefixes:
        sample = list(recent_prefixes)[:12]
        prefix_hint = (
            "\n⚠️ 标题防重铁律：\n"
            f"- 近7天已用过的标题开头（前6字）不可再用：{sample}\n"
            "- 特别注意：本报近期赛前稿大量使用「XX主帅这场压力/输不起/没想到XX主帅」句式，"
            "战报**一律不得**再用这类句式开头（同一句式 14 天内最多 2 篇）。\n"
        )

    prompt = f"""你是头条号足球博主"球评人老六"，10万粉丝，犀利、有数据感、不骑墙。

今天要写一篇**赛后复盘**——比赛已经踢完了，读者要的是「为什么会是这个结果」，
而不是赛前预测、也不是流水账式复述进球过程。

## 事实卡（唯一事实来源，严禁编造卡外数据）
{fact_card}

{_title_block(topic)}

## 选题角度
核心：{topic.get('conflict', '')}
角度要求：{topic.get('angle_hint', '')}

## 内容参照层（计划 13.3：只抄方法论，不抄选题）
{content_reference.exclusion_guidance()}

比赛在北京时间 {topic.get('kickoff_cst', '')} 开球，今晨已经结束。
{prefix_hint}
写作硬规则（严格按计划 v1.0 第三章/第五章/第七章）：
1. 标题（2026-11-04 三要素口径）：**不以比分或赛果词开场**——R11 回测（869 条真实导出）
   里比分/赛果式标题 CTR 仅 0.49%、0 爆款；但**数字不能少**，改用「过程数字」：
   第 87 分钟、半场 0-2、近 7 轮 6 负、赛季第 12 球、替补登场 3 分钟就破门。
   组句顺序：**先定「谁 + 哪个数字」，再写句子**，另加一处对比（半场 0-2 vs 终场 3-2 /
   近 7 轮 6 负 / 主队 22 分对客队 19 分）；专名（球员/球队/教练）必须有，
   **不许用「豪门/劲旅/这支球队」代称**。26~30 字（含标点）。
   **不要以疑问句收尾**（近 14 天「？/吗/呢」收尾限额 2 篇，超限即打回）；
   要设问就放中段。比分的交代放到正文第一段。
   禁止「XX前瞻」「赛后分析」「复盘：」这类模板前缀，禁止与近期赛前稿同句式。
2. 比分唯一口径：全文出现比分时必须与事实卡「最终比分」完全一致（主队在前、客队在后）。
   可写「2-1」，也可写「2比1」，但**方向和数字不得改动**，不得出现第二个互相矛盾的比分。
3. 进球信息只写事实卡列出的（分钟、球员、所属球队、点球/乌龙属性）；卡里没有的
   控球率、射门数、传球成功率、红黄牌、伤停、教练发言一律不写。
   球员名严格照抄事实卡写法（含标注为「无中文译名」的拉丁字母原名，禁止自行音译）。
4. 复盘要落到**人的选择**：谁换上了谁、谁在第几个球前后改变了踢法、谁承担了后果。
   不要逐分钟复述进球，要解释「这个比分是怎么被做出来的」。
5. 语气像老球迷喝酒聊天，有明确立场和情绪，不套模板；可对结果下判断、可批评。
6. 依板块落栏：{content_type}（计划 6.2 板块：转会动态／人物故事／中国足球／战术榜单）。
   **战报归「战术榜单」，不要写成人物故事**——本篇的价值是「结果为什么这样」，不是某人的生平。
7. 文末必须包含两类固定内容：
   (a) 互动钩子，引评论区讨论；
   (b) 一段「老六视角」——基于上述事实卡给出的独立判断（只做判断、不编造任何卡外数据）。
8. 文末另须显式标注（计划 4.1 失实表述对策、4.2 反向利好）：
   「⚠️ 本文由 AI 生成，数据来源：football-data.org，赛果与数据以官方为准；文中观点为基于公开数据的独立分析，仅供参考。」

输出纯JSON:
{{"title": "标题(26-30字，赛果反差+具体的人+过程锚点，禁止以疑问句收尾)", "content": "Markdown正文(含##小标题，600-900字，结尾含老六视角与AI生成标注)", "summary": "50字摘要", "keywords": ["英文关键词"], "keywords_cn": ["中文关键词"], "golden_lines": ["金句1", "金句2"], "interaction_type": "判断式/预测式/反驳式/共鸣式", "interaction_bait": "互动问题", "content_type": "{content_type}"}}
只输出JSON。"""

    messages = [
        {"role": "system", "content": "你是头条号足球博主'球评人老六'，犀利、有数据感。事实层/表达层隔离：只基于给定事实卡表达，比分与进球不得编造或改动。标题必须自然不套模板。只输出JSON。"},
        {"role": "user", "content": prompt}
    ]

    for attempt in range(3):
        try:
            article, _model = call_llm_json(messages, LLM_JSON_CANDIDATES,
                                            temperature=0.7, max_tokens=4096)
            if not isinstance(article, dict) or not article.get("title"):
                if attempt < 2:
                    print(f"   ⚠️ 战报解析失败 (attempt {attempt + 1}/3)，重试...")
                    continue
                return None
            content = article.get("content", "")
            if len(content) < 200:
                if attempt < 2:
                    print(f"   ⚠️ 战报正文仅{len(content)}字 (attempt {attempt + 1}/3)")
                    continue
                return None
            title = (article.get("title", "") or "").strip()

            # 句式闸门（P0-3）：赛前稿已经把「主帅压力体」写满了，战报绝不能接着写
            _sig = template_gate.signature_of(title)
            if _sig and avoid_signatures and _sig in avoid_signatures:
                if attempt < 2:
                    print(f"   ⚠️ 战报标题命中已满句式「{_sig}」，重生成 (attempt {attempt + 1}/3)...")
                    continue
                degrade.note("战报标题句式满额", f"{_sig} 已用满",
                             action="兜底放行，记入待复盘")

            # R11 硬数据：比分/赛果式标题产量占 23.9%、CTR 仅 0.49%、0 爆款。
            # 战报是最容易滑回这种形态的体裁（「皇马2-1巴萨」最顺手），
            # 故标题出现比分一律打回——比分放正文第一段，标题写人。
            if _extract_scores(title):
                if attempt < 2:
                    print(f"   ⚠️ 战报标题含比分（R11：比分式标题 0 爆款），重生成 "
                          f"(attempt {attempt + 1}/3)...")
                    continue
                degrade.note("战报标题含比分", f"「{title[:20]}」",
                             action="兜底放行，但记入待复盘（R11 口径：比分式标题 CTR 0.49%）")

            # 比分一致性硬校验：正文里出现的比分只能是「本场全场比分」或「本场半场比分」
            # （各自允许主客颠倒写法）。挡住三类事故：① 把 2-1 写成 3-1（编造）；
            # ② 编造历史交锋比分；③ 编造单场进球数。宁缺勿错——战报的核心事实就是比分。
            # 半场比分必须在白名单里：事实卡给了它，正文必然会写「半场 1-0」，
            # 只允许全场比分会把它当卡外数据打回，等于自己给自己制造熔断。
            hg, ag = int(sc["home"]), int(sc["away"])
            _allowed_scores = {(hg, ag), (ag, hg)}
            if sc.get("ht_home") is not None and sc.get("ht_away") is not None:
                _th, _ta = int(sc["ht_home"]), int(sc["ht_away"])
                _allowed_scores |= {(_th, _ta), (_ta, _th)}
            bad_scores = [s for s in _extract_scores(title + "\n" + content)
                          if s not in _allowed_scores]
            if bad_scores:
                if attempt < 2:
                    print(f"   ⚠️ 战报出现卡外比分 {bad_scores}（本场 {hg}-{ag}），重生成 (attempt {attempt + 1}/3)")
                    continue
                print(f"   ❌ 战报仍出现卡外比分 {bad_scores}，丢弃（宁缺勿错）")
                return None

            title, s_score, s_reasons = ensure_fixture_title(topic, article, date_str,
                                                             batch_mode=batch_mode)
            if s_score != -1 and s_score < 60:   # -1 = 未判定，不当作不合格
                if attempt < 2:
                    print(f"   ⚠️ 战报标题评分 {s_score} 未过及格线(60) [{','.join(s_reasons)}]，重生成...")
                    continue
                print(f"   ⚠️ 战报标题评分 {s_score} 仍不过，兜底放行")
            if recent_prefixes and title[:6] in recent_prefixes:
                if attempt < 2:
                    print(f"   ⚠️ 战报标题前缀复读「{title[:6]}」，重试...")
                    continue
            _ib = check_interaction_bait(article)
            if not _ib["ok"]:
                if attempt < 2:
                    print(f"   ⚠️ 战报互动引导未达标（缺 {'、'.join(_ib['missing'])}），重生成...")
                    continue
                degrade.note("战报互动引导未达标", f"缺 {'、'.join(_ib['missing'])}",
                             action="保存侧模板兜底注入（不丢弃成稿）")

            article["title"] = title
            note_generated_title(title)
            article["content_type"] = content_type
            article["板块"] = content_type
            # 层级标签必须显式：供 supply_mix.classify 判定（显式标签优先）。
            # 战报是二级·突发（硬新闻），**不是**一级·确定性——若漏填会被
            # `_is_fixture` 推断成一级，一级每日预算与配比就全乱了。
            article["_supply_layer"] = "二级·突发"
            article["_is_recap"] = True
            article["_recap_match_id"] = topic.get("match_id")
            article["sources_used"] = ["football-data.org/v4 (赛果)"]
            article["topic_id"] = topic.get("topic_id", "")
            print(f"   ✅ 战报生成成功(score={s_score}): {article['title'][:50]} ({len(content)}字)")
            return article
        except Exception as e:
            if attempt < 2:
                print(f"   ⚠️ 战报生成异常 (attempt {attempt + 1}/3): {e}")
                continue
            print(f"   ❌ 战报生成失败: {e}")
            return None


def _build_event_result_fact_card(topic, verdict):
    """揭晓型事件的「结果稿」事实卡。

    两张皮必须分开写，因为它们的确信等级不同：
      - 【已揭晓结果】来自 ≥2 个独立站点的交叉验证（event_result.verify），
        姓名一个字都不许改；
      - 【背景数据】来自日历里人工多源核实过的事实，用来解释「为什么是他」。
        没有这块，结果稿只能写「XX 获奖了」，撑不住 600 字，模型就会开始编。
    """
    lines = ["【事件】", f"- {topic.get('node_label', '')}（揭晓 {topic.get('reveal_at', '')}）", ""]

    lines.append("【已揭晓结果】（多源交叉验证，姓名一字不得改动）")
    lines.append(f"- 获奖者：{verdict.get('winner', '')}")
    label = {"zhibo8": "直播吧", "dongqiudi": "懂球帝", "sina": "新浪体育", "netease": "网易体育"}
    for r in (verdict.get("kept") or [])[:4]:
        lines.append(f"  · {label.get(r.get('source'), r.get('source'))}"
                     f"（{r.get('published_at', '')}）《{r.get('title', '')}》")
    lines.append("- 以上仅为「谁获奖」这一条事实；**得票数、排名顺序、第二名是谁，"
                 "卡里没有，一律不得写**。")
    lines.append("")

    facts = [str(f).strip() for f in (topic.get("facts") or []) if str(f).strip()]
    if facts:
        lines.append("【背景数据】（人工多源核实；用于解释评选逻辑与竞争格局）")
        for f in facts:
            lines.append(f"- {f}")
        lines.append("")
    return "\n".join(lines)


def generate_event_result_article(topic, verdict, date_str=None, recent_prefixes=None,
                                  batch_mode="auto", avoid_signatures=None):
    """揭晓型事件结果稿（一次事件一篇，实时生成，**不能预生成**）。

    与赛前节点稿的区别：赛前稿讲「谁该拿」（悬念），结果稿讲「为什么是他、意味着什么」
    （判断）。事实来源也不同——获奖者在揭晓前根本不存在，只能靠 event_result
    现场多源取证，所以这条链路走不了 pregen 预生成。
    """
    if not topic or not verdict or not verdict.get("ok") or not verdict.get("winner"):
        return None
    winner = verdict["winner"]
    content_type = topic.get("板块") or "人物故事"
    fact_card = _build_event_result_fact_card(topic, verdict)

    prefix_hint = ""
    if recent_prefixes:
        sample = list(recent_prefixes)[:12]
        prefix_hint = f"\n⚠️ 标题防重：近7天已用过的开头（前6字）不可再用：{sample}\n"

    prompt = f"""你是头条号足球博主"球评人老六"，10万粉丝，犀利、有数据感、不骑墙。

{fact_card}

{_title_block(topic)}

## 这件事已经发生了
颁奖礼已经结束，结果已经公布。读者点进来要的是"为什么是他、这个结果说明了什么"，
**不是**再猜一遍谁会赢，也**不是**一份生平履历。

{prefix_hint}
写作硬规则：
1. 标题（三要素口径）：从**人**切入——他的处境、他这次赢下的是什么、这个结果为什么值得争。
   先定「谁 + 哪个数字（第几次获奖/多少票/多少球/多少岁）+ 什么对比（对手几票、与他上赛季
   相比）」再组句，至少落地 2 项且必含专名（获奖者姓名/球队/国家），不许用「这位老将」代称。
   26~30 字（含标点），**不要以疑问句收尾**（近 14 天「？/吗/呢」收尾限额 2 篇，
   超限即打回；要设问就放中段）。
   禁止「XX加冕」「官宣：」这类通报式前缀，禁止「谁该拿」「你看好谁」这类赛前句式
   （结果已经出了，再问就是装傻）。
2. 获奖者姓名严格照抄事实卡「已揭晓结果」，一个字都不能改、不能加译名。
3. **得票数、排名次序、第二名是谁、各洲记者的票数分布，事实卡没有，一律不得写。**
   这是结果稿最容易翻车的地方——最常见的编造就是"以 XXX 分之差险胜"。
4. 可以用「背景数据」里的数字（进球数、冠军数、决赛比分等），但必须原样引用，
   不得四舍五入、不得顺手加一个荣誉。背景数据之外的数字一律不写。
5. 要有判断和立场：这个结果符合评选逻辑吗？哪一类球员的处境被它改变了？
   不要写"实至名归"这种谁都能说的空话。
6. 依板块落栏：{content_type}。这是**有硬事实支撑**的人物稿，
   不是回忆录——每一段都要能落回具体数据或这个结果本身。
7. 文末必须包含：
   (a) 互动钩子，问一个只有看了结果才能吵起来的问题，别问"你觉得呢"；
   (b) 一段「老六视角」——基于事实卡的独立判断，只做判断、不编造卡外数据；
   (c) 显式标注：「⚠️ 本文由 AI 生成，开奖结果经多源交叉核实，数据以官方公布为准；文中观点为基于公开信息的独立分析，仅供参考。」

输出纯JSON:
{{"title": "标题(26-30字，人切入，禁止以疑问句收尾)", "content": "Markdown正文(含##小标题，600-900字)", "summary": "50字摘要", "keywords": ["英文关键词"], "keywords_cn": ["中文关键词"], "golden_lines": ["金句1", "金句2"], "interaction_type": "判断式/预测式/反驳式/共鸣式", "interaction_bait": "互动问题", "content_type": "{content_type}"}}
只输出JSON。"""

    messages = [
        {"role": "system", "content": "你是头条号足球博主'球评人老六'，犀利、有数据感。"
                                     "事实层/表达层隔离：获奖者姓名与所有数字只能来自事实卡，"
                                     "卡外数据一律不写。只输出JSON。"},
        {"role": "user", "content": prompt},
    ]

    for attempt in range(3):
        try:
            article, _model = call_llm_json(messages, LLM_JSON_CANDIDATES,
                                            temperature=0.7, max_tokens=4096)
            if not isinstance(article, dict) or not article.get("title"):
                if attempt < 2:
                    print(f"   ⚠️ 结果稿解析失败 (attempt {attempt+1}/3)，重试...")
                    continue
                return None
            content = article.get("content", "") or ""
            if len(content) < 200:
                if attempt < 2:
                    print(f"   ⚠️ 结果稿正文仅{len(content)}字 (attempt {attempt+1}/3)")
                    continue
                return None
            title = (article.get("title", "") or "").strip()

            # 硬校验：正文必须点名获奖者。名字没进正文，说明模型换了说法或另指他人，
            # 结果稿的核心事实就丢了 —— 一条都不许放行。
            if winner not in (title + content):
                if attempt < 2:
                    print(f"   ⚠️ 结果稿正文未出现获奖者「{winner}」，重生成 (attempt {attempt+1}/3)")
                    continue
                print(f"   ❌ 结果稿仍未点名「{winner}」，丢弃（宁缺勿错）")
                return None

            # 赛前句式闸门：结果已出还问「谁该拿」＝装傻，且与今晨赛前稿撞车
            _sig = template_gate.signature_of(title)
            if _sig and avoid_signatures and _sig in avoid_signatures:
                if attempt < 2:
                    print(f"   ⚠️ 结果稿标题命中已满句式「{_sig}」，重生成...")
                    continue
                degrade.note("结果稿标题句式满额", _sig, action="兜底放行，记入待复盘")

            title, s_score, s_reasons = ensure_fixture_title(topic, article, date_str,
                                                             batch_mode=batch_mode)
            if s_score != -1 and s_score < 60:   # -1 = 未判定，不当作不合格
                if attempt < 2:
                    print(f"   ⚠️ 结果稿标题评分 {s_score} 未过线 [{','.join(s_reasons)}]，重生成...")
                    continue
                print(f"   ⚠️ 结果稿标题评分 {s_score} 仍不过，兜底放行")

            _ib = check_interaction_bait(article)
            if not _ib["ok"]:
                if attempt < 2:
                    print(f"   ⚠️ 结果稿互动引导未达标（缺 {'、'.join(_ib['missing'])}），重生成...")
                    continue
                degrade.note("结果稿互动引导未达标", f"缺 {'、'.join(_ib['missing'])}",
                             action="保存侧模板兜底注入（不丢弃成稿）")

            article["title"] = title
            note_generated_title(title)
            article["content_type"] = content_type
            article["板块"] = content_type
            # 一级·确定性：事件节点属于可预期的日历类供给（与赛程/节点同档），
            # 但它**只在揭晓后**才成立，故同时打事件结果标记，供去重与验收识别。
            article["_supply_layer"] = "一级·确定性·事件结果"
            article["_is_event_result"] = True
            article["_event_result_key"] = f"{topic.get('node_id')}|{winner}"
            article["_event_winner"] = winner
            article["_event_sources"] = [r.get("url", "") for r in (verdict.get("kept") or [])]
            article["sources_used"] = [f"{r.get('source')}（{r.get('published_at', '')}）"
                                       for r in (verdict.get("kept") or [])]
            article["topic_id"] = topic.get("topic_id", "")
            print(f"   ✅ 结果稿生成成功(score={s_score}): {title[:50]} ({len(content)}字)")
            return article
        except Exception as e:
            if attempt < 2:
                print(f"   ⚠️ 结果稿生成异常 (attempt {attempt+1}/3): {e}")
                continue
            print(f"   ❌ 结果稿生成失败: {e}")
            return None


def generate_node_angle_article(topic, date_str=None, recent_prefixes=None,
                                batch_mode="auto", avoid_signatures=None,
                                sibling_titles=None):
    """S 级事件的多切口稿（P0-2）：同一批已核实事实，按指定角度独立成一篇。

    事实边界（硬）：只用 ``topic['facts']``（season_calendar 里人工多源核实过的条目）
    与本题角度指令；卡外的数字、比分、引语一律不得出现。

    ``sibling_titles``：同事件已生成的兄弟篇标题。提示模型**不得复述**它们的角度，
    这是「多切口」不变成「同一篇写三遍」的关键——比事后去重更省额度。
    """
    if not topic:
        return None
    angle = topic.get("angle") or ""
    facts = [str(f).strip() for f in (topic.get("facts") or []) if str(f).strip()]
    if not angle or not facts:
        return None
    content_type = topic.get("column") or "战术榜单"
    hint = topic.get("angle_hint") or ""

    fact_lines = "\n".join(f"- {f}" for f in facts)
    siblings = [t for t in (sibling_titles or []) if (t or "").strip()]
    sibling_block = ""
    if siblings:
        sibling_block = (
            "\n## 同事件已发的其他角度（**严禁复述、严禁换个说法重写**）\n"
            + "\n".join(f"- {t}" for t in siblings[:5])
            + "\n每一篇只回答自己那个角度的问题，读者连着看不能觉得是同一篇。\n"
        )

    prefix_hint = ""
    if recent_prefixes:
        sample = list(recent_prefixes)[:12]
        prefix_hint = (f"\n⚠️ 近 7 天已用过的标题开头（前 6 字）不可再用：{sample}\n")

    prompt = f"""你是头条号足球博主"球评人老六"，10万粉丝，犀利、有数据感、不骑墙。

今天发生了一个大事件：{topic.get('label', '')}（{topic.get('node_date', '')}）。
我们要围绕它写**多篇不同切口**的稿子，你这一篇只负责「{angle}」这个角度。

## 事实卡（唯一事实来源，严禁编造卡外数据）
{fact_lines}
{sibling_block}
{_title_block(topic)}

## 你的角度：{angle}
{hint}

## 写作要求
1. 标题（三要素口径）：先定「具体的人/队 + 一个可核对数字（第几分钟/多少年/连输几场/多少球）
   + 一处对比」，至少落地 2 项且必含专名，再组句；26~30 字（含标点）。
   **不要以疑问句（？/吗/呢）收尾**——近 14 天这类收尾限额 2 篇，超限即打回；要设问放中段。
2. 全文只能使用上方事实卡里的信息；卡里没有的数字、比分、引语、时间点一律不写，
   宁可不提也不编造。观点可以鲜明，事实必须来自卡。
3. 正文 600~900 字，Markdown，含 2~3 个 ## 小标题，开头 2 句内进入角度，不要写导语式背景。
4. 只写这一个角度。别人已写的角度（见上）不要复述，也不要写「全景式总结」。
5. 文末必须包含：
   (a) 一句引评论区讨论的互动引导（自然口语，不要模板腔）；
   (b) 一段「老六视角」——基于事实卡的独立判断。
6. 文末另须标注：「⚠️ 本文由 AI 生成，事实来源：见文中所引公开报道；观点仅供参考。」
{prefix_hint}
输出纯JSON:
{{"title": "标题(26-30字，过程锚点+具体的人，禁止疑问句收尾)", "content": "Markdown正文", "summary": "50字摘要", "keywords": ["英文关键词"], "keywords_cn": ["中文关键词"], "interaction_type": "判断式/预测式/反驳式/共鸣式", "interaction_bait": "互动问题", "content_type": "{content_type}"}}
只输出JSON。"""

    messages = [
        {"role": "system", "content": "你是体育评论作者，只基于给定事实卡写作，不编造卡外数据。只输出JSON。"},
        {"role": "user", "content": prompt},
    ]

    for attempt in range(3):
        try:
            article, _model = call_llm_json(messages, LLM_JSON_CANDIDATES,
                                            temperature=0.7, max_tokens=4096)
            if not isinstance(article, dict) or not article.get("title"):
                if attempt < 2:
                    continue
                return None
            content = article.get("content", "") or ""
            if len(content) < 200:
                if attempt < 2:
                    continue
                return None
            title = (article.get("title", "") or "").strip()

            _sig = template_gate.signature_of(title)
            if _sig and avoid_signatures and _sig in avoid_signatures:
                if attempt < 2:
                    print(f"   ⚠️ 多切口标题命中已满句式「{_sig}」，重生成...")
                    continue
                degrade.note("标题句式满额", f"{_sig} 已用满", action="兜底放行")

            title, s_score, s_reasons = ensure_fixture_title(
                {**topic, "home_zh": "", "away_zh": ""}, article, date_str,
                batch_mode=batch_mode)
            if s_score != -1 and s_score < 60:   # -1 = 未判定，不当作不合格
                if attempt < 2:
                    print(f"   ⚠️ 多切口标题评分 {s_score} 未过线 [{','.join(s_reasons)}]，重生成...")
                    continue
                print(f"   ⚠️ 多切口标题评分 {s_score} 仍不过，兜底放行")

            _ib = check_interaction_bait(article)
            if not _ib["ok"]:
                if attempt < 2:
                    continue
                degrade.note("多切口互动引导未达标", f"缺 {'、'.join(_ib['missing'])}",
                             action="保存侧模板兜底注入（不丢弃成稿）")

            article["title"] = title
            note_generated_title(title)
            article["content_type"] = content_type
            article["板块"] = content_type
            article["_is_fixture"] = True
            article["_supply_layer"] = "一级·确定性·事件多切口"
            article["_event_key"] = topic.get("event_key", "")
            article["_event_angle"] = angle
            article["node_id"] = topic.get("node_id", "")
            article["sources_used"] = [topic.get("fact_source_url") or "season_calendar（人工核）"]
            print(f"   ✅ 多切口生成成功[{angle}](score={s_score}): {title[:46]} ({len(content)}字)")
            return article
        except Exception as e:
            if attempt < 2:
                continue
            print(f"   ❌ 多切口生成失败[{angle}]: {e}")
            return None
    return None


def main():
    # Parse args: python orchestrator.py [YYYY-MM-DD] [--batch=morning|noon|evening]
    date_str = None
    batch_mode = "auto"
    for arg in sys.argv[1:]:
        if arg.startswith("--batch="):
            batch_mode = arg.split("=", 1)[1]
        elif not arg.startswith("--"):
            date_str = arg
    if date_str is None:
        date_str = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")

    # 计划第十章 · 合规红线熔断：合规指标是硬门槛，不实违规出现一次即暂停自动发布
    try:
        import compliance_guard
        _cg = compliance_guard.status()
        if _cg["suspended"]:
            _msg = (f"合规熔断中，自动发布已暂停：{_cg['reason']}（自 {_cg['since']}）。"
                    f"人工定位原因后运行 `python3 compliance_guard.py --clear` 解除。")
            print(f"   ⛔ {_msg}")
            log.error(_msg)
            try:
                send_wxpusher("足球自媒体 ⛔ 合规熔断",
                              f"{date_str} 发文已暂停：{_cg['reason']}")
            except Exception:
                pass
            return
        # 新批次开始，重置自动熔断计数器
        _CONSISTENCY_REJECTS["count"] = 0
        _CONSISTENCY_REJECTS["suspended"] = False
    except Exception as e:
        print(f"   ⚠️ 合规熔断检查异常（按不熔断继续）: {e}")

    # Load season weights for content type optimization
    season_weights, season_label = load_season_weights(date_str)

    if batch_mode in BATCH_CONFIG:
        batch_cfg = BATCH_CONFIG[batch_mode]
        slots = batch_cfg["slots"]
        # 单批篇数纪律（策略手册第五章 / 计划 12.1）：常态 2 篇，
        # 仅周四或 S 级事件可显式加发；上限由 batch_quota.decide 统一裁定。
        quota = _resolve_batch_quota(batch_mode, date_str)
        max_articles = quota["max_articles"]
        article_count = max_articles  # 初始值用于打印；select_topics 返回后按实际话题数动态裁剪
        # Columns are fixed per batch — no season weight type swapping
        # Season weights only affect topic selection framing, not column identity
        column_names = [s["column_name"] for s in slots]
        print(f"足球自媒体内容自动化 - {date_str} (batch={batch_mode}, 栏目={', '.join(column_names)}, {batch_cfg['name']}·{batch_cfg['time']}, 单批上限={max_articles}篇 · {quota['detail']})\n")
        # 槽位驱动的类型需求（2026-12-09）：不再写 None。
        # 原来这里是 `target_types = None  # Column-driven, not type-driven`，
        # 而 select_topics 收下 preferred_types 后一次都没用过 —— 两侧都当它不存在，
        # 于是 data 槽该要的数据型候选从来没人问 LLM 要（82 批里 53 批空）。
        # 现在按本批槽位反推：main → 热点球评，data → 数据对比/排行榜。
        target_types = batch_mix.required_types(article_count)
    else:
        # auto / 未配置批次：BATCH_CONFIG 里没有 "auto"，
        # 但下游「紧急球评」分支(batch_mode in ("auto","morning")) 会读 batch_cfg["name"]，
        # 不在此绑定会导致 UnboundLocalError（2026-09-27 生成文章 失败根因）。
        quota = _resolve_batch_quota(batch_mode, date_str)
        max_articles = quota["max_articles"]
        batch_cfg = {"name": "自动", "time": "", "max_articles": max_articles}
        article_count = max_articles
        target_types = batch_mix.required_types(article_count)
    start_time = time.time()
    # 生成阶段内部硬截止（2026-12-14）：早于 job 的 25 分钟超时，到点后 call_llm_json
    # 抛 ValueError 子类，被各生成点就地降级，主流程照常落盘发布（不会整批被 cancel）。
    # 预算默认 20 分钟（env WB_GEN_BUDGET_SEC 可覆盖），留 5 分钟给验收/发布/git push。
    gen_budget.start(date_str=date_str, batch=batch_cfg.get("name", batch_mode))
    # 选题漏斗台账（2026-11-04）：本批从这里开始记「候选在每一层还剩多少」。
    # 不是闸门，没有阈值、不阻断任何流程；它存在的唯一目的是让 S2（把四套配额
    # 收成一套）有数据可依 —— 否则「删哪一层」只能靠猜。
    try:
        topic_funnel.begin(date_str, batch=batch_cfg.get("name", ""),
                           max_articles=max_articles, quota=quota.get("detail", ""))
    except Exception as e:
        print(f"   ⚠️ 漏斗台账初始化异常（不影响发布）: {e}")
    log.info(f"开始执行 — 日期:{date_str} 批次:{batch_mode}")
    success = False
    result_msg = ""
    stats = {"generated": 0, "valid": 0, "failed": 0, "issues": []}
    extra_meta = {}

    try:
        # Step 0: Load topic history for dedup
        topic_history = get_topic_history(date_str)
        # Cross-batch dedup: check what earlier batches already published today
        cross_batch_covered = get_cross_batch_covered(date_str)
        # Cross-day dedup: get yesterday's keywords for hard filter
        yesterday_keywords = get_yesterday_keywords(date_str)

        # Step 1: Collect match data (always, for context)
        match_data = collect_real_matches(date_str)

        # Step 1b: Collect transfer/gossip news for content diversity
        try:
            transfer_news = collect_transfer_news(date_str)
            if transfer_news:
                existing_news = match_data.get("news_articles", [])
                # Merge, dedup by title
                existing_titles = {a.get("title", "") for a in existing_news}
                for tn in transfer_news:
                    if tn.get("title", "") not in existing_titles:
                        existing_news.append(tn)
                        existing_titles.add(tn.get("title", ""))
                if "news_articles" not in match_data:
                    match_data["news_articles"] = existing_news
        except Exception as e:
            print(f"   ⚠️ 转会新闻采集异常 (不影响主流程): {e}")

        # 事实卡编译与落库（计划 6.1 / 12.2）：素材 → 结构化事实卡，可溯源、带生命周期。
        # 非阻断：失败仅告警，绝不阻塞发布（计划九）。
        try:
            from fact_card import compile_and_persist
            _fc_store, _fc_stats = compile_and_persist(match_data, date_str=date_str)
            print(f"   🗂️ 事实卡入库: 共 {_fc_stats['total']} 张"
                  f"（新增 {_fc_stats['added']} / 更新 {_fc_stats['updated']}，"
                  f"可信度 {_fc_stats['可信度']}，生命周期 {_fc_stats['生命周期']}）")
        except Exception as e:
            print(f"   ⚠️ 事实卡编译异常（不影响主流程）: {e}")
            degrade.note("事实层", f"事实卡编译失败: {str(e)[:60]}",
                         action="跳过该条事实，用剩余事实装配，不足则减少当日篇数")

        articles = []
        images_map = {}
        topics = []

        # ============================================================
        # Main Article Pipeline — Pipeline A only (source article rewrite)
        # ============================================================

        # Validate we have media source articles for rewriting
        has_matches = match_data.get("total_matches", 0) > 0
        has_news_articles = bool(match_data.get("news_articles"))
        if match_data.get("data_source") not in ("zhibo8", "dongqiudi"):
            result_msg = f"无直播吧/懂球帝源文章，Pipeline B已禁用 (data_source={match_data.get('data_source')})"
            print(f"   ❌ {result_msg}")
            # 漏斗留痕：这一批是「源文章根本没到手」，不是「选题被某层吃掉」——
            # 不落这条，事后看台账会以为选题层出了问题。
            topic_funnel.flush(status="aborted")
            send_wxpusher("足球自媒体 ⚠️", f"{date_str} 发文任务中止：{result_msg}")
            return

        # ============================================================
        # 多源素材（2026-11-06）：懂球帝头条并入素材池 + 热点榜留待零级通道复用
        # ============================================================
        # 只抓一次：`select_topics` 的 prompt 与热点通道看的是同一份快照。
        # 抓两次的风险不是慢，而是「LLM 看到的素材」和「热点通道据此配对」不一致。
        # 任何异常都不阻断发布 —— 源挂了就退回到只有直播吧 15 条的旧状态。
        _media_pool = None
        try:
            import hot_sources
            _media_pool = hot_sources.collect()
            _media_n = len(_media_pool.get("media") or [])
            if _media_n:
                match_data["news_articles"] = _merge_media_into_news(
                    match_data.get("news_articles") or [], _media_pool["media"])
            _diag = _media_pool.get("diag") or {}
            print(f"   🌐 热点源：榜 {len(_media_pool.get('board') or [])} 条 / "
                  f"媒体 {_media_n} 条（时效剔除 {_diag.get('stale_dropped', 0)} 条）")
            for _k, _v in (_diag.get("providers") or {}).items():
                if isinstance(_v, dict) and _v.get("status") not in ("ok", "disabled"):
                    print(f"      ⚠️ 源 {_k}: {_v.get('status')}"
                          f"{(' — ' + str(_v.get('error'))[:60]) if _v.get('error') else ''}")
        except Exception as e:
            print(f"   ⚠️ 多源素材抓取异常（不影响主流程）: {e}")

        # Topic selection via LLM (based on match data + column domain guidance)
        # 请求上限为 max_articles，让 LLM 在素材丰富时多选、素材匮乏时少选
        topics = select_topics(match_data, topic_history=topic_history,
                               preferred_types=target_types,
                               season_weights=season_weights,
                               cross_batch_covered=cross_batch_covered,
                               season_label=season_label,
                               topic_count=max_articles,
                               yesterday_keywords=yesterday_keywords)
        extra_meta = {"type": "match_analysis", "quota": quota}
        _assign_columns_to_topics(topics, batch_mode)

        # 计划 11.2 择优模型：L1（时效/配比/冷门度）→ L2 信号增强（信源前移 + 社媒/搜索）
        # → L3 五维模型打分重排 → L4 缓存与限额。仅重排、不删题；模型/信号不可用时
        # 自动降级为规则排序（计划九，非阻断）。
        try:
            _rank_res = _rank_topics(topics, match_data, date_str)
            extra_meta["ranker_mode"] = _rank_res.get("mode", "rule")
        except Exception as e:
            print(f"   ⚠️ 择优排序异常（跳过，不影响发布）: {e}")

        # ============================================================
        # 零级·热点（2026-11-06 用户反馈「要紧跟热点」）
        # ============================================================
        # 位置刻意放在 ranker **之后**：ranker 的职责是「在已有候选里挑更好的」，
        # 它会按新鲜度/知名度重排整张表。热点是**新增**的候选，一旦交给它重排，
        # 就会被「赛程有比分、信号更足」的常规题目挤到后面 —— 又回到只写赛程。
        try:
            _hot_cards = _hot_topic_cards(date_str, match_data, cross_batch_covered,
                                          limit=HOT_TOPIC_PER_BATCH, pool=_media_pool)
            if _hot_cards:
                _dup = {str(t.get("title") or "")[:12] for t in topics}
                _hot_new = [c for c in _hot_cards if str(c.get("title") or "")[:12] not in _dup]
                if _hot_new:
                    # 补正文必须**在生成之前**：news_articles 懒加载，正文为空时
                    # 热点稿会被源文章预检跳过，白占一个槽位（详见函数注释）。
                    # 抓不到正文的热点直接丢弃 —— 宁可不写热点，也不能少一篇。
                    _hot_ready = _attach_hot_source_text(match_data, _hot_new)
                    if _hot_ready:
                        topics = _hot_ready + topics
                        extra_meta["hot_topics"] = [
                            {"title": c["title"], "rank": c.get("_hot_rank"),
                             "source": c.get("_hot_source"), "channel": c.get("_hot_channel"),
                             "event_key": c.get("_hot_event_key")}
                            for c in _hot_ready]
                        print(f"   🔥 热点已置顶 {len(_hot_ready)} 条（占用本批槽位，"
                              f"上限 {HOT_TOPIC_PER_BATCH} 篇）")
                    else:
                        print("   ℹ️ 热点候选抓不到正文，本批不加热点（不占槽位）")
        except Exception as e:
            print(f"   ⚠️ 热点通道异常（跳过，不影响发布）: {e}")

        # ============================================================
        # 每批内容类型结构（P1-1，2026-11-04 阅读量诊断）
        # ============================================================
        # 病根：占比目标（content_mix.TARGET_PCT）管不住单批——LLM 给 3 个候选、谁排前写谁，
        # 战术榜单一路涨到 44%（近 10 日 27/61），而它中位阅读 1。
        # 修法：按「1 篇热点球评 + 1 篇数据型」的**结构**重排，只在候选不足时降级并留痕。
        # 放在 ranker 之后：ranker 决定「哪条线索更好」，这里只决定「本批写哪几型」，
        # 同类型内部不动顺序（否则会把 L3 选出来的最好线索换掉）。
        _mix_n = len(topics)      # batch_mix 之前的候选数（异常时退回它，不虚构数字）
        try:
            _day_arts = []
            _mp = OUTPUT_DIR / date_str / "metadata.json"
            if _mp.exists():
                _day_arts = (json.loads(_mp.read_text(encoding="utf-8")).get("articles") or [])
            topics, _mix_rep = batch_mix.assign(
                topics, article_count, day_counts=batch_mix.day_type_counts(_day_arts))
            extra_meta["batch_mix"] = _mix_rep
            # 漏斗第 5 层：batch_mix（结构槽位只留这么多条，其余进 skipped）
            # 2026-11-12：补 `降级明细`（哪一槽降级、为什么）。只记总数时，
            # 「data 槽没填上」与「main 槽没候选」在台账里长得一模一样，
            # 验收只能拿「降级 > 0」一刀切 —— 而 main 槽降级是热点供给的正常波动，
            # 于是判据要么永远红、要么被调松到没有意义（11-12 晨读实证）。
            _funnel("batch_mix", _mix_rep.get("selected", len(topics)),
                    请求=_mix_rep.get("requested", article_count),
                    降级=len(_mix_rep.get("degraded") or []),
                    降级明细=[str(x)[:40] for x in (_mix_rep.get("degraded") or [])],
                    未选=len(_mix_rep.get("skipped") or []))
            _mix_n = len(topics)          # 供 slot 层按「结构后剩余」算损失
            print("   🎯 批次类型结构：" + " + ".join(
                f"{p['slot']}·{p['type']}" for p in _mix_rep["picked"])
                + f"（选 {_mix_rep['selected']}/{_mix_rep['requested']}）")
            for _d in _mix_rep["degraded"]:
                print(f"      ⚠️ {_d}")
        except Exception as e:
            print(f"   ⚠️ 批次类型结构异常（跳过，不影响发布）: {e}")

        # ============================================================
        # 标题句式闸门（P0-3）：算出「近 14 天已用满」的句式，供生成侧打回
        # ============================================================
        # 供给侧已改成「每型 3 条模板 + 按日轮换」，但模型仍会自己收敛回同一句式，
        # 所以在出口再拦一次：命中已满句式的标题打回重写（最多 3 轮，兜底放行并留痕）。
        _avoid_sigs: set = set()
        try:
            _avoid_sigs = template_gate.saturated_signatures(
                template_gate.recent_titles(OUTPUT_DIR, date_str))
            if _avoid_sigs:
                print(f"   🚧 标题句式闸门：近 {template_gate.DEFAULT_WINDOW_DAYS} 天已用满 "
                      f"{sorted(_avoid_sigs)}（阈值 {template_gate.MAX_PER_SIGNATURE} 篇）")
        except Exception as e:
            print(f"   ⚠️ 句式闸门计算异常（跳过，不影响发布）: {e}")

        # ============================================================
        # 隔夜战报（P0-1，二级·突发）——先于赛程选题取用
        # ============================================================
        # 病根：赛程池只收未开赛场次（旧闻新发红线），已完赛比分**没有入口**，
        # 08:00 晨读批只能拿蓄水池软性内容补位（10-12~10-25 晨读 14 篇里
        # 12 篇软性、0 篇战报）。而「今晨刚踢完的比赛」是晨读最硬的供给。
        # 战报不占一级·确定性预算（det_cap），它是突发层；批内仍受 max_articles 约束。
        recap_added = 0
        if batch_mode in RECAP_BATCHES and len(articles) < max_articles:
            try:
                _sent_ids = _recap_sent_today(date_str)
                _recaps = collect_recap_topics(
                    date_str, max_topics=RECAP_PER_BATCH,
                    sent_match_ids=_sent_ids,
                    covered_titles=(cross_batch_covered or {}).get("titles"))
                for rc in _recaps:
                    r_art = generate_recap_article(
                        rc, date_str=date_str,
                        recent_prefixes=topic_history.get("title_prefixes"),
                        batch_mode=batch_mode,
                        avoid_signatures=_avoid_sigs)
                    if not r_art:
                        degrade.note("隔夜战报", f"{rc.get('home_zh')} vs {rc.get('away_zh')} 生成失败",
                                     action="本批不补战报，不拿软性内容顶替")
                        continue
                    img_topic = _img_topic({
                        "title": r_art.get("title", ""),
                        "keywords_cn": [rc.get("home_zh", ""), rc.get("away_zh", "")],
                        "keywords": ["football", (rc.get("competition") or "match")],
                    }, rc, match_data=match_data)
                    images_map[len(articles)] = search_images(img_topic, count=3)
                    r_art["_batch_name"] = batch_cfg["name"]
                    r_art["_batch_time"] = batch_cfg["time"]
                    stats["generated"] += 1
                    stats["valid"] += 1
                    warn_if_low_info_increment(r_art)
                    articles.append((len(articles), r_art))
                    topics.append({
                        "title": r_art.get("title", ""),
                        "content_type": r_art.get("content_type", ""),
                        "_supply_layer": "二级·突发",
                        "_is_recap": True,
                    })
                    print(f"   📰 隔夜战报已追加: {r_art['title'][:50]}")
                    recap_added += 1
            except Exception as e:
                print(f"   ⚠️ 隔夜战报生成异常 (不影响主流程): {e}")

        # ============================================================
        # 一级·确定性供给（赛程冲突点选题 + 节点事件）——占用批次配额（P0 修法 A）
        # ============================================================
        # 计划 12.1 / 手册第五章：单批上限由 batch_quota 裁定。此前确定性供给
        # **追加在 articles 末尾、不占 max_articles**，实际日更冲到 10.5 篇、
        # 远超手册日 6 篇（R13 评估定为 P0）。现改为**先于主稿生成并占用配额**：
        # 主稿只填剩余槽位，单批成稿总数（不含未发布的晚间预测稿）永不超过
        # max_articles。每日预算 DETERMINISTIC_DAILY_BUDGET 篇保计划 ~30% 配比。
        # 与 Pipeline A 解耦：不依赖直播吧/懂球帝源文章，scraper 失效时也能产出
        # 真实、时效、有冲突点的内容。
        _main_topic_count = len(topics)
        fixture_added = 0
        # 补位去重拒绝计数（改动点 1，2026-11-16）：补位层也会挡掉重复候选，
        # 挡了多少必须可见——否则下次又变成「闸门到底有没有接线」的黑箱。
        _fill_reject = {"补位拒绝重复": 0}
        det_cap = min(FIXTURE_PER_BATCH,
                      max(0, DETERMINISTIC_DAILY_BUDGET - _deterministic_used_today(date_str)),
                      # 为「主稿」保留至少 1 个槽位：战报占位后（晨读批 1 战报 + 1 主稿）
                      # 确定性供给必须让位，否则晨读会变成「1 战报 + 1 赛程稿」，
                      # 把本批唯一的主稿位挤掉，热点球评反而更少（正是要治的病）。
                      max(0, max_articles - len(articles) - 1))
        if FIXTURE_PER_BATCH > 0 and det_cap <= 0:
            _why = ("今日已用满每日预算 %d 篇（计划 12.1 一级·确定性 ~30%%）" % DETERMINISTIC_DAILY_BUDGET
                    if _deterministic_used_today(date_str) >= DETERMINISTIC_DAILY_BUDGET
                    else "本批槽位需留给主稿与战报，确定性供给让位")
            print(f"   🗓️ 确定性供给本批让位：{_why}")
        # 「本批结构还缺哪一型」（2026-11-06 修槽位账）
        #
        # 病根：`batch_mix` 按 max_articles 定了「main + data」两槽，但确定性供给
        # 在这之后才生成、先占 1 槽 → 主稿只剩 1 槽，`topics[:1]` 把 data 那条静默丢掉
        # （11-06 漏斗原文 `batch_mix 2 → slot 1 → generated 1`）。
        # 现在改成：**确定性供给只填空槽，且必须填得上**；填不上就整体让位，
        # 把槽位还给主稿。谁填哪个槽由 batch_mix 的规划说了算，不由生成顺序说了算。
        _need_type = None
        try:
            _planned_types = [p.get("type") for p in (_mix_rep.get("picked") or [])]
            _provided_types = {content_mix.normalize((a or {}).get("content_type"))
                               for _i, a in articles}
            # 先补数据型槽：赛程稿本来就是事实对照（近况/积分/主客场），
            # 让它去顶「热点球评」不现实，顶不上就该让位而不是硬塞。
            for _t in ([t for t in _planned_types if t in ("数据对比", "排行榜")]
                       + [t for t in _planned_types if t not in ("数据对比", "排行榜")]):
                if _t not in _provided_types:
                    _need_type = _t
                    break
        except Exception:
            _need_type = None
        if FIXTURE_PER_BATCH > 0 and det_cap > 0:
            try:
                fixture_topics = collect_fixture_topics(
                    date_str, batch_mode=batch_mode, max_topics=det_cap,
                    lookahead_days=5, topic_history=topic_history,
                    cross_batch_covered=cross_batch_covered, need_type=_need_type)
                if not fixture_topics:
                    # 计划九·赛程源不可用：退化为纯新闻流驱动，选题池仅由事实卡装配
                    degrade.note("赛程源", "本批无可用赛程选题（源不可用或无匹配）",
                                 action="退化为纯新闻流驱动，选题池仅由事实卡装配")
                for ft in fixture_topics:
                    facts = gather_fixture_facts(ft)
                    f_art = generate_fixture_article(
                        ft, facts, date_str=date_str,
                        recent_prefixes=topic_history.get("title_prefixes"),
                        topic_history=topic_history, batch_mode=batch_mode,
                        avoid_signatures=_avoid_sigs)
                    if f_art:
                        img_topic = _img_topic({
                            "title": f_art.get("title", ""),
                            "keywords_cn": [ft.get("home_zh", ""), ft.get("away_zh", "")],
                            "keywords": ["football", (ft.get("competition") or "match")],
                        }, ft, facts, match_data=match_data)
                        f_imgs = search_images(img_topic, count=3)
                        images_map[len(articles)] = f_imgs
                        stats["generated"] += 1
                        stats["valid"] += 1
                        warn_if_low_info_increment(f_art)
                        articles.append((len(articles), f_art))
                        topics.append({
                            "title": f_art.get("title", ""),
                            "content_type": f_art.get("content_type", ""),
                            "_is_fixture": True,
                        })
                        print(f"   🗓️ 确定性供给已追加: {f_art['title'][:50]}")
                        fixture_added += 1
                    else:
                        print("   ℹ️ 确定性供给选题生成跳过（无有效素材或生成失败）")
            except Exception as e:
                print(f"   ⚠️ 确定性供给生成异常 (不影响主流程): {e}")

        # 一级·确定性·事件结果（揭晓型节点：金球奖/抽签/官宣结果）。
        # 放在节点稿之前：一旦结果稿成立，它比库存里的常规节点稿更值钱。
        if det_cap > 0 and fixture_added < det_cap:
            try:
                fixture_added += _add_event_result_articles(
                    articles=articles, topics=topics, images_map=images_map,
                    stats=stats, added=fixture_added, det_cap=det_cap,
                    date_str=date_str, batch_mode=batch_mode,
                    topic_history=topic_history, avoid_sigs=_avoid_sigs,
                    match_data=match_data)
            except Exception as e:
                print(f"   ⚠️ 事件结果稿生成异常 (不影响主流程): {e}")

        # 计划 12.1 一级·确定性第二类：节点事件（转会窗截止日/赛季节点/开赛倒计时）。
        # 由 scripts/pregen_deterministic.py 提前 7 天量产入库；此处直接取用，不再调用 LLM。
        # 与赛程类共用一级配额与每日预算（det_cap），库存为空即静默跳过（非阻断）。
        if det_cap > 0 and fixture_added < det_cap:
            try:
                import deterministic_supply
                slots = max(0, det_cap - fixture_added)
                # 改动点 1（2026-11-16）：补位必须过与选题层**同一道**去重判据。
                # 此前 fill_gap 不看「本批写过什么」，dedup 丢掉的同场候选会被
                # 库存补回来（11-10 晨读实证）。extra_titles 必须显式传：补位发生在
                # 落盘之前，get_cross_batch_covered 读不到本批内存里的稿子。
                _fill_ctx = dedup.exclusion_ctx(
                    date_str,
                    extra_titles=[a.get("title") for _, a in articles]
                                  + [t.get("title") for t in topics])
                node_arts = deterministic_supply.fill_gap(
                    slots, date_str=date_str, exclude=_fill_ctx, stats=_fill_reject)
                for na in node_arts:
                    if not na.get("title") or len(na.get("content", "")) < 200:
                        continue
                    n_art = {
                        "title": na.get("title", ""),
                        "content": na.get("content", ""),
                        "summary": na.get("summary", ""),
                        "keywords": na.get("keywords", []),
                        "keywords_cn": na.get("keywords_cn", []),
                        "content_type": na.get("content_type", ""),
                        "_column_name": na.get("section", ""),
                        "_title_score": na.get("_title_score"),
                        # 时效闸门（TT-03）：节点/赛程类供给自带「必须在此刻前发布」的
                        # 窗口，但此前只在选题上，拷贝到成稿的白名单漏了它 →
                        # j_freshness 两道判据全空，TT-03 在真实数据上恒为「未判定」。
                        "publish_by": na.get("publish_by", ""),
                        "_is_fixture": True,
                        "_supply_layer": "一级·确定性·节点",
                    }
                    img_topic = _img_topic({
                        "title": n_art.get("title", ""),
                        "keywords_cn": n_art.get("keywords_cn", []),
                        "keywords": n_art.get("keywords", ["football"]),
                    }, n_art, ev, match_data=match_data)
                    images_map[len(articles)] = search_images(img_topic, count=3)
                    stats["generated"] += 1
                    stats["valid"] += 1
                    articles.append((len(articles), n_art))
                    topics.append({
                        "title": n_art.get("title", ""),
                        "content_type": n_art.get("content_type", ""),
                        "_is_fixture": True,
                        "_supply_layer": "一级·确定性·节点",
                    })
                    print(f"   🗓️ 一级·确定性节点供给已取用: {n_art['title'][:50]}"
                          f"（{na.get('node_type', '')}）")
            except Exception as e:
                print(f"   ⚠️ 节点确定性供给取用异常 (不影响主流程): {e}")

        # ============================================================
        # S 级事件多切口（P0-2，2026-11-01 头部对标）
        # ============================================================
        # 病根：金球奖当天我爱英超发了 15 条、我方 1 条。不是写得少，是**一个事件
        # 只写一个角度**。六类角度（结果/冲突/人物情绪/影响/历史对比/数据）各写一篇，
        # 读者不会觉得重复，而只写一篇就等于拿 1 条去跟 15 条抢流量。
        #
        # 三条边界（见 event_cluster.py）：
        #   · 只对 level: S 且有已核实 facts 的事件启用（A 级不算，没事实不写空话）；
        #   · 占批次配额、给主稿留 1 位，绝不额外超发（10 月超发的教训）；
        #   · 单日上限 MAX_ANGLES_PER_DAY 篇，多事件同日也不放大。
        # 事件日允许一级·确定性单批超出日常 det_cap——它顶替的是当天的低价值选题，
        # 不是凭空加量；次日 det_cap 会因当日用量回落，自然回归常态。
        if max_articles - len(articles) > 1:
            try:
                import event_cluster
                _angle_cap = min(event_cluster.MAX_ANGLES_PER_DAY,
                                 max(0, max_articles - len(articles) - 1))
                angle_added = _add_event_angle_articles(
                    articles=articles, topics=topics, images_map=images_map,
                    stats=stats, added=0, cap=_angle_cap, date_str=date_str,
                    batch_mode=batch_mode, topic_history=topic_history,
                    avoid_sigs=_avoid_sigs, match_data=match_data)
                if angle_added:
                    print(f"   🎯 本批多切口 {angle_added} 篇（上限 {_angle_cap}）："
                          f"S 级事件多角度覆盖，占批次配额不超发")
            except Exception as e:
                print(f"   ⚠️ 多切口编排异常 (不影响主流程): {e}")

        # 动态条数：确定性供给已占用配额（P0 修法 A），主稿只填剩余槽位
        # （常态 2 篇；周四或 S 级事件按 batch_quota 加发时上限提高，见本函数开头 quota）
        _main_slots = max(0, max_articles - fixture_added - recap_added)
        # 已由确定性供给/战报/多切口填掉的类型，主稿不再重复写（结构是「一型一篇」）。
        # 没有这一步，确定性供给填了 data 槽之后，主稿还会把同一型的候选再写一遍，
        # 结果是「结构看着 2 篇、实际 1 主 1 重复」。
        _main_pool, article_count = _select_main_draft(topics, articles, _main_slots)
        if fixture_added or recap_added:
            print(f"   🧮 配额分配：单批上限 {max_articles} 篇 = 确定性 {fixture_added} "
                  f"+ 战报 {recap_added} + 主稿槽位 {_main_slots}")
        if _main_slots > 0 and article_count >= _main_slots:
            print(f"   📈 动态条数：本批主稿生成 {article_count} 篇（剩余槽位 {_main_slots}）")
        elif article_count > 0:
            print(f"   📉 动态条数：本批实际可用话题 {len(_main_pool)} 个，主稿生成 {article_count} 篇（剩余槽位 {_main_slots}）")
        elif len(topics) > len(_main_pool):
            print(f"   📉 动态条数：本批候选的型已被确定性供给填满（{len(topics)} → "
                  f"{len(_main_pool)}），主稿 0 篇")
        else:
            print(f"   ⚠️ 动态条数：LLM 未返回可用话题，本批主稿 0 篇（将走应急/空批次兜底）")

        # 漏斗第 6 层：确定性供给/战报/多切口占位后，主稿真正拿到的槽位数。
        # 这一层的损失 = supply_mix 那一套配额吃掉的篇数 —— S2 要判断「三层供给
        # 30/50/20 到底是保障还是挤占」，看的就是这里，而不是去读配额配置。
        _funnel("slot", min(len(_main_pool), _main_slots),
                单批上限=max_articles, 确定性=fixture_added, 战报=recap_added,
                候选=_main_topic_count, 类型已满=len(topics) - len(_main_pool))

        # Generate articles: find source article for each topic, rewrite to 老六 style
        # index_offset：确定性文章已占前 fixture_added 个位置，主稿从其后编号
        _before_main = len(articles)
        # 本批失败原因的起点（stats 在同一进程里可能跨批累计，按触点切片）
        _err_mark = len(stats.get("failure_errors") or [])
        _generate_articles_from_topics(_main_pool, article_count, match_data,
                                       images_map, stats, articles, date_str=date_str,
                                       index_offset=len(articles))
        # 漏斗第 7 层：主稿实际成稿数（差额 = 源文章预检跳过 + 生成失败 + 熔断）
        # 2026-11-09 补 `失败原因`：原来只记「失败几篇」，11-05 那 8 次失败想查成因时
        # 发现原因只在 stdout（Actions 日志拿不到、CI 结论还是 success）——有原因没证据。
        # 归类口径集中在 failure_taxonomy，别在这里写 if-else。
        _batch_errors = (stats.get("failure_errors") or [])[_err_mark:]
        _funnel("generated", max(0, len(articles) - _before_main),
                主稿请求=article_count, 失败=stats.get("failed", 0),
                失败原因=failure_taxonomy.count(_batch_errors))

        # 加发留痕（策略手册第五章 / 计划 12.1）：只有真正加发才记账，
        # 供验收核查「周内加发 ≤ 2 次、原因可回溯」。失败仅告警，不阻塞发布。
        # 记账篇数 = 本批实际发布总数（主稿 + 确定性供给；预测稿不发布不计）。
        if quota.get("uplifted"):
            try:
                import batch_quota
                batch_quota.record(date_str, batch_mode, quota.get("reason") or "",
                                   articles=article_count + fixture_added,
                                   note=os.environ.get("FOOTBALL_UPLIFT_NOTE", ""))
                print(f"   📌 加发留痕：本批 {article_count + fixture_added} 篇"
                      f"（主稿 {article_count} + 确定性 {fixture_added}；原因 {quota.get('reason')}，"
                      f"周内已用 {quota.get('weekly_used')}/{quota.get('weekly_limit')}）")
            except Exception as e:
                print(f"   ⚠️ 加发留痕失败（不影响发布）: {e}")

        # ============================================================
        # 三级·软性蓄水池补位（计划 12.1）
        # ============================================================
        # 主稿供给不足（LLM 少选/源文缺失）时，由备货池中的软性内容补位，
        # 保证突发日不断供；突发密集时池中内容自然顺延（当日用不到即留库）。
        #
        # P0-2（2026-10-26）：**晨读批禁止软性补位**。
        # 实测 10-12~10-25 晨读 14 篇里 12 篇是蓄水池软性内容、0 篇战报——
        # 早晨本该吃「隔夜赛果 + 通勤时段硬新闻」，结果天天端人物故事/历史回顾，
        # 这是「推文全是人物故事」最直接的来源之一。软性只进午间/晚间，
        # 且单日不超过 SOFT_DAILY_LIMIT 篇（晚间最多，午间 1 篇）。
        _supply_gap = max_articles - len(articles)
        _soft_reason = ""
        if batch_cfg["name"] == "晨读":
            _soft_reason = "晨读批禁用软性补位（P0-2：晨读吃隔夜赛果+硬新闻）"
        elif _soft_used_today(date_str) >= SOFT_DAILY_LIMIT:
            _soft_reason = f"今日软性已用满 {SOFT_DAILY_LIMIT} 篇（P0-2 单日上限）"
        if _supply_gap > 0 and _soft_reason:
            print(f"   🗄️ 蓄水池补位跳过：{_soft_reason}；本批缺口 {_supply_gap} 篇不补")
            degrade.note("软性补位跳过", _soft_reason,
                         action="本批篇数不足，按实际成稿发布（不拿软性顶替）")
        elif _supply_gap > 0:
            try:
                import reservoir
                reservoir.expire()
                # 2026-11-05：蓄水池条目是 10 月存量，标题没经过后来才生效的
                # 疑问收尾限额/三要素闸门。noon 批次转正的两篇（「…还能找回吗？」
                # 「…谁才是你眼中的最强？」）当天就把 verify_publish_gate 刷成红灯，
                # 而它们已经发出去了、退不回来。准入判定必须在**标记 used 之前**做：
                # 不过就留池标记 rejected（不占配额、不重复重试），本批缺口如实少发。
                _gate_recent = recent_titles_for_gate(date_str or "")
                _rejected = []
                # 改动点 1（2026-11-16）：蓄水池补位同样要过 dedup 判据。
                # accept 钩子 11-05 就有，但只判合规/标题 —— 重复不判，
                # 于是「主稿缺口 1 篇」会被一条已写过的软性稿补上。
                _fill_ctx = dedup.exclusion_ctx(
                    date_str,
                    extra_titles=[a.get("title") for _, a in articles]
                                  + [t.get("title") for t in topics])

                def _reservoir_accept(item):
                    _a = item.get("article") or {}
                    _t = (_a.get("title") or "").strip()
                    _ct = _a.get("content_type") or item.get("content_type") or ""
                    # 2026-11-12：取用前再判一次诱导话术。入池与转正之间可能隔好几天，
                    # 期间提示词/规则都可能变；判定不过就标 rejected，**不占本批配额**。
                    # 11-11 晚间正是两条带「…关注…」的备货转正后被出口合规整篇丢，
                    # 一批 2 篇全没、发布集合 0 篇。
                    _ind = interaction_bait.check_inducement(_a.get("content") or "")
                    if not (_ind.get("ok") or _ind.get("degraded")):
                        _grp = "、".join(sorted({str(h.get("group", ""))
                                                for h in (_ind.get("hits") or [])}))
                        _rejected.append(f"{_t[:24]}（诱导话术：{_grp}）")
                        return False, f"含诱导话术（{_grp}）"
                    _sc, _pass, _why, _ = _safe_title_score(
                        {"title": _t, "content_type": _ct}, _t, _ct,
                        recent_titles=_gate_recent, stage="蓄水池准入")
                    if not _pass:
                        _rejected.append(f"{_t[:24]}（{_sc}分）：{'；'.join(_why)[:60]}")
                        return _pass, "；".join(_why) or f"标题 {_sc} 分未达及格线"
                    # 改动点 1：重复判定放在最后一道 —— 前面几道拒了就不必再算，
                    # 而且它要判的是「这篇如果发出去，会不会和本批/近 7 天撞」。
                    _dv, _dr = dedup.judge({"title": _t,
                                            "keywords": list(_a.get("keywords") or []),
                                            "keywords_cn": list(_a.get("keywords_cn") or [])},
                                            _fill_ctx)
                    if _dv != "ok":
                        _rejected.append(f"{_t[:24]}（补位重复：{_dr}）")
                        _fill_reject["补位拒绝重复"] += 1
                        return False, f"补位重复（{_dr}）"
                    # 通过即占位：同一次 fill_gap 里的下一条要能看见这一条
                    dedup.remember(_fill_ctx, _t)
                    return True, ""

                # data 槽定向补位（2026-12-14）：fill_gap 原本是无类型概念的 FIFO，
                # 池里 3 篇「数据对比」会被前面的「人物故事/榜单」先取走，data 槽
                # 每批都降级（58/92 批）。这里按 batch_mix 的降级明细判断缺口：
                # 只有 data 槽真的降级了才定向取数据型，且优先于通用补位。
                # 判据字符串与 verify_batch_mix._data_slot_degraded 同源（"data" 前缀），
                # 不另立口径。
                _degraded = []
                try:
                    _degraded = [str(x) for x in (
                        (_mix_rep.get("degraded") if isinstance(_mix_rep, dict) else None) or [])]
                except NameError:
                    pass                     # batch_mix 异常时 _mix_rep 可能未赋值
                _data_slot_short = any(x.startswith("data") for x in _degraded)
                _DATA_TYPES = ("数据对比", "排行榜")
                _picked = []
                if _data_slot_short and _supply_gap > 0:
                    _picked.extend(reservoir.fill_gap(
                        1, accept=_reservoir_accept, want_types=_DATA_TYPES))
                # 剩余缺口按原 FIFO 逻辑补齐（不再限制类型），总数严格不超过 _supply_gap。
                _rest = _supply_gap - len(_picked)
                if _rest > 0:
                    _picked.extend(reservoir.fill_gap(_rest, accept=_reservoir_accept))
                if _rejected:
                    degrade.note("蓄水池准入",
                                 f"{len(_rejected)} 条未过准入（标题结构 / 诱导话术 / 重复），未转正",
                                 action=f"留池标记 rejected 不占配额；本批少发 {len(_rejected)} 篇")
                for _it in _picked:
                    _art = _it.get("article") or {}
                    if not _art:
                        continue
                    # 禁发类型二次防线（2026-11-01）：fill_gap 已过滤，这里再拦一次。
                    # 目的不是冗余，而是保证「将来谁绕过 fill_gap 改逻辑」也不会把
                    # 历史回顾这类实测天花板已被证明的类型发出去。
                    if reservoir.is_banned(_art.get("content_type") or ""):
                        print(f"   ⛔ 蓄水池条目属禁发类型，丢弃："
                              f"{_art.get('content_type')}｜{(_art.get('title') or '')[:30]}")
                        degrade.note("禁发类型拦截",
                                     f"蓄水池条目 {_art.get('content_type')} 在禁发清单内",
                                     action="丢弃该条目，不占本批篇数")
                        continue
                    _art["_from_reservoir"] = True
                    _art["_batch_name"] = batch_cfg["name"]
                    _art["_batch_time"] = batch_cfg["time"]
                    _art["_column_name"] = _art.get("_column_name") or _it.get("section", "")
                    articles.append((len(articles), _art))
                    # 2026-11-05：这里原来是 `images_map[...] = []`——蓄水池稿一律不配图，
                    # 于是软性稿（人物故事/榜单）100% 落到封面数据卡。noon 批次 3 篇里 2 篇
                    # 是这么来的，而数据卡那会儿在 CI 上还画不出汉字（一排方框）。
                    # 现在照样走 _img_topic + search_images：有实体才配图（C罗/巴蒂这类
                    # 能命中维基/Commons），无实体仍是 0 张 → 由数据卡兜底，口径不变。
                    _r_img_topic = _img_topic({
                        "title": _art.get("title", ""),
                        "keywords_cn": list(_art.get("keywords_cn") or [])[:4],
                        "keywords": list(_art.get("keywords") or ["football"])[:5],
                    }, _art, match_data=match_data)
                    images_map[len(articles) - 1] = search_images(_r_img_topic, count=3)
                    topics.append({"title": _art.get("title", ""),
                                   "content_type": _art.get("content_type", "人物故事"),
                                   "_column_name": _art["_column_name"],
                                   "_from_reservoir": True})
                    stats["generated"] += 1
                    stats["valid"] += 1
                if _picked:
                    print(f"   🗄️ 蓄水池补位：{len(_picked)} 篇软性备货转正（主稿缺口 {_supply_gap} 篇）")
            except Exception as e:
                print(f"   ⚠️ 蓄水池补位异常（跳过，不影响发布）: {e}")

        # ============================================================
        # Prediction Article — 晚间批次生成明日赛前预测
        # ============================================================
        if batch_mode == "evening":
            print("\n[预测] 晚间批次：采集明日赛程，生成赛前预测...")
            future_matches = collect_future_matches(date_str, days_ahead=1)
            # 先算事实依据再决定要不要调 LLM。
            # 这里以前是「先生成、再被 publisher 丢掉」：每天白烧一次正文调用，
            # 产出的稿子因为没有任何可核对事实，必然判 opinion_only 不发
            # （见 prediction_gate）。没有依据就干脆不生成，缺口如实少发。
            _pbasis, _pbasis_n = _prediction_basis(match_data, future_matches)
            if future_matches and _pbasis_n < 2:
                print(f"   ℹ️ 明日 {len(future_matches)} 场赛程里，可核对事实 {_pbasis_n} 项"
                      f"（需 ≥2）→ 跳过预测稿生成（不烧额度写注定不发的稿）")
                future_matches = []
            elif _pbasis:
                print(f"   📊 预测事实基础：{len(_pbasis)} 场 / {_pbasis_n} 项（积分榜）")
            if future_matches:
                pred_art = generate_prediction_article(
                    future_matches, date_str=date_str,
                    recent_prefixes=topic_history.get("title_prefixes"),
                    basis=_pbasis)
                if pred_art:
                    p_idx = len(articles) + 1
                    # 为预测文章搜索配图
                    league_names = list(set(m.get("league", "足球") for m in future_matches if m.get("league")))
                    team_names = []
                    for m in future_matches[:6]:
                        team_names.append(m.get("home_team", ""))
                        team_names.append(m.get("away_team", ""))
                    img_topic = _img_topic({"title": pred_art.get("title", "明日足球预测"),
                                 "keywords_cn": league_names[:3] + team_names[:4],
                                 "keywords": ["football", "prediction"] + [t for t in team_names[:4] if t]},
                                pred_art, match_data=match_data)
                    p_imgs = search_images(img_topic, count=3)
                    images_map[len(articles)] = p_imgs
                    stats["generated"] += 1
                    stats["valid"] += 1
                    # P0-3: 信息增量非阻断告警（预测稿同样检查）
                    warn_if_low_info_increment(pred_art)
                    # 预测稿必须自带「不发布」标记与批次归属：publisher 靠 frontmatter
                    # 的 is_prediction 显式跳过（R13 决策④）。此前标记只写进 topics、
                    # 没落到文章对象，靠「batch_name 为空被批次过滤」意外挡住——一旦
                    # 该批过滤 0 命中，publisher 会降级发布全部文章，预测稿就被当真稿
                    # 发出去（2026-10-25 晚间实证：metadata 里 is_prediction=false、
                    # batch_name 为空，只差这一步就漏发）。
                    pred_art["_is_prediction"] = True
                    pred_art["_batch_name"] = batch_cfg["name"]
                    pred_art["_batch_time"] = batch_cfg["time"]
                    articles.append((len(articles), pred_art))
                    topics.append({"title": pred_art.get("title", ""),
                                   "content_type": "热点球评",
                                   "_batch_name": batch_cfg["name"],
                                   "_is_prediction": True})
                    print(f"   🎯 赛前预测已追加: {pred_art['title'][:50]}")
                else:
                    print("   ℹ️ 赛前预测生成跳过（无有效素材或生成失败）")
            else:
                print("   ℹ️ 明日无赛程，跳过赛前预测")

        # ============================================================
        # （一级·确定性供给已移至主稿生成之前，占用批次配额 —— P0 修法 A，见上）
        # ============================================================

        # ============================================================
        # Hupu Pipeline (articles 4-6, top 3 hottest posts)
        # ============================================================
        # Major Event Detection: generate emergency article if high-urgency event found
        # ============================================================
        if match_data["total_matches"] > 0:
            major_events = detect_major_events(match_data)
            urgent_events = [e for e in major_events if e["urgency"] >= 70]
            # Only trigger emergency in non-batch mode or morning batch (avoid duplicates)
            # 配额守卫（P0 修法 A）：本批已满则紧急球评让位，不突破单批上限
            # 熔断守卫（R18）：本批已触发合规熔断则紧急球评同样不生成（宁停勿错）
            if urgent_events and batch_mode in ("auto", "morning") and len(articles) < max_articles \
                    and not _breaker_active():
                top_event = urgent_events[0]
                e_idx = len(articles) + 1
                # 紧急球评同样走 _img_topic：它的标题/事件提示里就带着两支球队，
                # 能按队名二元组拿回本批抓到的这场比赛的战报图（2026-11-04）。
                e_img_topic = _img_topic({"title": top_event.get("title_hint", ""),
                                          "keywords_cn": [top_event.get("league", "足球")]},
                                         top_event, match_data=match_data)
                e_imgs = search_images(e_img_topic, count=3)
                images_map[len(articles)] = e_imgs
                e_art, e_err = generate_article_with_retry(
                    {"title": top_event.get("title_hint", ""),
                     "angle": top_event.get("detail", ""),
                     "content_type": "紧急球评",
                     "target_emotion": "震惊",
                     "_batch_name": batch_cfg["name"]},
                    match_data, e_idx, max_retries=1, date_str=date_str)
                stats["generated"] += 1
                if e_err:
                    print(f"   ⚠️  紧急球评生成失败: {e_err}")
                    stats["failed"] += 1
                else:
                    stats["valid"] += 1
                    articles.append((len(articles), e_art))
                    topics.append({"title": top_event.get("title_hint", ""),
                                   "content_type": f"紧急球评-{top_event.get('type', '')}"})
                    print(f"   🚨 紧急球评已生成: [{top_event['type']}] urgency={top_event['urgency']}")
            elif urgent_events and batch_mode in ("auto", "morning"):
                print(f"   🚨 紧急球评让位配额：本批已满 {len(articles)}/{max_articles} 篇"
                      f"（计划 12.1 单批上限，事件 [{urgent_events[0]['type']}] 顺延下批）")

        # ============================================================
        # Save all articles
        # ============================================================
        # 内存成稿（**不含预测稿**——它不发布，进了口径就会把「成稿数」虚高）。
        # 但这只是落盘**前**的篇数：出口合规还会逐篇丢（11-06 实测丢 1 篇），
        # 所以 `final` 层改到 save 之后记，把「内存 / 落盘 / 剔除」三个数一起留痕。
        _final_arts = len([1 for _, _a in articles if not (_a or {}).get("_is_prediction")])
        if not articles:
            # 0 篇也要落一条记录 —— 它恰恰是最该看的那条
            _funnel("final", 0, 蓄水池等补位=0,
                    补位拒绝重复=_fill_reject["补位拒绝重复"])
            topic_funnel.flush(status="empty")
            if topic_funnel.LAST.get("ok") is False:
                print(f"   ⚠️ 漏斗台账落盘失败（不影响发布）: {topic_funnel.LAST.get('reason')}")
            result_msg = "未能生成任何文章（所有话题改写失败）"
            # 生成截止导致的 0 篇要把明确原因带进告警，不能只说「改写失败」（2026-12-14）
            if gen_budget.expired():
                _deadline_reason = gen_budget.persist_reason()
                result_msg = f"{result_msg}；{_deadline_reason}"
                degrade.note("生成截止", _deadline_reason,
                             action="已停止 LLM 调用；本批 0 篇，由下一批次补发")
            print(f"ERROR: {result_msg}")
            # 保存空批次元数据 — 避免同批次其他 cron 触发点重复重试
            save_batch_state(date_str, batch_mode if batch_mode != "auto" else "full", [])
            send_wxpusher("足球自媒体 ⚠️", f"{date_str} 发文任务中止：{result_msg}")
            return

        articles_sorted = [a for _, a in sorted(articles, key=lambda x: x[0])]
        # 批次归属兜底：任何追加路径（突发/确定性/节点/预测）漏写 _batch_name 时，
        # publisher 的 --batch 过滤会把它当「其他批次」静默跳过——文章生成了却永远
        # 发不出去（2026-10-25 预测稿实证）。这里统一补齐，预测稿仍由 is_prediction
        # 显式跳过，不会因补归属而被发布。
        _filled = ensure_batch_attribution(articles_sorted, batch_cfg.get("name", ""),
                                           batch_cfg.get("time", ""))
        if _filled:
            print(f"   🏷️ 批次归属兜底：{_filled} 篇漏写 batch_name，"
                  f"已按「{batch_cfg.get('name', '')}」补齐（否则发布器会静默跳过）")

        # 生成阶段内部硬截止（2026-12-14）：预算快照写进 metadata（产物可取证）。
        # 到点的具体原因也落进失败原因文件与降级事件——「本批是否被截止截断」
        # 必须能从产物里读出来，而不是靠翻 Actions 日志猜。到点不阻断发布：
        # 已生成的稿件照常落盘，由 publisher 发布。
        extra_meta["generation_deadline"] = gen_budget.snapshot()
        if gen_budget.expired():
            _deadline_reason = gen_budget.persist_reason()
            degrade.note("生成截止", _deadline_reason,
                         action="停止新增 LLM 调用，已生成稿件与备用供给照常落盘发布")
            print(f"   ⏱️ {_deadline_reason}")

        result = save_articles_local(date_str, articles_sorted, images_map, topics, match_data,
                                     extra=extra_meta)

        # 漏斗第 8 层：本批成稿。`落盘` 才是真能进发布的篇数，`落盘剔除` 是出口合规
        # 逐篇丢掉的（11-06 实测 1 篇）。两者分开记——只记内存篇数会让「成稿数」
        # 像 11-07/11-08 那样各虚高 1 篇，又是「成稿数 ≠ 发布数」的老账。
        _saved_n = len(result.get("articles") or [])
        _funnel("final", _final_arts, 蓄水池等补位=len(articles) - _final_arts,
                落盘=_saved_n, 落盘剔除=max(0, _final_arts - _saved_n),
                # 改动点 1：补位层挡掉的重复候选（确定性 + 蓄水池合计）。
                # 恒为 0 有两义：「本批没重复」或「闸门没接线」——复盘时先查代码接线，
                # 别把 0 直接读成「没问题」。
                补位拒绝重复=_fill_reject["补位拒绝重复"])
        # 落盘（成功与 0 篇都落）：0 篇的批次恰恰是最该看的那条记录。
        topic_funnel.flush(status="empty" if not _final_arts else "ok")
        if topic_funnel.LAST.get("ok") is False:
            print(f"   ⚠️ 漏斗台账落盘失败（不影响发布）: {topic_funnel.LAST.get('reason')}")

        # Save batch state for cross-batch dedup
        save_batch_state(date_str, batch_mode if batch_mode != "auto" else "full", result.get("articles", []))


        elapsed = int(time.time() - start_time)
        article_titles = []
        for a in result.get("articles", []):
            ct = a.get("content_type", "")
            title = a.get("title", "?")[:40]
            article_titles.append(f"[{ct}] {title}")

        result_msg = (
            f"生成 {stats['valid']}/{stats['generated']} 篇 ({elapsed}s)\n"
            + "\n".join(f"- {t}" for t in article_titles)
        )
        if stats["failed"] > 0:
            result_msg += f"\n\n⚠️ 失败 {stats['failed']} 篇:\n" + "\n".join(f"- {i}" for i in stats["issues"])

        print(f"\n完成! ({elapsed}s) | 成功 {stats['valid']}/{stats['generated']} 篇")
        log.info(f"执行完成 — {stats['valid']}/{stats['generated']}篇成功, 耗时{elapsed}s")
        print_daily_summary(date_str, batch_mode)
        print(f"   输出: {result.get('output_dir', 'N/A')}")
        for a in result.get("articles", []):
            print(f"   - [{a.get('content_type', 'N/A')}] {a.get('title', 'N/A')[:50]} ({len(a.get('images', []))}张图)")
        success = True

    except QuotaExhaustedError as e:
        result_msg = f"所有 LLM 免费额度已耗尽: {e}"
        print(f"ERROR: {result_msg}")
        log.error(f"额度耗尽: {e}")
        send_wxpusher("足球自媒体 🪫 额度耗尽", f"{date_str} 发文任务中止：{result_msg}\n请检查是否需要充值、降频或补充新的 API key。")
        sys.exit(1)

    except Exception as e:
        result_msg = f"异常: {e}"
        print(f"ERROR: {e}")
        log.error(f"执行异常: {e}", exc_info=True)
        import traceback
        traceback.print_exc()

    # 漏斗台账兜底落盘（2026-11-04）：异常退出时上面的 flush 没跑到，
    # 这里补一次。走正常路径时状态已被清空，flush 是 no-op，不会重复写。
    # 不补这一条，「本批在哪一层炸了」就永远只能靠翻日志猜。
    try:
        topic_funnel.flush(status="error")
    except Exception:
        pass

    # 采集台账落盘（计划九）：成功失败都留证。
    # 「今天为什么只有 1 篇」的答案常在采集层，不在发布层——以前这一层只 print，
    # 于是「被 EdgeOne 拦了」和「今天真没新闻」在事后完全分不开。
    try:
        import scraper_diagnostics as _diag
        _p = _diag.flush()
        _s = _diag.summary()
        if _p and not _s.get("ok"):
            print(f"   ⚠️ 采集异常来源：{_s.get('attention_sources')}（台账 {_p.name}）")
    except Exception:
        pass

    # Notify on generation result
    if success and stats["valid"] > 0:
        send_wxpusher("足球自媒体 📝", f"{date_str} 文章生成完成\n\n{result_msg}")
    elif not success or stats["valid"] == 0:
        send_wxpusher("足球自媒体 ❌", f"{date_str} 文章生成失败\n\n{result_msg}")
        sys.exit(1)


if __name__ == "__main__":
    main()
