"""Optional limits for Anthropic-compatible management model requests."""
import os


def generation_options(default_max_tokens: int, prefix: str = "ANTI_ARTEX_BUILD_MODEL") -> dict:
    raw = os.getenv(prefix + "_MAX_TOKENS")
    try:
        max_tokens = int(raw) if raw else default_max_tokens
    except ValueError as exc:
        raise ValueError("Invalid model token limit") from exc
    if not 512 <= max_tokens <= 32768:
        raise ValueError("Model token limit must be 512..32768")
    options = {"max_tokens": max_tokens}
    thinking = os.getenv(prefix + "_THINKING")
    if thinking:
        if thinking not in ("enabled", "disabled"):
            raise ValueError("Invalid model thinking mode")
        options["thinking"] = {"type": thinking}
    effort = os.getenv(prefix + "_EFFORT")
    if effort:
        if effort not in ("low", "medium", "high"):
            raise ValueError("Invalid model effort")
        options["output_config"] = {"effort": effort}
    return options
