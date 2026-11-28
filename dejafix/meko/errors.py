"""Errors raised by the Meko gateway. Messages never include credentials or call arguments."""

from __future__ import annotations


class MekoError(Exception):
    """Base class for every Meko gateway failure."""


class MekoConfigError(MekoError):
    """Meko is not configured (missing key, invalid URL)."""


class MekoUnavailable(MekoError):
    """Meko could not be reached or did not answer (network, 5xx). Maps to HTTP 503."""


class MekoTimeout(MekoUnavailable):
    """A Meko call took longer than the configured timeout."""


class MekoAuthError(MekoError):
    """Meko rejected the credentials (HTTP 401/403). Never retried."""


class MekoArgumentError(MekoError):
    """Arguments do not match the tool's published input schema; nothing was sent."""


class MekoToolError(MekoError):
    """Meko answered with an error: an in-band `{"error": ...}` reply or an MCP `isError` result."""

    def __init__(self, tool: str, code: str, detail: str = "") -> None:
        self.tool = tool
        self.code = code
        self.detail = detail
        super().__init__(f"{tool}: {code}" + (f" ({detail})" if detail else ""))


# Codes Meko's free tier answered with, live (decision log R18): the request quota and the datapack cap.
QUOTA_CODE = "free_tier_limit_reached"
QUOTA_CODE_PREFIX = "FREE_TIER_"


class MekoQuotaError(MekoToolError):
    """Meko refused because the account's plan limit is reached. Not transient: retrying spends nothing
    but more requests, so callers stop and say so. Unknown codes stay MekoToolError (the safe side)."""

    @staticmethod
    def matches(code: str) -> bool:
        return code == QUOTA_CODE or code.startswith(QUOTA_CODE_PREFIX)


def is_quota_failure(reason: str) -> bool:
    """True for a failure stored as "MekoQuotaError: ..." (Ticket.failure_reason, benchmark errors)."""
    return reason.startswith(f"{MekoQuotaError.__name__}:")
