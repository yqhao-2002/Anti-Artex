"""Shared Anthropic-compatible client for the two management-side agents."""
from __future__ import annotations

import ipaddress
import json
import os
import urllib.request
from urllib.parse import urlsplit

from .model_config import generation_options


class AnthropicModel:
    def __init__(self, base_url: str, token: str, model: str,
                 prefix: str, allow_private_http: bool = False):
        parsed = urlsplit(base_url)
        private_http = False
        if parsed.scheme == "http" and allow_private_http:
            try:
                private_http = ipaddress.ip_address(parsed.hostname or "").is_private
            except ValueError:
                pass
        if parsed.scheme != "https" and not private_http:
            raise ValueError("Model URL requires HTTPS or explicit private HTTP opt-in")
        if not token or not model:
            raise ValueError("Model token and name are required")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.model = model
        self.prefix = prefix
        self.private_http = private_http

    @classmethod
    def from_env(cls, prefix: str):
        base = os.getenv(prefix + "_BASE_URL")
        token = os.getenv(prefix + "_TOKEN")
        model = os.getenv(prefix + "_NAME")
        if not (base and token and model):
            return None
        return cls(base, token, model, prefix,
                   allow_private_http=os.getenv(prefix + "_ALLOW_PRIVATE_HTTP") == "1")

    def json(self, prompt: str, default_max_tokens: int = 4096,
             timeout: int = 120, required: tuple[str, ...] = ()) -> dict:
        payload = {
            "model": self.model,
            **generation_options(default_max_tokens, self.prefix),
            "messages": [{"role": "user", "content": prompt}],
        }
        request = urllib.request.Request(
            self.base_url + "/v1/messages",
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
                "x-api-key": self.token,
            },
            method="POST",
        )
        opener = (urllib.request.build_opener(urllib.request.ProxyHandler({}))
                  if self.private_http else urllib.request.build_opener())
        with opener.open(request, timeout=timeout) as response:
            result = json.load(response)
        text = "".join(
            item.get("text", "") for item in result.get("content", [])
            if isinstance(item, dict) and item.get("type") == "text"
        )[:100000]
        decoder = json.JSONDecoder()
        for index, char in enumerate(text):
            if char != "{":
                continue
            try:
                value, _ = decoder.raw_decode(text[index:])
            except ValueError:
                continue
            if isinstance(value, dict) and all(key in value for key in required):
                return value
        raise ValueError(
            "Model returned no usable JSON object "
            f"(stop_reason={result.get('stop_reason')})"
        )
