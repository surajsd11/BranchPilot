"""Tests for the tier-1 code graph (claude/code-graph-plan.md).

Everything here runs against in-memory sources -- no sandbox, no E2B, no
network -- which is most of the reason the index is built in-process
rather than sandbox-side (see graph/builder.py's deviation note).
"""

import io
import tarfile

import pytest

from app.graph.builder import CodeIndexBuilder, _read_tar
from app.graph.extract import extract_tags, is_indexable, language_for_path
from app.graph.index import CodeIndex

# The regression case from claude/code-graph-plan.md: a naive
# captures()-plus-byte-range pairing reports `truncate_for_model` as
# *defined* in the file that merely calls it. It is defined in base.py.
BASE_PY = b'''
def truncate_for_model(text: str) -> str:
    return text[:10]


class Tool:
    def execute(self):
        return None
'''

SEARCH_PY = b'''
from app.tools.base import truncate_for_model


class GrepTool(Tool):
    def execute(self):
        content = "x"
        return truncate_for_model(content)
'''


def _index(files: dict[str, bytes]) -> CodeIndex:
    index = CodeIndex()
    for path, source in files.items():
        index.ingest(path, extract_tags(path, source))
    return index


class TestExtraction:
    def test_definition_is_attributed_to_the_defining_file_not_the_calling_one(self):
        """The exact bug the plan doc records finding by hand."""
        tags = extract_tags("base.py", BASE_PY)
        assert "truncate_for_model" in {d.name for d in tags.definitions}

        caller = extract_tags("search.py", SEARCH_PY)
        assert "truncate_for_model" not in {d.name for d in caller.definitions}
        assert "truncate_for_model" in {r.name for r in caller.references}

    def test_definition_kinds_and_lines(self):
        tags = extract_tags("base.py", BASE_PY)
        by_name = {d.name: d for d in tags.definitions}
        assert by_name["truncate_for_model"].kind == "function"
        assert by_name["Tool"].kind == "class"
        # 1-based, matching every other file:line surface in the codebase
        assert by_name["truncate_for_model"].line == 2

    def test_unparseable_file_yields_no_tags_instead_of_raising(self):
        tags = extract_tags("broken.py", b"def (((( :::")
        assert isinstance(tags.definitions, list)

    def test_unknown_language_is_skipped(self):
        assert language_for_path("notes.md") is None
        assert not is_indexable("notes.md")
        assert extract_tags("notes.md", b"# hello").definitions == []

    def test_oversized_file_is_skipped(self):
        huge = b"def f():\n    pass\n" * 100_000
        assert extract_tags("huge.py", huge).definitions == []

    def test_typescript_is_supported(self):
        tags = extract_tags(
            "a.ts", b"export function hello(name: string) { return name; }\nhello('x');\n"
        )
        assert "hello" in {d.name for d in tags.definitions}


class TestIndexQueries:
    @pytest.fixture
    def index(self):
        return _index({"base.py": BASE_PY, "search.py": SEARCH_PY})

    def test_find_symbol_returns_the_definition_site(self, index):
        results = index.find_symbol("truncate_for_model")
        assert [r.path for r in results] == ["base.py"]
        assert results[0].confidence == "unique-definition"

    def test_find_callers_excludes_the_defining_file(self, index):
        callers, confidence = index.find_callers("truncate_for_model")
        assert [c.path for c in callers] == ["search.py"]
        assert confidence == "unique-definition"

    def test_name_defined_twice_is_labelled_name_matched(self):
        index = _index({"a.py": b"def save():\n    pass\n", "b.py": b"def save():\n    pass\n"})
        results = index.find_symbol("save")
        assert len(results) == 2
        assert all(r.confidence == "name-matched" for r in results)

    def test_impact_of_finds_direct_dependents(self, index):
        assert index.impact_of_file("base.py") == [("search.py", 1)]

    def test_impact_of_is_transitive_with_hop_counts(self):
        index = _index({
            "core.py": b"def kernel_routine():\n    pass\n",
            "middle.py": b"from core import kernel_routine\ndef middle_helper():\n    kernel_routine()\n",
            "top.py": b"from middle import middle_helper\ndef top():\n    middle_helper()\n",
        })
        impact = dict(index.impact_of_file("core.py"))
        assert impact["middle.py"] == 1
        assert impact["top.py"] == 2

    def test_impact_of_respects_max_depth(self):
        index = _index({
            "core.py": b"def kernel_routine():\n    pass\n",
            "middle.py": b"from core import kernel_routine\ndef middle_helper():\n    kernel_routine()\n",
            "top.py": b"from middle import middle_helper\ndef top():\n    middle_helper()\n",
        })
        assert dict(index.impact_of_file("core.py", max_depth=1)) == {"middle.py": 1}

    def test_leaf_file_has_no_dependents(self, index):
        assert index.impact_of_file("search.py") == []

    def test_file_outline_is_ordered_by_line(self, index):
        outline = index.file_outline("base.py")
        assert [d.name for d in outline] == ["truncate_for_model", "Tool", "execute"]

    def test_repo_map_ranks_the_depended_on_file_first(self, index):
        summaries = index.repo_map()
        assert summaries[0].path == "base.py"
        assert summaries[0].rank > summaries[-1].rank

    def test_ranks_are_a_real_distribution_not_all_equal(self):
        index = _index({
            "hub.py": b"def hub_function():\n    pass\n",
            "a.py": b"from hub import hub_function\ndef a():\n    hub_function()\n",
            "b.py": b"from hub import hub_function\ndef b():\n    hub_function()\n",
            "lonely.py": b"def lonely_thing():\n    pass\n",
        })
        ranked = [s.path for s in index.repo_map()]
        assert ranked[0] == "hub.py"
        assert ranked.index("hub.py") < ranked.index("lonely.py")

    def test_top_symbols_prefers_widely_referenced_ones(self, index):
        names = [c.name for c in index.top_symbols()]
        assert "truncate_for_model" in names


class TestIncrementalUpdate:
    def test_ingest_replaces_rather_than_merges(self):
        index = CodeIndex()
        index.ingest("a.py", extract_tags("a.py", b"def gone():\n    pass\n"))
        assert index.find_symbol("gone")
        index.ingest("a.py", extract_tags("a.py", b"def arrived():\n    pass\n"))
        assert not [r for r in index.find_symbol("gone") if r.name == "gone"]
        assert index.find_symbol("arrived")

    def test_remove_drops_the_file_from_every_structure(self):
        index = _index({"base.py": BASE_PY, "search.py": SEARCH_PY})
        index.remove("base.py")
        assert index.find_symbol("truncate_for_model") == []
        assert index.file_outline("base.py") == []
        assert "base.py" not in index.known_paths()

    def test_empty_index_answers_without_raising(self):
        index = CodeIndex()
        assert index.is_empty
        assert index.repo_map() == []
        assert index.find_symbol("anything") == []
        assert index.impact_of_file("nothing.py") == []


class TestArchiveReading:
    def _tar(self, files: dict[str, bytes]) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def test_reads_source_files_and_skips_unparseable_ones(self):
        files = _read_tar(self._tar({"./a.py": b"def f():\n    pass\n", "./README.md": b"# hi"}))
        assert set(files) == {"a.py"}

    def test_leading_dot_slash_is_stripped(self):
        assert "pkg/mod.py" in _read_tar(self._tar({"./pkg/mod.py": b"x = 1\n"}))


class _FakeOutcome:
    def __init__(self, stdout="", stderr="", exit_code=0):
        self.stdout, self.stderr, self.exit_code = stdout, stderr, exit_code


class _FakeSandbox:
    def __init__(self, outcome=None, files=None):
        self._outcome = outcome or _FakeOutcome()
        self._files = files or {}
        self.commands = []

    async def run_command(self, cmd, *, cwd=None, timeout=None, **kwargs):
        self.commands.append(cmd)
        return self._outcome

    async def read_file(self, path):
        return self._files[path]


class TestBuilder:
    @pytest.mark.asyncio
    async def test_build_failure_never_raises_and_is_reported(self):
        builder = CodeIndexBuilder(_FakeSandbox(_FakeOutcome(stderr="boom", exit_code=1)), "/repo")
        await builder.build()
        assert builder.error is not None
        assert builder.index.is_empty
        # Ready is still set: tools must get a clear answer, not a hang.
        assert await builder.wait_until_ready(0.1)

    @pytest.mark.asyncio
    async def test_build_uses_gitignore_aware_listing(self):
        sandbox = _FakeSandbox()
        builder = CodeIndexBuilder(sandbox, "/repo")
        await builder.build()
        assert "git ls-files" in sandbox.commands[0]
        assert "--exclude-standard" in sandbox.commands[0]

    @pytest.mark.asyncio
    async def test_refresh_reindexes_one_file(self):
        sandbox = _FakeSandbox(files={"/repo/a.py": "def after():\n    pass\n"})
        builder = CodeIndexBuilder(sandbox, "/repo")
        await builder.build()  # empty, but marks ready
        builder.index.ingest("a.py", extract_tags("a.py", b"def before():\n    pass\n"))
        await builder.refresh_paths(["a.py"])
        assert builder.index.find_symbol("after")
        assert not builder.index.find_symbol("before")

    @pytest.mark.asyncio
    async def test_refresh_skips_non_source_files(self):
        sandbox = _FakeSandbox(files={})
        builder = CodeIndexBuilder(sandbox, "/repo")
        await builder.build()
        await builder.refresh_paths(["README.md"])  # must not raise on a missing read


class TestRepoMapPresentation:
    def test_top_symbols_are_deduplicated_by_name(self):
        """A file whose classes each define `execute` must not spend its
        whole summary line printing "execute" repeatedly."""
        source = b"""
class A:
    def execute(self):
        pass


class B:
    def execute(self):
        pass


def distinct_helper():
    pass
"""
        index = _index({"tools.py": source})
        top = index.repo_map()[0].top_symbols
        assert len(top) == len(set(top))
        assert any("distinct_helper" in entry for entry in top)


# ---------------------------------------------------------------------------
# The tools themselves -- the layer the model actually talks to. Separate
# from the index tests above because what matters here is the *contract*:
# an unavailable index must read as an ordinary answer the model can route
# around, and an approximate answer must say that it is approximate.
# ---------------------------------------------------------------------------

from app.tools.code_graph import (  # noqa: E402
    FileOutlineTool,
    FindCallersTool,
    FindSymbolTool,
    ImpactOfTool,
    RepoMapTool,
)


class _ReadyBuilder:
    """A builder that is already finished, wrapping a prebuilt index."""

    def __init__(self, index, error=None):
        self.index = index
        self.error = error

    async def wait_until_ready(self, timeout):
        return True


class _NeverReadyBuilder:
    index = None
    error = None

    async def wait_until_ready(self, timeout):
        return False


class _Ctx:
    def __init__(self, builder):
        self.code_index = builder
        self.session_id = "s1"


def _ctx(files=None):
    return _Ctx(_ReadyBuilder(_index(files or {"base.py": BASE_PY, "search.py": SEARCH_PY})))


class TestGraphTools:
    @pytest.mark.asyncio
    async def test_find_symbol_reports_the_defining_file(self):
        result = await FindSymbolTool().execute("t", {"name": "truncate_for_model"}, _ctx())
        assert "base.py:2" in result.content
        assert result.is_error is False

    @pytest.mark.asyncio
    async def test_find_symbol_says_so_when_it_finds_nothing(self):
        result = await FindSymbolTool().execute("t", {"name": "no_such_symbol_xyz"}, _ctx())
        assert "no definition found" in result.content
        # Not an error: "it isn't here" is a real answer, and flagging it
        # as a failure would push the circuit breaker toward tripping on
        # perfectly normal exploration.
        assert result.is_error is False

    @pytest.mark.asyncio
    async def test_ambiguous_symbol_is_labelled_as_name_matched(self):
        ctx = _ctx({"a.py": b"def save():\n    pass\n", "b.py": b"def save():\n    pass\n"})
        result = await FindSymbolTool().execute("t", {"name": "save"}, ctx)
        assert "name-matched candidates" in result.content

    @pytest.mark.asyncio
    async def test_unique_symbol_carries_no_hedging_note(self):
        result = await FindSymbolTool().execute("t", {"name": "truncate_for_model"}, _ctx())
        assert "name-matched" not in result.content

    @pytest.mark.asyncio
    async def test_find_callers_lists_the_calling_file(self):
        result = await FindCallersTool().execute("t", {"name": "truncate_for_model"}, _ctx())
        assert "search.py" in result.content

    @pytest.mark.asyncio
    async def test_impact_of_warns_that_it_is_static_only(self):
        result = await ImpactOfTool().execute("t", {"path": "base.py"}, _ctx())
        assert "search.py" in result.content
        assert "Dynamic dispatch" in result.content

    @pytest.mark.asyncio
    async def test_impact_of_unknown_path_is_an_error(self):
        result = await ImpactOfTool().execute("t", {"path": "nope.py"}, _ctx())
        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_impact_of_self_contained_file_says_so(self):
        result = await ImpactOfTool().execute("t", {"path": "search.py"}, _ctx())
        assert "self-contained" in result.content
        assert result.is_error is False

    @pytest.mark.asyncio
    async def test_file_outline_lists_definitions_with_lines(self):
        result = await FileOutlineTool().execute("t", {"path": "base.py"}, _ctx())
        assert "truncate_for_model" in result.content
        assert "class Tool" in result.content

    @pytest.mark.asyncio
    async def test_repo_map_reports_totals_and_ranking(self):
        result = await RepoMapTool().execute("t", {}, _ctx())
        assert "2 indexed files" in result.content
        assert "Most central files" in result.content

    @pytest.mark.asyncio
    async def test_leading_dot_slash_in_a_path_is_tolerated(self):
        result = await FileOutlineTool().execute("t", {"path": "./base.py"}, _ctx())
        assert "truncate_for_model" in result.content


class TestGraphToolsWhenUnavailable:
    """Every one of these must be a normal answer, never a tool error --
    an unavailable index means "fall back to grep", not "something broke"."""

    @pytest.mark.asyncio
    async def test_still_building_tells_the_model_to_retry_or_use_grep(self):
        result = await RepoMapTool().execute("t", {}, _Ctx(_NeverReadyBuilder()))
        assert "still building" in result.content
        assert result.is_error is False

    @pytest.mark.asyncio
    async def test_failed_build_points_at_grep(self):
        result = await FindSymbolTool().execute(
            "t", {"name": "x"}, _Ctx(_ReadyBuilder(CodeIndex(), error="tar exploded"))
        )
        assert "could not be built" in result.content
        assert "grep" in result.content
        assert result.is_error is False

    @pytest.mark.asyncio
    async def test_empty_index_points_at_grep(self):
        result = await FindSymbolTool().execute("t", {"name": "x"}, _Ctx(_ReadyBuilder(CodeIndex())))
        assert "empty" in result.content

    @pytest.mark.asyncio
    async def test_no_index_at_all_is_handled(self):
        """ToolContext.code_index defaults to None -- the verifier's own
        context and every existing test fake construct one that way."""
        result = await RepoMapTool().execute("t", {}, _Ctx(None))
        assert "not available" in result.content
        assert result.is_error is False
