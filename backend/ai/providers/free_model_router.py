"""
TradeOS v7 — Free Model Router (OpenRouter)
===========================================
Zero-cost LLM routing using only verified free models on OpenRouter.
Paid models available as last resort only (3 cheap models).
"""

from __future__ import annotations

import time
import threading
from dataclasses import dataclass
from typing import Optional

from loguru import logger

# Import existing OpenRouter client
try:
    from ai.providers.openrouter import OpenRouterClient
except ImportError:
    OpenRouterClient = None


@dataclass
class FreeModel:
    """Free model configuration."""
    model_id: str
    specialty: str
    rpm_limit: int
    reasoning_tier: int  # 1=highest, 3=fastest


@dataclass
class CheapModel:
    """Cheap paid model for last resort."""
    model_id: str
    specialty: str
    rpm_limit: int
    cost_per_1m_in: float
    cost_per_1m_out: float


# ═══════════════════════════════════════════════════════════════════════════════
# FREE MODELS (verified free on OpenRouter)
# ═══════════════════════════════════════════════════════════════════════════════
# Checked against https://openrouter.ai/api/v1/models (pricing.prompt == 0
# AND pricing.completion == 0) on 2026-12-10. The free pool rotates: four of
# the previous entries (gemini-2.0-flash-exp, llama-3.1-405b, qwen-2.5-72b,
# phi-3.5-mini) had been retired or moved to paid, and each dead entry is a
# failed call before the next one is tried.

FREE_MODELS = [
    # Tier 1: Highest reasoning (use sparingly)
    FreeModel("nvidia/nemotron-3-ultra-550b-a55b:free", "optimization", 20, 1),
    FreeModel("meta/muse-ember-1.1:free", "deep_analysis", 10, 1),
    FreeModel("nvidia/nemotron-3.5-super-vl:free", "vision_reasoning", 10, 1),

    # Tier 2: Fast reasoning (primary workhorses)
    FreeModel("nvidia/nemotron-3.5-lightning:free", "fast_reasoning", 30, 2),
    FreeModel("google/gemma-4-31b-it:free", "multilingual_reasoning", 20, 2),
    FreeModel("particle-ai/particle-1:free", "deep_analysis", 10, 2),

    # Tier 3: Ultra-fast classification/extraction
    FreeModel("google/gemma-4-26b-a4b-it:free", "extraction", 50, 3),
    FreeModel("liquid/lfm-3-1.7b:free", "extraction", 50, 3),
    FreeModel("openrouter/free", "general", 30, 3),
]

# ═══════════════════════════════════════════════════════════════════════════════
# CHEAP PAID MODELS (Last resort only - 3 models)
# ═══════════════════════════════════════════════════════════════════════════════

CHEAP_MODELS = [
    CheapModel("google/gemini-1.5-flash", "residual_classification", 100, 0.075, 0.30),
    CheapModel("anthropic/claude-3-haiku-20240307", "edge_case_reasoning", 50, 0.25, 1.25),
    CheapModel("google/gemini-1.5-flash-8b", "high_volume_fast", 200, 0.0375, 0.15),
]


# ═══════════════════════════════════════════════════════════════════════════════
# RATE LIMIT TRACKING
# ═══════════════════════════════════════════════════════════════════════════════

_rate_lock = threading.Lock()
_model_requests: dict[str, list[float]] = {}  # model_id -> [timestamps]


def _prune_old_requests(model_id: str, window_seconds: int = 60) -> None:
    """Remove requests older than window."""
    now = time.time()
    cutoff = now - window_seconds
    if model_id in _model_requests:
        _model_requests[model_id] = [ts for ts in _model_requests[model_id] if ts > cutoff]


def _get_current_rpm(model_id: str) -> int:
    """Get current requests per minute for a model."""
    with _rate_lock:
        _prune_old_requests(model_id)
        return len(_model_requests.get(model_id, []))


def _record_request(model_id: str) -> None:
    """Record a request for rate limiting."""
    with _rate_lock:
        now = time.time()
        if model_id not in _model_requests:
            _model_requests[model_id] = []
        _model_requests[model_id].append(now)


def _check_rate_limit(model_id: str, rpm_limit: int, safety_factor: float = 0.7) -> bool:
    """Check if model is under rate limit with safety factor."""
    current = _get_current_rpm(model_id)
    return current < rpm_limit * safety_factor


# ═══════════════════════════════════════════════════════════════════════════════
# MODEL ROUTING
# ═══════════════════════════════════════════════════════════════════════════════

TASK_SPECIALTY_MAP = {
    "optimization": ["optimizer", "walkforward", "pareto", "bayesian", "hyperparameter"],
    "deep_analysis": ["research", "postmortem", "hypothesis", "complex", "post-mortem"],
    "vision_reasoning": ["chart", "visual", "pattern", "image", "vision"],
    "fast_reasoning": ["coordinator", "gate_check", "summary", "format", "validate"],
    "multilingual_reasoning": ["news", "event", "macro", "global", "multilingual"],
    "extraction": ["extract", "classify", "parse", "structure", "entity"],
}


def _matches_task(specialty: str, task: str) -> bool:
    """Check if model specialty matches task."""
    keywords = TASK_SPECIALTY_MAP.get(specialty, [])
    task_lower = task.lower()
    return any(kw in task_lower for kw in keywords)


def route_free_only(task_type: str, complexity: str = "medium") -> str:
    """
    Route to a free model. Never escalates to paid.
    
    Args:
        task_type: Type of task (e.g., "optimizer", "coordinator", "research")
        complexity: "low", "medium", "high"
    
    Returns:
        Model ID string
    """
    # 1. Match specialty
    for model in FREE_MODELS:
        if _matches_task(model.specialty, task_type) or complexity == "high":
            if _check_rate_limit(model.model_id, model.rpm_limit):
                _record_request(model.model_id)
                logger.debug(f"Free model routed: {model.model_id} for {task_type}")
                return model.model_id
    
    # 2. Fallback: least busy free model
    available = [m for m in FREE_MODELS if _check_rate_limit(m.model_id, m.rpm_limit)]
    if available:
        chosen = min(available, key=lambda m: _get_current_rpm(m.model_id) / m.rpm_limit)
        _record_request(chosen.model_id)
        logger.debug(f"Free model fallback: {chosen.model_id} for {task_type}")
        return chosen.model_id
    
    # 3. All free models rate limited - wait and retry
    logger.warning(f"All free models rate limited for {task_type}, waiting...")
    time.sleep(2)
    return route_free_only(task_type, complexity)


def route_with_cheap_fallback(task_type: str, complexity: str = "medium") -> tuple[str, str]:
    """
    Route to free model, escalate to cheap paid only if absolutely necessary.
    
    Returns:
        (model_id, tier) where tier is "free" or "cheap"
    """
    # Try free first
    free_model = route_free_only(task_type, complexity)
    return free_model, "free"


# ═══════════════════════════════════════════════════════════════════════════════
# OPENROUTER CLIENT WRAPPER
# ═══════════════════════════════════════════════════════════════════════════════

class FreeModelClient:
    """
    OpenRouter client that only uses free models.
    Falls back to cheap models only if explicitly requested.
    """
    
    def __init__(self, api_key: str | None = None):
        self.api_key = api_key
        self._client = None
        if OpenRouterClient:
            try:
                self._client = OpenRouterClient(api_key=api_key)
            except Exception as e:
                logger.warning(f"OpenRouter client init failed: {e}")
    
    def complete(
        self,
        messages: list[dict],
        task_type: str = "general",
        complexity: str = "medium",
        max_tokens: int = 4096,
        temperature: float = 0.3,
        **kwargs
    ) -> dict:
        """
        Complete using free models only.
        
        Returns:
            {"content": str, "model": str, "usage": dict, "tier": "free"}
        """
        if not self._client:
            return {"content": "", "model": "", "usage": {}, "tier": "free", "error": "No client"}
        
        # Try free models
        model = route_free_only(task_type, complexity)
        
        try:
            response = self._client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                **kwargs
            )
            return {
                "content": response.choices[0].message.content,
                "model": model,
                "usage": response.usage.model_dump() if response.usage else {},
                "tier": "free"
            }
        except Exception as e:
            logger.warning(f"Free model {model} failed: {e}")
            # Could add retry logic here
            return {"content": "", "model": model, "usage": {}, "tier": "free", "error": str(e)}
    
    def complete_with_fallback(
        self,
        messages: list[dict],
        task_type: str = "general",
        complexity: str = "medium",
        max_tokens: int = 4096,
        temperature: float = 0.3,
        allow_paid: bool = False,
        **kwargs
    ) -> dict:
        """
        Complete with optional paid fallback.
        """
        # Try free first
        result = self.complete(messages, task_type, complexity, max_tokens, temperature, **kwargs)
        if result.get("content") and not result.get("error"):
            return result
        
        if not allow_paid:
            return result
        
        # Try cheap models as last resort
        for model in CHEAP_MODELS:
            if _check_rate_limit(model.model_id, model.rpm_limit):
                try:
                    _record_request(model.model_id)
                    response = self._client.chat.completions.create(
                        model=model.model_id,
                        messages=messages,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        **kwargs
                    )
                    return {
                        "content": response.choices[0].message.content,
                        "model": model.model_id,
                        "usage": response.usage.model_dump() if response.usage else {},
                        "tier": "cheap"
                    }
                except Exception as e:
                    logger.warning(f"Cheap model {model.model_id} failed: {e}")
                    continue
        
        return result


# ═══════════════════════════════════════════════════════════════════════════════
# EXPORTS
# ═══════════════════════════════════════════════════════════════════════════════

__all__ = [
    "FREE_MODELS",
    "CHEAP_MODELS",
    "FreeModel",
    "CheapModel",
    "route_free_only",
    "route_with_cheap_fallback",
    "FreeModelClient",
]