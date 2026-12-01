"""The proposed shared error vocabulary handles unknown types explicitly."""

from nightshift.engine.error_taxonomy import ErrorType, error_type


def test_all_error_types_round_trip() -> None:
    expected = {
        "ci_test_failure", "build_failure", "review_p1", "review_p2", "timeout",
        "quota", "login", "internet", "merge_conflict", "flaky", "gate_blocked",
        "owner_rejected", "unclassified",
    }
    assert {item.value for item in ErrorType} == expected
    assert all(error_type(value).value == value for value in expected)


def test_unknown_errors_are_unclassified() -> None:
    assert error_type("unexpected failure") is ErrorType.UNCLASSIFIED
    assert error_type(None) is ErrorType.UNCLASSIFIED
