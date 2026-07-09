"""Tests for location classification (candidate location vs job location).

Born from the 2026-07-07 incident: a Surat Admin Executive sourcing run saved and
auto-contacted candidates from Hyderabad/Bengaluru/Haryana/Anand because the
Naukri relay's location filter silently failed and nothing downstream checked.
"""
from app.services.location_match import (
    classify_location, is_local_to_job, job_is_remote, LOCATION_SCORE,
)


# ── classify_location ──────────────────────────────────────────────────────────

def test_same_city_is_local():
    assert classify_location("Surat", "Surat") == "local"
    assert classify_location("Surat, Gujarat", "Surat") == "local"


def test_surat_locality_aliases_are_local():
    for area in ("Pal, Surat", "Adajan", "Ichchhapor", "Hazira", "Udhna",
                 "Varachha", "Katargam", "Vesu"):
        assert classify_location(area, "Surat") == "local", area


def test_nearby_cities_are_nearby_not_local():
    for city in ("Navsari", "Bardoli", "Ankleshwar", "Bharuch", "Vapi"):
        assert classify_location(city, "Surat") == "nearby", city


def test_other_cities_are_outstation():
    for city in ("Anand", "Hyderabad", "Bengaluru", "Haryana", "Delhi", "Mumbai"):
        assert classify_location(city, "Surat") == "outstation", city


def test_relocation_signal_beats_outstation():
    assert classify_location("Hyderabad", "Surat",
                             relocate_text="I am willing to relocate to Surat") == "relocate"


def test_missing_candidate_location_is_missing_not_local():
    assert classify_location(None, "Surat") == "missing"
    assert classify_location("   ", "Surat") == "missing"


def test_no_job_location_or_remote_never_compares():
    assert classify_location("Hyderabad", None) == "any"
    assert classify_location("Hyderabad", "Remote") == "any"
    assert classify_location("Hyderabad", "Pan India") == "any"
    assert classify_location("Hyderabad", "Work from home") == "any"


def test_unknown_job_city_falls_back_to_word_match():
    assert classify_location("Pune", "Pune") == "local"
    assert classify_location("Nagpur", "Pune") == "outstation"


# ── scoring weights ────────────────────────────────────────────────────────────

def test_outstation_score_is_strongly_negative():
    assert LOCATION_SCORE["outstation"] < 0
    assert LOCATION_SCORE["local"] > LOCATION_SCORE["nearby"] > 0
    assert LOCATION_SCORE["missing"] == 0.0


# ── legacy helper keeps its permissive semantics (UI hide/flag only) ───────────

def test_is_local_to_job_unchanged():
    assert is_local_to_job("Pal, Surat", "Surat") is True
    assert is_local_to_job("Hyderabad", "Surat") is False
    assert is_local_to_job(None, "Surat") is True       # unknown → don't hide
    assert is_local_to_job("Hyderabad", None) is True   # no job city → don't filter


def test_job_is_remote():
    assert job_is_remote("Remote") is True
    assert job_is_remote("Surat") is False
    assert job_is_remote(None) is False
