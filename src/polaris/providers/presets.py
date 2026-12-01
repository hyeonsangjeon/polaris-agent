"""Built-in loopback-only local provider presets for Ollama and Apple Silicon MLX."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal, TypeAlias

from .base import ApiMode
from .mlx import is_loopback_url

PresetFamily: TypeAlias = Literal["ollama", "mlx"]
LocalProviderKind: TypeAlias = Literal["ollama", "mlx_local"]

_VALID_KINDS: frozenset[str] = frozenset({"ollama", "mlx_local"})
_VALID_FAMILIES: frozenset[str] = frozenset({"ollama", "mlx"})
_VALID_API_MODES: frozenset[str] = frozenset({"chat_completions", "responses"})


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    """Declarative loopback-only preset for a local Ollama or MLX model server."""

    name: str
    kind: LocalProviderKind
    model: str
    base_url: str
    api_mode: ApiMode = "chat_completions"
    description: str = ""
    family: PresetFamily = "ollama"
    apple_silicon_only: bool = False
    timeout_seconds: float = 60.0
    aliases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("ProviderPreset.name must be a non-empty string")
        if self.kind not in _VALID_KINDS:
            raise ValueError(f"invalid preset kind: {self.kind!r}")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("ProviderPreset.model must be a non-empty string")
        if not is_loopback_url(self.base_url):
            raise ValueError(
                "ProviderPreset.base_url must be a loopback http/https endpoint "
                "without credentials, query, or fragment"
            )
        if self.api_mode not in _VALID_API_MODES:
            raise ValueError(f"invalid preset api_mode: {self.api_mode!r}")
        if not isinstance(self.description, str):
            raise TypeError("ProviderPreset.description must be a string")
        if self.family not in _VALID_FAMILIES:
            raise ValueError(f"invalid preset family: {self.family!r}")
        if not isinstance(self.apple_silicon_only, bool):
            raise TypeError("ProviderPreset.apple_silicon_only must be a bool")
        if (
            not isinstance(self.timeout_seconds, (int, float))
            or isinstance(self.timeout_seconds, bool)
            or self.timeout_seconds <= 0
        ):
            raise ValueError("ProviderPreset.timeout_seconds must be a positive number")
        if not isinstance(self.aliases, tuple) or not all(
            isinstance(alias, str) and alias.strip() for alias in self.aliases
        ):
            raise ValueError("ProviderPreset.aliases must be a tuple of non-empty strings")
        normalized_name = self.name.strip().lower()
        normalized_aliases = tuple(alias.strip().lower() for alias in self.aliases)
        if normalized_name in normalized_aliases or len(set(normalized_aliases)) != len(
            normalized_aliases
        ):
            raise ValueError(f"duplicate or colliding alias in preset {self.name!r}")
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))


_PRESET_LIST: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        name="ollama-llama3.2",
        kind="ollama",
        model="llama3.2",
        base_url="http://127.0.0.1:11434",
        api_mode="chat_completions",
        description="Default local Ollama preset using llama3.2 on loopback.",
        family="ollama",
        apple_silicon_only=False,
        timeout_seconds=30.0,
        aliases=("llama3.2",),
    ),
    ProviderPreset(
        name="ollama-qwen2.5-coder",
        kind="ollama",
        model="qwen2.5-coder:7b",
        base_url="http://127.0.0.1:11434",
        api_mode="chat_completions",
        description="Local Ollama coding preset using qwen2.5-coder:7b on loopback.",
        family="ollama",
        apple_silicon_only=False,
        timeout_seconds=60.0,
        aliases=("qwen2.5-coder",),
    ),
    ProviderPreset(
        name="ollama-mlx-qwen2.5",
        kind="ollama",
        model="qwen2.5:7b",
        base_url="http://127.0.0.1:11434",
        api_mode="chat_completions",
        description=(
            "Local Ollama preset using qwen2.5:7b on loopback for Apple Silicon "
            "Ollama Metal backend comparison against MLX."
        ),
        family="ollama",
        apple_silicon_only=False,
        timeout_seconds=60.0,
        aliases=("ollama-metal-qwen2.5",),
    ),
    ProviderPreset(
        name="mlx-qwen2.5-7b",
        kind="mlx_local",
        model="mlx-community/Qwen2.5-7B-Instruct-4bit",
        base_url="http://127.0.0.1:8080/v1",
        api_mode="chat_completions",
        description=(
            "Apple Silicon mlx_lm.server preset for Qwen2.5-7B-Instruct-4bit on loopback."
        ),
        family="mlx",
        apple_silicon_only=True,
        timeout_seconds=60.0,
        aliases=("mlx-qwen2.5",),
    ),
    ProviderPreset(
        name="mlx-llama3.2-3b",
        kind="mlx_local",
        model="mlx-community/Llama-3.2-3B-Instruct-4bit",
        base_url="http://127.0.0.1:8080/v1",
        api_mode="chat_completions",
        description=(
            "Apple Silicon mlx_lm.server preset for Llama-3.2-3B-Instruct-4bit on loopback."
        ),
        family="mlx",
        apple_silicon_only=True,
        timeout_seconds=60.0,
        aliases=("mlx-llama3.2",),
    ),
    ProviderPreset(
        name="mlx-deepseek-r1-8b",
        kind="mlx_local",
        model="mlx-community/DeepSeek-R1-Distill-Llama-8B-4bit",
        base_url="http://127.0.0.1:8080/v1",
        api_mode="chat_completions",
        description=(
            "Apple Silicon mlx_lm.server preset for "
            "DeepSeek-R1-Distill-Llama-8B-4bit on loopback."
        ),
        family="mlx",
        apple_silicon_only=True,
        timeout_seconds=60.0,
        aliases=("mlx-deepseek-r1",),
    ),
)

LOCAL_PROVIDER_PRESETS: Mapping[str, ProviderPreset] = MappingProxyType(
    {preset.name: preset for preset in _PRESET_LIST}
)

_PRESET_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        alias.strip().lower(): preset.name
        for preset in _PRESET_LIST
        for alias in preset.aliases
    }
)


def list_presets(family: str | None = None) -> tuple[ProviderPreset, ...]:
    """Return built-in loopback presets, optionally filtered by ``ollama`` or ``mlx``."""
    if family is None:
        return _PRESET_LIST
    if not isinstance(family, str) or not family.strip():
        raise ValueError("family must be 'ollama', 'mlx', or None")
    normalized = family.strip().lower()
    if normalized not in _VALID_FAMILIES:
        raise ValueError(f"unknown preset family: {family!r}; expected 'ollama' or 'mlx'")
    return tuple(preset for preset in _PRESET_LIST if preset.family == normalized)


def get_preset(name: str) -> ProviderPreset:
    """Resolve a built-in loopback preset by canonical name or alias."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("preset name must be a non-empty string")
    key = name.strip().lower()
    canonical = _PRESET_ALIASES.get(key, key)
    try:
        return LOCAL_PROVIDER_PRESETS[canonical]
    except KeyError as exc:
        available = ", ".join(LOCAL_PROVIDER_PRESETS)
        raise KeyError(
            f"unknown local provider preset: {name!r} (available: {available})"
        ) from exc


def preset_to_provider_dict(
    preset: ProviderPreset,
    *,
    model_override: str | None = None,
    base_url_override: str | None = None,
) -> dict[str, Any]:
    """Convert a preset into a secret-free ``ProviderSpec``-compatible dictionary."""
    if not isinstance(preset, ProviderPreset):
        raise TypeError("preset must be a ProviderPreset")
    if model_override is not None:
        if not isinstance(model_override, str) or not model_override.strip():
            raise ValueError("model_override must be a non-empty string")
        model = model_override.strip()
    else:
        model = preset.model
    if base_url_override is not None:
        if not isinstance(base_url_override, str) or not is_loopback_url(base_url_override):
            raise ValueError(
                "base_url_override must be a loopback http/https endpoint "
                "without credentials, query, or fragment"
            )
        base_url = base_url_override
    else:
        base_url = preset.base_url
    payload: dict[str, Any] = {
        "kind": preset.kind,
        "model": model,
        "base_url": base_url,
        "api_mode": preset.api_mode,
        "timeout_seconds": preset.timeout_seconds,
        "headers": {},
    }
    if preset.aliases:
        payload["aliases"] = preset.aliases
    return payload
