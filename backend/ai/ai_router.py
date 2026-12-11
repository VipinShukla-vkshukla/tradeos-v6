"""
TradeOS v7 — AI Router
Routes to configured provider with automatic fallback chain.
Switch provider from frontend Settings — no code changes needed.
"""
import sys, time, re, threading, itertools
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from loguru import logger
from config import cfg, cfg_bool, cfg_int, AI_KEYS, AZURE_ENDPOINT, AZURE_DEPLOYMENT
from ai.providers.base_provider import ConvictionResult, UNKNOWN_RESULT
from pipeline_trace import emit_trace

# ── OpenRouter per-process circuit breaker ─────────────────────────────
# The :free tier shares a 50-request/day cap across ALL free models
# (openrouter_free_tier_daily). Once exhausted, without this each lesson
# re-burned two 429s (~2-6s each) before reaching a working model — the
# "re-evaluating what it already evaluated" problem.
#   dead_until[model]  — epoch seconds until which this model is skipped
#   last_good          — the model that answered last; tried first next call
# State is per-process on purpose: the cap resets at midnight IST and a
# suppression would be wrong to persist across runs. dead_until carries the
# reset timestamp OpenRouter hands us, so mid-day restarts still honour it.
_OR_STATE: dict = {"dead_until": {}, "last_good": None}

# Models that already returned finish_reason=length in this process, keyed
# "provider:model". Retrying one with the same max_tokens can only truncate
# again, so both the OpenRouter ordering and the OpenCode list skip them.
_TRUNCATED_MODELS: set[str] = set()

# Which free pool goes first. Alternated per call so OpenRouter is not
# structurally first forever; both are free pools and either can be rate
# limited or truncating at any moment. A list, not itertools.count, so a
# test can reset it.
_PROVIDER_TURN: list[int] = [0]


# ── Per-process circuit breaker for auth-failed providers ──
# 401/403 errors mean the key is invalid or revoked — retrying wastes
# tens of seconds per call. Mark the provider dead for the session.
_PROVIDER_CIRCUIT: dict = {"dead_until": {}}

_AUTH_ERROR_SEC = 24 * 3600  # mark dead for the rest of the session
LLM_CALL_TIMEOUT_SEC = cfg_int("ai_llm_timeout_sec", 600)  # hard per-call deadline on LLM provider I/O (default 10 min — free OpenRouter can take 2–10 min)


def _openrouter_models() -> list[str]:
    """
    Ordered list of OpenRouter models, tried in sequence inside one
    raw_completion() call — when the head model's rate limit / credits /
    availability fail, the next one is attempted transparently.

    Configured via system_config key `openrouter_models` (comma-separated).
    If unset: ["deepseek/deepseek-chat"] — unchanged historical behaviour.

    Suggested value (re-verified against the live OpenRouter catalog on
    2026-12-11; the catalog rotates, so re-check when calls start 404ing):

      meta/muse-ember-1.1:free,nvidia/nemotron-3-ultra-550b-a55b:free,nvidia/nemotron-3.5-super-vl:free,nvidia/nemotron-3.5-lightning:free,recursive/flint-v1.1:free,google/gemma-4-31b-it:free,google/gemma-4-26b-a4b-it:free,nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free,openrouter/free

    That is every free chat model worth trying, strongest-first as a starting
    order, with the meta router last because it truncated first in practice.
    Deliberately excluded: google/lyria-* (music generation, not chat),
    liquid/lfm-3-1.7b (1.7B, too small for structured decisions) and
    scaledown/toolcall (a tool-call specialist). Every included model has a
    >=32k completion cap, so truncation is reasoning spending the budget, not
    the model's own limit -- the per-model truncation memory in this module
    prunes whatever still fails.
    """
    raw = cfg("openrouter_models", "deepseek/deepseek-chat")
    models = [m.strip() for m in raw.split(",") if m.strip()]
    return models or ["deepseek/deepseek-chat"]


def _daily_quota_reset(e: Exception) -> float | None:
    """
    If `e` is OpenRouter's daily free-quota exhaustion (429) or a billing
    block (402), return the epoch second until which this model should be
    skipped. Otherwise None (transient errors stay retryable).

    Distinguishes:
    - Daily quota exhaustion (free_tier_daily, free-models-per-day) -> hours
    - TPM rate limits (tpm_rate_limit_exceeded) -> short backoff (10 min)
    - Other 429s with reset timestamp -> use that timestamp
    """
    low = f"{e}".lower()

    # Daily free quota exhausted — lasts until midnight IST / daily reset
    if "free-models-per-day" in low or "free_tier_daily" in low:
        m = re.search(r"x-ratelimit-reset['\"]?\s*:\s*['\"]?(\d{13})", low)
        if m:
            return int(m.group(1)) / 1000
        return time.time() + 6 * 3600   # no reset timestamp — assume hours

    # TPM (tokens per minute) rate limit from upstream provider — short backoff
    # Error contains: "tpm_rate_limit_exceeded", "upstream_provider_shared_pool"
    if "tpm_rate_limit_exceeded" in low or ("429" in low and "upstream_provider" in low):
        m = re.search(r"x-ratelimit-reset['\"]?\s*:\s*['\"]?(\d{13})", low)
        if m:
            return int(m.group(1)) / 1000
        return time.time() + 10 * 60    # 10 minutes — TPM limits reset quickly

    # Generic 429 with rate limit but no daily/TPM markers — assume transient
    if "429" in low and "rate limit" in low:
        m = re.search(r"x-ratelimit-reset['\"]?\s*:\s*['\"]?(\d{13})", low)
        if m:
            return int(m.group(1)) / 1000
        return time.time() + 5 * 60     # 5 minutes — conservative short backoff

    # Billing / credit exhaustion — effectively for the day
    if "402" in low and ("payment" in low or "credit" in low or "insufficient" in low):
        return time.time() + 24 * 3600

    return None


def _openrouter_attempt_order(configured: list[str]) -> list[str]:
    """
    Reorder `configured` for this process: last model that worked first,
    then the configured order, skipping models whose daily quota is
    already known to be exhausted this run. Returns [] when everything is
    exhausted so the caller can fail loudly instead of silently retrying
    a dead pool.
    """
    now = time.time()
    ordered: list[str] = []
    seen: set[str] = set()
    sticky = _OR_STATE["last_good"]
    if sticky and _OR_STATE["dead_until"].get(sticky, 0.0) <= now:
        ordered.append(sticky)
        seen.add(sticky)
    skipped: list[str] = []
    truncated: list[str] = []
    for m in configured:
        if m in seen:
            continue
        seen.add(m)
        if _OR_STATE["dead_until"].get(m, 0.0) > now:
            skipped.append(m)
            continue
        # A model that already hit finish_reason=length this run will do it
        # again -- same model, same max_tokens. Without this memory every
        # call retried the truncating model first, burning a request and a
        # full generation before falling through to the next one.
        if f"openrouter:{m}" in _TRUNCATED_MODELS:
            truncated.append(m)
            continue
        ordered.append(m)
    if skipped:
        logger.info(f"  openrouter: skipping models exhausted this run: {', '.join(skipped)}")
    if truncated:
        logger.info(f"  openrouter: skipping models that truncated this run: {', '.join(truncated)}")
    return ordered


def _openai_compat_once(client, model: str, prompt: str, max_tokens: int,
                        extra: dict, *, name: str, call_site: str,
                        framework: str | None) -> str:
    """One OpenAI-compatible chat completion, with usage logging.

    Raises on API error, unparseable response or empty content so the
    caller can decide whether to try the next model (openrouter) or the
    next provider (every other name, via raw_completion's outer loop).
    """
    from ai.usage_tracker import log_usage

    started_mono = time.monotonic()
    emit_trace(
        "model_started", name, model=model, call_site=call_site,
        max_tokens=max_tokens, framework=framework,
    )
    try:
        resp = client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
            **extra,
        )
        log_usage(call_site, name, model, resp, framework)
        choice = resp.choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        if finish_reason == "length":
            used = getattr(getattr(resp, "usage", None), "completion_tokens", "?")
            # RAISE, don't return the truncated text. Every caller of this
            # function expects a complete answer (most parse it as JSON), and a
            # half-written response can only fail later with a confusing
            # "Expecting ',' delimiter" from a parser that has no idea the
            # model was cut off. Raising here lets _raw_completion_for try the
            # next model / provider, which is the only recovery that can
            # actually produce a complete answer.
            raise RuntimeError(
                f"{name}/{model} response truncated at the token limit "
                f"(finish_reason=length, completion_tokens={used}, "
                f"max_tokens={max_tokens})")
        text = (choice.message.content or "").strip()
        if not text:
            raise RuntimeError(f"{name}/{model} returned empty content")

        usage = getattr(resp, "usage", None)
        emit_trace(
            "model_finished", name, model=model, call_site=call_site,
            max_tokens=max_tokens, framework=framework,
            elapsed_s=round(time.monotonic() - started_mono, 3),
            finish_reason=finish_reason,
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
            output_chars=len(text),
        )
        return text
    except Exception as e:
        emit_trace(
            "model_failed", name, model=model, call_site=call_site,
            max_tokens=max_tokens, framework=framework,
            elapsed_s=round(time.monotonic() - started_mono, 3),
            error_type=type(e).__name__,
        )
        raise


def _get_provider(name: str):
    from ai.providers.claude_provider   import ClaudeProvider
    from ai.providers.openai_provider   import OpenAIProvider
    from ai.providers.gemini_provider   import GeminiProvider
    from ai.providers.deepseek_provider import DeepSeekProvider
    from ai.providers.grok_provider     import GrokProvider
    from ai.providers.copilot_provider  import CopilotProvider
    from ai.providers.openrouter_provider import OpenRouterProvider
    from ai.providers.opencode_provider import OpenCodeProvider
    from ai.providers.ollama_provider   import OllamaProvider
    from ai.providers.ml_provider       import MLProvider

    providers = {
        "claude":    lambda: ClaudeProvider(AI_KEYS["claude"]),
        "openai":    lambda: OpenAIProvider(AI_KEYS["openai"]),
        "gemini":    lambda: GeminiProvider(AI_KEYS["gemini"]),
        "deepseek":  lambda: DeepSeekProvider(AI_KEYS["deepseek"]),
        "grok":      lambda: GrokProvider(AI_KEYS["grok"]),
        "copilot":   lambda: CopilotProvider(AI_KEYS["copilot"], AZURE_ENDPOINT, AZURE_DEPLOYMENT),
        "openrouter":lambda: OpenRouterProvider(AI_KEYS["openrouter"]),
        "opencode":  lambda: OpenCodeProvider(AI_KEYS["opencode"]),
        "ollama":    lambda: OllamaProvider(),
        "ml":        lambda: MLProvider(),
    }
    factory = providers.get(name)
    return factory() if factory else None


def _provider_chain() -> list[str]:
    """
    Ordered LLM provider chain: primary provider (from system_config.ai_provider)
    followed by ordered fallbacks (from system_config.ai_provider_fallback,
    comma-separated, defaults to "openrouter"). ML and disabled are skipped
    here — ML is handled as a separate fallback after all LLM providers fail.
    """
    primary = cfg("ai_provider", "disabled").lower()
    fallback_raw = cfg("ai_provider_fallback", "openrouter")
    fallback = [x.strip() for x in fallback_raw.split(",") if x.strip()]
    chain = []
    if primary != "disabled":
        chain.append(primary)
    chain.extend(p for p in fallback if p not in chain)
    return chain


def _balanced_chain(chain: list[str]) -> list[str]:
    """
    Alternate which of the two free pools is tried first.

    ai_provider/ai_provider_fallback is an ORDERED chain, so OpenRouter was
    always first and OpenCode only ever ran after OpenRouter had already
    spent a full truncated or rate-limited call. When both are configured,
    swap their positions on alternate calls: each pool's own model order is
    unchanged (strongest first), and a failed first pool still falls through
    to the other. No-op when only one of them is present.

    Toggle: ai_balance_free_providers (default true). The rotation is
    per-process, so a restart starts from the configured order.
    """
    if not chain or not cfg_bool("ai_balance_free_providers", True):
        return chain
    if "openrouter" not in chain or "opencode" not in chain:
        return chain
    balanced = list(chain)
    i, j = balanced.index("openrouter"), balanced.index("opencode")
    turn = _PROVIDER_TURN[0]
    _PROVIDER_TURN[0] = turn + 1
    if turn % 2:
        balanced[i], balanced[j] = balanced[j], balanced[i]
    return balanced


def _call_with_timeout(fn, args, timeout_sec: int):
    """Run fn(*args) in a daemon thread with a hard timeout.

    Mirrors the pattern used by swing's script_profiler and
    consistency_checker. The daemon thread keeps running after timeout,
    but the caller stops waiting.

    Logs a heartbeat every 30s while waiting so the operator can see
    which provider is being called and that the LLM call is still in
    progress (free OpenRouter can take 2–10 min).
    """
    result: dict = {}
    provider_name = args[0] if args and len(args) > 0 else "unknown"
    call_site = args[4] if len(args) > 4 else None
    trace_fields = {
        "call_site": call_site,
        "max_tokens": args[3] if len(args) > 3 else None,
        "timeout_sec": timeout_sec,
    }

    def _wrapper():
        try:
            result["value"] = fn(*args)
        except Exception:  # noqa: BLE001 — captured and re-raised below
            result["error"] = sys.exc_info()[1]

    t = threading.Thread(target=_wrapper, daemon=True)
    started_mono = time.monotonic()
    emit_trace("provider_started", provider_name, **trace_fields)
    t.start()
    waited = 0
    step = 30  # heartbeat every 30s
    while waited < timeout_sec:
        t.join(timeout=step)
        if not t.is_alive():
            break
        waited += step
        logger.info(
            f"  LLM call to {provider_name} still waiting on API response… "
            f"({waited}s elapsed, {timeout_sec}s timeout)"
        )
    elapsed_s = time.monotonic() - started_mono
    if t.is_alive():
        emit_trace(
            "provider_timed_out", provider_name, elapsed_s=round(elapsed_s, 3),
            **trace_fields,
        )
        raise TimeoutError(f"LLM call to {provider_name} exceeded {timeout_sec}s")
    if "error" in result:
        emit_trace(
            "provider_failed", provider_name, elapsed_s=round(elapsed_s, 3),
            error_type=type(result["error"]).__name__, **trace_fields,
        )
        raise result["error"]
    emit_trace(
        "provider_finished", provider_name, elapsed_s=round(elapsed_s, 3),
        **trace_fields,
    )
    return result.get("value")


def _is_auth_error(e: Exception) -> bool:
    """True when the error is a hard auth failure (bad key, leaked, no credits)."""
    msg = str(e).lower()
    is_401_403 = ("401" in msg) or ("403" in msg)
    auth_keywords = (
        "api key", "authentication", "invalid", "leaked",
        "credits", "permission-denied", "x-api-key",
    )
    return is_401_403 and any(kw in msg for kw in auth_keywords)


def _is_circuit_broken(name: str) -> bool:
    return _PROVIDER_CIRCUIT["dead_until"].get(name, 0.0) > time.time()


def _trip_circuit(name: str, until: float | None = None) -> None:
    _PROVIDER_CIRCUIT["dead_until"][name] = until or (
        time.time() + _AUTH_ERROR_SEC
    )
    logger.warning(
        f"  LLM provider {name} circuit tripped — skipping until "
        f"{time.strftime('%H:%M', time.localtime(_PROVIDER_CIRCUIT['dead_until'][name]))}"
    )


def analyze(stock_data: dict, context: dict) -> ConvictionResult:
    """
    Route to configured provider with an ordered LLM fallback chain, then
    ML → scraping → UNKNOWN. Provider set in system_config.ai_provider;
    fallbacks set in system_config.ai_provider_fallback.
    """
    provider_name = cfg("ai_provider", "disabled").lower()

    if provider_name == "disabled":
        return UNKNOWN_RESULT

    # Try LLM providers in order (primary → fallbacks), alternating the two
    # free pools when both are configured. Auto-switches on error or UNKNOWN
    # so a single exhausted/dead provider never kills the pipeline.
    for name in _balanced_chain(_provider_chain()):
        if name == "ml":
            continue
        provider = _get_provider(name)
        if provider and provider.is_available():
            result = provider.analyze_signal(stock_data, context)
            if result.conviction != "UNKNOWN":
                model_tag = getattr(result, "model", name)
                result.provider = f"{name}:{model_tag}"
                return result
            logger.warning(f"LLM provider {name} returned UNKNOWN — trying next")

    # ML fallback
    if cfg("ai_fallback_ml", "true").lower() == "true":
        from ai.providers.ml_provider import MLProvider
        ml = MLProvider()
        if ml.is_available():
            logger.debug(f"Using ML fallback for {stock_data.get('symbol')}")
            result = ml.analyze_signal(stock_data, context)
            result.fallback_used = True
            if result.conviction != "UNKNOWN":
                return result

    # Scraping fallback
    if cfg("ai_fallback_scraping", "true").lower() == "true":
        try:
            from ai.fallback.web_scraper     import get_news_for_symbol
            from ai.fallback.sentiment_scorer import score_news_list
            sym   = stock_data.get("symbol", "")
            news  = get_news_for_symbol(sym)
            score = score_news_list(news)
            sentiment = score["overall"]
            conviction = "HIGH" if sentiment == "POSITIVE" else ("LOW" if sentiment == "NEGATIVE" else "MEDIUM")
            return ConvictionResult(
                conviction=conviction,
                conviction_reason=f"Web scraping: {score['count']} headlines, sentiment={sentiment}",
                risks=["⚠️ Scraping fallback only — no technical analysis"] +
                      (["Upcoming results/event detected"] if score["risk_events"] else []),
                catalyst="Based on recent news headlines",
                suggested_action="WAIT",
                strategy_validation="Manual verification recommended",
                conflicts="NONE",
                ai_note=f"Scraped {score['count']} headlines, net sentiment score: {score['score']:.2f}",
                provider="web_scraping",
                fallback_used=True,
                confidence=0.3,
            )
        except Exception as e:
            logger.warning(f"Scraping fallback failed: {e}")

    return UNKNOWN_RESULT


def raw_completion(prompt: str, max_tokens: int = 1500,
                   call_site: str = "unknown", framework: str | None = None) -> str:
    """
    `call_site`/`framework` exist only for `usage_tracker.log_usage()`'s
    sake — a label naming which caller this is, so the token/cost
    visibility built 29-Aug-2026 can attribute spend correctly. Every
    caller should pass its own name; a caller that doesn't gets logged as
    "unknown" rather than crashing, since this is observability, not a
    contract.

    Tries LLM providers in the configured chain (primary → fallbacks) and
    returns the first successful completion. Auto-switches to the next
    provider if one errors out.
    """
    # No early bail here: `_provider_chain()` already resolves the primary
    # and its fallbacks, so a primary that is "disabled"/"ml" (or simply not
    # configured) must fall through to the next provider in the chain rather
    # than failing before the chain is even built — that early raise used to
    # leave `_call_ai()` unable to reach a live LLM through the fallback list.
    last_error = None
    for name in _balanced_chain(_provider_chain()):
        if name == "ml":
            continue
        if _is_circuit_broken(name):
            continue
        provider = _get_provider(name)
        if not provider or not provider.is_available():
            continue
        try:
            logger.info(
                f"  Calling LLM provider {name} (timeout {LLM_CALL_TIMEOUT_SEC}s)…"
            )
            return _call_with_timeout(
                _raw_completion_for,
                (name, provider, prompt, max_tokens, call_site, framework),
                LLM_CALL_TIMEOUT_SEC,
            )
        except TimeoutError as e:
            last_error = e
            logger.warning(
                f"raw_completion provider {name} timed out after "
                f"{LLM_CALL_TIMEOUT_SEC}s — trying next: {e}"
            )
        except Exception as e:
            last_error = e
            if _is_auth_error(e):
                _trip_circuit(name)
            logger.warning(f"raw_completion provider {name} failed — trying next: {e}")

    if last_error:
        raise RuntimeError(
            f"All LLM providers in chain failed — last error: {last_error}"
        )
    raise RuntimeError("No LLM provider available in chain")


def _raw_completion_for(name: str, provider, prompt: str, max_tokens: int,
                        call_site: str, framework: str | None) -> str:
    """Single-attempt completion for one OpenAI/Anthropic/Google provider."""
    from ai.usage_tracker import log_usage

    # ── Claude ────────────────────────────────────────────────────────────
    if name == "claude":
        import anthropic
        client = anthropic.Anthropic(api_key=provider.api_key)
        msg = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        log_usage(call_site, "claude", "claude-sonnet-4-20250514", msg, framework)
        return msg.content[0].text.strip()

    # ── Gemini ────────────────────────────────────────────────────────────
    if name == "gemini":
        import google.generativeai as genai
        genai.configure(api_key=provider.api_key)
        model_name = getattr(provider, "model", None) or "gemini-2.0-flash"
        model_obj = genai.GenerativeModel(model_name)
        resp = model_obj.generate_content(prompt)
        log_usage(call_site, "gemini", model_name, resp, framework)
        return resp.text.strip()

    # ── OpenAI-compatible: openai / deepseek / grok / copilot /
    #    openrouter / opencode ─
    # DeepSeek and Grok use the OpenAI SDK but point to different base URLs.
    # Copilot sets base_url via its constructor from AZURE_ENDPOINT.
    # OpenAI uses base_url=None which defaults to api.openai.com.
    # OpenRouter uses base_url https://openrouter.ai/api/v1.
    # OpenCode uses https://opencode.ai/inference/openai/v1.
    if name in ("openai", "deepseek", "grok", "copilot", "openrouter", "opencode"):
        import openai
        _base_urls = {
            "deepseek":  "https://api.deepseek.com",
            "grok":      "https://api.x.ai/v1",
            "openrouter":"https://openrouter.ai/api/v1",
            "opencode":  "https://opencode.ai/inference/openai/v1",
        }
        _models = {
            "openai":   "gpt-4o-mini",
            "deepseek": "deepseek-v4-flash",
            "grok":     "grok-2-latest",
            "copilot":  "gpt-4o",
            "openrouter": "deepseek/deepseek-chat",
        }
        client = openai.OpenAI(
            api_key=provider.api_key,
            base_url=getattr(provider, "base_url", None) or _base_urls.get(name),
        )
        configured_model = getattr(provider, "model", None)
        default_model = configured_model or _models.get(name, "gpt-4o-mini")
        # OpenRouter gets an ordered list of models (see _openrouter_models):
        # if the head model is rate-limited / out of credits / unavailable,
        # the next is tried automatically so the caller never notices.
        # OpenCode Zen gets the same treatment from its own verified free
        # list. Every other provider gets its historical single attempt —
        # their failures are handled by raw_completion's outer provider chain.
        if name == "openrouter" and not configured_model:
            models = _openrouter_attempt_order(_openrouter_models())
            if not models:
                raise RuntimeError(
                    "openrouter: every configured model is exhausted for "
                    "today's free quota (429/402) — nothing to try until "
                    "the daily reset or credits are added")
        elif name == "opencode" and not configured_model:
            from ai.providers.opencode_provider import OPENCODE_FREE_MODELS
            models = [m for m in OPENCODE_FREE_MODELS
                      if f"opencode:{m}" not in _TRUNCATED_MODELS]
            if not models:
                raise RuntimeError(
                    "opencode: every free model truncated this run — nothing "
                    "to try until the next restart")
        else:
            models = [default_model]

        for i, model in enumerate(models):
            extra: dict = {}
            if name == "deepseek" and not cfg_bool("ai_thinking_enabled", False):
                extra["extra_body"] = {"thinking": {"type": "disabled"}}
            try:
                text = _openai_compat_once(
                    client, model, prompt, max_tokens, extra,
                    name=name, call_site=call_site, framework=framework,
                )
                if name == "openrouter":
                    _OR_STATE["last_good"] = model
                return text
            except Exception as e:
                if (name in ("openrouter", "opencode")
                        and "response truncated at the token limit" in str(e)):
                    _TRUNCATED_MODELS.add(f"{name}:{model}")
                    logger.warning(
                        f"  {name} model {model} hit the token limit at "
                        f"max_tokens={max_tokens} — skipping it for the rest "
                        f"of this run")
                if name in ("openrouter", "opencode"):
                    if name == "openrouter":
                        until = _daily_quota_reset(e)
                        if until is not None:
                            _OR_STATE["dead_until"][model] = until
                            logger.warning(
                                f"  openrouter model {model} quota exhausted — "
                                f"skipping for the rest of this run (until "
                                f"{time.strftime('%H:%M', time.localtime(until))})")
                    if i < len(models) - 1:
                        logger.warning(
                            f"  {name} model {model} failed — trying next: {e}")
                        continue
                    raise
                raise
        # Unreachable (the last iteration either returns or raises), but kept
        # so the control flow is obvious to readers and linters.
        raise RuntimeError("raw_completion: no model succeeded")

    raise RuntimeError(f"raw_completion not implemented for provider: {name}")


def is_ai_available() -> bool:
    """
    Returns True if a non-ML LLM provider is configured and has an API key.
    Used by evolution_tracker.py to decide whether to attempt proposal generation.
    """
    provider_name = cfg("ai_provider", "disabled").lower()
    if provider_name in ("disabled", "ml"):
        return False
    provider = _get_provider(provider_name)
    return bool(provider and provider.is_available())