from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from wiki_context.console import build_standalone_gateway_context


class TestStandaloneLlmRuntime(unittest.TestCase):
    def _with_clean_env(self, fn):
        env_keys = [
            "DEEPSEEK_API_KEY",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "WCTX_LLM_API_KEY",
            "LLM_API_KEY",
        ]
        saved = {k: os.environ.pop(k, None) for k in env_keys}
        try:
            return fn()
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_loads_llm_secret_json_and_handles_compiler_provider_case(self) -> None:
        def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp)
                (cfg / "console.json").write_text(
                    json.dumps(
                        {
                            "llm_compiler": {"provider": "DeepSeek", "model": "deepseek-chat"},
                            "assistant": {
                                "llm": {
                                    "mode": "custom",
                                    "provider": "openai",
                                    "base_url": "https://api.deepseek.com/v1",
                                    "model": "deepseek-reasoner",
                                }
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                (cfg / "llm_secret.json").write_text(
                    json.dumps({"api_key": "sk-comp-123"}),
                    encoding="utf-8",
                )
                ctx = build_standalone_gateway_context(config_dir=cfg)
                try:
                    rt = ctx["llm_runtime_provider"]()
                    self.assertEqual(rt["api_key"], "sk-comp-123")
                    self.assertTrue(rt["ready"])
                    self.assertEqual(rt["model"], "deepseek-reasoner")
                finally:
                    if hasattr(ctx["telemetry"], "close"):
                        ctx["telemetry"].close()

        self._with_clean_env(_run)

    def test_loads_assistant_key_and_survives_malformed_max_tokens(self) -> None:
        def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp)
                (cfg / "console.json").write_text(
                    json.dumps(
                        {
                            "llm_compiler": {"provider": "deepseek"},
                            "assistant": {
                                "llm": {
                                    "mode": "custom",
                                    "provider": "OpenAI",
                                    "base_url": "https://api.openai.com/v1",
                                    "model": "gpt-4o-mini",
                                    "max_tokens": "not-an-int",
                                }
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                (cfg / "llm_secret.json").write_text(
                    json.dumps({"api_key": "sk-comp", "assistant_api_key": "sk-asst-456"}),
                    encoding="utf-8",
                )
                ctx = build_standalone_gateway_context(config_dir=cfg)
                try:
                    rt = ctx["llm_runtime_provider"]()
                    self.assertEqual(rt["api_key"], "sk-asst-456")
                    self.assertEqual(rt["max_tokens"], 4096)
                    self.assertTrue(rt["ready"])
                finally:
                    if hasattr(ctx["telemetry"], "close"):
                        ctx["telemetry"].close()

        self._with_clean_env(_run)

    def test_bool_max_tokens_and_unknown_compiler_provider_do_not_leak_key(self) -> None:
        def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp)
                (cfg / "console.json").write_text(
                    json.dumps(
                        {
                            "llm_compiler": {"provider": "unknown_provider"},
                            "assistant": {
                                "llm": {
                                    "mode": "custom",
                                    "provider": "openai",
                                    "model": "gpt-4o-mini",
                                    "max_tokens": True,
                                }
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                (cfg / "llm_secret.json").write_text(
                    json.dumps({"api_key": "sk-comp-only"}),
                    encoding="utf-8",
                )
                ctx = build_standalone_gateway_context(config_dir=cfg)
                try:
                    rt = ctx["llm_runtime_provider"]()
                    self.assertEqual(rt["max_tokens"], 4096)
                    self.assertEqual(rt["api_key"], "")
                    self.assertFalse(rt["ready"])
                finally:
                    if hasattr(ctx["telemetry"], "close"):
                        ctx["telemetry"].close()

        self._with_clean_env(_run)


if __name__ == "__main__":
    unittest.main()
