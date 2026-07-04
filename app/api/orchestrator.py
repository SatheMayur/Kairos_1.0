"""Orchestrator API — the recruitment-manager agent's daily plan."""
import logging

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, get_current_user, require_role
from app.security import SessionUser
from app.services.orchestrator import generate_plan, get_latest_plan

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/orchestrator", tags=["orchestrator"])


@router.get("/today")
async def orchestrator_today(db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT"))):
    """Return the most recent plan (for the dashboard). Read-only."""
    try:
        plan = await get_latest_plan(db)
    except Exception as exc:
        logger.warning("orchestrator_today read failed: %s", exc)
        plan = None
    return plan or {"manager_note": None, "priorities": [], "situation": {}}


@router.post("/plan")
async def orchestrator_plan(db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT"))):
    """Reason over the current state and produce a fresh plan now. No actions taken.

    The coordinator must always answer: if planning fails (DB hiccup, LLM stall),
    fall back to the last saved plan rather than surfacing a 500 to the dashboard.
    """
    try:
        return await generate_plan(db, persist=True)
    except Exception as exc:
        logger.error("orchestrator_plan failed, returning last saved plan: %s", exc)
        try:
            await db.rollback()
        except Exception:
            pass
        last = await get_latest_plan(db)
        if last:
            last["stale"] = True
            return last
        return {
            "manager_note": "I couldn't refresh the plan just now — please try again in a moment.",
            "priorities": [],
            "situation": {},
            "source": "error-fallback",
        }
