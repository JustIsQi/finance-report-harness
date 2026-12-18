"""One explicitly configured, OpenAI-compatible chat endpoint."""

from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
import os
from pathlib import Path
import time
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv

from .errors import AdmissionTimeout, RouteUnavailableError


@dataclass(frozen=True)
class Settings:
    base_url: str
    model: str
    api_key: str = field(repr=False)


def load_settings() -> Settings:
    load_dotenv(Path.cwd() / ".env", interpolate=False)
    names = ("DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL", "DEEPSEEK_API_KEY")
    values = [os.environ.get(name, "").strip() for name in names]
    missing = [key for key, value in zip(names, values) if not value]
    if missing:
        raise ValueError("Missing settings: " + ", ".join(missing))
    url, model, key = values
    parsed = urlsplit(url)
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or not (parsed.scheme == "https" or (local and parsed.scheme == "http"))
    ):
        raise ValueError(
            "Use an HTTPS API base URL without credentials, query or fragment"
        )
    return Settings(url.rstrip("/"), model, key)


def provider_key(url: str) -> str:
    return sha256(url.encode()).hexdigest()[:16]


def infer_model_family(model: str) -> str:
    return "deepseek" if model.lower().startswith("deepseek") else "compatible"


class ChatClient:
    def __init__(self, config: Settings):
        self.config = config

    def chat(
        self,
        messages,
        *,
        tools=None,
        temperature=None,
        deadline=None,
        max_completion_tokens=None,
        return_route_meta=False,
        **kwargs,
    ):
        timeout = 300 if deadline is None else min(300, deadline - time.monotonic())
        if timeout <= 0:
            raise AdmissionTimeout("Session deadline passed")
        cfg = self.config
        family = infer_model_family(cfg.model)
        payload = {"model": cfg.model, "messages": messages, "stream": False}
        if family == "deepseek":
            payload["thinking"] = {"type": "disabled"}
        if temperature is not None:
            payload["temperature"] = temperature
        if tools:
            payload["tools"] = tools
        if max_completion_tokens:
            payload["max_tokens"] = max_completion_tokens
        try:
            response = httpx.post(
                cfg.base_url + "/chat/completions",
                headers={"Authorization": "Bearer " + cfg.api_key},
                json=payload,
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            )
        except httpx.HTTPError:
            raise RouteUnavailableError("Model request failed") from None
        if response.status_code != 200:
            raise RouteUnavailableError(f"Model returned HTTP {response.status_code}")
        try:
            data = response.json()
            choice = data["choices"][0]
            if choice.get("finish_reason") not in ("stop", "tool_calls"):
                raise RouteUnavailableError("Incomplete model response")
            msg = choice["message"]
            if not msg.get("content") and not msg.get("tool_calls"):
                raise RouteUnavailableError("Empty model response")
            usage = data.get("usage") or {}
        except (ValueError, TypeError, IndexError, KeyError, AttributeError):
            raise RouteUnavailableError("Malformed model response") from None
        meta = {
            "tier": "configured",
            "family": family,
            "model": cfg.model,
            "provider": provider_key(cfg.base_url),
            "response_model": data.get("model"),
        }
        return (msg, usage, meta) if return_route_meta else (msg, usage)


@lru_cache(maxsize=1)
def get_shared_client():
    return ChatClient(load_settings())
