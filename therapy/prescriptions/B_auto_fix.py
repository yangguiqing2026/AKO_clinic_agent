"""
处方 B：自动修复
触发条件：overall_verdict in [confirmed, suspected] + prescription_hint == auto_fixable
执行动作：按 suggested_fix 生成 RFC6902 补丁 → Git 分支 → 应用 → 二次诊断
v1.1: max_retry=3 失败后降级 D_human，自动清理 Git 分支
"""
import json
import subprocess
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

MAX_RETRY = 3


def apply_json_patch(file_path: Path, patch: list[dict]) -> bool:
    """
    机械应用 RFC 6902 JSON Patch，不做任何逻辑判断。

    限制：
    - 仅支持 .json 目标文件（RFC 6902 操作的对象是 JSON 文档）。
    - 支持 add / remove / replace，支持数组下标与 '-' 追加语义。
    """
    if file_path.suffix != ".json":
        raise ValueError(f"JSON Patch 仅支持 .json 文件: {file_path}")

    with open(file_path, "r", encoding="utf-8") as f:
        content = json.load(f)

    for operation in patch:
        op = operation["op"]
        path = operation["path"]
        value = operation.get("value")

        if op == "add":
            content = _patch_add(content, path, value)
        elif op == "remove":
            content = _patch_remove(content, path)
        elif op == "replace":
            content = _patch_replace(content, path, value)
        else:
            raise ValueError(f"不支持的 patch 操作: {op}")

    with open(file_path, "w", encoding="utf-8") as f:
        json.dump(content, f, indent=2, ensure_ascii=False)

    return True


def _parse_pointer(path: str) -> list[str]:
    """解析 JSON Pointer（RFC 6901），支持 ~0 / ~1 转义。"""
    if path == "":
        return []
    if not path.startswith("/"):
        raise ValueError(f"JSON Pointer 必须以 '/' 开头: {path}")
    parts = []
    for part in path[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        parts.append(part)
    return parts


def _navigate(current, part: str):
    """根据 JSON Pointer 段进入下一层。"""
    if isinstance(current, dict):
        if part not in current:
            raise KeyError(f"Path key not found: {part}")
        return current[part]
    elif isinstance(current, list):
        try:
            idx = int(part)
        except ValueError:
            raise ValueError(f"Invalid array index: {part}")
        if idx < 0 or idx >= len(current):
            raise IndexError(f"Array index out of range: {idx}")
        return current[idx]
    else:
        raise TypeError(f"Cannot navigate into {type(current)}")


def _patch_add(target, path: str, value):
    """RFC 6902 add 操作。"""
    parts = _parse_pointer(path)
    if not parts:
        return value

    current = target
    for part in parts[:-1]:
        current = _navigate(current, part)

    last = parts[-1]
    if isinstance(current, dict):
        current[last] = value
    elif isinstance(current, list):
        if last == "-":
            current.append(value)
        else:
            try:
                idx = int(last)
            except ValueError:
                raise ValueError(f"Invalid array index: {last}")
            if idx < 0 or idx > len(current):
                raise IndexError(f"Array index out of range: {idx}")
            current.insert(idx, value)
    else:
        raise TypeError(f"Cannot add to {type(current)}")
    return target


def _patch_remove(target, path: str):
    """RFC 6902 remove 操作。"""
    parts = _parse_pointer(path)
    if not parts:
        return None

    current = target
    for part in parts[:-1]:
        current = _navigate(current, part)

    last = parts[-1]
    if isinstance(current, dict):
        if last not in current:
            raise KeyError(f"Key not found: {last}")
        del current[last]
    elif isinstance(current, list):
        try:
            idx = int(last)
        except ValueError:
            raise ValueError(f"Invalid array index: {last}")
        if idx < 0 or idx >= len(current):
            raise IndexError(f"Array index out of range: {idx}")
        del current[idx]
    else:
        raise TypeError(f"Cannot remove from {type(current)}")
    return target


def _patch_replace(target, path: str, value):
    """RFC 6902 replace 操作。"""
    parts = _parse_pointer(path)
    if not parts:
        return value

    current = target
    for part in parts[:-1]:
        current = _navigate(current, part)

    last = parts[-1]
    if isinstance(current, dict):
        if last not in current:
            raise KeyError(f"Key not found: {last}")
        current[last] = value
    elif isinstance(current, list):
        try:
            idx = int(last)
        except ValueError:
            raise ValueError(f"Invalid array index: {last}")
        if idx < 0 or idx >= len(current):
            raise IndexError(f"Array index out of range: {idx}")
        current[idx] = value
    else:
        raise TypeError(f"Cannot replace in {type(current)}")
    return target


def _prepare_fix_branch(repo_path: Path, branch_name: str) -> None:
    """
    切回 main，若 fix 分支已存在（如前一次重试残留）则删除，然后重建干净分支。
    """
    subprocess.run(
        ["git", "checkout", "main"],
        cwd=repo_path, capture_output=True, text=True, check=True
    )
    # 分支可能不存在，忽略删除失败
    subprocess.run(
        ["git", "branch", "-D", branch_name],
        cwd=repo_path, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "checkout", "-b", branch_name],
        cwd=repo_path, capture_output=True, text=True, check=True
    )


def execute(diagnosis: dict, repo_path: Path, retry_count: int = 0) -> dict:
    """
    读取诊断书，按 suggested_fix 生成补丁并应用到新 Git 分支。

    Args:
        diagnosis: 符合 diagnosis_schema.json 的诊断书字典
        repo_path: Git 仓库根目录
        retry_count: 当前重试次数

    Returns:
        treatment_log: 符合 treatment_log_schema.json 的治疗日志
    """
    diagnosis_id = diagnosis["diagnosis_id"]
    patient = diagnosis["patient"]
    suggested_fix = diagnosis.get("suggested_fix")

    if not suggested_fix or suggested_fix.get("format") != "json_patch_rfc6902":
        return _degrade_to_human(diagnosis_id, patient, "诊断书缺少 RFC6902 格式的 suggested_fix")

    branch_name = f"fix/{diagnosis_id}"

    try:
        # 1. 确保干净的 Git 修复分支（重试时可重建）
        _prepare_fix_branch(repo_path, branch_name)

        # 2. 应用补丁 — v1.1 多文件映射：
        #    优先使用每个 finding 自己的 suggested_fix + target_file；
        #    若 finding 未提供，则回退到诊断书顶层 suggested_fix（兼容旧格式）。
        applied_count = 0
        findings = diagnosis.get("findings", [])
        # 只处理携带 suggested_fix 的 finding
        fixable_findings = [
            f for f in findings
            if f.get("suggested_fix") or (suggested_fix and f.get("target_file"))
        ]

        for finding in fixable_findings:
            per_finding_fix = finding.get("suggested_fix")
            if per_finding_fix and per_finding_fix.get("format") == "json_patch_rfc6902":
                patch_data = per_finding_fix["patch"]
            elif suggested_fix:
                patch_data = suggested_fix["patch"]
            else:
                continue

            target_file_path = finding.get("target_file", "")
            if not target_file_path:
                continue

            target_file = repo_path / target_file_path
            if target_file.exists() and target_file.suffix == ".json":
                apply_json_patch(target_file, patch_data)
                applied_count += 1

        if applied_count == 0 and fixable_findings:
            raise RuntimeError("所有标记可修复的 finding 的目标文件均不存在或非 JSON 格式")

        # 3. Git 提交
        subprocess.run(
            ["git", "add", "-A"],
            cwd=repo_path, capture_output=True, text=True, check=True
        )
        subprocess.run(
            ["git", "commit", "-m", f"fix(clinic): auto-fix {diagnosis_id}"],
            cwd=repo_path, capture_output=True, text=True, check=True
        )

        return {
            "treatment_id": f"TL-{diagnosis_id}",
            "diagnosis_id": diagnosis_id,
            "prescription_type": "B_auto_fix",
            "execution_status": "pending_secondary",
            "patient": patient,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "details": {
                "branch": branch_name,
                "retry_count": retry_count,
                "message": "补丁已应用，等待二次诊断",
                "requires_secondary_diagnosis": True
            }
        }

    except subprocess.CalledProcessError as e:
        if retry_count < MAX_RETRY:
            return execute(diagnosis, repo_path, retry_count + 1)

        # max_retry 超限，降级为 D_human
        return _degrade_to_human(
            diagnosis_id, patient,
            f"max_retry={MAX_RETRY} 已达，Git 操作失败: {e.stderr}",
            cleanup_branch=branch_name, repo_path=repo_path
        )

    except Exception as e:
        # 非 Git 错误（如补丁格式错误）直接降级，不重试，因为重试不会修复同一 patch
        return _degrade_to_human(
            diagnosis_id, patient,
            f"补丁应用失败: {str(e)}",
            cleanup_branch=branch_name, repo_path=repo_path
        )


def _degrade_to_human(
    diagnosis_id: str, patient: str, reason: str,
    cleanup_branch: Optional[str] = None, repo_path: Optional[Path] = None
) -> dict:
    """
    v1.1: B 处方失败降级为 D_human，清理 Git 分支。
    """
    # 清理 Git 分支
    if cleanup_branch and repo_path:
        try:
            subprocess.run(
                ["git", "checkout", "main"],
                cwd=repo_path, capture_output=True, text=True
            )
            subprocess.run(
                ["git", "branch", "-D", cleanup_branch],
                cwd=repo_path, capture_output=True, text=True
            )
            cleanup_status = "branch_deleted"
        except Exception:
            cleanup_status = "branch_cleanup_failed"
    else:
        cleanup_status = "no_branch"

    return {
        "treatment_id": f"TL-{diagnosis_id}",
        "diagnosis_id": diagnosis_id,
        "prescription_type": "D_human",
        "execution_status": "failed",
        "patient": patient,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": {
            "original_prescription": "B_auto_fix",
            "degrade_reason": reason,
            "rollback_commit_id": None,
            "cleanup_status": cleanup_status,
            "message": "自动修复失败，已清理分支，转人工队列"
        }
    }