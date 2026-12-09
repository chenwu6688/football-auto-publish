"""槽位反推供给 + 选题数字核对（2026-12-09）。

## 两处红灯的同一个病根

`verify_batch_mix`（data 槽 53/82 批降级）与 `verify_title_anchor`（锚点 24.5%）
看似两个指标，实测是同一件事：**数据对比型根本没有供给**。

三层证据：
1. 选题 prompt 的 `content_type` 枚举写的是「热点球评/转会资讯/排行榜/八卦趣事/战术解析」
   —— **没有「数据对比」**，所以 data 槽永远只剩排行榜可选；
2. `select_topics(preferred_types=...)` 收下参数后一次都没用过，调用点还写死 `None`
   —— 两侧都当它不存在（同 `title_gate.check(cfg=)` 的老毛病：参数被接收就必须生效）；
3. 数据对比来自新闻而非比赛，没有事实卡 → `title_brief.numbers` 恒空 →
   标题只能写静态量 → 锚点 0 命中。

## 本轮口径

- 槽位需求由 `batch_mix.required_types` 单点派生，注入选题 prompt；
- LLM 只能从素材里**摘**数字（`key_numbers`），摘完必须回素材核对，
  找不到就当它没说过（**必要条件**，充分性由正文层 fact_assert 兜）；
- 素材读不到时清空并标 `_numbers_unverified`（未判定 ≠ 通过）。
"""

import pytest

import batch_mix
import orchestrator as O
import title_brief
import title_gate


class TestRequiredTypes:
    """槽位需求必须与分配侧同源，不能两处各写一份类型表。"""

    def test_two_articles_need_main_and_data(self):
        groups = batch_mix.required_types(2)
        assert len(groups) == 2
        assert groups[0] == batch_mix.SLOT_TYPES["main"]
        assert groups[1] == batch_mix.SLOT_TYPES["data"]

    def test_data_slot_asks_for_数据对比(self):
        """枚举里没有「数据对比」是 53/82 批降级的直接原因，这里锁死它必须被点名。"""
        assert "数据对比" in batch_mix.required_types(2)[1]

    def test_zero_articles_need_nothing(self):
        assert batch_mix.required_types(0) == []

    def test_groups_are_not_a_second_copy(self):
        for n in (2, 3, 4):
            for g in batch_mix.required_types(n):
                assert g in batch_mix.SLOT_TYPES.values()


class TestVerifyTopicNumbers:
    """选题自报数字必须能在素材里找到，否则丢弃。"""

    MATCH = {
        "news_articles": [
            {"title": "亚足联3队外战丢15球，近5轮1胜"},
            {"title": "曼城579对96，裁决周日公布"},
        ],
        "all_fixtures": [],
    }

    def _one(self, numbers):
        t = {"title": "T", "key_numbers": numbers}
        O._verify_topic_numbers([t], self.MATCH)
        return t["key_numbers"]

    def test_keeps_numbers_that_appear_in_material(self):
        kept = self._one(["近5轮1胜", "579对96"])
        assert kept == ["近5轮1胜", "579对96"]

    def test_drops_invented_number(self):
        """没在素材里出现的数字一律不算 —— 这是标题编造的唯一入口。"""
        assert self._one(["梅西8座金球"]) == []

    def test_drops_item_without_any_digit(self):
        assert self._one(["外战全败"]) == []

    def test_string_form_accepted(self):
        assert self._one("579对96") == ["579对96"]

    def test_dirty_items_do_not_crash(self):
        t = {"title": "T", "key_numbers": [None, "", 3.5, {"x": 1}, "近5轮1胜"]}
        O._verify_topic_numbers([t], self.MATCH)
        assert t["key_numbers"] == ["近5轮1胜"]

    def test_missing_material_is_unverified_not_pass(self):
        """素材读不到 → 清空并标记未判定，不能当作「都核对过了」。"""
        t = {"title": "T", "key_numbers": ["近5轮1胜"]}
        kept, dropped = O._verify_topic_numbers([t], {})
        assert (kept, dropped) == (0, 1)
        assert t["key_numbers"] == []
        assert t.get("_numbers_unverified") is True

    def test_non_dict_topic_skipped(self):
        kept, dropped = O._verify_topic_numbers([None, "x", 3], self.MATCH)
        assert (kept, dropped) == (0, 0)

    def test_returns_counts(self):
        assert O._verify_topic_numbers(
            [{"key_numbers": ["近5轮1胜", "梅西8座金球"]}], self.MATCH) == (1, 1)


class TestSupplyChainEndToEnd:
    """A（槽位需求）与 B（过程型数字）必须能真的接上。

    只测各自函数还不够：数据对比稿的锚点能不能出来，取决于
    「选题给数字 → 核对 → brief 分组 → has_anchor → 允许重拟」这条链没断。
    """

    def test_verified_numbers_make_brief_anchored(self):
        t = {"title": "亚足联3队外战丢15球", "content_type": "数据对比",
             "key_numbers": ["近5轮1胜", "连丢15球", "50万欧"]}
        O._verify_topic_numbers([t], TestVerifyTopicNumbers.MATCH)
        assert t["key_numbers"], "素材里明明有，不该被清空"
        brief = title_brief.brief_text(t)
        assert title_gate.has_anchor(brief), "过程型数字进了 brief，锚点门就该打开"

    def test_static_only_topic_stays_unanchored(self):
        """只有静态数字时不制造锚点，repick_for_anchor 会如实跳过（不许编）。"""
        t = {"title": "某球员转会", "content_type": "转会资讯",
             "key_numbers": ["5000万欧", "5年合同"]}
        O._verify_topic_numbers([t], {"news_articles": [{"title": "某球员签下5年合同"}]})
        brief = title_brief.brief_text(t)
        assert not title_gate.has_anchor(brief)
        assert not O._anchor_material(t)


class TestPromptEnumeration:
    """content_type 枚举必须含「数据对比」，否则 data 槽无候选。"""

    def test_selector_prompt_lists_数据对比(self):
        import inspect
        src = inspect.getsource(O.select_topics)
        assert "数据对比" in src

    def test_preferred_types_is_actually_used(self):
        """参数被接收就必须生效：函数体里要出现它的名字（不能只躺在签名里）。"""
        import inspect
        src = inspect.getsource(O.select_topics)
        body = src.split(")", 1)[1]
        assert "preferred_types" in body, "preferred_types 只声明未使用（11-09 同类事故）"


class TestMaterialSufficiencyKeepsVerifiedDataTopic:
    """素材充分性层不许把「已被核对过数字的赛前数据对比」当素材不足丢掉。

    2026-12-09 真机试跑抓出来的误杀：新闻源给出唯一一条数据对比候选
    「没想到梅莱尔20场4红，马竞客战PSV要过心理关」，
    在 `_check_topic_material_sufficiency` 被丢弃，理由是
    「正文要素要比赛细节，素材中无对应的已结束比赛数据」。

    为什么这是误杀：判据里 `match_detail_kw` 含「红牌/黄牌/点球」，这三个词在
    **裁判数据**（近20场4红102黄4点）里天天出现，与「要进球者名单/控球率」
    不是一回事；而 `has_finished_team` 只认已完赛球队——**赛前**数据对比天然不满足。
    于是 data 槽永远拿不到候选，选题侧改了也白改。
    """

    MATCH = {
        "news_articles": [
            {"title": "PSV埃因霍温vs马德里竞技裁判哈利勒-梅莱尔数据：近20场4红102黄4点"},
        ],
        "all_fixtures": [],      # 赛前：今天没有已完赛比赛
        "fixtures_by_league": {},
    }

    def _topic(self, numbers, **kw):
        t = {"title": "没想到梅莱尔20场4红，马竞客战PSV要过心理关",
             "angle": "裁判出牌率高，红牌风险",
             "content_type": "数据对比",
             "key_numbers": numbers}
        t.update(kw)
        return t

    def test_verified_numbers_survive(self):
        t = self._topic(["近20场4红102黄4点"])
        O._verify_topic_numbers([t], self.MATCH)
        assert t["key_numbers"], "数字在素材里出现过，不该被清"
        out = O._check_topic_material_sufficiency([t], self.MATCH)
        assert out == [t], "已核对数字的赛前数据对比被误判为素材不足"

    def test_without_numbers_still_dropped(self):
        """不放松：没有可核对数字、又要比赛细节的稿，照旧丢。"""
        t = self._topic([])
        assert O._check_topic_material_sufficiency([t], self.MATCH) == []

    def test_unverified_material_does_not_exempt(self):
        """素材读不到（_numbers_unverified）不算证据 —— 未判定 ≠ 通过。"""
        t = self._topic(["近20场4红102黄4点"], _numbers_unverified=True)
        assert O._check_topic_material_sufficiency([t], self.MATCH) == []

    def test_transfer_topic_still_passes_without_numbers(self):
        """原有的非比赛豁免不能被这条改动挤掉。"""
        t = {"title": "某球员转会", "angle": "转会传闻", "content_type": "转会资讯"}
        assert O._check_topic_material_sufficiency([t], self.MATCH) == [t]


class TestDigitSnippets:
    """素材正文进 prompt 的取句规则（2026-12-09 真战报试跑定下来的）。

    这一层决定「模型能不能看见过程数据」。第一版按「超长就跳过」处理，
    结果战报里最值钱的那句「比赛第90+2分钟，0-1落后的町田…门将飞身踹射」
    因为太长被丢，喂进去只剩「15:00」「0-0」，锚点于是永远 0。
    """

    def test_process_sentence_comes_first(self):
        body = ("直播吧12月6日讯 今天15点进行，町田主场迎战冈山。"
                "15:00，J联赛第18轮。"
                "比赛第90+2分钟，0-1落后的町田获得角球，门将谷晃生飞身踹射破门。")
        got = O._take_digit_snippets(body, budget={"chars": 1500, "articles": 0})
        assert got, "正文里有过程句，不该返回空"
        assert "90+2" in got[0], f"过程句必须排第一（模型注意力优先），实际：{got}"

    def test_long_sentence_keeps_the_number_window(self):
        body = "比赛第90+2分钟，0-1落后的町田泽维亚获得角球，门将谷晃生前插到禁区内一记飞身踹射破门"
        got = O._take_digit_snippets(body, budget={"chars": 1500, "articles": 0})
        assert got and "第90+2分钟" in got[0], f"长句不能整句丢，实际：{got}"

    def test_dateline_is_stripped(self):
        got = O._take_digit_snippets("直播吧12月6日讯 上海海港5-1击败云南玉昆",
                                     budget={"chars": 1500, "articles": 0})
        assert got and not got[0].startswith("直播吧"), f"电头没剥掉：{got}"

    def test_pure_time_sentence_filtered(self):
        """「北京时间12月6日13:00」这种只有时间的句子，摘出来只会污染 key_numbers。"""
        got = O._take_digit_snippets("北京时间12月6日13:00", budget={"chars": 1500, "articles": 0})
        assert got == []

    def test_budget_stops_output(self):
        budget = {"chars": 20, "articles": 0}
        got = O._take_digit_snippets("第10分钟破门。第20分钟扳平。第30分钟反超。", budget=budget)
        assert sum(len(x) for x in got) < 20 + 48, "预算封不住，prompt 会被撑爆"

    def test_empty_text_returns_empty(self):
        assert O._take_digit_snippets("", budget={"chars": 1500, "articles": 0}) == []
