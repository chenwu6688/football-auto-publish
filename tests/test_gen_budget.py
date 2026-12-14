"""生成阶段内部硬截止（2026-12-14 连续丢批修复）的验收测试。

背景：12-13/14 连续 4 批在「生成文章」跑满 25 分钟被 Actions 取消（cancelled），
metadata 没落、发布没跑、告警没发。根因是生成阶段没有内部时间预算——LLM 轮换
慢时可无限拖长。修复给生成阶段一个早于 job 超时的墙钟截止，到点**返回空结果**
（不抛异常，保证主流程走到 save/publish），并留下结构化原因。

这些用例全用 mock/注入时钟，不联网、不消耗额度、不碰真实台账。
"""

import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gen_budget  # noqa: E402
import utils  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_budget():
    """每个用例前后都清空预算状态，避免测试间污染。"""
    gen_budget.reset()
    yield
    gen_budget.reset()


class TestBudgetLifecycle:
    def test_inactive_by_default(self):
        assert gen_budget.active() is False
        assert gen_budget.expired() is False
        assert gen_budget.reason() == ""

    def test_inactive_is_fully_passthrough(self):
        """未 start 时所有调节函数原样返回——验收/补货/单测不受影响。"""
        assert gen_budget.clamp_timeout(60) == 60
        assert gen_budget.candidate_cap(18) == 18
        assert gen_budget.snapshot()["expired"] is False

    def test_start_is_active_and_not_expired(self):
        gen_budget.start(seconds=100, date_str="2026-12-14", batch="午间")
        assert gen_budget.active() is True
        assert gen_budget.expired() is False
        assert 0 < gen_budget.remaining() <= 100

    def test_expired_after_budget_with_injected_clock(self):
        """用注入的单调时钟推进，不真的 sleep。"""
        clock = {"t": 1000.0}
        with mock.patch.object(gen_budget.time, "monotonic", side_effect=lambda: clock["t"]):
            gen_budget.start(seconds=10, date_str="2026-12-14", batch="午间")
            assert gen_budget.expired() is False
            clock["t"] = 1009.0
            assert gen_budget.expired() is False
            clock["t"] = 1010.0
            assert gen_budget.expired() is True

    def test_reason_is_structured_and_locatable(self):
        gen_budget.start(seconds=0, date_str="2026-12-14", batch="晚间")
        gen_budget.mark("call_llm_json")
        r = gen_budget.reason()
        assert "生成阶段内部硬截止" in r
        assert "2026-12-14" in r and "晚间" in r
        assert "call_llm_json" in r          # 触发环节可定位
        assert "落盘" in r                    # 明确「照常发布」而非整批丢

    def test_mark_is_first_wins_under_concurrency(self):
        """多线程只记第一个触发环节，原因不被后来者覆盖。"""
        gen_budget.start(seconds=0, date_str="d", batch="b")
        gen_budget.mark("first")
        gen_budget.mark("second")
        assert "first" in gen_budget.reason()
        assert "second" not in gen_budget.reason()

    def test_reset_clears_everything(self):
        gen_budget.start(seconds=0)
        gen_budget.mark("x")
        gen_budget.reset()
        assert gen_budget.active() is False
        assert gen_budget.reason() == ""


class TestBudgetTuning:
    def test_clamp_timeout_never_exceeds_remaining_minus_reserve(self):
        gen_budget.start(seconds=100)
        # 剩余 100，减 30 尾量 = 70，请求 60 应原样通过
        assert gen_budget.clamp_timeout(60) == 60
        clock = {"t": 0.0}
        with mock.patch.object(gen_budget.time, "monotonic", side_effect=lambda: clock["t"]):
            gen_budget.start(seconds=100)
            clock["t"] = 85.0                  # 剩 15 < 尾量 30 → 压到下限
            assert gen_budget.clamp_timeout(60) == gen_budget.MIN_CALL_TIMEOUT_SEC

    def test_candidate_cap_shrinks_under_pressure(self):
        clock = {"t": 0.0}
        with mock.patch.object(gen_budget.time, "monotonic", side_effect=lambda: clock["t"]):
            gen_budget.start(seconds=100)
            clock["t"] = 10.0                  # 剩 90% → 不压缩
            assert gen_budget.candidate_cap(18) == 18
            clock["t"] = 60.0                  # 剩 40% → 上限 5
            assert gen_budget.candidate_cap(18) == 5
            clock["t"] = 85.0                  # 剩 15% → 上限 3
            assert gen_budget.candidate_cap(18) == 3

    def test_snapshot_is_json_serializable(self):
        import json
        gen_budget.start(seconds=0)
        gen_budget.mark("call_llm_json")
        snap = gen_budget.snapshot()
        json.dumps(snap)                       # 不抛即可
        assert snap["expired"] is True
        assert snap["budget_sec"] == 0
        assert snap["exhausted_stage"] == "call_llm_json"


class TestPersistReason:
    def test_persists_to_runner_temp(self, tmp_path):
        with mock.patch.dict("os.environ", {"RUNNER_TEMP": str(tmp_path)}):
            gen_budget.start(seconds=0, date_str="2026-12-14", batch="午间")
            gen_budget.mark("call_llm_json")
            written = gen_budget.persist_reason()
        f = tmp_path / "wb_fail_reason.txt"
        assert f.exists()
        assert written == f.read_text(encoding="utf-8")
        assert "生成阶段内部硬截止" in f.read_text(encoding="utf-8")

    def test_no_reason_when_not_expired(self, tmp_path):
        with mock.patch.dict("os.environ", {"RUNNER_TEMP": str(tmp_path)}):
            gen_budget.start(seconds=100)
            assert gen_budget.persist_reason() == ""
        assert not (tmp_path / "wb_fail_reason.txt").exists()


class TestCallLlmJsonIntegration:
    """截止触发时 call_llm_json 返回空结果而非抛异常——这是「到点仍落盘」的关键。"""

    def test_expired_returns_empty_without_any_http(self):
        gen_budget.start(seconds=0, date_str="2026-12-14", batch="午间")
        with mock.patch.object(utils, "call_llm", side_effect=AssertionError("不应发起 LLM 调用")):
            result, model = utils.call_llm_json(
                [{"role": "user", "content": "x"}], [("http://fake", "k", "m")])
        assert result == {}
        assert model == gen_budget.DEADLINE_MODEL_TAG

    def test_inactive_calls_normally(self, tmp_path):
        """未 start 时与修复前行为一致：真的走候选调用路径。

        台账隔离（硬纪律）：call_llm_json 的 usage_file 默认值在 def 时绑定，
        patch 模块属性无效，必须显式传 tempfile 路径，否则成功路径会把真实
        data/llm_usage.json 覆盖成夹具。
        """
        seen = {}
        usage_file = tmp_path / "llm_usage.json"

        def fake_call(url, key, model, messages, **kw):
            seen["model"] = model
            seen["timeout"] = kw.get("timeout")
            return '{"ok": true}'

        with mock.patch.object(utils, "call_llm", side_effect=fake_call):
            with mock.patch.object(utils, "_load_llm_usage", return_value={}):
                with mock.patch.object(utils, "_is_model_available", return_value=True):
                    result, model = utils.call_llm_json(
                        [{"role": "user", "content": "x"}],
                        [("http://fake", "k", "some-model")], timeout=60,
                        usage_file=str(usage_file))
        assert result == {"ok": True}
        assert seen["model"] == "some-model"
        assert seen["timeout"] == 60          # 未武装 → clamp 原样返回
        assert usage_file.exists()            # 保存也落在 tempfile，真实账本未动


class TestOrchestratorWiring:
    """静态守卫：截止必须武装在 main 入口，且写进 metadata（产物可取证）。"""

    def test_main_starts_budget(self):
        src = (ROOT / "orchestrator.py").read_text(encoding="utf-8")
        assert "gen_budget.start(" in src

    def test_deadline_snapshot_written_to_metadata(self):
        src = (ROOT / "orchestrator.py").read_text(encoding="utf-8")
        assert 'extra_meta["generation_deadline"] = gen_budget.snapshot()' in src

    def test_no_raise_api_left_in_budget(self):
        """截止到点必须返回空而非抛异常（防止跳过 save）。"""
        src = (ROOT / "gen_budget.py").read_text(encoding="utf-8")
        assert "raise " not in src
