from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol


@dataclass(slots=True)
class OAuthTokens:
    access_token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None
    scopes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ProviderAccountInfo:
    email: str
    display_name: str | None = None


@dataclass(slots=True)
class OutboundEmail:
    to_email: str
    subject: str
    body_html: str
    body_text: str | None = None
    from_name: str | None = None
    reply_to: str | None = None
    in_reply_to: str | None = None
    references: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SendResult:
    provider_message_id: str | None = None
    provider_thread_id: str | None = None
    rfc_message_id: str | None = None


class EmailAdapter(Protocol):
    provider: str

    def build_authorization_url(self, *, state: str) -> str: ...

    async def exchange_code(self, *, code: str) -> OAuthTokens: ...

    async def refresh_access_token(self, *, refresh_token: str) -> OAuthTokens: ...

    async def fetch_account_info(self, *, access_token: str) -> ProviderAccountInfo: ...

    async def send_email(self, *, access_token: str, email: OutboundEmail) -> SendResult: ...


class EmailProviderError(RuntimeError):
    """Raised when an email provider rejects a request.

    ``retryable`` tells the sender whether another attempt may succeed.
    Permanent failures (bad credentials, unverified sender, rejected recipient)
    set it to ``False`` so the enrollment stops instead of retrying.
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        code: str = "send_failed",
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.code = code


def provider_http_error(
    *,
    provider: str,
    action: str,
    status_code: int,
    body: str,
) -> EmailProviderError:
    """Map an HTTP provider response to a classified send error.

    Rate limits and server errors are transient; other 4xx responses (bad
    credentials, invalid recipient, revoked scope) need operator action.
    """

    retryable = status_code == 429 or status_code >= 500
    suffix = "transient" if retryable else "rejected"
    code = f"{provider.lower().replace(' ', '_')}_{suffix}"
    return EmailProviderError(
        f"{provider} {action} failed ({status_code}): {body}",
        retryable=retryable,
        code=code,
    )
