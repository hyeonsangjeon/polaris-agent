"""Typed, immutable domain models for Polaris SKILL.md workflows."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from polaris.scheduler.models import CatchupPolicy, ScheduleSpec

DEFAULT_MAX_PROMPT_CHARS: Final = 16_000

_NAME_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA256_PATTERN: Final = re.compile(r"^[0-9a-f]{64}$")
_SCHEDULE_KINDS: Final = frozenset({"cron", "interval", "once"})

SkillScheduleKind = Literal["cron", "interval", "once"]


class SkillLoadError(ValueError):
    """Raised when a SKILL.md document is malformed or fails validation."""


class SkillSecurityError(SkillLoadError):
    """Raised when a SKILL.md document violates a security guardrail."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


def _normalize_string_tuple(values: Iterable[str], field_name: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise SkillLoadError(f"{field_name} must be a sequence of strings")
    result: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise SkillLoadError(f"{field_name} entries must be strings")
        cleaned = item.strip()
        if not cleaned or "\x00" in cleaned:
            raise SkillLoadError(f"{field_name} entries must be non-empty strings")
        if cleaned not in result:
            result.append(cleaned)
    return tuple(result)


@dataclass(frozen=True, slots=True)
class SkillScheduleSpec:
    """Validated schedule declaration embedded in a SKILL.md document."""

    kind: SkillScheduleKind
    expression: str | float
    timezone: str = "UTC"
    catchup_policy: str = "bounded"
    max_catchup: int = 3

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in _SCHEDULE_KINDS:
            raise SkillLoadError(
                f"schedule kind must be one of cron, interval, or once; got {self.kind!r}"
            )
        if not isinstance(self.timezone, str) or not self.timezone.strip():
            raise SkillLoadError("schedule timezone must be a non-empty IANA timezone name")
        timezone = self.timezone.strip()
        object.__setattr__(self, "timezone", timezone)

        try:
            policy = CatchupPolicy(self.catchup_policy)
        except ValueError as exc:
            raise SkillLoadError(f"invalid catchup_policy: {self.catchup_policy!r}") from exc
        object.__setattr__(self, "catchup_policy", policy.value)

        if (
            isinstance(self.max_catchup, bool)
            or not isinstance(self.max_catchup, int)
            or self.max_catchup < 1
            or self.max_catchup > 10
        ):
            raise SkillLoadError("max_catchup must be an integer between 1 and 10")

        if self.kind == "interval":
            if (
                isinstance(self.expression, bool)
                or not isinstance(self.expression, (int, float))
                or not math.isfinite(self.expression)
                or self.expression <= 0
            ):
                raise SkillLoadError("interval schedule expression must be a positive number")
            object.__setattr__(self, "expression", float(self.expression))
        else:
            if not isinstance(self.expression, str) or not self.expression.strip():
                raise SkillLoadError(
                    f"{self.kind} schedule expression must be a non-empty string"
                )
            object.__setattr__(self, "expression", self.expression.strip())

        # Validate eagerly against Polaris's canonical ScheduleSpec.
        self.to_schedule_spec()

    def to_schedule_spec(self) -> ScheduleSpec:
        """Convert to and validate via Polaris's canonical ScheduleSpec."""
        try:
            if self.kind == "cron":
                assert isinstance(self.expression, str)
                return ScheduleSpec.cron_schedule(self.expression, timezone=self.timezone)
            if self.kind == "interval":
                assert isinstance(self.expression, (int, float))
                return ScheduleSpec.interval(float(self.expression), timezone=self.timezone)
            assert isinstance(self.expression, str)
            return ScheduleSpec.once(self.expression, timezone=self.timezone)
        except ValueError as exc:
            raise SkillLoadError(f"invalid schedule specification: {exc}") from exc


@dataclass(frozen=True, slots=True)
class SkillDefinition:
    """Validated, content-hashed representation of one SKILL.md file."""

    name: str
    description: str
    body: str
    source_path: Path
    sha256: str
    provider: str | None = None
    mode: str = "single"
    schedule: SkillScheduleSpec | None = None
    allowed_tools: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    call_limit: int = 8
    token_limit: int = 12000
    require_approval: bool = True
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or _NAME_PATTERN.fullmatch(self.name.strip()) is None:
            raise SkillLoadError(f"invalid skill name: {self.name!r}")
        object.__setattr__(self, "name", self.name.strip())

        if (
            not isinstance(self.description, str)
            or not self.description.strip()
            or "\x00" in self.description
        ):
            raise SkillLoadError("skill description must be a non-empty string")
        object.__setattr__(self, "description", self.description.strip())

        if not isinstance(self.body, str) or not self.body.strip() or "\x00" in self.body:
            raise SkillLoadError("skill body must be a non-empty string")
        object.__setattr__(self, "body", self.body.strip())

        if not isinstance(self.source_path, Path):
            object.__setattr__(self, "source_path", Path(self.source_path))

        if not isinstance(self.sha256, str) or _SHA256_PATTERN.fullmatch(self.sha256) is None:
            raise SkillLoadError("skill sha256 must be a 64-character lowercase hex digest")

        if self.provider is not None:
            if not isinstance(self.provider, str) or not self.provider.strip():
                raise SkillLoadError("skill provider must be a non-empty string or None")
            object.__setattr__(self, "provider", self.provider.strip())

        if not isinstance(self.mode, str):
            raise SkillLoadError("skill mode must be a string")
        normalized_mode = self.mode.strip()
        if normalized_mode == "fan-out":
            normalized_mode = "fanout"
        if normalized_mode not in {"single", "fanout"}:
            raise SkillLoadError(
                f"skill mode must be 'single', 'fanout', or 'fan-out'; got {self.mode!r}"
            )
        object.__setattr__(self, "mode", normalized_mode)

        if self.schedule is not None and not isinstance(self.schedule, SkillScheduleSpec):
            raise SkillLoadError("skill schedule must be a SkillScheduleSpec or None")

        object.__setattr__(
            self,
            "allowed_tools",
            _normalize_string_tuple(self.allowed_tools, "allowed_tools"),
        )
        object.__setattr__(
            self,
            "mcp_servers",
            _normalize_string_tuple(self.mcp_servers, "mcp_servers"),
        )
        object.__setattr__(
            self,
            "tags",
            _normalize_string_tuple(self.tags, "tags"),
        )

        for limit_name in ("call_limit", "token_limit"):
            limit_value = getattr(self, limit_name)
            if (
                isinstance(limit_value, bool)
                or not isinstance(limit_value, int)
                or limit_value <= 0
            ):
                raise SkillLoadError(f"{limit_name} must be a positive integer")

        if not isinstance(self.require_approval, bool):
            raise SkillLoadError("require_approval must be a boolean")

    def render_prompt(
        self,
        *,
        extra_input: str | None = None,
        max_chars: int = DEFAULT_MAX_PROMPT_CHARS,
    ) -> str:
        """Render a bounded execution prompt carrying pinned skill metadata."""
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 64:
            raise ValueError("max_chars must be an integer >= 64")

        header_lines = [
            f"[Skill: {self.name} | sha256:{self.sha256[:12]} | mode:{self.mode}]",
            f"Description: {self.description}",
        ]
        if self.allowed_tools:
            header_lines.append(f"Allowed tools: {', '.join(self.allowed_tools)}")
        header = "\n".join(header_lines)

        sections = [header, self.body]
        if extra_input is not None:
            cleaned = extra_input.strip()
            if cleaned:
                sections.append(f"Additional input:\n{cleaned}")

        rendered = "\n\n".join(sections)
        if len(rendered) <= max_chars:
            return rendered

        marker = "\n...[truncated]"
        prefix_budget = max_chars - len(marker)
        return f"{rendered[:prefix_budget].rstrip()}{marker}"
