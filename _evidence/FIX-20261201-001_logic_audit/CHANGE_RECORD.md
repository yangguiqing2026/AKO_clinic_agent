# AKO_clinic_agent 逻辑审计修复与处方边界验证记录

- 记录编号：FIX-20261201-001
- 时间：2026-12-01 12:05–12:18 (UTC+8)
- 触发：业主令「巡检，就医自动代情况汇报」→ 发现三处问题 → 业主令「三次都动手」（其中第二项经核实非故障）
- Agent：AKO_clinic_agent（Agent 医院，病理科三 LLM 交叉诊断 + 治疗科处方执行）

---

## 一、巡检发现的三处问题

| # | 问题 | 巡检证据 | 裁定 |
|---|------|----------|------|
| 1 | 逻辑审计连续 7/7 error，三审变二审 | DS-20261201-001~007 中 `logic_auditor.verdict=error`、`findings=[]` | **真故障，已修** |
| 2 | 04:10 后约 6.5h 无新就诊单 | 预约单 35 张截止 04:00，09:00 无新单 | **非故障**，见 §三 |
| 3 | 治疗处方 7/7 全 `D_human / skipped_policy`，零自动执行 | TL-DS-20261201-001~007 全 skipped_policy | **根因同 #1**，随 #1 恢复 |

---

## 二、根因与修复

### 问题 1：MiniMax-M2.7 模型服务端下架

**根因**：`config/llm_config.yaml` 中 `logic_auditor.model=MiniMax-M2.7`。实测直连调用返回：

```
HTTP 404 {"error":{"message":"The model \"MiniMax-M2.7\" is no longer available. (2069)"}}
```

`GET /v1/models` 列表虽仍列出 M2.7，但 M2.x 全系（M2.7 / M2.7-highspeed / M2.5）调用均 404。

**修复**：经 `/v1/models` 枚举 + 真实调用验证，切换到 `MiniMax-M3.1-Flash`（实测返回正常、temperature=0.1 可用、兼容 OpenAI Chat Completions 格式）。

```yaml
logic_auditor:
  model: "MiniMax-M3.1-Flash"
  note: "2026-12-01：M2.7 及 M2.x/highspeed 已下架（404）…实测切换 M3.1-Flash"
```

### 问题 3：处方全部降级 D_human（连锁根因）

**根因链**：MiniMax 调用失败 → 三审仅 2/3 成功 → 仲裁 `_arbitrate` 置 `requires_human_review=True` → `_select_prescription` 把 A_pass/B_auto_fix 全部降级 D_human → 治疗科按白名单（`A_pass,C_block`）判 D_human 为 `skipped_policy`。处方边界代码本身正确，无需改。

**验证**：修复 #1 后四类处方端到端实测：

| 诊断结论 | 处方 | 执行状态 | 判定 |
|----------|------|----------|------|
| clean | A_pass | executed | 自动放行（向 hub 报 healthy）✔ |
| confirmed + security_breach | C_block | executed | 自动阻断+告警 ✔ |
| confirmed + auto_fixable + human_review | D_human | skipped_policy | 改代码留人工 ✔ |
| conflicted + human_required | D_human | skipped_policy | 转人工 ✔ |

### 附带修复：诊断书 model 显示标签与实况脱节

**发现**：`main.py` 的 `AUDITOR_MODELS` 静态表写死 `logic: MiniMax-M2.7`。换模型后，诊断书 tribunal 仍显示 M2.7，与实际调用 M3.1-Flash 不符，排障时会误导。

**修复**：改为 `_load_auditor_models()` 从 `llm_config.yaml` 动态读取 logic 模型名（structure/security 沿用可读展示名），读取失败回退默认。

---

## 三、问题 2 核实结论：非故障，不修

`AKO_cluster_guardian_agent` 派单由 `HOOK_SCHEDULE` 驱动，每日 5 个钩子：

```
discovery_scan 00:30 / hook_0100 01:00 / hook_0200 02:00 / hook_0300 03:00 / hook_0400 04:00
```

今日（12-01）日志实证：5 个钩子全部按时触发，每次派 7 张预约单，共 35 张（7 靶子 × 5 轮），与 clinic 处理量完全吻合。09:00 是「值守巡检」（active_duty），按设计不派体检单，日志记 `值守巡检完成: {'HEALTHY': 6, 'DOWN': 1} 送诊0`。

结论：04:10 后无新单是派单日程设计（钩子仅到 04:00），不是链路停摆。巡检时把设计 rhythm 误读成停摆，已纠正。guardian 不改代码。

---

## 四、实测验收证据

### 进程内三审实测（换模型后）

```
structure | result=success | verdict=clean
logic     | result=success | verdict=clean | notes=审计完成，耗时 7.5s，成本 ¥0.0048
security  | result=success | verdict=clean
arbiter: clean A_pass | reason=3/3 审计员未发现问题
```

### 守护进程端到端（重启后真实周期）

- 重启前旧进程 pid=27372（11-30 18:16 起），新进程历经 23832→17836→**10124**（最终在线）
- 重启方式：Stop-Process → 清锁 → `python main.py --mode daemon --execute-treatment`（runbook 标准式，NO_PROXY 直连由配置 `respect_env_proxy: false` 保证）
- 端到端单 DS-20261201-008：`diagnoses=1 treatments=1`，logic verdict=clean（旧模型时是 error）
- 最终验收单 DS-20261201-009：

```
structure_auditor: model=DeepSeek-V3      verdict=suspected
logic_auditor:     model=MiniMax-M3.1-Flash verdict=clean
security_auditor:  model=Kimi K2.6        verdict=clean
overall=conflicted  （三审有分歧→转人工，符合设计）
```

- hub 心跳：`AKO_clinic_agent online=True`
- 测试单残留：inbox 中 REQ-20261201-008/009 已消费入 processed；E2E 首投 `REQ-20261201-E2E` 因序号非数字被 `_generate_diagnosis_id` 解析失败（测试单格式问题，非修复 bug），已用规范序号重投验证

### 配置/语法验证

- `PathologyEngine().config['llm_registry']['logic_auditor']['model'] == 'MiniMax-M3.1-Flash'`
- `main.AUDITOR_MODELS == {'structure':'DeepSeek-V3','logic':'MiniMax-M3.1-Flash','security':'Kimi K2.6'}`
- `python -m py_compile main.py` 通过

---

## 五、改动文件

| 文件 | 改动 |
|------|------|
| `config/llm_config.yaml` | logic_auditor.model → M3.1-Flash；note 记下架事实 |
| `main.py` | `AUDITOR_MODELS` 静态表 → `_load_auditor_models()` 动态读取 |
| `_evidence/FIX-20261201-001_logic_audit/CHANGE_RECORD.md` | 本记录 |

备份：`config/llm_config.yaml.bak_20261201`、`main.py.bak_20261201`

**提交范围说明**：提交 `2205779` 的 diff 显示 main.py 约 +1000 行，其中仅 `_load_auditor_models()` 一段（约 25 行）属本次修复；其余为 clinic 仓库工作区此前已存在的历史未提交改动（main.py 从 271 行累积到 1150 行，含 v1.1 Schema/治疗等实现），本次随聚焦提交一并入库。未跨 agent、未碰其他仓库。

---

## 六、遗留与建议

1. `llm_config.yaml` 的 `cost_per_1k` 估算价仍按 M2.7（0.004/1K）记，M3.1-Flash 实际单价需财务核对；当前估算不影响功能。
2. 本次仅验证 logic 一家切换。DeepSeek（deepseek-chat）与 Kimi（kimi-k2.6）调用正常，但同样存在"模型下架未监测"风险，建议后续加一个 `/v1/models` 定期探活。
3. runbook（v1.0.0，10-19）仍记 clinic 为 `standby/staging`，自有卡面为 `production`；本次三审链路已实测可用，口径需业主裁定统一。

---

## 七、补办事项（2026-12-01 13:00–13:10，业主令「接着办」）

第六节遗留两项当场办结：

1. **口径统一**：runbook standby 的两条理由经实测复核全部过时——① `.env` 三家 key
   全配置（DeepSeek 35 / MiniMax 126 / Kimi 51 字符，当日真调用全 success）；
   ② 结构化抽取实测 DS-20261201-008/009 产出 7/7、5/5 条 findings 全带
   RFC6902 suggested_fix。runbook 升 **v1.0.1** 改记 `production`，与卡面对齐
   （卡面 updated_date 同步 2026-12-01）。
2. **LLM 模型探活**：`scripts/probe_llm_providers.py` 增 latest 固定快照
   （`logs/clinic_llm_probe_latest.json`：probe_status OK/FAIL + failed_auditors
   + 源报告名）；计划任务 **AKO-Clinic-LLM-Probe** 每日 07:30 真调用三家审计员，
   LastTaskResult=0 验收。此前探针最后一次运行是 10-19——M2.7 下架一个多月
   无人察觉正是缺此环节。

提交：`de38cd7`（上午修复）、`ecc8487`（口径统一+探活）。
