"""Fail-closed loopback provider for local Apple Silicon MLX servers."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from ._http import endpoint, map_http_status, map_transport_error, thaw_json
from .base import (
    JsonValue,
    ProviderAuthenticationError,
    ProviderConfig,
    ProviderConfigurationError,
    ProviderError,
    ProviderProtocolError,
    ProviderTransportError,
)
from .openai_compatible import HeaderProvider, OpenAICompatibleProvider

_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def is_loopback_url(url: str) -> bool:
    """Return True iff *url* is an http/https loopback endpoint without credentials or query."""
    if not isinstance(url, str) or not url:
        return False
    if any(char.isspace() for char in url) or "\\" in url or "?" in url or "#" in url:
        return False
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    if "@" in parsed.netloc:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port == 0:
        return False
    hostname = parsed.hostname
    if not hostname:
        return False
    host = hostname.lower()
    if host.endswith("."):
        host = host[:-1]
    if not host or host.endswith("."):
        return False
    if host == "localhost":
        return True
    if host.endswith(".localhost"):
        prefix = host[: -len(".localhost")]
        return all(_HOSTNAME_LABEL_RE.fullmatch(label) is not None for label in prefix.split("."))
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback


def _normalize_api_base_url(base_url: str) -> tuple[str, bool]:
    """Return ``(api_base_url, implicit_v1)`` normalizing root URLs to ``/v1``."""
    trimmed = base_url.rstrip("/")
    parsed = urlsplit(trimmed)
    if not parsed.path:
        return f"{trimmed}/v1", True
    return trimmed, False


@dataclass(frozen=True, slots=True)
class ProviderProbe:
    """Structured reachability and model availability probe for a local provider."""

    ok: bool
    endpoint: str
    model: str
    model_available: bool
    models: tuple[str, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "ok": self.ok,
            "endpoint": self.endpoint,
            "model": self.model,
            "model_available": self.model_available,
            "models": list(self.models),
        }
        if self.error is not None:
            payload["error"] = self.error
        return payload


class MLXLocalProvider(OpenAICompatibleProvider):
    """Loopback-only OpenAI-compatible provider for local ``mlx_lm.server`` endpoints."""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        header_provider: HeaderProvider | None = None,
    ) -> None:
        if not isinstance(config, ProviderConfig):
            raise TypeError("config must be ProviderConfig")
        if not is_loopback_url(config.base_url):
            raise ProviderConfigurationError(
                "MLX local provider requires a loopback http/https base_url "
                "without credentials, query, or fragment"
            )
        if client is not None and transport is not None:
            raise ProviderConfigurationError("pass either client or transport, not both")
        if client is not None and client.trust_env:
            raise ProviderConfigurationError(
                "MLX local provider requires an httpx.AsyncClient with trust_env=False"
            )
        resolved_client = client or httpx.AsyncClient(
            transport=transport,
            timeout=config.timeout_seconds,
            trust_env=False,
        )
        super().__init__(
            config,
            client=resolved_client,
            header_provider=header_provider,
        )
        self._api_base_url, self._implicit_v1 = _normalize_api_base_url(config.base_url)

    async def _send_raw(
        self,
        method: str,
        url: str,
        *,
        operation: str,
        json_body: Mapping[str, JsonValue] | None = None,
    ) -> httpx.Response:
        try:
            headers = await self._headers()
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderAuthenticationError(
                f"request authentication failed: {type(exc).__name__}"
            ) from None
        try:
            return await self._client.request(
                method,
                url,
                headers=headers,
                json=thaw_json(json_body) if json_body is not None else None,
            )
        except httpx.HTTPError as exc:
            map_transport_error(exc, operation)

    @staticmethod
    def _decode_json_object(response: httpx.Response, operation: str) -> Mapping[str, Any]:
        try:
            data = response.json()
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProviderProtocolError(f"{operation} returned invalid JSON") from exc
        if not isinstance(data, Mapping):
            raise ProviderProtocolError(f"{operation} returned invalid JSON object")
        return data

    async def _request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        json_body: Mapping[str, JsonValue] | None = None,
    ) -> Mapping[str, Any]:
        response = await self._send_raw(
            method,
            endpoint(self._api_base_url, path),
            operation=operation,
            json_body=json_body,
        )
        map_http_status(response, operation)
        return self._decode_json_object(response, operation)

    async def list_models(self) -> tuple[str, ...]:
        operation = "MLX model listing"
        response = await self._send_raw(
            "GET",
            endpoint(self._api_base_url, "models"),
            operation=operation,
        )
        if response.status_code == 404 and self._implicit_v1:
            response = await self._send_raw(
                "GET",
                endpoint(self.config.base_url, "models"),
                operation=operation,
            )
        map_http_status(response, operation)
        data = self._decode_json_object(response, operation)
        items = data.get("data")
        if not isinstance(items, list):
            raise ProviderProtocolError("MLX model listing returned invalid data")
        models = {
            item["id"]
            for item in items
            if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"]
        }
        return tuple(sorted(models))

    async def probe(self) -> ProviderProbe:
        """Probe the loopback MLX endpoint and report model availability without raising."""
        try:
            models = await self.list_models()
        except ProviderTransportError as exc:
            return ProviderProbe(
                ok=False,
                endpoint=self.config.base_url,
                model=self.config.model,
                model_available=False,
                models=(),
                error=(
                    f"MLX server unreachable at {self.config.base_url} ({exc}). "
                    "Verify mlx_lm.server is running on loopback."
                ),
            )
        except ProviderError as exc:
            return ProviderProbe(
                ok=False,
                endpoint=self.config.base_url,
                model=self.config.model,
                model_available=False,
                models=(),
                error=str(exc),
            )
        available = self.config.model in models
        error = (
            None
            if available
            else (
                f"model {self.config.model!r} is not exposed by {self.config.base_url}; "
                f"available: {', '.join(models) if models else 'none'}"
            )
        )
        return ProviderProbe(
            ok=available,
            endpoint=self.config.base_url,
            model=self.config.model,
            model_available=available,
            models=models,
            error=error,
        )

    async def doctor(self) -> Mapping[str, JsonValue]:
        result = await self.probe()
        payload = result.to_dict()
        payload["api_mode"] = self.config.api_mode
        payload["backend"] = "mlx_local"
        return payload
