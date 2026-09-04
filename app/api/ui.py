"""UI router — serves Jinja2 admin pages at /ui/*"""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pathlib import Path
from app.config import get_settings

templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))
settings = get_settings()

router = APIRouter(prefix="/ui", tags=["ui"])

_PAGES = {
    "": ("dashboard.html", "dashboard"),
    "jobs": ("jobs.html", "jobs"),
    "candidates": ("candidates.html", "candidates"),
    "shortlist": ("shortlist.html", "shortlist"),
    "outreach": ("outreach.html", "outreach"),
    "interviews": ("interviews.html", "interviews"),
    "import": ("import.html", "import"),
    "system": ("system.html", "system"),
    "whatsapp": ("whatsapp.html", "whatsapp"),
}


def _render(request: Request, template: str, active: str) -> HTMLResponse:
    user = getattr(request.state, "user", None)
    return templates.TemplateResponse(request, template, {
        "active": active,
        "user_display_name": user.username if user else None,
        "user_role": user.role if user else None,
        "api_base_url": settings.frontend_api_base_url.strip(),
    })


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    return _render(request, "dashboard.html", "dashboard")

@router.get("/start", response_class=HTMLResponse)
async def start_here(request: Request):
    return _render(request, "start.html", "start")

@router.get("/morning", response_class=HTMLResponse)
async def morning(request: Request):
    return _render(request, "morning.html", "morning")

@router.get("/jobs", response_class=HTMLResponse)
async def jobs(request: Request):
    return _render(request, "jobs.html", "jobs")

@router.get("/discover", response_class=HTMLResponse)
async def discover(request: Request):
    return _render(request, "discover.html", "discover")

@router.get("/candidates", response_class=HTMLResponse)
async def candidates(request: Request):
    return _render(request, "candidates.html", "candidates")

@router.get("/shortlist", response_class=HTMLResponse)
async def shortlist(request: Request):
    return _render(request, "shortlist.html", "shortlist")

@router.get("/outreach", response_class=HTMLResponse)
async def outreach(request: Request):
    return _render(request, "outreach.html", "outreach")

@router.get("/interviews", response_class=HTMLResponse)
async def interviews(request: Request):
    return _render(request, "interviews.html", "interviews")

@router.get("/import", response_class=HTMLResponse)
async def import_candidates(request: Request):
    return _render(request, "import.html", "import")

@router.get("/system", response_class=HTMLResponse)
async def system(request: Request):
    return _render(request, "system.html", "system")

@router.get("/whatsapp", response_class=HTMLResponse)
async def whatsapp(request: Request):
    return _render(request, "whatsapp.html", "whatsapp")

@router.get("/resumes", response_class=HTMLResponse)
async def resumes_bank(request: Request):
    return _render(request, "resumes.html", "resumes")

@router.get("/jd-bank", response_class=HTMLResponse)
async def jd_bank(request: Request):
    return _render(request, "jd_bank.html", "jd-bank")

@router.get("/candidate/{candidate_id}", response_class=HTMLResponse)
async def candidate_profile(candidate_id: int, request: Request):
    user = getattr(request.state, "user", None)
    return templates.TemplateResponse(
        request, "candidate_profile.html",
        {
            "active": "candidates",
            "candidate_id": candidate_id,
            "user_display_name": user.username if user else None,
            "user_role": user.role if user else None,
            "api_base_url": settings.frontend_api_base_url.strip(),
        }
    )

@router.get("/pipeline", response_class=HTMLResponse)
async def pipeline(request: Request):
    return _render(request, "pipeline.html", "pipeline")

@router.get("/triage", response_class=HTMLResponse)
@router.get("/needs-fixing", response_class=HTMLResponse)
@router.get("/compare", response_class=HTMLResponse)
async def removed_review_pages(request: Request):
    return HTMLResponse("Page not found", status_code=404)

@router.get("/analytics", response_class=HTMLResponse)
async def analytics(request: Request):
    return _render(request, "analytics.html", "analytics")

@router.get("/duplicates", response_class=HTMLResponse)
async def duplicates(request: Request):
    return _render(request, "duplicates.html", "duplicates")

@router.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    return _render(request, "users.html", "users")

@router.get("/apna", response_class=HTMLResponse)
async def apna_search(request: Request):
    return _render(request, "apna_search.html", "apna")

@router.get("/apna-jobs", response_class=HTMLResponse)
async def apna_jobs(request: Request):
    return _render(request, "apna_jobs.html", "apna-jobs")

@router.get("/apna-jobs/{job_id}", response_class=HTMLResponse)
async def apna_job_detail(job_id: str, request: Request):
    user = getattr(request.state, "user", None)
    return templates.TemplateResponse(request, "apna_job_detail.html", {
        "active": "apna-jobs",
        "apna_job_id": job_id,
        "user_display_name": user.username if user else None,
        "user_role": user.role if user else None,
        "api_base_url": settings.frontend_api_base_url.strip(),
    })

@router.get("/naukri", response_class=HTMLResponse)
async def naukri_search(request: Request):
    return _render(request, "naukri_search.html", "naukri")
