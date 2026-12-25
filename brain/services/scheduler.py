from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from devices import mcp_bridge, wol
import llm
from memory import (
    DEFAULT_DB_PATH,
    _utc_now,
    add_notification,
    apply_memory_updates,
    get_meta,
    list_due_unreminded_tasks,
    list_workflows,
    mark_task_reminded,
    parse_iso_utc,
    recent_events,
    set_meta,
    update_workflow,
)
from social.reply import queue_direct_reply, resolve_reply_target

logger = logging.getLogger("kova.brain.scheduler")
DEFAULT_INTERVAL_SECONDS = 15.0
DEFAULT_WAIT_PC_TIMEOUT_SECONDS = 300


async def tick_reminders(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    now: datetime | None = None,
) -> int:
    due_tasks = list_due_unreminded_tasks(now=now, db_path=db_path)
    for task in due_tasks:
        title = f"Reminder ({task.person})" if task.person else "Reminder"
        add_notification(title, task.description, target="auto", db_path=db_path)
        mark_task_reminded(task.id, db_path=db_path)
    return len(due_tasks)


async def _run_workflow_step(
    workflow_id: int,
    goal: str,
    step: dict,
    context: dict,
    *,
    db_path: Path,
    now: datetime,
) -> tuple[str, dict]:
    """Execute one step. Returns ('advance'|'wait'|'fail', updated_context)."""
    step_type = str(step.get("type") or "").strip().lower()

    if step_type == "direct_reply":
        text = str(step.get("text") or "").strip()
        if not text:
            context["error"] = "direct_reply step missing text"
            return "fail", context
        resolved = resolve_reply_target(
            task_id=step.get("task_id"),
            reply_handle=step.get("reply_handle"),
            person=step.get("person"),
            db_path=db_path,
        )
        if resolved is None:
            context["error"] = "could not resolve reply_handle"
            return "fail", context
        handle, person, source_app = resolved
        queued = queue_direct_reply(
            handle, text, person=person, source_app=source_app, db_path=db_path
        )
        context["last_reply_id"] = queued.id
        return "advance", context

    if step_type in {"wake_pc", "boot_pc"}:
        if not await mcp_bridge.is_pc_online():
            wol.send_wake_on_lan()
        return "advance", context

    if step_type == "wait_pc_online":
        if await mcp_bridge.is_pc_online():
            context.pop("wait_started_at", None)
            return "advance", context
        started_raw = context.get("wait_started_at")
        started = parse_iso_utc(started_raw) if isinstance(started_raw, str) else None
        if started is None:
            context["wait_started_at"] = _utc_now(now)
            return "wait", context
        timeout_s = float(step.get("timeout_seconds", DEFAULT_WAIT_PC_TIMEOUT_SECONDS))
        if (now - started).total_seconds() >= timeout_s:
            context["error"] = f"PC did not come online within {int(timeout_s)}s"
            return "fail", context
        return "wait", context

    if step_type == "pc_command":
        command = str(step.get("command") or step.get("text") or "").strip()
        if not command:
            context["error"] = "pc_command step missing command"
            return "fail", context
        reply = await llm.ask_kova(
            command,
            source="workflow",
            pc_online=True,
            can_wake=False,
        )
        context["last_pc_result"] = reply.speech or reply.subtitle
        return "advance", context

    if step_type == "notify_user":
        title = str(step.get("title") or "Kova").strip() or "Kova"
        body = str(step.get("body") or goal).strip() or goal
        target = str(step.get("target") or "auto").strip() or "auto"
        add_notification(title, body, target=target, db_path=db_path)
        return "advance", context

    context["error"] = f"unknown workflow step type: {step_type!r}"
    return "fail", context


async def tick_workflows(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    now: datetime | None = None,
) -> int:
    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    workflows = list_workflows(status="running", db_path=db_path)
    executed = 0

    for wf in workflows:
        idx = wf.current_step
        context = dict(wf.context)
        while idx < len(wf.steps):
            step = wf.steps[idx]
            try:
                outcome, context = await _run_workflow_step(
                    wf.id,
                    wf.goal,
                    step,
                    context,
                    db_path=db_path,
                    now=current_time,
                )
            except Exception as exc:
                context["error"] = str(exc)
                update_workflow(
                    wf.id,
                    current_step=idx,
                    status="failed",
                    context=context,
                    db_path=db_path,
                )
                break

            executed += 1
            if outcome == "advance":
                idx += 1
                status = "done" if idx >= len(wf.steps) else "running"
                update_workflow(
                    wf.id,
                    current_step=idx,
                    status=status,
                    context=context,
                    db_path=db_path,
                )
            elif outcome == "wait":
                update_workflow(
                    wf.id,
                    current_step=idx,
                    status="running",
                    context=context,
                    db_path=db_path,
                )
                break
            else:
                update_workflow(
                    wf.id,
                    current_step=idx,
                    status="failed",
                    context=context,
                    db_path=db_path,
                )
                break
        else:
            if wf.status == "running":
                update_workflow(
                    wf.id,
                    current_step=idx,
                    status="done",
                    context=context,
                    db_path=db_path,
                )

    return executed


async def tick_daily_consolidation(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    now: datetime | None = None,
) -> bool:
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")
    if get_meta("last_consolidation_date", db_path=db_path) == today:
        return False

    events = recent_events(db_path=db_path)
    last_id = int(get_meta("last_consolidated_event_id", db_path=db_path) or "0")
    new_events = [e for e in events if e.id > last_id]
    if not new_events:
        return False

    memories = await llm.consolidate_memories(new_events)
    if memories:
        apply_memory_updates(memories_add=memories, db_path=db_path)
    set_meta("last_consolidation_date", today, db_path=db_path)
    set_meta("last_consolidated_event_id", str(new_events[-1].id), db_path=db_path)
    return True


async def run_scheduler_once(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    now: datetime | None = None,
) -> dict[str, int | bool]:
    reminders = 0
    workflow_steps = 0
    consolidated = False
    try:
        reminders = await tick_reminders(db_path=db_path, now=now)
    except Exception as exc:
        logger.warning("Reminder tick failed: %s", exc)
    try:
        workflow_steps = await tick_workflows(db_path=db_path, now=now)
    except Exception as exc:
        logger.warning("Workflow tick failed: %s", exc)
    try:
        consolidated = await tick_daily_consolidation(db_path=db_path, now=now)
    except Exception as exc:
        logger.warning("Daily consolidation tick failed: %s", exc)
    return {
        "reminders": reminders,
        "workflow_steps": workflow_steps,
        "consolidated": consolidated,
    }


async def scheduler_loop(
    db_path_getter: Callable[[], Path],
    *,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        await run_scheduler_once(db_path=db_path_getter())
