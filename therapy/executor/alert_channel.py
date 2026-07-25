"""
治疗科 - 告警通道执行器
仅做告警通道的机械触发，不做告警内容的逻辑判断。
"""
from datetime import datetime, timezone
from typing import Optional


def send_alert(
    level: str,
    title: str,
    message: str,
    agent_name: str,
    diagnosis_id: str,
    escalation: Optional[str] = None
) -> dict:
    """
    触发告警通道。

    Args:
        level: 告警级别 (info/warning/critical)
        title: 告警标题
        message: 告警内容
        agent_name: 被诊断的 Agent 名称
        diagnosis_id: 关联的诊断书 ID
        escalation: 升级策略 (normal/critical)

    Returns:
        alert_log: 告警发送记录
    """
    alert_log = {
        "alert_id": f"ALERT-{diagnosis_id}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "title": title,
        "message": message,
        "agent": agent_name,
        "diagnosis_id": diagnosis_id,
        "escalation": escalation,
        "channels": [],
        "delivered": True
    }

    # TODO: 集成实际告警通道
    # 1. 桌面弹窗
    #    desktop.notify(title, message, level)
    #    alert_log["channels"].append("desktop")
    #
    # 2. 邮件通知
    #    email.send(to=admin_email, subject=title, body=message)
    #    alert_log["channels"].append("email")
    #
    # 3. AKO_netwatch_agent 同步
    #    ako_netwatch.publish_alert(level, title, message)
    #    alert_log["channels"].append("netwatch")
    #
    # 4. Obsidian Tasks 待办挂载
    #    obsidian.create_task(title, f"ALERT: {message}")
    #    alert_log["channels"].append("obsidian")
    #
    # 5. review_queue.md 置顶
    #    review_queue.prepend(alert_log)
    #    alert_log["channels"].append("review_queue")

    return alert_log


def self_destruct_alert(reason: str) -> dict:
    """
    v1.1: 治疗科自爆告警——当读取到非法格式的诊断书时触发。

    Args:
        reason: 自爆原因描述

    Returns:
        alert_log: 自爆告警记录
    """
    return send_alert(
        level="critical",
        title="CLINIC 内部格式异常 - 治疗科自爆",
        message=f"治疗科检测到非法诊断书格式，已中止执行。原因: {reason}",
        agent_name="AKO_clinic_agent",
        diagnosis_id="INTERNAL_ERROR",
        escalation="critical"
    )