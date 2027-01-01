"""Trigger evaluation and deterministic special-case handlers."""

from __future__ import annotations

import ipaddress
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypeIs, assert_never
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

from app.core.json_types import (
    JsonObject,
    JsonValue,
    is_any_list,
    is_json_object,
    json_value_from_response,
)
from app.core.logging import logger
from app.core.outbound_policy import OutboundPolicyError, validate_public_url
from app.core.outbound_transport import public_http_client
from app.core.trigger_schedule import (
    MIN_POLL_INTERVAL_MINUTES,
    config_number,
    configured_timezone,
    cron_next_run,
    poll_checkpoint,
    poll_reference,
    zone_info,
)
from app.dao.agent_dao import agent_dao
from app.dao.message_trigger_dao import record_miss
from app.dao.tenant_dao import tenant_dao
from app.dao.trigger_dao import agent_trigger_dao
from app.db.session import connection_ctx
from app.records.trigger import AgentTriggerRecord
from app.services.channels.outbound_errors import raise_for_status_without_url
from app.services.trigger_runtime.keys import POLL_OBSERVED_KEY, poll_sequence
from app.services.trigger_runtime.message_watch import MessageCheckFailed, MessageMatch, MessageMiss, scan_messages


@dataclass(frozen=True, slots=True)
class PollObservation:
    """One poll result that differs from the stored baseline.

    ``expected_seq`` is the sequence the baseline write must still find; ``fire`` says whether the observation
    also warrants an execution (a first poll or a non-entering match only moves the baseline).
    """

    value: str
    expected_seq: int
    fire: bool


def _is_dict(value: object) -> TypeIs[dict[object, object]]:
    return isinstance(value, dict)


def _is_json_value(value: object) -> TypeIs[JsonValue]:
    if value is None or isinstance(value, str | int | float | bool):
        return True
    if is_any_list(value):
        return all(_is_json_value(item) for item in value)
    if _is_dict(value):
        return all(isinstance(key, str) and _is_json_value(item) for key, item in value.items())
    return False


def _json_config(value: object) -> JsonObject:
    if is_json_object(value):
        return value
    if not _is_dict(value):
        return {}
    result: JsonObject = {}
    for key, item in dict[object, object](value).items():
        if isinstance(key, str) and _is_json_value(item):
            result[key] = item
    return result


def _config_headers(value: JsonValue) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None

    headers: dict[str, str] = {}
    for key, header_value in value.items():
        if not isinstance(header_value, str):
            return None
        headers[key] = header_value
    return headers


async def should_skip_non_workday(trigger: AgentTriggerRecord, local_now: datetime) -> bool:
    if trigger.name != "daily_okr_collection":
        return False

    from app.services.business_calendar import is_non_workday

    agent = await agent_dao.get(trigger.agent_id)
    if not agent or not agent.tenant_id:
        return False

    tenant_id = agent.tenant_id
    async with connection_ctx() as db:
        skip_enabled = await db.fetchval(
            "SELECT daily_report_skip_non_workdays FROM okr_settings WHERE tenant_id = %(tenant_id)s",
            {"tenant_id": tenant_id},
        )
    if skip_enabled is False:
        return False

    tenant = await tenant_dao.get(tenant_id)
    country_region = tenant.country_region if tenant else None
    return is_non_workday(local_now.date(), country_region)


async def mark_trigger_skipped(trigger_id: uuid.UUID, now: datetime) -> None:
    try:
        await agent_trigger_dao.mark_skipped(trigger_id, now)
    except Exception as e:
        logger.warning(f"Failed to mark skipped trigger {trigger_id}: {e}")


def is_private_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if hostname in (None, ""):
            return True
        if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):  # noqa: S104 - blocks unspecified-interface targets at the SSRF boundary
            return True
        import socket

        try:
            infos = socket.getaddrinfo(hostname, None)
            for info in infos:
                ip = ipaddress.ip_address(info[4][0])
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                    return True
        except socket.gaierror, ValueError:
            return True
        return False
    except Exception:
        return True


async def schedule_timezone(trigger: AgentTriggerRecord, agent_timezone: str | None = None) -> ZoneInfo:
    """The zone a trigger's schedule is evaluated in: its configured timezone, else its agent's, else UTC."""
    tz_name = configured_timezone(_json_config(trigger.config))
    if tz_name is None and agent_timezone is not None:
        tz_name = agent_timezone
    if tz_name is None:
        from app.services.timezone_utils import get_agent_timezone

        tz_name = await get_agent_timezone(trigger.agent_id)
    return zone_info(tz_name)


async def evaluate_trigger(trigger: AgentTriggerRecord, now: datetime, *, agent_timezone: str | None = None) -> bool:
    """Whether the trigger is due. ``agent_timezone`` is a timezone the caller resolved for the whole tick."""
    if not trigger.is_enabled:
        return False
    if trigger.expires_at and now >= trigger.expires_at:
        return False
    if trigger.max_fires is not None and trigger.fire_count >= trigger.max_fires:
        return False

    if trigger.last_fired_at:
        cooldown = timedelta(seconds=trigger.cooldown_seconds)
        if (now - trigger.last_fired_at) < cooldown:
            return False

    cfg = _json_config(trigger.config)
    t = trigger.type

    if t == "cron":
        expr = cfg.get("expr", "* * * * *")
        if not isinstance(expr, str):
            return False
        base = trigger.last_fired_at or trigger.created_at
        try:
            tz = await schedule_timezone(trigger, agent_timezone)
            if base is None:
                return False
            local_now = now.astimezone(tz)
            next_run = cron_next_run(expr, base, tz)
            if local_now >= next_run:
                if await should_skip_non_workday(trigger, local_now):
                    await mark_trigger_skipped(trigger.id, now)
                    logger.info(
                        f"[Trigger] Skipped trigger {trigger.id} of agent {trigger.agent_id} "
                        f"on non-workday {local_now.date()}"
                    )
                    return False
                return True
            return False
        except Exception as e:
            logger.warning(
                f"Invalid cron expr for trigger {trigger.id} of agent {trigger.agent_id}: {type(e).__name__}"
            )
            return False

    if t == "once":
        at_str = cfg.get("at")
        if not isinstance(at_str, str) or not at_str:
            return False
        try:
            at = datetime.fromisoformat(at_str)
            if at.tzinfo is None:
                at = at.replace(tzinfo=UTC)
            return now >= at and trigger.fire_count == 0
        except Exception:
            return False

    if t == "interval":
        minutes = config_number(cfg.get("minutes", 30))
        if minutes is None:
            return False
        base = trigger.last_fired_at or trigger.created_at
        if base is None:
            return False
        return (now - base) >= timedelta(minutes=minutes)

    if t == "poll":
        configured_interval = config_number(cfg.get("interval_min", 5))
        if configured_interval is None:
            return False
        interval_min = max(configured_interval, MIN_POLL_INTERVAL_MINUTES)
        checkpoint = poll_checkpoint(cfg)
        base = poll_reference(trigger, checkpoint)
        if base is None or (now - base) < timedelta(minutes=interval_min):
            return False
        # One winner per interval across replicas; a failed or unchanged poll waits for the next interval too.
        if not await agent_trigger_dao.claim_poll_checkpoint(
            trigger.id, seen=checkpoint, expected_seq=poll_sequence(cfg), claimed_at=now
        ):
            return False
        observation = await poll_check(trigger)
        if observation is None:
            return False
        if not observation.fire:
            # Baseline-only change: conditional, so a concurrent worker or config edit is never overwritten.
            _ = await agent_trigger_dao.advance_poll_baseline(
                trigger.id, expected_seq=observation.expected_seq, value=observation.value
            )
            return False
        # Handed to `enqueue_due_trigger`, which advances the baseline in the transaction that enqueues.
        trigger.config[POLL_OBSERVED_KEY] = observation.value
        return True

    if t == "on_message":
        return await _evaluate_message_trigger(trigger)

    if t == "webhook":
        return False

    return False


async def poll_check(trigger: AgentTriggerRecord) -> PollObservation | None:
    """Fetch the poll target and compare it with the stored baseline; never writes config.

    Returns None when nothing needs recording. A first poll yields a baseline-only observation. With
    ``fire_on=match`` an execution is warranted only when the value enters the match value.
    """
    cfg = _json_config(trigger.config)
    url = cfg.get("url")
    if not isinstance(url, str) or not url:
        return None
    try:
        url = await validate_public_url(url)
        method = cfg.get("method", "GET")
        if not isinstance(method, str):
            return None
        headers = _config_headers(cfg.get("headers", {}))
        if headers is None:
            return None
        async with public_http_client(timeout=10, follow_redirects=False) as client:
            resp = await client.request(method, url, headers=headers)
            raise_for_status_without_url(resp, "Poll target")

        data = json_value_from_response(resp)
        json_path = cfg.get("json_path", "$")
        if not isinstance(json_path, str):
            return None
        current_str = str(extract_json_path(data, json_path))
        previous = cfg.get("_last_value")
        previous = previous if isinstance(previous, str) else None
        if previous == current_str:
            return None

        rule_met = cfg.get("fire_on", "change") != "match" or current_str == str(cfg.get("match_value", ""))
        fire = previous is not None and rule_met
        return PollObservation(value=current_str, expected_seq=poll_sequence(cfg), fire=fire)
    except OutboundPolicyError as exc:
        logger.warning("Poll blocked by outbound policy for trigger {}: {}", trigger.id, exc)
        return None
    except Exception as e:
        # Only the status text is free of the request: a refused header is quoted with its value.
        detail = str(e) if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
        logger.warning(f"Poll failed for trigger {trigger.id}: {detail}")
        return None


def extract_json_path(data: object, path: str) -> object:
    if path == "$" or not path:
        return data
    parts = path.lstrip("$.").split(".")
    current: object = data
    for part in parts:
        if _is_dict(current):
            current = current.get(part)
        elif is_any_list(current) and part.isdigit():
            current = current[int(part)]
        else:
            return None
    return current


async def _evaluate_message_trigger(trigger: AgentTriggerRecord) -> bool:
    """Whether a watched message arrived. A completed miss is remembered, so the next ticks skip the trigger."""
    outcome = await scan_messages(trigger)
    match outcome:
        case MessageMatch():
            trigger.config["_matched_message"] = outcome.content
            trigger.config["_matched_message_id"] = outcome.message_id
            trigger.config["_matched_from"] = outcome.matched_from
            # Handed to `enqueue_due_trigger`, which records it in the transaction that queues the execution.
            trigger.message_scan = outcome.scan
            return True
        case MessageMiss():
            _ = await record_miss(trigger.id, outcome.scan)
            return False
        case MessageCheckFailed():
            return False
        case _:
            assert_never(outcome)
