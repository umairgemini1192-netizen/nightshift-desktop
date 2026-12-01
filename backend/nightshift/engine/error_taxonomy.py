"""Shared error types for the time ledger and learning-library tags."""

from __future__ import annotations

from enum import Enum


class ErrorType(str, Enum):
    CI_TEST_FAILURE = "ci_test_failure"
    BUILD_FAILURE = "build_failure"
    REVIEW_P1 = "review_p1"
    REVIEW_P2 = "review_p2"
    TIMEOUT = "timeout"
    QUOTA = "quota"
    LOGIN = "login"
    INTERNET = "internet"
    MERGE_CONFLICT = "merge_conflict"
    FLAKY = "flaky"
    GATE_BLOCKED = "gate_blocked"
    OWNER_REJECTED = "owner_rejected"
    UNCLASSIFIED = "unclassified"


def error_type(value: str | None) -> ErrorType:
    """Preserve known explicit types and surface every other value for review.

    This deliberately does not guess a type from a log message: a wrong type
    would corrupt both the ledger and any lesson selected from its tags.
    """
    try:
        return ErrorType(value)
    except ValueError:
        return ErrorType.UNCLASSIFIED
