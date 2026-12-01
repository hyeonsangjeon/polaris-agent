"""Zero-dependency SKILL.md parser, security scanner, and discovery loader."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Final, cast

from polaris.memory.security import ThreatScanner

from .models import (
    SkillDefinition,
    SkillLoadError,
    SkillScheduleKind,
    SkillScheduleSpec,
    SkillSecurityError,
)

MAX_SKILL_BYTES: Final = 64 * 1024

_KEY_PATTERN: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_INT_PATTERN: Final = re.compile(r"^-?[0-9]+$")
_FLOAT_PATTERN: Final = re.compile(
    r"^-?(?:(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[0-9]+[eE][+-]?[0-9]+)$"
)
_ALLOWED_TOP_KEYS: Final = frozenset(
    {
        "name",
        "description",
        "provider",
        "mode",
        "schedule",
        "allowed_tools",
        "mcp_servers",
        "call_limit",
        "token_limit",
        "require_approval",
        "tags",
    }
)
_ALLOWED_SCHEDULE_KEYS: Final = frozenset(
    {
        "kind",
        "cron",
        "interval_seconds",
        "once_at",
        "timezone",
        "catchup_policy",
        "max_catchup",
    }
)


def _inside(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def _strip_inline_comment(text: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if in_double:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            index += 1
            continue
        if in_single:
            if char == "'":
                if index + 1 < length and text[index + 1] == "'":
                    index += 2
                    continue
                in_single = False
            index += 1
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char == "#" and (index == 0 or text[index - 1].isspace()):
            return text[:index].rstrip()
        index += 1
    return text.rstrip()


def _parse_single_quoted(text: str) -> str:
    chars: list[str] = []
    index = 1
    length = len(text)
    while index < length:
        char = text[index]
        if char == "'":
            if index + 1 < length and text[index + 1] == "'":
                chars.append("'")
                index += 2
                continue
            trailing = text[index + 1 :].strip()
            if trailing:
                raise SkillLoadError(
                    f"unexpected trailing content after single-quoted string: {text!r}"
                )
            return "".join(chars)
        chars.append(char)
        index += 1
    raise SkillLoadError(f"unterminated single-quoted string: {text!r}")


def _parse_scalar(raw: str) -> str | int | float | bool | None:
    cleaned = _strip_inline_comment(raw).strip()
    if not cleaned:
        return None
    if cleaned[0] == '"':
        if len(cleaned) < 2 or cleaned[-1] != '"':
            raise SkillLoadError(f"unterminated double-quoted string: {raw!r}")
        try:
            decoded = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise SkillLoadError(f"invalid double-quoted string {raw!r}: {exc}") from exc
        if not isinstance(decoded, str):
            raise SkillLoadError(f"invalid double-quoted scalar: {raw!r}")
        return decoded
    if cleaned[0] == "'":
        return _parse_single_quoted(cleaned)
    lowered = cleaned.lower()
    if lowered in {"null", "~"}:
        return None
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if _INT_PATTERN.fullmatch(cleaned):
        return int(cleaned)
    if _FLOAT_PATTERN.fullmatch(cleaned):
        return float(cleaned)
    return cleaned


def _parse_inline_list(raw: str) -> list[Any]:
    cleaned = _strip_inline_comment(raw).strip()
    if not cleaned.startswith("[") or not cleaned.endswith("]"):
        raise SkillLoadError(f"malformed inline list: {raw!r}")
    inner = cleaned[1:-1].strip()
    if not inner:
        return []

    parts: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    index = 0
    length = len(inner)

    while index < length:
        char = inner[index]
        if in_double:
            current.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            index += 1
            continue
        if in_single:
            current.append(char)
            if char == "'":
                if index + 1 < length and inner[index + 1] == "'":
                    current.append("'")
                    index += 2
                    continue
                in_single = False
            index += 1
            continue
        if char == '"':
            in_double = True
            current.append(char)
        elif char == "'":
            in_single = True
            current.append(char)
        elif char in "[]{}":
            raise SkillLoadError(f"nested collection not supported in inline list: {raw!r}")
        elif char == ",":
            token = "".join(current).strip()
            if not token:
                raise SkillLoadError(f"empty item in inline list: {raw!r}")
            parts.append(token)
            current = []
        else:
            current.append(char)
        index += 1

    if in_single or in_double:
        raise SkillLoadError(f"unterminated quoted string in inline list: {raw!r}")
    last = "".join(current).strip()
    if not last:
        raise SkillLoadError(f"trailing comma in inline list: {raw!r}")
    parts.append(last)
    return [_parse_scalar(item) for item in parts]


def _indent_width(line: str, line_number: int) -> int:
    if line.startswith("\t") or "\t" in line[: len(line) - len(line.lstrip(" \t"))]:
        raise SkillLoadError(f"tab indentation is not permitted (line {line_number})")
    return len(line) - len(line.lstrip(" "))


def _next_meaningful(lines: Sequence[str], start: int) -> int | None:
    for idx in range(start, len(lines)):
        stripped = lines[idx].strip()
        if stripped and not stripped.startswith("#"):
            return idx
    return None


def _parse_frontmatter(lines: Sequence[str]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    index = 0
    total = len(lines)

    while index < total:
        raw_line = lines[index]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue

        indent = _indent_width(raw_line, index + 2)
        if indent != 0:
            raise SkillLoadError(f"unexpected indentation in frontmatter (line {index + 2})")

        key, sep, rest = raw_line.partition(":")
        if not sep:
            raise SkillLoadError(f"expected 'key: value' in frontmatter (line {index + 2})")
        key_name = key.strip()
        if _KEY_PATTERN.fullmatch(key_name) is None:
            raise SkillLoadError(f"invalid frontmatter key {key_name!r} (line {index + 2})")
        if key_name in data:
            raise SkillLoadError(f"duplicate frontmatter key {key_name!r} (line {index + 2})")

        value_text = _strip_inline_comment(rest).strip()
        if value_text:
            if value_text.startswith("["):
                data[key_name] = _parse_inline_list(rest.strip())
            elif value_text.startswith("{"):
                raise SkillLoadError(
                    f"inline mappings are not supported for {key_name!r} (line {index + 2})"
                )
            else:
                data[key_name] = _parse_scalar(rest)
            index += 1
            continue

        next_idx = _next_meaningful(lines, index + 1)
        if next_idx is None:
            data[key_name] = None
            index = total
            continue

        child_indent = _indent_width(lines[next_idx], next_idx + 2)
        if child_indent == 0:
            data[key_name] = None
            index = next_idx
            continue

        first_child = lines[next_idx].strip()
        if first_child == "-" or first_child.startswith("- "):
            items: list[Any] = []
            cursor = next_idx
            while cursor < total:
                child_raw = lines[cursor]
                child_stripped = child_raw.strip()
                if not child_stripped or child_stripped.startswith("#"):
                    cursor += 1
                    continue
                cur_indent = _indent_width(child_raw, cursor + 2)
                if cur_indent == 0:
                    break
                if cur_indent != child_indent or not child_stripped.startswith("- "):
                    raise SkillLoadError(
                        f"malformed block list item for {key_name!r} (line {cursor + 2})"
                    )
                item_text = child_stripped[2:].strip()
                if not item_text or _strip_inline_comment(item_text).strip() == "":
                    raise SkillLoadError(
                        f"empty block list item for {key_name!r} (line {cursor + 2})"
                    )
                items.append(_parse_scalar(item_text))
                cursor += 1
            data[key_name] = items
            index = cursor
            continue

        mapping: dict[str, Any] = {}
        cursor = next_idx
        while cursor < total:
            child_raw = lines[cursor]
            child_stripped = child_raw.strip()
            if not child_stripped or child_stripped.startswith("#"):
                cursor += 1
                continue
            cur_indent = _indent_width(child_raw, cursor + 2)
            if cur_indent == 0:
                break
            if cur_indent != child_indent:
                raise SkillLoadError(
                    f"inconsistent indentation inside {key_name!r} (line {cursor + 2})"
                )
            subkey, subsep, subrest = child_stripped.partition(":")
            if not subsep:
                raise SkillLoadError(
                    f"expected 'key: value' inside {key_name!r} (line {cursor + 2})"
                )
            subkey_name = subkey.strip()
            if _KEY_PATTERN.fullmatch(subkey_name) is None:
                raise SkillLoadError(
                    f"invalid nested key {subkey_name!r} inside {key_name!r} (line {cursor + 2})"
                )
            if subkey_name in mapping:
                raise SkillLoadError(
                    f"duplicate nested key {subkey_name!r} inside {key_name!r} (line {cursor + 2})"
                )
            sub_clean = _strip_inline_comment(subrest).strip()
            if sub_clean.startswith("[") or sub_clean.startswith("{"):
                raise SkillLoadError(
                    f"nested collections are not supported for {key_name}.{subkey_name}"
                )
            mapping[subkey_name] = _parse_scalar(subrest)
            cursor += 1
        data[key_name] = mapping
        index = cursor

    return data


def _split_frontmatter(text: str) -> tuple[list[str], str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        raise SkillLoadError("SKILL.md must start with a '---' frontmatter delimiter")
    closing: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing = idx
            break
    if closing is None:
        raise SkillLoadError("SKILL.md is missing the closing '---' frontmatter delimiter")
    body = "\n".join(lines[closing + 1 :]).strip()
    if not body:
        raise SkillLoadError("SKILL.md body must not be empty")
    return lines[1:closing], body


def _parse_schedule(raw: Any) -> SkillScheduleSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SkillLoadError("schedule must be a mapping")
    unknown = set(raw) - _ALLOWED_SCHEDULE_KEYS
    if unknown:
        raise SkillLoadError(f"unknown schedule field(s): {', '.join(sorted(unknown))}")

    kind_raw = raw.get("kind")
    if not isinstance(kind_raw, str) or kind_raw not in {"cron", "interval", "once"}:
        raise SkillLoadError("schedule.kind must be 'cron', 'interval', or 'once'")
    kind = cast(SkillScheduleKind, kind_raw)

    expression: str | float
    if kind == "cron":
        if raw.get("interval_seconds") is not None or raw.get("once_at") is not None:
            raise SkillLoadError("cron schedule cannot include interval_seconds or once_at")
        cron_expr = raw.get("cron")
        if not isinstance(cron_expr, str) or not cron_expr.strip():
            raise SkillLoadError("cron schedule requires a non-empty 'cron' expression")
        expression = cron_expr
    elif kind == "interval":
        if raw.get("cron") is not None or raw.get("once_at") is not None:
            raise SkillLoadError("interval schedule cannot include cron or once_at")
        interval = raw.get("interval_seconds")
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            raise SkillLoadError("interval schedule requires a numeric 'interval_seconds'")
        expression = float(interval)
    else:
        if raw.get("cron") is not None or raw.get("interval_seconds") is not None:
            raise SkillLoadError("once schedule cannot include cron or interval_seconds")
        once_at = raw.get("once_at")
        if not isinstance(once_at, str) or not once_at.strip():
            raise SkillLoadError("once schedule requires a non-empty 'once_at' timestamp")
        expression = once_at

    timezone_raw = raw.get("timezone", "UTC")
    if timezone_raw is None:
        timezone_raw = "UTC"
    if not isinstance(timezone_raw, str) or not timezone_raw.strip():
        raise SkillLoadError("schedule.timezone must be a non-empty string")

    policy_raw = raw.get("catchup_policy", "bounded")
    if policy_raw is None:
        policy_raw = "bounded"
    if not isinstance(policy_raw, str):
        raise SkillLoadError("schedule.catchup_policy must be a string")

    explicit_max = raw.get("max_catchup")
    if explicit_max is not None:
        if isinstance(explicit_max, bool) or not isinstance(explicit_max, int):
            raise SkillLoadError("schedule.max_catchup must be an integer")
        if policy_raw != "bounded" and explicit_max != 1:
            raise SkillLoadError("schedule.max_catchup applies only to bounded catch-up")
        max_catchup = explicit_max
    else:
        max_catchup = 3 if policy_raw == "bounded" else 1

    return SkillScheduleSpec(
        kind=kind,
        expression=expression,
        timezone=timezone_raw,
        catchup_policy=policy_raw,
        max_catchup=max_catchup,
    )


def _require_str(data: dict[str, Any], field_name: str) -> str:
    value = data.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise SkillLoadError(f"SKILL.md frontmatter requires non-empty string {field_name!r}")
    return value.strip()


def _parse_str_list(raw: Any, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SkillLoadError(f"{field_name} must be a list of strings")
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise SkillLoadError(f"{field_name} entries must be non-empty strings")
        cleaned = item.strip()
        if cleaned not in result:
            result.append(cleaned)
    return tuple(result)


def _parse_positive_int(raw: Any, field_name: str, default: int) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise SkillLoadError(f"{field_name} must be a positive integer")
    return int(raw)


def _resolve_skill_path(path: Path, *, root: Path | None) -> Path:
    candidate = path.expanduser()
    resolved_root: Path | None = None
    if root is not None:
        try:
            resolved_root = root.expanduser().resolve(strict=True)
        except OSError as exc:
            raise SkillLoadError(f"skill root does not exist: {root}") from exc
        if not resolved_root.is_dir():
            raise SkillLoadError(f"skill root must be a directory: {root}")

    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        if resolved_root is not None and candidate.is_symlink():
            raise SkillSecurityError(
                f"broken or escaping symlink rejected under skill root: {path}",
                reason="symlink_escape",
            ) from exc
        raise SkillLoadError(f"skill file does not exist: {path}") from exc

    if resolved_root is not None and not _inside(resolved, resolved_root):
        raise SkillSecurityError(
            f"skill path escapes root {resolved_root}: {path}",
            reason="symlink_escape",
        )
    if not resolved.is_file():
        raise SkillLoadError(f"skill path must be a regular file: {path}")
    return resolved


def load_skill(
    path: Path,
    *,
    root: Path | None = None,
    allow_flagged: bool = False,
    configured_secrets: Iterable[str] = (),
) -> SkillDefinition:
    """Parse, scan, hash, and validate one SKILL.md file fail-closed."""
    resolved = _resolve_skill_path(path, root=root)
    with resolved.open("rb") as handle:
        raw_bytes = handle.read(MAX_SKILL_BYTES + 1)
    if len(raw_bytes) > MAX_SKILL_BYTES:
        raise SkillLoadError(
            f"SKILL.md exceeds maximum size of {MAX_SKILL_BYTES} bytes"
        )

    digest = hashlib.sha256(raw_bytes).hexdigest()
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillLoadError(f"SKILL.md must be valid UTF-8: {resolved}") from exc
    if "\x00" in raw_text:
        raise SkillLoadError(f"SKILL.md must not contain NUL bytes: {resolved}")

    scan = ThreatScanner(configured_secrets).scan(raw_text)
    if scan.blocked and not allow_flagged:
        raise SkillSecurityError(
            f"SKILL.md blocked by threat scanner ({scan.blocked_reason}): {resolved}",
            reason=scan.blocked_reason,
        )

    frontmatter_lines, body = _split_frontmatter(raw_text)
    meta = _parse_frontmatter(frontmatter_lines)

    unknown_keys = set(meta) - _ALLOWED_TOP_KEYS
    if unknown_keys:
        raise SkillLoadError(
            f"unknown SKILL.md frontmatter field(s): {', '.join(sorted(unknown_keys))}"
        )

    name = _require_str(meta, "name")
    description = _require_str(meta, "description")

    provider_raw = meta.get("provider")
    if provider_raw is not None and (not isinstance(provider_raw, str) or not provider_raw.strip()):
        raise SkillLoadError("provider must be a non-empty string or null")
    provider = provider_raw.strip() if isinstance(provider_raw, str) else None

    mode_raw = meta.get("mode", "single")
    if mode_raw is None:
        mode_raw = "single"
    if not isinstance(mode_raw, str):
        raise SkillLoadError("mode must be 'single', 'fanout', or 'fan-out'")

    require_approval_raw = meta.get("require_approval", True)
    if not isinstance(require_approval_raw, bool):
        raise SkillLoadError("require_approval must be a boolean")

    schedule = _parse_schedule(meta.get("schedule"))

    return SkillDefinition(
        name=name,
        description=description,
        body=body,
        source_path=resolved,
        sha256=digest,
        provider=provider,
        mode=mode_raw,
        schedule=schedule,
        allowed_tools=_parse_str_list(meta.get("allowed_tools"), "allowed_tools"),
        mcp_servers=_parse_str_list(meta.get("mcp_servers"), "mcp_servers"),
        call_limit=_parse_positive_int(meta.get("call_limit"), "call_limit", 8),
        token_limit=_parse_positive_int(meta.get("token_limit"), "token_limit", 12000),
        require_approval=require_approval_raw,
        tags=_parse_str_list(meta.get("tags"), "tags"),
    )


def discover_skills(
    roots: Sequence[Path],
    *,
    allow_flagged: bool = False,
    configured_secrets: Iterable[str] = (),
) -> tuple[SkillDefinition, ...]:
    """Discover SKILL.md and */SKILL.md across roots, sorted deterministically by name."""
    discovered: list[SkillDefinition] = []
    seen_paths: set[Path] = set()
    seen_names: dict[str, Path] = {}

    for root in roots:
        try:
            resolved_root = root.expanduser().resolve(strict=True)
        except OSError as exc:
            raise SkillLoadError(f"skill root does not exist: {root}") from exc
        if not resolved_root.is_dir():
            raise SkillLoadError(f"skill root must be a directory: {root}")

        candidates: list[Path] = []
        direct = resolved_root / "SKILL.md"
        if direct.exists() or direct.is_symlink():
            candidates.append(direct)

        for entry in sorted(resolved_root.iterdir(), key=lambda item: item.name):
            if entry.is_symlink():
                try:
                    resolved_entry = entry.resolve(strict=True)
                except OSError as exc:
                    raise SkillSecurityError(
                        f"broken symlink in skill root {resolved_root}: {entry}",
                        reason="symlink_escape",
                    ) from exc
                if not _inside(resolved_entry, resolved_root):
                    raise SkillSecurityError(
                        f"symlinked directory escapes skill root {resolved_root}: {entry}",
                        reason="symlink_escape",
                    )
            if entry.is_dir():
                nested = entry / "SKILL.md"
                if nested.exists() or nested.is_symlink():
                    candidates.append(nested)

        for candidate in candidates:
            skill = load_skill(
                candidate,
                root=resolved_root,
                allow_flagged=allow_flagged,
                configured_secrets=configured_secrets,
            )
            if skill.source_path in seen_paths:
                continue
            seen_paths.add(skill.source_path)
            existing = seen_names.get(skill.name)
            if existing is not None:
                raise SkillLoadError(
                    f"duplicate skill name {skill.name!r} found at "
                    f"{existing} and {skill.source_path}"
                )
            seen_names[skill.name] = skill.source_path
            discovered.append(skill)

    discovered.sort(key=lambda item: (item.name, str(item.source_path)))
    return tuple(discovered)


def narrow_allowed_tools(
    available: Sequence[str],
    skill: SkillDefinition,
) -> tuple[str, ...]:
    """Intersect runtime tools with skill.allowed_tools (narrow-only, never expands).

    Returning a tool name here never grants approval or bypasses
    ``skill.require_approval`` or the runtime ``ApprovalPolicy``.
    """
    unique_available: list[str] = []
    for name in available:
        cleaned = name.strip()
        if cleaned and cleaned not in unique_available:
            unique_available.append(cleaned)

    if not skill.allowed_tools:
        return tuple(unique_available)

    allowed_set = frozenset(skill.allowed_tools)
    return tuple(name for name in unique_available if name in allowed_set)


__all__: Final = [
    "MAX_SKILL_BYTES",
    "discover_skills",
    "load_skill",
    "narrow_allowed_tools",
]
