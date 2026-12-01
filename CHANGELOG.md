# Changelog

## [1.1.1] - 2026-12-01

### Fixed
- 逻辑审计 7/7 error：MiniMax-M2.7 服务端下架（404 no longer available），切换
  `MiniMax-M3.1-Flash`（经 /v1/models 枚举 + 真调用验证）。三审恢复 3/3 success
- 处方连锁降级随上修复：此前 logic error → 仲裁 2/3 成功 → `requires_human_review=True`
  → 全部处方 D_human/skipped_policy；现 clean→A_pass、security_breach→C_block 实测
  自动执行，auto_fixable/conflicted 仍按白名单留人工（边界正确，未改）
- 诊断书 tribunal.model 显示标签静态写死 → `_load_auditor_models()` 动态读取，
  避免换模型后证据与实况脱节

### Added
- LLM 每日探活：`scripts/probe_llm_providers.py` 增 latest 快照
  （`logs/clinic_llm_probe_latest.json`，OK/FAIL+失败清单）；计划任务
  `AKO-Clinic-LLM-Probe` 每日 07:30 真调用三家审计员

### Changed
- 生命周期口径统一：runbook v1.0.0 记 standby/staging 的两条理由（缺 .env key、
  结构化抽取缺口）经实测均已过时，runbook 升 v1.0.1 改记 production，
  与 AKO_agent_card.yaml 对齐

### Evidence
- `_evidence/FIX-20261201-001_logic_audit/CHANGE_RECORD.md`（根因/实测/验收全记录）
- 端到端验收单 DS-20261201-008/009；探针报告 logs/clinic_llm_probe_latest.json

## [0.1.0] - 2026-07-30

### Added
- 项目初始化
- Agent Card 创建
- 标准目录结构建立

### TODO
- 补充功能变更记录
- 补充版本发布说明

---
> 作者：AKO_studio
> 日期：2026-07-30
