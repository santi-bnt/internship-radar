from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import models  # noqa: F401 - register mapped tables
from app.models.entities import Application, Job, ResumeProfile
from scripts.audit_public_catalog_migration import (
    audit_revision_40_schema,
    expected_revision_40_metadata,
)
from scripts.dump_neon_schema_readonly import libpq_environment


ROOT = Path(__file__).parents[1]
DISCOVERY_TABLES = {
    "opportunity_source_observations",
    "opportunity_discovery_state",
    "job_description_snapshots",
}


@pytest.fixture
def isolated_postgres():
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_DATABASE_URL is provided by the isolated PostgreSQL CI service.")

    admin_engine = create_engine(database_url, pool_pre_ping=True)
    schema = f"catalog_compat_{uuid.uuid4().hex}"
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')

    parsed_url = make_url(database_url)
    previous_options = str(parsed_url.query.get("options", "")).strip()
    options = " ".join(part for part in (previous_options, f"-csearch_path={schema}") if part)
    isolated_url = parsed_url.update_query_dict({"options": options})
    test_engine = create_engine(isolated_url, pool_pre_ping=True)
    try:
        yield test_engine
    finally:
        test_engine.dispose()
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin_engine.dispose()


def _make_revision_schema(engine, revision: str) -> None:
    metadata = expected_revision_40_metadata()
    if revision == "20261101_32":
        for table_name in DISCOVERY_TABLES:
            metadata.remove(metadata.tables[table_name])
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP INDEX ix_jobs_application_url_status")
        connection.exec_driver_sql(
            "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
        )
        connection.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:revision)"),
            {"revision": revision},
        )


def _insert_personal_fixture(engine) -> tuple[int, int, int]:
    with Session(engine) as session:
        profile = ResumeProfile(
            user_id="fixture-owner",
            full_name="Fixture Candidate",
            skills_json='[{"name":"fixture-skill"}]',
            projects_json='[{"name":"fixture-project"}]',
        )
        job = Job(
            owner_user_id="fixture-owner",
            source_name="fixture-source",
            source_url="https://example.invalid/jobs/fixture",
            company="Fixture Company",
            title="Fixture Internship",
            apply_url="https://example.invalid/apply/fixture",
            raw_data_hash="fixture-hash",
            description="fixture-description",
        )
        session.add_all([profile, job])
        session.flush()
        application = Application(
            owner_user_id="fixture-owner",
            job_id=job.id,
            company="Fixture Company",
            notes="fixture-note",
            status="saved",
        )
        session.add(application)
        session.commit()
        return profile.id, job.id, application.id


def _personal_snapshot(engine, ids: tuple[int, int, int]) -> dict[str, tuple]:
    profile_id, job_id, application_id = ids
    with engine.connect() as connection:
        profile = connection.execute(
            select(ResumeProfile.__table__).where(ResumeProfile.id == profile_id)
        ).one()
        job = connection.execute(select(Job.__table__).where(Job.id == job_id)).one()
        application = connection.execute(
            select(Application.__table__).where(Application.id == application_id)
        ).one()
    return {"profile": tuple(profile), "job": tuple(job), "application": tuple(application)}


@pytest.mark.parametrize("initial_revision", ["20261101_32", "20261112_40"])
def test_revision_40_path_reaches_45_without_changing_existing_rows(isolated_postgres, initial_revision):
    engine = isolated_postgres
    _make_revision_schema(engine, initial_revision)
    # This schema is built from current ORM metadata, so jobs already has the
    # exact composite unique key that revision 45 needs. The migration must
    # accept the equivalent constraint and its downgrade must leave it intact.
    preexisting_job_unique = next(
        item for item in inspect(engine).get_unique_constraints("jobs")
        if item["name"] == "uq_jobs_id_owner_user"
    )
    assert tuple(preexisting_job_unique["column_names"]) == ("id", "owner_user_id")
    ids = _insert_personal_fixture(engine)
    before = _personal_snapshot(engine, ids)

    if initial_revision == "20261112_40":
        result = audit_revision_40_schema(engine)
        assert result["modeled_schema_matches"] is False
        assert result["migration_compatible"] is True
        assert result["known_schema_differences"] == [
            "missing non-unique performance index jobs.ix_jobs_application_url_status"
        ]
        assert result["user_data_rows_read"] == 0

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "20261228_45")

    assert _personal_snapshot(engine, ids) == before
    with engine.connect() as connection:
        version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert version == "20261228_45"
        inspector = inspect(connection)
        assert inspector.has_table("public_opportunities")
        assert inspector.has_table("public_opportunity_tracking")
        assert inspector.has_table("public_opportunity_evaluations")
        assert inspector.has_table("public_opportunity_evaluation_jobs")
        assert inspector.has_table("public_opportunity_revalidation_jobs")
        assert inspector.has_table("public_opportunity_evaluations")
        assert inspector.has_table("public_opportunity_evaluation_jobs")
        assert inspector.has_table("public_opportunity_revalidation_jobs")
        assert inspector.get_indexes("public_opportunities")
        job_uniques = {
            item["name"]: tuple(item["column_names"])
            for item in inspector.get_unique_constraints("jobs")
        }
        assert job_uniques["uq_jobs_id_owner_user"] == ("id", "owner_user_id")
        tracking_uniques = {
            constraint["name"] for constraint in inspector.get_unique_constraints("public_opportunity_tracking")
        }
        assert tracking_uniques == {
            "uq_public_tracking_owner_opportunity",
            "uq_public_tracking_materialized_job",
        }

    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "20261227_44")
    after_downgrade = {
        item["name"]: tuple(item["column_names"])
        for item in inspect(engine).get_unique_constraints("jobs")
    }
    assert after_downgrade["uq_jobs_id_owner_user"] == ("id", "owner_user_id")
    assert _personal_snapshot(engine, ids) == before

    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "20261228_45")
    assert _personal_snapshot(engine, ids) == before


def test_revision_40_readonly_audit_rejects_sqlite():
    sqlite_engine = create_engine("sqlite://")
    with pytest.raises(SystemExit, match="requires PostgreSQL/Neon"):
        audit_revision_40_schema(sqlite_engine)
    sqlite_engine.dispose()


def test_schema_dump_converts_sqlalchemy_url_without_putting_it_in_process_args():
    environment = libpq_environment(
        "postgresql+psycopg://schema-reader:fixture-password@ep-fixture.us-east-2.aws.neon.tech/"
        "internship_radar?sslmode=require"
    )
    assert environment["PGHOST"] == "ep-fixture.us-east-2.aws.neon.tech"
    assert environment["PGUSER"] == "schema-reader"
    assert environment["PGPASSWORD"] == "fixture-password"
    assert environment["PGSSLMODE"] == "require"
