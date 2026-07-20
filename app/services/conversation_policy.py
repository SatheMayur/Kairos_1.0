"""Conversation ownership policy — the deterministic law of who may speak.

This module is the ONLY writer of Conversation.owner_mode. The AI model can
request actions (needs_human etc.); it can never execute a transition or
bypass the gates here. See WA_CONVERSATION_INTELLIGENCE_PLAN.md §C/§F/§H.

Three checkpoints use this module:
  1. before generation  — ai_may_generate() in the webhook, so we don't spend
     tokens composing a reply that can't send;
  2. before queueing    — checked inside send_whatsapp() for origin='AI'
     (also covers the Cloud API path, which sends immediately);
  3. at bridge claim    — gate_check_for_send() in /wa/poll, the last line of
     defence right before the message leaves.
"""
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation
from app.models.conversation_event import ConversationEvent
from app.utils.logging import get_logger

logger = get_logger(__name__)

# ── Modes ─────────────────────────────────────────────────────────────────────
AI_OWNED = "AI_OWNED"
HUMAN_OWNED = "HUMAN_OWNED"
SHARED_ASSIST = "SHARED_ASSIST"
ESCALATED = "ESCALATED"
CLOSED = "CLOSED"

ALL_MODES = {AI_OWNED, HUMAN_OWNED, SHARED_ASSIST, ESCALATED, CLOSED}

# Every legal (from, to) pair. Anything else raises IllegalTransition.
# ESCALATED exits require a human actor — enforced in transition(), not here.
_LEGAL = {
    (AI_OWNED, HUMAN_OWNED), (AI_OWNED, SHARED_ASSIST), (AI_OWNED, ESCALATED), (AI_OWNED, CLOSED),
    (HUMAN_OWNED, AI_OWNED), (HUMAN_OWNED, SHARED_ASSIST), (HUMAN_OWNED, ESCALATED), (HUMAN_OWNED, CLOSED),
    (SHARED_ASSIST, AI_OWNED), (SHARED_ASSIST, HUMAN_OWNED), (SHARED_ASSIST, ESCALATED), (SHARED_ASSIST, CLOSED),
    (ESCALATED, AI_OWNED), (ESCALATED, HUMAN_OWNED), (ESCALATED, CLOSED),
    (CLOSED, AI_OWNED), (CLOSED, SHARED_ASSIST),
}

# Hold windows (seconds). Business-tunable; promoted to a settings table in
# Phase 4 of the plan.
HOLD_OPEN_SECONDS = 120     # recruiter has the thread open on screen
TYPING_HOLD_SECONDS = 20    # recruiter is actively typing


class IllegalTransition(Exception):
    pass


class StaleConversation(Exception):
    """Someone else changed the conversation between our read and our write."""


def effective_mode(conv: Conversation) -> str:
    """NULL-safe read — legacy rows pre-backfill count as AI_OWNED."""
    return conv.owner_mode or AI_OWNED


def auto_reply_on(conv: Conversation) -> bool:
    return conv.auto_reply_enabled if conv.auto_reply_enabled is not None else True


HUMAN_MODES = {HUMAN_OWNED, SHARED_ASSIST, ESCALATED}


def human_involved(conv: Conversation, now: datetime | None = None) -> tuple[bool, str | None]:
    """Is a human on (or holding) this thread? CLOSED does NOT count — an old
    closed thread for another job must never freeze automation for the person.
    """
    now = now or datetime.utcnow()
    mode = effective_mode(conv)
    if mode in HUMAN_MODES:
        return True, f"owner_mode={mode}"
    if conv.typing_hold_until and conv.typing_hold_until > now:
        return True, "recruiter_typing"
    if conv.ai_hold_until and conv.ai_hold_until > now:
        return True, "thread_open_hold"
    return False, None


def ai_may_generate(conv: Conversation | None, now: datetime | None = None) -> tuple[bool, str | None]:
    """Checkpoint 1: may the AI even start composing for this thread?

    Returns (allowed, block_reason). A missing conversation row means no human
    was ever involved — AI may proceed.
    """
    if conv is None:
        return True, None
    now = now or datetime.utcnow()
    mode = effective_mode(conv)
    if mode != AI_OWNED:
        return False, f"owner_mode={mode}"
    if not auto_reply_on(conv):
        return False, "auto_reply_disabled"
    if conv.typing_hold_until and conv.typing_hold_until > now:
        return False, "recruiter_typing"
    if conv.ai_hold_until and conv.ai_hold_until > now:
        return False, "thread_open_hold"
    return True, None


async def transition(
    db: AsyncSession,
    conv: Conversation,
    to_mode: str,
    *,
    actor_type: str,          # RECRUITER | SYSTEM | AI | CANDIDATE
    actor_id: str | None = None,
    reason: str | None = None,
    payload: dict | None = None,
) -> bool:
    """Move a conversation to a new mode. Sole writer of owner_mode.

    Optimistic-locked: the UPDATE carries WHERE version = <read version>; if
    another session moved the row first, StaleConversation is raised and the
    caller re-reads. The audit event is added in the SAME transaction — a mode
    change without its ledger row cannot happen.

    Returns False (no-op, no event) when already in to_mode.
    """
    from_mode = effective_mode(conv)
    if to_mode not in ALL_MODES:
        raise IllegalTransition(f"unknown mode {to_mode!r}")
    if from_mode == to_mode:
        return False
    if (from_mode, to_mode) not in _LEGAL:
        raise IllegalTransition(f"{from_mode} -> {to_mode}")
    if from_mode == ESCALATED and actor_type not in ("RECRUITER",):
        # Invariant: escalations are only ever resolved by a human.
        raise IllegalTransition(f"ESCALATED can only be exited by a recruiter (actor={actor_type})")

    now = datetime.utcnow()
    values: dict = {
        "owner_mode": to_mode,
        "version": (conv.version or 0) + 1,
        "updated_at": now,
    }
    if to_mode == HUMAN_OWNED:
        values.update(
            auto_reply_enabled=False,
            human_takeover_at=now,
            taken_over_by=(actor_id or actor_type)[:64],
            takeover_reason=(reason or "")[:200] or None,
            last_human_activity_at=now,
        )
    elif to_mode == AI_OWNED:
        values.update(
            auto_reply_enabled=True,
            human_takeover_at=None,
            taken_over_by=None,
            takeover_reason=None,
            keep_human=False,
        )
        if from_mode == ESCALATED:
            values.update(resolved_at=now, resolved_by=(actor_id or actor_type)[:64])
    elif to_mode == SHARED_ASSIST:
        values.update(auto_reply_enabled=False)
    elif to_mode == ESCALATED:
        values.update(
            auto_reply_enabled=False,
            escalated_at=now,
            escalated_reason=(reason or "")[:200] or None,
        )
    elif to_mode == CLOSED:
        values.update(
            auto_reply_enabled=False,
            closed_at=now,
            close_reason=(reason or "")[:200] or None,
        )

    res = await db.execute(
        update(Conversation)
        .where(
            Conversation.id == conv.id,
            # NULL-safe version match for legacy rows
            (Conversation.version == conv.version)
            if conv.version is not None
            else Conversation.version.is_(None),
        )
        .values(**values)
    )
    if res.rowcount == 0:
        raise StaleConversation(
            f"conversation {conv.id} moved past version {conv.version} during {from_mode}->{to_mode}"
        )
    # Keep the in-memory object honest for the rest of the request.
    for k, v in values.items():
        setattr(conv, k, v)

    db.add(ConversationEvent(
        conversation_id=conv.id,
        event_type="HANDBACK" if to_mode == AI_OWNED else
                   ("HUMAN_TAKEOVER" if to_mode == HUMAN_OWNED else "MODE_CHANGE"),
        actor_type=actor_type,
        actor_id=actor_id,
        from_mode=from_mode,
        to_mode=to_mode,
        reason=reason,
        payload=payload,
    ))
    logger.info("Conversation %d: %s -> %s by %s (%s)",
                conv.id, from_mode, to_mode, actor_id or actor_type, reason or "-")
    return True


async def record_event(
    db: AsyncSession,
    conversation_id: int,
    event_type: str,
    *,
    actor_type: str = "SYSTEM",
    actor_id: str | None = None,
    reason: str | None = None,
    payload: dict | None = None,
) -> None:
    """Append a non-transition audit event (suppressions, cancellations, holds)."""
    db.add(ConversationEvent(
        conversation_id=conversation_id,
        event_type=event_type,
        actor_type=actor_type,
        actor_id=actor_id,
        reason=reason,
        payload=payload,
    ))


async def cancel_pending_ai(db: AsyncSession, conversation_id: int, reason: str) -> int:
    """Kill every un-sent AI message for this thread in one atomic UPDATE.

    Only PENDING rows can die here; anything the bridge already claimed is in
    flight and is instead caught (if still possible) by the poll-time gate.
    """
    from app.models.wa_queue import WAQueue, WAQueueStatus

    res = await db.execute(
        update(WAQueue)
        .where(
            WAQueue.conversation_id == conversation_id,
            WAQueue.origin == "AI",
            WAQueue.status == WAQueueStatus.PENDING,
        )
        .values(status=WAQueueStatus.CANCELLED, cancel_reason=reason)
    )
    count = res.rowcount or 0
    if count:
        await record_event(
            db, conversation_id, "AI_REPLY_CANCELLED",
            reason=reason, payload={"cancelled": count},
        )
        logger.info("Cancelled %d pending AI message(s) for conversation %d (%s)",
                    count, conversation_id, reason)
    return count


async def take_over(
    db: AsyncSession,
    convs: list[Conversation],
    *,
    actor: str,
    reason: str,
) -> int:
    """Business rule 1: a recruiter claims these conversations.

    For each thread: HUMAN_OWNED transition (one retry on a version race) and
    atomic cancellation of any queued-but-unsent AI messages. Shared by the
    manual-send path and the explicit Take-over button so the two can never
    drift apart. Bookkeeping failures are logged, never raised — a takeover
    must not lose the recruiter's own message.
    """
    changed = 0
    now = datetime.utcnow()
    for c in convs:
        try:
            try:
                did = await transition(db, c, HUMAN_OWNED, actor_type="RECRUITER",
                                        actor_id=actor, reason=reason)
            except StaleConversation:
                await db.refresh(c)          # someone raced us — retry once on fresh state
                did = await transition(db, c, HUMAN_OWNED, actor_type="RECRUITER",
                                       actor_id=actor, reason=reason)
            if did:
                changed += 1
            await cancel_pending_ai(db, c.id, "human_takeover")
        except Exception as exc:
            logger.error("Takeover failed for conversation %d: %s", c.id, exc)
        c.last_human_activity_at = now
    return changed


async def candidate_human_held(db: AsyncSession, candidate_id: int) -> Conversation | None:
    """Is any of this candidate's threads held by a human (plan §F.1.5)?

    The single guard used by every automation loop (follow-ups, interview
    scheduling) before messaging a candidate. Returns the first held
    conversation, or None when automation may proceed.
    """
    from sqlalchemy import select
    convs = (await db.execute(
        select(Conversation).where(Conversation.candidate_id == candidate_id)
    )).scalars().all()
    for c in convs:
        held, _ = human_involved(c)
        if held:
            return c
    return None


async def purge_conversation_refs(db: AsyncSession, conv_ids: list[int]) -> None:
    """Call BEFORE deleting Conversation rows (candidate/job purge).

    conversation_event and wa_queue.conversation_id both FK into conversation —
    a bare delete raises a ForeignKeyViolation once a thread has ledger events
    or traced queue rows. Events are purged with the thread; queue rows are
    detached (their send history survives on their own audit fields).
    """
    if not conv_ids:
        return
    from sqlalchemy import delete as sa_delete
    from app.models.wa_queue import WAQueue
    await db.execute(sa_delete(ConversationEvent).where(
        ConversationEvent.conversation_id.in_(conv_ids)))
    await db.execute(update(WAQueue).where(
        WAQueue.conversation_id.in_(conv_ids)).values(conversation_id=None))


async def merge_conversation_refs(db: AsyncSession, from_id: int, into_id: int) -> None:
    """Re-point ledger events and queue rows when two threads are merged
    (unassigned-bucket stitch) so the source row can be deleted without
    violating FKs — and without losing its audit history."""
    from app.models.wa_queue import WAQueue
    await db.execute(update(ConversationEvent).where(
        ConversationEvent.conversation_id == from_id).values(conversation_id=into_id))
    await db.execute(update(WAQueue).where(
        WAQueue.conversation_id == from_id).values(conversation_id=into_id))


def gate_check_for_send(conv: Conversation | None, queue_row, now: datetime | None = None) -> tuple[bool, str | None]:
    """Checkpoint 3: final pre-send validation for an origin='AI' queue row.

    Called at /wa/poll claim time under the poll lock (and inside send_whatsapp
    for the immediate Cloud path), so check-and-claim commit together.
    Every condition of plan §H must hold; the first failure names the reason.
    """
    now = now or datetime.utcnow()
    if (queue_row.origin or "SYSTEM") != "AI":
        return True, None                      # HUMAN/SYSTEM rows: ownership gate not applicable
    if conv is None:
        # An AI row MUST be traceable to its conversation; fail closed.
        return False, "gate:conversation_missing"
    if effective_mode(conv) != AI_OWNED:
        return False, f"gate:owner_mode={effective_mode(conv)}"
    if not auto_reply_on(conv):
        return False, "gate:auto_reply_disabled"
    if conv.typing_hold_until and conv.typing_hold_until > now:
        return False, "gate:recruiter_typing"
    if conv.ai_hold_until and conv.ai_hold_until > now:
        return False, "gate:thread_open_hold"
    if queue_row.requires_approval:
        return False, "gate:approval_required"
    if (queue_row.conversation_version is not None
            and (conv.version or 0) != queue_row.conversation_version):
        return False, (f"gate:stale_version (queued@v{queue_row.conversation_version}, "
                       f"now v{conv.version or 0})")
    return True, None


def set_open_hold(conv: Conversation, now: datetime | None = None) -> None:
    """Rule 2: recruiter opened the thread — temporary hold, no mode change."""
    from datetime import timedelta
    now = now or datetime.utcnow()
    conv.ai_hold_until = now + timedelta(seconds=HOLD_OPEN_SECONDS)


def set_typing_hold(conv: Conversation, now: datetime | None = None) -> None:
    """Rule 3: recruiter is typing — hard block, self-expiring."""
    from datetime import timedelta
    now = now or datetime.utcnow()
    conv.typing_hold_until = now + timedelta(seconds=TYPING_HOLD_SECONDS)
