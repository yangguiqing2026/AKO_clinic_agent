# -*- coding: utf-8 -*-
"""治疗科处方路由与执行测试（P2）。"""
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as clinic_main


def _base() -> Path:
    base = Path(r"D:\AKO\ako_test_tmp") / f"clinic_p2_tx_{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _clean_doc(agent_path: str = "") -> Dict[str, Any]:
    doc: Dict[str, Any] = {
        "diagnosis_id": "DS-20261019-101",
        "timestamp": "2026-10-19T11:00:00+08:00",
        "patient": "AKO_sandbox_agent",
        "tribunal": {"structure_auditor": {"model": "test", "verdict": "clean", "findings": []}},
        "findings": [],
        "overall_verdict": "clean",
        "prescription_hint": None,
    }
    if agent_path:
        doc["agent_path"] = agent_path
    return doc


def _hub_recorder() -> tuple[List[tuple], Any]:
    calls: List[tuple] = []

    def fake_hub(agent_id: str, diagnosis_id: str, status: str, **kwargs: Any) -> Dict[str, Any]:
        calls.append((agent_id, diagnosis_id, status, kwargs))
        return {"delivered": True, "mode": "test", "error": ""}

    return calls, fake_hub


def _stub_notifications(monkeypatch: pytest.MonkeyPatch) -> None:
    from therapy.executor import alert_channel

    monkeypatch.setattr(
        alert_channel, "send_treatment_alert",
        lambda *args, **kwargs: {"delivered": True, "channel": "stub"})
    monkeypatch.setattr(
        alert_channel, "append_review_entry",
        lambda *args, **kwargs: {"appended": True, "channel": "stub"})


def test_prescription_mapping() -> None:
    assert clinic_main._select_prescription(_clean_doc()) == "A_pass"
    assert clinic_main._select_prescription({
        **_clean_doc(), "overall_verdict": "confirmed",
        "prescription_hint": "security_breach",
    }) == "C_block"
    assert clinic_main._select_prescription({
        **_clean_doc(), "overall_verdict": "suspected",
        "prescription_hint": "auto_fixable",
    }) == "B_auto_fix"
    assert clinic_main._select_prescription({
        **_clean_doc(), "overall_verdict": "conflicted",
        "prescription_hint": "human_required",
    }) == "D_human"
    # 2026-12-01 规则细化：requires_human_review 恒真不再无差别降级低风险 B。
    # 空 findings 不构成低风险修复 -> 仍降级 D_human（保守默认）。
    assert clinic_main._select_prescription({
        **_clean_doc(), "overall_verdict": "suspected",
        "prescription_hint": "auto_fixable", "requires_human_review": True,
    }) == "D_human"
    # 低风险 config 备注类修复（JSON patch、无 security/critical）-> 保留 B_auto_fix
    _low_risk_doc = {
        **_clean_doc(), "overall_verdict": "suspected",
        "prescription_hint": "auto_fixable", "requires_human_review": True,
        "findings": [{
            "finding_id": "F-1", "severity": "warning", "category": "structure",
            "target_file": "config.json", "confidence": 0.9,
            "suggested_fix": {"format": "json_patch_rfc6902",
                              "patch": [{"op": "add", "path": "/structure/notes/-",
                                         "value": "审计备注"}]},
        }],
    }
    assert clinic_main._select_prescription(_low_risk_doc) == "B_auto_fix"
    # security finding 不被视为低风险 -> 仍降级 D_human
    assert clinic_main._select_prescription({
        **_low_risk_doc,
        "findings": [{**_low_risk_doc["findings"][0], "category": "security"}],
    }) == "D_human"


def test_dry_run_does_not_call_prescription_or_hub() -> None:
    calls, fake_hub = _hub_recorder()
    log = clinic_main._execute_treatment(
        _clean_doc(), dry_run=True, hub_status_func=fake_hub,
    )
    assert log["execution_status"] == "skipped_dry_run"
    assert log["prescription_type"] == "A_pass"
    assert not calls


def test_a_pass_updates_hub_healthy() -> None:
    calls, fake_hub = _hub_recorder()
    log = clinic_main._execute_treatment(
        _clean_doc(), dry_run=False, hub_status_func=fake_hub,
    )
    assert log["prescription_type"] == "A_pass"
    assert log["execution_status"] == "executed"
    assert calls[0][2] == "healthy"
    assert log["details"]["hub_status"]["delivered"] is True


def test_c_block_updates_hub_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_notifications(monkeypatch)
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(), "overall_verdict": "confirmed",
        "prescription_hint": "security_breach",
        "findings": [{
            "finding_id": "F-SEC", "severity": "critical",
            "category": "security", "description": "secret leak",
            "confidence": 0.95,
        }],
    }
    log = clinic_main._execute_treatment(doc, dry_run=False, hub_status_func=fake_hub)
    assert log["prescription_type"] == "C_block"
    assert log["execution_status"] == "executed"
    assert calls[0][2] == "blocked"


def test_d_human_updates_hub_quarantine(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_notifications(monkeypatch)
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(), "overall_verdict": "conflicted",
        "prescription_hint": "human_required",
    }
    log = clinic_main._execute_treatment(
        doc, dry_run=False, hub_status_func=fake_hub,
        allowed_prescriptions={"D_human"},
    )
    assert log["prescription_type"] == "D_human"
    assert log["execution_status"] == "executed"
    assert calls[0][2] == "quarantine"


def test_a_pass_for_patrol_case_defers_until_recheck() -> None:
    """巡检病单的 A_pass 不直接刷 healthy，等巡检复测确认。"""
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(),
        "request_origin": {
            "request_type": "repair_request",
            "trigger_source": "AKO_cluster_guardian_agent",
            "evidence": {"patrol_id": "patrol_test"},
        },
    }

    log = clinic_main._execute_treatment(doc, dry_run=False, hub_status_func=fake_hub)

    assert log["prescription_type"] == "A_pass"
    assert log["execution_status"] == "executed"
    assert log["details"]["hub_status"]["deferred"] is True
    assert log["details"]["hub_status"]["patrol_id"] == "patrol_test"
    assert calls == []


def test_d_human_is_policy_skipped_by_default() -> None:
    """生产白名单只放行 A/C：D_human 必须留痕，不得隔离生产服务。"""
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(), "overall_verdict": "conflicted",
        "prescription_hint": "human_required",
    }

    log = clinic_main._execute_treatment(doc, dry_run=False, hub_status_func=fake_hub)

    assert log["prescription_type"] == "D_human"
    assert log["execution_status"] == "skipped_policy"
    assert log["details"]["allowed_prescriptions"] == ["A_pass", "C_block"]
    assert calls == []


def test_repair_request_for_non_active_agent_is_skipped() -> None:
    """全域名册演练：standby/orphan 只诊断，不改健康状态。"""
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(),
        "request_origin": {
            "request_type": "repair_request",
            "trigger_source": "AKO_cluster_guardian_agent",
            "evidence": {"registry_status": "standby", "patrol_id": "patrol_full"},
        },
    }

    log = clinic_main._execute_treatment(doc, dry_run=False, hub_status_func=fake_hub)

    assert log["execution_status"] == "skipped_policy"
    assert log["details"]["reason"] == "non_active_agent"
    assert calls == []


def test_d_human_for_active_repair_executes(monkeypatch: pytest.MonkeyPatch) -> None:
    """D 隔离仅对巡检来源的 active Agent 放行。"""
    _stub_notifications(monkeypatch)
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(), "overall_verdict": "conflicted",
        "prescription_hint": "human_required",
        "request_origin": {
            "request_type": "repair_request",
            "evidence": {"registry_status": "active", "patrol_id": "patrol_active"},
        },
    }

    log = clinic_main._execute_treatment(doc, dry_run=False, hub_status_func=fake_hub)

    assert log["prescription_type"] == "D_human"
    assert log["execution_status"] == "executed"
    assert calls[0][2] == "quarantine"


def test_d_human_for_standby_repair_is_skipped() -> None:
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(), "overall_verdict": "conflicted",
        "prescription_hint": "human_required",
        "request_origin": {
            "request_type": "repair_request",
            "evidence": {"registry_status": "standby"},
        },
    }

    log = clinic_main._execute_treatment(doc, dry_run=False, hub_status_func=fake_hub)

    assert log["execution_status"] == "skipped_policy"
    assert log["details"]["reason"] == "non_active_agent"
    assert calls == []


def test_d_human_for_log_only_degradation_is_skipped() -> None:
    """仅日志停更的 active Agent 不隔离，保持告警与人工处置。"""
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(), "overall_verdict": "conflicted",
        "prescription_hint": "human_required",
        "request_origin": {
            "request_type": "repair_request",
            "evidence": {
                "registry_status": "active",
                "checks": [
                    {"check": "port", "status": "pass", "detail": "ok"},
                    {"check": "log", "status": "fail", "detail": "stale"},
                ],
            },
        },
    }

    log = clinic_main._execute_treatment(doc, dry_run=False, hub_status_func=fake_hub)

    assert log["execution_status"] == "skipped_policy"
    assert log["details"]["reason"] == "log_only_degradation"
    assert calls == []


def test_review_queue_is_idempotent() -> None:
    from therapy.executor import alert_channel

    base = _base()
    try:
        queue = base / "review_queue.md"
        first = alert_channel.append_review_entry(
            "AKO_demo_agent", "C_block", "DS-DEMO-001", "demo", queue_path=queue)
        second = alert_channel.append_review_entry(
            "AKO_demo_agent", "C_block", "DS-DEMO-001", "demo", queue_path=queue)
        text = queue.read_text(encoding="utf-8")

        assert first["appended"] is True
        assert second["appended"] is False
        assert second["reason"] == "duplicate"
        assert text.count("DS-DEMO-001") == 1
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_treatment_alert_uses_notifier(monkeypatch: pytest.MonkeyPatch) -> None:
    from therapy.executor import alert_channel

    sent: list = []

    class FakeNotifier:
        def __init__(self, config):
            self.config = config

        def send_email(self, subject, body, retries=1):
            sent.append((subject, body))
            return True

    monkeypatch.setenv("AKO_ALERT_EMAIL", "test@example.com")
    result = alert_channel.send_treatment_alert(
        "AKO_demo_agent", "D_human", "DS-DEMO-002", "demo",
        notifier_factory=FakeNotifier)

    assert result["delivered"] is True
    assert result["recipient"] == "test@example.com"
    assert "D_human" in sent[0][0]


def test_treatment_alert_loads_smtp_from_secrets(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from therapy.executor import alert_channel

    base = _base()
    try:
        secrets = base / "secrets.env"
        secrets.write_text("SMTP_PASS=test-secret\n", encoding="utf-8")
        monkeypatch.delenv("SMTP_PASS", raising=False)
        monkeypatch.setenv("AKO_ALERT_EMAIL", "test@example.com")
        monkeypatch.setattr(alert_channel, "SECRETS_ENV", secrets)

        class FakeNotifier:
            def __init__(self, config):
                self.config = config

            def send_email(self, subject, body, retries=1):
                return True

        result = alert_channel.send_treatment_alert(
            "AKO_demo_agent", "C_block", "DS-DEMO-003", "demo",
            notifier_factory=FakeNotifier)

        assert result["delivered"] is True
        assert "SMTP_PASS" in __import__("os").environ
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_c_block_triggers_notification_and_queue(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from therapy.executor import alert_channel

    calls: list = []
    monkeypatch.setattr(
        alert_channel, "send_treatment_alert",
        lambda *args, **kwargs: calls.append(("mail", args)) or {"delivered": True})
    monkeypatch.setattr(
        alert_channel, "append_review_entry",
        lambda *args, **kwargs: calls.append(("queue", args)) or {"appended": True})

    calls_hub, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(), "overall_verdict": "confirmed",
        "prescription_hint": "security_breach",
        "findings": [{"finding_id": "F-1", "severity": "critical",
                      "category": "security", "description": "x",
                      "confidence": 0.9}],
    }

    log = clinic_main._execute_treatment(
        doc, dry_run=False, hub_status_func=fake_hub,
        allowed_prescriptions={"C_block"},
    )

    assert log["execution_status"] == "executed"
    assert log["details"]["notification"]["delivered"] is True
    assert log["details"]["review_queue"]["appended"] is True
    assert [c[0] for c in calls] == ["mail", "queue"]


def test_b_low_risk_allowlist() -> None:
    ok_doc = {
        "findings": [{
            "finding_id": "F-1", "severity": "warning", "category": "structure",
            "target_file": "config.json", "confidence": 0.9,
            "suggested_fix": {"format": "json_patch_rfc6902",
                              "patch": [{"op": "replace", "path": "/v", "value": 2}]},
        }],
    }
    assert clinic_main._b_is_low_risk(ok_doc) == (True, "")
    assert clinic_main._b_is_low_risk({
        "findings": [{**ok_doc["findings"][0], "category": "security"}],
    })[0] is False
    assert clinic_main._b_is_low_risk({
        "findings": [{**ok_doc["findings"][0], "severity": "critical"}],
    })[0] is False
    assert clinic_main._b_is_low_risk({
        "findings": [{**ok_doc["findings"][0], "target_file": "main.py"}],
    })[0] is False
    big_patch = {"format": "json_patch_rfc6902",
                 "patch": [{"op": "add", "path": f"/k{i}", "value": i} for i in range(11)]}
    assert clinic_main._b_is_low_risk({
        "findings": [{**ok_doc["findings"][0], "suggested_fix": big_patch}],
    })[0] is False


def test_secondary_diagnosis_approves_clean_branch(
        monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        repo = base / "repo"
        repo.mkdir()
        (repo / "config.json").write_text('{"v": 1}', encoding="utf-8")
        for cmd in (["git", "init", "-b", "main"],
                    ["git", "config", "user.email", "clinic@test.local"],
                    ["git", "config", "user.name", "Clinic Test"],
                    ["git", "add", "-A"], ["git", "commit", "-m", "init"],
                    ["git", "checkout", "-b", "fix/DS-20261022-900"]):
            subprocess.run(cmd, cwd=repo, check=True, capture_output=True, text=True)
        (repo / "config.json").write_text('{"v": 2}', encoding="utf-8")
        subprocess.run(["git", "commit", "-am", "fix"], cwd=repo, check=True,
                       capture_output=True, text=True)

        class FakeEngine:
            def diagnose(self, agent_info, code_content=None):
                return {"prescriptions": ["A_pass"], "requires_human_review": False}

        monkeypatch.setattr(clinic_main, "PathologyEngine", FakeEngine)
        treatment = {"diagnosis_id": "DS-20261022-900",
                     "details": {"branch": "fix/DS-20261022-900"}}

        assert clinic_main._secondary_diagnosis(treatment, repo) is True

        class RejectEngine(FakeEngine):
            def diagnose(self, agent_info, code_content=None):
                return {"prescriptions": ["B_auto_fix"], "requires_human_review": True}

        monkeypatch.setattr(clinic_main, "PathologyEngine", RejectEngine)
        assert clinic_main._secondary_diagnosis(treatment, repo) is False
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_b_with_security_finding_is_policy_skipped() -> None:
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(), "overall_verdict": "suspected",
        "prescription_hint": "auto_fixable",
        "findings": [{
            "finding_id": "F-1", "severity": "warning", "category": "security",
            "target_file": "config.json", "confidence": 0.9,
            "suggested_fix": {"format": "json_patch_rfc6902",
                              "patch": [{"op": "replace", "path": "/v", "value": 2}]},
        }],
    }

    log = clinic_main._execute_treatment(
        doc, dry_run=False, repo_path=Path(r"D:\AKO"),
        allowed_prescriptions={"B_auto_fix"}, hub_status_func=fake_hub)

    assert log["execution_status"] == "skipped_policy"
    assert log["prescription_type"] == "D_human"
    assert "security" in log["details"]["reason"]
    assert not calls


def test_invalid_diagnosis_fails_closed() -> None:
    calls, fake_hub = _hub_recorder()
    log = clinic_main._execute_treatment(
        {"diagnosis_id": "DS-BROKEN"}, dry_run=False, hub_status_func=fake_hub,
    )
    assert log["execution_status"] == "failed"
    assert log["prescription_type"] == "D_human"
    assert "error" in log["details"]
    assert "self_destruct" in log["details"]
    assert not calls


def test_recursion_depth_guard() -> None:
    calls, fake_hub = _hub_recorder()
    log = clinic_main._execute_treatment(
        {**_clean_doc(), "recursion_depth": 3},
        dry_run=False, hub_status_func=fake_hub,
    )
    assert log["execution_status"] == "failed"
    assert log["prescription_type"] == "D_human"
    assert "recursion_depth=3" in log["details"]["error"]
    assert not calls


def test_invalid_diagnosis_id_fails_closed() -> None:
    calls, fake_hub = _hub_recorder()
    log = clinic_main._execute_treatment(
        {**_clean_doc(), "diagnosis_id": "../evil"},
        dry_run=False, hub_status_func=fake_hub,
    )
    assert log["execution_status"] == "failed"
    assert "diagnosis_id" in log["details"]["error"]
    assert not calls


def test_b_auto_fix_rejects_repo_outside_ako() -> None:
    calls, fake_hub = _hub_recorder()
    doc = {
        **_clean_doc(r"D:\outside"), "overall_verdict": "suspected",
        "prescription_hint": "auto_fixable",
        "findings": [{
            "finding_id": "F-1", "severity": "warning", "category": "structure",
            "target_file": "config.json", "confidence": 0.9,
            "suggested_fix": {"format": "json_patch_rfc6902",
                              "patch": [{"op": "replace", "path": "/v", "value": 2}]},
        }],
    }
    log = clinic_main._execute_treatment(
        doc, dry_run=False, repo_path=Path(r"D:\outside"),
        allowed_prescriptions={"B_auto_fix"},
        hub_status_func=fake_hub,
    )
    assert log["prescription_type"] == "D_human"
    assert log["execution_status"] == "failed"
    assert "D:\\AKO" in log["details"]["error"]
    assert not calls


def test_b_auto_fix_requires_git_repo() -> None:
    base = _base()
    try:
        not_git = base / "not_git"
        not_git.mkdir()
        doc = {
            **_clean_doc(str(not_git)), "overall_verdict": "suspected",
            "prescription_hint": "auto_fixable",
            "findings": [{
                "finding_id": "F-1", "severity": "warning", "category": "structure",
                "target_file": "config.json", "confidence": 0.9,
                "suggested_fix": {"format": "json_patch_rfc6902",
                                  "patch": [{"op": "replace", "path": "/v", "value": 2}]},
            }],
        }
        log = clinic_main._execute_treatment(
            doc, dry_run=False, repo_path=not_git,
            allowed_prescriptions={"B_auto_fix"},
            hub_status_func=_hub_recorder()[1],
        )
        assert log["prescription_type"] == "D_human"
        assert log["execution_status"] == "failed"
        assert "Git 仓库" in log["details"]["error"]
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_b_auto_fix_rolls_back_when_secondary_rejects() -> None:
    base = _base()
    try:
        repo = base / "repo"
        repo.mkdir()
        (repo / "config.json").write_text('{"version": "1.0"}', encoding="utf-8")
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True,
                       capture_output=True, text=True)
        subprocess.run(["git", "config", "user.email", "clinic@test.local"],
                       cwd=repo, check=True, capture_output=True, text=True)
        subprocess.run(["git", "config", "user.name", "Clinic Test"],
                       cwd=repo, check=True, capture_output=True, text=True)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True,
                       capture_output=True, text=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True,
                       capture_output=True, text=True)

        doc = {
            **_clean_doc(str(repo)), "overall_verdict": "suspected",
            "prescription_hint": "auto_fixable",
            "findings": [{
                "finding_id": "F-1", "severity": "warning",
                "category": "structure", "description": "bump version",
                "confidence": 0.9, "target_file": "config.json",
                "suggested_fix": {
                    "format": "json_patch_rfc6902",
                    "patch": [{"op": "replace", "path": "/version", "value": "2.0"}],
                },
            }],
        }
        secondary_calls: List[bool] = []

        def reject(treatment: Dict[str, Any], repo_path: Path) -> bool:
            secondary_calls.append(True)
            return False

        log = clinic_main._execute_treatment(
            doc, dry_run=False, repo_path=repo,
            allowed_prescriptions={"B_auto_fix"},
            hub_status_func=_hub_recorder()[1],
            secondary_diagnosis=reject,
        )

        assert log["prescription_type"] == "B_auto_fix"
        assert log["execution_status"] == "rolled_back"
        assert log["details"]["branch_cleanup"] == "deleted"
        assert secondary_calls == [True]
        assert json.loads((repo / "config.json").read_text(encoding="utf-8"))["version"] == "1.0"
        branches = subprocess.run(
            ["git", "branch", "--list", "fix/DS-20261019-101"],
            cwd=repo, check=True, capture_output=True, text=True,
        ).stdout
        assert branches.strip() == ""
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_b_auto_fix_merges_when_secondary_approves() -> None:
    base = _base()
    try:
        repo = base / "repo"
        repo.mkdir()
        (repo / "config.json").write_text('{"version": "1.0"}', encoding="utf-8")
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True,
                       capture_output=True, text=True)
        subprocess.run(["git", "config", "user.email", "clinic@test.local"],
                       cwd=repo, check=True, capture_output=True, text=True)
        subprocess.run(["git", "config", "user.name", "Clinic Test"],
                       cwd=repo, check=True, capture_output=True, text=True)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True,
                       capture_output=True, text=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True,
                       capture_output=True, text=True)

        doc = {
            **_clean_doc(str(repo)), "overall_verdict": "suspected",
            "prescription_hint": "auto_fixable",
            "findings": [{
                "finding_id": "F-1", "severity": "warning",
                "category": "structure", "description": "bump version",
                "confidence": 0.9, "target_file": "config.json",
                "suggested_fix": {
                    "format": "json_patch_rfc6902",
                    "patch": [{"op": "replace", "path": "/version", "value": "2.0"}],
                },
            }],
        }

        log = clinic_main._execute_treatment(
            doc, dry_run=False, repo_path=repo,
            allowed_prescriptions={"B_auto_fix"},
            hub_status_func=_hub_recorder()[1],
            secondary_diagnosis=lambda treatment, repo_path: True,
        )

        assert log["prescription_type"] == "B_auto_fix"
        assert log["execution_status"] == "executed"
        assert log["details"]["merge_commit"]
        assert json.loads((repo / "config.json").read_text(encoding="utf-8"))["version"] == "2.0"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_build_treatment_doc_preserves_module_fields() -> None:
    log = {
        "treatment_id": "TL-DS-1",
        "diagnosis_id": "DS-1",
        "prescription_type": "C_block",
        "execution_status": "executed",
        "patient": "AKO_sandbox_agent",
        "timestamp": "2026-10-19T11:00:00+08:00",
        "details": {"action": "health_status=blocked"},
    }
    doc = clinic_main._build_treatment_doc(log)
    assert doc["prescription_type"] == "C_block"
    assert doc["execution_status"] == "executed"
    assert doc["patient"] == "AKO_sandbox_agent"
    assert doc["details"]["action"] == "health_status=blocked"


def test_build_diagnosis_doc_preserves_structured_fix() -> None:
    fix = {
        "format": "json_patch_rfc6902",
        "patch": [{"op": "replace", "path": "/version", "value": "2.0"}],
    }
    internal = {
        "diagnosis_id": "DS-20261019-202",
        "diagnosis_time": "2026-10-19T11:00:00+08:00",
        "agent_name": "AKO_sandbox_agent",
        "agent_path": r"D:\AKO\AKO_sandbox_agent",
        "arbiter": {"prescription": "B_auto_fix"},
        "auditors": {},
        "findings": [{
            "finding_id": "F-1", "severity": "warning",
            "category": "structure", "description": "bump version",
            "confidence": 0.9, "target_file": "config.json",
            "suggested_fix": fix,
        }],
        "suggested_fix": fix,
    }
    doc = clinic_main._build_diagnosis_doc(internal)
    assert doc["overall_verdict"] == "suspected"
    assert doc["prescription_hint"] == "auto_fixable"
    assert doc["agent_path"] == internal["agent_path"]
    assert doc["suggested_fix"] == fix
    assert doc["findings"][0]["suggested_fix"] == fix


def test_build_diagnosis_doc_fallback_collects_all_auditors() -> None:
    internal = {
        "diagnosis_id": "DS-20261019-203",
        "diagnosis_time": "2026-10-19T11:00:00+08:00",
        "agent_name": "AKO_sandbox_agent",
        "arbiter": {"prescription": "D_human"},
        "auditors": {
            "structure": {"result": "error", "notes": "missing structure key"},
            "logic": {"result": "error", "notes": "missing logic key"},
            "security": {"result": "error", "notes": "missing security key"},
        },
        "findings": [],
    }
    doc = clinic_main._build_diagnosis_doc(internal)
    assert doc["overall_verdict"] == "conflicted"
    assert len(doc["findings"]) == 3


def test_build_diagnosis_doc_sanitizes_invalid_target() -> None:
    internal = {
        "diagnosis_id": "DS-20261019-204",
        "diagnosis_time": "2026-10-19T12:00:00+08:00",
        "agent_name": "AKO_sandbox_agent",
        "arbiter": {"prescription": "B_auto_fix"},
        "auditors": {},
        "findings": [{
            "finding_id": "F-X", "severity": "warning",
            "category": "functional_consistency",
            "description": "placeholder", "confidence": 0.9,
            "target_file": "request.code_content",
            "suggested_fix": {"format": "json_patch_rfc6902", "patch": []},
        }],
        "suggested_fix": {"format": "json_patch_rfc6902", "patch": []},
    }
    doc = clinic_main._build_diagnosis_doc(internal)
    finding = doc["findings"][0]
    assert finding["category"] == "logic"
    assert "target_file" not in finding
    assert "suggested_fix" not in finding
    assert "suggested_fix" not in doc
