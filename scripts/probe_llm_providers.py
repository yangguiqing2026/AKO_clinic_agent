# -*- coding: utf-8 -*-
"""真实 LLM 连通性探针：逐家调用审计员并落盘结果（不记录 Key）。"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

SOURCE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SOURCE_DIR))

try:  # Windows 控制台默认 GBK，¥ 等字符会导致 print 崩溃
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, OSError):
    pass

from pathology.engine.diagnosis_engine import PathologyEngine  # noqa: E402

SAMPLE_CODE = (
    '"""探针样例：最小 Agent。"""\n'
    "def main() -> None:\n"
    '    print("probe")\n'
)


def main() -> int:
    engine = PathologyEngine()
    agent_info: Dict[str, Any] = {
        "agent_name": "AKO_probe_sample",
        "domain": "sandbox",
        "capabilities": ["probe"],
        "code_source": "probe.sample",
    }

    report: Dict[str, Any] = {
        "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "proxy_mode": "direct" if not engine._session.trust_env else "environment",
        "providers": {},
    }
    for auditor_key, cfg in (engine.config.get("llm_registry") or {}).items():
        result = engine._call_llm(auditor_key, SAMPLE_CODE, agent_info)
        report["providers"][auditor_key] = {
            "provider": cfg.get("provider"),
            "model": cfg.get("model"),
            "endpoint": cfg.get("endpoint"),
            "result": result.get("result"),
            "notes": result.get("notes"),
            "status_code": result.get("status_code"),
            "elapsed_seconds": result.get("elapsed_seconds"),
            "tokens": result.get("tokens"),
            "cost_cny": result.get("cost_cny"),
            "verdict": engine._auditor_verdict(result),
        }
        print(f"{auditor_key}: {result.get('result')} "
              f"({cfg.get('provider')} {cfg.get('model')}) - {result.get('notes')}")

    report["total_cost_cny"] = engine.daily_cost
    out_dir = SOURCE_DIR / "logs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"clinic_llm_probe_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告: {out_file}")

    failed = [k for k, v in report["providers"].items() if v["result"] != "success"]

    # latest 快照（固定文件名）：巡检/值守一眼看到最新探活状态，
    # 避免带时间戳的明细报告需要翻找（2026-12-01 起挂每日计划任务配套）。
    latest = dict(report)
    latest["probe_status"] = "FAIL" if failed else "OK"
    latest["failed_auditors"] = failed
    latest["source_report"] = out_file.name
    (out_dir / "clinic_llm_probe_latest.json").write_text(
        json.dumps(latest, ensure_ascii=False, indent=2), encoding="utf-8")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
