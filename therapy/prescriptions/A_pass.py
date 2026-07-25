"""
处方 A：放行
触发条件：overall_verdict == clean
执行动作：向 AKO_hub 发送 health_status=healthy，允许调度
"""
from datetime import datetime, timezone


def execute(diagnosis: dict) -> dict:
    """
    读取诊断书，确认 verdict=clean 后放行。

    Args:
        diagnosis: 符合 diagnosis_schema.json 的诊断书字典

    Returns:
        treatment_log: 符合 treatment_log_schema.json 的治疗日志
    """
    diagnosis_id = diagnosis["diagnosis_id"]
    patient = diagnosis["patient"]
    verdict = diagnosis["overall_verdict"]

    if verdict != "clean":
        raise ValueError(f"A_pass 不匹配 verdict={verdict}，预期 clean")

    treatment_log = {
        "treatment_id": f"TL-{diagnosis_id}",
        "diagnosis_id": diagnosis_id,
        "prescription_type": "A_pass",
        "execution_status": "executed",
        "patient": patient,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": {
            "action": "health_status=healthy",
            "message": f"Agent {patient} 诊断通过，放行至下一 workflow 节点"
        }
    }

    # TODO: 通过 AKO_hub 消息总线发送 health_status=healthy
    # ako_hub.publish("health_status", {"agent": patient, "status": "healthy"})

    return treatment_log