"""Streaming helpers shared by Model Gateway providers."""


class SSEParser:
    """Incrementally parse SSE data fields across arbitrary byte chunks."""

    def __init__(self):
        self._buffer = ""
        self._data_lines = []

    def feed(self, chunk: bytes | str) -> list[str]:
        if isinstance(chunk, bytes):
            text = chunk.decode("utf-8", errors="replace")
        else:
            text = chunk
        self._buffer += text.replace("\r\n", "\n").replace("\r", "\n")
        events = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line == "":
                if self._data_lines:
                    events.append("\n".join(self._data_lines))
                    self._data_lines = []
                continue
            if line.startswith(":"):
                continue
            field, separator, value = line.partition(":")
            if field == "data":
                self._data_lines.append(value[1:] if separator and value.startswith(" ") else value)
        return events

    def close(self) -> list[str]:
        events = []
        if self._buffer:
            line = self._buffer
            self._buffer = ""
            if line.startswith("data:"):
                value = line[5:]
                self._data_lines.append(value[1:] if value.startswith(" ") else value)
        if self._data_lines:
            events.append("\n".join(self._data_lines))
            self._data_lines = []
        return events
