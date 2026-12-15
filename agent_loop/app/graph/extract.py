"""
Tag extraction: source bytes -> definitions + references, via each
tree-sitter grammar's own `tags.scm` query.

The key thing this file does *not* do is implement per-language
extraction rules. Tree-sitter grammars ship a `tags.scm` query written
for exactly this purpose (code-navigation tagging), and
`tree_sitter_language_pack.get_tags_query(lang)` hands it over, so adding
a language is one line in `_LANGUAGE_BY_SUFFIX` rather than a new parser
module. See claude/code-graph-plan.md for the measurement that motivated
this route: extraction is effectively free, resolution is the real work.

**Use `matches()`, never `captures()`.** A tags query pairs a
`@definition.function` capture with a sibling `@name` capture *within one
match*, and `captures()` throws that grouping away -- it returns every
`@name` in the file in one flat bucket. Pairing them back up by byte
range is the obvious-looking fix and it is wrong: while writing this,
that approach reported `truncate_for_model` as being *defined* in
`tools/search.py`, when search.py only calls it (it's defined in
`tools/base.py`). `matches()` keeps each pattern's captures together, so
the pairing is exact by construction rather than reconstructed. There is
a regression test for precisely that case.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import PurePosixPath

logger = logging.getLogger(__name__)

# Extension -> tree-sitter language name. Deliberately a small, explicit
# set rather than "everything the language pack supports": every entry
# here is a language whose tags query we've actually looked at. Widening
# it is a one-line change, but it should be a deliberate one.
_LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".php": "php",
}

# Skip anything this large: a minified bundle or a vendored blob is
# nearly all noise, parses slowly, and would swamp the reference counts
# with names nobody wrote by hand.
MAX_FILE_BYTES = 512_000


@dataclass(frozen=True)
class Definition:
    name: str
    kind: str  # "function" | "class" | "method" | "interface" | "constant" | ...
    path: str
    line: int  # 1-based, matching every other file:line surface in this codebase


@dataclass(frozen=True)
class Reference:
    name: str
    path: str
    line: int


@dataclass
class FileTags:
    definitions: list[Definition] = field(default_factory=list)
    references: list[Reference] = field(default_factory=list)


def language_for_path(path: str) -> str | None:
    return _LANGUAGE_BY_SUFFIX.get(PurePosixPath(path).suffix.lower())


def is_indexable(path: str) -> bool:
    return language_for_path(path) is not None


# Pathspecs handed to `git ls-files` so the sandbox only ever tars up
# files we can actually parse -- derived from the table above rather than
# written out twice, so the two can't drift.
def git_pathspecs() -> list[str]:
    return [f"*{suffix}" for suffix in sorted(_LANGUAGE_BY_SUFFIX)]


_cache: dict[str, tuple[object, object]] = {}


def _parser_and_query(language: str):
    """One compiled parser + query per language, reused for every file.

    Compiling the query per file instead of once is a real and easily
    missed cost, not a micro-optimization: measured while planning this,
    it was the difference between ~27 files/s and ~2,400 files/s over
    this repo.
    """
    if language not in _cache:
        from tree_sitter import Query
        from tree_sitter_language_pack import get_language, get_parser

        _cache[language] = (get_parser(language), Query(get_language(language), get_tags_source(language)))
    return _cache[language]


# TypeScript's own tags.scm covers only TS-specific declarations
# (`function_signature`, `interface_declaration`, type aliases, enums) --
# it deliberately omits `function_declaration`, `class_declaration` and
# `call`, because upstream expects it to be *concatenated* with the
# JavaScript query rather than used alone. Discovered by a failing test,
# not by reading docs: a plain `export function hello() {}` in a .ts file
# produced zero definitions. The TS grammar is a superset of JS, so the
# JavaScript patterns match TS trees directly (verified for both
# `typescript` and `tsx`).
_TAGS_SUPPLEMENT = {"typescript": "javascript", "tsx": "javascript"}


def get_tags_source(language: str) -> str:
    from tree_sitter_language_pack import get_tags_query

    supplement = _TAGS_SUPPLEMENT.get(language)
    if supplement is None:
        return get_tags_query(language)
    return get_tags_query(supplement) + "\n" + get_tags_query(language)


def _iter_matches(query, root):
    """Bridges the two py-tree-sitter API generations.

    0.24+ moved match/capture execution off `Query` and onto a separate
    `QueryCursor`. Both shapes return the same `(pattern_index, captures)`
    pairs, so supporting each is a two-line fallback rather than pinning
    the whole service to one SDK generation.
    """
    try:
        from tree_sitter import QueryCursor

        return QueryCursor(query).matches(root)
    except ImportError:
        return query.matches(root)


def extract_tags(path: str, source: bytes) -> FileTags:
    """Parse one file. Never raises: a grammar that chokes on a file
    yields no tags for it rather than failing the whole index build --
    one unparseable file must not cost the agent its entire code graph."""
    tags = FileTags()
    language = language_for_path(path)
    if language is None or len(source) > MAX_FILE_BYTES:
        return tags

    try:
        parser, query = _parser_and_query(language)
        tree = parser.parse(source)
        matches = _iter_matches(query, tree.root_node)
    except Exception:  # noqa: BLE001 -- see docstring: one bad file must not fail the build
        logger.debug("tag extraction failed for %s", path, exc_info=True)
        return tags

    for _pattern_index, captures in matches:
        # `@name` lives in the same match as the `@definition.*` /
        # `@reference.*` capture it belongs to -- that co-occurrence is
        # the whole reason this uses matches() (module docstring).
        name_nodes = captures.get("name")
        if not name_nodes:
            continue
        name_node = name_nodes[0]
        try:
            name = name_node.text.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 -- defensive: a node whose bytes aren't text is not a symbol
            continue
        if not name:
            continue
        line = name_node.start_point[0] + 1

        for capture_name in captures:
            if capture_name.startswith("definition."):
                tags.definitions.append(
                    Definition(name=name, kind=capture_name.split(".", 1)[1], path=path, line=line)
                )
            elif capture_name.startswith("reference."):
                tags.references.append(Reference(name=name, path=path, line=line))

    return tags
