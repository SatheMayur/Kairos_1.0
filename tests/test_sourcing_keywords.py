from app.services.sourcing import jd_to_search_keywords


def test_waiter_keyword_generation_prefers_role_before_generic_skills():
    keywords = jd_to_search_keywords(
        "Waiter (Full-Time)",
        "Job Title : Server (Full-Time)\nWork location : Surat, Ahmedabad, Gujarat",
        ["Excellent customer service", "communication"],
    )

    assert keywords[0] == "Waiter"
    assert "Server" in keywords


def test_guest_relationship_keyword_generation_prefers_role():
    keywords = jd_to_search_keywords(
        "Guest Relationship Executive",
        "Job Title : Guest Relationship Executive. Department : Hospitality.",
        ["Excellent communication", "guest handling"],
    )

    assert keywords[0] == "Guest Relationship Executive"
    assert keywords[1].lower() == "guest handling"


def test_ems_keyword_generation_uses_electrical_terms_not_software_noise():
    keywords = jd_to_search_keywords(
        "EMS engineer",
        (
            "An EMS Engineer (Energy Management System Engineer) designs, builds, "
            "and maintains computer and automation systems used to monitor, "
            "control, and optimize electrical power."
        ),
        ["Python", "Sql"],
    )

    lower = [k.lower() for k in keywords]
    assert lower[:4] == [
        "ems engineer",
        "energy management",
        "electrical engineer",
        "automation engineer",
    ]
    assert "python" not in lower
    assert "sql" not in lower
