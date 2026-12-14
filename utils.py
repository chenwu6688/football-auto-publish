#!/usr/bin/env python3
"""足球自媒体 — 共享工具函数

retry, call_llm, safe_json_loads, load_prompt_template — 被所有模块使用。
"""

import json, time, re, requests
from pathlib import Path
from datetime import datetime, timedelta, timezone

import gen_budget

from constants import (
    LLM_USAGE_FILE,
    LLM_FREE_QUOTA_TOKENS,
    LLM_USAGE_THRESHOLD,
    LLM_HARD_CAP_TOKENS,
    LLM_SORT_BY_REMAINING,
    LLM_SORT_BY_EXPIRY,
    LLM_FAIL_STREAK_TTL_HOURS,
)

PROMPT_DIR = Path(__file__).parent / "prompts"


def load_prompt_template(name):
    """Load a prompt template from prompts/{name}, stripping header comments.

    Header lines (starting with #) contain version metadata and are stripped.
    The body is returned as the prompt content.
    """
    path = PROMPT_DIR / name
    if not path.exists():
        return ""
    lines = path.read_text(encoding="utf-8").split("\n")
    body = []
    in_header = True
    for line in lines:
        if in_header and (line.startswith("#") or line.strip() == ""):
            if line.strip() == "" and body:
                in_header = False
            continue
        in_header = False
        body.append(line)
    return "\n".join(body).strip()


def retry(func, *args, max_retries=3, base_delay=2, desc="API", **kwargs):
    last_err = None
    for attempt in range(max_retries):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            last_err = e
            if isinstance(e, requests.exceptions.HTTPError):
                status = e.response.status_code if hasattr(e, 'response') and e.response is not None else None
                # 401(认证失败)/402(配额耗尽)/403(权限)/404(不存在) — 不重试，立即抛出
                if status in (401, 402, 403, 404):
                    print(f"   [{desc}] HTTP {status} — 不可恢复错误，放弃重试: {e}")
                    raise
            if attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)
                print(f"   [{desc}] 重试 {attempt+1}/{max_retries} (等待{delay}s): {e}")
                time.sleep(delay)
    raise last_err


def call_llm(url, api_key, model, messages, temperature=0.7, max_tokens=4096, timeout=120,
             fallback_url=None, fallback_key=None, fallback_model=None, usage_ref=None,
             max_retries=3):
    """Call LLM with optional fallback to another provider on auth/credit errors.

    When the primary provider returns 401/402/403/404, automatically retry
    with the fallback provider. Set fallback_url/fallback_key/fallback_model
    to enable this behavior (e.g. hy3/Hunyuan → Qwen on quota exhaustion).

    Args:
        usage_ref: Optional dict-like object. If provided, it will be populated
                   with {"model": str, "usage": dict} from the response.
        max_retries: Number of attempts for primary (and fallback) call.
                     call_llm_json passes 1 to fail-fast across providers.
    """
    def _build_body(m, *, minimal=False):
        if minimal:
            # 最小参数集：仅 model/messages/max_tokens/stream。
            # 用于 400 后的降级重试——某些模型（如 glm-5.3 系列）不接受
            # temperature / thinking 等可选参数，传了直接 400 Bad Request。
            return {"model": m, "messages": messages,
                    "max_tokens": max_tokens, "stream": False}
        body = {
            "model": m, "messages": messages, "temperature": temperature,
            "max_tokens": max_tokens, "stream": False
        }
        # TokenHub 模型参数适配（2026-08-28 实测确认，2026-10-19 修正）：
        # - kimi 系列只接受 temperature=1，传 0.7 会 400
        # - deepseek/qwen3 为推理模型，不关 thinking 时 reasoning 吃掉大量 token；
        #   关掉后 token 省一半以上且输出稳定
        #   注意：deepseek 前缀用 "deepseek"（不带连字符），以同时覆盖
        #   "deepseek-v4-..." 与 "deepseek/..."(如 deepseek/deepseek-flash) 两种命名
        # - **glm- 系列绝不传 thinking**（2026-10-19 实测）：传了不报 400，而是 HTTP 200
        #   把推理过程回显进 content（如 "The user is asking me to output only JSON..."），
        #   JSON 解析必失败 → call_llm_json 判「无法解析」沉底 fail_streak，满额模型白白闲置。
        #   实测 minimal/temperature-only 参数集均返回干净 JSON（glm-5.3/5.3-flash/5.3-flashx/5.2）。
        #
        # - **hy4 / hy4-flash 也是推理模型，同样必须关 thinking**（2026-11-17 实测）：
        #   不关时 reasoning 会吃满 max_tokens。短任务侥幸能出（reasoning 400~500B，
        #   总量 465），**生产规模任务直接翻车**：max_tokens=1200 + 长素材时
        #   hy4      → finish_reason=length, content=0B（⚠️空内容，整篇失败）
        #   hy4-flash→ finish_reason=length, content=46B（不可解析）
        #   两者都白烧 1656 tokens 才失败，还要沉底 fail_streak 罚一轮。
        #   传 {"type":"disabled"} 后：finish=stop、content≈190B、可解析、usage 593
        #   —— **省 64% tokens 且结果更稳**。这是「钱花了还失败」的典型形态：
        #   不关 thinking 不只是慢，是直接让 1000 万额度的储备模型变成不可用。
        if m.startswith("kimi-"):
            body["temperature"] = 1.0
        elif m.startswith(("deepseek", "qwen3", "hy4")):
            body["thinking"] = {"type": "disabled"}
        return body

    def _post(u, k, m, *, minimal=False):
        resp = requests.post(u, json=_build_body(m, minimal=minimal),
                             headers={"Authorization": f"Bearer {k}", "Content-Type": "application/json"},
                             timeout=timeout)
        return resp

    def _call(u, k, m):
        resp = _post(u, k, m)
        if resp.status_code == 400:
            # 400 = 请求参数不被该模型接受（实测 glm-5.3 系列拒绝 thinking 参数）。
            # 打印错误体后再用「最小参数集」重试一次，避免整池白白跳过满额模型。
            detail = resp.text[:300]
            print(f"   ⚠️ LLM({m}) HTTP 400，参数可能不被支持，降级重试。body={detail}")
            resp = _post(u, k, m, minimal=True)
        resp.raise_for_status()
        data = resp.json()
        if usage_ref is not None:
            usage_ref["model"] = m
            usage_ref["usage"] = data.get("usage", {})
        choice = data["choices"][0]
        _content = choice["message"]["content"]
        # finish_reason=length 且 content 为空 = 被推理/截断吃满，**不是模型坏了**。
        # 必须显式打出来：否则 call_llm_json 只看到「返回空内容」，把账记在 fail_streak 上，
        # 运维看到的是「模型不稳」，真实原因是 max_tokens 不够（2026-11-17 hy4 实测：
        # 不关 thinking 时 1200 tokens 全烧在 reasoning 上，content=0B）。
        # 不计入 usage 之外的成本，但**必须留下可取证的一句话**。
        if not (_content or "").strip() and choice.get("finish_reason") == "length":
            _rs = (choice["message"].get("reasoning_content") or "")
            print(f"   ✂️ LLM({m}) 被 max_tokens={max_tokens} 截断：content 为空、"
                  f"reasoning {len(_rs)} 字符吃满配额。这不是模型故障，"
                  f"调大 max_tokens 或关 thinking（已用 token={(data.get('usage') or {}).get('total_tokens')}）")
        return _content

    try:
        print(f"   🔧 调用 LLM: {model}（兜底模型={fallback_model}）")
        return retry(lambda: _call(url, api_key, model), desc=f"LLM({model})", max_retries=max_retries)
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status in (401, 402, 403, 404) and fallback_url and fallback_key and fallback_model:
            print(f"   ⚠️ LLM({model}) HTTP {status}，自动降级至 {fallback_model}")
            return retry(lambda: _call(fallback_url, fallback_key, fallback_model), desc=f"LLM({fallback_model})", max_retries=max_retries)
        raise


def safe_json_loads(text):
    import re
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

    def _try_all(s):
        strategies = [
            ("strict", lambda t: json.loads(t)),
            ("non-strict", lambda t: json.loads(t, strict=False)),
            ("fix-control-chars", lambda t: json.loads(re.sub(
                r'[\x00-\x08\x0b\x0c\x0e-\x1f]', lambda m: f'\\u{ord(m.group(0)):04x}', t))),
        ]
        for name, fn in strategies:
            try:
                return fn(s)
            except json.JSONDecodeError:
                continue
        return None

    result = _try_all(text)
    if result is not None:
        return result

    # Extract JSON block: find outermost [ ] or { }
    m = re.search(r'\[[\s\S]*\]|\{[\s\S]*\}', text)
    if m:
        block = m.group(0)
        result = _try_all(block)
        if result is not None:
            return result

    # Remove trailing commas and try again
    fixed = re.sub(r',\s*([]}])', r'\1', text)
    result = _try_all(fixed)
    if result is not None:
        return result

    # Extract block + remove trailing commas
    if m:
        block = re.sub(r',\s*([]}])', r'\1', m.group(0))
        result = _try_all(block)
        if result is not None:
            return result

    raise ValueError(f"Unable to parse JSON after all fixes. Raw (first 300 chars): {text[:300]}")


def try_parse_json(text):
    """Best-effort JSON parser that returns None on failure instead of raising.

    Strips common LLM reasoning blocks (<think>...</think>) and markdown fences
    before delegating to safe_json_loads. Treats empty/whitespace responses as
    failures so callers can rotate to the next model.
    """
    import re
    if not text or not text.strip():
        return None
    # Strip reasoning / thinking blocks (e.g., DeepSeek/Hunyuan reasoning)
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()
    if not text:
        return None
    # If markdown fence exists anywhere, prefer the fenced block
    if '```' in text and not text.startswith('```'):
        m = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', text, flags=re.DOTALL)
        if m:
            text = m.group(1).strip()
    try:
        return safe_json_loads(text)
    except Exception:
        return None


def _load_llm_usage(path=LLM_USAGE_FILE):
    """Load accumulated LLM token usage from disk."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_llm_usage(usage, path=LLM_USAGE_FILE):
    """Persist accumulated LLM token usage to disk."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(usage, ensure_ascii=False, indent=2), encoding="utf-8")


def _model_used_tokens(model, usage):
    """Return accumulated total_tokens for a model (0 if unknown)."""
    return usage.get(model, {}).get("total_tokens", 0)


def _has_quota_evidence(model, usage):
    """后台是否**确认过**这个模型的免费额度（2026-12-04 新增的 fail-closed 判据）。

    TokenHub 无额度查询 API，后台截图是唯一真值；`sync_llm_quota.py` 把「截图确认过」
    落成账本里的 `quota_synced_at` + `free_quota_expires_at`。没有这两个字段的模型
    有两种可能：① 从没进过后台截图（如 DASHSCOPE 的 qwen-plus 兜底）；
    ② 账本被手工塞了一个模型名。**两种都可能按量扣钱** —— 没有证据就不许调用。

    为什么不能用「账本无记录 → used=0 → 判可用」：qwen-plus 过去正是如此
    （DASHSCOPE_API_KEY 存在时进候选，空记录判满额可用 → 按量扣钱；2026-12-04
    已从候选列表删除，本判据是第二道锁，挡住 env 覆盖轮换列表塞进的陌生模型）。
    """
    rec = usage.get(model) or {}
    return bool(rec.get("quota_synced_at")) and bool(rec.get("free_quota_expires_at"))


def _has_valid_quota_claim(model, usage, quota=LLM_FREE_QUOTA_TOKENS):
    """账本写的额度是否有依据（2026-12-04 第 5 道锁，防 TPM 再被当成额度）。

    官方《新人免费体验包》所有语言模型都是 100 万 tokens。账本里写了更大的
    `free_quota_total_tokens` 却没有 `paid_plan: True`，只有两种来源：
    ① 把后台「模型限流 TPM」误抄成额度（12-04 真实扣费 0.61 元的根因）；
    ② 有人手工改账本，试图绕过硬上限。两种都必须**拒调**，不是打日志放行。
    """
    rec = usage.get(model) or {}
    raw = rec.get("free_quota_total_tokens")
    try:
        claimed = float(raw) if raw else 0.0
    except (TypeError, ValueError):
        return False
    if claimed > 0 and claimed > float(quota) and not rec.get("paid_plan"):
        return False
    return True


def _effective_quota(model, usage, quota=LLM_FREE_QUOTA_TOKENS, hard_cap=LLM_HARD_CAP_TOKENS):
    """单模型额度可覆盖全局（仅付费套餐；免费体验一律 100 万）。返回 (额度, 硬上限)。

    为什么保留按模型覆盖（2026-11-09 由 hy4「1000 万」误判暴露）：
      ① 额度跟错 → 已用折算错 10 倍，正是「本地以为还有额度、后台已扣钱」那条事故；
      ② 硬上限 80 万是绝对值 → 对更大额度的模型只有 8%，其余免费额度永远用不上，且不报错。
    硬上限按同比例放大后，"已用 80%"这个语义在所有模型上一致。

    2026-12-04 更正：hy4 的 1000 万是**限流 TPM，不是免费额度**，官方《新人免费体验包》
    所有语言模型均为 100 万 tokens。`sync_llm_quota.py` 第 4 道硬校验禁止无 `paid_plan`
    的模型写大额 `free_quota_total_tokens`。账本里没有该字段时一律回落全局值。
    """
    raw = (usage.get(model, {}) or {}).get("free_quota_total_tokens")
    try:
        model_quota = float(raw) if raw else 0.0
    except (TypeError, ValueError):
        model_quota = 0.0
    if model_quota <= 0 or not quota or model_quota == float(quota):
        return quota, hard_cap
    scale = model_quota / float(quota)
    return model_quota, (hard_cap * scale if hard_cap else hard_cap)


def _remaining_tokens(model, usage, quota=LLM_FREE_QUOTA_TOKENS):
    """Return free tokens remaining for a model (never negative)."""
    q, _cap = _effective_quota(model, usage, quota)
    return max(0, q - _model_used_tokens(model, usage))


def _remaining_ratio(model, usage, quota=LLM_FREE_QUOTA_TOKENS):
    """剩余额度占**本模型额度**的比例（0~1）。

    排序要用比例不用绝对值：额度不同的模型放一起比绝对剩余，1000 万额度的
    模型会永远排在只有 100 万的前面，把「先用快到期额度」的规则彻底压掉。
    """
    q, _cap = _effective_quota(model, usage, quota)
    if not q:
        return 0.0
    return _remaining_tokens(model, usage, quota) / float(q)


def _fail_streak(model, usage, *, ttl_hours=None, now=None):
    """Return the current *effective* consecutive-failure count for a model.

    用于把「稳定失灵」的模型（空响应/400/超时）沉到候选末尾，避免每次都先
    浪费一轮超时。成功后清零。持久化在 llm_usage.json 的 fail_streak 字段。

    2026-10-26 起带**时效衰减**：只有 `last_fail_at` 落在 TTL（默认 24h）内的
    失败才计入，超期或缺失时间戳一律视为 0（健康）。

    为什么必须衰减：TokenHub 19 个候选模型当天实测全部能返回干净 JSON，但账本
    里 15 个模型背着 3~4 次历史 fail_streak（10-19 前的 glm thinking bug、以及
    「max_tokens 太小被 reasoning_content 吃满 → content 为空」的误判），它们
    因此被永久沉底，整整一个月没被调用过。不设期限的失败记录 = 把一次性故障
    变成永久拉黑。
    """
    rec = usage.get(model, {}) or {}
    streak = rec.get("fail_streak", 0) or 0
    if not streak:
        return 0
    ttl = LLM_FAIL_STREAK_TTL_HOURS if ttl_hours is None else ttl_hours
    if not ttl or ttl <= 0:
        return streak
    raw = rec.get("last_fail_at")
    if not raw:
        # 老账本没有时间戳 → 无法判断新旧，按「陈旧」处理（宁可试一次再沉底）
        return 0
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("/", "-"))
    except Exception:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    now = now or datetime.now(CST)
    if (now - dt).total_seconds() > ttl * 3600:
        return 0
    return streak


def _bump_fail_streak(usage, model, *, reset=False):
    """Increment (or reset) a model's consecutive-failure counter in usage."""
    rec = usage.setdefault(model, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
    if reset:
        rec["fail_streak"] = 0
    else:
        rec["fail_streak"] = rec.get("fail_streak", 0) + 1
        # 时间戳供 _fail_streak 做 TTL 衰减；没有它，失败记录永不过期
        rec["last_fail_at"] = datetime.now(CST).isoformat(timespec="seconds")
    return usage


def _quota_expiry_ts(model, usage):
    """Return the free-quota expiry as a POSIX timestamp; unknown ⇒ +inf (last).

    读 llm_usage.json 的 `free_quota_expires_at`（按 TokenHub 后台截图人工校准，
    形如 "2027-08-11 11:04:10"）。缺失/解析失败一律当作「最晚到期」，排在最后，
    避免无到期信息的模型抢在「快过期的额度」前面被用掉。
    """
    raw = (usage.get(model, {}) or {}).get("free_quota_expires_at")
    if not raw:
        return float("inf")
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("/", "-"))
    except Exception:
        return float("inf")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    return dt.timestamp()


def _is_model_available(model, usage, quota=LLM_FREE_QUOTA_TOKENS, threshold=LLM_USAGE_THRESHOLD,
                        hard_cap=LLM_HARD_CAP_TOKENS):
    """Return True if the model has free quota remaining and is not disabled.

    Five guards (2026-09-27 规则 / 11-17 第 3 道 / 12-04 第 4、5 道):
      1) 阈值 threshold：已用 >= quota*threshold（默认 0.90，即剩余 <=10%）→ 不可用。
      2) 硬上限 hard_cap：已用 >= hard_cap（默认 80 万 tokens）→ 不可用。
         作为「本地计数与后台实际不一致」时的保险丝，避免本地少记导致超额扣费。
      3) **stale（2026-11-17 新增）**：账本有记录、后台快照里查不到该模型 → 不可用。
         查不到额度有两种可能，两种都**绝不允许继续调用**：
           ① 已下架/改名 → 调用必 404，白等一轮超时；
           ② 转成**按量计费** → 不报错、直接扣钱（最危险的一类）。
         为什么线上从没被它害过：轮换列表 `HY3_ROTATION_MODELS` 是白名单，带
         `stale_since` 的模型早已不在列表里，候选构造阶段就进不来。本判据是
         **第二道锁** —— 防的是「有人手工把模型加回列表」或「env 变量
         `HY3_ROTATION_MODELS` 覆盖了白名单」，那时第一道锁形同不存在。
         代价：一次 sync 之后所有模型都会带 `stale_since` 直到下次对账，所以
         只有当**本次 sync 的快照里确实没有它**时才会被打上（见 sync_llm_quota）。
      4) **无后台依据（2026-12-04 新增）**：账本缺 `quota_synced_at` /
         `free_quota_expires_at` → 不可用。这两字段只有 `sync_llm_quota.py`
         从后台截图同步时才会写。挡的是「从没进过后台截图的模型」——典型是
         DASHSCOPE 的 qwen-plus：过去有 key 就进候选，账本无记录→used=0→
         旧逻辑判满额可用，实际按量计费直接扣钱（候选已于 12-04 删除）。
         **这是唯一一个连 stale_since 都挡不住的口子**：它从没进过快照。
         stale 判据优先于本判据：stale 是「曾经同步过、现在查不到」，诊断更具体，
         不能被笼统报成「从没确认过」（两者处置不同）。
      5) **额度声明无效（2026-12-04 新增）**：账本额度 > 官方免费额度且未标
         `paid_plan: True` → 不可用。挡的是「把 TPM 1000 万抄成免费额度」复发
         （12-04 真实扣费 0.61 元的根因），也挡手工改账本绕过硬上限。
    """
    rec = usage.get(model, {}) or {}
    if rec.get("disabled"):
        return False
    if rec.get("stale_since"):
        # 已下架/按量计费：宁可不跑（报 QuotaExhaustedError），也不能悄悄扣钱
        return False
    if not _has_quota_evidence(model, usage):
        # 2026-12-04 第 4 道锁：后台截图从没确认过这个模型（或账本被手工塞了名字）。
        # 典型是 DASHSCOPE 的 qwen-plus 兜底：CI 有 key 时进候选、账本无记录 →
        # used=0 → 旧逻辑判「满额可用」，实际走的是按量计费。无证据即拒调。
        return False
    if not _has_valid_quota_claim(model, usage, quota):
        # 第 5 道锁：额度声明超过官方免费额度却没有 paid_plan（TPM 误抄/手改账本）。
        return False
    used = _model_used_tokens(model, usage)
    # 额度与硬上限都可能是「本模型专属」的（见 _effective_quota）
    q, cap = _effective_quota(model, usage, quota, hard_cap)
    if used >= q * threshold:
        return False
    if cap and used >= cap:
        return False
    return True


def _add_llm_usage(usage, model, usage_info):
    """Add usage_info (prompt/completion/total_tokens) to accumulated usage for model."""
    if not usage_info or not isinstance(usage_info, dict):
        return usage
    prev = usage.setdefault(model, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        prev[k] = prev.get(k, 0) + usage_info.get(k, 0)
    return usage


class QuotaExhaustedError(ValueError):
    """Raised when all LLM candidates have exhausted their free quota or are disabled."""
    pass


def call_llm_json(messages, candidates, *, temperature=0.7, max_tokens=4096, timeout=60,
                  parser=try_parse_json,
                  usage_file=LLM_USAGE_FILE,
                  quota=LLM_FREE_QUOTA_TOKENS,
                  threshold=LLM_USAGE_THRESHOLD,
                  hard_cap=LLM_HARD_CAP_TOKENS,
                  sort_by_remaining=LLM_SORT_BY_REMAINING,
                  sort_by_expiry=LLM_SORT_BY_EXPIRY,
                  max_per_provider=None, max_candidates=18, llm_max_retries=1):
    """Try LLM candidates sequentially until one returns parseable JSON.

    Rotation policy (2026-10-26 免费额度规则):
    - skips models whose free quota is below threshold (default used >=90%)
    - skips models whose local usage hit the hard cap (default 800k tokens)
    - skips models marked disabled (e.g. returned 401/403)
    - if sort_by_remaining: order candidates by
        (近期失败次数 ↑, 免费额度到期时间 ↑, 剩余额度 ↓)
      i.e. 先用「快过期且剩余多」的免费额度，别让免费流量到期作废；
      近期连续失败的模型沉底（失败记录 24h 后自动失效，见 _fail_streak）。
    - single HTTP attempt per candidate (fail-fast)

    Args:
        messages: OpenAI-compatible messages list.
        candidates: list of (url, api_key, model_name) tuples.
        parser: function(text) -> parsed object or None.
        hard_cap: local token cap; usage >= hard_cap ⇒ treat as exhausted.
        sort_by_remaining: True = 启用排序（关闭则保持原候选顺序）。
        sort_by_expiry: True = 到期时间优先；False = 仅按剩余额度降序。
        max_per_provider: legacy per-provider cap; default None = no limit
                          (sequential calls never fan out per provider).
        max_candidates: max number of available candidates to actually call.
        llm_max_retries: retries inside call_llm for each candidate (default 1:
                         zero retries, fail-fast so we rotate to next model).

    Returns:
        (parsed_object, model_used)

    Raises:
        QuotaExhaustedError if all candidates are quota-exhausted or disabled.
        ValueError if available candidates all fail to return usable JSON.
    """
    # 生成阶段内部硬截止（2026-12-14）：到点后不再发起任何新的 LLM 调用，返回空
    # 结果让各生成函数的「本篇不生成」降级分支就地消化，主流程照常落盘发布。
    # **不抛异常**：抛异常可能从某个未捕获调用点冒到 main 外层 except 跳过 save。
    # 未 start() 时 expired() 恒 False，验收/补货脚本与单测不受影响。
    if gen_budget.expired():
        gen_budget.mark("call_llm_json")
        print("   ⏱️ 生成预算已耗尽，跳过本次 LLM 调用（已生成稿件照常落盘发布）")
        return {}, gen_budget.DEADLINE_MODEL_TAG

    usage = _load_llm_usage(usage_file)
    provider_attempts = {}  # 防御：max_per_provider 分支引用，未初始化会触发 NameError

    # Check ALL candidates so we can tell whether the pool is truly exhausted.
    available = []
    exhausted = []
    disabled = []
    stale = []      # 后台查不到（下架/转按量计费）—— 与「额度耗尽」分开报，处置不同
    unconfirmed = []  # 后台截图从没确认过（如 qwen-plus 兜底）—— 无依据，不许调用
    for url, key, model in candidates:
        if not url or not key:
            continue
        if max_per_provider is not None:
            provider_key = (url, key)
            if provider_attempts.get(provider_key, 0) >= max_per_provider:
                continue
            provider_attempts[provider_key] = provider_attempts.get(provider_key, 0) + 1
        if usage.get(model, {}).get("disabled"):
            disabled.append(model)
            continue
        if not _is_model_available(model, usage, quota, threshold, hard_cap):
            used = _model_used_tokens(model, usage)
            q_model, cap_model = _effective_quota(model, usage, quota, hard_cap)
            remaining = _remaining_tokens(model, usage, quota)
            cap_hit = cap_model and used >= cap_model
            # 优先级：stale 最特殊，必须先判 —— 它不是「额度不够」而是「后台查不到」，
            # 报成「免费额度剩余 <=10%」会把人引向「等额度重置」这个错误方向。
            if usage.get(model, {}).get("stale_since"):
                why = (f"后台快照已查不到（stale_since={usage[model]['stale_since']}），"
                       f"疑似下架或转按量计费，禁止调用")
            elif not _has_quota_evidence(model, usage):
                why = ("后台截图从未确认过此模型有免费额度（账本无 quota_synced_at/"
                       "free_quota_expires_at），按量计费风险，拒绝调用")
            elif not _has_valid_quota_claim(model, usage, quota):
                why = ("账本额度超过官方免费额度却未标 paid_plan（疑似把 TPM 当额度），"
                       "拒绝调用")
            elif cap_hit:
                why = f"已达本地硬上限 {int(cap_model):,}"
            else:
                why = f"免费额度剩余 <=10% ({(1-threshold)*100:.0f}%)"
            print(f"   ⏭️ LLM({model}) 跳过：{why}（已用 {used:,}/{int(q_model):,}，"
                  f"剩余 {remaining:,} tokens）")
            if usage.get(model, {}).get("stale_since"):
                stale.append(model)
            elif not (_has_quota_evidence(model, usage)
                      and _has_valid_quota_claim(model, usage, quota)):
                unconfirmed.append(model)
            else:
                exhausted.append(model)
            continue
        available.append((url, key, model))

    # 排序（2026-10-26 起）：
    #   第 1 键 近期失败次数升序 —— 失灵模型沉底，避免每次先白等一轮 60s 超时
    #          （实测 hy4-preview 空响应、glm 系列 400 曾把整跑拖到 20+ 分钟）。
    #          注意：这里用**带 TTL 衰减**的有效失败数，超期的历史失败不再计入。
    #   第 2 键 免费额度到期时间升序 —— 先用快到期的免费额度，别让它到期作废。
    #   第 3 键 剩余额度降序 —— 同到期日内先花剩余最多的，避免单个模型先超额。
    # list.sort 稳定，完全同分时保持原候选顺序。
    if sort_by_remaining and len(available) > 1:
        if sort_by_expiry:
            available.sort(key=lambda c: (
                _fail_streak(c[2], usage),
                _quota_expiry_ts(c[2], usage),
                -_remaining_ratio(c[2], usage, quota),
            ))
        else:
            available.sort(key=lambda c: (
                _fail_streak(c[2], usage),
                -_remaining_ratio(c[2], usage, quota),
            ))
        top = available[0][2]
        _exp = usage.get(top, {}).get("free_quota_expires_at") or "未记录"
        print(f"   🧮 候选排序：首位 {top}（失败次数 {_fail_streak(top, usage)}，"
              f"额度到期 {_exp}，剩余 {_remaining_ratio(top, usage, quota):.0%}）")

    if not available:
        reasons = []
        if exhausted:
            reasons.append(f"免费额度耗尽（剩余 <{(1-threshold)*100:.0f}%）: {', '.join(exhausted)}")
        if unconfirmed:
            reasons.append(f"无后台额度依据（拒绝调用，防按量扣费）: {', '.join(unconfirmed)}")
        if stale:
            reasons.append(f"后台查不到额度（疑似下架/转按量计费，已为省钱拒调）: {', '.join(stale)}")
        if disabled:
            reasons.append(f"key 无效/模型被禁用: {', '.join(disabled)}")
        if reasons:
            raise QuotaExhaustedError("；".join(reasons))
        raise ValueError("没有可用的 LLM 候选（请检查 API key 与额度）")

    last_err = None
    # 预算后半程压缩候选数：慢模型的尾延迟不该把批次拖过 job 超时（未武装时原样返回）。
    _effective_max = gen_budget.candidate_cap(max_candidates)
    for i, (url, key, model) in enumerate(available):
        if i >= _effective_max:
            print(f"   ⏭️ 已达最大尝试数 {_effective_max}，停止 LLM 轮换")
            break
        # 轮换途中也可能耗尽预算（上一候选吃掉一堆时间）。到点直接返回空结果，
        # 不再尝试后续候选——与入口处同一语义，绝不抛异常跳过 save。
        if gen_budget.expired():
            gen_budget.mark("call_llm_json:轮换中")
            print(f"   ⏱️ 生成预算在候选中途耗尽，停止轮换（已尝试 {i} 个）")
            return {}, gen_budget.DEADLINE_MODEL_TAG

        # 单次 HTTP 超时压到剩余预算内，留尾部给落盘/发布（未武装时原样返回）。
        _call_timeout = gen_budget.clamp_timeout(timeout)
        try:
            print(f"   🔧 尝试 LLM: {model}")
            usage_ref = {}
            resp_text = call_llm(url, key, model, messages,
                                 temperature=temperature, max_tokens=max_tokens, timeout=_call_timeout,
                                 fallback_url=None, fallback_key=None, fallback_model=None,
                                 usage_ref=usage_ref,
                                 max_retries=llm_max_retries)
            if not resp_text or not resp_text.strip():
                print(f"   ⚠️ LLM({model}) 返回空内容，跳过")
                # 空内容也要记账（2026-12-09 真机试跑抓出来的漏记）。
                # 截断/空返回是**真花钱**的：kimi-k3 那天 reasoning 吃满 2048，
                # 日志写着「已用 token=8933」，账本 total_tokens 却一动不动——
                # 因为这里只 bump fail_streak、不记账。首选模型每次截断都漏一笔，
                # 正是「额度少记 = 按量扣费」那条事故的入口。
                # usage_ref 在 HTTP 200 后就已填好（call_llm 里 data["usage"]），
                # 拿不到就是 {}，`_add_llm_usage` 自己会跳过，不会写脏数。
                usage = _add_llm_usage(usage, usage_ref.get("model", model),
                                       usage_ref.get("usage", {}))
                _bump_fail_streak(usage, model)
                _save_llm_usage(usage, usage_file)
                continue
            parsed = parser(resp_text)
            if parsed is None:
                print(f"   ⚠️ LLM({model}) 返回内容无法解析为 JSON，尝试下一个模型")
                # 同理：不可解析的响应同样消耗了 token（且往往就是被 reasoning 吃掉的），
                # 不记 = 本地额度比后台乐观，闸门放行一个其实已经用过的模型。
                usage = _add_llm_usage(usage, usage_ref.get("model", model),
                                       usage_ref.get("usage", {}))
                _bump_fail_streak(usage, model)
                _save_llm_usage(usage, usage_file)
                continue
            usage = _add_llm_usage(usage, usage_ref.get("model", model), usage_ref.get("usage", {}))
            _bump_fail_streak(usage, model, reset=True)  # 成功 → 失败连击清零
            _save_llm_usage(usage, usage_file)
            print(f"   ✅ LLM({model}) 返回可用 JSON")
            return parsed, model
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status in (401, 403):
                # 401/403 = key 无效 / 无权限 —— 换 key 之前必然一直失败，值得持久禁用。
                hint = "key 无效" if status == 401 else "无权限"
                print(f"   🚫 LLM({model}) 返回 HTTP {status}（{hint}），标记禁用")
                usage.setdefault(model, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
                usage[model]["disabled"] = True
                _save_llm_usage(usage, usage_file)
            elif status == 402:
                # 402 = 账户欠费 / 余额不足 —— 这是**账户级**问题，不是模型坏了。
                # 充值后即可恢复，因此**绝不持久禁用**，否则充了钱也永远跑不起来
                # （曾导致 2026-09-26 欠费后即使充值，后续批次仍被全部跳过）。
                print(f"   💸 LLM({model}) 返回 HTTP 402（账户欠费/余额不足），本次跳过；"
                      f"充值后自动恢复（不标记禁用）")
            else:
                preview = str(e)[:200]
                print(f"   ⚠️ LLM({model}) HTTP 调用失败: {preview}")
                _bump_fail_streak(usage, model)  # 含 400/404/5xx：沉底以防反复超时
                _save_llm_usage(usage, usage_file)
            last_err = e
        except Exception as e:
            preview = str(e)[:200]
            print(f"   ⚠️ LLM({model}) 调用失败: {preview}")
            _bump_fail_streak(usage, model)  # 超时/连接错误：沉底以防反复超时
            _save_llm_usage(usage, usage_file)
            last_err = e

    raise ValueError(f"前 {len(available)} 个可用候选均未能返回可用 JSON。最后错误: {last_err}")


# ============================================================
# 时效闸门（计划 4.1 / 7.2）：超 NEWS_MAX_AGE_HOURS 的素材不得进新闻流
#   扣分项「发布已过时效内容 -10」的唯一硬性对冲手段。
# ============================================================
CST = timezone(timedelta(hours=8))
NEWS_MAX_AGE_HOURS = 72

# 显式时间字段候选（按优先级）
_NEWS_TIME_KEYS = ("published_at", "publish_time", "pub_time", "publicTime",
                   "publishTime", "updateTime", "createTime", "datetime", "time")

_ABS_TIME_FORMATS = (
    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%d", "%Y/%m/%d",
)

_REL_MINUTES = re.compile(r"(\d+)\s*分钟前")
_REL_HOURS = re.compile(r"(\d+)\s*小时前")
_REL_DAYS = re.compile(r"(\d+)\s*天前")
_MD_HM = re.compile(r"(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})")
_URL_DATE = re.compile(r"/(\d{4})-(\d{2})-(\d{2})/")
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")


def _coerce_dt(v, now):
    """把单个绝对时间值解析为 CST datetime；失败返回 None。"""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.strip().isdigit()):
        try:
            n = float(v)
            if n > 1e12:          # 毫秒时间戳
                n /= 1000.0
            if n > 1e9:           # 合理 epoch 秒
                return datetime.fromtimestamp(n, CST)
        except Exception:
            return None
        return None
    s = str(v).strip()
    if not s:
        return None
    try:                          # ISO（含 Z 后缀）
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=CST)
    except Exception:
        pass
    for fmt in _ABS_TIME_FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=CST)
        except Exception:
            continue
    return None


def _parse_embedded_time(s, now):
    """从文本里解析相对时间 / 缺年份的 MM-DD HH:MM（懂球帝首页形态）。"""
    if not s or not isinstance(s, str):
        return None
    m = _REL_MINUTES.search(s)
    if m:
        return now - timedelta(minutes=int(m.group(1)))
    m = _REL_HOURS.search(s)
    if m:
        return now - timedelta(hours=int(m.group(1)))
    m = _REL_DAYS.search(s)
    if m:
        return now - timedelta(days=int(m.group(1)))
    if "刚刚" in s or "刚才" in s:
        return now
    if s.startswith("昨天"):
        base = now - timedelta(days=1)
        hm = _CLOCK.search(s)
        if hm:
            return base.replace(hour=int(hm.group(1)), minute=int(hm.group(2)), second=0, microsecond=0)
        return base
    if s.startswith("今天"):
        hm = _CLOCK.search(s)
        if hm:
            return now.replace(hour=int(hm.group(1)), minute=int(hm.group(2)), second=0, microsecond=0)
        return now
    m = _MD_HM.search(s)
    if m:
        try:
            dt = datetime(now.year, int(m.group(1)), int(m.group(2)),
                          int(m.group(3)), int(m.group(4)), tzinfo=CST)
            if dt - now > timedelta(days=1):   # 跨年：12-31 在次年 1 月看
                dt = dt.replace(year=now.year - 1)
            return dt
        except Exception:
            return None
    return None


def parse_news_time(item, now=None):
    """解析新闻条目的发布时间（CST datetime）；无法判定返回 None。

    顺序：显式时间字段 → URL 中的日期 → 标题/摘要里的相对时间或 MM-DD HH:MM。
    """
    if not isinstance(item, dict):
        return None
    now = now or datetime.now(CST)
    for k in _NEWS_TIME_KEYS:
        if item.get(k):
            dt = _coerce_dt(item.get(k), now)
            if dt:
                return dt
    for k in ("url", "href"):
        v = item.get(k)
        if isinstance(v, str):
            m = _URL_DATE.search(v)
            if m:
                try:
                    return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=CST)
                except Exception:
                    pass
    for k in ("published_at", "title", "summary", "text", "raw_text"):
        dt = _parse_embedded_time(item.get(k), now)
        if dt:
            return dt
    return None


def filter_fresh_news(items, max_hours=NEWS_MAX_AGE_HOURS, now=None, label=""):
    """时效闸门：剔除发布时间超过 max_hours 的素材。

    返回 (kept, dropped, unknown)：
      - kept    : 通过闸门的条目（附带 _age_hours / _freshness）
      - dropped : [(item, age_hours), ...] 超时被剔
      - unknown : 无法判定时间的条目数（已保留并标记 _freshness="unknown"）

    口径（计划 4.1）：有据可查的过期素材必须硬拦；无法判定时间的保守保留并计入 unknown。
    """
    now = now or datetime.now(CST)
    kept, dropped, unknown = [], [], 0
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        dt = parse_news_time(it, now)
        if dt is None:
            unknown += 1
            it.setdefault("_freshness", "unknown")
            kept.append(it)
            continue
        age = (now - dt).total_seconds() / 3600.0
        if age > max_hours:
            dropped.append((it, round(age, 1)))
            continue
        it["_age_hours"] = round(age, 1)
        it["_freshness"] = "fresh"
        kept.append(it)
    if dropped:
        oldest = max((d[1] for d in dropped), default=0)
        print(f"   🚫 时效闸门[{label or 'news'}]：剔除 {len(dropped)} 条超 {max_hours}h 素材（最旧 {oldest}h）")
    # 计划 4.1 / 7.2：时效闸门台账（可审计「连续 14 天无旧闻新发」）。失败不阻断。
    try:
        import freshness_ledger
        freshness_ledger.note(
            label=label or "news", checked=len(items or []),
            dropped_ages=[d[1] for d in dropped], unknown=unknown,
            kept_ages=[it.get("_age_hours") for it in kept
                       if isinstance(it.get("_age_hours"), (int, float))],
            max_hours=max_hours)
    except Exception:
        pass
    return kept, dropped, unknown
