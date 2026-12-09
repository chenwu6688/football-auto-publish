"""数字口径三项：反差排序 / 主数字 / 参照系核对 / 指标表 / 口径声明。

## 为什么这五个放在一个文件里

它们出自同一次对标（2026-12-09，虎扑 [流言板] / 懂球帝技术统计 / SofaScore
`by the numbers`），共同回答一个问题：**「数字写对了」和「数字有用」不是一回事**。

四家头部的共同做法有两条可验证的：
  ① 标题只放 2-3 个**最不像结果**的指标差（虎扑 40 项指标，标题只取 3 项）；
  ② 每个绝对数字都配参照系（懂球帝「场均1.43张，中甲整体1.9张，排第8」）。

我们缺的正是这两层判断，以及「同一个指标在不同稿里叫不同名字」的口径漂移。
"""

import pytest

import metric_sheet
import orchestrator as O
import title_brief as tb


class TestRankByContrast:
    """P0-1：可引用数字按「上标题优先级」排序，而不是按构造顺序。

    旧行为是比分永远排第一（因为比分最先被 append），于是标题恒从比分写起；
    虎扑的做法恰好相反 —— 九人应战还控球 35%，标题抓的是「红牌2-0」。
    """

    FACTS = {
        "home_zh": "北京国安", "away_zh": "泰港", "competition": "亚冠",
        "score": {"home": 2, "away": 1},
        "home_standing": {"points": 12, "position": 9, "gd": -2},
        "away_standing": {"points": 19, "position": 3, "gd": 5},
    }

    def test_contrast_beats_score(self):
        c = tb.collect(self.FACTS)
        assert c["numbers"][0] != "北京国安2-1泰港", "比分不该再无条件排第一"

    def test_static_numbers_rank_last(self):
        assert tb._rank_score("身价58万欧") < tb._rank_score("控球率35%对65%")

    def test_process_anchor_ranks_highest(self):
        assert tb._rank_score("第90+2分钟绝平") > tb._rank_score("近10场4胜3平3负")

    def test_single_number_between_pair_and_static(self):
        """单值有信息量但不如双值反差，仍要排在静态量前面。"""
        single = tb._rank_score("角球7个")
        static = tb._rank_score("年龄34岁")
        pair = tb._rank_score("射门23对9")
        assert static < single < pair

    def test_rank_is_stable(self):
        """同分保持原顺序 —— 排序不能引入随机性，否则同一素材两次跑出两个标题。"""
        xs = ["第9位", "第3位", "第5位"]
        assert tb.rank_numbers(xs) == xs


class TestTitleNumber:
    """P0-2（模型侧）：主数字由模型挑（它读得懂反差），但必须过核对。"""

    FACTS = TestRankByContrast.FACTS

    def test_reported_title_number_comes_first(self):
        c = tb.collect({**self.FACTS, "title_number": "第9位对第3位"})
        assert c["numbers"][0] == "第9位对第3位"
        assert c["title_number"] == "第9位对第3位"

    def test_unverified_title_number_is_discarded(self):
        """模型自报一个素材里没有的数字 = 编造入口，必须丢。"""
        c = tb.collect({**self.FACTS, "title_number": "控球率11%对89%"})
        assert c["title_number"] == ""

    def test_discarded_title_number_does_not_reorder(self):
        base = tb.collect(self.FACTS)
        bad = tb.collect({**self.FACTS, "title_number": "控球率11%对89%"})
        assert bad["numbers"] == base["numbers"]

    def test_brief_text_names_the_main_number(self):
        text = tb.brief_text({**self.FACTS, "title_number": "第9位对第3位"})
        assert "主数字" in text
        assert "第9位对第3位" in text.split("主数字")[1].split("\n")[0]

    def test_brief_text_requires_reference_or_nothing(self):
        """参照系写法的边界要写进 prompt：没参照就只写本值，不许自己求平均。"""
        text = tb.brief_text(self.FACTS)
        assert "不许自己求平均" in text


class TestReferenceVerification:
    """P0-2（核对侧）：带参照系的数字要**逐串**核对。

    只核最长那串会漏掉参照：「场均1.43张，中甲整体1.9张」只要 1.43 在素材里
    就放行，那个 1.9 是模型按印象补的也照样过 —— 而参照恰恰是最容易编的
    （读者没法验证「联赛平均多少」）。参照系是我们新增的要求，
    新增要求就必须新增核对，否则等于用新字段开了一条编造通道。
    """

    MATERIAL = {
        "news_articles": [
            {"title": "宁波2026赛季中甲技术统计",
             "article_text": "30场有黄牌数据的比赛里宁波共吃到43张黄牌，场均1.43张。"},
        ],
        "all_fixtures": [],
        "fixtures_by_league": {},
    }

    def _topic(self, nums):
        return {"title": "宁波场均1.43张黄牌", "content_type": "数据对比",
                "key_numbers": nums}

    def test_reference_fully_present_kept(self):
        t = self._topic(["场均1.43张"])
        kept, dropped = O._verify_topic_numbers([t], self.MATERIAL)
        assert kept == 1 and dropped == 0
        assert t["key_numbers"] == ["场均1.43张"]

    def test_fabricated_reference_dropped(self):
        """1.43 在素材里，1.9 不在 —— 整项丢弃，不许只留一半。"""
        t = self._topic(["场均1.43张，中甲整体1.9张"])
        kept, dropped = O._verify_topic_numbers([t], self.MATERIAL)
        assert kept == 0 and dropped == 1
        assert t["key_numbers"] == []
        assert t["_numbers_ref_dropped"], "丢了什么要留证，不然查不出为什么没数字"

    def test_reference_marker_does_not_block_plain_numbers(self):
        """不带参照词的数字仍走原判据，不能因为新规则把普通数字也拦掉。"""
        t = self._topic(["43张黄牌"])
        kept, _ = O._verify_topic_numbers([t], self.MATERIAL)
        assert kept == 1

    def test_title_number_dropped_when_not_in_key_numbers(self):
        t = self._topic(["场均1.43张"])
        t["title_number"] = "控球率11%对89%"
        O._verify_topic_numbers([t], self.MATERIAL)
        assert t["title_number"] == ""
        assert t["_title_number_dropped"] == "控球率11%对89%"

    def test_title_number_kept_when_matched(self):
        t = self._topic(["场均1.43张"])
        t["title_number"] = "场均1.43张"
        O._verify_topic_numbers([t], self.MATERIAL)
        assert t["title_number"] == "场均1.43张"


class TestMetricSheet:
    """P1-1：指标名只从 `config/metric_sheet.yaml` 读，不在各处另写一份。"""

    def test_sheet_loads(self):
        assert len(metric_sheet.names()) >= 10

    def test_names_unique(self):
        ns = metric_sheet.names()
        assert len(ns) == len(set(ns))

    def test_scope_note_is_verifiable_claim(self):
        note = metric_sheet.scope_note()
        assert note
        # 不许出现我们兑现不了的表述：没有数据商授权（写「据 Opta」是虚假引用）、
        # 也不做预测（写了就把稿子拖进预测/推球的语境）
        for bad in ("预测", "投注", "赔率", "Opta", "SofaScore", "授权", "权威"):
            assert bad not in note, f"口径声明里不该出现「{bad}」"

    def test_match_finds_metric_by_alias(self):
        hits = metric_sheet.match("主队控球占优，球权在脚")
        assert any(m["key"] == "possession" for m in hits)

    def test_empty_config_injects_nothing(self):
        assert metric_sheet.prompt_block("/nonexistent.yaml") == ""


class TestScopeNote:
    """P1-2：数据稿补一句口径声明；非数据稿不加，已有则不重复。"""

    def test_data_article_gets_note(self):
        art = {"content_type": "数据对比",
               "content": "## 一\n射门15-8，射正5-4。\n\n## 二\n结束。"}
        assert O._append_scope_note(art) is True
        assert metric_sheet.scope_note() in art["content"]
        assert art["_scope_note_added"]

    def test_idempotent(self):
        art = {"content_type": "数据对比", "content": "射门15-8，射正5-4。"}
        O._append_scope_note(art)
        assert O._append_scope_note(art) is False
        assert art["content"].count(metric_sheet.scope_note()) == 1

    def test_plain_article_untouched(self):
        art = {"content_type": "转会资讯", "content": "某球员完成转会。"}
        assert O._append_scope_note(art) is False

    def test_note_written_as_sentence_not_parenthetical(self):
        """括号形式会被 publisher.strip_ai_parentheticals 整段删掉，等于白写。"""
        note = metric_sheet.scope_note()
        assert not note.startswith("（") and "（" not in note

    @pytest.mark.parametrize("ct", ["热点球评", "转会资讯", "八卦趣事"])
    def test_non_data_types_need_three_metrics(self, ct):
        art = {"content_type": ct, "content": "控球率35%，射门15-8。"}   # 只有 2 个指标
        assert O._append_scope_note(art) is False
        art["content"] = "控球率35%，射门15-8，射正5-4，角球7-3。"     # 4 个指标
        assert O._append_scope_note(art) is True

    def test_note_sits_before_ai_annotation(self):
        """AI 标注必须留在文末（TT-11 失实表述 10 分档里含「未标识 AI 生成」）。"""
        art = {"content_type": "数据对比", "content": "## 一\n射门15-8，射正5-4。"}
        O.append_ai_annotation(art, "这场输在两张红牌上。")
        O._append_scope_note(art)
        c = art["content"]
        assert c.index(metric_sheet.scope_note()) < c.index("本文由 AI 生成")

    def test_note_not_turned_into_heading(self):
        """声明后面紧跟 `---` 会被 Markdown 解析成「上一行变标题」，必须留空行。"""
        art = {"content_type": "数据对比", "content": "## 一\n射门15-8，射正5-4。"}
        O.append_ai_annotation(art, "判断。")
        O._append_scope_note(art)
        assert metric_sheet.scope_note() + "\n\n---" in art["content"]
