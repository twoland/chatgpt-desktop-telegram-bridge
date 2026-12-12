"""Read static Codex archives without expanding entire chats onto disk."""
from collections import deque
from contextlib import contextmanager
from pathlib import Path
import io
import tempfile

import zstandard


@contextmanager
def open_rollout(path):
    if path.suffix == '.zst':
        with zstandard.open(path, 'rb') as raw:
            with io.BufferedReader(raw) as handle:
                yield handle
    else:
        with path.open('rb') as handle:
            yield handle


def archive_tail(path, *, tail_bytes, max_line, max_expanded_bytes=8 * 1024**3):
    """Keep metadata and a bounded, line-aligned tail in an owned private cache."""
    cache = tempfile.TemporaryDirectory(prefix='telegram-rollout-')
    target = Path(cache.name) / 'tail.jsonl'
    try:
        with open_rollout(path) as source:
            header = source.readline(max_line)
            if not header.endswith(b'\n'):
                raise ValueError('Invalid compressed transcript metadata')
            chunks = deque()
            retained = total = 0
            while True:
                block = source.read(min(1024 * 1024, tail_bytes))
                if not block:
                    break
                total += len(block)
                if total > max_expanded_bytes:
                    raise ValueError('Compressed transcript exceeds the supported expanded size')
                chunks.append(block)
                retained += len(block)
                while retained > tail_bytes:
                    overflow = retained - tail_bytes
                    if len(chunks[0]) <= overflow:
                        retained -= len(chunks.popleft())
                    else:
                        chunks[0] = chunks[0][overflow:]
                        retained -= overflow
            tail = b''.join(chunks)
            if total > tail_bytes:
                # The retained window may begin inside a tool result or JSON line.
                tail = tail.partition(b'\n')[2]
            with target.open('wb') as output:
                output.write(header)
                output.write(tail)
            target.chmod(0o600)
        return target, cache
    except BaseException:
        cache.cleanup()
        raise
