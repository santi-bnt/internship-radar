"""Reserved identities used only by non-interactive service processes."""

AUTOMATION_SERVICE_USER_ID = "service:internship-radar:public-discovery:v1"


def is_automation_service_user(user_id: str | None) -> bool:
    return bool(user_id) and user_id == AUTOMATION_SERVICE_USER_ID
