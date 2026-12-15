"""
A thin wrapper over the plain GitHub REST/OAuth endpoints backend calls
directly -- as opposed to cloudagent_core.github_app.GithubApp, which
handles the *App*-specific JWT/installation-token machinery. This class
handles the simpler stuff: exchanging an OAuth code, fetching a user
profile, listing an installation's repos.

Kept separate from GithubApp on purpose (Interface Segregation again):
AuthService only ever needs the OAuth methods here, GithubService needs
both this and GithubApp, and neither needs to import the other's concerns.
"""

import httpx

_GITHUB_API_BASE = "https://api.github.com"
_GITHUB_OAUTH_BASE = "https://github.com/login/oauth"


class GithubBranchGone(Exception):
    """The branch a session worked on no longer exists on GitHub.

    Its own type rather than a bare 404 because it is the *expected*
    outcome for a large share of finished sessions, not an error: GitHub's
    "automatically delete head branches" setting is on by default for many
    repos, so a merged session's branch is usually gone. The UI needs to
    say "this branch was deleted after the PR merged" rather than
    "something went wrong".
    """


class GithubClient:
    def __init__(self, client_id: str, client_secret: str, http: httpx.AsyncClient) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http

    async def exchange_code_for_token(self, code: str) -> str:
        """Step 1 of "Sign in with GitHub": trade the one-time `code` from
        the OAuth redirect for a user access token. This token is used
        immediately below and then discarded by the caller -- see
        Requirements/requirements.md NFR-1 and services/auth_service.py."""
        response = await self._http.post(
            f"{_GITHUB_OAUTH_BASE}/access_token",
            headers={"Accept": "application/json"},
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "code": code,
            },
        )
        response.raise_for_status()
        return response.json()["access_token"]

    async def fetch_user_profile(self, user_token: str) -> dict:
        response = await self._http.get(
            f"{_GITHUB_API_BASE}/user",
            headers={"Authorization": f"Bearer {user_token}", "Accept": "application/vnd.github+json"},
        )
        response.raise_for_status()
        return response.json()

    async def get_installation(self, installation_id: int, app_jwt: str) -> dict:
        """Fetch installation metadata (account login/type, etc.) --
        authenticated as the App itself (a JWT, not an installation
        token), since we're asking "tell me about this installation"
        rather than "act as this installation"."""
        response = await self._http.get(
            f"{_GITHUB_API_BASE}/app/installations/{installation_id}",
            headers={"Authorization": f"Bearer {app_jwt}", "Accept": "application/vnd.github+json"},
        )
        response.raise_for_status()
        return response.json()

    async def list_installation_repos(self, installation_token: str) -> list[dict]:
        """Called with an *installation* token (minted via
        cloudagent_core.github_app.GithubApp), not a user token -- this is
        what lets us list exactly the repos the App was granted, right
        after the install callback fires.

        Paginated: `/installation/repositories` returns at most 100 repos
        per page (30 by default, which is why this was silently dropping
        anything past the first page before -- a real bug, not a
        hypothetical one, found because a newly-added repo just didn't
        show up). GitHub doesn't guarantee recency ordering on this
        endpoint either, so a repo missing from page 1 isn't necessarily
        "old" -- keep requesting pages until one comes back with fewer
        than `per_page` results, which is the last page.
        """
        repos: list[dict] = []
        page = 1
        while True:
            response = await self._http.get(
                f"{_GITHUB_API_BASE}/installation/repositories",
                headers={
                    "Authorization": f"Bearer {installation_token}",
                    "Accept": "application/vnd.github+json",
                },
                params={"per_page": 100, "page": page},
            )
            response.raise_for_status()
            page_repos = response.json()["repositories"]
            repos.extend(page_repos)
            if len(page_repos) < 100:
                break
            page += 1
        return repos

    async def list_branches(self, installation_token: str, owner: str, name: str) -> list[dict]:
        """Powers the base-branch picker at session creation
        (claude/session-resume-plan.md) -- fetched live, not cached like
        the repo list is: branches change far more often, and this is
        only ever consulted at the one moment a user is starting a
        session, not displayed across a long-lived UI session the way the
        repo list is. Fully paginated for the same reason
        `list_installation_repos` above is -- that one silently dropping
        anything past page 1 was a real bug, not a hypothetical one."""
        branches: list[dict] = []
        page = 1
        while True:
            response = await self._http.get(
                f"{_GITHUB_API_BASE}/repos/{owner}/{name}/branches",
                headers={
                    "Authorization": f"Bearer {installation_token}",
                    "Accept": "application/vnd.github+json",
                },
                params={"per_page": 100, "page": page},
            )
            response.raise_for_status()
            page_branches = response.json()
            branches.extend(page_branches)
            if len(page_branches) < 100:
                break
            page += 1
        return branches

    async def get_pull_request(self, installation_token: str, owner: str, name: str, pr_number: int) -> dict:
        """Used to check whether a session's PR was merged before letting
        a resume proceed (claude/session-resume-plan.md) -- a merged PR is
        a dead end (GitHub has no "reopen and add commits" for a merged
        PR the way it does for one that's simply closed), so resuming a
        session whose PR is already merged should refuse outright rather
        than silently reusing a branch whose work is already fully
        upstream."""
        response = await self._http.get(
            f"{_GITHUB_API_BASE}/repos/{owner}/{name}/pulls/{pr_number}",
            headers={"Authorization": f"Bearer {installation_token}", "Accept": "application/vnd.github+json"},
        )
        response.raise_for_status()
        return response.json()

    # ------------------------------------------------------------------
    # Read-only repository contents -- how an *ended* session's Files tab
    # is served. Once a session finishes, its sandbox is torn down, so
    # `/files/*` has no live Agent Loop owner to proxy to and 409s. But
    # everything that survived a finished session is, by definition,
    # pushed to GitHub: work that was uncommitted (or committed but never
    # pushed) died with the sandbox regardless. So GitHub is not a
    # degraded substitute here -- it is an exact view of what is left.
    # ------------------------------------------------------------------

    def _headers(self, installation_token: str) -> dict:
        return {
            "Authorization": f"Bearer {installation_token}",
            "Accept": "application/vnd.github+json",
        }

    async def get_tree(self, installation_token: str, owner: str, name: str, ref: str) -> tuple[list[str], bool]:
        """Every file path on `ref`, in one request, plus whether GitHub
        truncated the answer.

        The recursive trees API is the right call rather than walking
        `contents/` directory by directory: one request instead of one per
        directory, and it is the closest equivalent to the `git ls-files`
        the sandbox-backed version runs.

        Truncation is returned rather than swallowed -- GitHub caps this
        response (very large repos), and a silently short file tree is
        worse than a visibly incomplete one.
        """
        response = await self._http.get(
            f"{_GITHUB_API_BASE}/repos/{owner}/{name}/git/trees/{ref}",
            headers=self._headers(installation_token),
            params={"recursive": "1"},
        )
        if response.status_code == 404:
            raise GithubBranchGone(f"{owner}/{name}@{ref} no longer exists on GitHub")
        response.raise_for_status()
        payload = response.json()
        paths = [entry["path"] for entry in payload.get("tree", []) if entry.get("type") == "blob"]
        return sorted(paths), bool(payload.get("truncated"))

    async def get_file_content(self, installation_token: str, owner: str, name: str, path: str, ref: str) -> str:
        """One file's text at `ref`.

        Uses the `raw` media type rather than the default JSON+base64
        shape for two reasons: no base64 decode, and it sidesteps the
        contents API's habit of returning an empty `content` field for
        files over 1MB. Very large files still fail, but they fail loudly
        with a real status rather than arriving silently empty.
        """
        response = await self._http.get(
            f"{_GITHUB_API_BASE}/repos/{owner}/{name}/contents/{path}",
            headers={
                "Authorization": f"Bearer {installation_token}",
                "Accept": "application/vnd.github.raw",
            },
            params={"ref": ref},
        )
        if response.status_code == 404:
            raise GithubBranchGone(f"{path} does not exist at {ref} in {owner}/{name}")
        response.raise_for_status()
        return response.text

    async def compare_patch(
        self, installation_token: str, owner: str, name: str, base: str, head: str
    ) -> dict[str, str]:
        """`base...head` as {path: unified patch}, the shape the diff
        views want.

        GitHub caps the `files` array at 300 entries, so a very large diff
        comes back partial. Deliberately not paginated around: the diff
        views are read one file at a time, and a 300-file session diff is
        already far past what anyone reviews in this panel.
        """
        response = await self._http.get(
            f"{_GITHUB_API_BASE}/repos/{owner}/{name}/compare/{base}...{head}",
            headers=self._headers(installation_token),
        )
        if response.status_code == 404:
            raise GithubBranchGone(f"cannot compare {base}...{head} in {owner}/{name} -- a branch is missing")
        response.raise_for_status()
        return {
            entry["filename"]: entry.get("patch", "")
            for entry in response.json().get("files", [])
        }
