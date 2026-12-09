#!/usr/bin/env python3
"""WxPusher 推送通道自检：把凭据存在性 + API 受理结果落盘成证据。

为什么需要（2026-12-09）：
  「收不到推送」的排查卡在两点——Actions 日志匿名拿不到，Secrets 值也不该读。
  结果就是代码改了一轮又一轮，到底卡在「没配凭据 / token 失效 / 取关 / 额度用尽」
  全靠猜。本脚本在 CI 里跑一次，把能判定的层全部写成结构化证据提交回仓库。

安全：
  - 绝不写 token / uid 明文；只记长度和前缀（AT_***、UID_***）。
  - 测试消息明确标注「自检」，避免被误认为真实发文通知。
  - 自检失败不影响任何主任务退出码——它是诊断，不是闸门。

用法：
  WXPUSHER_APPTOKEN=x WXPUSHER_UID=y python3 scripts/wxpusher_selfcheck.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
AUDIT = ROOT / "data" / "audit" / "wxpusher_selfcheck_latest.json"
API = "https://wxpusher.zjiecode.com/api/send/message"


def now_bj() -> str:
    """GitHub Actions 系统时区是 UTC，显示层必须显式换算（skill 踩坑 2）。"""
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def mask(value: str) -> str:
    """只留前 3 位和长度，绝不泄露明文。"""
    if not value:
        return ""
    return f"{value[:3]}*** (len={len(value)})"


def build_evidence(token: str, uid: str) -> dict:
    return {
        "checked_at_bj": now_bj(),
        "epoch": int(time.time()),
        "token_configured": bool(token),
        "uid_configured": bool(uid),
        "token_masked": mask(token),
        "uid_masked": mask(uid),
        "api_url": API,
    }


def probe(token: str, uid: str, evidence: dict) -> dict:
    """发一条自检消息，把 HTTP 状态 + 业务 code/msg 写进证据。"""
    content = (f"足球自媒体 · 推送通道自检\n"
               f"时间: {evidence['checked_at_bj']} (北京时间)\n"
               f"收到这条说明凭据有效、消息已受理。"
               f"若手机仍无通知，问题在微信侧关注状态或通知权限。")
    try:
        r = requests.post(API, json={"appToken": token, "content": content,
                                     "contentType": 1, "uids": [uid]}, timeout=15)
        try:
            body = r.json()
        except Exception:
            body = {}
        evidence.update({
            "http_status": r.status_code,
            "code": body.get("code"),
            "msg": body.get("msg"),
            "success_field": body.get("success"),
            # code==1000 只代表受理，不代表送达；送达必须看手机。
            "result": "accepted" if r.status_code == 200 and body.get("code") == 1000
                      else "rejected",
        })
    except Exception as e:
        evidence.update({"result": "network_error", "error": str(e)[:300]})
    return evidence


def main() -> int:
    token = os.environ.get("WXPUSHER_APPTOKEN", "")
    uid = os.environ.get("WXPUSHER_UID", "")
    ev = build_evidence(token, uid)

    if not token or not uid:
        ev["result"] = "missing_credentials"
        missing = [k for k, v in (("WXPUSHER_APPTOKEN", token), ("WXPUSHER_UID", uid)) if not v]
        print(f"::warning::WxPusher 凭据缺失：{', '.join(missing)}，推送无法发出")
    else:
        ev = probe(token, uid, ev)
        if ev["result"] != "accepted":
            print(f"::warning::WxPusher 自检未受理：HTTP {ev.get('http_status')} "
                  f"code={ev.get('code')} msg={ev.get('msg')} error={ev.get('error', '')}")
        else:
            print(f"✅ WxPusher 自检消息已受理（code=1000），请确认手机是否收到")

    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    AUDIT.write_text(json.dumps(ev, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"📒 自检证据已落盘: {AUDIT.relative_to(ROOT)}")
    print(json.dumps(ev, ensure_ascii=False, indent=2))
    return 0  # 诊断永不阻断主任务


if __name__ == "__main__":
    raise SystemExit(main())
