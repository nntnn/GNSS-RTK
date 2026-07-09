from __future__ import annotations


class LineFramer:
    """Frame NMEA/vendor sentences from a noisy byte stream."""

    def __init__(self, max_line_length: int):
        self.max_line_length = max_line_length
        self.buffer = bytearray()

    def feed(self, data: bytes) -> list[str]:
        lines: list[str] = []
        for byte in data:
            if byte == 10:
                self._flush(lines)
                continue
            if byte in (35, 36) and self.buffer:
                self._flush(lines)
            self.buffer.append(byte)
            if len(self.buffer) > self.max_line_length:
                self._flush(lines)
        return lines

    def flush(self) -> list[str]:
        lines: list[str] = []
        self._flush(lines)
        return lines

    def reset(self) -> None:
        self.buffer.clear()

    def _flush(self, lines: list[str]) -> None:
        raw = bytes(self.buffer).decode("ascii", errors="replace").strip("\r")
        self.buffer.clear()
        if raw:
            lines.append(raw)
