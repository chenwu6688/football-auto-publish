#!/usr/bin/env python3
"""WxPusher 统一推送模块测试。

场景覆盖：正常推送 / 异常重试 / 重复推送 / 边界（缺凭据、拒收、凭证失效不重试、
落盘脱敏、推送失败不影响调用方）。全部 mock，不发真消息。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import wxpusher_notify as wn  # noqa: E402


class FakeResp:
    def __init__(self, status: int, body: dict):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class TestClassify(unittest.TestCase):
    def test_accepted_only_on_http200_code1000(self):
        self.assertEqual(wn.classify(200, 1000), "accepted")
        self.assertEqual(wn.classify(200, 1001), "credential_invalid")
        self.assertEqual(wn.classify(200, 1002), "uid_invalid")
        self.assertEqual(wn.classify(200, 1003), "uid_invalid")
        self.assertEqual(wn.classify(200, 9999), "rejected")
        self.assertEqual(wn.classify(500, 1000), "network_error")
        self.assertEqual(wn.classify(429, None), "rejected")
        self.assertEqual(wn.classify(None, None, "timeout"), "network_error")

    def test_negative_selftest_classifier_is_not_tautology(self):
        """负向：抹掉 code 判定后必须转红，证明分类真的在看响应。"""
        self.assertNotEqual(wn.classify(200, 1001), wn.classify(200, 1000))
        self.assertNotEqual(wn.classify(500, 1000), wn.classify(200, 1000))


class TestSend(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name) / "wxpusher_evidence.json"
        self.patched = mock.patch.object(wn, "EVIDENCE_PATH", self.tmp)
        self.patched.start()
        self.evidence = lambda: json.loads(self.tmp.read_text(encoding="utf-8"))

    def tearDown(self):
        self.patched.stop()
        self._tmpdir.cleanup()

    # ---------- 正常推送 ----------
    def test_normal_push_accepted_and_recorded(self):
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1000, "msg": "处理成功"})) as p:
            r = wn.send("AT_token", "UID_1", "标题", "正文", verbose=False)
        self.assertTrue(r["ok"])
        self.assertEqual(r["kind"], "accepted")
        self.assertEqual(r["attempts"], 1)
        p.assert_called_once()
        ev = self.evidence()
        self.assertTrue(ev["ok"])
        self.assertEqual(ev["kind"], "accepted")

    def test_evidence_masks_credentials(self):
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1000})):
            wn.send("AT_supersecrettoken", "UID_abcdef", "标题", "正文", verbose=False)
        ev = self.evidence()
        self.assertNotIn("supersecrettoken", json.dumps(ev))
        self.assertNotIn("abcdef", json.dumps(ev))
        self.assertTrue(ev["token_masked"].startswith("AT_***"))

    # ---------- 异常重试 ----------
    def test_network_error_retries_then_succeeds(self):
        calls = []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("connection reset")
            return FakeResp(200, {"code": 1000})

        with mock.patch.object(wn.requests, "post", side_effect=flaky), \
             mock.patch.object(wn.time, "sleep") as sleep:
            r = wn.send("AT_t", "UID_1", "标题", "正文", verbose=False)
        self.assertTrue(r["ok"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(r["attempts"], 2)
        sleep.assert_called_once_with(1)

    def test_network_error_exhausts_retries(self):
        with mock.patch.object(wn.requests, "post", side_effect=OSError("down")), \
             mock.patch.object(wn.time, "sleep") as sleep:
            r = wn.send("AT_t", "UID_1", "标题", "正文", retries=2, verbose=False)
        self.assertFalse(r["ok"])
        self.assertEqual(r["kind"], "network_error")
        self.assertEqual(r["attempts"], 3)
        self.assertEqual(sleep.call_count, 2)

    def test_server_5xx_is_retryable(self):
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(503, {"code": 1000})), \
             mock.patch.object(wn.time, "sleep"):
            r = wn.send("AT_t", "UID_1", "标题", "正文", retries=1, verbose=False)
        self.assertEqual(r["kind"], "network_error")
        self.assertEqual(r["attempts"], 2)

    # ---------- 凭证失效不重试 ----------
    def test_bad_token_does_not_retry(self):
        """code=1001 重试一百次也没用——这正是两周静默拒收的根因。"""
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1001,
                                                           "msg": "appToken不正确"})) as p:
            r = wn.send("AT_bad", "UID_1", "标题", "正文", retries=3, verbose=False)
        self.assertFalse(r["ok"])
        self.assertEqual(r["kind"], "credential_invalid")
        self.assertEqual(r["attempts"], 1)
        p.assert_called_once()
        self.assertIn("appToken", self.evidence()["detail"])

    def test_bad_uid_does_not_retry(self):
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1002})) as p:
            r = wn.send("AT_t", "UID_bad", "标题", "正文", retries=3, verbose=False)
        self.assertEqual(r["kind"], "uid_invalid")
        p.assert_called_once()

    # ---------- 重复推送 ----------
    def test_duplicate_skipped_in_same_process(self):
        seen = set()
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1000})) as p:
            r1 = wn.send("AT_t", "UID_1", "同一条", "正文", seen=seen, verbose=False)
            r2 = wn.send("AT_t", "UID_1", "同一条", "正文", seen=seen, verbose=False)
        self.assertEqual(r1["kind"], "accepted")
        self.assertEqual(r2["kind"], "duplicate_skipped")
        p.assert_called_once()  # 真只发了一次

    def test_duplicate_not_skipped_when_first_rejected(self):
        """第一次被拒收就不该记入 seen，否则真消息被吞。"""
        seen = set()
        with mock.patch.object(wn.requests, "post",
                               side_effect=[FakeResp(200, {"code": 1001}),
                                            FakeResp(200, {"code": 1000})]) as p:
            wn.send("AT_t", "UID_1", "同一条", "正文", seen=seen, verbose=False)
            r2 = wn.send("AT_t", "UID_1", "同一条", "正文", seen=seen, verbose=False)
        self.assertEqual(r2["kind"], "accepted")
        self.assertEqual(p.call_count, 2)

    # ---------- 边界场景 ----------
    def test_missing_credentials_no_network_call(self):
        with mock.patch.object(wn.requests, "post") as p:
            r = wn.send("", "", "标题", "正文", verbose=False)
        self.assertEqual(r["kind"], "missing_credentials")
        self.assertFalse(r["ok"])
        p.assert_not_called()
        self.assertEqual(self.evidence()["kind"], "missing_credentials")

    def test_send_never_raises_on_record_failure(self):
        """落盘炸了不能掩盖推送结果，也不能抛给主任务。"""
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1000})), \
             mock.patch.object(Path, "write_text", side_effect=OSError("disk full")):
            r = wn.send("AT_t", "UID_1", "标题", "正文", verbose=False)
        self.assertTrue(r["ok"])

    def test_malformed_json_is_rejected_not_crash(self):
        resp = FakeResp(200, {})
        resp.json = mock.Mock(side_effect=ValueError("not json"))
        with mock.patch.object(wn.requests, "post", return_value=resp):
            r = wn.send("AT_t", "UID_1", "标题", "正文", verbose=False)
        self.assertEqual(r["kind"], "rejected")
        self.assertFalse(r["ok"])

    def test_zero_retries_means_one_attempt(self):
        with mock.patch.object(wn.requests, "post", side_effect=OSError("down")):
            r = wn.send("AT_t", "UID_1", "标题", "正文", retries=0, verbose=False)
        self.assertEqual(r["attempts"], 1)


class TestWiring(unittest.TestCase):
    """所有推送入口必须走统一模块——防止两套 code 判定再次分叉。"""

    def test_publisher_and_orchestrator_delegate_to_unified_module(self):
        import orchestrator
        import publisher
        for mod in (publisher, orchestrator):
            src = Path(mod.__file__).read_text(encoding="utf-8")
            self.assertIn("wxpusher_notify.send(", src,
                          f"{mod.__name__} 的 send_wxpusher 未走统一模块")

    def test_command_line_scripts_use_unified_module(self):
        for rel in ("scripts/send_wxpusher.py", "scripts/notify_failure.py",
                    "scripts/wxpusher_selfcheck.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("wxpusher_notify", src, f"{rel} 未接统一模块")


class TestCredentialShape(unittest.TestCase):
    """2026-12-09 实测：appToken 被贴进 WXPUSHER_UID，服务端仍回 code=1000。

    受理不等于送达。这两条锁必须在发请求之前就把「填错字段」判死。
    """

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name) / "ev.json"
        self.patched = mock.patch.object(wn, "EVIDENCE_PATH", self.tmp)
        self.patched.start()

    def tearDown(self):
        self.patched.stop()
        self._tmpdir.cleanup()

    def test_uid_filled_with_apptoken_is_rejected_before_request(self):
        with mock.patch.object(wn.requests, "post") as p:
            r = wn.send("AT_" + "a" * 32, "AT_" + "a" * 32, "标题", "正文", verbose=False)
        self.assertEqual(r["kind"], "uid_invalid")
        self.assertIn("appToken", r["detail_hint"])
        p.assert_not_called()

    def test_uid_without_prefix_is_rejected(self):
        with mock.patch.object(wn.requests, "post") as p:
            r = wn.send("AT_" + "a" * 32, "abcdef123456", "标题", "正文", verbose=False)
        self.assertEqual(r["kind"], "uid_invalid")
        p.assert_not_called()

    def test_token_without_prefix_is_rejected(self):
        with mock.patch.object(wn.requests, "post") as p:
            r = wn.send("sk-something", "UID_" + "b" * 28, "标题", "正文", verbose=False)
        self.assertEqual(r["kind"], "credential_invalid")
        p.assert_not_called()

    def test_accepted_with_zero_recipients_is_not_success(self):
        """code=1000 但 data=[] → 没有任何人会收到，不能算成功。"""
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1000, "msg": "处理成功",
                                                           "data": []})):
            r = wn.send("AT_" + "a" * 32, "UID_" + "b" * 28, "标题", "正文", verbose=False)
        self.assertFalse(r["ok"], "0 收件人必须判失败，否则手机收不到也显示绿")
        self.assertEqual(r["kind"], "no_recipient")
        self.assertEqual(r["receipts"], 0)

    def test_accepted_with_recipient_record_stays_success(self):
        body = {"code": 1000, "msg": "处理成功",
                "data": [{"uid": "UID_x", "sendRecordId": 1}]}
        with mock.patch.object(wn.requests, "post", return_value=FakeResp(200, body)):
            r = wn.send("AT_" + "a" * 32, "UID_" + "b" * 28, "标题", "正文", verbose=False)
        self.assertTrue(r["ok"])
        self.assertEqual(r["receipts"], 1)

    def test_missing_data_field_is_not_treated_as_zero_recipients(self):
        """服务端没回 data 时不能臆断「没人收」——缺证据≠失败。"""
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1000})):
            r = wn.send("AT_" + "a" * 32, "UID_" + "b" * 28, "标题", "正文", verbose=False)
        self.assertTrue(r["ok"])
        self.assertIsNone(r["receipts"])


class TestVerifyNoSideEffect(unittest.TestCase):
    """验收脚本调采集 run() 时不得真发告警（2026-12-09 真发过一条）。"""

    def _cte(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import collect_toutiao_exports as cte
        return cte

    def test_run_with_notify_false_sends_nothing(self):
        cte = self._cte()
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(cte, "send_wxpusher") as s:
            r = cte.run(auth_file=Path(td) / "none.json", inbox=Path(td) / "inbox",
                        notify=False)
        self.assertEqual(r["status"], "no_auth")
        s.assert_not_called()

    def test_run_default_still_notifies_on_no_auth(self):
        """默认仍要告警——不能为了测试干净把真实故障通知也关掉。"""
        cte = self._cte()
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(cte, "send_wxpusher") as s:
            cte.run(auth_file=Path(td) / "none.json", inbox=Path(td) / "inbox")
        s.assert_called_once()



class TestSingleEndpoint(unittest.TestCase):
    """端点与受理判定只许一处定义。

    2026-12-09 复盘：5 个脚本各自内联 requests.post，只发不判 code，
    code=1001「appToken不正确」被当成「已发送」，推送失联两周无人发现。
    现在除 wxpusher_notify 外，任何文件不得持有端点，也不得在 workflow 里内联调用。
    """

    ALLOW = {"wxpusher_notify.py"}

    def _self_path(self):
        """本文件自己写着端点字符串（喂给守卫的反例），必须排除，否则自指假红。"""
        return Path(__file__).resolve()

    def _py_files(self):
        out = []
        for p in ROOT.rglob("*.py"):
            parts = set(p.parts)
            if parts & {".git", "__pycache__", "output", "node_modules"}:
                continue
            out.append(p)
        return out

    def test_no_hardcoded_endpoint_outside_module(self):
        offenders = [str(p.relative_to(ROOT)) for p in self._py_files()
                     if p.name not in self.ALLOW
                     and p.resolve() != self._self_path()
                     and "wxpusher.zjiecode.com" in p.read_text(encoding="utf-8",
                                                                errors="ignore")]
        self.assertEqual(offenders, [],
                         "这些文件自建 WxPusher 调用，绕过了受理校验/重试/留证")

    def test_selfcheck_watch_paths_point_at_real_files(self):
        """自检的 push 触发路径必须真实存在。

        2026-12-09 实锤：paths 写的是 `scripts/wxpusher_notify.py`，模块却在仓库根目录
        ——改推送实现不会触发自检，最该验的改动反而漏掉。幽灵路径比没写更坏，
        因为它看上去「已经配了」。
        """
        import re
        wf = ROOT / ".github" / "workflows" / "wxpusher-selfcheck.yml"
        text = wf.read_text(encoding="utf-8")
        block = text.split("paths:", 1)[1].split("workflow_dispatch:", 1)[0]
        paths = re.findall(r"-\s*'([^']+)'", block)
        self.assertIn("wxpusher_notify.py", paths, "推送模块改动必须触发自检")
        missing = [p for p in paths if not (ROOT / p).exists()]
        self.assertEqual(missing, [], f"paths 指向不存在的文件（永不触发）：{missing}")

    def test_workflows_never_inline_the_endpoint(self):
        """workflow 内联 requests.post 同样只发不判 code，必须走 send_wxpusher.py。"""
        offenders = [str(p.relative_to(ROOT))
                     for p in (ROOT / ".github").rglob("*.yml")
                     if "wxpusher.zjiecode.com" in p.read_text(encoding="utf-8",
                                                                errors="ignore")]
        self.assertEqual(offenders, [], "workflow 应调用 scripts/send_wxpusher.py")

    def _calls_shared_module(self, tree, func_node):
        import ast
        for node in ast.walk(func_node):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                v = node.func.value
                if isinstance(v, ast.Name) and v.id == "wxpusher_notify":
                    return True
        return False

    def test_alert_helpers_delegate_to_shared_module(self):
        """四条告警路径必须落在统一模块上，不能各自 requests.post。"""
        import ast
        cases = [
            ("scripts/weekly_rank_audit.py", "_push"),
            ("scripts/check_calibration_push.py", "send_alert"),
            ("scripts/remind_llm_calibration.py", "send"),
        ]
        for rel, fname in cases:
            src = (ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src)
            fn = next((n for n in ast.walk(tree)
                       if isinstance(n, ast.FunctionDef) and n.name == fname), None)
            self.assertIsNotNone(fn, f"{rel} 缺 {fname}")
            self.assertTrue(self._calls_shared_module(tree, fn),
                            f"{rel}:{fname} 未走 wxpusher_notify")
        # health_check_scraper 的告警在 main() 内联，按模块级校验
        hc = (ROOT / "scripts/health_check_scraper.py").read_text(encoding="utf-8")
        self.assertIn("wxpusher_notify.send", hc, "health_check_scraper 告警未走统一模块")



class TestPayloadShape(unittest.TestCase):
    """通知长什么样也是行为的一部分（2026-12-09 截图复现标题重复两遍）。"""

    def setUp(self):
        import tempfile
        self.td = tempfile.TemporaryDirectory()
        self.ev = Path(self.td.name) / "ev.json"
        self.token = "AT_" + "a" * 32
        self.uid = "UID_" + "b" * 28

    def tearDown(self):
        self.td.cleanup()

    def _capture(self, resp_body=None):
        sent = {}

        def fake_post(url, json=None, **kw):
            sent.update(json or {})
            return FakeResp(200, resp_body or {"code": 1000, "data": [1]})

        return sent, mock.patch.object(wn.requests, "post", fake_post)

    def test_body_drops_leading_title_line(self):
        """自检正文首行就是标题：去掉那一行，别让正文再重复一遍。"""
        sent, patcher = self._capture()
        with patcher:
            wn.send(self.token, self.uid, "足球自媒体 · 推送通道自检",
                    "足球自媒体 · 推送通道自检\n时间: 11:24", verbose=False,
                    evidence_path=self.ev)
        self.assertNotIn("足球自媒体 · 推送通道自检", sent["content"],
                         "标题只走 summary，正文不该再出现")
        self.assertTrue(sent["content"].startswith("时间: 11:24"))

    def test_body_never_prepends_title(self):
        sent, patcher = self._capture()
        with patcher:
            wn.send(self.token, self.uid, "足球自媒体 📝", "2026-12-09 文章生成完成\n\n生成 2/2 篇",
                    verbose=False, evidence_path=self.ev)
        self.assertNotIn("足球自媒体 📝", sent["content"],
                         "summary 已经是标题，正文再前置一遍＝同一条消息里标题出现两次")
        self.assertTrue(sent["content"].startswith("2026-12-09 文章生成完成"))
        self.assertEqual(sent["summary"], "足球自媒体 📝")

    def test_summary_is_title_not_body_head(self):
        """不传 summary 时服务端截 content 开头 → 列表里标题又出现一遍。"""
        sent, patcher = self._capture()
        with patcher:
            wn.send(self.token, self.uid, "足球自媒体 · 推送通道自检", "正文",
                    verbose=False, evidence_path=self.ev)
        self.assertEqual(sent["summary"], "足球自媒体 · 推送通道自检")
        self.assertLessEqual(len(sent["summary"]), wn.SUMMARY_LIMIT)

    def test_summary_truncated_to_server_limit(self):
        long_title = "标" * 200
        sent, patcher = self._capture()
        with patcher:
            wn.send(self.token, self.uid, long_title, "正文", verbose=False,
                    evidence_path=self.ev)
        self.assertEqual(len(sent["summary"]), wn.SUMMARY_LIMIT)


class TestContentLimits(unittest.TestCase):
    """服务端 content 硬限制：>40000 字符或 >65535 字节返回 code=1001 且不建任务。"""

    def setUp(self):
        import tempfile
        self.td = tempfile.TemporaryDirectory()
        self.ev = Path(self.td.name) / "ev.json"
        self.token = "AT_" + "a" * 32
        self.uid = "UID_" + "b" * 28

    def tearDown(self):
        self.td.cleanup()

    def test_fit_content_keeps_short_body_untouched(self):
        body, truncated = wn.fit_content("短正文")
        self.assertEqual(body, "短正文")
        self.assertFalse(truncated)

    def test_fit_content_truncates_long_body_and_marks_it(self):
        body, truncated = wn.fit_content("字" * 50000)
        self.assertTrue(truncated)
        self.assertEqual(len(body[: wn.MAX_CONTENT_CHARS]), min(len(body), wn.MAX_CONTENT_CHARS))
        self.assertLessEqual(len(body.encode("utf-8")), wn.MAX_CONTENT_BYTES)
        self.assertTrue(body.endswith(wn.TRUNCATE_NOTE))

    def test_oversized_push_still_sent_and_recorded_as_truncated(self):
        sent = {}

        def fake_post(url, json=None, **kw):
            sent.update(json or {})
            return FakeResp(200, {"code": 1000, "data": [1]})

        with mock.patch.object(wn.requests, "post", fake_post):
            r = wn.send(self.token, self.uid, "长文告警", "字" * 50000,
                        verbose=False, evidence_path=self.ev)
        self.assertTrue(r["ok"], "截断后仍应发出去，不能因为太长就整条丢掉")
        self.assertTrue(r["truncated"])
        self.assertLessEqual(len(sent["content"].encode("utf-8")), wn.MAX_CONTENT_BYTES)
        ev = json.loads(self.ev.read_text(encoding="utf-8"))
        self.assertTrue(ev["truncated"], "截断必须留证，否则没人知道内容不完整")

    def test_code_1001_with_length_msg_is_not_blamed_on_token(self):
        """1001 有两种含义：内容超限 vs appToken 不正确。归因错了会让人白改 Secret。"""
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1001,
                                                           "msg": "content长度超出限制"})):
            r = wn.send(self.token, self.uid, "标题", "正文", verbose=False,
                        evidence_path=self.ev)
        self.assertEqual(r["kind"], "content_too_long")
        self.assertNotIn("appToken", wn.KIND_DETAIL[r["kind"]])

    def test_code_1001_without_length_hint_still_means_bad_token(self):
        with mock.patch.object(wn.requests, "post",
                               return_value=FakeResp(200, {"code": 1001,
                                                           "msg": "appToken不正确"})):
            r = wn.send(self.token, self.uid, "标题", "正文", verbose=False,
                        evidence_path=self.ev)
        self.assertEqual(r["kind"], "credential_invalid")


if __name__ == "__main__":
    unittest.main()
