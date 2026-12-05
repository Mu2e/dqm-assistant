"""Replace a file in one step, so a reader never sees a half-written one.

Both of this package's caches are plain files rewritten in place -- store.py's
JSON findings and reports, histsource.py's pickled histograms -- and
`write_text` / `write_bytes` truncate the target before writing it. A reader
that opens one inside that window gets an empty or partial file: json.loads
raises, pickle.loads raises, and for the pickles the entry stays broken until
something re-reads the ROOT files to rebuild it.

Under the stdio server that window was narrow, because one process served one
user. Under the HTTP server it is not:

  * the MCP SDK runs tool functions in worker threads (func_metadata.py calls
    anyio.to_thread.run_sync), so several assessments run at once, each taking
    minutes and writing the assessed run plus up to history_runs refreshed
    neighbours -- around eleven files;
  * `python -m dqm_assistant ... replay <runs>` rewrites those same files from
    a second process while the server is serving reads of them.

Writing a temporary file and renaming it over the target closes the window for
both at once: os.replace is atomic, so a reader sees either the whole old file
or the whole new one, and that holds between processes, where a lock in one of
them would not.

Two details are easy to get wrong and both matter here:

  * The temporary file is created in the TARGET's directory, not /tmp. Rename
    is only atomic within a filesystem, and a store on scratch or /exp is
    rarely on the same one as /tmp.
  * It is created with os.open(..., 0o666) so the process umask applies, just
    as it does to open(). tempfile.NamedTemporaryFile would create it 0o600
    and the rename would carry that mode onto the store file -- silently
    leaving a shared store readable only by the account that last wrote each
    file.

The temporary name begins with a dot and ends in .tmp, so it matches neither
`*.json` (Store.runs globs that and int()s the stem) nor a cache lookup.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Union

StrPath = Union[str, "os.PathLike[str]"]


def _replace(path: StrPath, data: bytes) -> None:
    target = Path(path)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            # Durability as well as atomicity: without this a crash can leave
            # the rename visible with the data still in the page cache, i.e. a
            # zero-length file -- the very state this exists to avoid. Cheap
            # next to the minutes that produced the data.
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        # Leave no debris on failure; the target keeps its previous contents.
        Path(tmp).unlink(missing_ok=True)
        raise


def write_text(path: StrPath, text: str, encoding: str = "utf-8") -> None:
    """Replace `path` with `text`. Atomic for any concurrent reader."""
    _replace(path, text.encode(encoding))


def write_bytes(path: StrPath, data: bytes) -> None:
    """Replace `path` with `data`. Atomic for any concurrent reader."""
    _replace(path, data)
