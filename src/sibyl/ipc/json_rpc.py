"""Deadline-bound JSON-line replies for the synchronous R and OCaml clients."""

from __future__ import annotations

import json
import os
import select
import time
from typing import IO, Any


def read_json_response(
    stream: IO[str],
    *,
    request_id: int,
    timeout: float,
    max_preamble_lines: int = 0,
) -> dict[str, Any]:
    """Read one correlated reply within a single deadline, including any preamble.

    ``select`` followed by ``TextIO.readline`` does not bound a line read: a
    worker can make the descriptor ready with one byte and then never finish
    the line. Read only currently available bytes from the descriptor instead.
    These clients exclusively own the read stream under their request lock;
    they must not mix this reader with buffered ``stream.read*`` calls.

    Transport failures raise ``OSError``/``ValueError`` so the caller discards
    the worker or socket before another request. R alone permits a bounded
    non-JSON activation banner. Every line shares the same monotonic deadline.
    """
    deadline = time.monotonic() + timeout
    pending = bytearray()
    skipped = 0
    while True:
        if b"\n" in pending:
            line, _, remainder = pending.partition(b"\n")
            pending = bytearray(remainder)
            line = line.strip()
            if not line.startswith(b"{") and skipped < max_preamble_lines:
                skipped += 1
                continue
            response = json.loads(line)
            if not isinstance(response, dict):
                raise ValueError("JSON-RPC response must be an object")
            response_id = response.get("id")
            if type(response_id) is not int or response_id != request_id:
                raise ValueError(
                    f"JSON-RPC response id mismatch: expected {request_id}, got {response_id!r}"
                )
            return response

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"JSON-RPC response timed out after {timeout}s")
        ready, _, _ = select.select([stream], [], [], remaining)
        if not ready:
            raise TimeoutError(f"JSON-RPC response timed out after {timeout}s")
        chunk = os.read(stream.fileno(), 65536)
        if not chunk:
            raise ConnectionError("JSON-RPC worker closed the response stream")
        pending.extend(chunk)
