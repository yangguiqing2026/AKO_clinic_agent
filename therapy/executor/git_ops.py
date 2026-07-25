"""
治疗科 - Git 分支操作执行器
仅做机械 Git 操作，不做任何代码逻辑判断。
"""
import subprocess
from pathlib import Path
from typing import Optional


def create_fix_branch(repo_path: Path, diagnosis_id: str) -> str:
    """
    创建修复分支。

    Args:
        repo_path: Git 仓库根目录
        diagnosis_id: 诊断书 ID

    Returns:
        branch_name: 创建的分支名
    """
    branch_name = f"fix/{diagnosis_id}"

    result = subprocess.run(
        ["git", "checkout", "-b", branch_name],
        cwd=repo_path,
        capture_output=True,
        text=True
    )

    if result.returncode != 0:
        raise RuntimeError(f"Git 创建分支失败: {result.stderr}")

    return branch_name


def stage_all_and_commit(
    repo_path: Path,
    diagnosis_id: str,
    commit_message: Optional[str] = None
) -> str:
    """
    暂存所有修改并提交。

    注意：本函数不应用 patch，仅将工作区已有改动执行 git add -A 后提交。
    Patch 应用由调用方（如 B_auto_fix）在调用前完成。

    Args:
        repo_path: Git 仓库根目录
        diagnosis_id: 诊断书 ID
        commit_message: 提交信息

    Returns:
        commit_id: 提交的 commit hash
    """
    if commit_message is None:
        commit_message = f"fix(clinic): auto-fix {diagnosis_id}"

    # git add
    result = subprocess.run(
        ["git", "add", "-A"],
        cwd=repo_path,
        capture_output=True,
        text=True
    )
    if result.returncode != 0:
        raise RuntimeError(f"Git add 失败: {result.stderr}")

    # git commit
    result = subprocess.run(
        ["git", "commit", "-m", commit_message],
        cwd=repo_path,
        capture_output=True,
        text=True
    )
    if result.returncode != 0:
        raise RuntimeError(f"Git commit 失败: {result.stderr}")

    # 获取 commit hash
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_path,
        capture_output=True,
        text=True
    )
    if result.returncode != 0:
        raise RuntimeError(f"获取 commit hash 失败: {result.stderr}")

    return result.stdout.strip()


def merge_to_main(repo_path: Path, branch_name: str) -> str:
    """
    切换回 main 并合并指定修复分支。

    Args:
        repo_path: Git 仓库根目录
        branch_name: 要合并到 main 的分支名

    Returns:
        merge_commit_id: 合并提交的 commit hash
    """
    # 切换到 main
    result = subprocess.run(
        ["git", "checkout", "main"],
        cwd=repo_path,
        capture_output=True,
        text=True
    )
    if result.returncode != 0:
        raise RuntimeError(f"Git checkout main 失败: {result.stderr}")

    # 合并指定修复分支
    result = subprocess.run(
        ["git", "merge", "--no-ff", branch_name, "-m", f"Merge fix branch {branch_name}"],
        cwd=repo_path,
        capture_output=True,
        text=True
    )
    if result.returncode != 0:
        raise RuntimeError(f"Git merge 失败: {result.stderr}")

    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_path,
        capture_output=True,
        text=True
    )
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def delete_branch(repo_path: Path, branch_name: str) -> bool:
    """
    删除指定分支（强制删除）。

    Args:
        repo_path: Git 仓库根目录
        branch_name: 要删除的分支名

    Returns:
        success: 是否成功删除
    """
    try:
        # 先切回 main
        subprocess.run(
            ["git", "checkout", "main"],
            cwd=repo_path,
            capture_output=True,
            text=True
        )
        # 强制删除分支
        result = subprocess.run(
            ["git", "branch", "-D", branch_name],
            cwd=repo_path,
            capture_output=True,
            text=True
        )
        return result.returncode == 0
    except Exception:
        return False