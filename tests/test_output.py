import pytest

from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.output import OutputBuffer, OutputPage, StreamName


def texts(page: OutputPage) -> list[str]:
    return [entry.text for entry in page.entries]


def test_partial_lines_flush_on_close() -> None:
    buffer = OutputBuffer()
    buffer.append(StreamName.STDOUT, "hel")
    buffer.append(StreamName.STDOUT, "lo\nwor")
    buffer.append(StreamName.STDERR, "err\n")
    page = buffer.read()
    assert texts(page) == ["hello", "err"]
    buffer.close()
    page = buffer.read(page.cursor)
    assert texts(page) == ["wor"]
    assert page.cursor == 3
    assert buffer.closed


def test_cursor_is_incremental() -> None:
    buffer = OutputBuffer()
    buffer.append(StreamName.STDOUT, "one\ntwo\n")
    first = buffer.read()
    assert texts(first) == ["one", "two"]
    assert [entry.seq for entry in first.entries] == [1, 2]
    assert texts(buffer.read(first.cursor)) == []
    buffer.append(StreamName.STDOUT, "three\n")
    second = buffer.read(first.cursor)
    assert texts(second) == ["three"]
    assert second.cursor == 3
    assert second.dropped is False


def test_line_ring_eviction_sets_dropped() -> None:
    buffer = OutputBuffer(max_lines=2, max_bytes=100)
    buffer.append(StreamName.STDOUT, "a\nb\nc\n")
    page = buffer.read(0)
    assert texts(page) == ["b", "c"]
    assert [entry.seq for entry in page.entries] == [2, 3]
    assert page.dropped is True
    assert buffer.read(1).dropped is False
    assert texts(buffer.read(2)) == ["c"]


def test_byte_ring_eviction() -> None:
    buffer = OutputBuffer(max_lines=10, max_bytes=6)
    buffer.append(StreamName.STDOUT, "aaa\nbbb\nccc\n")
    page = buffer.read(0)
    assert texts(page) == ["bbb", "ccc"]
    assert page.dropped is True


def test_oversized_line_is_truncated_on_utf8_boundary() -> None:
    buffer = OutputBuffer(max_bytes=4)
    buffer.append(StreamName.STDOUT, "ééé\n")
    page = buffer.read()
    assert texts(page) == ["éé"]
    assert page.entries[0].truncated is True
    assert page.truncated is True


def test_long_partial_line_is_chunked() -> None:
    buffer = OutputBuffer(max_bytes=4)
    buffer.append(StreamName.STDOUT, "abcdef")
    first = buffer.read()
    assert texts(first) == ["abcd"]
    assert first.entries[0].truncated is True
    buffer.close()
    rest = buffer.read(first.cursor)
    assert texts(rest) == ["ef"]


def test_page_byte_cap_and_has_more() -> None:
    buffer = OutputBuffer(max_bytes=100)
    buffer.append(StreamName.STDOUT, "12345\n67890\n")
    first = buffer.read(0, max_bytes=5)
    assert texts(first) == ["12345"]
    assert first.has_more is True
    assert first.cursor == 1
    second = buffer.read(first.cursor, max_bytes=5)
    assert texts(second) == ["67890"]
    assert second.has_more is False
    assert second.cursor == 2


def test_page_truncates_first_oversized_entry() -> None:
    buffer = OutputBuffer(max_bytes=100)
    buffer.append(StreamName.STDOUT, "abcdefghij\n")
    page = buffer.read(0, max_bytes=4)
    assert texts(page) == ["abcd"]
    assert page.truncated is True
    assert page.entries[0].truncated is True
    assert page.cursor == 1
    assert texts(buffer.read(page.cursor)) == []


def test_invalid_cursor_and_page_cap() -> None:
    buffer = OutputBuffer()
    with pytest.raises(GdmcpError) as exc:
        buffer.read(-1)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError):
        buffer.read(True)  # type: ignore[arg-type]
    with pytest.raises(GdmcpError):
        buffer.read(0, max_bytes=3)
    buffer.append(StreamName.STDOUT, "one\n")
    with pytest.raises(GdmcpError) as exc:
        buffer.read(2)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_close_is_idempotent_and_append_after_close_fails() -> None:
    buffer = OutputBuffer()
    buffer.append(StreamName.STDOUT, "x")
    buffer.close()
    buffer.close()
    with pytest.raises(RuntimeError):
        buffer.append(StreamName.STDOUT, "y")


def test_page_to_dict() -> None:
    buffer = OutputBuffer()
    buffer.append(StreamName.STDERR, "oops\n")
    page = buffer.read()
    assert page.to_dict() == {
        "entries": [{"seq": 1, "stream": "stderr", "text": "oops", "truncated": False}],
        "cursor": 1,
        "dropped": False,
        "truncated": False,
        "has_more": False,
    }
