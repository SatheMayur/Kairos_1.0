import pytest
import os
import shutil
from sqlalchemy import select
from app.models.candidate import Candidate
from app.models.resume_doc import ResumeDoc
from app.services.resume_bank import ingest_resume

@pytest.mark.asyncio
async def test_ingest_resume_saves_file_to_disk(db_session):
    # Ensure static resumes directory is clean/setup
    static_resumes_dir = os.path.join("app", "static", "resumes")
    if os.path.exists(static_resumes_dir):
        # We don't want to wipe existing files if they are real, but we can verify it's a directory
        assert os.path.isdir(static_resumes_dir)
    
    file_content = b"This is a test CV for Kavya Vyas. Kavya is a Python software developer with 3 years of experience in Surat."
    filename = "kavya_resume.txt"
    
    result = await ingest_resume(
        file_bytes=file_content,
        filename=filename,
        source="UPLOAD",
        from_contact=None,
        db=db_session,
    )
    
    assert result["ok"] is True
    assert "resume_id" in result
    assert "candidate_id" in result
    
    # Retrieve from DB
    doc = (await db_session.execute(
        select(ResumeDoc).where(ResumeDoc.id == result["resume_id"])
    )).scalar_one()
    
    cand = (await db_session.execute(
        select(Candidate).where(Candidate.id == result["candidate_id"])
    )).scalar_one()
    
    # Check that file path is set in the models
    assert doc.file_path is not None
    assert doc.file_path.startswith("/static/resumes/")
    assert cand.resume_url == doc.file_path
    
    # Check that file exists on disk
    relative_path = doc.file_path.lstrip("/")  # e.g., "static/resumes/hash.txt"
    # The actual path on disk is under "app/"
    disk_path = os.path.join("app", relative_path)
    
    assert os.path.exists(disk_path)
    
    # Clean up test file
    try:
        os.remove(disk_path)
    except Exception:
        pass
