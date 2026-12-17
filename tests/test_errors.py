from gdmcp.errors import ErrorCode, GdmcpError


def test_error_to_dict_with_hint() -> None:
    error = GdmcpError(ErrorCode.TIMEOUT, "Command timed out", hint="Increase the timeout.")
    assert error.to_dict() == {
        "code": "timeout",
        "message": "Command timed out",
        "hint": "Increase the timeout.",
    }
    assert str(error) == "Command timed out"


def test_error_to_dict_without_hint() -> None:
    error = GdmcpError(ErrorCode.NOT_FOUND, "Missing")
    assert error.to_dict() == {"code": "not_found", "message": "Missing"}
