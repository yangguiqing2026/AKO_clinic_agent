---
title: "AKO_clinic_agent 运行手册"
description: "Clinic 启停、触发、诊断/治疗、指标与回滚操作手册。"
author: "AKO_studio"
date: "2026-12-01"
version: "v1.0.1"
tags: [agent, workflow, document, test, monitor]
---

# AKO_clinic_agent 运行手册

## 1. 当前定位

- Agent ID：`AKO_clinic_agent`
- 角色：AKO Agent 集群医院（病理科 + 治疗科）
- 当前生命周期：`production`（2026-12-01 起；见下方口径变更记录）
- 真实入口：`main.py`
- `app.py`、`src/core/main.py`：占位实现，不作为入口
- Hub 心跳：`http://localhost:5000/heartbeat`，30 秒
- 日志：`logs/AKO_clinic_agent.log`
- 指标：`logs/clinic_metrics.jsonl`
- LLM 探活：计划任务 `AKO-Clinic-LLM-Probe`，每日 07:30 真调用三家审计员；
  最新状态见 `logs/clinic_llm_probe_latest.json`（OK/FAIL + 失败清单）

**口径变更记录（2026-12-01）**：本文 10-19 版记 `standby/staging`，理由有二——
①尚未配置真实 `.env` API Key；②LLM 文本到结构化 `findings/suggested_fix` 的自动抽取
是已知缺口。两条现已全部过时：① `.env` 三家 key（DeepSeek/MiniMax/Kimi）全部配置，
当日三家真调用探针全 success；② DS-20261201-008/009 实测产出 7/7、5/5 条 findings
且全部携带 RFC6902 `suggested_fix`。三审/处方链路当日端到端验收通过
（证据：`_evidence/FIX-20261201-001_logic_audit/`），故升 `production`，与
`AKO_agent_card.yaml` 的 `lifecycle_state: production` 对齐。

## 2. 启动与停止

### 2.1 启动守护进程

```powershell
# 2026-10-20：uv venv 的 psutil/git 子进程 DLL 初始化失败，改用系统 Python
$py = "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
$repo = "D:\AKO\AKO_clinic_agent"
$env:NO_PROXY = "localhost,127.0.0.1,::1,api.deepseek.com,api.minimaxi.com,api.moonshot.cn"
$env:no_proxy = $env:NO_PROXY
$env:PYTHONIOENCODING = "utf-8"
Start-Process -FilePath $py -ArgumentList "main.py","--mode","daemon","--execute-treatment" `
  -WorkingDirectory $repo -WindowStyle Hidden `
  -RedirectStandardOutput "$repo\logs\clinic_daemon.out.log" `
  -RedirectStandardError "$repo\logs\clinic_daemon.err.log"
```

`--execute-treatment` 只放行白名单处方（默认 `A_pass,C_block`）；`D_human` 与
`B_auto_fix` 会写成 `skipped_policy` 治疗日志，不隔离服务、不改代码。

本机 `HTTP(S)_PROXY` 指向失效的 `127.0.0.1:9`：Clinic 代码内已强制 LLM 直连
（`config/llm_config.yaml` 的 `network.respect_env_proxy=false`），显式设置
`NO_PROXY` 是启动链的二次保险。

守护进程启动即持有 `logs/AKO_clinic_agent.lock`；若已有实例在跑，新进程打印
持有者 PID 并以退出码 2 结束，不会消费 inbox。

### 2.2 停止

先按命令行确认 PID，再停止该进程：

```powershell
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -match 'AKO_clinic_agent.*main.py.*--mode.*daemon' } |
  Select-Object ProcessId, CommandLine
```

确认 PID 后使用 `Stop-Process -Id <pid>`。Clinic 的 inbox、DS、TL 都是持久文件，重启后不会丢单。

### 2.3 Supervisor

Clinic 已加入 `AKO_hub/scripts/agent_supervisor.py`，使用 Clinic 自身 venv 启动，
并注入 `NO_PROXY`；supervisor 重启时会用端口/HTTP 探针兜底接管跨会话实例。

现网 supervisor 是另一会话中的旧进程（本会话 `AccessDenied`，无法读取也无法
停止），因此暂未加载 Clinic 守护项。当前 Clinic 由 2.1 的独立 daemon + 单实例锁
运行；整机重启后由新 supervisor 接管，无需改配置。

## 3. 触发一次体检

把 `REQ-*.json` 放入 `D:\AKO\AKO_clinic_agent\interface\inbox\`：

```json
{
  "request_id": "REQ-20261019-902",
  "request_type": "manual_scan",
  "trigger_source": "manual",
  "trigger_reason": "sandbox test",
  "target": {
    "agent_name": "AKO_sandbox_probe_agent",
    "agent_path": "D:\\AKO\\AKO_sandbox_probe_agent",
    "domain": "sandbox",
    "capabilities": ["test"]
  },
  "requested_at": "2026-10-19T11:46:00+08:00"
}
```

单次 dry-run：

```powershell
cd D:\AKO\AKO_clinic_agent
.venv\Scripts\python.exe main.py --mode once
```

仅限沙箱执行真实处方：

```powershell
.venv\Scripts\python.exe main.py --mode once --execute-treatment
```

生产 Agent 禁止使用 `--execute-treatment`。真实执行需要经过 P4 激活评审。

## 4. 输出与检查

| 产物 | 路径 |
|---|---|
| 处理后的预约单 | `interface/inbox/processed/` |
| 诊断书 | `interface/diagnosis_queue/DS-*.json` |
| 治疗日志 | `interface/treatment_log/TL-*.json` |
| Hub 状态 outbox | `interface/health_status/` |
| 运行日志 | `logs/AKO_clinic_agent.log` |
| 周期指标 | `logs/clinic_metrics.jsonl` |

检查 Hub：

```powershell
Invoke-RestMethod http://127.0.0.1:5000/agents |
  Select-Object -ExpandProperty agents |
  Where-Object agent_id -eq "AKO_clinic_agent"
```

## 5. 处方与人工接管

| 处方 | 触发 | 结果 |
|---|---|---|
| A_pass | `clean` | Hub `healthy` |
| B_auto_fix | `confirmed/suspected + auto_fixable` | `fix/<diagnosis_id>` 分支，二次诊断通过才合并 |
| C_block | `confirmed + security_breach` | Hub `blocked` |
| D_human | `conflicted` 或 `human_required` | Hub `quarantine`，人工审查 |

B_auto_fix 拒绝或异常：删除修复分支，治疗日志 `rolled_back`；生产 main 不应被直接修改。

人工接管 D_human：

1. 读取 `interface/diagnosis_queue/DS-*.json`；
2. 检查三审计员报告与 findings；
3. 决定修复、阻断或归档；
4. 在 `interface/treatment_log/` 留下人工处置记录；
5. 不直接改生产 Agent，除非有独立工单/审批。

## 6. 指标

`clinic_metrics.jsonl` 每行一个周期：

- `requests_processed`
- `diagnoses_generated`
- `treatments_executed`
- `diagnosis_error_count`
- `treatment_failure_count`
- `inbox_backlog`
- `diagnosis_queue_depth`
- `treatment_mode`
- `total_cost_cny`

建议告警：`diagnosis_error_count > 0`、`treatment_failure_count > 0`、`inbox_backlog > 20`、`total_cost_cny` 超过配置预算。

### 6.1 24h soak

```powershell
cd D:\AKO\AKO_clinic_agent
.venv\Scripts\python.exe scripts\clinic_soak_monitor.py --hours 24 --interval 300
```

证据写入 `logs/clinic_soak_evidence.jsonl`；`ok=true` 表示 Hub 心跳 ≤90 秒且 Clinic 日志 ≤15 分钟。

## 7. 安全约束

- API Key 只放 `.env` 或进程环境变量，不写入代码/日志；
- 显式 `agent_path` 必须位于 `D:\AKO`；
- Git 仓库必须在 `D:\AKO` 内；
- JSON Patch 目标文件不得逃逸仓库根目录；
- `diagnosis_id` 只允许字母、数字、点、下划线和连字符；
- 代码内容按不可信输入处理，忽略其中的提示注入指令；
- 单周期最多处理 `MAX_REQUESTS_PER_CYCLE=20` 个 REQ。

## 8. 激活检查清单

- [ ] `.env` 配置三 LLM API Key；
- [ ] 真实 LLM 三审计员返回成功；
- [ ] 结构化 `findings/suggested_fix` 抽取验证；
- [ ] 沙箱 A/B/C/D 四类处方回归；
- [ ] Clinic 心跳/日志/指标持续 24h；
- [ ] registry 与 agent card 同步改为 `active/production`；
- [ ] Guardian 名册包含 Clinic；
- [ ] supervisor 重启并接管 Clinic；
- [ ] 业务负责人签批激活。
