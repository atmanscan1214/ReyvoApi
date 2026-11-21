from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.api.deps import get_principal, require_roles
from reyvo.core.tenancy import Principal
from reyvo.db.enums import MemberRole
from reyvo.db.session import get_db
from reyvo.schemas.billing import (
    BillingPortalResponse,
    CheckoutRequest,
    CheckoutResponse,
    InvoicePage,
    PlanChangeRequest,
    PlanRead,
    SubscriptionRead,
)
from reyvo.services import billing_service

router = APIRouter(prefix="/billing", tags=["billing"])


@router.get("/plans", response_model=list[PlanRead])
async def list_plans(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> list[PlanRead]:
    plans = await billing_service.list_plans(session)
    return [PlanRead.model_validate(plan) for plan in plans]


@router.get("/subscription", response_model=SubscriptionRead)
async def get_subscription(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> SubscriptionRead:
    subscription = await billing_service.get_subscription(session, principal.tenant_id)
    return SubscriptionRead.model_validate(subscription)


@router.post("/checkout", response_model=CheckoutResponse)
async def create_checkout(
    payload: CheckoutRequest,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> CheckoutResponse:
    return await billing_service.create_checkout(session, principal, payload)


@router.post("/plan-change", response_model=SubscriptionRead)
async def change_plan(
    payload: PlanChangeRequest,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> SubscriptionRead:
    subscription = await billing_service.change_plan(session, principal, payload.plan_code)
    return SubscriptionRead.model_validate(subscription)


@router.get("/invoices", response_model=InvoicePage)
async def list_invoices(
    limit: int = Query(default=10, ge=1, le=100),
    starting_after: str | None = Query(default=None, min_length=1, max_length=255),
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> InvoicePage:
    return await billing_service.list_invoices(
        session,
        principal.tenant_id,
        limit=limit,
        starting_after=starting_after,
    )


@router.post("/portal", response_model=BillingPortalResponse)
async def create_portal(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> BillingPortalResponse:
    url = await billing_service.create_portal(session, principal)
    return BillingPortalResponse(url=url)
