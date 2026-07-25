# AKO_clinic_agent 架构白皮书

**Agent 诊疗系统：病理科 + 治疗科**

---

| 项目 | 内容 |
|------|------|
| **作者** | AKO_studio |
| **版本** | v1.1 |
| **日期** | 2026-07-25 |
| **状态** | ✅ 已实施 |

---

## 一、定位与边界

AKO_clinic_agent 是 AKO Agent 集群的**医院**。内设病理科（三 LLM 交叉诊断）与治疗科（处方执行），两科物理隔离，诊断书传话。

| 模块 | 角色 | 核心职责 | 禁止事项 |
|------|------|----------|----------|
| **病理科** | 看病 | 三 LLM 交叉验证，输出诊断书 | 改代码、阻断调度、发告警 |
| **治疗科** | 抓药 | 读取诊断书，机械执行处方 | 自己诊断、自己出诊断书、跳过诊断书直接治疗 |

---

## 二、双科架构

```
AKO_clinic_agent/
├── .env.example                    # 三 LLM API Key 环境变量模板
├── .gitignore                      # 保护 .env 和运行时产物
├── config/
│   ├── llm_config.yaml             # 三 LLM API 端点与预算配置
│   ├── prescription_rules.yaml
│   └── arbiter_rules.json
├── pathology/                     # 病理科：三 LLM 交叉诊断
│   ├── prompts/
│   │   ├── auditor_structure.md   # LLM-A：结构审计员（DeepSeek）
│   │   ├── auditor_logic.md       # LLM-B：逻辑审计员（Qwen-plus / DashScope）
│   │   └── auditor_security.md    # LLM-C：安全审计员（Moonshot Kimi，替代 Claude）
│   └── engine/
│       └── .gitkeep               # AST 扫描、LLM 调用、仲裁
├── therapy/                       # 治疗科：处方执行
│   ├── prescriptions/
│   │   ├── A_pass.py              # 放行
│   │   ├── B_auto_fix.py          # 自动修复
│   │   ├── C_block.py             # 阻断告警
│   │   └── D_human.py             # 人工队列
│   └── executor/
│       ├── git_ops.py             # Git 分支操作
│       └── alert_channel.py       # 告警通道
└── interface/                     # 两科接口层（隔离墙）
    ├── inbox/                     # 接收 REQ
    ├── diagnosis_queue/           # 病理科输出 DS
    ├── treatment_log/             # 治疗科输出 TL
    └── schema/
        ├── diagnosis_schema.json
        └── treatment_log_schema.json
```

---

## 三、病理科：三 LLM 交叉验证

### 3.1 三 LLM 分工

| 审计员 | 模型 | 诊断维度 | 核心关注 |
|--------|------|----------|----------|
| **LLM-A 结构审计员** | DeepSeek-V3 | 代码架构与规范 | 函数拆分、模块边界、类型注解、接口契约、AKO 命名规范 |
| **LLM-B 逻辑审计员** | Qwen-plus（阿里云 DashScope） | 业务逻辑与流程 | 条件分支覆盖、边界情况、循环终止、状态机跳转、工作流自洽 |
| **LLM-C 安全审计员** | Moonshot Kimi（替代 Claude 3.5 Sonnet） | 安全与隐患 | 密钥硬编码、注入风险、路径遍历、竞态条件、资源泄漏、配置脱敏 |

**关键：三个模型必须用不同系统提示词，聚焦不同维度，否则交叉验证失去意义。**

### 3.2 渐进式诊断（分层降本）

**v1.1 修正：L2 轮询哨兵**

```
第一层：静态规则扫描（本地脚本，秒级）
    ↓ 通过
第二层：单 LLM 快速诊断（随机轮询 DeepSeek / Qwen-plus / Kimi，10 秒）
    ↓ 发现问题
第三层：三 LLM 交叉验证（DeepSeek + Qwen-plus + Kimi，30-60 秒）
    ↓ 冲突
第四层：人工裁决（推入 review_queue）
```

**v1.1 关键修正：** L2 不再固定 DeepSeek，改为随机轮询三位 LLM 中的任意一位。确保安全视角有概率覆盖，若 L2 发现疑似问题，再升级 L3。

### 3.3 诊断触发时机

1. **代码生成 Agent 输出新文件**（自动触发）
2. **Git push 前**（pre-commit 钩子触发增量诊断）
3. **每日凌晨 2:00**（全量扫描，AKO_cluster_guardian_agent 调度）
4. **人工指令**：`ako_hub diagnose <agent_name>`

### 3.4 诊断指纹缓存（v1.1 新增）

AKO_hub 引入 `diagnosis_fingerprint_cache`：

```yaml
fingerprint:
  hash_source: [git_commit, file_mtime, dependencies_hash]
  ttl_hours: 24
  action: "若指纹未变，Clinic 直接返回上次诊断书（带 stale 标签），跳过病理科"
```

**成本节省：** 未改动的 Agent 不再重复消耗三 LLM。

---

## 四、诊断书格式锁（diagnosis_schema.json）

病理科唯一合法输出物，多一个字段视为违规：

```json
{
  "$schema": "AKO_diagnosis_v1.1",
  "meta": {
    "author": "AKO_studio",
    "version": "1.1",
    "date": "2026-07-25"
  },
  "required_fields": [
    "diagnosis_id",
    "timestamp",
    "patient",
    "tribunal",
    "findings",
    "overall_verdict",
    "prescription_hint"
  ],
  "forbidden_fields": [
    "action",
    "execute",
    "fix_code",
    "block_agent",
    "alert_level"
  ],
  "verdict_enum": {
    "clean": "三 LLM 一致通过，零问题",
    "confirmed": "三 LLM 一致发现问题",
    "suspected": "2/3 发现问题，多数意见",
    "conflicted": "三 LLM 意见分歧，无法共识"
  },
  "hint_enum": {
    "auto_fixable": "有明确修复建议，可自动修复",
    "config_issue": "配置类问题，需人工确认",
    "security_breach": "安全问题，必须阻断",
    "orphan_code": "孤儿代码，建议归档",
    "human_required": "必须人工介入"
  },
  "finding_schema": {
    "required": [
      "finding_id",
      "severity",
      "category",
      "description",
      "confidence"
    ],
    "severity_enum": ["critical", "warning", "info"],
    "category_enum": ["structure", "logic", "security"]
  }
}
```

### 4.1 v1.1 关键修正：结构化补丁（RFC 6902）

**v1.1 强制要求：** `suggested_fix` 必须包含结构化补丁，而非自然语言描述。

```json
{
  "suggested_fix": {
    "format": "json_patch_rfc6902",
    "patch": [
      {"op": "add", "path": "/functions/calculate_price/validation", "value": "if discount < 0: raise ValueError"}
    ]
  }
}
```

**治疗科只做 JSON Patch 解析和机械应用，不读自然语言。** 若病理科输出非结构化建议，仲裁 Agent 直接打回重出。

---

## 五、治疗科：处方执行

### 5.1 治疗科绝对禁止

- 自己分析代码逻辑
- 自己判断问题是否存在
- 调用 LLM 做诊断
- 跳过诊断书直接执行

**治疗科必须"目不识丁"——只认诊断书字段，不认自然语言。**

### 5.2 治疗科预检（v1.1 新增）

治疗科读取 DS 后，先过 Schema 校验：

- 非法格式 → 自爆告警（`ALERT: Clinic 内部格式异常`），不执行处方
- 合法格式 → 继续匹配处方

### 5.3 四种处方

| 处方 | 触发条件 | 执行动作 | 输出 |
|------|----------|----------|------|
| **A 放行** | `verdict=clean` | 向 AKO_hub 发送 `health_status=healthy`，允许调度 | 放行日志 |
| **B 自动修复** | `verdict=confirmed/suspected` + `hint=auto_fixable` | 按 `suggested_fix` 生成补丁 → Git 分支 → 应用 → 二次诊断 | 修复日志 + 二次诊断书 |
| **C 阻断告警** | `verdict=confirmed` + `hint=security_breach` | 向 AKO_hub 发送 `health_status=blocked`，阻断调度，弹窗 + 邮件 + review_queue 置顶 | 阻断日志 |
| **D 人工队列** | `verdict=conflicted` 或 `hint=human_required` | 向 AKO_hub 发送 `health_status=quarantine`，隔离状态，三份报告打包，邮件通知 | 隔离日志 |

### 5.4 v1.1 修正：B 处方失败清理

`B_auto_fix` 的 `max_retry: 3` 失败后：

1. 处方自动降级为 `D_human`
2. 执行 `git branch -D fix/{diagnosis_id}`
3. 治疗日志记录 `rollback_commit_id: null` 和 `cleanup_status: branch_deleted`
4. 推 ALERT 给 Guardian：`修复分支已清理，转人工队列`

### 5.5 v1.1 新增：依赖链传染检查

治疗科读取 Registry 的 `dependencies.upstream`：

- 若上游 Agent 处于 `blocked` 或 `quarantine`，即使本 Agent 诊断 `clean`，自动输出：
  ```json
  {
    "overall_verdict": "confirmed",
    "prescription_hint": "human_required",
    "notes": "上游依赖 AKO_xxx_agent 处于 blocked，本 Agent 调度将空转"
  }
  ```
- 阻断传染，防止 AKO_hub 调度到带病链路上

---

## 六、治疗日志格式锁（treatment_log_schema.json）

```json
{
  "$schema": "AKO_treatment_v1.1",
  "meta": {
    "author": "AKO_studio",
    "version": "1.1",
    "date": "2026-07-25"
  },
  "required_fields": [
    "treatment_id",
    "diagnosis_id",
    "prescription_type",
    "execution_status"
  ],
  "forbidden_fields": [
    "findings",
    "new_diagnosis",
    "code_analysis"
  ],
  "prescription_type_enum": [
    "A_pass",
    "B_auto_fix",
    "C_block",
    "D_human"
  ],
  "execution_status_enum": [
    "executed",
    "failed",
    "pending_secondary",
    "rolled_back"
  ]
}
```

---

## 七、两科协作流程

```
触发源（Git push / 定时 2:00 / Guardian 巡检 / 人工指令 / Workflow 代码生成）
                    │
                    ▼
        ┌─────────────────────┐
        │   AKO_hub 消息总线   │
        └──────────┬──────────┘
                   │
                   ▼
        ┌─────────────────────┐
        │   Clinic inbox/       │
        │   REQ-*.json          │
        └──────────┬──────────┘
                   │
        ┌──────────┴──────────┐
        ▼                     ▼
   病理科（pathology/）    治疗科（therapy/）
   三 LLM 诊断            读取 DS 诊断书
   输出 DS-*.json         匹配处方
        │                 执行治疗
        │                 输出 TL-*.json
        └──────────┬──────────┘
                   │
                   ▼
        ┌─────────────────────┐
        │   AKO_hub 状态更新   │
        │   影响调度决策       │
        └─────────────────────┘
```

**通信全走 AKO_hub，两科不直接对话。**

---

## 八、处方匹配规则（prescription_rules.yaml）

```yaml
meta:
  author: "AKO_studio"
  version: "1.1"
  date: "2026-07-25"

prescriptions:
  A_pass:
    name: "放行"
    trigger: "overall_verdict == clean"
    actions:
      - "向AKO_hub发送 health_status=healthy"
      - "允许Agent进入下一workflow节点"
    auto_execute: true
    requires_secondary_diagnosis: false

  B_auto_fix:
    name: "自动修复"
    trigger: "overall_verdict in [confirmed, suspected] AND prescription_hint == auto_fixable"
    actions:
      - "按suggested_fix生成修复补丁（RFC6902格式）"
      - "创建Git分支 fix/{diagnosis_id}"
      - "应用补丁并提交"
      - "触发二次诊断"
    auto_execute: true
    max_retry: 3
    requires_secondary_diagnosis: true
    git_branch_required: true
    on_max_retry_exceeded:
      - "降级为D_human"
      - "执行git branch -D fix/{diagnosis_id}"
      - "记录cleanup_status: branch_deleted"
      - "推ALERT给Guardian"

  C_block:
    name: "阻断告警"
    trigger: "overall_verdict == confirmed AND prescription_hint == security_breach"
    actions:
      - "向AKO_hub发送 health_status=blocked"
      - "阻断该Agent所有调度"
      - "桌面弹窗 + 邮件告警"
      - "推入review_queue.md置顶"
    auto_execute: true
    human_review_required: false
    escalation: "critical"

  D_human:
    name: "人工队列"
    trigger: "overall_verdict == conflicted OR prescription_hint == human_required"
    actions:
      - "向AKO_hub发送 health_status=quarantine"
      - "Agent进入隔离状态（可读不可调度）"
      - "三份原始诊断报告打包附在review_queue"
      - "邮件通知管理员"
    auto_execute: true
    human_review_required: true
```

---

## 九、风险控制

| 风险 | 防控措施 |
|------|----------|
| 治疗科误诊执行（按错误诊断书修复） | 自动修复必须走 Git 分支，二次诊断通过才合并 |
| 治疗科自己崩溃 | 诊断书留在队列，重启后自动续处理；超时 30 分钟未处理则邮件告警 |
| 诊断节点和 Guardian 循环触发 | Guardian 的二次诊断触发必须带 `recursion_depth` 标记，超过 2 层强制转人工 |
| 自动修复引入新问题 | 二次诊断是强制关卡，不通过绝不合并 |
| 三 LLM API 费用爆炸 | 每日预算上限 5 元，超预算时 L3 降级为 L2 单 LLM 快诊；指纹缓存跳过未改动 Agent |
| L2 漏报安全漏洞 | 轮询哨兵随机分配 LLM，确保安全视角有概率覆盖 |
| 上游带病传染 | 依赖链传染检查，上游 blocked 则本 Agent 自动转人工队列 |

---

## 十、与现有体系集成

| 组件 | 集成方式 |
|------|----------|
| **AKO_hub** | 诊断节点作为 workflow 强制关卡，hub 调度前检查 Agent `health_status` |
| **AKO_netwatch_agent** | 诊断发现的严重安全问题同步推送到 netwatch 告警通道 |
| **AKO_cluster_guardian_agent** | 调用 Clinic 依赖图谱 API，叠加代码生成时的版本漂移分析 |
| **Git** | 自动修复走分支，禁止直接修改 main；失败分支自动清理 |
| **Obsidian** | 审计卡片自动写入，格式统一；ALERT 挂载为 Tasks 插件待办 |

---

## 十一、执行清单

- [x] 创建 `AKO_clinic_agent/` 完整目录结构
- [x] 写入 `diagnosis_schema.json`（v1.1，增加 suggested_fix RFC6902 格式）到 `interface/schema/`
- [x] 写入 `treatment_log_schema.json` 到 `interface/schema/`
- [x] 写入 `prescription_rules.yaml`（v1.1，增加失败清理和依赖链传染）到 `config/`
- [x] 创建 `arbiter_rules.json` 到 `config/`（含完整仲裁规则与预算控制）
- [x] 创建三份审计员提示词文件到 `pathology/prompts/`（含完整系统提示词）
- [x] 创建 `interface/inbox/.gitkeep`、`diagnosis_queue/.gitkeep`、`treatment_log/.gitkeep`
- [x] 创建 `config/llm_config.yaml`（三 LLM API 端点配置 + 渐进式诊断 + 预算 + 指纹缓存）
- [x] 创建 `.env.example`（`DEEPSEEK_API_KEY` / `ALIYUN_API_KEY` / `KIMI_API_KEY` 模板）
- [x] 创建 `.gitignore`（保护 .env + Python/IDE/OS 忽略规则）
- [x] 创建四份处方 Python 文件到 `therapy/prescriptions/`（A_pass / B_auto_fix / C_block / D_human）
- [x] 创建两个执行器文件到 `therapy/executor/`（git_ops / alert_channel 含自爆告警）

---

## 十二、v1.1 变更摘要

| 变更项 | 说明 |
|--------|------|
| **L2 轮询哨兵** | 不再固定 DeepSeek，随机轮询三位 LLM，安全视角覆盖 L2 |
| **结构化补丁 RFC6902** | suggested_fix 强制 JSON Patch 格式，治疗科机械执行 |
| **治疗科预检** | 读取 DS 后先过 Schema 校验，非法则自爆告警 |
| **B 处方失败清理** | max_retry=3 失败后降级 D_human，自动删除 Git 分支 |
| **依赖链传染检查** | 上游 blocked 则本 Agent 自动转人工队列，阻断带病链路 |
| **诊断指纹缓存** | 未改动 Agent 跳过病理科，直接返回 stale 诊断书 |

---

## 十三、结语

**诊断的只管诊断，执行的只管执行，中间靠诊断书传话。** v1.1 解决了 L2 漏报、治疗科边界、失败清理和依赖传染，从"作坊诊所"升级为"工业级医院"。
