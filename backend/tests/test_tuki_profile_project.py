from copy import deepcopy

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import settings
from app.db.session import SessionLocal
from app.main import app
from app.models import ResumeProfile
from app.security.identity import JOSHUA_USER_ID
from app.services.tuki_project import TUKI_PROJECT, contains_tuki_project, merge_tuki_project
from conftest import security_headers


def test_tuki_merge_is_idempotent_and_collapses_name_and_repository_aliases():
    other = {"name": "Unrelated existing project", "technologies": ["Python"]}
    aliases = [
        {"name": "T.U.K.I.", "github_url": "https://github.com/santi-bnt/T.U.K.I."},
        {"name": "TUKI robotic hand", "repository_url": "https://github.com/santi-bnt/t.u.k.i./"},
    ]

    first, changed = merge_tuki_project([other, *aliases])
    second, changed_again = merge_tuki_project(first)

    assert changed is True
    assert changed_again is False
    assert first == second
    assert first[0] == other
    assert len(first) == 2
    assert first[1]["name"] == TUKI_PROJECT["name"]
    assert first[1]["is_resume_eligible"] is True
    assert first[1]["evidence_type"] == "personal_project"
    assert first[1]["repository_url"] == TUKI_PROJECT["repository_url"]


def test_attach_tuki_is_authenticated_primary_only_and_survives_reload():
    with TestClient(app, headers=security_headers()) as client:
        initial_response = client.get("/api/resume-profile")
        assert initial_response.status_code == 200, initial_response.text
        initial = initial_response.json()

        with SessionLocal() as db:
            stored = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == settings.effective_primary_user_id))
            assert stored is not None
            original_projects = deepcopy(stored.projects_json)
            original_skills = deepcopy(stored.skills_json)
            original_experience = deepcopy(stored.experience_json)
            original_coursework = deepcopy(stored.coursework_json)

        try:
            first = client.post("/api/resume-profile/projects/tuki", json={})
            assert first.status_code == 200, first.text
            assert first.json()["added"] is (not contains_tuki_project(initial["projects_json"]))

            reloaded = client.get("/api/resume-profile")
            assert reloaded.status_code == 200
            projects = reloaded.json()["projects_json"]
            assert sum(contains_tuki_project([item]) for item in projects) == 1
            assert any(item["name"] == TUKI_PROJECT["name"] for item in projects)

            second = client.post("/api/resume-profile/projects/tuki", json={})
            assert second.status_code == 200, second.text
            assert second.json()["added"] is False
            assert client.get("/api/resume-profile").json()["projects_json"] == projects

            with SessionLocal() as db:
                stored = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == settings.effective_primary_user_id))
                assert stored is not None
                assert stored.skills_json == original_skills
                assert stored.experience_json == original_experience
                assert stored.coursework_json == original_coursework
        finally:
            with SessionLocal() as db:
                stored = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == settings.effective_primary_user_id))
                if stored is not None:
                    stored.projects_json = original_projects
                    flag_modified(stored, "projects_json")
                    db.commit()


def test_secondary_candidate_cannot_attach_tuki_or_mutate_own_projects():
    with SessionLocal() as db:
        secondary = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == JOSHUA_USER_ID))
        created = secondary is None
        if secondary is None:
            secondary = ResumeProfile(user_id=JOSHUA_USER_ID, full_name="Example Candidate", projects_json=[{"name": "Example project"}])
            db.add(secondary)
            db.commit()
        before = deepcopy(secondary.projects_json)

    try:
        with TestClient(app, headers=security_headers("secondary@example.com", subject=JOSHUA_USER_ID)) as client:
            response = client.post("/api/resume-profile/projects/tuki", json={})
        assert response.status_code == 403
        with SessionLocal() as db:
            secondary = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == JOSHUA_USER_ID))
            assert secondary is not None
            assert secondary.projects_json == before
            assert not contains_tuki_project(secondary.projects_json)
    finally:
        if created:
            with SessionLocal() as db:
                secondary = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == JOSHUA_USER_ID))
                if secondary is not None:
                    db.delete(secondary)
                    db.commit()


def test_public_demo_write_protection_blocks_tuki_attachment(monkeypatch):
    monkeypatch.setattr(settings, "public_demo_mode", True)
    with TestClient(app, headers=security_headers()) as client:
        response = client.post("/api/resume-profile/projects/tuki", json={})
    assert response.status_code == 403
    assert response.json()["detail"] == "Read-only public demo."
