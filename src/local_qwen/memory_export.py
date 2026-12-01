"""Encode the authenticated workspace's explicit memories as a portable UTF-8 file."""
import json


def write_memories(output, rows):
    output.write(b'{"format":"local-qwen-memories","schema_version":1,"memories":[')
    for index, row in enumerate(rows):
        if index:
            output.write(b",")
        output.write(b"\n")
        output.write(json.dumps(row, ensure_ascii=False).encode("utf-8"))
    output.write(b"]}\n")
