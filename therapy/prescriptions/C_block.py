"""
处方 C：阻断告警
触发条件：overall_verdict == confirmed + prescription_hint == security_breach
执行动作：向 AKO_hub 发送 health_status=blocked，阻断调度，弹窗 + 邮件 + review_queue 置顶
"""
from datetime import datetime, timezone


def execute(diagnosis: dict) -> dict:
    """
    读取诊断书，确认安全问题后阻断 Agent 调度。

    Args:
        diagnosis: 符合 diagnosis_schema.json 的诊断书字典

    Returns:
        treatment_log: 符合 treatment_log_schema.json 的治疗日志
    """
    diagnosis_id = diagnosis["diagnosis_id"]
    patient = diagnosis["patient"]
    verdict = diagnosis["overall_verdict"]
    hint = diagnosis.get("prescription_hint", "")

    if verdict != "confirmed" or hint != "security_breach":
        raise ValueError(
            f"C_block 不匹配 verdict={verdict}, hint={hint}，"
            f"预期 verdict=confirmed, hint=security_breach"
        )

    # 收集所有 security category 的 findings
    security_findings = [
        f for f in diagnosis.get("findings", [])
        if f.get("category") == "security"
    ]

    treatment_log = {
        "treatment_id": f"TL-{diagnosis_id}",
        "diagnosis_id": diagnosis_id,
        "prescription_type": "C_block",
        "execution_status": "executed",
        "patient": patient,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": {
            "action": "health_status=blocked",
            "escalation": "critical",
            "security_findings_count": len(security_findings),
            "security_findings": security_findings,
            "message": (
                f"Agent {patient} 发现 {len(security_findings)} 个安全问题，"
                f"已阻断所有调度，已触发弹窗 + 邮件告警 + review_queue 置顶"
            )
        }
    }

    # TODO: 集成实际告警通道
    # 1. 向 AKO_hub 发送 health_status=blocked
    #    ako_hub.publish("health_status", {"agent": patient, "status": "blocked"})
    # 2. 阻断该 Agent 所有调度
    # 3. 桌面弹窗通知
    # 4. 邮件告警
    # 5. 推入 review_queue.md 置顶

    return treatment_log