# -*- coding: utf-8 -*-
"""Clinic 诊断输入解析测试（P1）：代码定位与 API Key 加载。"""
import json
import shutil
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as clinic_main  # noqa: E402
from pathology.engine.diagnosis_engine import PathologyEngine


def _base() -> Path:
    base = Path(r"D:\AKO\ako_test_tmp") / f"clinic_p1_{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    return base


def test_resolve_explicit_agent_path() -> None:
    base = _base()
    try:
        agent_dir = base / "sandbox_agent"
        agent_dir.mkdir()
        (agent_dir / "main.py").write_text("print('sandbox')\n", encoding="utf-8")
        engine = PathologyEngine(agents_root=base)

        code, source = engine._resolve_agent_code({
            "agent_name": "sandbox_agent",
            "agent_path": str(agent_dir),
        })

        assert "print('sandbox')" in code
        assert source.endswith("main.py")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_resolve_strips_agent_suffix() -> None:
    base = _base()
    try:
        agent_dir = base / "AKO_identity_service"
        agent_dir.mkdir()
        (agent_dir / "app.py").write_text("APP = True\n", encoding="utf-8")
        engine = PathologyEngine(agents_root=base)

        code, source = engine._resolve_agent_code({
            "agent_name": "AKO_identity_service_agent",
        })

        assert "APP = True" in code
        assert source.endswith("app.py")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_unresolved_code_returns_d_human(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        engine = PathologyEngine(agents_root=base)
        called: list[bool] = []

        def fail_if_called(auditor_key: str, code_content: str, agent_info: dict) -> dict:
            called.append(True)
            raise AssertionError("代码不可读时不应调用 LLM")

        monkeypatch.setattr(engine, "_call_llm", fail_if_called)
        result = engine.diagnose({"agent_name": "missing_agent"})

        assert result["prescriptions"] == ["D_human"]
        assert result["requires_human_review"] is True
        assert not called
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_explicit_code_content_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        engine = PathologyEngine(agents_root=base)
        seen: list[str] = []

        def fake_call(auditor_key: str, code_content: str, agent_info: dict) -> dict:
            seen.append(code_content)
            return {"result": "success", "content": "A_pass", "notes": "ok"}

        monkeypatch.setattr(engine, "_call_llm", fake_call)
        result = engine.diagnose({"agent_name": "missing_agent"}, code_content="print('provided')")

        assert result["prescriptions"] == ["A_pass"]
        assert seen == ["print('provided')"] * 3
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_env_overrides_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        env_file = base / ".env"
        env_file.write_text("DEEPSEEK_API_KEY=file_value\n", encoding="utf-8")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "env_value")
        monkeypatch.setenv("MINIMAX_API_KEY", "minimax_env")

        engine = PathologyEngine(env_path=env_file, agents_root=base)
        keys = engine._load_api_keys()

        assert keys["DEEPSEEK_API_KEY"] == "env_value"
        assert keys["MINIMAX_API_KEY"] == "minimax_env"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_extract_structured_payload_from_fenced_json() -> None:
    text = '```json\n{"verdict":"confirmed","findings":[{"finding_id":"F-1"}]}\n```'
    payload = PathologyEngine._extract_structured_payload(text)
    assert payload["verdict"] == "confirmed"
    assert payload["findings"][0]["finding_id"] == "F-1"


def test_diagnose_merges_structured_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        engine = PathologyEngine(agents_root=base)
        finding = {
            "finding_id": "F-1", "severity": "warning",
            "category": "structure", "description": "bump version",
            "confidence": 0.9, "target_file": "config.json",
        }
        fix = {
            "format": "json_patch_rfc6902",
            "patch": [{"op": "replace", "path": "/version", "value": "2.0"}],
        }

        def fake_call(auditor_key: str, code_content: str, agent_info: dict) -> dict:
            return {
                "result": "success", "content": "B_auto_fix",
                "structured": {"findings": [finding], "suggested_fix": fix},
                "notes": "ok",
            }

        monkeypatch.setattr(engine, "_call_llm", fake_call)
        result = engine.diagnose({"agent_name": "sandbox"}, code_content="print('x')")

        assert result["findings"] == [finding]
        assert result["suggested_fix"] == fix
        assert result["prescriptions"] == ["B_auto_fix"]
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_single_success_auditor_is_human_review() -> None:
    engine = PathologyEngine()
    result = engine._arbitrate({
        "structure": {"result": "success", "content": "A_pass"},
        "logic": {"result": "error", "notes": "400"},
        "security": {"result": "error", "notes": "404"},
    })
    assert result["prescriptions"] == ["D_human"]
    assert result["requires_human_review"] is True


def test_quick_diagnose_failure_is_human_review(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = PathologyEngine()
    monkeypatch.setattr(
        engine, "_call_llm",
        lambda auditor_key, code_content, agent_info: {"result": "error", "notes": "fail"},
    )
    result = engine._quick_diagnose({"agent_name": "sandbox"}, "code")
    assert result["prescriptions"] == ["D_human"]
    assert result["requires_human_review"] is True


def test_process_request_passes_path_and_code() -> None:
    base = _base()
    try:
        agent_dir = base / "sandbox_agent"
        agent_dir.mkdir()
        (agent_dir / "main.py").write_text("print('from_dir')\n", encoding="utf-8")
        req_file = base / "REQ-20261019-001.json"
        req_file.write_text(json.dumps({
            "request_id": "REQ-20261019-001",
            "target": {
                "agent_name": "sandbox_agent",
                "agent_path": str(agent_dir),
                "domain": "sandbox",
                "capabilities": ["test"],
            },
            "code_content": "print('from_req')",
        }), encoding="utf-8")

        calls: list[tuple[dict, str | None]] = []

        class FakeEngine:
            def diagnose(self, agent_info: dict, code_content: str | None = None) -> dict:
                calls.append((agent_info, code_content))
                return {
                    "auditors": {},
                    "arbiter": {"prescription": "A_pass"},
                    "prescriptions": ["A_pass"],
                    "requires_human_review": False,
                    "total_cost_cny": 0.0,
                }

        result = clinic_main._process_request(req_file, FakeEngine())

        assert result is not None
        assert calls[0][0]["agent_path"] == str(agent_dir)
        assert calls[0][0]["domain"] == "sandbox"
        assert calls[0][0]["capabilities"] == ["test"]
        assert calls[0][1] == "print('from_req')"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_clinic_cycle_processes_sandbox_request(
        monkeypatch: pytest.MonkeyPatch) -> None:
    base = _base()
    try:
        inbox = base / "interface" / "inbox"
        diagnosis = base / "interface" / "diagnosis_queue"
        treatment = base / "interface" / "treatment_log"
        agent_dir = base / "sandbox_agent"
        for path in (inbox, diagnosis, treatment, agent_dir):
            path.mkdir(parents=True, exist_ok=True)
        (agent_dir / "main.py").write_text("print('sandbox')\n", encoding="utf-8")

        req_name = "REQ-20261019-777.json"
        (inbox / req_name).write_text(json.dumps({
            "request_id": "REQ-20261019-777",
            "target": {
                "agent_name": "sandbox_agent",
                "agent_path": str(agent_dir),
                "domain": "sandbox",
                "capabilities": ["test"],
            },
        }), encoding="utf-8")

        captured: list[dict] = []

        class FakeEngine:
            daily_cost = 0.0

            def diagnose(self, agent_info: dict, code_content: str | None = None) -> dict:
                captured.append(agent_info)
                return {
                    "auditors": {
                        key: {"result": "success", "content": "ok", "notes": "ok"}
                        for key in ("structure", "logic", "security")
                    },
                    "arbiter": {"prescription": "A_pass"},
                    "prescriptions": ["A_pass"],
                    "requires_human_review": False,
                    "total_cost_cny": 0.0,
                }

        monkeypatch.setattr(clinic_main, "INBOX_DIR", inbox)
        monkeypatch.setattr(clinic_main, "DIAGNOSIS_QUEUE_DIR", diagnosis)
        monkeypatch.setattr(clinic_main, "TREATMENT_LOG_DIR", treatment)
        monkeypatch.setattr(clinic_main, "PathologyEngine", FakeEngine)

        summary = clinic_main.run_clinic_cycle()

        assert summary["requests_processed"] == 1
        assert summary["diagnoses_generated"] == 1
        assert summary["treatments_executed"] == 1
        assert summary["diagnosis_error_count"] == 0
        assert summary["treatment_failure_count"] == 0
        assert summary["inbox_backlog"] == 0
        assert summary["diagnosis_queue_depth"] == 1
        assert len(list(diagnosis.glob("DS-*.json"))) == 1
        assert len(list(treatment.glob("TL-*.json"))) == 1
        assert (inbox / "processed" / req_name).exists()
        assert captured[0]["agent_path"] == str(agent_dir)
        assert captured[0]["capabilities"] == ["test"]
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_selftest_excluded_from_queue_depth(monkeypatch) -> None:
    """2026-12-01: 自测单打 is_selftest 标记，不计入正式队列深度。"""
    import json as _json
    import main as _main
    base = Path(__file__).resolve().parent.parent / "interface" / "diagnosis_queue"
    sandbox = Path(r"D:/AKO/ako_test_tmp") / f"selftest_depth_{uuid.uuid4().hex[:8]}"
    sandbox.mkdir(parents=True, exist_ok=True)
    try:
        (sandbox / "DS-20261201-901.json").write_text(
            _json.dumps({"diagnosis_id": "DS-20261201-901"}), encoding="utf-8")
        (sandbox / "DS-20261201-902.json").write_text(
            _json.dumps({"diagnosis_id": "DS-20261201-902", "is_selftest": True}),
            encoding="utf-8")
        (sandbox / "DS-20261201-903.json").write_text("{broken", encoding="utf-8")
        monkeypatch.setattr(_main, "DIAGNOSIS_QUEUE_DIR", sandbox)
        assert _main._count_real_diagnosis_docs() == 2  # 真单 + 损坏单；排除自测单

        doc = _main._build_diagnosis_doc({
            "diagnosis_id": "DS-20261201-904",
            "request_origin": {"trigger_source": "AKO_selftest"},
        })
        assert doc.get("is_selftest") is True
        doc2 = _main._build_diagnosis_doc({
            "diagnosis_id": "DS-20261201-905",
            "request_origin": {"trigger_source": "AKO_cluster_guardian_agent"},
        })
        assert "is_selftest" not in doc2
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)
