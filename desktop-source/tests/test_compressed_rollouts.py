import json
from pathlib import Path

import pytest
import zstandard

from codex_telegram_bridge.compressed_rollout import archive_tail
from codex_telegram_bridge.rollout_reader import RolloutError, RolloutReader
from test_rollout_continuations import TASK, OTHER, event, finished, write_log


def compress(path):
    archived = Path(str(path) + '.zst')
    archived.write_bytes(zstandard.ZstdCompressor().compress(path.read_bytes()))
    path.unlink()
    return archived


def test_compressed_registered_chat_has_public_receipts_and_final(tmp_path):
    original = write_log(tmp_path, rows=[event('task_started', 'turn'),
        event('item_completed', 'turn', item={'type': 'UserMessage', 'id': 'incoming',
              'content': [{'type': 'text', 'text': 'Telegram incoming'}]}),
        event('item_completed', 'turn', item={'type': 'AgentMessage', 'phase': 'commentary',
              'content': [{'type': 'text', 'text': 'must not forward'}]}),
        event('task_complete', 'turn', last_agent_message='Final reply')])
    archived = compress(original)
    before = archived.read_bytes()
    reader = RolloutReader(TASK, tmp_path)
    try:
        turn = reader.refresh()[-1]
        assert turn['status'] == 'completed'
        assert turn['items'][0]['content'][0]['text'] == 'Telegram incoming'
        assert turn['items'][1]['text'] == 'Final reply'
        assert 'must not forward' not in json.dumps(turn)
        assert archived.read_bytes() == before and not original.exists()
        cache = reader.path
        assert cache.stat().st_mode & 0o077 == 0
    finally:
        reader.close()
    assert not cache.exists()


def test_archive_tail_does_not_cache_entire_expanded_history(tmp_path):
    original = write_log(tmp_path, rows=[{'type': 'tool', 'text': 'x' * 20000},
                                        *finished('recent', 'Public answer')])
    archive = compress(original)
    target, cache = archive_tail(archive, tail_bytes=1024, max_line=4096)
    try:
        data = target.read_bytes()
        assert len(data) <= 1024 + 4096
        lines = [json.loads(line) for line in data.splitlines()]
        assert lines[0]['payload']['id'] == TASK
        assert lines[-1]['payload']['last_agent_message'] == 'Public answer'
        assert not any(row.get('type') == 'tool' for row in lines)
    finally:
        cache.cleanup()


def test_restored_live_copy_replaces_archive_and_keeps_prior_receipts(tmp_path, monkeypatch):
    monkeypatch.setattr(RolloutReader, 'DISCOVERY_INTERVAL', 0)
    original = write_log(tmp_path, rows=finished('old', 'Previous'))
    archive = compress(original)
    reader = RolloutReader(TASK, tmp_path)
    cache = reader.path
    original.write_bytes(zstandard.ZstdDecompressor().decompress(archive.read_bytes()))
    with original.open('a') as handle:
        for row in finished('new', 'Current'):
            handle.write(json.dumps(row) + '\n')
    turns = reader.refresh()
    assert reader.path == original
    assert [turn['turnId'] for turn in turns] == ['old', 'new']
    assert not cache.exists()
    reader.close()
    assert original.exists() and archive.exists()


def test_newer_compressed_continuation_selected_by_metadata_not_mtime(tmp_path):
    write_log(tmp_path, rows=finished('old', 'Older'))
    current = compress(write_log(tmp_path, continuation=True,
        timestamp='2026-10-22T14:22:00Z', rows=finished('current', 'Newest')))
    reader = RolloutReader(TASK, tmp_path)
    try:
        assert reader.source_path == current
        assert reader.refresh()[-1]['turnId'] == 'current'
    finally:
        reader.close()


def test_foreign_archive_and_corrupt_archive_fail_closed(tmp_path):
    archive = compress(write_log(tmp_path, identity=OTHER, rows=finished('foreign', 'Do not relay')))
    with pytest.raises(RolloutError, match='identity'):
        RolloutReader(TASK, tmp_path)
    archive.write_bytes(b'not a zstd frame')
    with pytest.raises(RolloutError, match='compressed'):
        RolloutReader(TASK, tmp_path)


def test_removed_archive_cache_is_rebuilt_without_duplicate_replies(tmp_path):
    archive = compress(write_log(tmp_path, rows=finished('turn', 'Public answer')))
    before = archive.read_bytes()
    reader = RolloutReader(TASK, tmp_path)
    try:
        expected = reader.refresh()
        old_cache = reader.path
        old_cache.unlink()
        old_cache.parent.rmdir()  # Simulate external temporary-directory cleanup.
        assert reader.refresh() == expected
        assert reader.path != old_cache and reader.path.exists()
        assert reader.refresh() == expected
        assert archive.read_bytes() == before
    finally:
        reader.close()


def test_archive_cache_removed_during_refresh_recovers_once(tmp_path, monkeypatch):
    compress(write_log(tmp_path, rows=finished('turn', 'Public answer')))
    reader = RolloutReader(TASK, tmp_path)
    original_refresh = RolloutReader._refresh_current
    removed = []

    def remove_once(current):
        if current is reader and not removed:
            removed.append(current.path)
            current.path.unlink()
        return original_refresh(current)

    monkeypatch.setattr(RolloutReader, '_refresh_current', remove_once)
    try:
        assert reader.refresh()[-1]['items'][-1]['text'] == 'Public answer'
        assert reader.path != removed[0]
    finally:
        reader.close()


def test_removed_cache_does_not_relay_stale_data_when_source_is_invalid(tmp_path):
    archive = compress(write_log(tmp_path, rows=finished('turn', 'Old answer')))
    reader = RolloutReader(TASK, tmp_path)
    try:
        reader.path.unlink()
        archive.write_bytes(b'not a zstd frame')
        with pytest.raises(RolloutError, match='compressed'):
            reader.refresh()
    finally:
        reader.close()


def test_history_expansion_recovers_removed_archive_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(RolloutReader, 'INITIAL_TAIL', 512)
    rows = [*finished('older', 'Earlier receipt'),
            {'type': 'tool', 'text': 'x' * 600},
            *finished('recent', 'Latest')]
    compress(write_log(tmp_path, rows=rows))
    reader = RolloutReader(TASK, tmp_path)
    try:
        assert [turn['turnId'] for turn in reader.refresh()] == ['recent']
        reader.path.unlink()
        assert reader.expand_history()
        assert [turn['turnId'] for turn in reader.refresh()] == ['older', 'recent']
    finally:
        reader.close()


def test_missing_live_transcript_is_not_replaced_with_stale_receipts(tmp_path):
    path = write_log(tmp_path, rows=finished('turn', 'Old answer'))
    reader = RolloutReader(TASK, tmp_path)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        reader.refresh()
