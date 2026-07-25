"""
AKO_clinic_agent 治疗科单元测试
覆盖：apply_json_patch / 处方执行 / Git 执行器 / 告警通道
"""
import json
import tempfile
from pathlib import Path
from datetime import datetime
from unittest.mock import patch, MagicMock

import pytest

# Import 治疗科模块
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from therapy.prescriptions.B_auto_fix import (
    apply_json_patch,
    _parse_pointer,
    _navigate,
    _patch_add,
    _patch_remove,
    _patch_replace,
    execute as b_execute,
)
from therapy.prescriptions.A_pass import execute as a_execute
from therapy.prescriptions.C_block import execute as c_execute
from therapy.prescriptions.D_human import execute as d_execute
from therapy.executor.alert_channel import send_alert, self_destruct_alert


# ============================================================
# RFC 6902 JSON Patch 基础操作
# ============================================================

class TestParsePointer:
    def test_root(self):
        assert _parse_pointer("") == []

    def test_simple_path(self):
        assert _parse_pointer("/a/b/c") == ["a", "b", "c"]

    def test_escape_tilde_slash(self):
        assert _parse_pointer("/a~0b/c~1d") == ["a~b", "c/d"]

    def test_invalid_no_slash(self):
        with pytest.raises(ValueError, match="'/' "):
            _parse_pointer("no_slash")


class TestJsonPatchAdd:
    def test_add_to_dict(self):
        d = {"a": 1}
        result = _patch_add(d, "/b", 2)
        assert result == {"a": 1, "b": 2}

    def test_add_nested(self):
        d = {"a": {"b": 1}}
        result = _patch_add(d, "/a/c", 2)
        assert result == {"a": {"b": 1, "c": 2}}

    def test_add_to_list(self):
        d = {"a": [1, 2]}
        result = _patch_add(d, "/a/0", 99)
        assert result == {"a": [99, 1, 2]}

    def test_add_to_list_append(self):
        d = {"a": [1]}
        result = _patch_add(d, "/a/-", 2)
        assert result == {"a": [1, 2]}

    def test_add_root_replace(self):
        d = {"old": "x"}
        result = _patch_add(d, "", {"new": "root"})
        assert result == {"new": "root"}


class TestJsonPatchRemove:
    def test_remove_dict_key(self):
        d = {"a": 1, "b": 2}
        result = _patch_remove(d, "/a")
        assert result == {"b": 2}

    def test_remove_list_item(self):
        d = {"a": [1, 2, 3]}
        result = _patch_remove(d, "/a/1")
        assert result == {"a": [1, 3]}

    def test_remove_nonexistent_key(self):
        d = {"a": 1}
        with pytest.raises(KeyError):
            _patch_remove(d, "/b")


class TestJsonPatchReplace:
    def test_replace(self):
        d = {"a": 1}
        result = _patch_replace(d, "/a", 42)
        assert result == {"a": 42}

    def test_replace_nested(self):
        d = {"a": {"b": "old"}}
        result = _patch_replace(d, "/a/b", "new")
        assert result == {"a": {"b": "new"}}


class TestApplyJsonPatch:
    def test_full_flow(self):
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            json.dump({"functions": {"calc": {"v": 0}}}, f)
            tmp_path = Path(f.name)

        try:
            patch = [
                {"op": "replace", "path": "/functions/calc/v", "value": 100}
            ]
            result = apply_json_patch(tmp_path, patch)
            assert result is True

            with open(tmp_path, "r") as f2:
                saved = json.load(f2)
            assert saved["functions"]["calc"]["v"] == 100
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_rejects_non_json(self):
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False
        ) as f:
            f.write("not json")
            tmp_path = Path(f.name)

        try:
            with pytest.raises(ValueError, match="仅支持 .json"):
                apply_json_patch(tmp_path, [{"op": "add", "path": "/x", "value": 1}])
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_unsupported_op(self):
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            json.dump({"x": 1}, f)
            tmp_path = Path(f.name)

        try:
            with pytest.raises(ValueError, match="不支持"):
                apply_json_patch(tmp_path, [{"op": "move", "path": "/x", "from": "/y"}])
        finally:
            tmp_path.unlink(missing_ok=True)


# ============================================================
# 处方 A — 放行
# ============================================================

class TestPrescriptionAPass:
    def test_pass_clean(self):
        diag = {
            "diagnosis_id": "DS-001",
            "patient": "test_agent",
            "overall_verdict": "clean",
        }
        result = a_execute(diag)
        assert result["prescription_type"] == "A_pass"
        assert result["execution_status"] == "executed"
        assert result["details"]["action"] == "health_status=healthy"

    def test_rejects_non_clean(self):
        diag = {
            "diagnosis_id": "DS-002",
            "patient": "test_agent",
            "overall_verdict": "confirmed",
        }
        with pytest.raises(ValueError, match="A_pass 不匹配"):
            a_execute(diag)


# ============================================================
# 处方 C — 阻断告警
# ============================================================

class TestPrescriptionCBlock:
    def test_block_security_breach(self):
        diag = {
            "diagnosis_id": "DS-003",
            "patient": "test_agent",
            "overall_verdict": "confirmed",
            "prescription_hint": "security_breach",
            "findings": [
                {
                    "finding_id": "F-1",
                    "severity": "critical",
                    "category": "security",
                    "description": "API key hardcoded",
                    "confidence": 0.95,
                }
            ],
        }
        result = c_execute(diag)
        assert result["prescription_type"] == "C_block"
        assert result["execution_status"] == "executed"
        assert result["details"]["escalation"] == "critical"
        assert result["details"]["security_findings_count"] == 1

    def test_rejects_non_block_trigger(self):
        diag = {
            "diagnosis_id": "DS-004",
            "patient": "test_agent",
            "overall_verdict": "clean",
            "prescription_hint": None,
        }
        with pytest.raises(ValueError, match="C_block 不匹配"):
            c_execute(diag)


# ============================================================
# 处方 D — 人工队列
# ============================================================

class TestPrescriptionDHuman:
    def test_conflicted(self):
        diag = {
            "diagnosis_id": "DS-005",
            "patient": "test_agent",
            "overall_verdict": "conflicted",
            "prescription_hint": None,
        }
        result = d_execute(diag)
        assert result["prescription_type"] == "D_human"
        assert result["details"]["trigger_reason"] == "conflicted"
        assert result["details"]["human_review_required"] is True

    def test_human_required(self):
        diag = {
            "diagnosis_id": "DS-006",
            "patient": "test_agent",
            "overall_verdict": "suspected",
            "prescription_hint": "human_required",
        }
        result = d_execute(diag)
        assert result["prescription_type"] == "D_human"
        assert result["details"]["trigger_reason"] == "human_required"

    def test_rejects_no_trigger(self):
        diag = {
            "diagnosis_id": "DS-007",
            "patient": "test_agent",
            "overall_verdict": "clean",
            "prescription_hint": None,
        }
        with pytest.raises(ValueError, match="D_human 不匹配"):
            d_execute(diag)


# ============================================================
# 处方 B — 自动修复（多文件 patching）
# ============================================================

class TestPrescriptionBAutoFixPatchMapping:
    """v1.1: 每个 finding 可独立携带 suggested_fix + target_file"""

    def test_top_level_suggested_fix(self, tmp_path):
        """回退兼容：顶层 suggested_fix 应用到有 target_file 的 finding"""
        target_file = tmp_path / "config.json"
        target_file.write_text(json.dumps({"version": "1.0"}))

        diag = {
            "diagnosis_id": "DS-100",
            "patient": "test_agent",
            "overall_verdict": "confirmed",
            "prescription_hint": "auto_fixable",
            "suggested_fix": {
                "format": "json_patch_rfc6902",
                "patch": [
                    {"op": "replace", "path": "/version", "value": "1.1"}
                ],
            },
            "findings": [
                {
                    "finding_id": "F-1",
                    "severity": "warning",
                    "category": "structure",
                    "description": "outdated version",
                    "confidence": 0.8,
                    "target_file": "config.json",
                }
            ],
        }

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = b_execute(diag, tmp_path, retry_count=0)

        assert result["prescription_type"] == "B_auto_fix"
        assert result["execution_status"] == "pending_secondary"
        # verify file was patched
        saved = json.loads(target_file.read_text())
        assert saved["version"] == "1.1"

    def test_per_finding_suggested_fix(self, tmp_path):
        """每个 finding 独立 suggested_fix + target_file"""
        target_a = tmp_path / "a.json"
        target_a.write_text(json.dumps({"x": 0}))
        target_b = tmp_path / "b.json"
        target_b.write_text(json.dumps({"y": 0}))

        diag = {
            "diagnosis_id": "DS-101",
            "patient": "test_agent",
            "overall_verdict": "suspected",
            "prescription_hint": "auto_fixable",
            "suggested_fix": {
                "format": "json_patch_rfc6902",
                "patch": [],
            },
            "findings": [
                {
                    "finding_id": "F-1",
                    "severity": "info",
                    "category": "structure",
                    "description": "fix x",
                    "confidence": 0.9,
                    "target_file": "a.json",
                    "suggested_fix": {
                        "format": "json_patch_rfc6902",
                        "patch": [
                            {"op": "replace", "path": "/x", "value": 42}
                        ],
                    },
                },
                {
                    "finding_id": "F-2",
                    "severity": "info",
                    "category": "logic",
                    "description": "fix y",
                    "confidence": 0.9,
                    "target_file": "b.json",
                    "suggested_fix": {
                        "format": "json_patch_rfc6902",
                        "patch": [
                            {"op": "replace", "path": "/y", "value": 99}
                        ],
                    },
                },
            ],
        }

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = b_execute(diag, tmp_path, retry_count=0)

        assert result["prescription_type"] == "B_auto_fix"
        assert json.loads(target_a.read_text())["x"] == 42
        assert json.loads(target_b.read_text())["y"] == 99

    def test_missing_suggested_fix_falls_back_to_top_level(self, tmp_path):
        """部分 finding 无独立 suggested_fix 时回退到顶层"""
        target = tmp_path / "cfg.json"
        target.write_text(json.dumps({"k": 0}))

        diag = {
            "diagnosis_id": "DS-102",
            "patient": "test_agent",
            "overall_verdict": "confirmed",
            "prescription_hint": "auto_fixable",
            "suggested_fix": {
                "format": "json_patch_rfc6902",
                "patch": [
                    {"op": "replace", "path": "/k", "value": 1}
                ],
            },
            "findings": [
                {
                    "finding_id": "F-1",
                    "severity": "warning",
                    "category": "structure",
                    "description": "generic fix",
                    "confidence": 0.7,
                    "target_file": "cfg.json",
                    # no suggested_fix — fallback to top-level
                },
            ],
        }

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = b_execute(diag, tmp_path, retry_count=0)

        assert result["prescription_type"] == "B_auto_fix"
        assert json.loads(target.read_text())["k"] == 1

    def test_degrade_when_all_targets_missing(self, tmp_path):
        """所有 target_file 都不存在时应降级"""
        diag = {
            "diagnosis_id": "DS-103",
            "patient": "test_agent",
            "overall_verdict": "confirmed",
            "prescription_hint": "auto_fixable",
            "suggested_fix": {
                "format": "json_patch_rfc6902",
                "patch": [],
            },
            "findings": [
                {
                    "finding_id": "F-1",
                    "severity": "error",
                    "category": "structure",
                    "description": "ghost file",
                    "confidence": 0.9,
                    "target_file": "ghost.json",
                    "suggested_fix": {
                        "format": "json_patch_rfc6902",
                        "patch": [],
                    },
                },
            ],
        }

        # git 操作 mock — 不应走到 commit 阶段
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = b_execute(diag, tmp_path, retry_count=0)

        assert result["prescription_type"] == "D_human"
        assert result["details"]["original_prescription"] == "B_auto_fix"
        assert "目标文件" in result["details"]["degrade_reason"]


# ============================================================
# 告警通道
# ============================================================

class TestAlertChannel:
    def test_send_alert(self):
        result = send_alert(
            level="critical",
            title="Test Alert",
            message="Something broke",
            agent_name="test_agent",
            diagnosis_id="DS-001",
            escalation="critical",
        )
        assert result["level"] == "critical"
        assert result["title"] == "Test Alert"
        assert result["agent"] == "test_agent"
        assert result["delivered"] is True

    def test_self_destruct(self):
        result = self_destruct_alert("格式校验失败")
        assert result["level"] == "critical"
        assert "内部格式异常" in result["title"]
        assert result["agent"] == "AKO_clinic_agent"