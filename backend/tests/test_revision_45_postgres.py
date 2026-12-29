"""Revision 44→45 data-preservation and worker checks on disposable PostgreSQL."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models  # noqa: F401
from app.db.session import Base
from scripts.audit_public_catalog_migration import expected_revision_40_metadata
from app.models import (
    Application, AuthorizedAccount, Job, JobAnalysis, OpportunityTracking,
    PublicOpportunity, PublicOpportunityEvaluation, PublicOpportunityEvaluationJob,
    PublicOpportunityTracking, ResumeProfile, UserProfile,
)
from app.services.public_opportunity_evaluations import enqueue_owner_evaluations, process_evaluation_batch


ROOT = Path(__file__).parents[1]
DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="uses only the isolated PostgreSQL service from GitHub Actions")


@pytest.fixture
def revision_44_postgres():
    parsed = make_url(DATABASE_URL)
    if parsed.host not in {"localhost", "127.0.0.1"}:
        pytest.fail("Revision 45 integration tests require disposable localhost PostgreSQL.")
    admin = create_engine(DATABASE_URL, pool_pre_ping=True)
    schema = f"revision_45_{uuid.uuid4().hex}"
    with admin.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    options = " ".join(filter(None, [str(parsed.query.get("options", "")).strip(), f"-csearch_path={schema}"]))
    url = parsed.update_query_dict({"options": options})
    engine = create_engine(url, pool_pre_ping=True)
    try:
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "alembic"))
        # The historical chain starts from the application's preexisting core
        # schema; it does not create jobs. Build that baseline, then replay 41–44.
        revision_40 = expected_revision_40_metadata()
        jobs = revision_40.tables["jobs"]
        owner_unique = next(
            (constraint for constraint in jobs.constraints if constraint.name == "uq_jobs_id_owner_user"),
            None,
        )
        if owner_unique is not None:
            jobs.constraints.remove(owner_unique)
        revision_40.create_all(engine)
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            connection.exec_driver_sql(
                "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
            connection.exec_driver_sql(
                "INSERT INTO alembic_version (version_num) VALUES ('20261112_40')"
            )
            command.upgrade(config, "20261227_44")
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            if revision != "20261227_44" or not inspect(connection).has_table("public_opportunities"):
                raise AssertionError("Revision 44 catalog migration did not complete inside its transaction.")
        _assert_revision_committed(engine, "20261227_44")
        yield engine, config
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


def _synthetic_profile(owner: str, name: str) -> tuple[UserProfile, ResumeProfile]:
    return (
        UserProfile(owner_user_id=owner, full_name=name, degree="Synthetic Engineering", university="Fixture University",
                    graduation_year=2028, gpa=3.5, nationality="Synthetic", skills=["Python"]),
        ResumeProfile(user_id=owner, full_name=name, skills_json=["Python"], projects_json=[{"name": "Synthetic project"}]),
    )


def _snapshot(engine, table_names: tuple[str, ...]) -> dict[str, tuple[tuple, ...]]:
    with engine.connect() as connection:
        inspector = inspect(connection)
        result = {}
        for name in table_names:
            table = Table(name, MetaData(), autoload_with=connection)
            result[name] = tuple(tuple(row) for row in connection.execute(select(table)).all())
        return result


def _snapshot_columns(engine, table_name: str, column_names: tuple[str, ...]) -> tuple[tuple, ...]:
    with engine.connect() as connection:
        table = Table(table_name, MetaData(), autoload_with=connection)
        return tuple(tuple(row) for row in connection.execute(select(*(table.c[name] for name in column_names))).all())


def _assert_revision_committed(engine, expected_revision: str) -> None:
    with engine.connect() as connection:
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if revision != expected_revision:
            raise AssertionError(f"Expected Alembic revision {expected_revision}, found {revision}.")
        if not inspect(connection).has_table("public_opportunities"):
            raise AssertionError("Committed public_opportunities table is missing.")


def _apply_revision(engine, config, operation, target: str, expected_revision: str) -> None:
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        operation(config, target)
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if revision != expected_revision or not inspect(connection).has_table("public_opportunities"):
            raise AssertionError(f"Migration did not reach schema revision {expected_revision}.")
    _assert_revision_committed(engine, expected_revision)


def test_revision_44_to_45_postgres_preserves_history_and_worker_converges(revision_44_postgres, monkeypatch):
    engine, config = revision_44_postgres
    owner_a, owner_b = "revision45-owner-a", "revision45-owner-b"
    public_url = "https://synthetic.example.test/shared-role"
    with Session(engine) as db:
        account_a = AuthorizedAccount(user_id=owner_a, email="owner-a@example.test", provider="fixture", is_active=True)
        account_b = AuthorizedAccount(user_id=owner_b, email="owner-b@example.test", provider="fixture", is_active=True)
        profile_a, resume_a = _synthetic_profile(owner_a, "Synthetic Owner A")
        profile_b, resume_b = _synthetic_profile(owner_b, "Synthetic Owner B")
        private_a = Job(owner_user_id=owner_a, source_name="synthetic", source_url="https://synthetic.example.test/private-a",
                        company="Synthetic A", title="Private synthetic role", apply_url="https://synthetic.example.test/private-a",
                        raw_data_hash="revision45-private-a", description="Python synthetic role", status="saved")
        private_duplicate = Job(owner_user_id=owner_a, source_name="synthetic", source_url=public_url,
                                company="Synthetic Shared", title="Duplicate private materialization", apply_url=public_url,
                                raw_data_hash="revision45-duplicate", description="Python shared role", status="saved")
        private_b = Job(owner_user_id=owner_b, source_name="synthetic", source_url="https://synthetic.example.test/private-b",
                        company="Synthetic B", title="Private synthetic role B", apply_url="https://synthetic.example.test/private-b",
                        raw_data_hash="revision45-private-b", description="Python synthetic role", status="saved")
        public = PublicOpportunity(source_key="revision45-fixture", external_key="shared", company="Synthetic Shared",
                                   title="Shared public role", description="Python shared role", location="Mexico", country="Mexico",
                                   category="job", official_url=public_url, status="unknown", evidence_source="",
                                   evidence_url=public_url, payload_hash="a" * 64)
        db.add_all([account_a, account_b, profile_a, profile_b, resume_a, resume_b, private_a, private_duplicate, private_b, public])
        db.flush()
        application = Application(owner_user_id=owner_a, job_id=private_a.id, company=private_a.company,
                                  notes="synthetic historical application note", status="Saved")
        favorite = OpportunityTracking(owner_user_id=owner_a, job_id=private_a.id,
                                       details={"favorite": True, "notes": "synthetic private favorite note"})
        public_tracking = PublicOpportunityTracking(owner_user_id=owner_b, public_opportunity_id=public.id,
                                                    details={"favorite": True, "notes": "synthetic public note"})
        analysis = JobAnalysis(job_id=private_a.id, technical_score=70, academic_score=71, eligibility_score=72,
                               level_score=73, logistics_score=74, freshness_score=75, overall_score=73,
                               recommendation="Review", eligibility_status="ELIGIBLE", recommended_resume_type="General")
        db.add_all([application, favorite, public_tracking, analysis])
        db.commit()
        evaluation_table = Base.metadata.tables["public_opportunity_evaluations"]
        queue_table = Base.metadata.tables["public_opportunity_evaluation_jobs"]
        # Revision 45 ORM metadata includes job_id; insert only columns that exist at revision 44.
        old_eval_columns = {column["name"] for column in inspect(engine).get_columns("public_opportunity_evaluations")}
        old_queue_columns = {column["name"] for column in inspect(engine).get_columns("public_opportunity_evaluation_jobs")}
        eval_values = {"owner_user_id": owner_a, "public_opportunity_id": public.id, "profile_version": "historical-profile",
                       "opportunity_version": public.payload_hash, "algorithm_version": "historical-algorithm", "score": 61,
                       "eligibility_status": "UNKNOWN", "recommendation": "Review", "result": {"synthetic": True}}
        queue_values = {"owner_user_id": owner_a, "public_opportunity_id": public.id, "profile_version": "historical-profile",
                        "opportunity_version": public.payload_hash, "algorithm_version": "historical-algorithm", "status": "queued", "attempts": 0}
        db.execute(evaluation_table.insert().values(**{key: value for key, value in eval_values.items() if key in old_eval_columns}))
        db.execute(queue_table.insert().values(**{key: value for key, value in queue_values.items() if key in old_queue_columns}))
        db.commit()
        history_names = ("authorized_accounts", "user_profiles", "resume_profiles", "jobs", "applications",
                         "opportunity_tracking", "public_opportunities", "public_opportunity_tracking", "job_analyses",
                         )
        before = _snapshot(engine, history_names)
        public_evaluation_columns = tuple(
            column["name"] for column in inspect(engine).get_columns("public_opportunity_evaluations")
        )
        public_evaluations_before_upgrade = _snapshot_columns(
            engine, "public_opportunity_evaluations", public_evaluation_columns
        )
        private_a_id, duplicate_id, private_b_id, public_id = private_a.id, private_duplicate.id, private_b.id, public.id

    _apply_revision(engine, config, command.upgrade, "20261228_45", "20261228_45")
    assert _snapshot(engine, history_names) == before
    assert _snapshot_columns(engine, "public_opportunity_evaluations", public_evaluation_columns) == public_evaluations_before_upgrade
    inspector = inspect(engine)
    for table_name in ("public_opportunity_evaluations", "public_opportunity_evaluation_jobs"):
        foreign_keys = inspector.get_foreign_keys(table_name)
        assert any(tuple(item["constrained_columns"]) == ("job_id", "owner_user_id")
                   and tuple(item["referred_columns"]) == ("id", "owner_user_id") for item in foreign_keys)
        assert any(tuple(item["constrained_columns"]) == ("public_opportunity_id",) for item in foreign_keys)
        unique_names = {item["name"] for item in inspector.get_unique_constraints(table_name)}
        assert any("private" in name and "owner_job" in name for name in unique_names)
        check_names = {item["name"] for item in inspector.get_check_constraints(table_name)}
        assert any("one_target" in name for name in check_names)
    assert "uq_jobs_id_owner_user" in {item["name"] for item in inspector.get_unique_constraints("jobs")}
    assert "ix_private_evaluation_owner_score" in {item["name"] for item in inspector.get_indexes("public_opportunity_evaluations")}

    # A private cache cannot claim another user's job even if its numeric id is known.
    with Session(engine) as db:
        db.add(PublicOpportunityEvaluation(owner_user_id=owner_a, job_id=private_b_id, public_opportunity_id=None,
                                           profile_version="x", opportunity_version="x", algorithm_version="x",
                                           score=40, eligibility_status="UNKNOWN", recommendation="Review", result={}))
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

    from app.services import shared_opportunities
    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", lambda *_: {
        "score": 80, "eligibility_status": "ELIGIBLE", "recommendation": "Review", "reasons": [],
        "matched_skills": ["Python"], "missing_required_skills": [],
    })
    monkeypatch.setattr(shared_opportunities, "_private_job_evaluation", lambda *_: {
        "score": 70, "eligibility_status": "ELIGIBLE", "recommendation": "Review", "reasons": [],
        "matched_skills": ["Python"], "missing_required_skills": [],
    })
    with Session(engine) as db:
        for owner in (owner_a, owner_b):
            enqueue_owner_evaluations(db, owner, limit=20)
        db.commit()
        queued_private = set(db.scalars(select(PublicOpportunityEvaluationJob.job_id).where(
            PublicOpportunityEvaluationJob.job_id.is_not(None))))
        assert queued_private == {private_a_id, private_b_id}
        assert duplicate_id not in queued_private
        public_lease = db.scalar(select(PublicOpportunityEvaluationJob).where(
            PublicOpportunityEvaluationJob.owner_user_id == owner_a,
            PublicOpportunityEvaluationJob.public_opportunity_id == public_id,
        ))
        public_lease.status = "processing"
        public_lease.lease_until = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
        processed = process_evaluation_batch(db, batch_size=20, now=datetime.now(timezone.utc))
        assert processed["completed"] >= 4 and processed["failed"] == 0
        private_scores = db.scalars(select(PublicOpportunityEvaluation).where(
            PublicOpportunityEvaluation.job_id.is_not(None))).all()
        assert {(item.owner_user_id, item.job_id, item.score) for item in private_scores} >= {
            (owner_a, private_a_id, 70), (owner_b, private_b_id, 70),
        }
        before_idempotent = process_evaluation_batch(db, batch_size=20)
        assert before_idempotent["claimed"] == 0
        profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner_a))
        resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner_a))
        profile.skills = ["Python", "Robotics"]
        db.commit()
        assert enqueue_owner_evaluations(db, owner_a, limit=20)["queued"] >= 2
        db.commit()
        assert process_evaluation_batch(db, batch_size=20)["completed"] >= 2
        resume.projects_json = [{"name": "Synthetic resume change"}]
        db.commit()
        assert enqueue_owner_evaluations(db, owner_a, limit=20)["queued"] >= 2
        db.commit()
        assert process_evaluation_batch(db, batch_size=20)["completed"] >= 2
        private = db.get(Job, private_a_id)
        private.description = "Changed synthetic private opportunity content"
        db.commit()
        assert enqueue_owner_evaluations(db, owner_a, limit=20)["queued"] >= 1
        db.commit()
        retry_state = {"failed_once": False}

        def fail_once(*_args):
            if not retry_state["failed_once"]:
                retry_state["failed_once"] = True
                raise RuntimeError("synthetic retry fixture")
            return {"score": 70, "eligibility_status": "ELIGIBLE", "recommendation": "Review", "reasons": [],
                    "matched_skills": ["Python"], "missing_required_skills": []}

        monkeypatch.setattr(shared_opportunities, "_private_job_evaluation", fail_once)
        first_attempt = process_evaluation_batch(db, batch_size=20)
        assert first_attempt["failed"] == 1
        retry_job = db.scalar(select(PublicOpportunityEvaluationJob).where(
            PublicOpportunityEvaluationJob.owner_user_id == owner_a,
            PublicOpportunityEvaluationJob.job_id == private_a_id,
        ))
        assert retry_job and retry_job.status == "failed" and retry_job.attempts == 1
        retry_job.available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        second_attempt = process_evaluation_batch(db, batch_size=20)
        assert second_attempt["completed"] == 1 and second_attempt["failed"] == 0
        legacy_analysis = db.scalar(select(JobAnalysis).where(JobAnalysis.job_id == private_a_id))
        assert legacy_analysis and legacy_analysis.overall_score == 73

    downgrade_history_names = tuple(name for name in history_names if name != "public_opportunity_evaluations")
    before_downgrade_history = _snapshot(engine, downgrade_history_names)
    with engine.connect() as connection:
        public_evaluations_before_downgrade = tuple(connection.execute(text(
            "SELECT owner_user_id, public_opportunity_id, score, recommendation "
            "FROM public_opportunity_evaluations WHERE public_opportunity_id IS NOT NULL "
            "ORDER BY owner_user_id"
        )).all())
    _apply_revision(engine, config, command.downgrade, "20261227_44", "20261227_44")
    assert _snapshot(engine, downgrade_history_names) == before_downgrade_history
    with engine.connect() as connection:
        public_evaluations_after_downgrade = tuple(connection.execute(text(
            "SELECT owner_user_id, public_opportunity_id, score, recommendation "
            "FROM public_opportunity_evaluations WHERE public_opportunity_id IS NOT NULL "
            "ORDER BY owner_user_id"
        )).all())
    assert public_evaluations_after_downgrade == public_evaluations_before_downgrade
    assert "job_id" not in {item["name"] for item in inspect(engine).get_columns("public_opportunity_evaluations")}
    _apply_revision(engine, config, command.upgrade, "20261228_45", "20261228_45")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "20261228_45"
        assert connection.execute(text("SELECT count(*) FROM public_opportunity_evaluations WHERE public_opportunity_id = :id"), {"id": public_id}).scalar_one() == 2
