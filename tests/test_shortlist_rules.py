"""Deterministic two-stage shortlisting rules."""
from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job, JobStatus
from app.services.shortlist_rules import evaluate_candidate_for_job, job_config_problems


def _job(**over):
    base = dict(title="Electrical Engineer", location="Surat",
                salary_min=15000.0, salary_max=30000.0,
                experience_min=1.0, experience_max=3.0,
                skills=["Electrical design", "AutoCAD Electrical", "Testing"],
                status=JobStatus.ACTIVE, fresher_allowed=None)
    base.update(over)
    return Job(**base)


def _cand(**over):
    base = dict(name="Rule Test", source=CandidateSource.NAUKRI,
                location="Surat", expected_salary=25000.0, experience_years=2.0,
                current_role="Electrical Engineer",
                skills=["Electrical design", "Troubleshooting"])
    base.update(over)
    return Candidate(**base)


def test_full_pass_shortlists():
    r = evaluate_candidate_for_job(_cand(), _job())
    assert r.outcome == "SHORTLIST"
    assert all(r.checks[k]["status"] == "PASS"
               for k in ("location", "salary", "experience", "designation", "skills"))
    assert any("Skills matched" in x for x in r.reasons)


def test_location_mismatch_is_not_eligible():
    r = evaluate_candidate_for_job(_cand(location="Ahmedabad"), _job())
    assert r.outcome == "NOT_ELIGIBLE"
    assert r.checks["location"]["status"] == "FAIL"
    assert "Ahmedabad" in r.checks["location"]["reason"]


def test_nearby_and_relocate_pass_location():
    assert evaluate_candidate_for_job(_cand(location="Navsari"), _job()).checks["location"]["status"] == "PASS"
    r = evaluate_candidate_for_job(
        _cand(location="Mumbai", raw_profile="Willing to relocate to Surat"), _job())
    assert r.checks["location"]["status"] == "PASS"


def test_missing_location_needs_review_not_pass():
    r = evaluate_candidate_for_job(_cand(location=None), _job())
    assert r.outcome == "NEEDS_REVIEW"
    assert r.checks["location"]["status"] == "REVIEW"
    assert "not confirmed" in r.checks["location"]["reason"].lower()


def test_salary_above_max_is_not_eligible():
    r = evaluate_candidate_for_job(_cand(expected_salary=40000), _job())
    assert r.outcome == "NOT_ELIGIBLE"
    assert r.checks["salary"]["status"] == "FAIL"


def test_salary_below_min_stays_eligible():
    r = evaluate_candidate_for_job(_cand(expected_salary=12000), _job())
    assert r.checks["salary"]["status"] == "PASS"


def test_missing_or_junk_salary_needs_review():
    assert evaluate_candidate_for_job(_cand(expected_salary=None), _job()).outcome == "NEEDS_REVIEW"
    # Legacy junk (annual/garbage figures) must never be guessed into a pass/fail.
    r = evaluate_candidate_for_job(_cand(expected_salary=2_666_666_666.0), _job())
    assert r.outcome == "NEEDS_REVIEW"
    assert "not confirmed" in r.checks["salary"]["reason"].lower()


def test_mandatory_gates_are_and_not_or():
    # Salary fine, location fails → still NOT_ELIGIBLE.
    r = evaluate_candidate_for_job(_cand(location="Hyderabad"), _job())
    assert r.outcome == "NOT_ELIGIBLE"
    # Location fine, salary fails → still NOT_ELIGIBLE.
    r = evaluate_candidate_for_job(_cand(expected_salary=99000), _job())
    assert r.outcome == "NOT_ELIGIBLE"


def test_experience_below_min_fails_above_max_allowed():
    assert evaluate_candidate_for_job(_cand(experience_years=0.5), _job()).outcome == "NOT_ELIGIBLE"
    r = evaluate_candidate_for_job(_cand(experience_years=8.0), _job())
    assert r.checks["experience"]["status"] == "PASS"
    assert "allowed" in r.checks["experience"]["reason"]


def test_missing_experience_is_review_not_fresher():
    r = evaluate_candidate_for_job(
        _cand(experience_years=None), _job(fresher_allowed=True))
    # Missing experience is NOT a confirmed fresher — needs review.
    assert r.checks["experience"]["status"] == "REVIEW"
    assert r.outcome == "NEEDS_REVIEW"


def test_fresher_relaxation_only_when_job_allows():
    fresher = _cand(experience_years=0.0, current_role="Fresher",
                    skills=["Electrical design"])
    # Job doesn't allow freshers → below-minimum experience fails.
    assert evaluate_candidate_for_job(fresher, _job(fresher_allowed=None)).outcome == "NOT_ELIGIBLE"
    assert evaluate_candidate_for_job(fresher, _job(fresher_allowed=False)).outcome == "NOT_ELIGIBLE"
    # Job allows freshers → experience + designation relaxed; location/salary/skill still apply.
    r = evaluate_candidate_for_job(fresher, _job(fresher_allowed=True))
    assert r.outcome == "SHORTLIST"
    assert r.checks["fresher"]["confirmed_fresher"] is True
    # Location stays mandatory even for freshers.
    r2 = evaluate_candidate_for_job(
        _cand(experience_years=0.0, current_role="Fresher", location="Delhi",
              skills=["Electrical design"]),
        _job(fresher_allowed=True))
    assert r2.outcome == "NOT_ELIGIBLE"


def test_designation_mismatch_and_unclear():
    r = evaluate_candidate_for_job(_cand(current_role="Graphic Designer"), _job())
    assert r.outcome == "NOT_ELIGIBLE"
    assert r.checks["designation"]["status"] == "FAIL"
    r2 = evaluate_candidate_for_job(_cand(current_role=None), _job())
    assert r2.checks["designation"]["status"] == "REVIEW"
    assert r2.outcome == "NEEDS_REVIEW"


def test_skill_gate_ignores_generic_words():
    r = evaluate_candidate_for_job(
        _cand(skills=["Communication", "Team", "Management"]), _job())
    assert r.checks["skills"]["status"] == "FAIL"
    assert r.outcome == "NOT_ELIGIBLE"
    # One genuine relevant skill is enough; matched skills are reported.
    r2 = evaluate_candidate_for_job(_cand(skills=["AutoCAD Electrical"]), _job())
    assert r2.checks["skills"]["status"] == "PASS"
    assert r2.checks["skills"]["matched_skills"] == ["AutoCAD Electrical"]


def test_skill_gate_does_not_match_inside_words():
    r = evaluate_candidate_for_job(
        _cand(skills=["Excel"]),
        _job(title="Server", skills=["Excellent customer service"], fresher_allowed=True),
    )
    assert r.checks["skills"]["status"] == "FAIL"


def test_waiter_family_matches_hospitality_roles_not_server_engineer():
    job = _job(
        title="Waiter (Full-Time)",
        skills=["customer service"],
        experience_min=0.0,
        experience_max=2.0,
        salary_max=20000.0,
        fresher_allowed=True,
    )
    r = evaluate_candidate_for_job(
        _cand(
            current_role="Restaurant Waiter",
            skills=["Customer service"],
            expected_salary=17000.0,
            experience_years=0.5,
        ),
        job,
    )
    assert r.outcome == "SHORTLIST"

    bad = evaluate_candidate_for_job(
        _cand(
            current_role="Server Engineer",
            skills=["Customer service"],
            expected_salary=17000.0,
            experience_years=0.5,
        ),
        job,
    )
    assert bad.outcome == "NOT_ELIGIBLE"
    assert bad.checks["designation"]["status"] == "FAIL"


def test_guest_relationship_family_matches_hospitality_guest_roles():
    job = _job(
        title="Guest Relationship Executive",
        skills=["guest handling", "customer service"],
        experience_min=0.0,
        experience_max=2.0,
        salary_max=21000.0,
        fresher_allowed=True,
    )
    r = evaluate_candidate_for_job(
        _cand(
            current_role="Guest Service Associate",
            skills=["Guest handling", "Customer service"],
            expected_salary=19000.0,
            experience_years=1.5,
        ),
        job,
    )
    assert r.outcome == "SHORTLIST"

    bad = evaluate_candidate_for_job(
        _cand(
            current_role="Telecaller",
            skills=["Guest handling", "Customer service"],
            expected_salary=15000.0,
            experience_years=0.6,
        ),
        job,
    )
    assert bad.outcome == "NOT_ELIGIBLE"
    assert bad.checks["designation"]["status"] == "FAIL"


def test_job_config_incomplete_blocks_auto_shortlist():
    r = evaluate_candidate_for_job(_cand(), _job(salary_max=None))
    assert r.outcome == "JOB_CONFIG_INCOMPLETE"
    assert job_config_problems(_job(salary_max=None, location=None)) == [
        "Job has no work location configured",
        "Job has no maximum salary configured",
    ]


def test_every_outcome_has_reasons():
    for cand in (_cand(), _cand(location="Pune"), _cand(expected_salary=None)):
        r = evaluate_candidate_for_job(cand, _job())
        assert r.reasons and all(isinstance(x, str) and x for x in r.reasons)
        assert r.rule_version == "1.0"


async def test_gates_override_blended_score_demote_only(db_session):
    """An outstation candidate with perfect skills can no longer be auto-shortlisted."""
    from app.services.sourcing import _score_and_shortlist
    cand = Candidate(name="Gate Override", email="gate@test.in", phone="+919812346001",
                     source=CandidateSource.NAUKRI, location="Bengaluru",
                     expected_salary=25000.0, experience_years=2.0,
                     current_role="Electrical Engineer",
                     skills=["Electrical design", "AutoCAD Electrical", "Testing"])
    job = _job()
    db_session.add_all([cand, job])
    await db_session.flush()

    entry = await _score_and_shortlist(cand, job, db_session)
    await db_session.flush()
    from app.models.shortlist import ShortlistStatus
    assert entry.status == ShortlistStatus.REJECTED
    assert entry.score_breakdown["rules"]["outcome"] == "NOT_ELIGIBLE"
    assert any("Location mismatch" in x for x in entry.score_breakdown["rules"]["reasons"])


def test_fresher_detection_in_jd_analyzer():
    from app.services.jd_analyzer import analyze_jd
    assert analyze_jd("Electrical Engineer needed. Freshers are welcome. Location: Surat").fresher_allowed is True
    assert analyze_jd("Electrical Engineer. Minimum 3 years experience. Location: Surat").fresher_allowed is None


async def test_jd_update_fills_only_blank_job_fields(client, db_session):
    """Pasting a JD onto an existing job extracts salary/experience into BLANK
    fields only — HR-entered values are never overwritten."""
    from app.models.job import Job, JobStatus
    job = Job(title="Sales Manager", location="Surat", status=JobStatus.ACTIVE,
              salary_min=None, salary_max=None, experience_min=2.0)
    db_session.add(job)
    await db_session.flush()

    jd = ("Sales Manager - Lithium Battery. Location: Surat. "
          "Salary: 4.8 LPA to 6 LPA. Experience: 3-5 years. Freshers are welcome.")
    r = await client.patch(f"/api/v1/jobs/{job.id}", json={"raw_jd": jd})
    assert r.status_code == 200
    body = r.json()
    # Blanks filled from JD (LPA converted to monthly)
    assert body["salary_min"] == 40000.0
    assert body["salary_max"] == 50000.0
    assert body["fresher_allowed"] is True
    # HR-set value untouched (JD says 3, HR said 2)
    assert body["experience_min"] == 2.0
