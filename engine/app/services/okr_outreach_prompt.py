"""The task prompt for one batch of OKR outreach, bounded by construction: every field is cut to a fixed length and a
batch holds at most a handful of targets, so neither the prompt nor the round budget depends on the roster."""

import json
from collections.abc import Sequence
from typing import Final

from app.records.okr_outreach import OutreachEffects, OutreachKind
from app.records.okr_outreach_context import Channel, CompanyObjective, OkrPeriod, RecentMessage
from app.services.okr_outreach_effects import TargetRun
from app.services.okr_outreach_plan import MAX_KEY_RESULTS, REPLY_FORMAT, TITLE_CHARS

MAX_PROMPT_CHARS: Final = 24_000
OBJECTIVE_CHARS: Final = 120
DESCRIPTION_CHARS: Final = 100
KEY_RESULT_CHARS: Final = TITLE_CHARS
MESSAGE_CHARS: Final = 120
REPLY_CHARS: Final = 800
PERSON_ROUNDS: Final = 2
AGENT_ROUNDS: Final = 6
FINISH_ROUNDS: Final = 3


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def ask_message(period: OkrPeriod) -> str:
    """What an agent is asked: its primary objectives and key results for the period, in the form its reply is read in."""
    return (
        "[OKR Agent] Based on the company OKRs, describe your primary Objectives and Key Results "
        f"for this period ({period.start.isoformat()} ~ {period.end.isoformat()}). Reply in one message as: {REPLY_FORMAT}"
    )


def round_budget(runs: Sequence[TargetRun]) -> int:
    """Rounds a batch may use: a person costs a compose-and-send, an agent an ask and its recordings."""
    agents = sum(1 for run in runs if run.claim.kind is OutreachKind.AGENT)
    return PERSON_ROUNDS * (len(runs) - agents) + AGENT_ROUNDS * agents + FINISH_ROUNDS


def _objectives_block(objectives: Sequence[CompanyObjective]) -> str:
    if not objectives:
        return "  (No company OKRs set yet for this period)"
    lines: list[str] = []
    for number, objective in enumerate(objectives, 1):
        lines.append(f"  {number}. **{_clip(objective.title, OBJECTIVE_CHARS)}**")
        if objective.description not in (None, ""):
            lines.append(f"     Description: {_clip(objective.description, DESCRIPTION_CHARS)}")
        for index, key_result in enumerate(objective.key_results, 1):
            target = f"(Target: {key_result.target_value} {key_result.unit or ''})" if key_result.target_value else ""
            lines.append(f"     KR{index}: {_clip(key_result.title, KEY_RESULT_CHARS)}{target}")
    return "\n".join(lines)


def _history(run: TargetRun) -> str:
    if not run.messages:
        return "  (No previous conversation - treat this as first contact)"
    return "\n".join(_history_line(run, message) for message in run.messages)


def _history_line(run: TargetRun, message: RecentMessage) -> str:
    speaker = "You" if message.role == "assistant" else run.label
    return f"  [{message.created_at.strftime('%m-%d %H:%M')}] {speaker}: {_clip(message.content, MESSAGE_CHARS)}"


def _person_block(number: int, run: TargetRun) -> str:
    if run.channel is Channel.EXTERNAL:
        how = f'send_channel_message(member_name="{run.label}", message=...)'
    else:
        how = f'send_platform_message(username="{run.platform_label}", message=...)'
    return (
        f"--- Person {number}: {run.label} ---\n"
        f"  How to send: {how}\n"
        "  Recent chat history (last 3 messages):\n"
        f"{_history(run)}"
    )


def _key_result_steps(effects: OutreachEffects, objective: str, lead: str) -> list[str]:
    """The key results still to record: a call for each promised title missing, else the generic call after ``lead``."""
    if titles := effects.missing_key_results()[:MAX_KEY_RESULTS]:
        quoted = (json.dumps(_clip(title, KEY_RESULT_CHARS), ensure_ascii=False) for title in titles)
        return [
            "  Key results still to record, with exactly these titles:",
            *(
                f'    create_key_result(objective_id="{objective}", title={title}, target_value=..., unit=...)'
                for title in quoted
            ),
        ]
    return [f'  {lead}: create_key_result(objective_id="{objective}", title=..., target_value=..., unit=...)']


def _agent_block(number: int, run: TargetRun, period: OkrPeriod) -> str:
    owner, effects = run.claim.subject_id, run.effects
    window = f'period_start="{period.start.isoformat()}", period_end="{period.end.isoformat()}"'
    create_objective = f'create_objective(title="<their objective>", owner_type="agent", owner_id="{owner}", {window})'
    head = f"--- Agent {number}: {run.label} [Agent] ---\n  Owner id (use verbatim, never invent one): {owner}\n"
    if not effects.messaged:
        return (
            head + f'  STEP 1 -> send_message_to_agent(agent_name="{run.label}", message="{ask_message(period)}")\n'
            "  Stop here for this colleague. The tool acknowledges the request, not the reply."
            " Once they answer, a later batch will record their OKRs."
        )
    lines = [
        head + "  Already done, do NOT repeat: STEP 1 (the ask was sent).",
        f"  Its result was: {_clip(effects.reply, REPLY_CHARS)}",
    ]
    if effects.objective_id is None:
        lines.append(f"  Still to do, only if the result holds real OKR content: {create_objective}")
        lines += _key_result_steps(effects, "<id>", "Then each key result")
    else:
        recorded = "; ".join(_clip(item.title, KEY_RESULT_CHARS) for item in effects.key_results) or "none yet"
        lines.append(f"  The objective is recorded (id {effects.objective_id}); do NOT create another.")
        lines.append(f"  Key results already recorded: {recorded}")
        if run.retry_key_result is not None:
            lines.append(f"  Record this missing key result first: {_clip(run.retry_key_result, KEY_RESULT_CHARS)}")
        lines += _key_result_steps(
            effects, str(effects.objective_id), "Still to do: any key result of the result above not listed"
        )
    return "\n".join(lines)


def build_prompt(runs: Sequence[TargetRun], period: OkrPeriod, objectives: Sequence[CompanyObjective]) -> str:
    """The one-shot task for a batch: the period, the company's objectives, and one block per target."""
    blocks = [
        _agent_block(number, run, period) if run.claim.kind is OutreachKind.AGENT else _person_block(number, run)
        for number, run in enumerate(runs, 1)
    ]
    return (
        "[OKR OUTREACH - ONE-SHOT TASK]\n\n"
        f"Current OKR period: {period.start.isoformat()} to {period.end.isoformat()}\n\n"
        "━━━ COMPANY OBJECTIVES (share this context with each person) ━━━\n"
        f"{_objectives_block(objectives)}\n\n"
        "━━━ YOUR TASK ━━━\n"
        f"Handle the {len(runs)} target(s) below, in order. Each block names the exact tool, name and ids to use.\n"
        "• People: send ONE warm reminder that includes the company OKR context above. Do not wait for a reply.\n"
        "• Agents: follow their steps; never create a second objective or record a key result twice.\n\n"
        "━━━ RULES ━━━\n"
        "• Use only the tool, name and ids shown in each block. If a tool refuses a call, do not work around it.\n"
        "• If a send or create fails, continue with the next target. When all targets are handled, call finish.\n\n"
        f"━━━ TARGETS ({len(runs)} total) ━━━\n\n" + "\n\n".join(blocks) + "\n\n━━━ BEGIN NOW ━━━\n"
    )
