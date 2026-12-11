from copy import deepcopy

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import settings
from app.db.session import SessionLocal
from app.main import app
from app.models import ResumeProfile
from app.security.identity import JOSHUA_USER_ID
from app.services.cuty_project import CUTY_PROJECT, contains_cuty_project, merge_cuty_project
from conftest import security_headers


def test_cuty_merge_is_idempotent_collapses_aliases_and_preserves_other_projects():
    other = {"name": "Existing project", "technologies": ["Python"]}
    records = [
        {"name": "C.U.T.Y. Desktop Companion Robot", "repository_url": "https://github.com/santi-bnt/C.U.T.Y"},
        {"title": "Companion Unit That Yaps", "github_url": "https://github.com/santi-bnt/C.U.T.Y.git"},
    ]

    merged, changed = merge_cuty_project([other, *records])
    again, changed_again = merge_cuty_project(merged)

    assert changed is True
    assert changed_again is False
    assert merged == again
    assert merged[0] == other
    assert len(merged) == 2
    assert contains_cuty_project(merged)
    assert merged[1]["name"] == CUTY_PROJECT["name"]
    assert merged[1]["is_resume_eligible"] is True
    assert merged[1]["evidence_type"] == "team_project"
    assert "ownership_scope" in merged[1]


def test_cuty_profile_action_is_primary_only_persistent_and_changes_projects_only():
    with TestClient(app, headers=security_headers()) as client:
        initial_response = client.get("/api/resume-profile")
        assert initial_response.status_code == 200, initial_response.text
        with SessionLocal() as db:
            stored = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == settings.effective_primary_user_id))
            assert stored is not None
            original = {
                "projects": deepcopy(stored.projects_json),
                "skills": deepcopy(stored.skills_json),
                "experience": deepcopy(stored.experience_json),
                "coursework": deepcopy(stored.coursework_json),
            }

        try:
            first = client.post("/api/resume-profile/projects/cuty", json={})
            assert first.status_code == 200, first.text
            assert first.json()["cuty_count"] == 1
            reloaded = client.get("/api/resume-profile")
            assert reloaded.status_code == 200
            projects = reloaded.json()["projects_json"]
            assert sum(contains_cuty_project([item]) for item in projects) == 1

            second = client.post("/api/resume-profile/projects/cuty", json={})
            assert second.status_code == 200, second.text
            assert second.json()["updated"] is False
            assert client.get("/api/resume-profile").json()["projects_json"] == projects

            with SessionLocal() as db:
                stored = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == settings.effective_primary_user_id))
                assert stored is not None
                assert stored.skills_json == original["skills"]
                assert stored.experience_json == original["experience"]
                assert stored.coursework_json == original["coursework"]
        finally:
            with SessionLocal() as db:
                stored = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == settings.effective_primary_user_id))
                if stored is not None:
                    stored.projects_json = original["projects"]
                    flag_modified(stored, "projects_json")
                    db.commit()


def test_cuty_profile_action_cannot_write_to_secondary_candidate():
    with SessionLocal() as db:
        profile = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == JOSHUA_USER_ID))
        created = profile is None
        if created:
            profile = ResumeProfile(user_id=JOSHUA_USER_ID, full_name="Example Candidate", projects_json=[{"name": "Demo project"}])
            db.add(profile)
            db.commit()
        before = deepcopy(profile.projects_json)

    try:
        with TestClient(app, headers=security_headers("secondary@example.com", subject=JOSHUA_USER_ID)) as client:
            response = client.post("/api/resume-profile/projects/cuty", json={})
        assert response.status_code == 403
        with SessionLocal() as db:
            profile = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == JOSHUA_USER_ID))
            assert profile is not None
            assert profile.projects_json == before
            assert not contains_cuty_project(profile.projects_json)
    finally:
        if created:
            with SessionLocal() as db:
                profile = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == JOSHUA_USER_ID))
                if profile is not None:
                    db.delete(profile)
                    db.commit()


def test_public_demo_write_protection_blocks_cuty_attachment(monkeypatch):
    monkeypatch.setattr(settings, "public_demo_mode", True)
    with TestClient(app, headers=security_headers()) as client:
        response = client.post("/api/resume-profile/projects/cuty", json={})
    assert response.status_code == 403
    assert response.json()["detail"] == "Read-only public demo."
