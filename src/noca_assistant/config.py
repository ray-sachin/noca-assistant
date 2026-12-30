"""Load explicit local configuration without evaluating or exposing secrets."""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .providers import KeyConfig, ProviderConfig, ProviderRouter


@dataclass(frozen=True)
class Settings:
    providers: tuple[ProviderConfig, ...]
    strategy: str = "fallback"
    timeout: float = 20
    max_attempts: int = 3
    cooldown: float = 60
    max_seconds: int = 120
    max_turns: int = 8
    max_tokens: int = 2048
    max_requests: int = 24
    native_client: str = ".local/native/release/freefall-windows.exe"

    def router(self, environ=None):
        return ProviderRouter(self.providers, strategy=self.strategy, timeout=self.timeout,
                              max_attempts=self.max_attempts, cooldown=self.cooldown, environ=environ)

    def destinations(self):
        return ", ".join(f"{p.name} ({p.base_url})" for p in self.providers)


def _bounded(data, name, default, low, high, *, integer=False):
    value = data.get(name, default)
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not low <= value <= high or not math.isfinite(value)):
        raise ValueError(f"Invalid {name} budget.")
    if integer and not isinstance(value, int):
        raise ValueError(f"{name} must be an integer.")
    return value


def _read_bounded(path: str | Path) -> bytes:
    with Path(path).open("rb") as source:
        raw = source.read(65537)
    if len(raw) > 65536:
        raise ValueError("Local configuration file is too large.")
    return raw


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate configuration field.")
        result[name] = value
    return result


def load_settings(path: str | Path) -> Settings:
    raw = _read_bounded(path)
    try:
        data = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeError, RecursionError, json.JSONDecodeError):
        raise ValueError("Malformed configuration file; contents have been withheld.") from None
    allowed = set(Settings.__dataclass_fields__)
    if not isinstance(data, dict) or set(data) - allowed:
        raise ValueError("Configuration has unknown fields.")
    rows = data.get("providers")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 12:
        raise ValueError("Configure between one and twelve providers.")
    providers = []
    for row in rows:
        if not isinstance(row, dict) or set(row) - set(ProviderConfig.__dataclass_fields__):
            raise ValueError("Invalid provider configuration; use key environment names, never secret values.")
        row = dict(row)
        keys = row.pop("keys", None)
        if not isinstance(keys, list) or not 1 <= len(keys) <= 16:
            raise ValueError("Each provider needs one to sixteen key references.")
        if "supports_images" in row and not isinstance(row["supports_images"], bool):
            raise ValueError("supports_images must be true or false.")
        if not all(isinstance(row.get(name), str) for name in ("name", "kind", "model", "base_url")):
            raise ValueError("Provider name, kind, model and base_url must be strings.")
        references = []
        for key in keys:
            if (not isinstance(key, dict) or set(key) - {"env", "quota_scope"}
                    or not isinstance(key.get("env"), str)
                    or not isinstance(key.get("quota_scope", ""), str)):
                raise ValueError("Keys must contain environment references and optional quota scopes only.")
            references.append(KeyConfig(**key))
        if len({key.env for key in references}) != len(references):
            raise ValueError("Provider key environment references must be unique.")
        providers.append(ProviderConfig(**row, keys=tuple(references)))
    if len({p.name for p in providers}) != len(providers):
        raise ValueError("Provider names must be unique.")
    strategy = data.get("strategy", "fallback")
    if not isinstance(strategy, str) or strategy not in {"fallback", "round-robin"}:
        raise ValueError("strategy must be fallback or round-robin.")
    client = data.get("native_client", Settings.native_client)
    if not isinstance(client, str) or not client or any(ord(c) < 32 for c in client):
        raise ValueError("native_client must be a file path.")
    return Settings(tuple(providers), strategy=strategy,
                    timeout=_bounded(data, "timeout", 20, 1, 60),
                    max_attempts=_bounded(data, "max_attempts", 3, 1, 8, integer=True),
                    cooldown=_bounded(data, "cooldown", 60, 1, 86400),
                    max_seconds=_bounded(data, "max_seconds", 120, 10, 600, integer=True),
                    max_turns=_bounded(data, "max_turns", 8, 1, 20, integer=True),
                    max_tokens=_bounded(data, "max_tokens", 2048, 128, 8192, integer=True),
                    max_requests=_bounded(data, "max_requests", 24, 1, 100, integer=True),
                    native_client=client)


def load_key_environment(settings: Settings, env_file: str | Path | None = None, environ=None) -> dict:
    source = dict(os.environ if environ is None else environ)
    names = {key.env for provider in settings.providers for key in provider.keys}
    values = {name: source[name] for name in names if source.get(name)}
    if env_file is None or not Path(env_file).exists():
        return values
    raw = _read_bounded(env_file)
    for line in raw.decode("utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        name, separator, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError("Malformed environment file; values have been withheld.")
        if name not in names or name in values:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if any(ord(c) < 32 for c in value):
            raise ValueError("Invalid credential characters.")
        if value:
            values[name] = value
    return values
