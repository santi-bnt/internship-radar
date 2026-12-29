from typing import Annotated
from datetime import datetime, timezone
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.security.private_api import require_private_api
from app.models import Job, OpportunityTracking, PublicOpportunity
from app.schemas.opportunities import OpportunityInput
from app.services import opportunity_dashboard as dashboard
from app.services.opportunity_seeds import bootstrap
from app.services.opportunity_discovery import DiscoveryQuery, provider
from app.services import shared_opportunities

router = APIRouter(prefix="/api/opportunities", tags=["Opportunities"])
Owner = Annotated[str, Depends(require_private_api)]
Database = Annotated[Session, Depends(get_db)]


def owned(db, owner, job_id):
    job = dashboard.get_job(db, owner, job_id)
    if job is None:
        raise HTTPException(404, "Opportunity not found")
    return job


def owned_snapshot(db, owner: str, job: Job) -> dict:
    value = dashboard.snapshot(db, job)
    projected = shared_opportunities.current_profile_evaluations_for_jobs(db, owner, [job]).get(job.id)
    if projected is not None:
        evaluation = projected["evaluation"]
        value.update(
            fit_score=projected["fit_score"],
            fit_reasons=projected["fit_reasons"],
            profile_evaluation=evaluation,
            compatibility_level=("Unknown" if projected["fit_score"] is None else "Strong" if projected["fit_score"] >= 75 else "Partial" if projected["fit_score"] >= 50 else "Low"),
            current_publication_status=projected["publication_status"],
            current_publication_checked_at=projected["publication_checked_at"],
        )
    return value


@router.post("/bootstrap")
def initial_collection(owner: Owner, db: Database):
    return bootstrap(db, owner)


@router.get("")
def opportunities(owner: Owner, db: Database):
    personal = dashboard.list_opportunities(db, owner)
    result = shared_opportunities.list_for_owner(db, owner, personal)
    db.commit()
    return result


@router.post("")
def create_opportunity(value: OpportunityInput, owner: Owner, db: Database):
    shared = shared_opportunities.find_public_duplicate(db, value)
    if shared is not None:
        existing = shared_opportunities.get_for_owner(db, owner, -shared.id)
        if existing is None:
            raise HTTPException(404, "Shared opportunity not found")
        saved = shared_opportunities.update_assessment(db, owner, existing[0], value)
        db.commit()
        return {"created": False, "opportunity": saved}
    job, created = dashboard.save(db, owner, value)
    db.commit()
    return {"created": created, "opportunity": owned_snapshot(db, owner, job)}


@router.get("/page")
def opportunity_page(
    owner: Owner,
    db: Database,
    q: str = Query(default="", max_length=300),
    country: str = "",
    metro_area: str = "",
    research_areas: str = "",
    program_type: str = "",
    profile_eligibility: str = "",
    recommendation: str = "",
    min_score: float | None = Query(default=None, ge=0, le=100),
    remote_type: str = "",
    date: str = "",
    target_group: str = "",
    funding: str = "",
    recommendation_letters: str = "",
    status: str = "",
    priority: str = "",
    favorite: bool = False,
    sort: str = "Best Match",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=24, ge=1, le=100),
):
    personal = dashboard.list_opportunities(db, owner)
    filters = {
        "country": country,
        "metro_area": metro_area,
        "research_areas": research_areas,
        "program_type": program_type,
        "profile_eligibility": profile_eligibility,
        "recommendation": recommendation,
        "min_score": str(min_score) if min_score is not None else "",
        "remote_type": remote_type,
        "date": date,
        "target_group": target_group,
        "funding": funding,
        "recommendation_letters": recommendation_letters,
        "status": status,
        "priority": priority,
        "favorite": "yes" if favorite else "",
    }
    result = shared_opportunities.page_for_owner(
        db, owner, existing_jobs=personal, query=q, filters=filters,
        sort=sort, page=page, page_size=page_size,
    )
    db.commit()
    return result


@router.post("/discover")
async def discover(value: DiscoveryQuery, owner: Owner, db: Database):
    search = provider()
    if search is None:
        return {"enabled": False, "message": "Live discovery is not configured. Set OPPORTUNITY_SEARCH_PROVIDER=tavily and OPPORTUNITY_SEARCH_API_KEY on the backend, then restart it. Saved opportunity search remains available.", "results": []}
    try:
        results = await search.search(value)
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        raise HTTPException(502, "Search provider unavailable. Check backend configuration or retry later.")
    jobs = db.scalars(select(Job).where(Job.owner_user_id == owner)).all()
    public_urls = {
        dashboard.canonical_url(url)
        for url in db.scalars(select(PublicOpportunity.official_url)).all()
    }
    unique = []
    seen = set()
    for result in results:
        key = dashboard.canonical_url(result.official_url)
        if key in seen or key in public_urls or dashboard.duplicate(jobs, result):
            continue
        seen.add(key)
        unique.append(result.model_dump(mode="json") | {"why_match": "Returned by your research query from an official-domain page. Eligibility, funding and dates require source review."})
    return {"enabled": True, "message": "New official-domain results. Search snippets are not eligibility verification; confirm details before applying.", "results": unique}


@router.get("/{job_id}")
def opportunity(job_id: int, owner: Owner, db: Database):
    shared = shared_opportunities.get_for_owner(db, owner, job_id)
    if shared:
        result = shared_opportunities.project_for_owner(db, owner, *shared)
        db.commit()
        return result
    return owned_snapshot(db, owner, owned(db, owner, job_id))


@router.post("/{job_id}/materialize")
def materialize_shared_opportunity(job_id: int, owner: Owner, db: Database):
    shared = shared_opportunities.get_for_owner(db, owner, job_id)
    if shared is None:
        raise HTTPException(404, "Shared opportunity not found")
    job = shared_opportunities.materialize_for_owner(db, owner, shared[0])
    db.commit()
    return {"job_id": job.id, "url": f"/jobs/{job.id}"}




@router.put("/{job_id}")
def edit_opportunity(job_id: int, value: OpportunityInput, owner: Owner, db: Database):
    shared = shared_opportunities.get_for_owner(db, owner, job_id)
    if shared:
        result = shared_opportunities.update_assessment(db, owner, shared[0], value)
        db.commit()
        return result
    original = owned(db, owner, job_id)
    job, _ = dashboard.save(db, owner, value, original)
    if job.id != job_id:
        raise HTTPException(409, "Another saved opportunity already has this URL or program/university identity")
    db.commit()
    return owned_snapshot(db, owner, job)


class Favorite(BaseModel):
    favorite: bool


def update_metadata(db, job, changes):
    record = dashboard.tracking(db, job)
    if record is None:
        record = OpportunityTracking(job_id=job.id, owner_user_id=job.owner_user_id, details={})
        db.add(record)
    if "status" in changes:
        changes = changes | {"status_updated_at": datetime.now(timezone.utc).isoformat()}
    record.details = (record.details or {}) | changes
    record.updated_at = datetime.now(timezone.utc)


@router.post("/{job_id}/favorite")
def favorite(job_id: int, value: Favorite, owner: Owner, db: Database):
    shared = shared_opportunities.get_for_owner(db, owner, job_id)
    if shared:
        result = shared_opportunities.set_favorite(db, owner, shared[0], value.favorite)
        db.commit()
        return result
    job = owned(db, owner, job_id)
    update_metadata(db, job, {"favorite": value.favorite})
    db.commit()
    return owned_snapshot(db, owner, job)


@router.post("/{job_id}/applied")
def applied(job_id: int, owner: Owner, db: Database):
    shared = shared_opportunities.get_for_owner(db, owner, job_id)
    if shared:
        result = shared_opportunities.apply(db, owner, shared[0])
        db.commit()
        return result
    job = owned(db, owner, job_id)
    update_metadata(db, job, {"status": "Applied"})
    dashboard.sync_application(db, job, owner, "Applied")
    db.commit()
    return owned_snapshot(db, owner, job)
