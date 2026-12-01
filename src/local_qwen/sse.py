"""Read SSE data fields incrementally while a caller retains the original wire bytes."""


class EventData:
    def __init__(self, max_event_bytes=None):
        self.limit = max_event_bytes
        self.after_cr = False
        self.first_line = True
        self.line = bytearray()
        self.fields = []
        self.line_started = False
        self.size = 0
        self.skipping = False

    def feed(self, chunk):
        if not chunk:
            return
        if self.after_cr and chunk.startswith(b"\n"):
            chunk = chunk[1:]
        if not chunk:
            self.after_cr = False
            return
        self.after_cr = chunk.endswith(b"\r")
        lines = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        for index, part in enumerate(lines):
            ended = index < len(lines)-1
            self.line_started |= bool(part)
            self.size += len(part) + int(ended)
            if self.limit is not None and self.size > self.limit:
                self.skipping = True
                self.line.clear()
                self.fields.clear()
            if not self.skipping:
                self.line.extend(part)
            if not ended:
                continue
            if not self.line_started:
                if self.fields:
                    yield b"\n".join(self.fields)
                self.size = 0
                self.skipping = False
                self.fields.clear()
            elif not self.skipping:
                line = bytes(self.line)
                if self.first_line:
                    line = line.removeprefix(b"\xef\xbb\xbf")
                if line == b"data" or line.startswith(b"data:"):
                    self.fields.append(line[5:].removeprefix(b" "))
            self.first_line = False
            self.line_started = False
            self.line.clear()
