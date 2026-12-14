#!/usr/bin/env python3
"""生成阶段内部墙钟硬截止（wall-clock budget）。

为什么需要（2026-12-14 连续丢批的根因）：
    batch.yml 的 job 级 ``timeout-minutes: 25`` 是整个 job 的唯一时间上界。
    生成阶段本身没有任何内部截止——一次批次要串行走十几到二十几次
    ``call_llm_json``，每次最多轮换 9 个可用候选 × 60s 超时；模型连续失败时
    （12-13 账本里 kimi-k3 fail_streak=20、glm-5.3=16）一轮就能吃掉十几分钟。
    越过 25 分钟后 Actions 把 run 标成 ``cancelled``：metadata 没落盘、发布步骤
    根本没执行、旧 ``if: failure()`` 告警也不发——整批稿子静默蒸发。

本模块给生成阶段一个**早于 job 超时**的内部截止：
    - ``start()`` 由 orchestrator.main 在生成开始时打点（默认 20 分钟，留 5 分钟
      给验收/发布/git push/产物上传；历史健康批次生成最长约 22 分钟，到点只
      停止新增 LLM 调用、已生成稿件照发，不会整批丢）。
    - ``expired()`` 在唯一 LLM 入口 ``utils.call_llm_json`` 被检查：到点后不再发起
      任何新的 LLM 调用，直接返回空结果。各生成函数既有「空结果 → 本篇不生成」
      的降级分支会就地消化，主流程照常走到 ``save_articles_local``——
      已生成稿件与备用供给（确定性/蓄水池）照发，绝不因为到点就交 0 篇。
    - 关键：**不抛异常**。抛异常可能从某个未捕获的调用点冒到 main 的外层 except，
      那样会跳过 save 直接走失败通知——正是要避免的「整批蒸发」。返回空结果
      是唯一能保证「到点仍落盘、仍发布」的语义。
    - ``clamp_timeout()`` 把单次 HTTP 超时压到剩余预算内（留尾部余量给落盘发布）；
      ``candidate_cap()`` 在预算后半程压缩每轮候选数——两者降低尾部慢调用的拖累。
    - ``mark()`` 首次触发时写死结构化原因；``snapshot()`` 写进 metadata.json；
      ``persist_reason()`` 写进失败原因文件（供失败/取消通知读取）。

未 ``start()`` 时本模块完全惰性：``expired()`` 恒 False、``clamp_timeout()`` /
``candidate_cap()`` 原样返回——所以验收脚本、补货脚本与单测调用 ``call_llm_json``
不受任何影响。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

#: 默认生成预算（秒）。必须显著小于 job 的 25 分钟超时，给下游步骤留时间。
DEFAULT_BUDGET_SEC = float(os.environ.get("WB_GEN_BUDGET_SEC", "1200"))
#: 预算尾部保留（秒）：剩余时间低于它时不再发起新的 HTTP 调用。
TAIL_RESERVE_SEC = 30.0
#: 单次 HTTP 超时的下限（秒）：再紧也至少给模型这点时间，否则必然空返回。
MIN_CALL_TIMEOUT_SEC = 3.0
#: 预算进入后半程后，每轮最多真正尝试的候选数（压缩慢模型轮换的尾延迟）。
PRESSURE_CANDIDATE_CAPS = ((0.50, 5), (0.25, 3))
#: call_llm_json 在截止后返回的「模型名」标记，便于日志里分辨空结果来源。
DEADLINE_MODEL_TAG = "gen_deadline"

_lock = threading.Lock()
_state = {
    "started_at": None,       # monotonic 起点；None = 未武装
    "budget_sec": DEFAULT_BUDGET_SEC,
    "date": "",
    "batch": "",
    "exhausted_at": None,     # monotonic；首次标记到点时刻
    "exhausted_stage": "",
    "reason": "",
}


def reset() -> None:
    """清空状态（仅供测试/同一进程多次运行使用）。"""
    with _lock:
        _state.update(started_at=None, budget_sec=DEFAULT_BUDGET_SEC, date="",
                      batch="", exhausted_at=None, exhausted_stage="", reason="")


def start(*, seconds: float | None = None, date_str: str = "", batch: str = "") -> None:
    """武装预算。``seconds`` 缺省读 DEFAULT_BUDGET_SEC（可由 env 覆盖）。"""
    with _lock:
        _state["started_at"] = time.monotonic()
        _state["budget_sec"] = float(seconds) if seconds is not None else DEFAULT_BUDGET_SEC
        _state["date"] = date_str
        _state["batch"] = batch
        _state["exhausted_at"] = None
        _state["exhausted_stage"] = ""
        _state["reason"] = ""


def active() -> bool:
    return _state["started_at"] is not None


def elapsed() -> float:
    started = _state["started_at"]
    return 0.0 if started is None else max(0.0, time.monotonic() - started)


def remaining() -> float:
    return max(0.0, _state["budget_sec"] - elapsed())


def expired() -> bool:
    return active() and remaining() <= 0


def mark(stage: str = "") -> str:
    """首次观察到截止时记录环节并返回原因（多线程只记第一个触发点）。"""
    with _lock:
        if _state["exhausted_at"] is None:
            _state["exhausted_at"] = time.monotonic()
            _state["exhausted_stage"] = str(stage or "未标注")
            _state["reason"] = (
                f"生成阶段内部硬截止：已运行 {int(elapsed())}s / 预算 "
                f"{int(_state['budget_sec'])}s（{_state['date']} "
                f"{_state['batch']}，触发环节：{_state['exhausted_stage']}）。"
                "已停止新增 LLM 调用，改用已生成稿件与备用供给落盘发布；"
                "本次批次的慢模型轮换被截断，属非阻断降级。"
            )
    return _state["reason"]


def clamp_timeout(requested: float) -> float:
    """单次 HTTP 超时不得越过预算尾量；未武装时原样返回。"""
    if not active():
        return float(requested)
    usable = remaining() - TAIL_RESERVE_SEC
    if usable <= MIN_CALL_TIMEOUT_SEC:
        return MIN_CALL_TIMEOUT_SEC
    return max(MIN_CALL_TIMEOUT_SEC, min(float(requested), usable))


def candidate_cap(requested: int | None) -> int | None:
    """预算过半后压缩每轮候选数；未武装/未设上限时原样返回。"""
    if not active() or requested is None:
        return requested
    budget = _state["budget_sec"] or 1.0
    ratio = remaining() / budget
    # 取所有已越过阈值中最紧的一个上限（阈值从松到紧排列，不能命中即 return）。
    cap = requested
    for threshold, limit in PRESSURE_CANDIDATE_CAPS:
        if ratio < threshold:
            cap = min(cap, limit)
    return cap


def reason() -> str:
    """结构化原因文本；未到点返回空串。"""
    if _state["reason"]:
        return _state["reason"]
    if expired():
        return mark("检查时已超时")
    return ""


def snapshot() -> dict:
    """写入 metadata.json 的可序列化快照。"""
    return {
        "budget_sec": int(_state["budget_sec"]),
        "elapsed_sec": int(elapsed()),
        "remaining_sec": int(remaining()),
        "expired": expired(),
        "exhausted_stage": _state["exhausted_stage"],
        "reason": reason(),
        "date": _state["date"],
        "batch": _state["batch"],
    }


def persist_reason() -> str:
    """把截止原因写进失败原因文件（与 write_failure_reason.REASON_FILE 同路径）。

    失败/取消通知读这个文件拼进正文，因此到点后告警能明确说「生成阶段内部
    硬截止」而不是「详见日志」。写入失败不影响主流程（告警本身不能因拼原因
    而发不出去）。
    """
    # 只有真正到点才写原因文件；未到点不许 mark()（否则会把「预算 100s、剩 100s」
    # 误记成已截止，污染原因文件与 metadata）。
    if not expired() and not _state["reason"]:
        return ""
    text = _state["reason"] or mark("persist_reason")
    if not text:
        return ""
    base = os.environ.get("RUNNER_TEMP") or os.environ.get("TMPDIR") or "/tmp"
    try:
        path = Path(base) / "wb_fail_reason.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except Exception:
        pass
    return text
