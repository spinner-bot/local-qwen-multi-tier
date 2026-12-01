"""Read SSE data fields incrementally while a caller retains the original wire bytes."""


class EventData:
    def __init__(self):
        self.after_cr = False
        self.first_line = True
        self.line = bytearray()
        self.fields = []

    def feed(self, chunk):
        if not chunk:
            return
        if self.after_cr and chunk.startswith(b"\n"):
            chunk = chunk[1:]
        self.after_cr = chunk.endswith(b"\r")
        lines = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        for index, part in enumerate(lines):
            self.line.extend(part)
            if index == len(lines)-1:
                continue
            if self.line:
                line = bytes(self.line)
                if self.first_line:
                    line = line.removeprefix(b"\xef\xbb\xbf")
                if line == b"data" or line.startswith(b"data:"):
                    self.fields.append(line[5:].removeprefix(b" "))
            elif self.fields:
                yield b"\n".join(self.fields)
                self.fields.clear()
            self.first_line = False
            self.line.clear()
