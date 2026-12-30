"""Optional limits for Anthropic-compatible build-time model requests."""
import os


def generation_options(default_max_tokens: int) -> dict:
    raw = os.getenv("ANTI_ARTEX_BUILD_MODEL_MAX_TOKENS")
    try:
        max_tokens = int(raw) if raw else default_max_tokens
    except ValueError as exc:
        raise ValueError("Invalid build model token limit") from exc
    if not 512 <= max_tokens <= 32768:
        raise ValueError("Build model token limit must be 512..32768")
    options = {"max_tokens": max_tokens}
    thinking = os.getenv("ANTI_ARTEX_BUILD_MODEL_THINKING")
    if thinking:
        if thinking not in ("enabled", "disabled"):
            raise ValueError("Invalid build model thinking mode")
        options["thinking"] = {"type": thinking}
    effort = os.getenv("ANTI_ARTEX_BUILD_MODEL_EFFORT")
    if effort:
        if effort not in ("low", "medium", "high"):
            raise ValueError("Invalid build model effort")
        options["output_config"] = {"effort": effort}
    return options
