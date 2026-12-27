from app.db.session import Base
from app.main import app


def test_retired_program_has_no_api_routes_and_its_table_remains_in_metadata():
    table = Base.metadata.tables["kospie_profiles"]
    assert {
        "owner_user_id", "program_name", "organization", "program_type",
        "selected_universities_json", "primary_interests_json", "created_at", "updated_at",
    } == set(table.columns.keys())
    assert not any(route.path.startswith("/api/kospie") for route in app.routes)
