"""Background jobs executed by the Arq worker process.

Each job receives the Arq context, which carries the shared engine/session
factory created in ``reyvo.workers.worker.startup``. Jobs are idempotent where
possible and log a compact summary so worker output stays useful.
"""

from __future__ import annotations

import csv
import io
import logging
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import select

from reyvo.core.config import get_settings
from reyvo.core.utils import is_valid_email, normalize_email, utcnow
from reyvo.db.enums import ContactStatus, ImportStatus, NotificationType
from reyvo.db.models import Contact, ImportJob, Tenant
from reyvo.schemas.contact import ImportErrorRow
from reyvo.services import audit_service, company_service, knowledge_service, notification_service
from reyvo.services.suppression_service import is_suppressed

logger = logging.getLogger("reyvo.workers.jobs")


async def send_due_enrollments(ctx: dict[str, Any]) -> int:
    """Run one sender pass without blocking the API process."""

    from reyvo.services import sender

    count = await sender.run_once(session_factory=ctx["session_factory"])
    if count:
        logger.info("Sender pass found %s due enrollment(s).", count)
    return count


async def send_notification_digests(ctx: dict[str, Any]) -> dict[str, int]:
    """Deliver the opt-in daily/weekly digest to opted-in users.

    Weekly digests only fire on Mondays (checked inside the job); a user
    who already received a digest inside the current window is skipped.
    """

    async with ctx["session_factory"]() as session:
        result = await notification_service.run_digests(session)
    logger.info(
        "Notification digests (sent=%s skipped=%s quiet=%s failed=%s).",
        result["sent"],
        result["skipped"],
        result["quiet"],
        result["failed"],
    )
    return result


async def cleanup_chat_history(ctx: dict[str, Any]) -> int:
    """Delete conversations whose last activity is older than the retention window."""

    default_days = get_settings().chat_retention_days
    async with ctx["session_factory"]() as session:
        tenants = (await session.execute(select(Tenant.id, Tenant.settings))).all()
        deleted = 0
        for tenant_id, settings in tenants:
            configured_days = (settings or {}).get("chat_retention_days", default_days)
            if isinstance(configured_days, bool):
                logger.error("Invalid chat retention setting for tenant %s.", tenant_id)
                configured_days = default_days
            try:
                days = int(configured_days)
            except (TypeError, ValueError):
                logger.error("Invalid chat retention setting for tenant %s.", tenant_id)
                days = default_days
            if days <= 0:
                continue
            cutoff = utcnow() - timedelta(days=days)
            deleted += await knowledge_service.purge_conversations_before(
                session, cutoff, tenant_id=tenant_id
            )
    logger.info("Deleted %s chat conversation(s) using workspace retention settings.", deleted)
    return deleted


async def reindex_design_document(ctx: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    """Re-ingest the design document; unchanged checksums are skipped unless forced."""

    async with ctx["session_factory"]() as session:
        result = await knowledge_service.ingest_design_document(session, force=force)
    logger.info(
        "Knowledge reindex finished (skipped=%s, chunks=%s).",
        result.skipped,
        result.chunk_count,
    )
    return {
        "slug": result.slug,
        "title": result.title,
        "version": result.version,
        "checksum": result.checksum,
        "chunk_count": result.chunk_count,
        "embedded_chunk_count": result.embedded_chunk_count,
        "skipped": result.skipped,
    }


async def process_import_csv(
    ctx: dict[str, Any],
    job_id: str,
    tenant_id: str,
    filename: str,
    content: bytes,
    mapping: dict[str, str],
    principal_name: str,
) -> dict[str, Any]:
    """Process a CSV import job in the Arq worker.

    Looks up the ImportJob by ``job_id``, processes the CSV, and updates
    the job status to ``COMPLETED`` or ``FAILED``.
    """

    session_factory = ctx["session_factory"]
    async with session_factory() as session:
        job = await session.get(ImportJob, job_id)
        if job is None:
            logger.error("Import job %s not found for tenant %s", job_id, tenant_id)
            job = ImportJob(
                id=job_id,
                tenant_id=uuid.UUID(tenant_id),
                filename=filename[:255],
                status=ImportStatus.FAILED,
                error_count=1,
                completed_at=utcnow(),
            )
            session.add(job)
            await session.commit()
            return {"status": ImportStatus.FAILED.value, "error": "Job not found"}

        job.status = ImportStatus.PROCESSING
        await session.flush()

        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            job.status = ImportStatus.FAILED
            job.error_count = 1
            job.completed_at = utcnow()
            await session.commit()
            return {"status": ImportStatus.FAILED.value, "error": "CSV decoding error"}

        reader = csv.DictReader(io.StringIO(text))
        if reader.fieldnames is None:
            job.status = ImportStatus.FAILED
            job.error_count = 1
            job.completed_at = utcnow()
            await session.commit()
            return {"status": ImportStatus.FAILED.value, "error": "CSV has no header row"}

        normalized_headers = {header.strip().lower(): header for header in reader.fieldnames}
        email_column = normalized_headers.get("email")
        if email_column is None:
            job.status = ImportStatus.FAILED
            job.error_count = 1
            job.completed_at = utcnow()
            await session.commit()
            return {
        "status": ImportStatus.FAILED.value,
        "error": "CSV must include an 'email' column",
    }

        errors: list[ImportErrorRow] = []
        imported = duplicates = suppressed_count = 0
        row_count = 0
        seen_emails: set[str] = set()

        def value(row: dict, name: str) -> str | None:
            header = normalized_headers.get(name)
            if header is None:
                return None
            raw = row.get(header)
            if raw is None:
                return None
            cleaned = raw.strip()
            return cleaned or None

        tenant_uuid = uuid.UUID(tenant_id)

        for index, row in enumerate(reader, start=2):
            row_count += 1
            email = value(row, "email")
            if not email or not is_valid_email(email):
                errors.append(ImportErrorRow(row=index, email=email, reason="invalid_email"))
                continue
            email = normalize_email(email)

            if email in seen_emails:
                duplicates += 1
                continue
            seen_emails.add(email)

            existing = await session.scalar(
                select(Contact.id).where(
                    Contact.tenant_id == tenant_uuid,
                    Contact.email_normalized == email,
                )
            )
            if existing is not None:
                duplicates += 1
                continue
            if await is_suppressed(session, tenant_uuid, email):
                suppressed_count += 1
                continue

            first_name = value(row, "first_name")
            last_name = value(row, "last_name")
            company_id = await company_service._resolve_company(
                session,
                principal_name=principal_name,
                company_id=None,
                company_name=value(row, "company"),
                company_domain=value(row, "company_domain"),
            )
            contact = Contact(
                tenant_id=tenant_uuid,
                company_id=company_id,
                first_name=first_name,
                last_name=last_name,
                full_name=_display_name(
                    full_name=value(row, "full_name"),
                    first_name=first_name,
                    last_name=last_name,
                    email=email,
                ),
                title=value(row, "title"),
                email=email,
                email_normalized=email,
                phone=value(row, "phone"),
                linkedin_url=value(row, "linkedin_url"),
                source="csv_import",
                status=ContactStatus.NEW,
                custom_fields={},
            )
            session.add(contact)
            imported += 1

        await session.flush()

        job.row_count = row_count
        job.imported_count = imported
        job.duplicate_count = duplicates
        job.suppressed_count = suppressed_count
        job.error_count = len(errors)
        job.status = ImportStatus.COMPLETED
        job.completed_at = utcnow()
        job.report = {"errors": [error.model_dump() for error in errors]}
        await audit_service.record(
            session,
            tenant_id=tenant_uuid,
            action="contacts.imported",
            actor_id=None,
            entity_type="import",
            entity_id=job.id,
            after_data={
                "row_count": row_count,
                "imported": imported,
                "duplicates": duplicates,
                "suppressed": suppressed_count,
                "errors": len(errors),
            },
        )
        await notification_service.notify(
            session,
            tenant_id=tenant_uuid,
            type=NotificationType.IMPORT_COMPLETED,
            title="Import completed",
            summary=f"{imported} contact{'s' if imported != 1 else ''} imported from {filename}.",
            link="/app/imports",
        )
        await notification_service.notify_quota_warning(session, tenant_uuid)
        await session.commit()

        return {
            "status": ImportStatus.COMPLETED.value,
            "imported": imported,
            "duplicates": duplicates,
            "suppressed": suppressed_count,
            "errors": len(errors),
        }


def _display_name(
    *,
    full_name: str | None,
    first_name: str | None,
    last_name: str | None,
    email: str,
) -> str:
    if full_name and full_name.strip():
        return full_name.strip()
    joined = " ".join(part for part in (first_name, last_name) if part).strip()
    if joined:
        return joined
    return email.split("@", 1)[0]


async def contact_payload_from_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "email": row.get("email"),
        "first_name": row.get("first_name"),
        "last_name": row.get("last_name"),
        "full_name": row.get("full_name"),
        "title": row.get("title"),
        "phone": row.get("phone"),
        "linkedin_url": row.get("linkedin_url"),
        "source": row.get("source"),
    }