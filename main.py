"""
AKO_clinic_agent — 病理科 + 治疗科 主入口
启动方式: python main.py --mode=daemon

双科架构：
- 病理科：三 LLM 交叉诊断，输出诊断书（DS-*.json）
- 治疗科：读取诊断书，机械执行处方

接口层（物理隔离）：
- inbox/: 接收 REQ-*.json（Guardian 提交的体检预约）
- diagnosis_queue/: 病理科输出 DS-*.json
- treatment_log/: 治疗科输出 TL-*.json
"""
import sys
import os
import json
import time
import signal
import argparse
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

SOURCE_DIR = Path(__file__).resolve().parent
INBOX_DIR = SOURCE_DIR / "interface" / "inbox"
DIAGNOSIS_QUEUE_DIR = SOURCE_DIR / "interface" / "diagnosis_queue"
TREATMENT_LOG_DIR = SOURCE_DIR / "interface" / "treatment_log"
SCHEMA_DIR = SOURCE_DIR / "interface" / "schema"

# 治疗科处方模块
PRESCRIPTIONS_DIR = SOURCE_DIR / "therapy" / "prescriptions"
EXECUTOR_DIR = SOURCE_DIR / "therapy" / "executor"

# 病理科诊断引擎
sys.path.insert(0, str(SOURCE_DIR))
from pathology.engine.diagnosis_engine import PathologyEngine


def _load_diagnosis_schema() -> Dict[str, Any]:
    """加载诊断书 Schema"""
    schema_path = SCHEMA_DIR / "diagnosis_schema.json"
    if schema_path.exists():
        return json.loads(schema_path.read_text(encoding="utf-8"))
    return {}


def _generate_diagnosis_id(date_str: str, seq: int) -> str:
    return f"DS-{date_str}-{seq:03d}"


def _generate_treatment_id(date_str: str, seq: int) -> str:
    return f"TL-{date_str}-{seq:03d}"


def _scan_inbox() -> List[Path]:
    """扫描 inbox 中的体检预约单"""
    if not INBOX_DIR.exists():
        INBOX_DIR.mkdir(parents=True, exist_ok=True)
        return []
    
    return list(INBOX_DIR.glob("REQ-*.json"))


def _process_request(req_file: Path, engine: PathologyEngine = None) -> Optional[Dict[str, Any]]:
    """处理单个体检预约单（病理科诊断）"""
    try:
        request = json.loads(req_file.read_text(encoding="utf-8"))
        agent_name = request.get("target", {}).get("agent_name", "unknown")
        
        print(f"[Clinic] 开始诊断: {agent_name}")
        
        # 准备 Agent 信息
        agent_info = {
            "agent_name": agent_name,
            "domain": "unknown",
            "capabilities": []
        }
        
        # 如果有诊断引擎，使用真正的三 LLM 诊断
        if engine:
            diagnosis_result = engine.diagnose(agent_info)
            
            diagnosis = {
                "diagnosis_id": _generate_diagnosis_id(
                    datetime.now().strftime("%Y%m%d"),
                    int(req_file.stem.split("-")[-1])
                ),
                "request_id": request.get("request_id", "unknown"),
                "agent_name": agent_name,
                "diagnosis_time": datetime.now(timezone(timedelta(hours=8))).isoformat(),
                "auditors": diagnosis_result.get("auditors", {}),
                "arbiter": diagnosis_result.get("arbiter", {}),
                "prescriptions": diagnosis_result.get("prescriptions", ["A_pass"]),
                "requires_human_review": diagnosis_result.get("requires_human_review", False),
                "cost_cny": diagnosis_result.get("total_cost_cny", 0)
            }
        else:
            # 占位诊断（无引擎）
            diagnosis = {
                "diagnosis_id": _generate_diagnosis_id(
                    datetime.now().strftime("%Y%m%d"),
                    int(req_file.stem.split("-")[-1])
                ),
                "request_id": request.get("request_id", "unknown"),
                "agent_name": agent_name,
                "diagnosis_time": datetime.now(timezone(timedelta(hours=8))).isoformat(),
                "auditors": {
                    "structure": {"result": "pending", "notes": "诊断引擎未初始化"},
                    "logic": {"result": "pending", "notes": "诊断引擎未初始化"},
                    "security": {"result": "pending", "notes": "诊断引擎未初始化"}
                },
                "arbiter": {
                    "prescription": "A_pass",
                    "confidence": 0.5,
                    "reason": "占位诊断：引擎未初始化"
                },
                "prescriptions": ["A_pass"],
                "requires_human_review": False
            }
        
        return diagnosis
        
    except Exception as e:
        print(f"[Clinic] 处理失败: {req_file.name} - {e}")
        return None


def _execute_treatment(diagnosis: Dict[str, Any]) -> Dict[str, Any]:
    """执行治疗处方（治疗科）"""
    agent_name = diagnosis.get("agent_name", "unknown")
    prescriptions = diagnosis.get("prescriptions", ["A_pass"])
    
    treatment_log = {
        "treatment_id": _generate_treatment_id(
            datetime.now().strftime("%Y%m%d"),
            int(diagnosis.get("diagnosis_id", "DS-000-000").split("-")[-1])
        ),
        "diagnosis_id": diagnosis.get("diagnosis_id"),
        "agent_name": agent_name,
        "treatment_time": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "prescriptions_executed": [],
        "status": "success"
    }
    
    for prescription in prescriptions:
        print(f"[Clinic] 执行处方: {prescription} for {agent_name}")
        # TODO: 调用 therapy/prescriptions/ 中的处方模块
        treatment_log["prescriptions_executed"].append({
            "name": prescription,
            "status": "success",
            "notes": "占位执行"
        })
    
    return treatment_log


def run_clinic_cycle() -> Dict[str, Any]:
    """执行一次完整的诊疗周期"""
    date_str = datetime.now().strftime("%Y%m%d")
    
    # 初始化诊断引擎
    engine = PathologyEngine()
    
    # 1. 扫描 inbox
    requests = _scan_inbox()
    print(f"[Clinic] 发现 {len(requests)} 份预约单")
    
    # 2. 病理科诊断
    diagnoses = []
    for req_file in requests:
        diagnosis = _process_request(req_file, engine)
        if diagnosis:
            diagnoses.append(diagnosis)
            
            # 写入诊断书到 diagnosis_queue
            ds_file = DIAGNOSIS_QUEUE_DIR / f"{diagnosis['diagnosis_id']}.json"
            ds_file.write_text(json.dumps(diagnosis, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[Clinic] 诊断书已生成: {diagnosis['diagnosis_id']}")
    
    # 3. 治疗科执行
    treatments = []
    for diagnosis in diagnoses:
        treatment = _execute_treatment(diagnosis)
        treatments.append(treatment)
        
        # 写入治疗日志到 treatment_log
        tl_file = TREATMENT_LOG_DIR / f"{treatment['treatment_id']}.json"
        tl_file.write_text(json.dumps(treatment, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[Clinic] 治疗日志已生成: {treatment['treatment_id']}")
    
    # 4. 清理已处理的预约单
    for req_file in requests:
        processed_dir = INBOX_DIR / "processed"
        processed_dir.mkdir(exist_ok=True)
        req_file.rename(processed_dir / req_file.name)
    
    summary = {
        "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "agent_id": "AKO_clinic_agent",
        "version": "1.1",
        "requests_processed": len(requests),
        "diagnoses_generated": len(diagnoses),
        "treatments_executed": len(treatments),
        "total_cost_cny": engine.daily_cost
    }
    
    return summary


def daemon_loop():
    """守护进程主循环"""
    print(f"[Clinic] 守护进程启动 (pid={os.getpid()})")
    
    # 确保目录存在
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    DIAGNOSIS_QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    TREATMENT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    
    heartbeat_interval = 30  # 心跳间隔（秒）
    last_heartbeat = 0.0
    running = True
    
    # 信号处理：优雅退出
    def _shutdown(signum, frame):
        nonlocal running
        print(f"[Clinic] 收到信号 {signum}，正在退出...")
        running = False
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    
    while running:
        try:
            now = time.time()
            
            # 每 30 秒检查一次 inbox
            if now - last_heartbeat >= heartbeat_interval:
                requests = _scan_inbox()
                if requests:
                    print(f"[Clinic] 发现 {len(requests)} 份预约单，开始诊疗...")
                    summary = run_clinic_cycle()
                    print(f"[Clinic] 诊疗完成: 诊断{summary['diagnoses_generated']}份, 治疗{summary['treatments_executed']}次")
                last_heartbeat = now
            
            time.sleep(1)
            
        except KeyboardInterrupt:
            print("[Clinic] 键盘中断，退出")
            running = False
            break
        except Exception as e:
            print(f"[Clinic] 循环异常: {e}")
            time.sleep(5)
    
    print("[Clinic] 守护进程已退出")


def main():
    parser = argparse.ArgumentParser(description="AKO_clinic_agent 守护进程")
    parser.add_argument("--mode", default="daemon", choices=["daemon", "once"],
                        help="运行模式: daemon (守护进程) / once (单次诊疗)")
    args = parser.parse_args()
    
    if args.mode == "once":
        result = run_clinic_cycle()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        daemon_loop()


if __name__ == "__main__":
    main()
