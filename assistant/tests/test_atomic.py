"""Offline checks for dqm_assistant.atomic: a reader never sees a partial file.

test_concurrent_reader_never_sees_a_partial_file is the point of the module --
it fails against Path.write_text (the previous behaviour) and passes against
atomic.write_text, so it records the bug as well as the fix. The others cover
the two details that are easy to lose in a rewrite: the temporary file lands in
the target's directory, and the mode still follows the umask.
"""

import json
import os
import threading
from pathlib import Path

import pytest

from dqm_assistant import atomic


def test_round_trip_and_replace(tmp_path):
    p = tmp_path / "x.json"
    atomic.write_text(p, '{"a": 1}')
    assert json.loads(p.read_text()) == {"a": 1}
    atomic.write_text(p, '{"a": 2}')                      # replaces, does not append
    assert json.loads(p.read_text()) == {"a": 2}
    atomic.write_bytes(tmp_path / "y.pkl", b"\x80\x04K\x01.")
    assert (tmp_path / "y.pkl").read_bytes() == b"\x80\x04K\x01."


def test_leaves_no_temporary_files(tmp_path):
    atomic.write_text(tmp_path / "x.json", "{}")
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]


def test_temp_file_is_not_picked_up_by_the_store_glob(tmp_path):
    """Store.runs() does glob("*.json") and int()s the stem, so a temporary file
    visible to that glob would raise rather than be ignored."""
    atomic.write_text(tmp_path / "125873.json", "{}")
    assert [p.stem for p in tmp_path.glob("*.json")] == ["125873"]


def test_mode_follows_the_umask_like_open_does(tmp_path):
    """A shared store has to stay group-readable: tempfile.NamedTemporaryFile
    would make this 0o600 and the rename would keep that mode."""
    plain = tmp_path / "plain.json"
    plain.write_text("{}")                                # what the code used to do
    ours = tmp_path / "ours.json"
    atomic.write_text(ours, "{}")
    assert (ours.stat().st_mode & 0o777) == (plain.stat().st_mode & 0o777)


def test_replaces_an_existing_file_that_is_not_writable_by_us(tmp_path):
    """Rename does not need write permission on the target, only on the
    directory -- so a store file written by another account is still
    replaceable, which matters for a production store plus a replay."""
    p = tmp_path / "x.json"
    atomic.write_text(p, '{"a": 1}')
    p.chmod(0o444)
    atomic.write_text(p, '{"a": 2}')
    assert json.loads(p.read_text()) == {"a": 2}


@pytest.mark.parametrize("write", [atomic.write_text])
def test_concurrent_reader_never_sees_a_partial_file(tmp_path, write):
    """One writer rewriting a file while readers parse it: every read must
    yield one of the two complete documents.

    Path.write_text truncates before writing, so the same loop with
    p.write_text raises JSONDecodeError here within a few hundred iterations.
    """
    p = tmp_path / "report.json"
    small = json.dumps({"verdict": "GOOD", "groups": []})
    large = json.dumps({"verdict": "BAD", "groups": [{"key": f"g{i}"} for i in range(400)]})
    write(p, small)

    stop = threading.Event()
    errors = []

    def writer():
        for i in range(400):
            if stop.is_set():
                return
            write(p, large if i % 2 else small)

    def reader():
        while not stop.is_set():
            try:
                text = p.read_text()
            except FileNotFoundError:          # never expected: rename is atomic
                errors.append("file vanished")
                return
            try:
                doc = json.loads(text)
            except json.JSONDecodeError:
                errors.append(f"partial read of {len(text)} bytes")
                return
            if doc["verdict"] not in ("GOOD", "BAD"):
                errors.append(f"mixed document: {doc!r}")
                return

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    writer()
    stop.set()
    for t in threads:
        t.join(timeout=10)

    assert not errors, errors[:3]


def test_failure_leaves_the_target_and_directory_untouched(tmp_path):
    p = tmp_path / "x.json"
    atomic.write_text(p, '{"a": 1}')
    with pytest.raises(TypeError):
        atomic.write_bytes(p, "not bytes")                # f.write() rejects str in "wb"
    assert json.loads(p.read_text()) == {"a": 1}          # previous contents survive
    assert [q.name for q in tmp_path.iterdir()] == ["x.json"]   # and no debris
