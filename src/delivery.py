"""Delivery contracts for both platform adapters."""

from enum import Enum


class DeliveryStatus(Enum):
    CONFIRMED = "confirmed"
    PARTIAL = "partial"
    SKIPPED = "skipped"
    FAILED = "failed"
    UNKNOWN = "unknown"


class PartialDelivery(Exception):
    """A fallback or a subset of the original content was acknowledged."""


class DeliveryFailed(Exception):
    """The operation was rejected or could not be submitted."""


class UnconfirmedDelivery(Exception):
    """Submission may have succeeded. Never replay on this evidence alone."""


class MissingTarget(Exception):
    """There is no unambiguous mapping for the requested operation."""


class AlreadySubmitted(Exception):
    """An earlier attempt is confirmed, in flight, or lacks a definitive reply."""
