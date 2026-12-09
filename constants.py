#!/usr/bin/env python3
"""足球自媒体 — 全局常量与配置

所有模块共享的常量、API key、URL、字典映射等。
"""

import os
from pathlib import Path

# --- Paths ---
PROJECT_ROOT = Path(__file__).parent
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", PROJECT_ROOT / "output"))
GZH_SCRIPT = str(PROJECT_ROOT / "skills" / "gzh-explosive-content-detector" / "scripts" / "fetch_gzh_trends.py")

# --- API keys from env (GitHub Secrets) ---
# LLM provider: hy3 / 腾讯云 TokenHub（tencentmaas，OpenAI 兼容协议）
# 优先读 HY3_API_KEY，兼容旧变量 DEEPSEEK_API_KEY。
# ⚠️ 切勿在此硬编码真实 key：本仓库为 public，写死会泄露并被他人盗刷额度。
# 真实 key 通过 GitHub Actions Secrets (HY3_API_KEY) 注入 CI。
_HY3_DEFAULT_KEY = ""


def _resolve_api_key(default, *env_names):
    """按优先级从环境变量读取 API key。

    跳过空值、纯空白、以及占位符 '***'（CI 里未配置/打码占位的常见写法），
    回退到内置默认值。否则 '***' 会被原样注入 Authorization 头，
    requests 会因保留字符 '*' 直接抛 InvalidHeader，导致整批文章生成失败、发布全挂。
    """
    for name in env_names:
        v = (os.environ.get(name) or "").strip()
        if v and v != "***":
            return v
    return default


HY3_API_KEY = _resolve_api_key(_HY3_DEFAULT_KEY, "HY3_API_KEY", "DEEPSEEK_API_KEY")
HY3_BASE_URL = "https://tokenhub.tencentmaas.com/v1/chat/completions"
# ⚠️ 2026-11-03 后台确认：hy3 **已停止 + 免费额度 0% + 计费开关未启用**。
# 这两个常量已无任何真实调用点（orchestrator 曾 import 但全部生成调用都走
# LLM_JSON_CANDIDATES 轮换），保留仅为兼容外部环境变量。**不要再用它们调模型**——
# 真要单点调用请从 data/llm_quota_snapshot.json 里挑 enabled=true 且剩余够的模型。
HY3_MODEL_FLASH = os.environ.get("HY3_MODEL_FLASH", "hy3")   # 已停止，勿用
HY3_MODEL_PRO = os.environ.get("HY3_MODEL_PRO", "hy3")       # 已停止，勿用

# DASHSCOPE（通义千问）已于 2026-12-09 彻底移除：qwen-plus 兜底在 12-04 从候选列表删除后，
# 这里的 KEY/URL 已无任何调用点（orchestrator 只剩 import，已一并清理）。
# **不要把 qwen-plus 加回候选**：它从未出现在 TokenHub 后台截图里，没有免费额度依据，
# 一旦被调用就是纯按量计费（12-04 扣费事故的同类口子）。
UNSPLASH_KEY = os.environ.get("UNSPLASH_ACCESS_KEY", "")
# 图库备选源（2026-11-04 实测：api.pixabay.com / api.pexels.com 从本机与 CI 均可达，
# 而 unsplash 应用还在「In review」、维基与 Openverse 直接超时）。
#   Pixabay：免费 5000 次/小时，注册即用**无需审核**，CC0 类许可允许商用；
#   Pexels ：免费 200 次/小时，同样免审核。
# 两者都只在「新闻源图 + 实体维基」都没凑够时才用，且 query 必须绑定正文实体
# （计划 2.2 禁用随机图库配图）。没有 Key 就走 diagnose 落账，不再静默跳过。
PIXABAY_KEY = os.environ.get("PIXABAY_KEY", "")
PEXELS_KEY = os.environ.get("PEXELS_KEY", "")
FOOTBALL_DATA_KEY = os.environ.get("FOOTBALL_DATA_KEY", "")

FOOTBALL_DATA_BASE = "https://api.football-data.org/v4"

# --- API-Football（RapidAPI）：计划 13.2 补齐亚冠/欧联/欧协联/中超 ---
# 免费档 100 次/日，必须落库缓存；联赛 ID 由 api_football.resolve_league_ids 动态解析。
API_FOOTBALL_KEY = os.environ.get("API_FOOTBALL_KEY", "") or os.environ.get("RAPIDAPI_KEY", "")
API_FOOTBALL_HOST = os.environ.get("API_FOOTBALL_HOST", "api-football-v1.p.rapidapi.com")
# 计划 13.2：football-data.org 免费层不含的赛事，由 API-Football 覆盖
INTERCONTINENTAL_COMPETITIONS = ("亚冠", "欧联", "欧协联", "中超")

# --- 多模型轮换（JSON 依赖型调用，如话题筛选）---
# 排序口径（2026-10-26 起）：**按免费额度到期时间从近到远**——先用快到期的额度，
# 避免「明明有免费流量却在到期日作废」。运行时的实际次序由 utils.call_llm_json
# 依据 data/llm_usage.json 的 free_quota_expires_at 动态重排，本列表只是
# 「无到期字段时的兜底顺序」，两者保持同向，便于人工核对。
#
# 2026-10-26 依据 TokenHub「免费体验」三张截图全量重建（同截图校准 data/llm_usage.json）：
#   ❗ 剔除「后台无免费体验额度」：glm-5.2 / kimi-k2.7-code-highspeed /
#     deepseek-v4-pro-202606 —— 这三个模型在 /v1/models 里存在，但免费体验列表里
#     没有它们，继续用等于**按量计费**（实测不报错、直接扣钱，最危险的一类）。
#   ❌ 剔除「已停止 / 剩余 0%」：hy3、deepseek-v4-pro。
#   ✅ 新增 4 个满额（剩余 100%）免费模型：kimi-k3.1-pro / kimi-k3.1-pro-highspeed /
#     minimax-m3.1-flash / deepseek-v4.1-flash-1017（均 2027-10-26 到期，压末尾储备）。
#   ⚠️ deepseek-v4-flash-0731 后台标「模型待下线」，保留但仅作末位备援。
#
# 2026-11-03 复核（20 个模型全量同步，见 data/llm_quota_snapshot.json + scripts/sync_llm_quota.py）：
#   1) **后台 UI 名 ≠ API ID**：截图显示 `mimo-v2.5-pro`，/v1/models 里实际是
#      `mimo-v2.6-pro` —— 拿 UI 名去调用必 404。本列表一律写 API ID，
#      账本里用 `ui_name` 字段记 UI 名以便下次对账。
#   2) hy3 已确认「已停止 + 剩余 0% + 未启用」，任何情况下都不得进入本列表。
#   3) 实际停用线是 **80%** 不是 90%：LLM_HARD_CAP_TOKENS(80 万) 比
#      LLM_USAGE_THRESHOLD(90%) 更严，谁先到谁生效。下表里
#      deepseek-v4-flash-202605(剩 19.8%) 与 deepseek-v4-pro-0813(剩 13.5%)
#      已越过该线，运行期会被自动跳过（仍保留在列表里，等额度重置后自动复活）。
#   4) 一周(10-26→11-03)总消耗约 38 万 tokens / 1900 万总池 —— **额度不是瓶颈**，
#      最紧的几个是 vision-exp(-31.3pt)、deepseek-flash(-24.6pt)、202605(-21.1pt)。
#
# 2026-10-19 复核：glm 家族「稳定 400」的旧结论不成立——2026-10-08 那次是客户端
# 传 thinking 参数导致推理回显进 content（见 utils._build_body），已修复。
# 模型名可通过环境变量 HY3_ROTATION_MODELS 覆盖（逗号分隔）。
_HY3_ROTATION_MODELS = os.environ.get(
    "HY3_ROTATION_MODELS",
    # 按后台截图重排：到期近→远，同到期日剩余多的在前。
    # 只收「后台有免费额度且计费开关已开通」的；**后台列表里已无此模型的一律移除**
    # （查不到额度 = 按量计费，实测不报错、直接扣钱）。
    # 2026-11-30 移除三个本轮后台已消失的原「待下线」模型：
    #   deepseek-v4-flash-202605 / hy4-preview / deepseek/deepseek-v4-flash-vision-exp。
    # 2026-12-04 再移除两个：
    #   kimi-k2.7-code-highspeed —— 后台三张截图里已查不到（sync 硬校验 #1 会红）；
    #   hy4 —— 免费额度剩 0% **且用户已关闭「开通按量计费」开关**，双重不可用。
    # 同批回归的 kimi-k2.7-code / mimo-v2.6-* / deepseek-v4-flash-0731 等 8 个模型只入快照
    # 与账本、不加回轮换：「加回」是独立的排序决策，先观察一轮，别在对账时顺手改策略。
    # ── 2027-08-11 到期（最早，先用）──
    # 已过 80% 停用线的仍是 deepseek-v4-pro-202606 / deepseek/deepseek-flash /
    # deepseek-v4-pro-0813 三项，运行期自动跳过；仍留列表里，后台额度重置后会复活。
    "minimax-m3,kimi-k3,glm-5.2,"
    "deepseek-v4-pro-202606,"
    # ── 2027-08-27 到期 ──
    "glm-5.3-flash,"
    # ── 2027-09-14 到期 ──
    "glm-5.3,deepseek/deepseek-flash,deepseek-v4-pro-0813,"
    # ── 2027-09-27 到期 ──
    "glm-5.3-flashx,"
    # ── 2027-10-26 到期（一年后，满额储备，正式额度耗尽时才顶上）──
    "kimi-k3.1-pro,kimi-k3.1-pro-highspeed,minimax-m3.1-flash,"
    # ── 2027-11-17 到期（hy4-flash，最晚，免费额度同为 100 万）──
    # hy4（2027-11-09 到期）2026-12-04 起剩 0% + 按量计费开关已关闭，已移出轮换。
    # TPM 1000 万 / RPM 300 只是限流，不是额度，别再抄进 quota_total_tokens。
    "hy4-flash"
).split(",")
# 明确排除（不是忘了，是刻意）：hy3（剩 0% + 计费开关未开通）、
# deepseek-v4-pro（剩 0% + 未开通）、hy4（12-04 起剩 0% + 未开通）。
# 这些在后台仍显示「已上线」，但没有任何免费额度，进了轮换就是纯按量扣钱
# —— 见 verify_llm_quota 的 B 项硬判据。
# 2026-11-30 移除：「待下线」三个（vision-exp / hy4-preview / deepseek-v4-flash-202605）
# 已从后台消失。11-17 时它们只是预告下线、额度还在，所以留在列表里；真下线后
# sync 硬校验会因「快照里没有了」报错，逼着改列表 —— 现在已按报错移除。
# 2026-11-17 移除、11-30 回归：kimi-k2.7-code（94.5%）。账本 stale 由 sync 自动清除，
# 但没加回轮换（加回是独立排序决策）。
# 2026-11-23 移除、11-30 回归：mimo-v2.6-flash（60.7%）、mimo-v2.6-pro（59.1%），同上。
# 12-04 后台重新出现但仍未加回轮换（free 100%，观察一轮再定排序）：
#   deepseek-v4.1-flash-1017 / deepseek-v4-flash-0731 / glm-5.4 / minimax-m4 / step-5 /
#   kimi-k2.7-code / mimo-v2.6-flash / mimo-v2.6-pro。
# 仍查不到的旧模型：deepseek-v4.1-flash、step-5-preview、kimi-k2.8-preview。
# 账本里若仍有它们的记录，sync 会给它们打 stale_since，不自动删 —— 留证据等人工确认。
HY3_ROTATION_MODELS = [m.strip() for m in _HY3_ROTATION_MODELS if m.strip()]

# JSON 调用候选：按上面质量/费用顺序，顺序尝试、额度低于 5% 自动切下一个。
# 2026-12-04 **删除 DASHSCOPE/qwen-plus 兜底**：它是唯一一个「有 key 就进候选、
# 但从未出现在 TokenHub 后台免费体验截图里」的模型 —— 无额度依据、按量计费直接扣钱。
# 2026-12-09 补刀：batch.yml 里 4 处 DASHSCOPE_API_KEY 注入与 DASHSCOPE_KEY/URL 常量
# 一并删除 —— 删了兜底却继续注入 key，等于留一条「有 key 无人用」的休眠口子，
# 下次谁再补个 fallback 就直接复用这条路径。
# 现在候选只来自后台对账过的 HY3_ROTATION_MODELS；运行期 utils._has_quota_evidence
# 是第二道锁（即使有人用 env 覆盖轮换列表塞进陌生模型，也会因缺少后台证据被拒调）。
LLM_JSON_CANDIDATES = [
    (HY3_BASE_URL, HY3_API_KEY, model) for model in HY3_ROTATION_MODELS
]

# --- LLM 免费额度管理 ---
# 多模型轮换的额度规则（2026-10-26 调整）：
#   1) 阈值 THRESHOLD：某模型已用 >= 阈值（默认 0.90 = 剩余 <=10%）时跳过，切下一个。
#   2) 硬上限 HARD_CAP：本地累计到该 tokens 数即视为耗尽（保险丝，防本地计数失真导致超额）。
#   3) 切换顺序：先按**免费额度到期时间近→远**（快的先用完，别让它作废），
#      同到期日按剩余额度降序；「近期连续失败」的模型一律沉底（见 LLM_FAIL_STREAK_TTL_HOURS）。
# 到期时间写在 data/llm_usage.json 的 free_quota_expires_at（人工按后台截图校准）。
LLM_USAGE_FILE = PROJECT_ROOT / "data" / "llm_usage.json"
LLM_FREE_QUOTA_TOKENS = int(os.environ.get("LLM_FREE_QUOTA_TOKENS", "1000000"))
LLM_USAGE_THRESHOLD = float(os.environ.get("LLM_USAGE_THRESHOLD", "0.90"))
# 单模型本地累计硬上限（tokens）：到线即切走（默认 80 万 = 80%）。
# 设得比 threshold 略低，作为「本地计数与后台对不上」时的保险丝。
LLM_HARD_CAP_TOKENS = int(os.environ.get("LLM_HARD_CAP_TOKENS", "800000"))
# 切换排序：True=按「到期时间近→远，同到期日剩余降序」；False=保持原候选顺序。
LLM_SORT_BY_REMAINING = os.environ.get("LLM_SORT_BY_REMAINING", "1").lower() not in ("0", "false", "no")
# 到期时间优先排序（2026-10-26 新增）：关掉则退回「仅按剩余额度降序」。
LLM_SORT_BY_EXPIRY = os.environ.get("LLM_SORT_BY_EXPIRY", "1").lower() not in ("0", "false", "no")
# 失败沉底的时效：只有最近 N 小时内的失败才计入排序惩罚，超期自动失效。
# 理由（2026-10-26 实测）：TokenHub 19 个候选当天全部能返回干净 JSON，但账本里
# 15 个模型背着 3~4 次历史 fail_streak 被永久沉底、一个月没被调用过。
# 不设期限的失败记录 = 把一次性故障变成永久拉黑。
LLM_FAIL_STREAK_TTL_HOURS = float(os.environ.get("LLM_FAIL_STREAK_TTL_HOURS", "24"))

# --- WxPusher ---
WXPUSHER_APPTOKEN = os.environ.get("WXPUSHER_APPTOKEN", "")
WXPUSHER_UID = os.environ.get("WXPUSHER_UID", "")

# --- Competition IDs (football-data.org v4) ---
COMPETITION_IDS = {
    "英超": 2021, "西甲": 2014, "意甲": 2019, "德甲": 2002, "法甲": 2015, "欧冠": 2001,
    "世界杯": 2000,
}

# --- GZH (公众号) keyword groups for trending detection ---
GZH_KEYWORD_GROUPS = [
    "足球",
    "世界杯,2026世界杯,世界杯揭幕战,世界杯小组赛",
    "英超,欧冠,转会",
    "梅西,C罗,姆巴佩,哈兰德,内马尔,萨拉赫",
    "足球,冲突,争议,红牌,绝杀,逆转",
    "转会,签约,续约,离队,绯闻,花边,冲突,下课",
    "世界杯,冷门,黑马,淘汰,出线",
]

GZH_TRANSFER_KEYWORDS = [
    "足球转会,重磅签约,天价转会",
    "梅西,C罗,姆巴佩,哈兰德,内马尔,转会绯闻",
    "足球,下课,换帅,新任主帅",
    "续约,离队,解约金,免签",
    "球员花边,场外新闻,女友,冲突",
    "足球八卦,转会流言,传闻",
]

GZH_NOISE_PATTERNS = [
    # Game/virtual football (not real matches)
    "三角洲", "实况足球", "FIFA", "足球经理", "FM", "梦幻足球",
    # Non-football sports
    "乒乓球", "樊振东", "孙颖莎", "王楚钦", "马龙", "国乒",
    "辽篮", "郭艾伦", "赵继伟", "CBA", "男篮", "广东宏远", "华南虎",
    "和平精英", "王者荣耀", "英雄联盟", "LPL",
    # Non-sports
    "纳斯达克", "IPO", "股票", "基金", "利率",
    "GLM-", "AI模型", "大模型",
    # Chinese football drama (not match/tournament analysis)
    "董路", "宋凯",
    # Geopolitics/news (not football)
    "伊朗方面", "伊朗宣布",
    # Marketing/PR analysis (not football content)
    "品牌营销", "营销妙手", "营销格局",
]

# --- Wikipedia / Footyrenders entity mappings ---
WIKI_PLAYERS = {
    "姆巴佩": "Kylian_Mbappé", "梅西": "Lionel_Messi", "C罗": "Cristiano_Ronaldo",
    "c罗": "Cristiano_Ronaldo", "哈兰德": "Erling_Haaland", "内马尔": "Neymar",
    "萨拉赫": "Mohamed_Salah", "德布劳内": "Kevin_De_Bruyne",
    "贝林厄姆": "Jude_Bellingham", "维尼修斯": "Vinícius_Júnior",
    "孙兴慜": "Son_Heung-min", "凯恩": "Harry_Kane",
    "莱万": "Robert_Lewandowski", "莫德里奇": "Luka_Modrić",
    "帕尔默": "Cole_Palmer", "福登": "Phil_Foden", "亚马尔": "Lamine_Yamal", "穆夏拉": "Jamal_Musiala",
}

WIKI_TEAMS = {
    "阿森纳": "Arsenal_F.C.", "曼城": "Manchester_City_F.C.", "利物浦": "Liverpool_F.C.",
    "曼联": "Manchester_United_F.C.", "切尔西": "Chelsea_F.C.", "热刺": "Tottenham_Hotspur_F.C.",
    "巴萨": "FC_Barcelona", "皇马": "Real_Madrid_CF", "马竞": "Atlético_Madrid",
    "拜仁": "FC_Bayern_Munich", "多特": "Borussia_Dortmund", "国米": "Inter_Milan",
    "AC米兰": "AC_Milan", "尤文": "Juventus_FC", "巴黎": "Paris_Saint-Germain_F.C.",
}

FOOTYRENDERS_PLAYERS = {
    "messi": "lionel-messi", "ronaldo": "cristiano-ronaldo", "mbappe": "kylian-mbappe",
    "haaland": "erling-braut-haaland", "neymar": "neymar-jr", "salah": "mohamed-salah",
    "debruyne": "kevin-de-bruyne", "bellingham": "jude-bellingham",
    "vinicius": "vinicius-junior", "vini": "vinicius-junior",
}

# --- Batch content type assignments (Deprecated v1, kept for test compat) ---
BATCH_TYPES = {
    "morning": ["热点球评", "八卦趣事"],
    "noon": ["转会资讯", "排行榜"],
    "evening": ["战术解析", "八卦趣事"],
}

# --- 单批篇数纪律（策略手册 第五章 / 完善计划 12.1）---
# 依据：策略手册第五章「供给收缩」——日更从 8-11 篇压到 6-8 篇
# （晨读 2-3 篇、午间 2-3 篇、晚间 2 篇）；完善计划 12.1——「日更 6 至 8 篇可稳定不断供」。
# 落法：常态每批 2 篇（日合计 6 篇），仅在周四或 S 级事件允许单批加到手册上限；
# 手册对晚间固定 2 篇，故晚间不加发。加发须写明原因并留痕，周内不超过 2 次。
# 执行细节见 batch_quota.py；本块是唯一权威数值来源，勿在别处硬编码。
BATCH_QUOTA = {
    "normal_max": 2,
    "uplift": {"morning": 3, "noon": 3, "evening": 2},
    "daily_min": 6,
    "daily_max": 8,
    "uplift_reasons": ("thursday_boost", "s_level_event"),
    "uplift_weekly_limit": 2,
    "thursday_weekday": 3,          # 0=周一 … 3=周四
    "source": "策略手册 第五章 / 完善计划 12.1",
}

# --- Batch Column Configuration (v2: Column System) ---
# Each batch has 2 unique "columns" (栏目). A column defines the complete
# reader-facing identity: topic domain, writing format, tone, word count,
# and interaction pattern. Six columns, zero overlap across all batches.
#
# DATA SOURCE HINT per column:
#   "match_preferred" = try match data first, fall back to GZH
#   "gzh_preferred"   = try GZH first, enrich with match context if available
#   "gzh_only"         = always use GZH pool regardless of match availability
#
# NOTE: max_articles 为「当日实际高质量话题数」的硬上限，常态取 BATCH_QUOTA.normal_max，
#       加发时取 BATCH_QUOTA.uplift[批次]；勿再改回固定高值（会突破日更 6-8 篇纪律）。

BATCH_CONFIG = {
    "morning": {
        "name": "晨读",
        "time": "08:00",
        # 常态 2 篇；周四或 S 级事件可加发到 3 篇（见 BATCH_QUOTA / batch_quota.py）
        "max_articles": 2,
        "reader_scenario": "通勤/早咖啡，需要快速了解发生了什么",
        "overall_tone": "轻快、信息密度高、适合碎片化阅读",
        "slots": [
            {
                "slot": 0,
                "column_id": "chen-du-kuai-xun",
                "column_name": "晨读快讯",
                "icon": "📰",
                "topic_domain": "足球快讯",
                "topic_guidance": "3-5条最新足球短消息加一句话辣评。可以是一条比赛结果+一条转会动态+一条花边/争议新闻。像微信群里的足球老哥早上发的第一条消息。每条独立成块，短句快节奏。",
                "writing_style": "群聊播报体",
                "style_detail": "每条消息3-5句，格式为【事件概述】+一句话老六辣评。短句、快节奏、有信息量但不啰嗦。像一个人肉RSS但有态度。禁止长篇大论，每条独立成块。",
                "word_count": [300, 500],
                "interaction_type": "prediction_poll",
                "interaction_guidance": "文末把判断抛给读者：'你觉得XX这笔转会能成吗？'，自己先给判断，再说理由。",
                "data_source_hint": "match_preferred",
            },
            {
                "slot": 1,
                "column_id": "hua-ti-lei-tai",
                "column_name": "话题擂台",
                "icon": "🥊",
                "topic_domain": "足球争议话题",
                "topic_guidance": "一个有争议的足球话题，列出正反两方观点，最后给出老六的判断和理由。话题要能让读者看完后立刻想去评论区表态。适合的话题：'XX该不该下课''XX转会到底值不值''VAR到底该不该废除'等。",
                "writing_style": "烧烤摊辩论体",
                "style_detail": "先摆出争议话题（一句话定调）→ 正方观点（2-3个论据）→ 反方观点（2-3个论据）→ 老六亮明态度（核心论据）→ 邀请读者说出自己的判断。语气像烧烤摊上和朋友抬杠，可以激动但不说脏话。必须给双方都有说话的机会，但最后必须有你自己的态度。",
                "word_count": [400, 600],
                "interaction_type": "side_taking_vote",
                "interaction_guidance": "文末把判断抛给读者：'你更认哪一边？我先说我的判断和理由——…'",
                "data_source_hint": "gzh_preferred",
            },
        ],
    },
    "noon": {
        "name": "午间",
        "time": "12:00",
        # 常态 2 篇；周四或 S 级事件可加发到 3 篇（午间为主投时段，手册上限 2-3）
        "max_articles": 2,
        "reader_scenario": "午休刷手机，需要快速了解上午发生了什么",
        "overall_tone": "信息密度高、快节奏、适合午休碎片阅读",
        "slots": [
            {
                "slot": 0,
                "column_id": "wu-jian-kuai-xun",
                "column_name": "午间快讯",
                "icon": "⚡",
                "topic_domain": "足球快讯",
                "topic_guidance": "上午最新足球消息精选：比赛结果、转会动态、突发事件。用短句快节奏呈现，每条独立成块，每条包含事件概述+一句话老六辣评。像中午在食堂打开手机扫一眼就知道上午发生了什么。",
                "writing_style": "群聊播报体",
                "style_detail": "3-5条消息，每条3-5句。格式：【事件概述】+ 一句话老六辣评。短句、快节奏、有信息量但不啰嗦。每条独立成块。",
                "word_count": [300, 500],
                "interaction_type": "prediction_poll",
                "interaction_guidance": "文末列三个选项让读者挑：'今天上午最劲爆的消息是？A.XX B.XX C.XX，我选A，你呢？'",
                "data_source_hint": "match_preferred",
            },
            {
                "slot": 1,
                "column_id": "re-dian-su-ping",
                "column_name": "热点速评",
                "icon": "🔥",
                "topic_domain": "足球热点评论",
                "topic_guidance": "从上午的比赛/新闻中选一个最值得聊的话题，快速给出观点和点评。不是深度分析，是'看完比赛后和朋友说的第一句话'。可以是一场精彩比赛的快速复盘，也可以是一个转会传闻的犀利点评。",
                "writing_style": "赛后快刀体",
                "style_detail": "直接砸观点不铺垫 → 2-3个论据支撑 → 亮明立场。像从沙发上跳起来说的第一句话，锋利不留余地。500字以内，短平快。",
                "word_count": [400, 600],
                "interaction_type": "side_taking_vote",
                "interaction_guidance": "文末说：'我这话是不是太极端了？你先说说你的判断，我先来——…'",
                "data_source_hint": "match_preferred",
            },
        ],
    },
    "evening": {
        "name": "晚间",
        "time": "18:00",
        # 常态 2 篇；手册对晚间固定 2 篇，故晚间不加发
        "max_articles": 2,
        "reader_scenario": "下班通勤/晚饭后刷手机，需要爽感和谈资",
        "overall_tone": "有观点、有情绪、适合截图转发和评论区讨论",
        "slots": [
            # Slots are dynamically selected from EVENING_COLUMN_POOL at runtime.
            # Defaults below act as fallback if dynamic selection fails.
            {
                "slot": 0,
                "column_id": "world-cup-daily",
                "column_name": "世界杯日报",
                "icon": "📰",
                "topic_domain": "世界杯日报",
                "topic_guidance": "当天世界杯比赛的高光时刻、冷门结果、名场面汇总。像赛后集锦的文字版，给下班没看球的读者补课。覆盖当天世界杯关键节点，每场2-3句话抓重点，开头一句话总结今天的'主旋律'。",
                "writing_style": "快讯集锦体",
                "style_detail": "像在看赛后集锦的文字版。按比赛分块，每块2-3句话+一个记忆点。快节奏有信息量有观点。开头一句话总结今天世界杯的主旋律。非世界杯期间可改为当日俱乐部比赛集锦。",
                "word_count": [400, 600],
                "interaction_type": "prediction_poll",
                "interaction_guidance": "文末预测明天比赛：'明天XX对XX，你觉得谁能赢？评论区说说你的判断，我先来——…'",
                "data_source_hint": "gzh_only",
            },
            {
                "slot": 1,
                "column_id": "laoliu-hot-take",
                "column_name": "老六辣评",
                "icon": "🔥",
                "topic_domain": "足球热点辣评",
                "topic_guidance": "当天最热的一个足球话题，给出老六的犀利观点。可以怼人、可以拆台、可以力排众议。但要基于事实，怼得有道理。适合：某队的迷之操作、某球员的争议表现、某教练的神奇换人、某媒体的双标报道。",
                "writing_style": "脱口秀吐槽体",
                "style_detail": "像足球吐槽大会的单人版。开篇直接开火，用事实当子弹。可以有情绪但不能只有情绪——每句吐槽后面跟一句事实依据。节奏像脱口秀，有铺垫有爆点。结尾让人想截图转发。",
                "word_count": [400, 600],
                "interaction_type": "side_taking_vote",
                "interaction_guidance": "文末邀请反驳：'同意我的，说说你的理由；觉得我在瞎说的，更要说。评论区见。'",
                "data_source_hint": "gzh_only",
            },
        ],
    },
}

# --- Evening Column Pool (晚间栏目池) ---
# The evening batch dynamically picks 2 columns from this pool based on daily
# GZH trending data. An LLM call scores each column against todayʼs hot topics
# and selects the two with the richest source material.
EVENING_COLUMN_POOL = [
    {
        "slot": -1,  # assigned at runtime
        "column_id": "world-cup-daily",
        "column_name": "世界杯日报",
        "icon": "📰",
        "topic_domain": "世界杯日报",
        "topic_guidance": "当天世界杯比赛的高光时刻、冷门结果、名场面汇总。像赛后集锦的文字版，给下班没看球的读者补课。覆盖当天世界杯关键节点，每场2-3句话抓重点，开头一句话总结今天的'主旋律'。非世界杯期间可改为当日俱乐部比赛集锦。",
        "writing_style": "快讯集锦体",
        "style_detail": "像在看赛后集锦的文字版。按比赛分块，每块2-3句话+一个记忆点。快节奏有信息量有观点。开头一句话总结今天的主旋律。",
        "word_count": [400, 600],
        "interaction_type": "prediction_poll",
        "interaction_guidance": "文末预测明天比赛：'明天XX对XX，你觉得谁能赢？评论区说说你的判断，我先来——…'",
        "data_source_hint": "gzh_only",
    },
    {
        "slot": -1,
        "column_id": "laoliu-hot-take",
        "column_name": "老六辣评",
        "icon": "🔥",
        "topic_domain": "足球热点辣评",
        "topic_guidance": "当天最热的一个足球话题，给出老六的犀利观点。可以怼人、可以拆台、可以力排众议。但要基于事实，怼得有道理。适合：某队的迷之操作、某球员的争议表现、某教练的神奇换人、某媒体的双标报道。",
        "writing_style": "脱口秀吐槽体",
        "style_detail": "像足球吐槽大会的单人版。开篇直接开火，用事实当子弹。可以有情绪但不能只有情绪——每句吐槽后面跟一句事实依据。节奏像脱口秀，有铺垫有爆点。结尾让人想截图转发。",
        "word_count": [400, 600],
        "interaction_type": "side_taking_vote",
        "interaction_guidance": "文末邀请反驳：'同意我的，说说你的理由；觉得我在瞎说的，更要说。评论区见。'",
        "data_source_hint": "gzh_only",
    },
    {
        "slot": -1,
        "column_id": "var-debate",
        "column_name": "争议裁判室",
        "icon": "🟥",
        "topic_domain": "裁判争议与规则讨论",
        "topic_guidance": "近期引发争议的裁判判罚、VAR介入、红黄牌决策。分析判罚对错、规则依据、对比赛结果的影响。要有视频回放式的细节描述，让读者仿佛看了慢动作。可以对比不同联赛的判罚尺度，让读者有参与感。",
        "writing_style": "慢镜回放体",
        "style_detail": "像在VAR房间里看回放。先描述争议画面（细节到动作、角度、接触点），然后分析规则依据，最后给出判断。可以有立场但必须讲清规则逻辑。结尾问读者：'如果你是裁判，你怎么判？'",
        "word_count": [400, 600],
        "interaction_type": "side_taking_vote",
        "interaction_guidance": "文末抛判断：'你觉得这是点球吗？先说判断再说理由，我先来——…'",
        "data_source_hint": "gzh_only",
    },
    {
        "slot": -1,
        "column_id": "transfer-radar",
        "column_name": "转会雷达",
        "icon": "📡",
        "topic_domain": "转会传闻与球员身价",
        "topic_guidance": "近期最热的转会绯闻、球员身价变动、豪门引援目标。不只说'谁要转会'，更要分析转会背后的逻辑：球队为什么需要他、他能带来什么、转会费是否合理、对各方的影响。区分消息级别：官宣 > 权威记者 > 传闻。",
        "writing_style": "内幕分析体",
        "style_detail": "像球队经理在评估一笔交易。每条转会传闻按'消息来源 → 球员分析 → 球队需求 → 转会可能性 → 影响评估'的结构展开。用'据[来源]''按这个逻辑''如果成了的话'区分消息级别。不确定的就说不知道，不硬装大明白。",
        "word_count": [400, 600],
        "interaction_type": "prediction_poll",
        "interaction_guidance": "文末预测：'你觉得XX这笔转会能成吗？评论区说说你的理由。'",
        "data_source_hint": "gzh_only",
    },
    {
        "slot": -1,
        "column_id": "fan-life",
        "column_name": "球迷众生相",
        "icon": "🎭",
        "topic_domain": "球迷文化与场外趣事",
        "topic_guidance": "世界杯期间的球迷反应、社交媒体神评论、看台趣事、球员场外生活。选题要有'人味'——让人笑、让人感动、让人有共鸣。适合：球迷的神回复合集、看台上的感人瞬间、球员和球迷的互动、世界杯带来的趣事。",
        "writing_style": "人间观察体",
        "style_detail": "像在球场边观察人间百态。用细节和画面说话，少评论多展示。可以有幽默感但不能嘲笑球迷的真情实感。每个故事要有画面感，让读者觉得'我也在现场就好了'。",
        "word_count": [400, 600],
        "interaction_type": "share_your_story",
        "interaction_guidance": "文末邀请分享：'你在现场看过最难忘的一场比赛是什么？评论区说说，看看谁的回忆最绝。'",
        "data_source_hint": "gzh_only",
    },
    # 转会密探：转会窗期间的转会流言、谈判进展、球员去向
    {
        "slot": -1,
        "column_id": "transfer-scout",
        "column_name": "转会密探",
        "icon": "🔍",
        "topic_domain": "转会传闻与流言",
        "topic_guidance": "最新转会动态、球员续约谈判、转会窗流言汇总。每个转会消息用短快方式呈现：①谁想买谁 ②报价多少 ③成行概率 ④老六点评。重点突出：金额、球员态度、竞争俱乐部。",
        "writing_style": "流言快报体",
        "style_detail": "像足球转会窗的实时流言板。每条转会消息2-4句话：球员名+俱乐部→报价/条件→进展→老六一针见血的点评。快节奏、信息密、适合碎片阅读。",
        "word_count": [400, 600],
        "interaction_type": "voting",
        "interaction_guidance": "文末让读者打分：'这交易你打几分？1-5分，评论区告诉我，我先来——'",
        "data_source_hint": "transfer_preferred",
    },
]

# Map new column names to legacy content types for metadata compatibility
CONTENT_TYPE_TO_COLUMN = {
    "晨读快讯": "热点球评",
    "话题擂台": "八卦趣事",
    "数据盘点": "排行榜",
    "深水区": "战术解析",
    # Evening pool (动态选择)
    "世界杯日报": "热点球评",
    "老六辣评": "八卦趣事",
    "争议裁判室": "八卦趣事",
    "转会雷达": "转会资讯",
    "转会密探": "转会资讯",
    "球迷众生相": "八卦趣事",
}

# --- Data availability fallback ---
FALLBACK_MAP = {
    "热点球评": "战术解析",
    "排行榜": "八卦趣事",
}

# --- All content types ---
ALL_CONTENT_TYPES = ["八卦趣事", "转会资讯", "战术解析", "热点球评", "排行榜"]

# --- Weekly Column Rotation (周一=0, 周日=6) ---
# Each day has a column theme that layers on top of one article in the batch
WEEKLY_COLUMNS = {
    0: {"slug": "du-she-bang", "name": "毒舌榜", "icon": "🔪",
        "description": "带排名的犀利点评，不是Excel是态度",
        "best_with": ["排行榜", "热点球评"],
        "style": "排名体：每个条目3-5句话，毒舌但不刻薄，用对比制造笑点，最后一句必须是让人忍不住截图的吐槽"},
    1: {"slug": "zhan-shu-hei-ban", "name": "战术黑板", "icon": "📋",
        "description": "把复杂战术翻译成球迷能吹牛的大白话",
        "best_with": ["战术解析"],
        "style": "教书体：先抛一个反常识的战术发现，然后用生活类比解释（'就像打游戏选错装备一样'），最后给一个能记住的结论"},
    2: {"slug": "zhuan-hui-cha-shui-jian", "name": "转会茶水间", "icon": "☕",
        "description": "转会传闻的八卦解读，不只说发生了什么，要说这意味着什么",
        "best_with": ["转会资讯", "八卦趣事"],
        "style": "吃瓜体：像和同事在茶水间聊八卦，有消息来源但不说教，用'据说''按这趋势''老六推测'区分消息级别，结尾必带一句损人的调侃"},
    3: {"slug": "hui-yi-sha", "name": "老六回忆杀", "icon": "📼",
        "description": "勾起球迷共同记忆的怀旧故事",
        "best_with": ["八卦趣事", "热点球评"],
        "style": "故事体：从一个具体的画面或瞬间切入（'我还记得那天穿着谁的球衣'），用细节勾回忆，以怀旧但不煽情的语气收尾，让读者在评论区晒自己的记忆"},
    4: {"slug": "zhou-mo-yu-re", "name": "周末预热", "icon": "🔥",
        "description": "本周末最值得关注的比赛，制造期待感",
        "best_with": ["热点球评", "战术解析"],
        "style": "预告体：像在群里约球友看球，列出'为什么这场必看'的3个理由（必须有一个跟数据无关、跟情绪有关的理由），结尾号召评论区晒看球计划"},
    5: {"slug": "sai-hou-kuai-dao", "name": "赛后快刀", "icon": "⚡",
        "description": "比赛结束后的第一时间犀利点评",
        "best_with": ["热点球评", "八卦趣事"],
        "style": "快刀体：开头直击最刺激的30秒画面，不铺垫不废话，观点锋利不留余地，像刚看完球从沙发上跳起来说的第一句话"},
    6: {"slug": "zhou-mo-fu-pan", "name": "周末复盘", "icon": "🔍",
        "description": "周末比赛的整体回顾和趋势洞察",
        "best_with": ["战术解析", "排行榜"],
        "style": "复盘体：从一个被大多数人忽略的数据或画面切入，串联周末多场比赛提炼一个共同趋势，让读者感觉'这个角度我怎么没想到'"},
}
