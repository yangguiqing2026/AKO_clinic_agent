"""
AKO_clinic_agent - 病理科诊断引擎
三 LLM 交叉验证：DeepSeek (结构) + Qwen (逻辑) + Kimi (安全)
"""
import os
import json
import time
import hashlib
import requests
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Tuple


class PathologyEngine:
    """病理科诊断引擎"""
    
    def __init__(self, config_path: Path = None):
        self.config_path = config_path or Path(__file__).parent.parent.parent / "config" / "llm_config.yaml"
        self.env_path = Path(__file__).parent.parent.parent / ".env"
        self.prompts_dir = Path(__file__).parent / "prompts"
        
        # 加载配置
        self.config = self._load_config()
        self.api_keys = self._load_api_keys()
        
        # 预算追踪
        self.daily_cost = 0.0
        self.daily_max = self.config.get("budget", {}).get("daily_max_cny", 5.0)
    
    def _load_config(self) -> Dict[str, Any]:
        """加载 LLM 配置"""
        try:
            import yaml
            with open(self.config_path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f)
        except Exception as e:
            print(f"[Pathology] 配置加载失败: {e}")
            return {}
    
    def _load_api_keys(self) -> Dict[str, str]:
        """从 .env 加载 API Keys"""
        keys = {}
        if self.env_path.exists():
            with open(self.env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if "=" in line and not line.startswith("#"):
                        key, value = line.split("=", 1)
                        keys[key.strip()] = value.strip()
        return keys
    
    def _load_prompt(self, auditor_type: str) -> str:
        """加载审计员 Prompt"""
        prompt_map = {
            "structure": "auditor_structure.md",
            "logic": "auditor_logic.md",
            "security": "auditor_security.md"
        }
        prompt_file = self.prompts_dir / prompt_map.get(auditor_type, "auditor_structure.md")
        if prompt_file.exists():
            return prompt_file.read_text(encoding="utf-8")
        return f"You are a {auditor_type} auditor. Analyze the code and report issues."
    
    def _call_llm(self, auditor_key: str, code_content: str, agent_info: Dict) -> Dict[str, Any]:
        """调用单个 LLM 审计员"""
        llm_config = self.config.get("llm_registry", {}).get(auditor_key, {})
        
        if not llm_config:
            return {"result": "error", "notes": f"未找到 {auditor_key} 配置"}
        
        # 获取 API Key
        api_key_env = llm_config.get("api_key_env", "")
        api_key = self.api_keys.get(api_key_env, "")
        
        if not api_key:
            return {"result": "error", "notes": f"API Key {api_key_env} 未配置"}
        
        # 准备请求
        endpoint = llm_config.get("endpoint", "")
        model = llm_config.get("model", "")
        temperature = llm_config.get("temperature", 0.1)
        max_tokens = llm_config.get("max_tokens", 4096)
        timeout = llm_config.get("timeout_seconds", 30)
        
        # 获取审计员类型
        auditor_type = auditor_key.replace("_auditor", "")
        system_prompt = self._load_prompt(auditor_type)
        
        # 构建用户消息
        user_message = f"""请对以下 Agent 进行{auditor_type}审计：

Agent: {agent_info.get('agent_name', 'unknown')}
域: {agent_info.get('domain', 'unknown')}
能力: {', '.join(agent_info.get('capabilities', []))}

代码内容:
```
{code_content[:10000]}
```

请输出审计结果，格式如下：
1. 发现的问题（如果有）
2. 风险等级（low/medium/high/critical）
3. 建议的处方（A_pass/B_auto_fix/C_block/D_human）
4. 简要说明"""
        
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message}
            ],
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        
        try:
            print(f"[Pathology] 调用 {llm_config.get('name', auditor_key)}...")
            start_time = time.time()
            
            response = requests.post(
                endpoint,
                headers=headers,
                json=payload,
                timeout=timeout
            )
            
            elapsed = time.time() - start_time
            
            if response.status_code == 200:
                result = response.json()
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                
                # 简单成本估算（按 token 计费，粗略估算）
                tokens_used = result.get("usage", {}).get("total_tokens", 0)
                # DeepSeek: ¥0.001/1K tokens, Qwen: ¥0.004/1K, Kimi: ¥0.012/1K
                cost_per_1k = {"structure_auditor": 0.001, "logic_auditor": 0.004, "security_auditor": 0.012}
                cost = (tokens_used / 1000) * cost_per_1k.get(auditor_key, 0.004)
                self.daily_cost += cost
                
                return {
                    "result": "success",
                    "content": content,
                    "tokens": tokens_used,
                    "elapsed_seconds": elapsed,
                    "cost_cny": cost,
                    "notes": f"审计完成，耗时 {elapsed:.1f}s，成本 ¥{cost:.4f}"
                }
            else:
                return {
                    "result": "error",
                    "status_code": response.status_code,
                    "notes": f"API 调用失败: {response.status_code}"
                }
                
        except Exception as e:
            return {
                "result": "error",
                "notes": f"调用异常: {str(e)}"
            }
    
    def diagnose(self, agent_info: Dict, code_content: str = None) -> Dict[str, Any]:
        """执行完整诊断（三 LLM 交叉验证）"""
        
        agent_name = agent_info.get("agent_name", "unknown")
        print(f"[Pathology] 开始诊断 {agent_name}...")
        
        # 如果没有提供代码内容，尝试读取
        if not code_content:
            agent_path = Path(f"D:\\{agent_name}")
            if agent_path.exists():
                main_py = agent_path / "main.py"
                if main_py.exists():
                    code_content = main_py.read_text(encoding="utf-8")
                else:
                    code_content = f"# Agent {agent_name} 无 main.py 文件"
            else:
                code_content = f"# Agent {agent_name} 目录不存在"
        
        # 检查预算
        if self.daily_cost >= self.daily_max:
            print(f"[Pathology] ⚠️ 预算超限 (¥{self.daily_cost:.2f} >= ¥{self.daily_max}), 降级为单 LLM 快诊")
            return self._quick_diagnose(agent_info, code_content)
        
        # 三 LLM 并发诊断
        results = {}
        for auditor_key in ["structure_auditor", "logic_auditor", "security_auditor"]:
            results[auditor_key] = self._call_llm(auditor_key, code_content, agent_info)
            time.sleep(0.5)  # 避免请求过快
        
        # 仲裁
        arbiter_result = self._arbitrate(results)
        
        return {
            "auditors": {
                "structure": {
                    "result": results["structure_auditor"].get("result"),
                    "content": results["structure_auditor"].get("content", "")[:500],
                    "notes": results["structure_auditor"].get("notes", "")
                },
                "logic": {
                    "result": results["logic_auditor"].get("result"),
                    "content": results["logic_auditor"].get("content", "")[:500],
                    "notes": results["logic_auditor"].get("notes", "")
                },
                "security": {
                    "result": results["security_auditor"].get("result"),
                    "content": results["security_auditor"].get("content", "")[:500],
                    "notes": results["security_auditor"].get("notes", "")
                }
            },
            "arbiter": arbiter_result,
            "prescriptions": arbiter_result.get("prescriptions", ["A_pass"]),
            "requires_human_review": arbiter_result.get("requires_human_review", False),
            "total_cost_cny": self.daily_cost
        }
    
    def _quick_diagnose(self, agent_info: Dict, code_content: str) -> Dict[str, Any]:
        """单 LLM 快速诊断（预算超限时降级）"""
        # 随机选择一个审计员
        import random
        auditor_key = random.choice(["structure_auditor", "logic_auditor", "security_auditor"])
        
        result = self._call_llm(auditor_key, code_content, agent_info)
        
        return {
            "auditors": {
                auditor_key.replace("_auditor", ""): {
                    "result": result.get("result"),
                    "content": result.get("content", "")[:500],
                    "notes": result.get("notes", "") + " (单 LLM 快诊)"
                }
            },
            "arbiter": {
                "prescription": "A_pass",
                "confidence": 0.6,
                "reason": "预算超限，单 LLM 快诊，默认放行"
            },
            "prescriptions": ["A_pass"],
            "requires_human_review": False,
            "total_cost_cny": self.daily_cost
        }
    
    def _arbitrate(self, results: Dict[str, Dict]) -> Dict[str, Any]:
        """仲裁员：整合三 LLM 结果"""
        
        # 检查是否有错误
        success_count = sum(1 for r in results.values() if r.get("result") == "success")
        
        if success_count == 0:
            return {
                "prescription": "D_human",
                "prescriptions": ["D_human"],
                "confidence": 0.0,
                "reason": "所有 LLM 调用失败，需人工审查",
                "requires_human_review": True
            }
        
        # 简单仲裁逻辑：解析各审计员建议
        prescriptions = []
        for auditor_key, result in results.items():
            if result.get("result") == "success":
                content = result.get("content", "").lower()
                # 从内容中提取处方建议
                if "a_pass" in content or "放行" in content:
                    prescriptions.append("A_pass")
                elif "b_auto_fix" in content or "自动修复" in content:
                    prescriptions.append("B_auto_fix")
                elif "c_block" in content or "阻断" in content:
                    prescriptions.append("C_block")
                elif "d_human" in content or "人工" in content:
                    prescriptions.append("D_human")
                else:
                    prescriptions.append("A_pass")  # 默认
        
        # 取最严重的处方
        severity_order = {"D_human": 4, "C_block": 3, "B_auto_fix": 2, "A_pass": 1}
        final_prescription = max(prescriptions, key=lambda x: severity_order.get(x, 1)) if prescriptions else "A_pass"
        
        # 计算置信度
        confidence = prescriptions.count(final_prescription) / len(prescriptions) if prescriptions else 0.5
        
        # 是否需要人工审查
        requires_human = (
            final_prescription in ["C_block", "D_human"] or
            confidence < 0.6 or
            success_count < 3
        )
        
        return {
            "prescription": final_prescription,
            "prescriptions": [final_prescription],  # 修复：使用最终处方
            "confidence": confidence,
            "reason": f"三 LLM 中 {prescriptions.count(final_prescription)}/{len(prescriptions)} 建议处方 {final_prescription}",
            "requires_human_review": requires_human
        }
