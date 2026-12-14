#!/usr/bin/env python3
"""发布冻结闸门（唯一实现，12-14 信用分 55 事故）。

config/publish_freeze.yaml 是唯一事实源。所有发布通道都必须在入口调用
``blocked()``：
  - batch.yml 的 params 步骤（覆盖 CF Worker 主调度 / 兜底 cron / 人工补发）；
  - publisher.publish_all（覆盖本地补发通道）。

解析是**手写的平铺 key: value 读取**，不依赖 pyyaml —— CI 的冻结检查在
「安装依赖」步骤之前运行，系统 python3 没有 pyyaml。

fail-open 口径：配置文件缺失/解析失败/闸门异常 → 按未冻结继续（与
compliance_guard 的降级语义一致），但调用方必须把降级打出来，不许静默。
冻结是人工维护的计划内状态，文件 committed 在仓库里，正常路径读不到它
本身就是异常，该由人当场看见。
"""

import os
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

FREEZE_FILE = Path(os.environ.get(
    "PUBLISH_FREEZE_FILE",
    Path(__file__).resolve().parent / "config" / "publish_freeze.yaml"))


def _today_cn() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")


def _parse_flat(text: str) -> dict:
    """平铺 key: value 解析：去引号、去行内注释、bool/int 尽力转型。"""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, val = line.partition(":")
        if not key or not _:
            continue
        key = key.strip()
        val = val.strip()
        # 带引号的值：取第一对成对引号之间的内容（引号内的 # 不是注释）
        if val and val[0] in "\"'":
            q = val[0]
            end = val.find(q, 1)
            if end != -1:
                out[key] = val[1:end]
                continue
        val = re.sub(r"\s+#.*$", "", val).strip()      # 行内注释（引号外）
        if val.lower() in ("true", "false"):
            out[key] = val.lower() == "true"
            continue
        if re.fullmatch(r"-?\d+", val):
            out[key] = int(val)
            continue
        out[key] = val
    return out


def status(path=FREEZE_FILE) -> dict:
    """读冻结配置。available=False 表示文件缺失/解析失败（fail-open 依据）。"""
    p = Path(path)
    try:
        data = _parse_flat(p.read_text(encoding="utf-8"))
        return {"available": True, "data": data}
    except Exception as e:
        return {"available": False, "data": {},
                "error": f"{e.__class__.__name__}: {e}"}


def blocked(today=None, path=FREEZE_FILE) -> tuple:
    """返回 (是否拦截, 原因)。拦截时 reason 含恢复条件，给当场的人看。"""
    _st = status(path)
    if not _st["available"]:
        return False, f"冻结配置不可读（按未冻结继续）: {_st.get('error', '')}"
    d = _st["data"]
    if not d.get("frozen"):
        return False, ""
    today = today or _today_cn()
    resume_date = str(d.get("resume_not_before") or "")
    confirmed = bool(d.get("resume_confirmed"))
    if confirmed and resume_date and today >= resume_date:
        return False, ""
    reason = str(d.get("reason") or "发布冻结中")
    detail = (f"{reason}；冻结于 {d.get('frozen_at', '?')}，"
              f"最早 {resume_date or '?'} 且需人工确认信用分"
              f" {d.get('resume_requires_credit_score', 100)} 分后改"
              " frozen=false 重启发文")
    return True, detail


if __name__ == "__main__":
    hit, why = blocked()
    print(("⛔ " if hit else "✅ ") + (why or "未冻结，正常发布"))
