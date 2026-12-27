from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any

from app.core.config import settings
from app.core.service_identity import is_automation_service_user


AUDIENCE = "internship-radar-api"
PURPOSE = "user_request"
MAX_TOKEN_LIFETIME_SECONDS = 120
CLOCK_SKEW_SECONDS = 30
JOSHUA_EMAIL = "secondary@example.com"
JOSHUA_USER_ID = "00000000-0000-5000-8000-000000000001"
ALONSO_EMAIL = "tertiary@example.com"
# Stable UUID reserved for Taylor Morgan. This is an account
# identity, never a display name and never an alias of another candidate.
ALONSO_USER_ID = "00000000-0000-5000-8000-000000000002"

def _configured_candidate_ids() -> dict[str, str]:
    """Separate identities are explicit deployment configuration, never personal source data."""
    try:
        value = json.loads(settings.candidate_account_ids or "{}")
    except (ValueError, TypeError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {email.strip().lower(): owner.strip() for email, owner in value.items()
            if isinstance(email, str) and "@" in email and isinstance(owner, str) and 0 < len(owner.strip()) <= 160}


INDEPENDENT_CANDIDATE_IDS = _configured_candidate_ids()


class IdentityValidationError(ValueError):
    pass


@dataclass(frozen=True)
class AuthenticatedIdentity:
    primary_user_id: str
    authenticated_email: str
    issued_at: int
    expires_at: int
    nonce: str


def normalize_email(email: Any) -> str:
    return email.strip().lower() if isinstance(email, str) else ""


def is_authorized_email(email: Any) -> bool:
    normalized = normalize_email(email)
    return bool(normalized) and (
        normalized in INDEPENDENT_CANDIDATE_IDS or normalized in settings.authorized_email_set
    )


def resolve_primary_user(email: Any) -> str | None:
    independent_user_id = INDEPENDENT_CANDIDATE_IDS.get(normalize_email(email))
    if independent_user_id:
        return None if is_automation_service_user(independent_user_id) else independent_user_id
    primary_user_id = settings.primary_user_id.strip()
    return primary_user_id if primary_user_id and not is_automation_service_user(primary_user_id) and is_authorized_email(email) else None


def _decode_payload(encoded: str) -> dict[str, Any]:
    try:
        padding = "=" * (-len(encoded) % 4)
        raw = base64.urlsafe_b64decode(f"{encoded}{padding}".encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise IdentityValidationError("Malformed identity token.") from exc
    if not isinstance(payload, dict):
        raise IdentityValidationError("Malformed identity token.")
    return payload


def validate_user_identity(token: str | None, *, now: int | None = None) -> AuthenticatedIdentity:
    signing_secret = settings.user_identity_signing_secret.strip()
    if not signing_secret or not settings.primary_user_id.strip():
        raise IdentityValidationError("Identity verification is not configured.")
    if not token or token.count(".") != 1:
        raise IdentityValidationError("Missing identity token.")

    encoded_payload, supplied_signature = token.split(".", 1)
    expected_signature = hmac.new(
        signing_secret.encode("utf-8"),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    try:
        padding = "=" * (-len(supplied_signature) % 4)
        decoded_signature = base64.urlsafe_b64decode(
            f"{supplied_signature}{padding}".encode("ascii")
        )
    except (ValueError, UnicodeError) as exc:
        raise IdentityValidationError("Invalid identity signature.") from exc
    canonical_signature = base64.urlsafe_b64encode(decoded_signature).rstrip(b"=").decode(
        "ascii"
    )
    if not hmac.compare_digest(supplied_signature, canonical_signature):
        raise IdentityValidationError("Invalid identity signature.")
    if not hmac.compare_digest(expected_signature, decoded_signature):
        raise IdentityValidationError("Invalid identity signature.")

    payload = _decode_payload(encoded_payload)
    required = {"v", "sub", "email", "iat", "exp", "aud", "purpose", "nonce"}
    if not required.issubset(payload):
        raise IdentityValidationError("Incomplete identity token.")
    if payload["v"] != 1 or payload["aud"] != AUDIENCE or payload["purpose"] != PURPOSE:
        raise IdentityValidationError("Invalid identity token scope.")
    if not isinstance(payload["iat"], int) or not isinstance(payload["exp"], int):
        raise IdentityValidationError("Invalid identity timestamps.")

    current_time = int(time.time()) if now is None else now
    issued_at = payload["iat"]
    expires_at = payload["exp"]
    if issued_at > current_time + CLOCK_SKEW_SECONDS:
        raise IdentityValidationError("Identity token issued in the future.")
    if expires_at <= current_time or expires_at <= issued_at:
        raise IdentityValidationError("Identity token expired.")
    if expires_at - issued_at > MAX_TOKEN_LIFETIME_SECONDS:
        raise IdentityValidationError("Identity token lifetime is too long.")

    email = normalize_email(payload["email"])
    primary_user_id = resolve_primary_user(email)
    if not primary_user_id or payload["sub"] != primary_user_id:
        raise IdentityValidationError("Identity is not authorized.")
    nonce = payload["nonce"]
    if not isinstance(nonce, str) or not 8 <= len(nonce) <= 128:
        raise IdentityValidationError("Invalid identity nonce.")

    return AuthenticatedIdentity(
        primary_user_id=primary_user_id,
        authenticated_email=email,
        issued_at=issued_at,
        expires_at=expires_at,
        nonce=nonce,
    )
