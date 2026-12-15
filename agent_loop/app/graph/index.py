"""
CodeIndex: the in-memory code graph built from extracted tags.

Tier 1 of claude/code-graph-plan.md -- a **file-level** reference graph
plus a ranking pass, deliberately not a symbol-resolved call graph. An
edge means "file A references a name that file B defines," which is
cheap, needs no import resolution, and is honest about what it knows.
Where a name is defined in several files the edge is split across them
rather than guessed at, and every answer that came out of a name match
rather than a unique definition says so in its output (see
`Candidate.confidence` and its use in tools/code_graph.py).

Ranking is PageRank over that file graph, which matters because the raw
graph alone answers "who references this" but not "what in this repo is
worth looking at first." Both files *and* symbols get a rank, so
`repo_map` can lead with the functions that actually hold the codebase
together instead of an alphabetical dump.

PageRank is implemented here (~20 lines of power iteration) rather than
pulled in via networkx: one dependency avoided for an algorithm whose
whole definition fits on a screen.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field

from app.graph.extract import Definition, FileTags

# A name defined in more than this many files is almost always something
# generic (`execute`, `run`, `name`) rather than a real cross-file link.
# Aider's repo map applies the same idea; the effect is to stop one
# ubiquitous method name from wiring every file to every other file.
_MAX_DEFS_FOR_EDGE = 5

# Damping and iteration count for PageRank. 0.85 is the standard damping
# factor; 30 iterations is far past convergence for graphs this size.
_DAMPING = 0.85
_ITERATIONS = 30

# Identifiers that look deliberately named (snake_case, camelCase,
# kebab-case, or simply long) carry more signal than a bare `x` or `id`.
_INTENTIONAL_NAME = re.compile(r"[_\-]|[a-z][A-Z]")


@dataclass
class Candidate:
    """One answer, with an honest label for how it was arrived at."""

    path: str
    line: int
    kind: str
    name: str
    score: float = 0.0
    # "unique-definition" -- exactly one definition of this name in the
    # repo, so the link is as good as this tier gets.
    # "name-matched" -- several definitions share the name; this is a
    # candidate, not a resolved answer, and the agent is told so.
    confidence: str = "unique-definition"


@dataclass
class FileSummary:
    path: str
    rank: float
    definition_count: int
    top_symbols: list[str] = field(default_factory=list)


class CodeIndex:
    """Holds the whole graph for one session's repo. Mutable: `ingest`
    replaces one file's tags wholesale, which is all an incremental
    re-index after an edit needs."""

    def __init__(self) -> None:
        self._defs_by_file: dict[str, list[Definition]] = {}
        self._refs_by_file: dict[str, Counter] = {}
        self._defs_by_name: dict[str, list[Definition]] = defaultdict(list)
        self._file_rank: dict[str, float] = {}
        self._symbol_rank: dict[tuple[str, str], float] = {}
        self._edges: dict[str, dict[str, float]] = {}
        self._reverse_edges: dict[str, dict[str, float]] = {}
        self._dirty = True

    # -- building ---------------------------------------------------------

    def ingest(self, path: str, tags: FileTags) -> None:
        """Add or replace one file's tags. Replacing rather than merging
        is what makes an incremental re-index after an edit correct
        without any diffing: the file's previous symbols simply cease to
        exist, including ones the edit deleted."""
        self.remove(path)
        self._defs_by_file[path] = list(tags.definitions)
        self._refs_by_file[path] = Counter(ref.name for ref in tags.references)
        for definition in tags.definitions:
            self._defs_by_name[definition.name].append(definition)
        self._dirty = True

    def remove(self, path: str) -> None:
        for definition in self._defs_by_file.pop(path, []):
            bucket = self._defs_by_name.get(definition.name)
            if not bucket:
                continue
            self._defs_by_name[definition.name] = [d for d in bucket if d.path != path]
            if not self._defs_by_name[definition.name]:
                del self._defs_by_name[definition.name]
        self._refs_by_file.pop(path, None)
        self._dirty = True

    @property
    def file_count(self) -> int:
        return len(self._defs_by_file)

    @property
    def definition_count(self) -> int:
        return sum(len(defs) for defs in self._defs_by_file.values())

    @property
    def is_empty(self) -> bool:
        return not self._defs_by_file

    # -- ranking ----------------------------------------------------------

    def _rebuild(self) -> None:
        """Edges, PageRank, symbol scores. Lazy: called from every query
        via `_ensure_fresh`, so a burst of `ingest` calls during an
        incremental refresh costs exactly one rebuild, not one per file."""
        edges: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for src, counts in self._refs_by_file.items():
            for name, count in counts.items():
                definitions = self._defs_by_name.get(name)
                if not definitions or len(definitions) > _MAX_DEFS_FOR_EDGE:
                    continue
                # sqrt, so a name called 400 times doesn't outweigh
                # everything else in the file put together.
                weight = math.sqrt(count) * (1.0 if _INTENTIONAL_NAME.search(name) or len(name) >= 8 else 0.4)
                if name.startswith("_"):
                    weight *= 0.3  # private/internal names link less meaningfully across files
                share = weight / len(definitions)
                for definition in definitions:
                    if definition.path != src:
                        edges[src][definition.path] += share

        self._edges = {src: dict(dsts) for src, dsts in edges.items()}
        reverse: dict[str, dict[str, float]] = defaultdict(dict)
        for src, dsts in self._edges.items():
            for dst, weight in dsts.items():
                reverse[dst][src] = weight
        self._reverse_edges = {dst: dict(srcs) for dst, srcs in reverse.items()}

        self._file_rank = self._pagerank()
        self._symbol_rank = {}
        global_refs: Counter = Counter()
        for counts in self._refs_by_file.values():
            global_refs.update(counts)
        for path, definitions in self._defs_by_file.items():
            base = self._file_rank.get(path, 0.0)
            for definition in definitions:
                # A symbol's importance is its file's importance lifted by
                # how often the repo actually mentions it -- so a widely
                # called helper in a central file ranks above a private
                # one-liner sitting beside it.
                refs = global_refs.get(definition.name, 0)
                self._symbol_rank[(definition.name, definition.path)] = base * (1.0 + math.sqrt(refs))
        self._dirty = False

    def _pagerank(self) -> dict[str, float]:
        nodes = list(self._defs_by_file)
        if not nodes:
            return {}
        count = len(nodes)
        rank = dict.fromkeys(nodes, 1.0 / count)
        out_weight = {src: sum(dsts.values()) for src, dsts in self._edges.items()}

        for _ in range(_ITERATIONS):
            nxt = dict.fromkeys(nodes, (1.0 - _DAMPING) / count)
            dangling = 0.0
            for node in nodes:
                total = out_weight.get(node, 0.0)
                if total <= 0:
                    # A file that references nothing anyone else defines
                    # would otherwise leak its rank out of the graph
                    # entirely; spread it evenly instead.
                    dangling += rank[node]
                    continue
                for dst, weight in self._edges[node].items():
                    if dst in nxt:
                        nxt[dst] += _DAMPING * rank[node] * (weight / total)
            if dangling:
                spread = _DAMPING * dangling / count
                for node in nodes:
                    nxt[node] += spread
            rank = nxt
        return rank

    def _ensure_fresh(self) -> None:
        if self._dirty:
            self._rebuild()

    # -- queries ----------------------------------------------------------

    def _confidence_for(self, name: str) -> str:
        return "unique-definition" if len(self._defs_by_name.get(name, [])) == 1 else "name-matched"

    def find_symbol(self, name: str, kind: str | None = None, limit: int = 20) -> list[Candidate]:
        """Exact name match first; only if nothing matches exactly does
        this fall back to substring matching, so a precise question gets
        a precise answer rather than a pile of near-misses."""
        self._ensure_fresh()
        matches = list(self._defs_by_name.get(name, []))
        if not matches:
            lowered = name.lower()
            matches = [
                definition
                for candidates in self._defs_by_name.values()
                for definition in candidates
                if lowered in definition.name.lower()
            ]
        if kind:
            matches = [definition for definition in matches if definition.kind == kind]
        results = [
            Candidate(
                path=definition.path,
                line=definition.line,
                kind=definition.kind,
                name=definition.name,
                score=self._symbol_rank.get((definition.name, definition.path), 0.0),
                confidence=self._confidence_for(definition.name),
            )
            for definition in matches
        ]
        results.sort(key=lambda c: c.score, reverse=True)
        return results[:limit]

    def find_callers(self, name: str, limit: int = 30) -> tuple[list[Candidate], str]:
        """Files referencing `name`, ranked. Returns the confidence label
        alongside, because "who calls this" is exactly the question where
        an unqualified answer would be misleading if the name isn't
        unique."""
        self._ensure_fresh()
        definition_paths = {definition.path for definition in self._defs_by_name.get(name, [])}
        results = []
        for path, counts in self._refs_by_file.items():
            count = counts.get(name, 0)
            if not count or path in definition_paths:
                continue
            results.append(
                Candidate(
                    path=path,
                    line=0,
                    kind="reference",
                    name=name,
                    score=self._file_rank.get(path, 0.0) * math.sqrt(count),
                    confidence=self._confidence_for(name),
                )
            )
        results.sort(key=lambda c: c.score, reverse=True)
        return results[:limit], self._confidence_for(name)

    def reference_lines(self, name: str, path: str) -> int:
        return self._refs_by_file.get(path, Counter()).get(name, 0)

    def impact_of_file(self, path: str, max_depth: int = 3, limit: int = 40) -> list[tuple[str, int]]:
        """Transitive dependents: who breaks if `path` changes.

        Walks the *reverse* edges breadth-first, so depth 1 is the files
        that directly reference something this file defines, depth 2 is
        their dependents, and so on. Depth is reported per file because
        "directly uses this" and "three hops away" are very different
        risks and collapsing them would be dishonest.
        """
        self._ensure_fresh()
        if path not in self._defs_by_file:
            return []
        seen = {path: 0}
        queue = deque([(path, 0)])
        out: list[tuple[str, int]] = []
        while queue:
            current, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for dependent in sorted(
                self._reverse_edges.get(current, {}),
                key=lambda p: self._reverse_edges[current][p],
                reverse=True,
            ):
                if dependent in seen:
                    continue
                seen[dependent] = depth + 1
                out.append((dependent, depth + 1))
                queue.append((dependent, depth + 1))
        out.sort(key=lambda item: (item[1], -self._file_rank.get(item[0], 0.0)))
        return out[:limit]

    def file_outline(self, path: str) -> list[Definition]:
        self._ensure_fresh()
        return sorted(self._defs_by_file.get(path, []), key=lambda d: d.line)

    def known_paths(self) -> list[str]:
        return sorted(self._defs_by_file)

    def repo_map(self, limit: int = 25, symbols_per_file: int = 5) -> list[FileSummary]:
        self._ensure_fresh()
        ranked = sorted(self._defs_by_file, key=lambda p: self._file_rank.get(p, 0.0), reverse=True)
        summaries = []
        for path in ranked[:limit]:
            definitions = sorted(
                self._defs_by_file[path],
                key=lambda d: self._symbol_rank.get((d.name, d.path), 0.0),
                reverse=True,
            )
            # Deduplicate by name: a file with six classes that each define
            # `execute` would otherwise spend its whole summary line
            # printing "execute" six times, which tells the reader nothing.
            seen: set[str] = set()
            top: list[str] = []
            for definition in definitions:
                if definition.name in seen:
                    continue
                seen.add(definition.name)
                top.append(f"{definition.kind[:1]}:{definition.name}")
                if len(top) >= symbols_per_file:
                    break
            summaries.append(
                FileSummary(
                    path=path,
                    rank=self._file_rank.get(path, 0.0),
                    definition_count=len(self._defs_by_file[path]),
                    top_symbols=top,
                )
            )
        return summaries

    def top_symbols(self, limit: int = 20) -> list[Candidate]:
        self._ensure_fresh()
        ranked = sorted(self._symbol_rank.items(), key=lambda item: item[1], reverse=True)
        out = []
        for (name, path), score in ranked[:limit]:
            definition = next(
                (d for d in self._defs_by_file.get(path, []) if d.name == name),
                None,
            )
            if definition is None:
                continue
            out.append(
                Candidate(
                    path=path,
                    line=definition.line,
                    kind=definition.kind,
                    name=name,
                    score=score,
                    confidence=self._confidence_for(name),
                )
            )
        return out
