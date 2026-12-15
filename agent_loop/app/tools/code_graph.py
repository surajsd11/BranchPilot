"""
Code graph tool group (claude/code-graph-plan.md, tier 1).

Five structural-navigation tools over the session's `CodeIndex`. These
exist because `grep`/`glob_files` are string matching -- they can tell
the model *where a word appears*, never *what defines it* or *what breaks
if it changes*. `impact_of` in particular answers a question the agent
previously had no way to ask at all.

Every answer that came from a non-unique name says so, in the output the
model reads. That labelling is not decoration: this tier resolves by name
within a file-level graph, so "who calls `execute`" is genuinely a list
of candidates rather than a resolved answer, and an agent told the
difference will go and verify while an agent told nothing will not.
"""

from app.graph.index import CodeIndex
from app.tools.base import Tool, ToolContext, ToolResult, truncate_for_model

# How long a graph tool waits for a still-building index before answering
# "not ready". The build is kicked off at clone time and takes well under
# a second for a normal repo, so this only ever matters for the first
# call on a very large one.
_INDEX_WAIT_SECONDS = 20.0

_NOT_READY = (
    "the code index is still building -- retry in a moment, or use grep/glob_files for now"
)


async def _index_for(context: ToolContext) -> CodeIndex | str:
    """Returns the index, or a human-readable reason it isn't usable.

    Deliberately returns a message rather than raising: an unavailable
    index is a normal condition the model should route around (fall back
    to grep), not a tool error worth counting toward the circuit
    breaker's consecutive-failure budget.
    """
    builder = context.code_index
    if builder is None:
        return "the code graph is not available for this session"
    if not await builder.wait_until_ready(_INDEX_WAIT_SECONDS):
        return _NOT_READY
    if builder.error:
        return f"the code index could not be built ({builder.error}) -- use grep/glob_files instead"
    if builder.index.is_empty:
        return "the code index is empty -- no files in a language it can parse. Use grep/glob_files instead"
    return builder.index


def _confidence_note(confidence: str) -> str:
    if confidence == "unique-definition":
        return ""
    return (
        "\n\nNote: this name is defined in more than one place, so these are name-matched "
        "candidates, not a resolved answer -- confirm before relying on it."
    )


class RepoMapTool(Tool):
    name = "repo_map"
    description = (
        "Get a ranked structural map of the repository: the most important files, what each defines, "
        "and the most referenced symbols overall. Ranking is PageRank over the file reference graph, so "
        "the top entries are what the codebase actually hangs together on. Use this FIRST on an "
        "unfamiliar repo, before grepping around to work out the layout."
    )
    parameters = {
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "description": "How many files to list (default 25)"},
        },
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        index = await _index_for(context)
        if isinstance(index, str):
            return ToolResult(tool_use_id=tool_use_id, content=index)
        limit = max(1, min(int(input.get("limit") or 25), 100))
        lines = [f"{index.file_count} indexed files, {index.definition_count} definitions.", "", "Most central files:"]
        for summary in index.repo_map(limit=limit):
            symbols = ", ".join(summary.top_symbols) or "(no symbols)"
            lines.append(f"  {summary.path}  [{summary.definition_count} defs]  {symbols}")
        lines.append("")
        lines.append("Most referenced symbols:")
        for candidate in index.top_symbols(limit=15):
            lines.append(f"  {candidate.name} ({candidate.kind})  {candidate.path}:{candidate.line}")
        return ToolResult(tool_use_id=tool_use_id, content=truncate_for_model("\n".join(lines)))


class FindSymbolTool(Tool):
    name = "find_symbol"
    description = (
        "Find where a symbol (function, class, method, constant) is DEFINED, with file:line and kind. "
        "Prefer this over grep when you want a definition -- grep returns every mention, this returns "
        "the definitions, ranked by importance."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Symbol name. Exact match preferred; falls back to substring."},
            "kind": {"type": "string", "description": "Optionally restrict to e.g. 'function', 'class'"},
        },
        "required": ["name"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        index = await _index_for(context)
        if isinstance(index, str):
            return ToolResult(tool_use_id=tool_use_id, content=index)
        name = input["name"]
        results = index.find_symbol(name, input.get("kind"))
        if not results:
            return ToolResult(
                tool_use_id=tool_use_id,
                content=f"no definition found for {name!r} -- it may be defined in a language the index "
                "doesn't parse, or come from a dependency. Try grep.",
            )
        lines = [f"{len(results)} definition(s) for {name!r}:"]
        for candidate in results:
            lines.append(f"  {candidate.path}:{candidate.line}  {candidate.kind} {candidate.name}")
        note = "" if len(results) == 1 else _confidence_note(results[0].confidence)
        return ToolResult(
            tool_use_id=tool_use_id,
            content=truncate_for_model("\n".join(lines) + note),
            output={"results": [c.__dict__ for c in results]},
        )


class FindCallersTool(Tool):
    name = "find_callers"
    description = (
        "Find which files reference a symbol -- who calls this function, who uses this class. Ranked by "
        "how central the referencing file is. Use before changing a function's signature or behaviour."
    )
    parameters = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        index = await _index_for(context)
        if isinstance(index, str):
            return ToolResult(tool_use_id=tool_use_id, content=index)
        name = input["name"]
        results, confidence = index.find_callers(name)
        if not results:
            return ToolResult(tool_use_id=tool_use_id, content=f"no files reference {name!r}")
        lines = [f"{len(results)} file(s) reference {name!r}:"]
        for candidate in results:
            count = index.reference_lines(name, candidate.path)
            lines.append(f"  {candidate.path}  ({count} reference{'s' if count != 1 else ''})")
        return ToolResult(
            tool_use_id=tool_use_id,
            content=truncate_for_model("\n".join(lines) + _confidence_note(confidence)),
            output={"callers": [c.path for c in results]},
        )


class ImpactOfTool(Tool):
    name = "impact_of"
    description = (
        "Blast radius: which files transitively depend on this file, and how many hops away each is. "
        "Answers 'what else might break if I change this' before you change it -- run this before any "
        "non-trivial edit to a shared module, and use it to decide what to re-test."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Repo-relative file path"},
            "max_depth": {"type": "integer", "description": "How many hops to follow (default 3)"},
        },
        "required": ["path"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        index = await _index_for(context)
        if isinstance(index, str):
            return ToolResult(tool_use_id=tool_use_id, content=index)
        path = input["path"].lstrip("./")
        depth = max(1, min(int(input.get("max_depth") or 3), 6))
        if path not in index.known_paths():
            return ToolResult(
                tool_use_id=tool_use_id,
                content=f"{path!r} is not in the code index (unknown path, or a language it doesn't parse)",
                is_error=True,
            )
        results = index.impact_of_file(path, max_depth=depth)
        if not results:
            return ToolResult(
                tool_use_id=tool_use_id,
                content=f"nothing else in the repo references anything {path} defines -- changing it "
                "looks self-contained (as far as static references go).",
            )
        lines = [f"{len(results)} file(s) depend on {path} (within {depth} hops):"]
        for dependent, hops in results:
            lines.append(f"  [{hops} hop{'s' if hops != 1 else ''}] {dependent}")
        lines.append(
            "\nThese are file-level static references. Dynamic dispatch, reflection and runtime wiring "
            "are not visible here, so treat this as a strong hint, not a complete list."
        )
        return ToolResult(
            tool_use_id=tool_use_id,
            content=truncate_for_model("\n".join(lines)),
            output={"dependents": [{"path": p, "hops": h} for p, h in results]},
        )


class FileOutlineTool(Tool):
    name = "file_outline"
    description = (
        "List the symbols a file defines, with line numbers, without reading the whole file. Use this to "
        "decide whether a file is worth opening, and where in it to look."
    )
    parameters = {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        index = await _index_for(context)
        if isinstance(index, str):
            return ToolResult(tool_use_id=tool_use_id, content=index)
        path = input["path"].lstrip("./")
        definitions = index.file_outline(path)
        if not definitions:
            return ToolResult(
                tool_use_id=tool_use_id,
                content=f"no indexed symbols in {path!r} (unknown path, unparsed language, or genuinely "
                "no top-level definitions)",
            )
        lines = [f"{len(definitions)} definition(s) in {path}:"]
        for definition in definitions:
            lines.append(f"  {definition.line}: {definition.kind} {definition.name}")
        return ToolResult(tool_use_id=tool_use_id, content=truncate_for_model("\n".join(lines)))


def build_code_graph_tools() -> list[Tool]:
    return [RepoMapTool(), FindSymbolTool(), FindCallersTool(), ImpactOfTool(), FileOutlineTool()]
