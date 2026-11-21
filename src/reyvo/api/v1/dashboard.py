from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.api.deps import get_principal
from reyvo.core.tenancy import Principal
from reyvo.db.session import get_db
from reyvo.schemas.dashboard import DashboardSummary, ReportsSummary
from reyvo.services import dashboard_service

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/summary", response_model=DashboardSummary)
async def summary(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> DashboardSummary:
    return await dashboard_service.summary(session, principal.tenant_id)


@router.get("/reports", response_model=ReportsSummary)
async def reports(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
    period_days: int = Query(30, ge=1, le=365, description="Days back from now"),
    timezone: str = Query("UTC", description="IANA timezone name"),
) -> ReportsSummary:
    return await dashboard_service.reports(
        session, principal.tenant_id, period_days=period_days, timezone=timezone
    )
