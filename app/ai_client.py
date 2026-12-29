"""AI decision module - calls LLM via OpenAI-compatible API"""

import json
import logging
import math
import os
import re
import warnings
warnings.filterwarnings("ignore", message="Unverified HTTPS request")
import httpx
from app.config import decrypt_value, settings
from app.models import SessionLocal, SystemConfig

logger = logging.getLogger(__name__)

VALID_ACTIONS = {"long", "short", "close_long", "close_short", "hold"}
DEFAULT_AI_MAX_TOKENS = 2048
MIN_AI_MAX_TOKENS = 256
MAX_AI_MAX_TOKENS = 16384


class AIResponseTruncatedError(RuntimeError):
    """Raised when AI response content is empty due to reasoning tokens exhausting max_tokens."""


def parse_ai_max_tokens(raw) -> int | None:
    """Parse an AI max_tokens value in [256, 16384], or return None if invalid."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            val = int(text)
        except ValueError:
            return None
    else:
        return None
    if MIN_AI_MAX_TOKENS <= val <= MAX_AI_MAX_TOKENS:
        return val
    return None


def normalize_ai_max_tokens(raw, default: int = DEFAULT_AI_MAX_TOKENS) -> int:
    """Normalize AI max_tokens into [256, 16384]; invalid values safely fall back to default."""
    parsed = parse_ai_max_tokens(raw)
    return parsed if parsed is not None else default


def _resolve_max_tokens(max_tokens: int | str | None = None) -> int:
    """Resolve effective max_tokens: explicit arg > AI_MAX_TOKENS env > settings.ai_max_tokens > 2048.

    Valid range is [256, 16384]. Invalid or out-of-range values safely fall back to 2048.
    """
    if max_tokens is not None:
        parsed = parse_ai_max_tokens(max_tokens)
        if parsed is not None:
            return parsed
        logger.warning(
            "Invalid max_tokens argument %r (expected integer in [%d, %d]), falling back to %d",
            max_tokens,
            MIN_AI_MAX_TOKENS,
            MAX_AI_MAX_TOKENS,
            DEFAULT_AI_MAX_TOKENS,
        )
        return DEFAULT_AI_MAX_TOKENS

    env_val = os.environ.get("AI_MAX_TOKENS")
    if env_val is not None and env_val.strip() != "":
        parsed = parse_ai_max_tokens(env_val)
        if parsed is not None:
            return parsed
        logger.warning(
            "Invalid AI_MAX_TOKENS env value %r (expected integer in [%d, %d]), falling back to %d",
            env_val,
            MIN_AI_MAX_TOKENS,
            MAX_AI_MAX_TOKENS,
            DEFAULT_AI_MAX_TOKENS,
        )
        return DEFAULT_AI_MAX_TOKENS

    cfg_val = getattr(settings, "ai_max_tokens", DEFAULT_AI_MAX_TOKENS)
    return normalize_ai_max_tokens(cfg_val, default=DEFAULT_AI_MAX_TOKENS)


def _get_ai_config(strategy) -> dict:
    """Resolve AI config: strategy override > global defaults."""
    db = SessionLocal()
    try:
        sys_cfg = db.query(SystemConfig).first()

        provider = strategy.ai_provider or (sys_cfg.ai_default_provider if sys_cfg else "deepseek")
        api_key = decrypt_value(strategy.ai_api_key_enc) if strategy.ai_api_key_enc else (
            decrypt_value(sys_cfg.ai_default_api_key_enc) if sys_cfg else ""
        )
        base_url = strategy.ai_base_url or (sys_cfg.ai_default_base_url if sys_cfg else "")
        model = strategy.ai_model or (sys_cfg.ai_default_model if sys_cfg else "deepseek-chat")

        return {
            "provider": provider,
            "api_key": api_key,
            "base_url": base_url.rstrip("/"),
            "model": model,
        }
    finally:
        db.close()


def call_ai(strategy, prompt: str, max_tokens: int | None = None) -> dict | None:
    """
    Call AI model and parse the JSON response.
    Returns parsed dict with keys: action, symbol, confidence, reasoning.
    Returns None on failure.
    Raises AIResponseTruncatedError when response content is empty and either
    finish_reason == "length" or reasoning_content is present.
    """
    ai_cfg = _get_ai_config(strategy)

    if not ai_cfg["base_url"]:
        logger.error(f"Strategy {strategy.id}: AI base URL not configured")
        return None
    # 本地模型（Ollama/vLLM/LocalAI）可以没有 API Key
    if ai_cfg["provider"] != "local" and not ai_cfg["api_key"]:
        logger.error(f"Strategy {strategy.id}: AI API key not configured for provider '{ai_cfg['provider']}'")
        return None

    resolved_max_tokens = _resolve_max_tokens(max_tokens)
    url = f"{ai_cfg['base_url']}/chat/completions"
    headers = {
        "Content-Type": "application/json",
    }
    if ai_cfg["api_key"]:
        headers["Authorization"] = f"Bearer {ai_cfg['api_key']}"
    payload = {
        "model": ai_cfg["model"],
        "messages": [
            {
                "role": "system",
                "content": "你是一个专业的加密货币交易分析师。你必须严格按照JSON格式返回分析结果，不要包含任何其他文字。"
            },
            {
                "role": "user",
                "content": prompt,
            }
        ],
        "temperature": 0.3,
        "max_tokens": resolved_max_tokens,
    }

    try:
        transport = httpx.HTTPTransport(retries=2)
        with httpx.Client(timeout=60.0, verify=True, transport=transport, trust_env=False) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        choices = data.get("choices")
        choice0 = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = choice0.get("message") if isinstance(choice0.get("message"), dict) else {}
        raw_content = message.get("content")
        content = raw_content if isinstance(raw_content, str) else ("" if raw_content is None else str(raw_content))
        finish_reason = str(choice0.get("finish_reason") or "").strip().lower()
        reasoning_content = message.get("reasoning_content")
        has_reasoning = (
            isinstance(reasoning_content, str) and bool(reasoning_content.strip())
        ) or (
            reasoning_content is not None and not isinstance(reasoning_content, str) and bool(reasoning_content)
        )

        if not content.strip() and (finish_reason == "length" or has_reasoning):
            detail_parts = [f"max_tokens={resolved_max_tokens}"]
            if finish_reason:
                detail_parts.append(f"finish_reason={finish_reason}")
            if has_reasoning:
                reasoning_len = (
                    len(reasoning_content.strip())
                    if isinstance(reasoning_content, str)
                    else len(str(reasoning_content))
                )
                detail_parts.append(f"reasoning_content_chars={reasoning_len}")
            msg = (
                f"AI 响应正文 content 为空（{', '.join(detail_parts)}）："
                f"推理 token 占满 max_tokens 导致正文为空/截断，请调大 AI_MAX_TOKENS 或切换非推理模型"
            )
            logger.error(f"Strategy {strategy.id}: {msg}")
            raise AIResponseTruncatedError(msg)

        logger.info(f"AI raw response for strategy {strategy.id}: {content[:300]}")

        return _parse_ai_response(content)

    except AIResponseTruncatedError:
        raise
    except httpx.TimeoutException:
        logger.error(f"AI call timeout for strategy {strategy.id}")
        return None
    except httpx.HTTPStatusError as e:
        logger.error(f"AI HTTP error for strategy {strategy.id}: {e.response.status_code} {e.response.text[:200]}")
        return None
    except Exception as e:
        logger.error(f"AI call failed for strategy {strategy.id}: {e}")
        return None


def _normalize_confidence(raw) -> int:
    """Normalize AI confidence to an integer clamped to [0, 100].

    Accepts ints, floats, numeric strings, and percentage strings like "85%".
    Booleans, None, NaN, Inf, and unparseable values safely fall back to 0.
    """
    if raw is None or isinstance(raw, bool):
        return 0

    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return 0
        if text.endswith("%") or text.endswith("％"):
            text = text[:-1].strip()
            if not text:
                return 0
        try:
            val = float(text)
        except ValueError:
            return 0
    else:
        return 0

    if not math.isfinite(val):
        return 0
    if val <= 0.0:
        return 0
    if val >= 100.0:
        return 100
    return int(val)


def _parse_ai_response(content: str) -> dict | None:
    """Parse AI response to extract JSON decision."""
    # Try to extract JSON from the response
    # The AI might wrap it in ```json ... ``` or return plain JSON
    content = content.strip()

    # Remove markdown code blocks
    json_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', content, re.DOTALL)
    if json_match:
        content = json_match.group(1)
    else:
        # Try to find a JSON object directly
        json_match = re.search(r'\{[^{}]*"action"[^{}]*\}', content, re.DOTALL)
        if json_match:
            content = json_match.group(0)

    try:
        result = json.loads(content)
    except json.JSONDecodeError:
        logger.error(f"Failed to parse AI JSON: {content[:200]}")
        return None

    if not isinstance(result, dict):
        logger.error(f"AI JSON root is not an object: {type(result).__name__}")
        return None

    # Validate required fields
    action = str(result.get("action") or "").lower().strip()
    if action not in VALID_ACTIONS:
        logger.error(f"Invalid action '{action}' from AI")
        return None

    return {
        "action": action,
        "symbol": result.get("symbol", ""),
        "confidence": _normalize_confidence(result.get("confidence", 0)),
        "reasoning": str(result.get("reasoning", "")),
        "tp_price": result.get("tp_price"),   # None when hold/close
        "sl_price": result.get("sl_price"),   # None when hold/close
    }
