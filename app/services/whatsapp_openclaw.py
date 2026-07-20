"""OpenClaw / WAHA WhatsApp sender.

Sends messages via the WAHA REST API that OpenClaw exposes.

WAHA setup (one-time):
  1. Start WAHA: docker run -p 3000:3000 devlikeapro/waha
  2. Scan QR at http://localhost:3000/dashboard
  3. In WAHA dashboard → Webhooks → add:
       URL : https://kgirdharlal-recruitment.vercel.app/api/v1/webhook/whatsapp
       Events: message
  4. Set env vars:
       OPENCLAW_API_URL = http://<your-host>:3000
       OPENCLAW_API_KEY = <from WAHA dashboard>
       OPENCLAW_SESSION = default
       OPENCLAW_WEBHOOK_SECRET = <any secret string, same in both places>

Phone format: Indian numbers stored as "9876543210" or "+919876543210"
are normalised to "919876543210@c.us" for WAHA.
"""
import re
from datetime import datetime, timedelta

import httpx
from app.config import get_settings
from app.utils.logging import get_logger
from app.utils.phone import jid_local, normalize_indian_mobile, to_chat_id

logger = get_logger(__name__)
settings = get_settings()

_POSITIVE = {"yes", "yeah", "yep", "yup", "haan", "ha", "ok", "okay",
             "sure", "interested", "apply", "want", "i want", "send", "great",
             "good", "fine", "confirm", "confirmed", "proceed"}

_NEGATIVE = {"no", "nahi", "nope", "not interested", "not now", "later",
             "busy", "already placed", "not looking", "stop", "unsubscribe"}


def _fmt_phone(phone: str) -> str | None:
    """Normalise any Indian mobile to WAHA chatId format: 91XXXXXXXXXX@c.us.
    Returns None when the number isn't a usable Indian mobile."""
    return to_chat_id(phone)


def _extract_phone(chat_id: str) -> str:
    """Convert any WhatsApp JID back to its local part (drops @c.us/@s.whatsapp.net/@lid)."""
    return jid_local(chat_id)


def _word_match(text: str, keywords) -> bool:
    """Whole-word/phrase match. Substring checks classified 'thanks' as positive
    ('ha' inside it) and 'notice period' as negative ('no' inside it)."""
    t = text.strip().lower()
    return any(re.search(r"\b" + re.escape(kw) + r"\b", t) for kw in keywords)


def is_positive(text: str) -> bool:
    # a negative phrase anywhere vetoes positive ("no, not interested" contains "interested")
    if _word_match(text, _NEGATIVE):
        return False
    return _word_match(text, _POSITIVE)


def is_negative(text: str) -> bool:
    return _word_match(text, _NEGATIVE)


# ── Official WhatsApp Business (Cloud) API ────────────────────────────────────
# Ban-proof path: Meta's Cloud API (or a Cloud-API-compatible BSP endpoint).
# Rules: free-form text delivers only inside the 24h window after the
# candidate's last inbound message; business-initiated outreach outside that
# window must use an APPROVED template (send_whatsapp_template).

async def _cloud_creds(db=None) -> dict:
    """Resolve Cloud API credentials — UI-saved settings (app_settings) win,
    .env is the fallback. Same pattern as the Apps Script calendar URL."""
    creds = {
        "token": settings.wa_cloud_access_token,
        "phone_id": settings.wa_cloud_phone_number_id,
        "template": settings.wa_cloud_outreach_template,
        "lang": settings.wa_cloud_template_lang,
    }
    if db is not None:
        try:
            from app.services.app_settings import get_setting
            for key, name in (("token", "wa_cloud_access_token"),
                              ("phone_id", "wa_cloud_phone_number_id"),
                              ("template", "wa_cloud_outreach_template"),
                              ("lang", "wa_cloud_template_lang")):
                v = await get_setting(db, name)
                if v:
                    creds[key] = v
        except Exception:
            pass
    return creds


def _cloud_configured_creds(creds: dict) -> bool:
    return bool(creds.get("token") and creds.get("phone_id"))


def _cloud_configured() -> bool:
    return bool(settings.wa_cloud_access_token and settings.wa_cloud_phone_number_id)


def _cloud_url(phone_id: str | None = None) -> str:
    return (f"{settings.wa_cloud_api_base.rstrip('/')}/"
            f"{settings.wa_cloud_api_version}/{phone_id or settings.wa_cloud_phone_number_id}/messages")


async def _cloud_post(payload: dict, creds: dict | None = None) -> tuple[str | None, str | None]:
    """POST to the Cloud API. Returns (message_id, error_code)."""
    token = (creds or {}).get("token") or settings.wa_cloud_access_token
    phone_id = (creds or {}).get("phone_id") or settings.wa_cloud_phone_number_id
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(_cloud_url(phone_id), json=payload, headers=headers)
            data = r.json() if r.content else {}
            if r.status_code == 200:
                msgs = data.get("messages") or []
                return (msgs[0].get("id") if msgs else "sent"), None
            err = (data.get("error") or {})
            code = str(err.get("code") or r.status_code)
            logger.warning("WA Cloud API %s: %s", code, str(err.get("message"))[:150])
            return None, code
    except Exception as exc:
        logger.error("WA Cloud API request failed: %s", exc)
        return None, "network"


async def send_whatsapp_cloud_text(phone: str, message: str) -> str | None:
    """Free-form text via Cloud API (valid inside the 24h customer window)."""
    mobile = normalize_indian_mobile(phone) if "@" not in (phone or "") else None
    to = f"91{mobile}" if mobile else jid_local(phone or "")
    if not to:
        return None
    msg_id, _err = await _cloud_post({
        "messaging_product": "whatsapp", "to": to,
        "type": "text", "text": {"preview_url": False, "body": message},
    })
    if msg_id:
        logger.info("WhatsApp sent via Cloud API to %s id=%s", to, msg_id)
    return msg_id


async def send_whatsapp_template(phone: str, template: str | None = None,
                                 params: list[str] | None = None,
                                 lang: str | None = None, db=None) -> str | None:
    """Business-initiated template message (required outside the 24h window).
    Uses wa_cloud_outreach_template when no template name is passed."""
    creds = await _cloud_creds(db)
    template = template or creds.get("template")
    if not (_cloud_configured_creds(creds) and template):
        return None
    mobile = normalize_indian_mobile(phone)
    if not mobile:
        return None
    components = []
    if params:
        components.append({"type": "body",
                           "parameters": [{"type": "text", "text": str(p)[:600]} for p in params]})
    msg_id, _err = await _cloud_post({
        "messaging_product": "whatsapp", "to": f"91{mobile}",
        "type": "template",
        "template": {"name": template,
                     "language": {"code": lang or creds.get("lang") or "en"},
                     **({"components": components} if components else {})},
    }, creds)
    if msg_id:
        logger.info("WhatsApp template '%s' sent via Cloud API to 91%s id=%s", template, mobile, msg_id)
    return msg_id


async def send_whatsapp(phone: str, message: str, db=None,
                        *, job_id: int | None = None,
                        candidate_id: int | None = None,
                        origin: str = "SYSTEM",
                        conversation_id: int | None = None,
                        conversation_version: int | None = None) -> str | None:
    """Send a WhatsApp message.

    Priority:
    1. Queue to DB wa_queue table (polled by bridge.js every 3 s) — works with no public URL
    2. Direct WAHA/OpenClaw REST call (legacy, if OPENCLAW_API_URL is set)
    Returns a pseudo-ID on queue success, real ID on direct send, or None on failure.

    OUTBOUND outreach passes a phone string from a CSV/portal — it is normalized
    to a clean Indian mobile FIRST, and junk / invalid numbers (landlines, "NA",
    <10 digits, Excel ".0" artifacts) are never queued (we return None so the
    caller treats the candidate as unreachable instead of sending garbage).

    REPLIES to inbound messages may pass a full WhatsApp JID (e.g. a privacy
    '<id>@lid' or '...@c.us'); those are passed through to the bridge AS-IS so
    the reply actually reaches the person who messaged us.

    job_id / candidate_id: optional traceability context for just-in-time
    validation. When set, the poll endpoint will validate the live job/candidate
    state before handing the message to the bridge.

    origin / conversation_id / conversation_version: conversation-ownership
    context. origin='AI' rows face the ownership pre-send gate twice — here
    (covers the Cloud path, which sends immediately) and again at /wa/poll
    claim time. conversation_version is the Conversation.version snapshotted
    BEFORE the AI started composing; a mismatch means the thread moved on
    (takeover/handback) and the reply is stale.
    """
    is_jid = "@" in (phone or "")
    if is_jid:
        # A full JID from an inbound reply — send to it verbatim.
        queue_phone = phone
    else:
        mobile = normalize_indian_mobile(phone)
        if not mobile:
            logger.warning("WhatsApp skipped — %r is not a valid Indian mobile", phone)
            return None
        # Clean 91-prefixed digits — the Baileys bridge turns these into the
        # correct '91XXXXXXXXXX@s.whatsapp.net' JID itself. We deliberately do
        # NOT store an '@c.us' chat id here: the bridge sends to that domain
        # as-is, which is wrong for Baileys.
        queue_phone = f"91{mobile}"

    # ── Tracking + guards (any send path, whenever we have a DB session) ────
    # EVERY send gets a wa_queue row. Cloud API sends previously left no record
    # at all — no delivery ticks, no audit trail — and bypassed the just-in-time
    # validation the bridge queue gets at poll time. The row is created BEFORE
    # the send attempt: the Cloud path marks it SENT immediately, the bridge
    # path leaves it PENDING for /wa/poll.
    row = None
    if db is not None:
        try:
            from sqlalchemy import and_, or_, select
            from app.models.wa_queue import WAQueue, WAQueueStatus

            # Idempotency: the same text to the same number, either still
            # waiting (PENDING) or just sent (SENT in the last 10 min — covers
            # the immediate Cloud path), is a double-trigger, not a new message.
            recent = datetime.utcnow() - timedelta(minutes=10)
            existing = (await db.execute(
                select(WAQueue).where(
                    WAQueue.phone == queue_phone,
                    WAQueue.message == message,
                    or_(
                        WAQueue.status == WAQueueStatus.PENDING,
                        and_(WAQueue.status == WAQueueStatus.SENT,
                             WAQueue.sent_at.isnot(None),
                             WAQueue.sent_at >= recent),
                    ),
                )
            )).scalars().first()
            if existing is not None:
                logger.info("WhatsApp duplicate suppressed for %s (queue id=%d status=%s)",
                            queue_phone, existing.id, existing.status.value)
                return existing.wa_msg_id or f"queued:{existing.id}"

            # Just-in-time validation, parity with /wa/poll: a closed/paused
            # job or terminal-status candidate is blocked on EVERY path —
            # recorded as CANCELLED for the audit trail, never sent.
            from app.services.wa_queue_validator import validate_queue_item
            is_valid, cancel_reason = await validate_queue_item(
                db, job_id=job_id, candidate_id=candidate_id,
            )
            row = WAQueue(
                phone=queue_phone, message=message,
                job_id=job_id, candidate_id=candidate_id,
                origin=origin, conversation_id=conversation_id,
                conversation_version=conversation_version,
            )

            # ── Ownership gate, checkpoint 2 (AI messages only) ─────────────
            # Must run BEFORE any send path: the Cloud API branch below sends
            # immediately and never sees the poll-time gate. If the recruiter
            # took over (or the conversation version moved) while the AI was
            # composing, the reply dies here — recorded, never sent.
            #
            # Read gate state with a COLUMN select, not db.get(): the caller's
            # session loaded this Conversation before a multi-second LLM call,
            # and db.get() would return that stale identity-mapped object —
            # blind to a takeover committed by another session in the meantime.
            # A column select always hits the database.
            if is_valid and origin == "AI":
                from types import SimpleNamespace
                from app.services.conversation_policy import (
                    gate_check_for_send, record_event,
                )
                from app.models.conversation import Conversation
                conv_view = None
                if conversation_id:
                    fresh = (await db.execute(
                        select(
                            Conversation.owner_mode,
                            Conversation.auto_reply_enabled,
                            Conversation.version,
                            Conversation.typing_hold_until,
                            Conversation.ai_hold_until,
                        ).where(Conversation.id == conversation_id)
                    )).first()
                    if fresh is not None:
                        conv_view = SimpleNamespace(
                            owner_mode=fresh.owner_mode,
                            auto_reply_enabled=fresh.auto_reply_enabled,
                            version=fresh.version,
                            typing_hold_until=fresh.typing_hold_until,
                            ai_hold_until=fresh.ai_hold_until,
                        )
                gate_ok, gate_reason = gate_check_for_send(conv_view, row)
                if not gate_ok:
                    is_valid, cancel_reason = False, gate_reason
                    if conversation_id:
                        await record_event(db, conversation_id, "AI_REPLY_CANCELLED",
                                           reason=gate_reason)

            if not is_valid:
                row.status = WAQueueStatus.CANCELLED
                row.cancel_reason = cancel_reason
                db.add(row)
                await db.flush()
                logger.warning("WhatsApp send BLOCKED at send time: %s (phone=%s)",
                               cancel_reason, queue_phone)
                return None
            db.add(row)
            await db.flush()
        except Exception as exc:
            # Fail CLOSED: if we can't record/validate the send, don't send.
            # An untracked fallback here would silently bypass every guard.
            logger.error("WA queue tracking/validation failed for %s: %s — send aborted",
                         queue_phone, exc)
            return None

    # Path 0: official Cloud API, when configured — ban-proof, preferred.
    # Free-form text only lands inside the 24h reply window; if Meta rejects it
    # for being outside the window (error 131047) we retry with the approved
    # outreach template, else fall through to the bridge queue.
    _creds = await _cloud_creds(db)
    if _cloud_configured_creds(_creds):
        msg_id, err = await _cloud_post({
            "messaging_product": "whatsapp",
            "to": queue_phone if not is_jid else jid_local(phone),
            "type": "text", "text": {"preview_url": False, "body": message},
        }, _creds)
        if not msg_id and err == "131047" and _creds.get("template"):
            msg_id = await send_whatsapp_template(phone, db=db)
        if msg_id:
            if row is not None:
                from app.models.wa_queue import WAQueueStatus as _WQS
                row.status = _WQS.SENT
                row.sent_at = datetime.utcnow()
                row.wa_msg_id = str(msg_id)[:160]
                # Flush so the SENT state is visible to any query in this
                # transaction (idempotency checks, dashboards) before the
                # caller commits. NOTE: only the caller's commit makes it
                # durable — a caller crash after a real Cloud send still
                # rolls this back to PENDING and risks a duplicate; that
                # residual window is inherent to send-then-record.
                try:
                    await db.flush()
                except Exception:
                    pass
            logger.info("WhatsApp sent via Cloud API to %s id=%s", queue_phone, msg_id)
            return msg_id
        logger.warning("Cloud API send failed (%s) — falling back to bridge queue", err)

    # Path 1: DB queue (bridge.js polls /api/v1/wa/poll) — row stays PENDING.
    if row is not None:
        logger.info("WhatsApp queued to DB (id=%d) for %s (job=%s cand=%s)",
                    row.id, queue_phone, job_id, candidate_id)
        return f"queued:{row.id}"

    # Path 2: Direct WAHA call (if URL configured)
    if not settings.openclaw_api_url:
        logger.warning("WhatsApp not configured — no DB session and OPENCLAW_API_URL not set")
        return None

    # For a bare phone use the normalized chatId; for a JID, send it verbatim.
    chat_id = queue_phone if is_jid else _fmt_phone(phone)
    if not chat_id:
        logger.warning("WhatsApp skipped — %r is not a valid Indian mobile", phone)
        return None
    url = f"{settings.openclaw_api_url.rstrip('/')}/api/sendText"
    headers = {}
    if settings.openclaw_api_key:
        headers["X-Api-Key"] = settings.openclaw_api_key

    payload = {"chatId": chat_id, "text": message, "session": settings.openclaw_session}

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            msg_id = data.get("id") or data.get("key", {}).get("id", "sent")
            logger.info("WhatsApp sent via OpenClaw to %s id=%s", chat_id, msg_id)
            return msg_id
    except Exception as exc:
        logger.error("OpenClaw direct send failed to %s: %s", chat_id, exc)
        return None
