"""OpenCode Zen provider (OpenAI-compatible).

Free chat models served by OpenCode Zen. Like the OpenRouter provider, this
tries an ordered model list and moves to the next one when a model errors,
returns nothing, or is retired, so one dead model cannot take the provider
down.

The catalog rotates. The list below was verified against
https://opencode.ai/zen/v1/models on 2026-12-10 (cost.text.input and
cost.text.output both 0); re-check it there when calls start 404ing.
"""
import json
import re
from openai import OpenAI
from .base_provider import BaseProvider, ConvictionResult, UNKNOWN_RESULT


#: Free chat models on OpenCode Zen, strongest-first.
OPENCODE_FREE_MODELS = [
    "big-pickle",
    "deepseek-v4.1-flash-free",
    "nemotron-3.5-super-vl-free",
    "nemotron-3.5-lightning-free",
    "mimo-v2.6-flash-free",
    "muse-ember-1.1-free",
    "subq-savant-1.4-free",
    "flint-40b-free",
]

#: OpenAI-compatible chat-completions endpoint (from each model's own
#: `api.chat-completions.base_url` in the Zen catalog).
OPENCODE_BASE_URL = "https://opencode.ai/inference/openai/v1"


class OpenCodeProvider(BaseProvider):
    MODELS = OPENCODE_FREE_MODELS

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = OPENCODE_BASE_URL

    def is_available(self) -> bool:
        return bool(self.api_key)

    def analyze_signal(self, stock_data, context) -> ConvictionResult:
        last_error = None
        for model in self.MODELS:
            try:
                client = OpenAI(api_key=self.api_key, base_url=self.base_url)
                resp = client.chat.completions.create(
                    model=model,
                    max_tokens=500,
                    messages=[{"role": "user",
                               "content": self.build_prompt(stock_data, context)}],
                )
                raw = (resp.choices[0].message.content or "").strip()
                m = re.search(r"\{.*\}", raw, re.DOTALL)
                if not m:
                    raise ValueError(f"No JSON in response: {raw[:100]}")
                data = json.loads(m.group())
                return ConvictionResult(
                    provider="opencode",
                    **{k: data.get(k, "") for k in
                       ["conviction", "conviction_reason", "catalyst",
                        "suggested_action", "strategy_validation", "conflicts",
                        "ai_note"]},
                    risks=data.get("risks", []),
                    confidence=float(data.get("confidence", 0.5)),
                )
            except Exception as e:
                last_error = e
                from loguru import logger
                logger.warning(f"OpenCode model {model} failed: {e}")
        return UNKNOWN_RESULT
