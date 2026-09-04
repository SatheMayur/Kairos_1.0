"""Designation (current_role) provenance: MANUAL protection + normalization."""
from app.models.candidate import Candidate, CandidateSource
from app.utils.roles import (
    normalize_role, roles_match, is_fresher_title, extract_designation_from_resume,
)


def test_normalize_role():
    assert normalize_role("Sr. UI/UX Designer") == "ui ux designer"
    assert normalize_role("UI-UX Designer") == "ui ux designer"
    assert normalize_role("Senior Lead Design Engineer") == "design engineer"
    assert normalize_role(None) == ""
    assert normalize_role("  ") == ""


def test_roles_match_families_and_generic_words():
    assert roles_match("UX Designer", "UI/UX Designer")
    assert roles_match("User Experience Designer", "UI UX Designer")
    assert roles_match("Electrical Design Engineer", "Electrical Engineer")
    assert roles_match("Restaurant Waiter", "Waiter (Full-Time)")
    assert roles_match("Senior steward", "Waiter (Full-Time)")
    assert roles_match("Food Server", "Server (Full-Time)")
    assert roles_match("Waiter/Waitress", "Waiter (Full-Time)")
    assert roles_match("Waiter (Male)", "Waiter (Full-Time)")
    assert roles_match("Guest Service Associate", "Guest Relationship Executive")
    assert roles_match("Guest Relations Executive", "Guest Relationship Executive")
    assert roles_match("Front Office Executive", "Guest Relationship Executive")
    # One shared generic word must NOT match.
    assert not roles_match("Graphic Designer", "UI/UX Designer")
    assert not roles_match("Frontend Developer", "UI/UX Designer")
    assert not roles_match("Server Engineer", "Waiter (Full-Time)")
    assert not roles_match("Telecaller", "Guest Relationship Executive")
    assert not roles_match(None, "UI/UX Designer")
    assert not roles_match("Fresher", "")


def test_is_fresher_title():
    assert is_fresher_title("Fresher")
    assert is_fresher_title("intern")
    assert not is_fresher_title("Design Engineer")
    assert not is_fresher_title(None)


def test_extract_designation_from_resume():
    assert extract_designation_from_resume(
        "Ramesh Patel\nDesignation: Senior Electrical Engineer\nSkills: AutoCAD"
    ) == "Senior Electrical Engineer"
    assert extract_designation_from_resume(
        "Priya Shah\nGraphic Designer\npriya@example.com"
    ) == "Graphic Designer"
    # Nothing trustworthy → None (never derived from skills)
    assert extract_designation_from_resume("Skills: Python, SQL, Excel") is None
    assert extract_designation_from_resume(None) is None


async def test_manual_designation_set_on_create(client):
    r = await client.post("/api/v1/candidates", json={
        "name": "Desig Test", "phone": "+919812340001", "current_role": "HR Executive",
    })
    assert r.status_code == 201
    body = r.json()
    assert body["current_role"] == "HR Executive"
    assert body["designation_source"] == "MANUAL"


async def test_patch_confirms_designation(client, db_session):
    c = Candidate(name="Patch Test", phone="+919812340002", source=CandidateSource.APNA,
                  current_role="Old Role", designation_source="PORTAL")
    db_session.add(c)
    await db_session.flush()
    r = await client.patch(f"/api/v1/candidates/{c.id}", json={"current_role": "Confirmed Role"})
    assert r.status_code == 200
    assert r.json()["designation_source"] == "MANUAL"


async def test_import_never_overwrites_manual_designation(db_session):
    from app.services.sourcing import _upsert_candidate
    from app.adapters.base import RawCandidate
    c = Candidate(name="Protected", email="protected@test.in", phone="+919812340003",
                  source=CandidateSource.MANUAL,
                  current_role="HR Manager", designation_source="MANUAL")
    db_session.add(c)
    await db_session.flush()

    raw = RawCandidate(name="Protected", email="protected@test.in",
                       source=CandidateSource.NAUKRI, current_role="Peon")
    got = await _upsert_candidate(raw, db_session)
    assert got.id == c.id
    assert got.current_role == "HR Manager"          # untouched
    assert got.designation_source == "MANUAL"


async def test_import_fills_blank_designation(db_session):
    from app.services.sourcing import _upsert_candidate
    from app.adapters.base import RawCandidate
    c = Candidate(name="Blank Desig", email="blank@test.in", phone="+919812340004",
                  source=CandidateSource.MANUAL)
    db_session.add(c)
    await db_session.flush()

    raw = RawCandidate(name="Blank Desig", email="blank@test.in",
                       source=CandidateSource.NAUKRI, current_role="CAD Engineer")
    got = await _upsert_candidate(raw, db_session)
    assert got.id == c.id
    assert got.current_role == "CAD Engineer"
    assert got.designation_source == "PORTAL"
