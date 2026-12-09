#!/usr/bin/env python3
"""WxPusher 统一推送模块：受理校验 + 失败分类 + 重试策略 + 送达留证。

2026-12-09 事故复盘：
  发文后推送消失，修了 env 注入仍然收不到。自检落盘证据显示
  ``HTTP 200 / code=1001 / appToken不正确`` —— 凭据是错的，服务端一直拒收。
  旧代码只 print HTTP 200，看起来像发送成功，把「凭证失效」藏了两周。

设计约束（来自 wxpusher-cron-notify skill 三条铁律）：
  1. 失败类别在收到响应的当场判定（看 code），不做事后字符串猜测；
  2. 重试与否由「重试能否改变失败条件」决定：网络/5xx 重试，凭证失效不重试；
  3. 推送结果只落证、不改主任务退出码——推送服务抖一下不该让发布标红。

结果 kind（闭集）：
  accepted            已受理（code==1000，仍需手机确认送达）
  missing_credentials 没配 appToken / uid
  credential_invalid  code==1001（appToken 不正确）——重试无效
  uid_invalid         code==1002 / 1003（接收者无效）——重试无效
  rejected            其他业务 code——重试无效
  network_error       网络异常 / 5xx——可重试
  duplicate_skipped   同一进程内同内容已受理过，跳过重复推送

对外只暴露 send() / classify() / record()，所有字段可测、不依赖真实网络。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
API = "https://wxpusher.zjiecode.com/api/send/message"
# 测试/verify 调用前把它指到 tempfile（台账隔离纪律）
DEFAULT_EVIDENCE_PATH = ROOT / "data" / "audit" / "wxpusher_delivery_latest.json"
EVIDENCE_PATH = DEFAULT_EVIDENCE_PATH

CODE_OK = 1000
CODE_TOKEN_BAD = 1001
CODE_UID_BAD = {1002, 1003}

# 只重试「重试能改变失败条件」的类别；凭证/额度/内容问题重试一百次也没用。
RETRYABLE = {"network_error"}
DEFAULT_RETRIES = 2
DEFAULT_TIMEOUT = 15


def now_bj() -> str:
    """Actions 系统时区是 UTC，显示层必须显式换算（skill 踩坑 2）。"""
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def mask(value: str) -> str:
    """只留前 3 位和长度，绝不写明文进审计文件。"""
    if not value:
        return ""
    return f"{value[:3]}*** (len={len(value)})"


def classify(http_status: int | None, code: object, error: str | None = None) -> str:
    """在拿到响应的当场判类，闭集返回，不做文案事后匹配。"""
    if error:
        return "network_error"
    if http_status is not None and http_status >= 500:
        return "network_error"
    if http_status != 200:
        return "rejected"
    if code == CODE_OK:
        return "accepted"
    if code == CODE_TOKEN_BAD:
        return "credential_invalid"
    if code in CODE_UID_BAD:
        return "uid_invalid"
    return "rejected"


KIND_DETAIL = {
    "accepted": "已受理（code=1000，送达仍需手机确认）",
    "missing_credentials": "未配置 WXPUSHER_APPTOKEN / WXPUSHER_UID",
    "credential_invalid": "appToken 不正确，请到 WxPusher 后台核对/重建应用（重试无效）",
    "uid_invalid": "接收者 UID 无效或已取关，请到后台用户列表确认（重试无效）",
    "rejected": "服务端拒收，见 code/msg（重试无效）",
    "network_error": "网络/服务异常，已重试仍失败",
    "duplicate_skipped": "同内容本进程已受理过，跳过重复推送",
}


def _is_test_run() -> bool:
    """pytest 会设 PYTEST_CURRENT_TEST；测试期间绝不写生产台账。

    2026-12-09：三个测试经熔断分支间接调 send_wxpusher，把证据写进
    data/audit/ 污染工作区。项目硬纪律「台账隔离」要求测试一律 tempfile，
    在这里一处兜住，避免每个新测试都得记得 patch。
    """
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def record(result: dict, path: Path | None = None) -> dict:
    """落证。失败不影响调用方——诊断不是闸门。"""
    if path is None and EVIDENCE_PATH == DEFAULT_EVIDENCE_PATH and _is_test_run():
        # 测试显式传 path 或 patch 了 EVIDENCE_PATH 时照写（保证可测）；
        # 只有两者都没做、又确实在 pytest 里，才改写到系统临时区避免污染仓库。
        import tempfile
        target = Path(tempfile.gettempdir()) / "wxpusher_notify_test_evidence.json"
    else:
        target = path or EVIDENCE_PATH
    payload = {
        "at_bj": now_bj(),
        "epoch": int(time.time()),
        "token_masked": mask(result.get("token", "")),
        "uid_masked": mask(result.get("uid", "")),
        "title": result.get("title", ""),
        "kind": result.get("kind"),
        "detail": KIND_DETAIL.get(result.get("kind"), ""),
        "http_status": result.get("http_status"),
        "code": result.get("code"),
        "msg": result.get("msg"),
        "attempts": result.get("attempts", 0),
        "ok": bool(result.get("ok")),
    }
    try:
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                encoding="utf-8")
    except Exception as e:  # 留证失败不能掩盖推送结果
        print(f"  ⚠️ WxPusher 送达证据落盘失败（不影响结果）: {e}")
    return payload


def _post(token: str, uid: str, title: str, content: str, timeout: int) -> dict:
    """发一次，返回原始响应字段。网络异常当场标 network_error。"""
    try:
        r = requests.post(
            API,
            json={"appToken": token, "content": f"{title}\n\n{content}",
                  "contentType": 1, "uids": [uid]},
            timeout=timeout,
        )
    except Exception as e:
        return {"http_status": None, "code": None, "msg": str(e)[:200],
                "kind": "network_error", "error": str(e)}
    try:
        body = r.json()
    except Exception:
        body = {}
    code = body.get("code")
    return {"http_status": r.status_code, "code": code, "msg": body.get("msg"),
            "kind": classify(r.status_code, code)}


def send(token: str, uid: str, title: str, content: str, *,
         retries: int = DEFAULT_RETRIES, timeout: int = DEFAULT_TIMEOUT,
         evidence_path: Path | None = None, seen: set | None = None,
         verbose: bool = True) -> dict:
    """发一条推送，返回结果字典。永不抛异常（退出码与主任务解耦）。

    Args:
        seen: 调用方传入的可变集合，用于同进程内去重；传 None 不做去重。
    """
    result = {"title": title, "token": token, "uid": uid, "attempts": 0,
              "kind": "missing_credentials", "ok": False}

    if not token or not uid:
        if verbose:
            print(f"  ⚠️ WxPusher 未配置（WXPUSHER_APPTOKEN / WXPUSHER_UID 缺失），跳过推送")
        record(result, evidence_path)
        return result

    if seen is not None and title in seen:
        result["kind"] = "duplicate_skipped"
        if verbose:
            print(f"  ⏭️  WxPusher 同内容已受理过，跳过重复推送：{title}")
        record(result, evidence_path)
        return result

    for attempt in range(retries + 1):
        result["attempts"] = attempt + 1
        resp = _post(token, uid, title, content, timeout)
        result.update(resp)
        if resp["kind"] == "accepted":
            result["ok"] = True
            if seen is not None:
                seen.add(title)
            break
        if resp["kind"] not in RETRYABLE:
            break  # 凭证/UID/内容问题：重试不改变失败条件，立刻停
        if attempt < retries:
            time.sleep(2 ** attempt)  # 1s / 2s 退避

    if verbose:
        mark = "✅" if result["ok"] else "⚠️"
        print(f"  {mark} WxPusher {result['kind']}：{KIND_DETAIL.get(result['kind'], '')} "
              f"（HTTP {result.get('http_status')} code={result.get('code')} "
              f"msg={result.get('msg')} 尝试 {result['attempts']} 次）")
    record(result, evidence_path)
    return result
