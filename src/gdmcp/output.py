from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from threading import Lock

from .errors import ErrorCode, GdmcpError
from .json_types import JsonObject

DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
DEFAULT_MAX_OUTPUT_LINES = 2000
MIN_OUTPUT_BYTES = 4


class StreamName(StrEnum):
    STDOUT = "stdout"
    STDERR = "stderr"


@dataclass(frozen=True, slots=True)
class OutputEntry:
    seq: int
    stream: StreamName
    text: str
    truncated: bool = False

    def to_dict(self) -> JsonObject:
        return {
            "seq": self.seq,
            "stream": self.stream.value,
            "text": self.text,
            "truncated": self.truncated,
        }


@dataclass(frozen=True, slots=True)
class OutputPage:
    entries: tuple[OutputEntry, ...]
    cursor: int
    dropped: bool = False
    truncated: bool = False
    has_more: bool = False

    def to_dict(self) -> JsonObject:
        return {
            "entries": [entry.to_dict() for entry in self.entries],
            "cursor": self.cursor,
            "dropped": self.dropped,
            "truncated": self.truncated,
            "has_more": self.has_more,
        }


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text, False
    trimmed = data[:max_bytes].decode("utf-8", errors="ignore")
    return trimmed, True


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


class OutputBuffer:
    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        max_lines: int = DEFAULT_MAX_OUTPUT_LINES,
    ) -> None:
        if max_bytes < MIN_OUTPUT_BYTES:
            raise ValueError(f"max_bytes must be at least {MIN_OUTPUT_BYTES}")
        if max_lines < 1:
            raise ValueError("max_lines must be at least 1")
        self._max_bytes = max_bytes
        self._max_lines = max_lines
        self._entries: deque[OutputEntry] = deque()
        self._bytes = 0
        self._next_seq = 1
        self._latest_seq = 0
        self._partial: dict[StreamName, str] = {
            StreamName.STDOUT: "",
            StreamName.STDERR: "",
        }
        self._closed = False
        self._lock = Lock()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def latest_seq(self) -> int:
        with self._lock:
            return self._latest_seq

    def append(self, stream: StreamName, text: str) -> None:
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if not text:
            return
        with self._lock:
            if self._closed:
                raise RuntimeError("output buffer is closed")
            pending = self._partial[stream] + text
            while True:
                newline = pending.find("\n")
                if newline == -1:
                    break
                line = pending[:newline].removesuffix("\r")
                pending = pending[newline + 1 :]
                self._append_line_locked(stream, line)
            while len(pending.encode("utf-8")) > self._max_bytes:
                chunk, _ = _truncate_utf8(pending, self._max_bytes)
                if not chunk:
                    chunk = pending[0]
                self._append_line_locked(stream, chunk, truncated=True)
                pending = pending[len(chunk) :]
            self._partial[stream] = pending

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            for stream in (StreamName.STDOUT, StreamName.STDERR):
                pending = self._partial[stream].removesuffix("\r")
                if pending:
                    self._append_line_locked(stream, pending)
                self._partial[stream] = ""
            self._closed = True

    def _append_line_locked(
        self,
        stream: StreamName,
        text: str,
        *,
        truncated: bool = False,
    ) -> None:
        size = len(text.encode("utf-8"))
        if size > self._max_bytes:
            text, _ = _truncate_utf8(text, self._max_bytes)
            truncated = True
            size = len(text.encode("utf-8"))
        entry = OutputEntry(
            seq=self._next_seq,
            stream=stream,
            text=text,
            truncated=truncated,
        )
        self._next_seq += 1
        self._latest_seq = entry.seq
        self._entries.append(entry)
        self._bytes += size
        while len(self._entries) > self._max_lines or self._bytes > self._max_bytes:
            removed = self._entries.popleft()
            self._bytes -= len(removed.text.encode("utf-8"))

    def read(self, cursor: int = 0, *, max_bytes: int | None = None) -> OutputPage:
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise _invalid("Cursor must be a non-negative integer")
        if max_bytes is not None and max_bytes < MIN_OUTPUT_BYTES:
            raise _invalid(f"max_bytes must be at least {MIN_OUTPUT_BYTES}")
        with self._lock:
            if cursor > self._latest_seq:
                raise _invalid(
                    f"Cursor {cursor} is ahead of buffer latest sequence {self._latest_seq}",
                    hint="Use the cursor returned by the previous read.",
                )
            entries = list(self._entries)
            first_seq = entries[0].seq if entries else self._latest_seq + 1
            dropped = cursor < first_seq - 1
            selected = [entry for entry in entries if entry.seq > cursor]
            if max_bytes is None:
                return OutputPage(
                    entries=tuple(selected),
                    cursor=selected[-1].seq if selected else cursor,
                    dropped=dropped,
                    truncated=any(entry.truncated for entry in selected),
                )
            result: list[OutputEntry] = []
            used = 0
            truncated = False
            has_more = False
            for index, entry in enumerate(selected):
                size = len(entry.text.encode("utf-8"))
                if used + size <= max_bytes:
                    result.append(entry)
                    used += size
                    if entry.truncated:
                        truncated = True
                    continue
                if not result:
                    cut, _ = _truncate_utf8(entry.text, max_bytes)
                    if not cut and entry.text:
                        cut = entry.text[0]
                    result.append(
                        OutputEntry(
                            seq=entry.seq,
                            stream=entry.stream,
                            text=cut,
                            truncated=True,
                        )
                    )
                    truncated = True
                    has_more = index + 1 < len(selected)
                else:
                    has_more = True
                break
            page_cursor = result[-1].seq if result else cursor
            return OutputPage(
                entries=tuple(result),
                cursor=page_cursor,
                dropped=dropped,
                truncated=truncated,
                has_more=has_more,
            )
