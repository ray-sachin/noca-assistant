"""Small HTTP adapter and quota-aware key pool; no vendor SDK required.

Responses are buffered before release. A failed request cannot expose half of an
action plan, then silently replay that plan through a fallback provider.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class ProviderError(RuntimeError):
    """An intentionally generic error; provider response bodies are never shown."""

    def __init__(self, code: str, *, attempts: int = 0, status: int | None = None):
        self.code = code
        self.attempts = attempts
        self.status = status
        super().__init__(f"Provider request failed: {code} (attempts: {attempts}).")


@dataclass(frozen=True)
class KeyConfig:
    env: str
    quota_scope: str = ""

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.env):
            raise ValueError("Key configuration must reference an environment variable.")


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    kind: str
    model: str
    base_url: str
    keys: tuple[KeyConfig, ...]
    supports_images: bool = True

    def __post_init__(self):
        if self.kind not in {"openai", "gemini"}:
            raise ValueError("Provider kind must be openai or gemini.")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", self.name):
            raise ValueError("Provider name must be a short identifier.")
        if not self.model or len(self.model) > 200 or any(ord(c) < 32 for c in self.model):
            raise ValueError("A valid model identifier is required.")
        if any(ord(c) <= 32 for c in self.base_url):
            raise ValueError("Provider URL cannot contain whitespace or controls.")
        parsed = urlsplit(self.base_url)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Provider URL cannot contain credentials, query or fragment.")
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if not parsed.hostname or (parsed.scheme != "https" and not (local and parsed.scheme == "http")):
            raise ValueError("Provider URL requires HTTPS (HTTP is allowed only on loopback).")
        if not self.keys:
            raise ValueError("At least one environment-referenced key is required.")


@dataclass(frozen=True)
class RequestSpec:
    url: str
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)
    timeout: float = 30


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    body: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class Completion:
    text: str = field(repr=False)
    provider: str
    model: str
    key_env: str
    attempts: int
    usage: Mapping[str, object] = field(default_factory=dict, repr=False)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect must never forward a credential to a different server.
        return None


def _transport(request: RequestSpec) -> HttpResponse:
    req = Request(request.url, data=request.body, headers=dict(request.headers), method="POST")
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(req, timeout=request.timeout) as response:
            body = response.read(8 * 1024 * 1024 + 1)
            if len(body) > 8 * 1024 * 1024:
                raise ProviderError("response_too_large")
            return HttpResponse(response.status, dict(response.headers), body)
    except HTTPError as error:
        # Do not read or display error bodies: upstream may echo the key/prompt.
        try:
            return HttpResponse(error.code, dict(error.headers))
        finally:
            error.close()
    except (URLError, TimeoutError, OSError):
        raise ProviderError("network_error") from None


def _retry_after(headers: Mapping[str, str], default: float) -> float:
    value = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
    if value is None:
        return default
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return default
    return max(1.0, seconds) if math.isfinite(seconds) else default


def _gemini_content(messages: list[dict]) -> dict:
    contents = []
    instructions = []
    for message in messages:
        role = message.get("role")
        content = message.get("content", "")
        parts = []
        if isinstance(content, str):
            parts.append({"text": content})
        elif isinstance(content, list):
            for part in content:
                if part.get("type") == "text":
                    parts.append({"text": str(part.get("text", ""))})
                elif part.get("type") == "image_url":
                    image_url = part.get("image_url", {})
                    value = image_url.get("url", "") if isinstance(image_url, dict) else ""
                    match = re.fullmatch(r"data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=\r\n]+)", value)
                    if not match:
                        raise ProviderError("unsupported_image")
                    parts.append({"inlineData": {"mimeType": match[1], "data": match[2]}})
                else:
                    raise ProviderError("unsupported_content")
        else:
            raise ProviderError("unsupported_content")
        if role in {"system", "developer"}:
            if any("text" not in part for part in parts):
                raise ProviderError("unsupported_content")
            instructions.extend(parts)
        elif role in {"user", "assistant"}:
            contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})
        else:
            raise ProviderError("unsupported_role")
    payload = {"contents": contents}
    if instructions:
        payload["systemInstruction"] = {"parts": instructions}
    return payload


class ProviderRouter:
    """Route once per key with bounded work and shared-quota cooldowns.

    `quota_scope` identifies a provider account/project, not a credential. Empty
    scope conservatively groups all keys for the same provider kind and origin.
    It must not be set per key merely to bypass a shared project quota.
    """

    def __init__(self, providers, *, strategy="fallback", timeout=30.0,
                 max_attempts=6, cooldown=60.0, environ=None,
                 transport: Callable[[RequestSpec], HttpResponse] | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.providers = tuple(providers)
        if not self.providers or len({p.name for p in self.providers}) != len(self.providers):
            raise ValueError("Configure at least one provider with unique names.")
        if strategy not in {"fallback", "round-robin", "round_robin"}:
            raise ValueError("Strategy must be fallback or round-robin.")
        if not 0 < timeout <= 120 or not 1 <= max_attempts <= 32 or not 1 <= cooldown <= 86400:
            raise ValueError("Invalid timeout, attempt budget or cooldown.")
        self.strategy = strategy
        self.timeout = float(timeout)
        self.max_attempts = int(max_attempts)
        self.cooldown = float(cooldown)
        self._environ = os.environ if environ is None else environ
        self._transport = transport or _transport
        self._clock = clock
        self._lock = threading.RLock()
        self._cursor = 0
        self._blocked_keys: set[tuple[str, str]] = set()
        self._cooldowns: dict[tuple[str, str], float] = {}

    def _scope(self, provider, key):
        origin = urlsplit(provider.base_url).netloc.lower()
        return (provider.kind + ":" + origin, key.quota_scope or "default")

    def status(self) -> list[dict]:
        """Safe diagnostics: key variable names and availability, never values."""
        with self._lock:
            return [
                {"provider": p.name, "model": p.model, "key_env": k.env,
                 "configured": bool(self._environ.get(k.env, "").strip()),
                 "disabled": (p.name, k.env) in self._blocked_keys,
                 "cooldown_seconds": max(0, round(self._cooldowns.get(self._scope(p, k), 0) - self._clock(), 1))}
                for p in self.providers for k in p.keys
            ]

    def _candidates(self):
        with self._lock:
            candidates = [(p, k) for p in self.providers for k in p.keys]
            if self.strategy != "fallback":
                shift = self._cursor % len(candidates)
                candidates = candidates[shift:] + candidates[:shift]
                self._cursor += 1
            return candidates

    def complete(self, messages: list[dict], *, max_tokens=1024, temperature=0.2,
                 require_images=False, cancel=None) -> Completion:
        if not messages or not isinstance(messages, list):
            raise ValueError("At least one chat message is required.")
        if not 1 <= max_tokens <= 32768 or not 0 <= temperature <= 2:
            raise ValueError("Invalid generation budget.")
        # Infer vision need rather than relying on callers to remember the flag.
        needs_images = require_images or any(
            isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"])
            for m in messages
        )
        attempts = 0
        last_code = "no_available_keys"
        last_status = None
        for provider, key in self._candidates():
            if cancel is not None and cancel.is_set():
                raise ProviderError("cancelled", attempts=attempts)
            if attempts >= self.max_attempts:
                break
            with self._lock:
                if (provider.name, key.env) in self._blocked_keys:
                    continue
                if self._cooldowns.get(self._scope(provider, key), 0) > self._clock():
                    continue
            if needs_images and not provider.supports_images:
                continue
            secret = self._environ.get(key.env, "").strip()
            if not secret:
                continue
            if "\r" in secret or "\n" in secret:
                raise ProviderError("invalid_key_value", attempts=attempts)
            base = provider.base_url.rstrip("/")
            if provider.kind == "gemini":
                payload = _gemini_content(messages)
                payload["generationConfig"] = {"maxOutputTokens": max_tokens, "temperature": temperature}
                url = f"{base}/models/{quote(provider.model.removeprefix('models/'), safe='')}:generateContent"
                headers = {"x-goog-api-key": secret, "Content-Type": "application/json"}
            else:
                payload = {"model": provider.model, "messages": messages, "max_tokens": max_tokens,
                           "temperature": temperature, "stream": False}
                url = f"{base}/chat/completions"
                headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
            request = RequestSpec(url, headers, json.dumps(payload).encode("utf-8"), self.timeout)
            attempts += 1
            try:
                response = self._transport(request)
            except ProviderError as error:
                last_code = error.code
                continue
            except Exception:
                # Third-party transport exceptions may contain URLs or credentials.
                last_code = "transport_error"
                continue
            if cancel is not None and cancel.is_set():
                raise ProviderError("cancelled", attempts=attempts)
            last_status = response.status
            if response.status == 401:
                with self._lock:
                    self._blocked_keys.add((provider.name, key.env))
                last_code = "authentication_failed"
                continue
            if response.status in {402, 403, 429} or response.status >= 500:
                delay = _retry_after(response.headers, self.cooldown)
                if response.status in {402, 403}:
                    delay = max(delay, 86400.0)
                with self._lock:
                    self._cooldowns[self._scope(provider, key)] = self._clock() + delay
                last_code = "quota_or_access_limited" if response.status < 500 else "upstream_unavailable"
                continue
            if response.status != 200:
                # Invalid model/input won't improve by retrying other keys.
                raise ProviderError("request_rejected", attempts=attempts, status=response.status)
            try:
                data = json.loads(response.body)
                if provider.kind == "gemini":
                    candidate = data["candidates"][0]
                    finish = candidate.get("finishReason", "STOP")
                    text = "".join(p.get("text", "") for p in candidate["content"]["parts"] if not p.get("thought"))
                    usage = data.get("usageMetadata", {})
                    truncated = finish == "MAX_TOKENS"
                    blocked = finish not in {"STOP", "MAX_TOKENS"}
                else:
                    choice = data["choices"][0]
                    text = choice["message"]["content"]
                    usage = data.get("usage", {})
                    truncated = choice.get("finish_reason") == "length"
                    blocked = choice.get("finish_reason") == "content_filter"
                if truncated:
                    raise ProviderError("truncated_response", attempts=attempts)
                if blocked:
                    raise ProviderError("blocked_response", attempts=attempts)
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("empty")
            except ProviderError:
                raise
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                raise ProviderError("invalid_response", attempts=attempts) from None
            return Completion(text, provider.name, provider.model, key.env, attempts, usage)
        raise ProviderError(last_code, attempts=attempts, status=last_status)

    async def acomplete(self, messages: list[dict], **kwargs) -> Completion:
        """Keep event loops responsive; cancellation is checked before/after I/O.

        urllib I/O itself ends on response or the configured socket timeout.
        Cancelling this coroutine does not forcibly stop a socket in its thread.
        """
        return await asyncio.to_thread(self.complete, messages, **kwargs)
