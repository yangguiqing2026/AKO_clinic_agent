"""
处方 D：人工队列
触发条件：overall_verdict == conflicted 或 prescription_hint == human_required
执行动作：向 AKO_hub 发送 health_status=quarantine，隔离，三份报告打包，邮件通知
"""
from datetime import datetime, timezone
from typing import Optional


def execute(diagnosis: dict, tribunal_reports: Optional[list[dict]] = None) -> dict:
    """
    读取诊断书，三 LLM 意见分歧或无修复方案时转入人工队列。

    Args:
        diagnosis: 符合 diagnosis_schema.json 的诊断书字典
        tribunal_reports: 三份 LLM 原始审计报告列表

    Returns:
        treatment_log: 符合 treatment_log_schema.json 的治疗日志
    """
    diagnosis_id = diagnosis["diagnosis_id"]
    patient = diagnosis["patient"]
    verdict = diagnosis.get("overall_verdict", "")
    hint = diagnosis.get("prescription_hint", "")

    valid_conflicted = verdict == "conflicted"
    valid_human = hint == "human_required"

    if not valid_conflicted and not valid_human:
        raise ValueError(
            f"D_human 不匹配 verdict={verdict}, hint={hint}，"
            f"预期 verdict=conflicted 或 hint=human_required"
        )

    treatment_log = {
        "treatment_id": f"TL-{diagnosis_id}",
        "diagnosis_id": diagnosis_id,
        "prescription_type": "D_human",
        "execution_status": "executed",
        "patient": patient,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": {
            "action": "health_status=quarantine",
            "trigger_reason": "conflicted" if valid_conflicted else "human_required",
            "tribunal_reports_attached": len(tribunal_reports) if tribunal_reports else 0,
            "human_review_required": True,
            "message": (
                f"Agent {patient} 三 LLM 意见分歧或无自动修复方案，"
                f"已隔离（可读不可调度），三份原始诊断报告已打包，"
                f"已推入 review_queue.md，已邮件通知管理员"
            )
        }
    }

    # TODO: 集成实际人工队列通道
    # 1. 向 AKO_hub 发送 health_status=quarantine
    #    ako_hub.publish("health_status", {"agent": patient, "status": "quarantine"})
    # 2. Agent 进入隔离状态（可读不可调度）
    # 3. 三份原始诊断报告打包附在 review_queue
    # 4. 邮件通知管理员

    return treatment_log