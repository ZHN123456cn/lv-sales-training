"""
test_config.py — 配置加载测试

覆盖 agent/config.py 的全部核心逻辑：
- 默认值
- yaml 覆盖默认值
- 环境变量优先级
- 路径解析
- system_prompt 占位符
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

import agent.config as config_module
from agent.config import AgentConfig, load_config
from agent.agents import scope_for


# ---------------------------------------------------------------------------
# 辅助：写 config yaml 到临时文件
# ---------------------------------------------------------------------------

def write_yaml(path: Path, data: dict) -> Path:
    path.write_text(yaml.dump(data, allow_unicode=True), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 测试：默认值
# ---------------------------------------------------------------------------

class TestDefaultValues:
    def test_default_llm_provider(self, tmp_path, monkeypatch):
        """无 config.yaml 时 llm.provider 为 deepseek。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.llm.provider == "deepseek"

    def test_default_llm_base_url(self, tmp_path, monkeypatch):
        """无 config.yaml 且无环境变量时，llm.base_url 指向 DeepSeek。

        必须显式清掉 AGENT_BASE_URL：本项目 .env 里配的是 MiniMax 地址，
        而 load_config 会读 .env。不清环境变量时，这个用例断言的是"默认值"，
        实际拿到的却是 .env 的值——全量跑必失败、单跑通过（取决于 .env 是否被
        先导入），看起来像测试顺序污染，其实是断言依赖了外部配置。
        """
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.delenv("AGENT_BASE_URL", raising=False)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert "deepseek" in cfg.llm.base_url

    def test_default_api_key_is_empty(self, tmp_path, monkeypatch):
        """未配置 api_key 时默认为空字符串，不报错。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        # 确保环境变量中没有 AGENT_API_KEY
        monkeypatch.delenv("AGENT_API_KEY", raising=False)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.llm.api_key == ""

    def test_default_max_iterations(self, tmp_path, monkeypatch):
        """默认最大迭代次数为 20。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.max_iterations == 20

    def test_default_work_dir(self, tmp_path, monkeypatch):
        """默认 work_dir 为 '.'。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.work_dir == "."

    def test_default_enabled_tools(self, tmp_path, monkeypatch):
        """默认启用内置工具和 skill_read。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert set(cfg.enabled_tools) == {
            "skill_read", "memory_read", "memory_search", "memory_write", "memory_reindex",
            "read_file", "write_file", "list_dir",
            "change_dir", "shell", "search_files",
        }

    def test_default_skills_config(self, tmp_path, monkeypatch):
        """默认启用 skills，根目录为 project_class/skills。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.skills.enabled is True
        assert cfg.skills.dirs == ["skills"]
        assert cfg.resolved_skill_dirs() == [(tmp_path / "skills").resolve()]

    def test_default_memory_config(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.memory.enabled is True
        assert cfg.memory.root_dir == ".agent_memory"
        assert cfg.memory.daily_dir == "memory"
        assert cfg.resolved_memory_file() == (tmp_path / ".agent_memory" / "MEMORY.md").resolve()


# ---------------------------------------------------------------------------
# 测试：yaml 覆盖
# ---------------------------------------------------------------------------

class TestLoadFromYaml:
    def test_yaml_overrides_model(self, tmp_path, monkeypatch):
        """config.yaml 中的 llm.model 覆盖默认值。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.delenv("AGENT_MODEL", raising=False)
        cfg_path = write_yaml(tmp_path / "config.yaml", {"llm": {"model": "gpt-4o"}})
        cfg = load_config(cfg_path)
        assert cfg.llm.model == "gpt-4o"

    def test_yaml_overrides_temperature(self, tmp_path, monkeypatch):
        """config.yaml 中的 llm.temperature 被正确读取。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg_path = write_yaml(tmp_path / "config.yaml", {"llm": {"temperature": 0.0}})
        cfg = load_config(cfg_path)
        assert cfg.llm.temperature == 0.0

    def test_yaml_overrides_max_iterations(self, tmp_path, monkeypatch):
        """config.yaml 中的 agent.max_iterations 被正确读取。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg_path = write_yaml(tmp_path / "config.yaml", {"agent": {"max_iterations": 10}})
        cfg = load_config(cfg_path)
        assert cfg.max_iterations == 10

    def test_yaml_overrides_work_dir(self, tmp_path, monkeypatch):
        """config.yaml 中的 agent.work_dir 被正确读取。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.delenv("AGENT_WORK_DIR", raising=False)
        cfg_path = write_yaml(tmp_path / "config.yaml", {"agent": {"work_dir": "src"}})
        cfg = load_config(cfg_path)
        assert cfg.work_dir == "src"

    def test_yaml_overrides_session_dir(self, tmp_path, monkeypatch):
        """config.yaml 中的 session.dir 被正确读取。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg_path = write_yaml(tmp_path / "config.yaml", {"session": {"dir": "my_sessions"}})
        cfg = load_config(cfg_path)
        assert cfg.session.dir == "my_sessions"

    def test_yaml_overrides_enabled_tools(self, tmp_path, monkeypatch):
        """config.yaml 中的 tools.enabled 列表被正确读取。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg_path = write_yaml(tmp_path / "config.yaml", {
            "tools": {"enabled": ["read_file", "write_file"]}
        })
        cfg = load_config(cfg_path)
        assert cfg.enabled_tools == ["read_file", "write_file"]

    def test_yaml_overrides_skills_config(self, tmp_path, monkeypatch):
        """config.yaml 中的 skills 配置被正确读取。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg_path = write_yaml(tmp_path / "config.yaml", {
            "skills": {
                "enabled": False,
                "dirs": ["custom-skills"],
                "max_prompt_items": 3,
            }
        })
        cfg = load_config(cfg_path)
        assert cfg.skills.enabled is False
        assert cfg.skills.dirs == ["custom-skills"]
        assert cfg.skills.max_prompt_items == 3

    def test_yaml_overrides_memory_config(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg_path = write_yaml(tmp_path / "config.yaml", {
            "memory": {
                "enabled": False,
                "root_dir": "mem",
                "long_term_file": "LONG.md",
                "daily_dir": "daily_notes",
                "context": {"max_inject_chars": 123},
                "search": {"max_results": 2, "vector_enabled": False},
                "promotion": {"min_recall_count": 2},
                "write": {"max_text_chars": 456},
            }
        })
        cfg = load_config(cfg_path)
        assert cfg.memory.enabled is False
        assert cfg.memory.root_dir == "mem"
        assert cfg.memory.long_term_file == "LONG.md"
        assert cfg.memory.daily_dir == "daily_notes"
        assert cfg.memory.context_max_inject_chars == 123
        assert cfg.memory.search_max_results == 2
        assert cfg.memory.search_vector_enabled is False
        assert cfg.memory.promotion_min_recall_count == 2
        assert cfg.memory.write_max_text_chars == 456

    def test_yaml_loads_embedding_config(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg_path = write_yaml(tmp_path / "config.yaml", {
            "memory": {
                "search": {
                    "embedding": {
                        "provider": "ollama",
                        "base_url": "http://localhost:11434",
                        "model": "embeddinggemma",
                        "timeout": 12,
                    }
                }
            }
        })
        cfg = load_config(cfg_path)
        assert cfg.memory.embedding_provider == "ollama"
        assert cfg.memory.embedding_model == "embeddinggemma"
        assert cfg.memory.embedding_timeout == 12

    def test_partial_yaml_uses_defaults_for_rest(self, tmp_path, monkeypatch):
        """yaml 只写部分字段，其余字段仍使用默认值。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.delenv("AGENT_MODEL", raising=False)
        cfg_path = write_yaml(tmp_path / "config.yaml", {"llm": {"temperature": 0.5}})
        cfg = load_config(cfg_path)
        assert cfg.llm.temperature == 0.5
        assert cfg.llm.model == "deepseek-chat"   # 其他字段保持默认
        assert cfg.max_iterations == 20


# ---------------------------------------------------------------------------
# 测试：环境变量优先级
# ---------------------------------------------------------------------------

class TestEnvVarOverrides:
    def test_env_overrides_api_key(self, tmp_path, monkeypatch):
        """AGENT_API_KEY 环境变量覆盖 yaml 中的 api_key。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.setenv("AGENT_API_KEY", "env-key-xyz")
        cfg_path = write_yaml(tmp_path / "config.yaml", {"llm": {"api_key": "yaml-key"}})
        cfg = load_config(cfg_path)
        assert cfg.llm.api_key == "env-key-xyz"

    def test_env_overrides_model(self, tmp_path, monkeypatch):
        """AGENT_MODEL 环境变量优先级高于 yaml。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.setenv("AGENT_MODEL", "env-model")
        cfg_path = write_yaml(tmp_path / "config.yaml", {"llm": {"model": "yaml-model"}})
        cfg = load_config(cfg_path)
        assert cfg.llm.model == "env-model"

    def test_env_overrides_base_url(self, tmp_path, monkeypatch):
        """AGENT_BASE_URL 环境变量覆盖 yaml 中的 base_url。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.setenv("AGENT_BASE_URL", "https://env.api.com/v1")
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.llm.base_url == "https://env.api.com/v1"

    def test_env_overrides_work_dir(self, tmp_path, monkeypatch):
        """AGENT_WORK_DIR 环境变量覆盖 yaml 中的 work_dir。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.setenv("AGENT_WORK_DIR", "/env/work")
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.work_dir == "/env/work"

    def test_env_without_yaml(self, tmp_path, monkeypatch):
        """无 yaml 时，环境变量也能生效。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.setenv("AGENT_API_KEY", "standalone-key")
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.llm.api_key == "standalone-key"

    def test_env_disables_memory(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.setenv("AGENT_MEMORY_DISABLED", "1")
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.memory.enabled is False

    def test_env_overrides_memory_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.setenv("AGENT_MEMORY_DIR", "env-memory")
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.memory.root_dir == "env-memory"


# ---------------------------------------------------------------------------
# 测试：路径解析
# ---------------------------------------------------------------------------

class TestPathResolution:
    def test_resolved_work_dir_relative(self, tmp_path, monkeypatch):
        """相对 work_dir 解析后是 project_root 下的绝对路径。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.delenv("AGENT_WORK_DIR", raising=False)
        cfg_path = write_yaml(tmp_path / "config.yaml", {"agent": {"work_dir": "src"}})
        cfg = load_config(cfg_path)
        cfg.project_root = tmp_path
        assert cfg.resolved_work_dir() == (tmp_path / "src").resolve()

    def test_resolved_work_dir_absolute(self, tmp_path, monkeypatch):
        """绝对路径的 work_dir 原样返回。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        abs_path = str(tmp_path / "abs_work")
        monkeypatch.setenv("AGENT_WORK_DIR", abs_path)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        cfg.project_root = tmp_path
        assert cfg.resolved_work_dir() == Path(abs_path)

    def test_resolved_session_dir(self, tmp_path, monkeypatch):
        """session.dir 相对路径解析为 project_root 下的绝对路径。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg_path = write_yaml(tmp_path / "config.yaml", {"session": {"dir": "my_sess"}})
        cfg = load_config(cfg_path)
        cfg.project_root = tmp_path
        assert cfg.resolved_session_dir() == (tmp_path / "my_sess").resolve()

    def test_memory_file_must_be_filename(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg_path = write_yaml(tmp_path / "config.yaml", {
            "memory": {"long_term_file": "../MEMORY.md"}
        })
        with pytest.raises(ValueError):
            load_config(cfg_path)

    def test_agent_scope_overrides_runtime_paths(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        cfg.project_root = tmp_path
        cfg.agent_scope = scope_for(tmp_path, "work")

        assert cfg.resolved_work_dir() == (tmp_path / "workspace_work").resolve()
        assert cfg.resolved_session_dir() == (tmp_path / "workspace_work" / "sessions").resolve()
        assert cfg.resolved_skill_dirs() == [(tmp_path / "workspace_work" / "skills").resolve()]
        assert cfg.resolved_memory_dir() == (tmp_path / "workspace_work").resolve()
        assert cfg.resolved_memory_file() == (tmp_path / "workspace_work" / "MEMORY.md").resolve()

    def test_mcp_relative_cwd_uses_agent_workspace(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        cfg.project_root = tmp_path
        cfg.agent_scope = scope_for(tmp_path, "work")
        server = config_module.MCPServerConfig(cwd=".")

        assert cfg.resolved_mcp_cwd(server) == (tmp_path / "workspace_work").resolve()


# ---------------------------------------------------------------------------
# 测试：system_prompt 格式化
# ---------------------------------------------------------------------------

class TestSystemPrompt:
    def test_formatted_system_prompt_contains_work_dir(self, tmp_path, monkeypatch):
        """{work_dir} 占位符被替换为实际工作目录。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.delenv("AGENT_WORK_DIR", raising=False)
        cfg = load_config(tmp_path / "nonexistent.yaml")
        cfg.project_root = tmp_path
        prompt = cfg.formatted_system_prompt()
        assert "{work_dir}" not in prompt
        assert str(cfg.resolved_work_dir()) in prompt

    def test_custom_system_prompt_from_yaml(self, tmp_path, monkeypatch):
        """yaml 中自定义的 system_prompt 被加载。"""
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        custom = "自定义提示词，工作目录：{work_dir}"
        cfg_path = write_yaml(tmp_path / "config.yaml", {"agent": {"system_prompt": custom}})
        cfg = load_config(cfg_path)
        cfg.project_root = tmp_path
        assert "自定义提示词" in cfg.formatted_system_prompt()
