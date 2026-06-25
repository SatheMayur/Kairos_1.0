"""The all-in-one daily routine shares one 60s serverless function. These tests
lock in the budget guard: time-critical steps (reminders) always run, slow
non-critical steps are bounded, and once the budget is spent the rest are
skipped — and recorded, never silently dropped."""
import asyncio
import pytest

import app.api.cron as cron


@pytest.fixture
def stub_steps(monkeypatch):
    """Replace every sub-step + DB-touching helper with fast, side-effect-free stubs."""
    async def ok():
        return {"ok": True}

    # The cron sub-endpoints called inside cron_daily.
    for name in ("cron_reminders", "cron_source", "cron_outreach",
                 "cron_followup", "cron_schedule", "cron_post_interview"):
        monkeypatch.setattr(cron, name, ok)

    # generate_plan, memory run_sync and the digest all open real sessions —
    # neutralise them so the test exercises only the orchestration logic.
    import app.services.orchestrator as orch
    import app.services.agent_memory as mem
    async def fake_plan(db, *, persist=True):
        return {"ok": True}
    async def fake_sync(db):
        return {"synced": True}
    monkeypatch.setattr(orch, "generate_plan", fake_plan)
    monkeypatch.setattr(mem, "run_sync", fake_sync)
    # Avoid opening real DB sessions for plan/memory/digest.
    monkeypatch.setattr(cron, "AsyncSessionLocal", _NullSession)
    monkeypatch.setattr(cron.settings, "digest_enabled", False)


class _NullSession:
    async def __aenter__(self):
        return self
    async def __aexit__(self, *a):
        return False
    async def commit(self):
        pass


@pytest.mark.asyncio
async def test_all_steps_run_within_budget(stub_steps):
    result = await cron.cron_daily()
    for step in ("reminders", "source", "outreach", "followup", "schedule", "post_interview"):
        assert "error" not in result.get(step, {}), f"{step} should have run cleanly"
        assert "skipped" not in result.get(step, {})


@pytest.mark.asyncio
async def test_reminders_always_run_and_slow_steps_skipped_when_budget_spent(monkeypatch, stub_steps):
    # Tiny budget so it's exhausted immediately after the (critical) reminders step.
    monkeypatch.setattr(cron, "DAILY_BUDGET_SECONDS", 0.01)

    ran = {"reminders": False}
    async def slow_reminders():
        ran["reminders"] = True
        return {"reminders_sent": 0}
    monkeypatch.setattr(cron, "cron_reminders", slow_reminders)

    result = await cron.cron_daily()

    # Critical step ran despite the spent budget...
    assert ran["reminders"] is True
    assert "skipped" not in result.get("reminders", {})
    # ...while non-critical discovery steps were skipped AND recorded (not silent).
    for step in ("source", "outreach", "followup", "schedule", "post_interview"):
        assert result.get(step, {}).get("skipped"), f"{step} should be explicitly skipped"
