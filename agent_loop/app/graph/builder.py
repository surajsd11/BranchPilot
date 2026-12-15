"""
CodeIndexBuilder: gets the repo's source out of the sandbox and into a
`CodeIndex`, at clone time and again after edits.

**Deviation from claude/code-graph-plan.md, deliberate.** The plan put
the index in a SQLite file inside the sandbox, queried by a helper script.
This builds it in the agent_loop process instead, for three concrete
reasons found while implementing:

  1. It removes the custom-E2B-template prerequisite. A sandbox-side
     indexer needs tree-sitter installed in the sandbox; every session
     would either pay that install or block on template work that can't
     be done from here.
  2. Every query becomes a local dict lookup instead of a ~200ms sandbox
     round trip. `impact_of` walks the graph repeatedly -- that's the
     query where per-hop round trips would actually hurt.
  3. It makes the whole thing unit-testable with no sandbox at all,
     which is most of why the test suite for this is real.

The cost the plan was avoiding -- per-session memory -- turned out to be
small: this repo indexes to ~860 definitions and ~3,400 references, which
is kilobytes, not megabytes. If a genuinely huge repo ever changes that,
`_MAX_INDEX_BYTES` below fails loudly rather than silently degrading.

Fetching is one round trip, not one per file: `git ls-files` (so
.gitignore is respected for free, same reasoning as tools/search.py) with
extension pathspecs, piped straight into `tar` and base64. A whole repo's
parseable source arrives gzipped in a single command.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import logging
import shlex
import tarfile

from app.graph.extract import MAX_FILE_BYTES, extract_tags, git_pathspecs, is_indexable
from app.graph.index import CodeIndex
from app.sandbox.e2b_sandbox import SandboxPort

logger = logging.getLogger(__name__)

# Ceiling on the base64 payload we're willing to pull back in one go.
# ~24MB of base64 is ~18MB gzipped, which is a very large amount of
# source. Past this we index nothing rather than pretend: a partial index
# that silently omits half the repo is worse than a clear "too big".
_MAX_INDEX_BYTES = 24_000_000
_FETCH_TIMEOUT_SECONDS = 120


class CodeIndexBuilder:
    """Owns one session's `CodeIndex` and knows how to (re)fill it."""

    def __init__(self, sandbox: SandboxPort, repo_dir: str) -> None:
        self._sandbox = sandbox
        self._repo_dir = repo_dir
        self.index = CodeIndex()
        self._ready = asyncio.Event()
        self._error: str | None = None

    def rebind_sandbox(self, sandbox: SandboxPort) -> None:
        """After crash recovery swaps the sandbox out from under us, the
        index itself is still valid (same repo, same commit) -- only the
        connection used for future refreshes changes."""
        self._sandbox = sandbox

    @property
    def error(self) -> str | None:
        return self._error

    async def wait_until_ready(self, timeout: float) -> bool:
        """Tools call this before querying. The index build runs
        concurrently with the model's first turn (see SessionWorker), so
        an early graph call may genuinely arrive first -- it waits a
        bounded time and then reports honestly rather than hanging."""
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
            return True
        except (TimeoutError, asyncio.TimeoutError):
            return False

    async def build(self) -> None:
        """Full build. Never raises: the code graph is an accelerator,
        and a session must not fail because indexing did. A failed build
        leaves an empty index plus `self._error`, which the tools surface
        to the model as an ordinary "unavailable" answer."""
        try:
            files = await self._fetch_sources()
            index = CodeIndex()
            for path, source in files.items():
                index.ingest(path, extract_tags(path, source))
            self.index = index
            self._error = None
            logger.info(
                "code index built: %d files, %d definitions", index.file_count, index.definition_count
            )
        except Exception as exc:  # noqa: BLE001 -- see docstring
            self._error = str(exc)
            logger.exception("code index build failed")
        finally:
            self._ready.set()

    async def refresh_paths(self, paths: list[str]) -> None:
        """Incremental re-index of just-changed files. Cheap enough to do
        eagerly (parsing one file is sub-millisecond); the cost here is
        the sandbox reads, which is why it's capped and why callers pass
        only paths their own tools actually touched."""
        if not self._ready.is_set():
            return  # a full build is still in flight and will pick these up anyway
        for path in paths[:50]:
            if not is_indexable(path):
                continue
            try:
                content = await self._sandbox.read_file(f"{self._repo_dir}/{path}")
            except Exception:  # noqa: BLE001 -- a deleted/unreadable file just leaves the graph
                self.index.remove(path)
                continue
            source = content.encode("utf-8", "replace")
            if len(source) > MAX_FILE_BYTES:
                self.index.remove(path)
                continue
            self.index.ingest(path, extract_tags(path, source))

    async def _fetch_sources(self) -> dict[str, bytes]:
        pathspecs = " ".join(shlex.quote(spec) for spec in git_pathspecs())
        # -z / --null so filenames with spaces survive the pipe intact.
        cmd = (
            f"git ls-files -z --cached --others --exclude-standard -- {pathspecs} "
            f"| tar czf - --null -T - 2>/dev/null | base64 -w0"
        )
        outcome = await self._sandbox.run_command(cmd, cwd=self._repo_dir, timeout=_FETCH_TIMEOUT_SECONDS)
        if outcome.exit_code != 0:
            raise RuntimeError(f"could not read repo sources (exit {outcome.exit_code}): {outcome.stderr[:200]}")
        payload = outcome.stdout.strip()
        if not payload:
            return {}
        if len(payload) > _MAX_INDEX_BYTES:
            raise RuntimeError(
                f"repo source exceeds the {_MAX_INDEX_BYTES // 1_000_000}MB index limit -- not indexing"
            )
        try:
            raw = base64.b64decode(payload)
        except binascii.Error as exc:
            raise RuntimeError(f"could not decode repo source archive: {exc}") from exc
        return _read_tar(raw)


def _read_tar(raw: bytes) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for member in archive:
            if not member.isfile() or member.size > MAX_FILE_BYTES:
                continue
            path = member.name.removeprefix("./")
            if not is_indexable(path):
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            files[path] = handle.read()
    return files
