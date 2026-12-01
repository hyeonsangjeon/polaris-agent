"""Provider contracts and built-in HTTP providers."""

from .azure_foundry import AzureFoundryProvider
from .azure_identity import (
    COGNITIVE_SERVICES_SCOPE,
    DEFAULT_ENTRA_SCOPE,
    EntraIdentityConfig,
    build_credential,
    build_token_provider,
    has_azure_identity_installed,
    reset_credential_cache,
)
from .base import (
    CompletionResult,
    Message,
    OfflineViolation,
    Provider,
    ProviderAuthenticationError,
    ProviderCapabilities,
    ProviderCapabilityError,
    ProviderConfig,
    ProviderConfigurationError,
    ProviderError,
    ProviderProfile,
    ProviderProtocolError,
    ProviderRateLimitError,
    ProviderRegistry,
    ProviderTransportError,
    ToolCall,
    Usage,
)
from .foundry_router import FoundryModelRouterProvider
from .mlx import MLXLocalProvider, ProviderProbe, is_loopback_url
from .ollama import OllamaProvider
from .openai_compatible import OpenAICompatibleProvider
from .presets import (
    LOCAL_PROVIDER_PRESETS,
    ProviderPreset,
    get_preset,
    list_presets,
    preset_to_provider_dict,
)

__all__ = [
    "COGNITIVE_SERVICES_SCOPE",
    "DEFAULT_ENTRA_SCOPE",
    "LOCAL_PROVIDER_PRESETS",
    "AzureFoundryProvider",
    "CompletionResult",
    "EntraIdentityConfig",
    "FoundryModelRouterProvider",
    "MLXLocalProvider",
    "Message",
    "OfflineViolation",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "Provider",
    "ProviderAuthenticationError",
    "ProviderCapabilities",
    "ProviderCapabilityError",
    "ProviderConfig",
    "ProviderConfigurationError",
    "ProviderError",
    "ProviderPreset",
    "ProviderProbe",
    "ProviderProfile",
    "ProviderProtocolError",
    "ProviderRateLimitError",
    "ProviderRegistry",
    "ProviderTransportError",
    "ToolCall",
    "Usage",
    "build_credential",
    "build_token_provider",
    "get_preset",
    "has_azure_identity_installed",
    "is_loopback_url",
    "list_presets",
    "preset_to_provider_dict",
    "reset_credential_cache",
]
