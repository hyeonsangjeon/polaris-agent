"""Bridge between SKILL.md definitions and Polaris's durable scheduler."""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from polaris.scheduler.models import CatchupPolicy, Job, JobPayload, ScheduleSpec
from polaris.scheduler.store import SchedulerStore

from .loader import MAX_SKILL_BYTES
from .models import SkillDefinition, SkillLoadError, SkillScheduleSpec

_SHA256_HEX = re.compile(r"^[0-9a-fA-F]{64}$")


def build_skill_job_payload(
    skill: SkillDefinition,
    *,
    provider_override: str | None = None,
    extra_input: str | None = None,
    delivery: Mapping[str, Any] | None = None,
) -> JobPayload:
    """Build a durable JobPayload compatible with Polaris's scheduler and service."""
    if provider_override is not None:
        cleaned_provider = provider_override.strip()
        if not cleaned_provider:
            raise SkillLoadError("provider_override must be a non-empty string or None")
        provider: str | None = cleaned_provider
    else:
        provider = skill.provider

    prompt = skill.render_prompt(extra_input=extra_input)
    request: dict[str, Any] = {
        "prompt": prompt,
        "provider": provider,
        "call_limit": skill.call_limit,
        "token_limit": skill.token_limit,
        "budget": {
            "call_limit": skill.call_limit,
            "token_limit": skill.token_limit,
        },
        "skill_name": skill.name,
        "skill_path": str(skill.source_path),
        "skill_sha256": skill.sha256,
        "allowed_tools": list(skill.allowed_tools),
        "mcp_servers": list(skill.mcp_servers),
        "require_approval": skill.require_approval,
    }
    if skill.mode == "fanout":
        request["question"] = prompt
    return JobPayload(skill.mode, request, delivery)


def schedule_skill(
    store: SchedulerStore,
    skill: SkillDefinition,
    *,
    job_name: str | None = None,
    cron: str | None = None,
    interval_seconds: float | None = None,
    once_at: str | datetime | None = None,
    timezone: str | None = None,
    catchup_policy: CatchupPolicy | str | None = None,
    max_catchup: int | None = None,
    provider_override: str | None = None,
    extra_input: str | None = None,
    delivery: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> Job:
    """Register a SKILL.md workflow as a durable job in SchedulerStore."""
    overrides = sum(value is not None for value in (cron, interval_seconds, once_at))
    if overrides > 1:
        raise SkillLoadError("specify at most one of cron, interval_seconds, or once_at")

    resolved_tz = (
        timezone.strip()
        if timezone is not None
        else (skill.schedule.timezone if skill.schedule is not None else "UTC")
    )
    if not resolved_tz:
        raise SkillLoadError("timezone must not be empty")

    schedule_spec: ScheduleSpec
    try:
        if cron is not None:
            schedule_spec = ScheduleSpec.cron_schedule(cron, timezone=resolved_tz)
        elif interval_seconds is not None:
            schedule_spec = ScheduleSpec.interval(interval_seconds, timezone=resolved_tz)
        elif once_at is not None:
            schedule_spec = ScheduleSpec.once(once_at, timezone=resolved_tz)
        elif skill.schedule is not None:
            if resolved_tz != skill.schedule.timezone:
                schedule_spec = SkillScheduleSpec(
                    kind=skill.schedule.kind,
                    expression=skill.schedule.expression,
                    timezone=resolved_tz,
                    catchup_policy=skill.schedule.catchup_policy,
                    max_catchup=skill.schedule.max_catchup,
                ).to_schedule_spec()
            else:
                schedule_spec = skill.schedule.to_schedule_spec()
        else:
            raise SkillLoadError(
                f"skill {skill.name!r} defines no schedule and no schedule override was provided"
            )
    except ValueError as exc:
        if isinstance(exc, SkillLoadError):
            raise
        raise SkillLoadError(f"invalid schedule override: {exc}") from exc

    raw_policy: CatchupPolicy | str = (
        catchup_policy
        if catchup_policy is not None
        else (
            skill.schedule.catchup_policy
            if skill.schedule is not None
            else CatchupPolicy.BOUNDED
        )
    )
    try:
        policy = CatchupPolicy(raw_policy)
    except ValueError as exc:
        raise SkillLoadError(f"invalid catchup_policy: {raw_policy!r}") from exc

    if max_catchup is not None:
        effective_max_catchup = max_catchup
    elif policy is CatchupPolicy.BOUNDED:
        effective_max_catchup = skill.schedule.max_catchup if skill.schedule is not None else 3
    else:
        effective_max_catchup = 1

    if job_name is not None:
        resolved_name = job_name.strip()
        if not resolved_name:
            raise SkillLoadError("job_name must not be empty")
    else:
        resolved_name = f"skill:{skill.name}"

    payload = build_skill_job_payload(
        skill,
        provider_override=provider_override,
        extra_input=extra_input,
        delivery=delivery,
    )
    return store.create_job(
        schedule_spec,
        payload,
        name=resolved_name,
        catchup_policy=policy,
        max_catchup=effective_max_catchup,
        now=now,
    )


def verify_skill_digest(
    skill_path: Path,
    expected_sha256: str,
    *,
    root: Path | None = None,
) -> bool:
    """Verify in constant time that SKILL.md on disk matches its pinned SHA-256."""
    if not isinstance(expected_sha256, str) or _SHA256_HEX.fullmatch(expected_sha256) is None:
        return False
    try:
        resolved = skill_path.expanduser().resolve(strict=True)
        if root is not None:
            resolved_root = root.expanduser().resolve(strict=True)
            if not (resolved == resolved_root or resolved.is_relative_to(resolved_root)):
                return False
        if not resolved.is_file():
            return False
        with resolved.open("rb") as handle:
            raw_bytes = handle.read(MAX_SKILL_BYTES + 1)
    except OSError:
        return False

    if len(raw_bytes) > MAX_SKILL_BYTES:
        return False
    actual = hashlib.sha256(raw_bytes).hexdigest()
    return hmac.compare_digest(actual, expected_sha256.lower())
