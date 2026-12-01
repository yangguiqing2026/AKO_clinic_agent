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
import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Callable, Dict, Any, List, Optional, Tuple

try:  # Windows 控制台/重定向默认 GBK，诊断文本含 ¥ 等字符会触发 UnicodeEncodeError
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, OSError):
    pass

SOURCE_DIR = Path(__file__).resolve().parent
INBOX_DIR = SOURCE_DIR / "interface" / "inbox"
DIAGNOSIS_QUEUE_DIR = SOURCE_DIR / "interface" / "diagnosis_queue"
TREATMENT_LOG_DIR = SOURCE_DIR / "interface" / "treatment_log"
SCHEMA_DIR = SOURCE_DIR / "interface" / "schema"
LOG_DIR = SOURCE_DIR / "logs"
LOG_PATH = LOG_DIR / "AKO_clinic_agent.log"
LOCK_PATH = LOG_DIR / "AKO_clinic_agent.lock"
AKO_HUB_DIR = SOURCE_DIR.parent / "AKO_hub"
HUB_HEARTBEAT_URL = "http://localhost:5000/heartbeat"
HUB_HEARTBEAT_INTERVAL = 30
MAX_REQUESTS_PER_CYCLE = 20
_LOGGER: Optional[logging.Logger] = None
MIN_AGENT_NAME_LENGTH = 3
LOW_RISK_MAX_PATCH_OPS = 10

# LLM 域名必须直连：本机 HTTP(S)_PROXY 指向已失效的 127.0.0.1:9
LLM_HOSTS = ("api.deepseek.com", "api.minimaxi.com", "api.moonshot.cn")


def _ensure_direct_llm_route(hosts: tuple[str, ...] = LLM_HOSTS) -> str:
    """把 LLM 域名并入 NO_PROXY，避免子进程继承失效代理导致全链路 ProxyError。"""
    current = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    parts = [item.strip() for item in current.split(",") if item.strip()]
    for host in hosts:
        if host not in parts:
            parts.append(host)
    merged = ",".join(parts)
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged
    return merged


_ensure_direct_llm_route()


class SingleInstanceLock:
    """跨进程单实例锁：独占锁文件首字节，进程退出后由操作系统自动释放。"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else LOCK_PATH
        self._fd: Optional[int] = None

    def acquire(self) -> bool:
        """尝试加锁；已持有或成功返回 True，被其他实例占用返回 False。"""
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        # 首字节用于加锁，PID 写在锁区之后，便于其他进程读取诊断信息
        os.ftruncate(fd, 1)
        os.lseek(fd, 1, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        os.fsync(fd)
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            os.lseek(self._fd, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def holder_pid(self) -> Optional[int]:
        try:
            # 锁区只占首字节；从偏移 1 读取，避免读到被锁字节触发 PermissionError
            with open(self.path, "rb") as handle:
                handle.seek(1)
                text = handle.read().decode("utf-8", errors="ignore").strip()
            return int(text) if text else None
        except (OSError, ValueError, IndexError):
            return None

# 治疗科处方模块
PRESCRIPTIONS_DIR = SOURCE_DIR / "therapy" / "prescriptions"
EXECUTOR_DIR = SOURCE_DIR / "therapy" / "executor"

# 病理科诊断引擎
sys.path.insert(0, str(SOURCE_DIR))
from pathology.engine.diagnosis_engine import PathologyEngine


def _setup_logging(log_path: Optional[Path] = None,
                   *, force: bool = False) -> logging.Logger:
    """配置 Clinic 文件日志；默认写入 logs/AKO_clinic_agent.log。"""
    global _LOGGER
    if _LOGGER is not None and not force:
        return _LOGGER
    target = Path(log_path) if log_path else LOG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("AKO_clinic_agent")
    logger.setLevel(logging.INFO)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    file_handler = RotatingFileHandler(
        str(target), maxBytes=5_242_880, backupCount=3, encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    _LOGGER = logger
    return logger


def _create_heartbeat_client() -> Optional[Any]:
    """复用 AKO_hub 官方心跳客户端；不可用时降级为仅本地日志。"""
    try:
        import importlib.util
        import sys as _sys
        module_path = AKO_HUB_DIR / "heartbeat" / "AKO_heartbeat_client.py"
        spec = importlib.util.spec_from_file_location("ako_hub_heartbeat_client", module_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载心跳模块: {module_path}")
        module = importlib.util.module_from_spec(spec)
        _sys.modules["ako_hub_heartbeat_client"] = module
        spec.loader.exec_module(module)
        return module.HeartbeatClient(
            agent_id="AKO_clinic_agent",
            hub_url=HUB_HEARTBEAT_URL,
            heartbeat_interval=HUB_HEARTBEAT_INTERVAL,
        )
    except Exception as exc:  # noqa: BLE001 - 心跳不可用不得阻断诊疗
        _setup_logging().warning("无法加载 Hub 心跳客户端: %s", exc)
        return None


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


# ============================================================
# Schema v1.1 输出转换 (对齐 interface/schema/*.json)
# ============================================================
VERDICT_MAP = {
    "A_pass": "clean",
    "B_auto_fix": "suspected",
    "C_block": "confirmed",
    "D_human": "conflicted",
}

HINT_MAP = {
    "A_pass": None,
    "B_auto_fix": "auto_fixable",
    "C_block": "security_breach",
    "D_human": "human_required",
}

# 自动执行白名单：A_pass / C_block 默认允许产生副作用。
# 2026-12-01 策略细化（用户批准）：低风险 B_auto_fix（仅 JSON 备注类 patch、
# 无 security/critical、≤10 操作）不再因 requires_human_review 恒真而无差别
# 降级为 D_human。全局白名单默认仍不含 B_auto_fix；仅当 ALLOW_LOW_RISK_B 开启
# 且病例通过 _b_is_low_risk 时，才在 _execute_treatment 内动态纳入，且仍要过
# _secondary_diagnosis（改动文件三审全 A_pass + pytest 全绿）这道硬闸门。
EXECUTABLE_PRESCRIPTIONS = frozenset(
    item.strip()
    for item in (os.environ.get(
        "AKO_CLINIC_EXECUTABLE_PRESCRIPTIONS", "A_pass,C_block") or "").split(",")
    if item.strip()
)
ALLOW_D_FOR_ACTIVE = (
    os.environ.get("AKO_CLINIC_ALLOW_D_ACTIVE", "1").strip().lower()
    not in ("0", "false", "no")
)
ALLOW_LOW_RISK_B = (
    os.environ.get("AKO_CLINIC_ALLOW_LOW_RISK_B", "1").strip().lower()
    not in ("0", "false", "no")
)

def _load_auditor_models() -> Dict[str, str]:
    """从 llm_config.yaml 读取实际调用的模型名，避免诊断书显示标签与实况脱节。

    2026-12-01：MiniMax-M2.7 服务端下架换 M3.1-Flash 后，静态标签仍显示 M2.7，
    排障时误导。改为动态读取；读取失败时回退到静态默认值。
    """
    defaults = {
        "structure": "DeepSeek-V3",
        "logic": "MiniMax-M3.1-Flash",
        "security": "Kimi K2.6",
    }
    try:
        import yaml
        cfg_path = SOURCE_DIR / "config" / "llm_config.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        reg = cfg.get("llm_registry", {})
        # 仅 logic 走动态读取：它历史上多次换模型（M2.7→M3.1-Flash），
        # 另两家 model id（deepseek-chat/kimi-k2.6）不如展示名可读，沿用默认。
        return {
            "structure": defaults["structure"],
            "logic": str(reg.get("logic_auditor", {}).get("model", defaults["logic"])),
            "security": defaults["security"],
        }
    except Exception:
        return defaults


AUDITOR_MODELS = _load_auditor_models()


def _build_diagnosis_doc(diagnosis: Dict[str, Any]) -> Dict[str, Any]:
    """将内部诊断结果转换为 Schema v1.1 诊断书格式 (DS-*.json)"""
    arbiter = diagnosis.get("arbiter", {})
    prescription = arbiter.get("prescription", "A_pass")
    auditors = diagnosis.get("auditors", {})

    tribunal = {}
    structured_findings = diagnosis.get("findings")
    findings = [f for f in structured_findings if isinstance(f, dict)] \
        if isinstance(structured_findings, list) else []
    allowed_categories = {"structure", "logic", "security"}
    for finding in findings:
        original_category = finding.get("category")
        if original_category not in allowed_categories:
            finding["category"] = "logic"
            finding["description"] = (
                f"[原分类:{original_category}] " + str(finding.get("description", ""))
            )
        target_file = finding.get("target_file")
        if target_file:
            target_path = Path(str(target_file))
            if target_path.is_absolute() or ".." in target_path.parts \
                    or target_path.suffix.lower() != ".json":
                finding.pop("target_file", None)
                finding.pop("suggested_fix", None)
    has_structured_findings = bool(findings)
    for key, model in AUDITOR_MODELS.items():
        auditor = auditors.get(key, {})
        result = auditor.get("result", "error")
        notes = auditor.get("notes", "")
        verdict = str(auditor.get("verdict") or "").strip().lower()
        if verdict not in {"clean", "confirmed", "suspected", "conflicted", "error"}:
            verdict = "clean" if result == "success" else "error"
        own_findings = auditor.get("findings")
        own_findings = [item for item in own_findings if isinstance(item, dict)] \
            if isinstance(own_findings, list) else []
        tribunal[f"{key}_auditor"] = {
            "model": model,
            "verdict": verdict,
            "findings": own_findings,
        }
        if not has_structured_findings and verdict == "error" and notes:
            findings.append({
                "finding_id": f"F-{key.upper()}",
                "severity": "warning",
                "category": key,
                "description": notes,
                "confidence": "low",
            })

    overall_verdict = str(arbiter.get("overall_verdict") or "").strip().lower()
    if overall_verdict not in {"clean", "confirmed", "suspected", "conflicted"}:
        overall_verdict = VERDICT_MAP.get(prescription, "clean")
    doc = {
        "diagnosis_id": diagnosis.get("diagnosis_id"),
        "timestamp": diagnosis.get("diagnosis_time"),
        "patient": diagnosis.get("agent_name"),
        "tribunal": tribunal,
        "findings": findings,
        "overall_verdict": overall_verdict,
        "prescription_hint": HINT_MAP.get(prescription),
    }
    if diagnosis.get("agent_path"):
        doc["agent_path"] = str(diagnosis["agent_path"])
    if isinstance(diagnosis.get("request_origin"), dict):
        doc["request_origin"] = diagnosis["request_origin"]
        # 2026-12-01: 自测来源显式标记，与真病员区分；统计口径据此排除，
        # 单据本身仍保留在队列供追溯。
        if str(diagnosis["request_origin"].get("trigger_source") or "") == "AKO_selftest":
            doc["is_selftest"] = True
    has_valid_target = any(f.get("target_file") for f in findings)
    if diagnosis.get("suggested_fix") and has_valid_target:
        doc["suggested_fix"] = diagnosis["suggested_fix"]
    doc["requires_human_review"] = bool(diagnosis.get("requires_human_review", False))
    if diagnosis.get("recursion_depth"):
        doc["recursion_depth"] = int(diagnosis["recursion_depth"])
    return doc


def _build_treatment_doc(treatment: Dict[str, Any]) -> Dict[str, Any]:
    """将内部治疗结果转换为 Schema v1.1 治疗日志格式 (TL-*.json)"""
    executed = treatment.get("prescriptions_executed", []) or []
    prescription_type = str(treatment.get("prescription_type") or "")
    if not prescription_type and executed:
        prescription_type = str(executed[0].get("name", "D_human"))
    if not prescription_type:
        prescription_type = "D_human"

    execution_status = str(treatment.get("execution_status") or "")
    if not execution_status:
        status = str(treatment.get("status", "failed"))
        execution_status = "executed" if status == "success" else "failed"

    diagnosis_id = str(treatment.get("diagnosis_id") or "DS-UNKNOWN")
    details = treatment.get("details")
    if not isinstance(details, dict):
        details = {"message": str(details) if details else ""}
    return {
        "treatment_id": treatment.get("treatment_id") or f"TL-{diagnosis_id}",
        "diagnosis_id": diagnosis_id,
        "prescription_type": prescription_type,
        "execution_status": execution_status,
        "patient": treatment.get("patient") or treatment.get("agent_name"),
        "timestamp": treatment.get("timestamp") or treatment.get("treatment_time"),
        "details": details,
    }


def _scan_inbox() -> List[Path]:
    """扫描 inbox 中的体检预约单"""
    if not INBOX_DIR.exists():
        INBOX_DIR.mkdir(parents=True, exist_ok=True)
        return []

    return list(INBOX_DIR.glob("REQ-*.json"))


def _archive_request(req_file: Path) -> Path:
    """把已处理预约单移入 processed；同名时加时间戳，避免 Windows rename 失败。"""
    processed_dir = INBOX_DIR / "processed"
    processed_dir.mkdir(parents=True, exist_ok=True)
    destination = processed_dir / req_file.name
    if destination.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        destination = processed_dir / f"{req_file.stem}_{stamp}{req_file.suffix}"
    req_file.replace(destination)
    return destination


def _reject_request(req_file: Path, reason: str) -> Path:
    """把非法预约单移入 inbox/rejected，保留证据供追查来源。"""
    rejected_dir = INBOX_DIR / "rejected"
    rejected_dir.mkdir(parents=True, exist_ok=True)
    destination = rejected_dir / req_file.name
    if destination.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        destination = rejected_dir / f"{req_file.stem}_{stamp}{req_file.suffix}"
    req_file.replace(destination)
    try:
        destination.with_suffix(".reason.txt").write_text(reason, encoding="utf-8")
    except OSError:
        pass
    return destination


def _validate_request(request: Dict[str, Any]) -> Tuple[bool, str]:
    """预约单入口校验：拒绝占位/非法 agent_name，避免污染诊断队列。"""
    if not isinstance(request, dict):
        return False, "预约单不是 JSON 对象"
    target = request.get("target")
    if not isinstance(target, dict):
        return False, "缺少 target 对象"
    agent_name = str(target.get("agent_name", "") or "").strip()
    if not agent_name:
        return False, "target.agent_name 为空"
    if len(agent_name) < MIN_AGENT_NAME_LENGTH:
        return False, f"target.agent_name 过短: {agent_name!r}"
    if agent_name.lower() in {"unknown", "test", "demo", "sample"}:
        return False, f"target.agent_name 为占位值: {agent_name!r}"
    if not re.fullmatch(r"[A-Za-z0-9._-]+", agent_name):
        return False, f"target.agent_name 含非法字符: {agent_name!r}"
    return True, ""


def _process_request(req_file: Path, engine: Optional[PathologyEngine]) -> Optional[Dict[str, Any]]:
    """处理单个体检预约单（病理科诊断）"""
    try:
        request = json.loads(req_file.read_text(encoding="utf-8"))
        target = request.get("target", {}) or {}
        if not isinstance(target, dict):
            target = {}
        agent_name = str(target.get("agent_name", "unknown"))
        recursion_depth = int(request.get("recursion_depth", 0) or 0)

        print(f"[Clinic] 开始诊断: {agent_name}")

        # 准备 Agent 信息
        capabilities = target.get("capabilities", []) or []
        if not isinstance(capabilities, list):
            capabilities = [str(capabilities)]
        agent_info = {
            "agent_name": agent_name,
            "agent_path": target.get("agent_path") or target.get("source_dir") or "",
            "domain": str(target.get("domain", "unknown")),
            "capabilities": capabilities,
        }

        # 如果有诊断引擎，使用真正的三 LLM 诊断
        if engine:
            raw_code = request.get("code_content")
            code_content = str(raw_code) if raw_code else None
            diagnosis_result = engine.diagnose(agent_info, code_content=code_content)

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
                "cost_cny": diagnosis_result.get("total_cost_cny", 0),
                "findings": diagnosis_result.get("findings", []),
                "suggested_fix": diagnosis_result.get("suggested_fix"),
                "agent_path": agent_info.get("agent_path", ""),
                "recursion_depth": recursion_depth,
                "request_origin": {
                    "request_type": request.get("request_type"),
                    "trigger_source": request.get("trigger_source"),
                    "evidence": request.get("evidence"),
                },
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
                "requires_human_review": False,
                "recursion_depth": recursion_depth,
            }

        return diagnosis

    except Exception as e:
        print(f"[Clinic] 处理失败: {req_file.name} - {e}")
        return None


def _select_prescription(diagnosis: Dict[str, Any]) -> str:
    """按诊断书字段选择处方；未知组合一律转人工。"""
    verdict = str(diagnosis.get("overall_verdict", ""))
    hint = diagnosis.get("prescription_hint")
    prescription = "D_human"
    if verdict == "clean":
        prescription = "A_pass"
    elif verdict == "confirmed" and hint == "security_breach":
        prescription = "C_block"
    elif verdict in ("confirmed", "suspected") and hint == "auto_fixable":
        prescription = "B_auto_fix"
    if diagnosis.get("requires_human_review"):
        # 2026-12-01 规则细化：仲裁器对 B_auto_fix 恒置 requires_human_review=True，
        # 无差别降级会让低风险 JSON 备注类修复永远到不了执行点（DS-007/008/009 全
        # D_human 的根因）。低风险白名单通过时保留 B_auto_fix，由后续二次诊断把关；
        # 非低风险 / A_pass 复核标记仍降级 D_human。开关可一键回退旧行为。
        if prescription == "B_auto_fix" and ALLOW_LOW_RISK_B and _b_is_low_risk(diagnosis)[0]:
            return "B_auto_fix"
        if prescription in ("A_pass", "B_auto_fix"):
            return "D_human"
    return prescription


def _validate_diagnosis_doc(diagnosis: Dict[str, Any]) -> Tuple[bool, str]:
    """治疗科预检：只做 Schema 字段校验，不做诊断。"""
    if not isinstance(diagnosis, dict):
        return False, "诊断书不是 JSON 对象"
    required = ("diagnosis_id", "timestamp", "patient", "tribunal",
                "findings", "overall_verdict", "prescription_hint")
    missing = [key for key in required if key not in diagnosis]
    if missing:
        return False, f"缺少字段: {', '.join(missing)}"
    if not str(diagnosis.get("diagnosis_id") or "").strip():
        return False, "diagnosis_id 为空"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}",
                        str(diagnosis.get("diagnosis_id"))):
        return False, "diagnosis_id 含非法字符"
    if not str(diagnosis.get("patient") or "").strip():
        return False, "patient 为空"
    if not isinstance(diagnosis.get("tribunal"), dict):
        return False, "tribunal 必须是对象"
    if not isinstance(diagnosis.get("findings"), list):
        return False, "findings 必须是数组"
    if diagnosis.get("overall_verdict") not in {"clean", "confirmed", "suspected", "conflicted"}:
        return False, f"overall_verdict 非法: {diagnosis.get('overall_verdict')}"
    if diagnosis.get("prescription_hint") not in {
            None, "auto_fixable", "config_issue", "security_breach",
            "orphan_code", "human_required"}:
        return False, f"prescription_hint 非法: {diagnosis.get('prescription_hint')}"
    return True, ""


def _failed_treatment(diagnosis: Dict[str, Any], reason: str,
                      prescription_type: str = "D_human") -> Dict[str, Any]:
    diagnosis_id = str(diagnosis.get("diagnosis_id") or "DS-UNKNOWN")
    if prescription_type not in {"A_pass", "B_auto_fix", "C_block", "D_human"}:
        prescription_type = "D_human"
    return {
        "treatment_id": f"TL-{diagnosis_id}",
        "diagnosis_id": diagnosis_id,
        "prescription_type": prescription_type,
        "execution_status": "failed",
        "patient": str(diagnosis.get("patient") or "unknown"),
        "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "details": {"action": "aborted", "error": reason},
    }


def _b_is_low_risk(diagnosis: Dict[str, Any]) -> Tuple[bool, str]:
    """B_auto_fix 低风险白名单：仅 JSON 配置、≤10 条 patch、无安全/critical。"""
    findings = [f for f in (diagnosis.get("findings") or []) if isinstance(f, dict)]
    for finding in findings:
        if str(finding.get("severity", "")).lower() == "critical":
            return False, "存在 critical finding"
        if str(finding.get("category", "")) == "security":
            return False, "存在 security finding"
    fixable = [f for f in findings if f.get("target_file")]
    if not fixable:
        return False, "没有可定位到文件的修复项"
    total_ops = 0
    for finding in fixable:
        target = str(finding.get("target_file"))
        if not target.endswith(".json"):
            return False, f"目标非 JSON 配置: {target}"
        fix = finding.get("suggested_fix") or diagnosis.get("suggested_fix")
        patch = fix.get("patch") if isinstance(fix, dict) else None
        if not isinstance(patch, list) or not patch:
            return False, f"缺少可执行 patch: {target}"
        total_ops += len(patch)
    if total_ops > LOW_RISK_MAX_PATCH_OPS:
        return False, f"patch 操作数 {total_ops} 超过上限 {LOW_RISK_MAX_PATCH_OPS}"
    return True, ""


def _origin_is_active_repair(diagnosis: Dict[str, Any]) -> bool:
    """仅巡检来源且目标为 active 的病例允许 D 隔离。"""
    origin = diagnosis.get("request_origin") or {}
    evidence = origin.get("evidence") or {}
    return (str(origin.get("request_type")) == "repair_request"
            and str(evidence.get("registry_status")) == "active")


def _log_only_degradation(diagnosis: Dict[str, Any]) -> bool:
    """巡检证据只有 log 失败时视为日志卫生问题，不做隔离。"""
    origin = diagnosis.get("request_origin") or {}
    checks = (origin.get("evidence") or {}).get("checks") or []
    fails = [c for c in checks
             if isinstance(c, dict) and str(c.get("status")) in ("fail", "error")]
    return bool(fails) and all(str(c.get("check")) == "log" for c in fails)


def _secondary_diagnosis(treatment: Dict[str, Any], repo_path: Path) -> bool:
    """B 修复分支二次诊断：变更文件重跑三家审计 + 仓库测试。"""
    details = treatment.get("details") or {}
    diagnosis_id = str(treatment.get("diagnosis_id") or "")
    branch = str(details.get("branch") or f"fix/{diagnosis_id}")
    try:
        import subprocess
        diff = subprocess.run(
            ["git", "diff", "--name-only", f"main...{branch}"],
            cwd=repo_path, capture_output=True, text=True, timeout=30,
        )
        if diff.returncode != 0:
            return False
        changed = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
        if not changed:
            return False
        engine = PathologyEngine()
        for rel in changed:
            target = (repo_path / rel).resolve()
            try:
                target.relative_to(repo_path.resolve())
            except ValueError:
                return False
            if not target.is_file():
                continue
            code = target.read_text(encoding="utf-8", errors="replace")
            result = engine.diagnose({
                "agent_name": repo_path.name,
                "agent_path": str(repo_path),
                "domain": "sandbox",
                "capabilities": ["test"],
            }, code_content=code)
            if result.get("requires_human_review"):
                return False
            if result.get("prescriptions") != ["A_pass"]:
                return False
        if (repo_path / "tests").is_dir():
            tests = subprocess.run(
                [sys.executable, "-m", "pytest", "-q"],
                cwd=repo_path, capture_output=True, text=True, timeout=600,
            )
            if tests.returncode != 0:
                return False
        return True
    except Exception:  # noqa: BLE001 - 二次诊断异常按不通过处理
        return False


def _execute_treatment(
    diagnosis: Dict[str, Any],
    *,
    dry_run: bool = True,
    repo_path: Optional[Path] = None,
    allowed_prescriptions: Optional[Any] = None,
    tribunal_reports: Optional[List[Dict[str, Any]]] = None,
    hub_status_func: Optional[Callable[..., Dict[str, Any]]] = None,
    secondary_diagnosis: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    """执行治疗处方；默认 dry-run，显式关闭后才产生副作用。"""
    valid, reason = _validate_diagnosis_doc(diagnosis)
    if not valid:
        log = _failed_treatment(diagnosis, reason)
        try:
            from therapy.executor.alert_channel import self_destruct_alert
            log["details"]["self_destruct"] = self_destruct_alert(reason)
        except Exception as exc:  # noqa: BLE001 - 自爆告警失败不得掩盖原始错误
            log["details"]["self_destruct_error"] = f"{type(exc).__name__}: {exc}"
        return log

    recursion_depth = int(diagnosis.get("recursion_depth", 0) or 0)
    if recursion_depth > 2:
        return _failed_treatment(
            diagnosis,
            f"recursion_depth={recursion_depth} 超过上限 2",
        )

    prescription = _select_prescription(diagnosis)
    patient = str(diagnosis.get("patient") or "unknown")
    diagnosis_id = str(diagnosis.get("diagnosis_id"))
    allowed = (EXECUTABLE_PRESCRIPTIONS if allowed_prescriptions is None
               else frozenset(allowed_prescriptions))
    if prescription == "D_human" and ALLOW_D_FOR_ACTIVE and _origin_is_active_repair(diagnosis):
        allowed = frozenset(set(allowed) | {"D_human"})
    # 2026-12-01 策略细化：低风险 B_auto_fix 动态纳入本次允许集合。
    # 二次诊断（改动文件三审全 A_pass + pytest 全绿）仍是硬闸门，不过则回滚。
    if (prescription == "B_auto_fix" and ALLOW_LOW_RISK_B
            and _b_is_low_risk(diagnosis)[0]):
        allowed = frozenset(set(allowed) | {"B_auto_fix"})

    if dry_run:
        return {
            "treatment_id": f"TL-{diagnosis_id}",
            "diagnosis_id": diagnosis_id,
            "prescription_type": prescription,
            "execution_status": "skipped_dry_run",
            "patient": patient,
            "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
            "details": {
                "action": "dry_run",
                "prescription": prescription,
                "message": "dry-run：未修改 Agent，未更新 Hub 状态",
            },
        }

    origin = diagnosis.get("request_origin") or {}
    evidence = origin.get("evidence") or {}
    if (str(origin.get("request_type")) == "repair_request"
            and str(evidence.get("registry_status") or "active") != "active"):
        # 全域名册演练：standby/orphan 只出诊断，不改健康状态，避免污染生产状态机
        return {
            "treatment_id": f"TL-{diagnosis_id}",
            "diagnosis_id": diagnosis_id,
            "prescription_type": prescription,
            "execution_status": "skipped_policy",
            "patient": patient,
            "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
            "details": {
                "action": "policy_skip",
                "prescription": prescription,
                "reason": "non_active_agent",
                "registry_status": evidence.get("registry_status"),
                "message": "非 active Agent 仅诊断，不改健康状态",
            },
        }

    if (prescription == "D_human" and _origin_is_active_repair(diagnosis)
            and _log_only_degradation(diagnosis)):
        return {
            "treatment_id": f"TL-{diagnosis_id}",
            "diagnosis_id": diagnosis_id,
            "prescription_type": prescription,
            "execution_status": "skipped_policy",
            "patient": patient,
            "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
            "details": {
                "action": "policy_skip",
                "prescription": prescription,
                "reason": "log_only_degradation",
                "message": "仅日志类异常，保持告警与人工处置，不隔离调度",
            },
        }

    if prescription not in allowed:
        return {
            "treatment_id": f"TL-{diagnosis_id}",
            "diagnosis_id": diagnosis_id,
            "prescription_type": prescription,
            "execution_status": "skipped_policy",
            "patient": patient,
            "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
            "details": {
                "action": "policy_skip",
                "prescription": prescription,
                "allowed_prescriptions": sorted(allowed),
                "message": "该处方不在自动执行白名单内，保留诊断书待人工处置",
            },
        }

    try:
        if prescription == "A_pass":
            from therapy.prescriptions.A_pass import execute as execute_a
            treatment = execute_a(diagnosis)
        elif prescription == "C_block":
            from therapy.prescriptions.C_block import execute as execute_c
            treatment = execute_c(diagnosis)
        elif prescription == "D_human":
            from therapy.prescriptions.D_human import execute as execute_d
            treatment = execute_d(
                diagnosis,
                tribunal_reports or [diagnosis.get("tribunal", {})],
            )
        else:
            from therapy.prescriptions.B_auto_fix import execute as execute_b
            low_risk, risk_reason = _b_is_low_risk(diagnosis)
            if not low_risk:
                return {
                    "treatment_id": f"TL-{diagnosis_id}",
                    "diagnosis_id": diagnosis_id,
                    "prescription_type": "D_human",
                    "execution_status": "skipped_policy",
                    "patient": patient,
                    "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
                    "details": {
                        "action": "policy_skip",
                        "original_prescription": "B_auto_fix",
                        "reason": risk_reason,
                        "message": "B_auto_fix 未通过低风险白名单，转人工",
                    },
                }
            if repo_path is None and diagnosis.get("agent_path"):
                repo_path = Path(str(diagnosis["agent_path"]))
            if repo_path is not None:
                try:
                    repo_path = repo_path.resolve()
                    repo_path.relative_to(Path(r"D:\AKO").resolve())
                except (OSError, ValueError):
                    return _failed_treatment(
                        diagnosis,
                        "B_auto_fix 的 repo_path 必须位于 D:\\AKO 内",
                    )
            if repo_path is None or not repo_path.is_dir() or not (repo_path / ".git").exists():
                return _failed_treatment(
                    diagnosis,
                    "B_auto_fix 需要 D:\\AKO 内有效的 Git 仓库（agent_path 缺失或不是 Git 仓库）",
                )
            treatment = execute_b(diagnosis, repo_path)

        details = treatment.get("details")
        if not isinstance(details, dict):
            details = {"message": str(details) if details else ""}
            treatment["details"] = details

        if prescription in ("A_pass", "C_block", "D_human"):
            if hub_status_func is None:
                from therapy.executor.hub_status import update_health_status
                hub_status_func = update_health_status
            status = {
                "A_pass": "healthy",
                "C_block": "blocked",
                "D_human": "quarantine",
            }[prescription]
            defer_healthy = (prescription == "A_pass"
                             and str(origin.get("request_type")) == "repair_request")
            if defer_healthy:
                # 巡检病单：代码干净不等于服务已恢复，等下一次巡回复测确认
                details["hub_status"] = {
                    "deferred": True,
                    "reason": "patrol_recheck_required",
                    "patrol_id": (origin.get("evidence") or {}).get("patrol_id"),
                }
            else:
                hub_record = hub_status_func(
                    patient,
                    diagnosis_id,
                    status,
                    diagnosis_ref=f"clinic:{diagnosis_id}",
                    outbox_dir=TREATMENT_LOG_DIR.parent / "health_status",
                )
                details["hub_status"] = hub_record
                if not hub_record.get("delivered"):
                    treatment["execution_status"] = "failed"
                    details["hub_error"] = hub_record.get("error", "Hub 状态更新失败")

        if (prescription in ("C_block", "D_human")
                and treatment.get("execution_status") == "executed"):
            try:
                from therapy.executor.alert_channel import (
                    append_review_entry,
                    send_treatment_alert,
                )
                summary = (f"{prescription}: "
                           f"{len(diagnosis.get('findings') or [])} findings")
                prefix = ("[DRILL][AKO-CLINIC]"
                          if "DRILL" in str(diagnosis_id).upper()
                          else "[AKO-CLINIC]")
                details["notification"] = send_treatment_alert(
                    patient, prescription, diagnosis_id, summary,
                    subject_prefix=prefix)
                details["review_queue"] = append_review_entry(
                    patient, prescription, diagnosis_id, summary)
            except Exception as exc:  # noqa: BLE001 - 通知失败不得回滚处方
                details["notification_error"] = f"{type(exc).__name__}: {exc}"

        if prescription == "B_auto_fix" and treatment.get("execution_status") == "pending_secondary":
            branch = f"fix/{diagnosis_id}"
            if secondary_diagnosis is None:
                details["secondary_diagnosis"] = "pending"
            else:
                try:
                    approved = bool(secondary_diagnosis(treatment, repo_path))
                except Exception as exc:  # noqa: BLE001 - 二次诊断失败按不通过处理
                    approved = False
                    details["secondary_error"] = f"{type(exc).__name__}: {exc}"
                if approved:
                    from therapy.executor.git_ops import delete_branch, merge_to_main
                    details["merge_commit"] = merge_to_main(repo_path, branch)
                    details["branch_cleanup"] = (
                        "deleted" if delete_branch(repo_path, branch) else "failed"
                    )
                    treatment["execution_status"] = "executed"
                else:
                    from therapy.executor.git_ops import delete_branch
                    details["branch_cleanup"] = (
                        "deleted" if delete_branch(repo_path, branch) else "failed"
                    )
                    treatment["execution_status"] = "rolled_back"
        return treatment
    except Exception as exc:  # noqa: BLE001 - 治疗失败必须落日志，不得中断整批
        return _failed_treatment(diagnosis, f"{type(exc).__name__}: {exc}", prescription)


def run_clinic_cycle(
    *,
    execute_treatment: bool = False,
    secondary_diagnosis: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
    heartbeat_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """执行一次完整的诊疗周期；治疗默认 dry-run。"""
    logger = _setup_logging()
    if secondary_diagnosis is None:
        secondary_diagnosis = _secondary_diagnosis
    date_str = datetime.now().strftime("%Y%m%d")

    # 初始化诊断引擎
    engine = PathologyEngine()

    # 1. 扫描 inbox（单周期限流，防止批量 REQ 放大 LLM 成本）
    all_requests = _scan_inbox()
    requests = all_requests[:MAX_REQUESTS_PER_CYCLE]
    if len(all_requests) > MAX_REQUESTS_PER_CYCLE:
        logger.warning("Inbox 超过单周期上限：%d > %d，剩余留待下周期",
                       len(all_requests), MAX_REQUESTS_PER_CYCLE)
    print(f"[Clinic] 发现 {len(requests)} 份预约单")
    logger.info("Clinic 周期开始：发现 %d 份预约单", len(requests))

    # 2. 病理科诊断
    diagnoses = []
    diagnosis_docs = []
    rejected: List[Dict[str, str]] = []
    valid_requests: List[Path] = []
    for req_file in requests:
        try:
            payload = json.loads(req_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            reason = f"预约单不可读: {type(exc).__name__}"
        else:
            ok, reason = _validate_request(payload)
            if ok:
                valid_requests.append(req_file)
                continue
        _reject_request(req_file, reason)
        rejected.append({"file": req_file.name, "reason": reason})
        logger.warning("拒绝预约单 %s: %s", req_file.name, reason)

    for req_file in valid_requests:
        diagnosis = _process_request(req_file, engine)
        if diagnosis:
            diagnoses.append(diagnosis)

            # 写入诊断书到 diagnosis_queue (Schema v1.1 格式)
            ds_doc = _build_diagnosis_doc(diagnosis)
            ds_file = DIAGNOSIS_QUEUE_DIR / f"{diagnosis['diagnosis_id']}.json"
            ds_file.write_text(json.dumps(ds_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            diagnosis_docs.append(ds_doc)
            print(f"[Clinic] 诊断书已生成: {diagnosis['diagnosis_id']}")
            logger.info("诊断书已生成: %s", diagnosis["diagnosis_id"])

    # 3. 治疗科执行
    treatments = []
    for ds_doc in diagnosis_docs:
        treatment = _execute_treatment(
            ds_doc,
            dry_run=not execute_treatment,
            secondary_diagnosis=secondary_diagnosis,
        )
        treatments.append(treatment)

        # 写入治疗日志到 treatment_log (Schema v1.1 格式)
        tl_doc = _build_treatment_doc(treatment)
        tl_file = TREATMENT_LOG_DIR / f"{treatment['treatment_id']}.json"
        tl_file.write_text(json.dumps(tl_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[Clinic] 治疗日志已生成: {treatment['treatment_id']}")
        logger.info("治疗日志已生成: %s status=%s", treatment["treatment_id"],
                    tl_doc["execution_status"])

    # 4. 清理已处理的预约单
    for req_file in valid_requests:
        _archive_request(req_file)

    diagnosis_error_count = sum(
        1 for doc in diagnosis_docs
        if doc.get("tribunal") and all(
            item.get("verdict") == "error" for item in doc["tribunal"].values()
        )
    )
    treatment_failure_count = sum(
        1 for treatment in treatments
        if treatment.get("execution_status") == "failed"
    )
    summary = {
        "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "agent_id": "AKO_clinic_agent",
        "version": "1.1",
        "requests_processed": len(valid_requests),
        "requests_rejected": len(rejected),
        "rejected_reasons": rejected,
        "diagnoses_generated": len(diagnoses),
        "treatments_executed": len(treatments),
        "diagnosis_error_count": diagnosis_error_count,
        "treatment_failure_count": treatment_failure_count,
        "inbox_backlog": len(_scan_inbox()),
        "diagnosis_queue_depth": _count_real_diagnosis_docs(),
        "treatment_mode": "execute" if execute_treatment else "dry_run",
        "total_cost_cny": engine.daily_cost
    }
    logger.info("Clinic 周期结束: requests=%d diagnoses=%d treatments=%d mode=%s",
                summary["requests_processed"], summary["diagnoses_generated"],
                summary["treatments_executed"], summary["treatment_mode"])
    if heartbeat_client is not None:
        try:
            heartbeat_client.report_task(
                task_id=f"clinic_cycle_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                status="completed",
                meta={
                    "requests_processed": summary["requests_processed"],
                    "diagnoses_generated": summary["diagnoses_generated"],
                    "treatments_executed": summary["treatments_executed"],
                    "treatment_mode": summary["treatment_mode"],
                },
            )
        except Exception as exc:  # noqa: BLE001 - 心跳上报失败不得阻断诊疗
            logger.warning("Clinic 心跳任务上报失败: %s", exc)

    return summary


def _count_real_diagnosis_docs() -> int:
    """统计正式诊断书数量，排除 is_selftest 标记的自测单（2026-12-01）。

    容错：损坏/不可读的诊断书按正式单计入，避免漏报积压。
    """
    count = 0
    for path in DIAGNOSIS_QUEUE_DIR.glob("DS-*.json"):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if doc.get("is_selftest"):
                continue
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
        count += 1
    return count


def _write_metrics(summary: Dict[str, Any]) -> None:
    """把每周期指标追加到 logs/clinic_metrics.jsonl。"""
    path = LOG_DIR / "clinic_metrics.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(summary, ensure_ascii=False) + "\n")


def daemon_loop(execute_treatment: bool = False,
                heartbeat_client: Optional[Any] = None,
                lock_path: Optional[Path] = None):
    """守护进程主循环；默认只生成 dry-run 治疗日志。"""
    logger = _setup_logging()

    lock = SingleInstanceLock(lock_path)
    if not lock.acquire():
        holder = lock.holder_pid()
        message = (f"检测到已有 Clinic 实例（pid={holder or '未知'}）持有 "
                   f"{lock.path}，本次启动退出，避免双实例消费 inbox")
        print(f"[Clinic] {message}")
        logger.error(message)
        return 2

    print(f"[Clinic] 守护进程启动 (pid={os.getpid()})")
    logger.info("Clinic 守护进程启动 pid=%s", os.getpid())

    own_heartbeat: Optional[Any] = None
    if heartbeat_client is None:
        heartbeat_client = _create_heartbeat_client()
        if heartbeat_client is not None:
            heartbeat_client.start()
            own_heartbeat = heartbeat_client
            logger.info("Clinic Hub 心跳已启动: %s", HUB_HEARTBEAT_URL)

    # 确保目录存在
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    DIAGNOSIS_QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    TREATMENT_LOG_DIR.mkdir(parents=True, exist_ok=True)

    heartbeat_interval = 30  # 心跳间隔（秒）
    last_heartbeat = 0.0
    last_idle_log = 0.0
    running = True

    # 信号处理：优雅退出
    def _shutdown(signum, frame):
        nonlocal running
        print(f"[Clinic] 收到信号 {signum}，正在退出...")
        running = False
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        while running:
            try:
                now = time.time()

                # 每 30 秒检查一次 inbox
                if now - last_heartbeat >= heartbeat_interval:
                    requests = _scan_inbox()
                    if requests:
                        print(f"[Clinic] 发现 {len(requests)} 份预约单，开始诊疗...")
                        summary = run_clinic_cycle(
                            execute_treatment=execute_treatment,
                            heartbeat_client=heartbeat_client,
                        )
                        print(f"[Clinic] 诊疗完成: 诊断{summary['diagnoses_generated']}份, 治疗{summary['treatments_executed']}次")
                        try:
                            _write_metrics(summary)
                        except OSError as exc:
                            logger.warning("Clinic 指标写入失败: %s", exc)
                    last_heartbeat = now
                    if now - last_idle_log >= 600:
                        logger.info("Clinic 值守心跳 pid=%s", os.getpid())
                        last_idle_log = now

                time.sleep(1)

            except KeyboardInterrupt:
                print("[Clinic] 键盘中断，退出")
                running = False
                break
            except Exception as e:
                print(f"[Clinic] 循环异常: {e}")
                time.sleep(5)
    finally:
        lock.release()
        if own_heartbeat is not None:
            own_heartbeat.stop()
            logger.info("Clinic Hub 心跳已停止")
        print("[Clinic] 守护进程已退出")
        logger.info("Clinic 守护进程退出 pid=%s", os.getpid())
    return 0


def main():
    logger = _setup_logging()
    parser = argparse.ArgumentParser(description="AKO_clinic_agent 守护进程")
    parser.add_argument("--mode", default="daemon", choices=["daemon", "once"],
                        help="运行模式: daemon (守护进程) / once (单次诊疗)")
    parser.add_argument("--execute-treatment", action="store_true",
                        help="显式执行真实处方（仅限沙箱；默认 dry-run）")
    args = parser.parse_args()

    if args.mode == "once":
        heartbeat_client = _create_heartbeat_client()
        if heartbeat_client is not None:
            heartbeat_client.start()
            logger.info("Clinic Hub 心跳已启动: %s", HUB_HEARTBEAT_URL)
        try:
            result = run_clinic_cycle(
                execute_treatment=args.execute_treatment,
                heartbeat_client=heartbeat_client,
            )
            try:
                _write_metrics(result)
            except OSError as exc:
                logger.warning("Clinic 指标写入失败: %s", exc)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        finally:
            if heartbeat_client is not None:
                heartbeat_client.stop()
                logger.info("Clinic Hub 心跳已停止")
        return
    raise SystemExit(daemon_loop(execute_treatment=args.execute_treatment))


if __name__ == "__main__":
    main()
