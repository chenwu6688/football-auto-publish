"""周一校准推送值守测试（scripts/check_calibration_push.py）。

背景：2026-10-19 GitHub 整次丢弃 calibration-reminder 的 09:03 调度触发，
既无 failed 也无 queued。值守脚本在 heartbeat 午检时核对，缺运行才告警。
"""

import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import check_calibration_push as ccp  # noqa: E402


class FakeResp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}
        self.text = str(self._payload)[:200]

    def json(self):
        return self._payload


def _runs(*created_ats, status="completed", conclusion="success"):
    return [
        {"created_at": ts, "status": status, "conclusion": conclusion}
        for ts in created_ats
    ]


@pytest.fixture
def github_env(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "chenwu6688/football-auto-publish")
    monkeypatch.setenv("GITHUB_TOKEN", "fake-token")
    # 假凭据也要带真实前缀：统一推送模块会做 AT_/UID_ 前缀体检，
    # 用裸字符串会在发请求前就被判 uid_invalid，测不到告警路径。
    monkeypatch.setenv("WXPUSHER_APPTOKEN", "AT_fake-app")
    monkeypatch.setenv("WXPUSHER_UID", "UID_fake-uid")


def test_non_monday_skips_without_api_call(monkeypatch):
    called = {"get": 0}
    monkeypatch.setattr("requests.get", lambda *a, **k: called.__setitem__("get", 1))
    # 2026-10-20 是周二
    assert ccp.main(["--date", "2026-10-20"]) == 0
    assert called["get"] == 0, "非周一不应查询 API"


def test_monday_with_run_does_not_alert(github_env, monkeypatch):
    posted = []
    monkeypatch.setattr(
        "requests.get",
        lambda *a, **k: FakeResp(200, {"workflow_runs": _runs("2026-10-19T02:05:00Z")}),
    )
    monkeypatch.setattr("requests.post", lambda *a, **k: posted.append(k) or FakeResp(200, {"code": 1000}))

    assert ccp.main(["--date", "2026-10-19"]) == 0
    assert not posted, "已有运行不应告警"


def test_queued_run_counts_as_triggered(github_env, monkeypatch):
    """排队中说明只是延迟（GitHub 高峰期常见），不算丢调度，不告警。"""
    posted = []
    monkeypatch.setattr(
        "requests.get",
        lambda *a, **k: FakeResp(200, {"workflow_runs": _runs(
            "2026-10-19T01:05:00Z", status="queued", conclusion=None)}),
    )
    monkeypatch.setattr("requests.post", lambda *a, **k: posted.append(k) or FakeResp(200, {"code": 1000}))

    assert ccp.main(["--date", "2026-10-19"]) == 0
    assert not posted, "queued 应视为已触发"


def test_monday_without_run_alerts(github_env, monkeypatch):
    posted = []
    monkeypatch.setattr(
        "requests.get",
        lambda *a, **k: FakeResp(200, {"workflow_runs": _runs(
            "2026-10-12T01:05:00Z", "2026-10-05T01:05:00Z")}),
    )

    def fake_post(url, json=None, **kw):
        posted.append(json)
        return FakeResp(200, {"code": 1000})

    monkeypatch.setattr("requests.post", fake_post)

    assert ccp.main(["--date", "2026-10-19"]) == 0
    assert len(posted) == 1, "缺运行应推送一次告警"
    content = posted[0]["content"]
    assert "2026-10-19" in content
    assert "actions/workflows/calibration-reminder.yml" in content, "必须给出补跑链接"


def test_alert_push_failure_returns_nonzero(github_env, monkeypatch):
    monkeypatch.setattr(
        "requests.get",
        lambda *a, **k: FakeResp(200, {"workflow_runs": _runs("2026-10-12T01:05:00Z")}),
    )
    monkeypatch.setattr("requests.post", lambda *a, **k: FakeResp(200, {"code": 1001}))

    assert ccp.main(["--date", "2026-10-19"]) == 1, "告警未受理应返回 1 便于 CI 标红"


def test_utc_previous_day_converts_to_today(monkeypatch, github_env):
    """UTC 10-18 17:00 = CST 10-19 01:00，必须算今日运行（时区换算回归）。"""
    posted = []
    monkeypatch.setattr(
        "requests.get",
        lambda *a, **k: FakeResp(200, {"workflow_runs": _runs("2026-10-18T17:00:00Z")}),
    )
    monkeypatch.setattr("requests.post", lambda *a, **k: posted.append(k) or FakeResp(200, {"code": 1000}))

    assert ccp.main(["--date", "2026-10-19"]) == 0
    assert not posted, "跨 UTC 日界的同一天运行不得误判为缺失"


def test_missing_credentials_skips_silently(monkeypatch):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    called = {"get": 0}
    monkeypatch.setattr("requests.get", lambda *a, **k: called.__setitem__("get", 1))
    assert ccp.main(["--date", "2026-10-19"]) == 0
    assert called["get"] == 0


def test_api_error_does_not_fake_alert(github_env, monkeypatch):
    monkeypatch.setattr("requests.get", lambda *a, **k: FakeResp(500, {"message": "boom"}))
    posted = []
    monkeypatch.setattr("requests.post", lambda *a, **k: posted.append(k) or FakeResp(200, {"code": 1000}))
    assert ccp.main(["--date", "2026-10-19"]) == 0
    assert not posted, "拿不到运行记录时不得伪造「缺失」告警"


def test_dry_run_does_not_push(github_env, monkeypatch):
    monkeypatch.setattr(
        "requests.get",
        lambda *a, **k: FakeResp(200, {"workflow_runs": _runs("2026-10-12T01:05:00Z")}),
    )
    posted = []
    monkeypatch.setattr("requests.post", lambda *a, **k: posted.append(k) or FakeResp(200, {"code": 1000}))
    assert ccp.main(["--date", "2026-10-19", "--dry-run"]) == 0
    assert not posted


class TestDefaultTargetAndFailure:
    """2026-12-14 事故：日期口径分叉 + failed 被当成「已触发」静默放过。"""

    @pytest.fixture(autouse=True)
    def _env(self, github_env):
        return github_env

    def test_early_morning_defaults_to_previous_day(self):
        """CST 03:26 的延迟终检不能拿「今天」当目标日——09:03 调度还没到点。"""
        from datetime import datetime, timezone, timedelta
        cst = timezone(timedelta(hours=8))
        d, assumed = ccp._default_target(datetime(2026, 12, 14, 3, 26, tzinfo=cst))
        assert d.isoformat() == "2026-12-13"
        assert assumed is True

    def test_after_schedule_uses_today(self):
        from datetime import datetime, timezone, timedelta
        cst = timezone(timedelta(hours=8))
        d, assumed = ccp._default_target(datetime(2026, 12, 14, 10, 0, tzinfo=cst))
        assert d.isoformat() == "2026-12-14"
        assert assumed is False

    def test_failed_run_also_alerts(github_env, monkeypatch):
        """有运行但全 failed 必须告警，且文案要说「脚本故障」不是「丢调度」。"""
        posted = []
        monkeypatch.setattr(
            "requests.get",
            lambda *a, **k: FakeResp(200, {"workflow_runs": _runs(
                "2026-12-07T01:42:00Z", status="completed", conclusion="failure")}),
        )
        monkeypatch.setattr("requests.post",
                            lambda *a, **k: posted.append(k) or FakeResp(200, {"code": 1000}))
        assert ccp.main(["--date", "2026-12-07"]) == 0
        assert len(posted) == 1
        body = str(posted[0])
        assert "脚本/推送故障" in body
        assert "不是丢调度" in body

    def test_success_run_still_silent(github_env, monkeypatch):
        posted = []
        monkeypatch.setattr(
            "requests.get",
            lambda *a, **k: FakeResp(200, {"workflow_runs": _runs("2026-11-30T01:05:00Z")}),
        )
        monkeypatch.setattr("requests.post",
                            lambda *a, **k: posted.append(k) or FakeResp(200, {"code": 1000}))
        assert ccp.main(["--date", "2026-11-30"]) == 0
        assert not posted


def test_workflow_passes_resolved_target_date():
    """workflow 调用形式契约：必须把 resolve_slot 的 target 传给脚本。

    10-15 已经有「workflow 传 --headless 但 argparse 没有」的教训——
    两份契约必须至少有一处静态守卫，否则只在真实调度日才炸。
    """
    wf = (ROOT / ".github" / "workflows" / "heartbeat.yml").read_text(encoding="utf-8")
    assert "check_calibration_push.py --date" in wf
    assert "steps.slot.outputs.target" in wf
