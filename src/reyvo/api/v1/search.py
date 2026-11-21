from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.api.deps import get_db, get_pagination, get_principal
from reyvo.core.pagination import Pagination
from reyvo.core.tenancy import Principal
from reyvo.db.models import Campaign, Company, Contact, Opportunity, Reply
from reyvo.schemas.chat import GlobalSearchRequest, GlobalSearchResponse, GlobalSearchResult

router = APIRouter(prefix="/search", tags=["search"])


@router.post("", response_model=GlobalSearchResponse)
async def global_search(
    payload: GlobalSearchRequest,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
    pagination: Pagination = Depends(get_pagination),
) -> GlobalSearchResponse:
    """Search across multiple collections: contacts, companies, opportunities, campaigns, replies.

    Returns results with collection type, item ID, title/name, summary, and highlighted match.
    """
    query = payload.query.strip().lower()
    limit = payload.limit or 10

    # --- Search contacts ---
    contact_results: list[GlobalSearchResult] = []
    contact_stmt = (
        select(Contact)
        .where(Contact.tenant_id == principal.tenant_id)
        .where(
            or_(
                func.lower(Contact.email_normalized).like(f"%{query}%"),
                func.lower(Contact.full_name).like(f"%{query}%"),
                func.lower(Contact.first_name).like(f"%{query}%"),
                func.lower(Contact.last_name).like(f"%{query}%"),
            )
        )
        .limit(limit)
    )
    contact_total_stmt = (
        select(func.count())
        .select_from(Contact)
        .where(Contact.tenant_id == principal.tenant_id)
        .where(
            or_(
                func.lower(Contact.email_normalized).like(f"%{query}%"),
                func.lower(Contact.full_name).like(f"%{query}%"),
                func.lower(Contact.first_name).like(f"%{query}%"),
                func.lower(Contact.last_name).like(f"%{query}%"),
            )
        )
    )
    contact_total = int(await session.scalar(contact_total_stmt) or 0)
    contact_rows = (await session.execute(contact_stmt)).scalars().all()
    for c in contact_rows:
        title = c.full_name or c.email_normalized
        summary_parts: list[str] = []
        if c.title:
            summary_parts.append(c.title)
        summary_parts.append(c.company_name or "")
        summary = " · ".join(summary_parts).strip()
        highlighted = c.email_normalized if query in (c.email_normalized or "").lower() else None
        contact_results.append(
            GlobalSearchResult(
                collection="contact",
                item_id=c.id,
                title_or_name=title,
                summary=summary,
                highlighted=highlighted,
            )
        )

    # --- Search companies ---
    company_results: list[GlobalSearchResult] = []
    company_stmt = (
        select(Company)
        .where(Company.tenant_id == principal.tenant_id)
        .where(func.lower(Company.name).like(f"%{query}%"))
        .limit(limit)
    )
    company_total_stmt = (
        select(func.count())
        .select_from(Company)
        .where(Company.tenant_id == principal.tenant_id)
        .where(func.lower(Company.name).like(f"%{query}%"))
    )
    company_total = int(await session.scalar(company_total_stmt) or 0)
    company_rows = (await session.execute(company_stmt)).scalars().all()
    for co in company_rows:
        company_results.append(
            GlobalSearchResult(
                collection="company",
                item_id=co.id,
                title_or_name=co.name,
                summary=co.description,
                highlighted=co.name if query in co.name.lower() else None,
            )
        )

    # --- Search opportunities ---
    opportunity_results: list[GlobalSearchResult] = []
    opp_stmt = (
        select(Opportunity)
        .where(Opportunity.tenant_id == principal.tenant_id)
        .where(
            or_(
                func.lower(Opportunity.name).like(f"%{query}%"),
                func.lower(Opportunity.stage).like(f"%{query}%"),
            )
        )
        .limit(limit)
    )
    opp_total_stmt = (
        select(func.count())
        .select_from(Opportunity)
        .where(Opportunity.tenant_id == principal.tenant_id)
        .where(
            or_(
                func.lower(Opportunity.name).like(f"%{query}%"),
                func.lower(Opportunity.stage).like(f"%{query}%"),
            )
        )
    )
    opp_total = int(await session.scalar(opp_total_stmt) or 0)
    opp_rows = (await session.execute(opp_stmt)).scalars().all()
    for o in opp_rows:
        stage_str = o.stage.value if hasattr(o.stage, "value") else str(o.stage)
        opportunity_results.append(
            GlobalSearchResult(
                collection="opportunity",
                item_id=o.id,
                title_or_name=o.name,
                summary=f"Stage: {stage_str}",
                highlighted=o.name if query in o.name.lower() else None,
            )
        )

    # --- Search campaigns ---
    campaign_results: list[GlobalSearchResult] = []
    camp_stmt = (
        select(Campaign)
        .where(Campaign.tenant_id == principal.tenant_id)
        .where(
            or_(
                func.lower(Campaign.name).like(f"%{query}%"),
                func.lower(Campaign.status).like(f"%{query}%"),
            )
        )
        .limit(limit)
    )
    camp_total_stmt = (
        select(func.count())
        .select_from(Campaign)
        .where(Campaign.tenant_id == principal.tenant_id)
        .where(
            or_(
                func.lower(Campaign.name).like(f"%{query}%"),
                func.lower(Campaign.status).like(f"%{query}%"),
            )
        )
    )
    camp_total = int(await session.scalar(camp_total_stmt) or 0)
    camp_rows = (await session.execute(camp_stmt)).scalars().all()
    for ca in camp_rows:
        status_str = ca.status.value if hasattr(ca.status, "value") else str(ca.status)
        campaign_results.append(
            GlobalSearchResult(
                collection="campaign",
                item_id=ca.id,
                title_or_name=ca.name,
                summary=f"Status: {status_str}",
                highlighted=ca.name if query in ca.name.lower() else None,
            )
        )

    # --- Search replies ---
    reply_results: list[GlobalSearchResult] = []
    reply_stmt = (
        select(Reply)
        .where(Reply.tenant_id == principal.tenant_id)
        .where(
            or_(
                func.lower(Reply.id).cast("text").like(f"%{query}%"),
                func.lower(Reply.category).like(f"%{query}%"),
            )
        )
        .limit(limit)
    )
    reply_total_stmt = (
        select(func.count())
        .select_from(Reply)
        .where(Reply.tenant_id == principal.tenant_id)
        .where(
            or_(
                func.lower(Reply.id).cast("text").like(f"%{query}%"),
                func.lower(Reply.category).like(f"%{query}%"),
            )
        )
    )
    reply_total = int(await session.scalar(reply_total_stmt) or 0)
    reply_rows = (await session.execute(reply_stmt)).scalars().all()
    for r in reply_rows:
        cat_str = r.category.value if hasattr(r.category, "value") else str(r.category)
        summary = f"Campaign: {r.campaign_id}, Category: {cat_str}"
        reply_results.append(
            GlobalSearchResult(
                collection="reply",
                item_id=r.id,
                title_or_name=f"Reply {r.id[:8]}",
                summary=summary,
                highlighted=r.id if query in str(r.id).lower() else None,
            )
        )

    # Combine all results
    all_results = (
        contact_results
        + company_results
        + opportunity_results
        + campaign_results
        + reply_results
    )
    # Simple relevance sort: highlighted matches first
    all_results.sort(key=lambda r: 0 if r.highlighted else 1)
    # Apply pagination
    total = contact_total + company_total + opp_total + camp_total + reply_total
    paged = all_results[
        pagination.offset : pagination.offset + pagination.capped_limit
    ]

    return GlobalSearchResponse(
        query=payload.query,
        results=paged,
        total=total,
    )