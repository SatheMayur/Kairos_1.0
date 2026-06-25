"""When a plan refresh hits a momentary Gemini outage, reuse today's already
AI-written plan rather than dropping to the templated rule-based plan; only fall
to rules when there is no recent AI plan to reuse."""
import pytest

import app.services.orchestrator as orch
from app.models.daily_plan import DailyPlan


@pytest.mark.asyncio
async def test_reuses_recent_ai_plan_when_gemini_down(db_session, monkeypatch):
    # A good AI plan already exists from this morning's run.
    db_session.add(DailyPlan(
        manager_note="Morning AI note",
        priorities=[{"title": "Interview prep", "why": "today", "action": "open Interviews"}],
        situation={}, source="ai",
    ))
    await db_session.flush()

    # Gemini is momentarily down → ai_plan_day yields nothing.
    async def dead_ai(_situation):
        return {}
    monkeypatch.setattr("app.services.ai_scoring.ai_plan_day", dead_ai)

    plan = await orch.generate_plan(db_session, persist=False)
    assert plan["source"] == "ai"
    assert plan.get("reused") is True
    assert plan["manager_note"] == "Morning AI note"


@pytest.mark.asyncio
async def test_falls_to_rules_when_no_recent_ai_plan(db_session, monkeypatch):
    async def dead_ai(_situation):
        return {}
    monkeypatch.setattr("app.services.ai_scoring.ai_plan_day", dead_ai)

    plan = await orch.generate_plan(db_session, persist=False)
    assert plan["source"] == "rules"
    assert "priorities" in plan
