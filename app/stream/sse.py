from __future__ import annotations

DONE_MARKER = "[DONE]"


class SseParser:
    """Splits a byte stream that may break anywhere into complete SSE data payloads."""

    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, text: str) -> list[str]:
        self._buffer += text.replace("\r\n", "\n")
        payloads: list[str] = []
        while True:
            boundary = self._buffer.find("\n\n")
            if boundary == -1:
                break
            raw, self._buffer = self._buffer[:boundary], self._buffer[boundary + 2 :]
            data = self._data_of(raw)
            if data is not None:
                payloads.append(data)
        return payloads

    def flush(self) -> list[str]:
        remainder, self._buffer = self._buffer, ""
        data = self._data_of(remainder)
        return [] if data is None else [data]

    @staticmethod
    def _data_of(raw_event: str) -> str | None:
        lines = [line[5:].lstrip() for line in raw_event.split("\n") if line.startswith("data:")]
        if not lines:
            return None
        return "\n".join(lines)
