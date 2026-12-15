"""
SandboxPort + E2BSandbox: the only file in this service that imports the
`e2b` SDK directly -- every tool depends on `SandboxPort`, never on E2B's
own types, the same Interface Segregation reasoning backend's
SandboxOrchestrator already follows for its own (management-plane-only)
E2B usage.

Every method below draws a hard line between three kinds of failure,
verified against the actually-installed `e2b==2.37.1` SDK source (not
guessed from docs -- see the plan's build notes):

  1. A command that ran and simply exited non-zero. E2B's own
     `AsyncCommandHandle.wait()` raises `CommandExitException` for this
     (it does NOT just return a result with a non-zero `exit_code`) --
     caught here and turned back into an ordinary `CommandOutcome`, so
     the tool layer sees a ordinary failed-command result, not an error.
  2. A file genuinely not existing (`FileNotFoundException`) -- also
     expected, also not a sandbox problem; re-raised as-is so
     EditorTool can turn it into a normal `is_error` tool_result the
     model can act on (e.g. "try a different path"), never conflated
     with case 3 below.
  3. The sandbox itself being unreachable (connection dropped, or gone
     -- `SandboxException`/`SandboxNotFoundException`, or `TimeoutException`
     when a health probe confirms the sandbox is actually down). Wrapped
     as `SandboxUnreachableError`, which SessionWorker handles completely
     differently from a failed command (plan §5.5): the model can't "fix"
     this by trying again, it needs a whole new sandbox.
  4. A command that simply outran its own `timeout=` budget. Told apart
     from case 3 via the SDK's own real, public `is_running()` health
     check, deliberately not by inspecting exception internals (the
     underlying gRPC status code exists but isn't part of the SDK's
     advertised public contract, so it's not something to build on).

     `run_command` no longer uses the SDK's blocking `commands.run()` for
     this reason: its `timeout=` is a **client-side connection timeout**
     only (confirmed against the SDK's own docstring -- "Timeout for the
     command connection in seconds") -- it does not kill the remote
     process. A command that outran it kept running on the sandbox,
     orphaned, with no handle anything held to check on or kill later.
     Confirmed as the real root cause of a production incident, not just
     a theoretical gap: a stuck `prisma migrate deploy` left running this
     way held a SQLite lock that every subsequent migration/status
     command then queued behind and also timed out on, and the resulting
     resource pileup is the most likely reason the sandbox then genuinely
     died (`claude/Bugs/Aug22.md`). Fixed by always starting the command
     via `background=True` (which *does* hand back a real, killable
     `AsyncCommandHandle`), bounding our own wait with `asyncio.wait_for`,
     and explicitly `kill()`ing the handle if our wait times out -- same
     external behavior/API to every tool that calls this, just with a
     real cleanup step that didn't exist before.

`CommandExitException` and `FileNotFoundException` both happen to be
`SandboxException` subclasses, so they're always caught *before* the
general `SandboxException` catch below, never after.
"""

import asyncio
from dataclasses import dataclass

from e2b import AsyncSandbox, CommandExitException, FileNotFoundException, SandboxException
from e2b.sandbox_async.commands.command_handle import AsyncCommandHandle
from e2b.sandbox_async.utils import OutputHandler

from app.exceptions import SandboxUnreachableError

# Default `timeout=` at creation, and the `lifecycle` safety net: if this
# sandbox ever hits its own timeout -- including by our own mistake, e.g.
# an active-timeout-extension call lagging -- it pauses instead of dying
# (verified against the installed SDK: `create()`'s `lifecycle` param
# accepts `{"on_timeout": "pause"|"kill", ...}`, default `"kill"`).
# `connect()` auto-resumes a paused sandbox transparently either way, so
# this makes a self-inflicted timeout non-destructive at zero extra cost.
# See claude/long-running-task-reliability-plan.md §A.
_DEFAULT_SANDBOX_TIMEOUT_SECONDS = 1800
_LIFECYCLE_PAUSE_ON_TIMEOUT = {"on_timeout": "pause"}

# Default per-command timeout when the model doesn't specify one (was 60s
# -- confirmed too short in practice: a real session's `npm run build`
# tripped this three times in one run, each misreported as the sandbox
# dying, claude/long-running-task-reliability-plan.md §B). Model-settable
# per call above this via `shell_exec`'s own `timeout` parameter for
# anything expected to run longer still.
_DEFAULT_COMMAND_TIMEOUT_SECONDS = 120

# What a command with no `cwd` runs in. Never left to envd: given no cwd it
# picks its own default working directory, and in production session
# 2a3c7dee that resolved to `/home/user/backend` -- a path that did not
# exist -- so every cwd-less command (the verifier's `git -C ... rev-parse`
# among them) failed at process start, and git_create_pr could never open
# its PR (claude/Bugs/bug.md #13). `/` always exists, and nothing cwd-less
# depends on its directory: they all use absolute paths or `git -C`.
_FALLBACK_CWD = "/"

# Passed as the SDK's own `timeout` on every command we start. That timeout
# bounds the *connection* to a running command, and its default is 60s: any
# command running longer -- an install, a build, a test suite -- died with
# "Request timed out" no matter what timeout we asked for, because our own
# `asyncio.wait_for` below never got the chance. 0 means "no SDK limit"; how
# long a command may run is decided in exactly one place, by us.
_NO_SDK_TIMEOUT = 0


@dataclass
class CommandOutcome:
    stdout: str
    stderr: str
    exit_code: int | None  # None while a background command is still running


class SandboxPort:
    """Documents the shape every tool actually depends on. `E2BSandbox`
    below is the only implementation for now; a fake implementing this
    same surface is what would make ShellTool/EditorTool unit-testable
    without a real sandbox later (NFR-7) -- not built this pass, kept
    cheap to add because of this seam."""

    async def run_command(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        timeout: float = _DEFAULT_COMMAND_TIMEOUT_SECONDS,
        on_stdout: OutputHandler | None = None,
        on_stderr: OutputHandler | None = None,
    ) -> CommandOutcome: ...

    async def start_background_command(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        on_stdout: OutputHandler | None = None,
        on_stderr: OutputHandler | None = None,
    ) -> str: ...

    async def read_background_output(self, shell_id: str) -> CommandOutcome: ...
    async def write_stdin(self, shell_id: str, data: str) -> None: ...
    async def kill_command(self, shell_id: str) -> bool: ...
    async def read_file(self, path: str) -> str: ...
    async def write_file(self, path: str, content: str) -> None: ...
    async def list_dir(self, path: str) -> list[str]: ...
    async def file_exists(self, path: str) -> bool: ...

    @property
    def sandbox_id(self) -> str: ...
    async def kill_sandbox(self) -> None: ...
    async def pause(self) -> None: ...
    async def set_timeout(self, timeout: int) -> None: ...


class E2BSandbox(SandboxPort):
    """Wraps one live `AsyncSandbox` connection. One instance per
    session -- constructed via `connect()` against the `sandbox_id`
    backend already provisioned, or via `create()` for a brand new one
    (used only by the sandbox-crash recovery path, plan §5.5)."""

    def __init__(self, sandbox: AsyncSandbox, api_key: str) -> None:
        self._sandbox = sandbox
        self._api_key = api_key
        # shell_id -> live handle, for shell_view/write/kill against a
        # backgrounded command. Deliberately in-memory only, same "narrow
        # edge case, not worth persisting" reasoning as EditorTool's undo
        # stack (plan §6.2) -- a background process's live handle can't
        # be reconstructed from Postgres after a crash anyway, since the
        # process itself dies with the old sandbox connection.
        self._background_commands: dict[str, AsyncCommandHandle] = {}
        self._next_shell_id = 0

    @classmethod
    async def connect(cls, sandbox_id: str, api_key: str) -> "E2BSandbox":
        try:
            sandbox = await AsyncSandbox.connect(sandbox_id, api_key=api_key)
        except SandboxException as exc:
            raise SandboxUnreachableError(f"could not connect to sandbox {sandbox_id}: {exc}") from exc
        return cls(sandbox, api_key)

    @classmethod
    async def create(
        cls, template: str, api_key: str, timeout: int = _DEFAULT_SANDBOX_TIMEOUT_SECONDS
    ) -> "E2BSandbox":
        sandbox = await AsyncSandbox.create(
            template=template, api_key=api_key, timeout=timeout, lifecycle=_LIFECYCLE_PAUSE_ON_TIMEOUT
        )
        return cls(sandbox, api_key)

    @property
    def sandbox_id(self) -> str:
        return self._sandbox.sandbox_id

    async def run_command(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        timeout: float = _DEFAULT_COMMAND_TIMEOUT_SECONDS,
        on_stdout: OutputHandler | None = None,
        on_stderr: OutputHandler | None = None,
    ) -> CommandOutcome:
        # Always started as a real background command (module docstring,
        # case 4) -- this is what gives us a `handle.kill()` to call if our
        # own wait below times out, instead of the SDK's blocking
        # `commands.run(timeout=...)`, whose timeout only ever disconnects
        # the client and leaves the remote process running.
        try:
            handle = await self._sandbox.commands.run(
                cmd,
                background=True,
                cwd=cwd or _FALLBACK_CWD,
                on_stdout=on_stdout,
                on_stderr=on_stderr,
                timeout=_NO_SDK_TIMEOUT,
            )
        except SandboxException as exc:
            # Same disambiguation discipline as every other branch in this
            # method (module docstring) -- a real regression this file
            # almost shipped without: starting a background command is a
            # genuinely new code path every single shell_exec call now
            # goes through (not just backgrounded ones, before this fix),
            # so a transient hiccup starting it -- not the sandbox actually
            # being gone -- is a real possibility, not a hypothetical one.
            # Confirmed as the real cause of a live regression: ordinary
            # commands (a single-package `npm install`, even a plain
            # `git status`) were immediately reported as "sandbox
            # unreachable" and forced a full, repeatedly-failing recovery
            # cycle, purely because this one branch skipped the
            # `is_alive()` check every other branch here already does.
            # Raising a plain SandboxException (not SandboxUnreachableError)
            # when still alive is safe -- SessionWorker._dispatch's own
            # broad exception handler already turns any unexpected tool
            # exception into a normal, model-visible error result.
            if await self._is_alive():
                raise SandboxException(f"failed to start command, sandbox still reachable: {exc}") from exc
            raise SandboxUnreachableError(f"sandbox unreachable while starting command: {exc}") from exc

        try:
            result = await asyncio.wait_for(handle.wait(), timeout=timeout)
            return CommandOutcome(stdout=result.stdout, stderr=result.stderr, exit_code=result.exit_code)
        except CommandExitException as exc:
            return CommandOutcome(stdout=exc.stdout, stderr=exc.stderr, exit_code=exc.exit_code)
        except TimeoutError:
            # Our own wait gave up -- the remote process is very likely
            # still running. Kill it for real this time (best-effort: a
            # `False` return just means it had already finished in the
            # narrow race between our timeout firing and this call, not an
            # error) so it can't linger and hold locks/resources the way
            # the old blocking-timeout path let happen.
            try:
                await handle.kill()
            except SandboxException:
                pass  # sandbox may already be gone -- the is_alive() check below is the real answer
            if await self._is_alive():
                return CommandOutcome(
                    stdout="",
                    stderr=(
                        f"command exceeded its {timeout}s timeout and was killed. Retry with a longer "
                        "`timeout`, or rerun with blocking=false to run it in the background and poll its "
                        "progress via shell_view instead of guessing at a bigger timeout."
                    ),
                    exit_code=None,
                )
            raise SandboxUnreachableError(f"sandbox unreachable while running command (timed out): {cmd}")
        except SandboxException as exc:
            # The sandbox itself went away while we were waiting (not a
            # timeout -- asyncio.wait_for would have caught that case
            # above first). Confirm via the health probe rather than
            # assume, same discipline as the timeout branch.
            if await self._is_alive():
                return CommandOutcome(
                    stdout="", stderr=f"command failed unexpectedly: {exc}", exit_code=None
                )
            raise SandboxUnreachableError(f"sandbox unreachable while running command: {exc}") from exc

    async def _is_alive(self) -> bool:
        """Real, public health check (`AsyncSandbox.is_running()`) -- the
        one way to tell a merely-slow command apart from a genuinely dead
        sandbox without relying on the exception's internal cause chain
        (see the module docstring). Any failure of the probe itself is
        treated as "can't confirm alive," matching this method's prior,
        more conservative default of always assuming the sandbox was
        gone."""
        try:
            return await self._sandbox.is_running()
        except Exception:  # noqa: BLE001 -- deliberately broad: any probe failure means "can't confirm," not "confirmed dead"
            return False

    async def start_background_command(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        on_stdout: OutputHandler | None = None,
        on_stderr: OutputHandler | None = None,
    ) -> str:
        try:
            # `stdin=True` -- without it, `write_stdin`/`send_stdin` against
            # this handle raises on any envd >= 0.3.0 (confirmed against the
            # installed SDK source: `stdin` defaults to `False` there unless
            # requested explicitly; only pre-0.3.0 envd has stdin "always
            # on" regardless of this param). Every caller of this method
            # (shell_write, and the LSP client) needs to write to the
            # resulting handle's stdin later.
            handle = await self._sandbox.commands.run(
                cmd,
                background=True,
                cwd=cwd or _FALLBACK_CWD,
                on_stdout=on_stdout,
                on_stderr=on_stderr,
                stdin=True,
                timeout=_NO_SDK_TIMEOUT,
            )
        except SandboxException as exc:
            # Same fix as run_command's identical gap -- pre-existing here,
            # not introduced today, but the same real bug: a transient
            # hiccup starting a command isn't the same thing as the
            # sandbox being gone, and deserves the same is_alive() check
            # every other branch in this file already gets.
            if await self._is_alive():
                raise SandboxException(f"failed to start command, sandbox still reachable: {exc}") from exc
            raise SandboxUnreachableError(f"sandbox unreachable while starting command: {exc}") from exc
        shell_id = f"shell_{self._next_shell_id}"
        self._next_shell_id += 1
        self._background_commands[shell_id] = handle
        return shell_id

    def _get_handle(self, shell_id: str) -> AsyncCommandHandle:
        handle = self._background_commands.get(shell_id)
        if handle is None:
            raise KeyError(f"no background command with shell_id {shell_id!r}")
        return handle

    async def read_background_output(self, shell_id: str) -> CommandOutcome:
        # `.stdout`/`.stderr` are plain accumulating string properties --
        # confirmed against the SDK source, resolving the plan's own open
        # question about whether they're "accumulated so far" or
        # "only after wait()" (they're the former).
        handle = self._get_handle(shell_id)
        return CommandOutcome(stdout=handle.stdout, stderr=handle.stderr, exit_code=handle.exit_code)

    async def write_stdin(self, shell_id: str, data: str) -> None:
        try:
            await self._get_handle(shell_id).send_stdin(data)
        except SandboxException as exc:
            raise SandboxUnreachableError(f"sandbox unreachable while writing stdin: {exc}") from exc

    async def kill_command(self, shell_id: str) -> bool:
        try:
            return await self._get_handle(shell_id).kill()
        except SandboxException as exc:
            raise SandboxUnreachableError(f"sandbox unreachable while killing command: {exc}") from exc

    async def read_file(self, path: str) -> str:
        try:
            return await self._sandbox.files.read(path)
        except FileNotFoundException:
            raise
        except SandboxException as exc:
            raise SandboxUnreachableError(f"sandbox unreachable while reading {path}: {exc}") from exc

    async def write_file(self, path: str, content: str) -> None:
        try:
            await self._sandbox.files.write(path, content)
        except SandboxException as exc:
            raise SandboxUnreachableError(f"sandbox unreachable while writing {path}: {exc}") from exc

    async def list_dir(self, path: str) -> list[str]:
        try:
            entries = await self._sandbox.files.list(path)
        except FileNotFoundException:
            raise
        except SandboxException as exc:
            raise SandboxUnreachableError(f"sandbox unreachable while listing {path}: {exc}") from exc
        return [entry.name for entry in entries]

    async def file_exists(self, path: str) -> bool:
        try:
            return await self._sandbox.files.exists(path)
        except SandboxException as exc:
            raise SandboxUnreachableError(f"sandbox unreachable while checking {path}: {exc}") from exc

    async def kill_sandbox(self) -> None:
        """Final teardown once a session finishes (plan §2.3 step 12).
        Best-effort -- backend's periodic sweep (NFR-12) is the catch-all
        if this specific call is ever missed, not the primary path."""
        try:
            await AsyncSandbox.kill(self._sandbox.sandbox_id, api_key=self._api_key)
        except SandboxException:
            pass

    async def pause(self) -> None:
        """`claude/long-running-task-reliability-plan.md` §A: called when
        a session goes `blocked` waiting on the user, to stop compute
        billing instead of leaving the sandbox running for however long
        the reply takes. `keep_memory` defaults to `True` on the SDK side
        (not passed explicitly here) -- preserves running processes/open
        connections across the pause, so a backgrounded `shell_exec`
        survives a pause/resume cycle, not just committed files."""
        try:
            await self._sandbox.pause()
        except SandboxException as exc:
            raise SandboxUnreachableError(f"sandbox unreachable while pausing: {exc}") from exc

    async def set_timeout(self, timeout: int) -> None:
        """Extends (or reduces) this sandbox's timeout from wherever it
        currently stands -- called periodically while a session is
        actively working (`SessionWorker._maybe_extend_sandbox_timeout`)
        so an active task's timeout keeps sliding forward independently
        of pause/resume."""
        try:
            await self._sandbox.set_timeout(timeout)
        except SandboxException as exc:
            raise SandboxUnreachableError(f"sandbox unreachable while extending timeout: {exc}") from exc
