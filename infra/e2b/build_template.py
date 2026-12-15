"""
Builds `cloudagent-sandbox`, the E2B template every session sandbox starts from.

Why a custom template at all: the stock `base` template ships with Python and
Node and nothing else, so every session paid for its own toolchain at
startup -- `gh` (an apt install, every session), `uv` (for uv repos), and the
code-navigation language servers (a 58 MB npm install the first time the
Files tab opened: measured 12-54 s before "Navigation ready"). Baked in here,
those are already on disk when the sandbox boots.

And memory: `base` is a 512 MB box (473 MB usable, measured), which fits one
language server alongside the agent's own work. At 1 GB both the Python and
TypeScript servers stay warm, so switching between a .py and a .ts file is no
longer a server restart. Cost: E2B bills $0.0000045 per GiB-second, so the
extra half GiB is ~$0.008 per hour a sandbox is actually running.

Everything the runtime installs on the fly still checks first and skips if
present (`SessionWorker._ensure_gh_cli` / `_ensure_uv_if_used`, and
`lsp_bridge/setup.sh` compares `/opt/cloudagent-lsp/.deps` with LSP_DEPS),
so a sandbox on an older template, or on `base`, keeps working exactly as
before -- just slower.

LSP_DEPS is imported, not copied, from backend's lsp_service.py: if the two
ever disagreed, setup.sh would quietly reinstall in every sandbox and the
template would be dead weight. Bump a version there, rebuild this.

Usage (from the repo root; needs E2B_API_KEY in .env):

    uv run --package cloudagent-backend python infra/e2b/build_template.py

Then point E2B_SANDBOX_TEMPLATE at the name it prints, in .env and .env.prod.
"""

import argparse
import sys
from pathlib import Path

from dotenv import dotenv_values
from e2b import Template, default_build_logger

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.services.lsp_service import LSP_DEPS  # noqa: E402

TEMPLATE_NAME = "cloudagent-sandbox"
LSP_DIR = "/opt/cloudagent-lsp"

GH_CLI = [
    "mkdir -p -m 755 /etc/apt/keyrings",
    "wget -nv -O /etc/apt/keyrings/githubcli-archive-keyring.gpg https://cli.github.com/packages/githubcli-archive-keyring.gpg",
    "chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg",
    'echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] '
    'https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list',
    "apt-get update",
    "DEBIAN_FRONTEND=noninteractive apt-get install -y gh",
    "rm -rf /var/lib/apt/lists/*",
]

# Same location the runtime installer uses, so `command -v uv` finds it on
# PATH for non-login commands.
UV = ["curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh"]

LANGUAGE_SERVERS = [
    f"mkdir -p {LSP_DIR}",
    f"cd {LSP_DIR} && npm install --no-audit --no-fund --loglevel=error {LSP_DEPS}",
    # The marker setup.sh compares against LSP_DEPS to decide "already installed".
    f"printf '%s\\n' '{LSP_DEPS}' > {LSP_DIR}/.deps",
    "npm cache clean --force",
]

# The unprivileged user language servers run as (see lsp_bridge/setup.sh):
# can read the repo, cannot read the sandbox user's 0600 files (the GitHub
# token). setup.sh still runs these idempotently, for sandboxes on `base`.
LSP_USER = [
    "id lsp >/dev/null 2>&1 || useradd -m -s /usr/sbin/nologin lsp",
    "su -s /bin/sh lsp -c 'git config --global --replace-all safe.directory /home/user/repo'",
]


def template():
    return (
        Template()
        .from_template("base")
        .set_user("root")
        .run_cmd(GH_CLI)
        .run_cmd(UV)
        .run_cmd(LANGUAGE_SERVERS)
        .run_cmd(LSP_USER)
        # Sessions run as the default user, exactly as on `base`.
        .set_user("user")
        .set_workdir("/home/user")
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--name", default=TEMPLATE_NAME)
    parser.add_argument("--memory-mb", type=int, default=1024)
    parser.add_argument("--cpus", type=int, default=2)
    args = parser.parse_args()

    api_key = dotenv_values(REPO_ROOT / ".env").get("E2B_API_KEY")
    if not api_key:
        sys.exit("E2B_API_KEY missing from .env")

    info = Template.build(
        template(),
        args.name,
        cpu_count=args.cpus,
        memory_mb=args.memory_mb,
        on_build_logs=default_build_logger(),
        api_key=api_key,
    )
    print(f"\nbuilt {args.name}: template_id={info.template_id} build_id={info.build_id}")
    print(f"set E2B_SANDBOX_TEMPLATE={args.name} in .env (and .env.prod when deploying)")


if __name__ == "__main__":
    main()
