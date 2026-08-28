# agentctl

`agentctl` runs assigned GitHub issues and manual Codex tasks in isolated
[OpenShell](https://github.com/NVIDIA/OpenShell) sandboxes. Each task gets one
sandbox, one Git branch, provider-scoped credentials, and a repository-specific
network policy.

Version 0.9 is a single Python file with no third-party Python dependencies. It
runs on the trusted host and uses OpenShell for compute, filesystem isolation,
credential injection, and network enforcement.

## How it works

For assigned-issue automation, agentctl:

1. Polls one GitHub organization for open issues assigned to the configured
   agent account.
2. Creates a task sandbox with the built-in OpenShell GitHub and Codex
   providers.
3. Clones the repository and creates an `agent/TASK-ID-description` branch.
4. Runs Codex and the repository's configured verification command.
5. Commits successful changes, pushes only the task branch, and opens a pull
   request that closes the issue when merged.

Codex is instructed not to commit or publish changes itself. The trusted task
wrapper publishes only after Codex and project verification both succeed.

## Prerequisites

- Linux with Python 3.11 or newer
- Podman and a working OpenShell gateway
- `openshell status` succeeds for the installation user
- OpenShell Providers v2 enabled
- Built-in OpenShell providers for GitHub and Codex
- `jq` for importing an existing Codex ChatGPT login

Build the task image. The OpenShell base provides the general sandbox runtime,
Git, and GitHub CLI; this Dockerfile installs ripgrep and pins Codex CLI
`0.150.1`:

```bash
podman build -t localhost/agentctl-codex:0.1 ./image
```

Enable provider-backed policy composition:

```bash
openshell settings set --global \
  --key providers_v2_enabled \
  --value true \
  --yes
```

## Configure providers

Create the built-in GitHub provider with a fine-grained token. Read the token
without terminal echo and pass only its environment-variable name to OpenShell:

```bash
read -rsp 'GitHub token: ' GITHUB_TOKEN
printf '\n'
export GITHUB_TOKEN

openshell provider create \
  --name github \
  --type github \
  --credential GITHUB_TOKEN

unset GITHUB_TOKEN
```

If the provider already exists, replace the `provider create` command with:

```bash
openshell provider update github --credential GITHUB_TOKEN
```

The token needs access to every repository agentctl may manage:

- Contents: Read and write
- Pull requests: Read and write
- Issues: Read and write
- Variables: Read
- Environments: Read

The built-in GitHub provider supplies credential injection and a read-only
baseline. agentctl adds only the repository-specific push and pull-request
write rules required by each task. The issue monitor receives a separate policy
whose only write operation is posting issue comments.

Create the built-in Codex provider from an existing file-backed Codex ChatGPT
login. Token values remain in shell variables and are not included in command
arguments:

```bash
IFS=$'\t' read -r CODEX_AUTH_ACCESS_TOKEN CODEX_AUTH_REFRESH_TOKEN \
  CODEX_AUTH_ACCOUNT_ID CODEX_AUTH_ID_TOKEN \
  < <(jq -r '[.tokens.access_token, .tokens.refresh_token, \
    .tokens.account_id, .tokens.id_token] | @tsv' \
    ~/.codex/auth.json)

export CODEX_AUTH_ACCESS_TOKEN CODEX_AUTH_REFRESH_TOKEN \
  CODEX_AUTH_ACCOUNT_ID CODEX_AUTH_ID_TOKEN

openshell provider create \
  --name codex \
  --type codex \
  --credential CODEX_AUTH_ACCESS_TOKEN \
  --credential CODEX_AUTH_REFRESH_TOKEN \
  --credential CODEX_AUTH_ACCOUNT_ID \
  --credential CODEX_AUTH_ID_TOKEN

unset CODEX_AUTH_ACCESS_TOKEN CODEX_AUTH_REFRESH_TOKEN \
  CODEX_AUTH_ACCOUNT_ID CODEX_AUTH_ID_TOKEN
```

agentctl materializes the injected values as a sandbox-local Codex `auth.json`
immediately before each invocation and removes the file when Codex exits.

Verify both provider records before initialization:

```bash
openshell provider list
```

## Install and initialize

Install the single-file CLI:

```bash
install -Dm755 agentctl ~/.local/bin/agentctl
```

Ensure `~/.local/bin` is in `PATH`, then create the installation configuration.
The issue organization and assignee are mandatory installation identity, even
when polling will be enabled later:

```bash
agentctl init \
  --image localhost/agentctl-codex:0.1 \
  --provider github \
  --provider codex \
  --model gpt-5.6-sol \
  --cpu 2 \
  --memory 4Gi \
  --issue-org YOUR-ORG \
  --issue-assignee YOUR-AGENT
```

GitHub Actions configuration-variable import is enabled by default. Pass
`--no-github-variables` to make it disabled by default for this installation.

Initialization creates:

```text
~/.config/agentctl/config.json
~/.local/state/agentctl/tasks.json
```

Register each managed repository. Select its GitHub environment explicitly:

```bash
agentctl project add example \
  --repo YOUR-ORG/YOUR-REPO \
  --base-branch main \
  --github-environment staging
```

If `--github-environment` is omitted while variable import is enabled, agentctl
reads the required repository Actions variable `AGENTCTL_ENVIRONMENT`. This is
the convention used by automatically discovered repositories. To manage a
repository without importing variables, pre-register it with
`--no-github-variables`.

Enable assigned-issue polling using the organization and assignee stored during
initialization:

```bash
agentctl issue enable \
  --provider github \
  --interval 60 \
  --max-active 3
```

This creates the restricted `agentctl-issues` monitor sandbox and a systemd user
timer. Enable user lingering if polling must continue after logout:

```bash
sudo loginctl enable-linger "$USER"
```

## Repository configuration

A repository can define its setup, verification, and sandbox resources in
`.agent/project.yaml` on its configured base branch:

```yaml
setup: ./scripts/agent-setup
check: ./scripts/agent-check

resources:
  cpu: 2
  memory: 4Gi
```

Only `setup`, `check`, `resources.cpu`, and `resources.memory` are supported.
Unknown keys, duplicate keys, tabs, invalid indentation, or invalid resource
quantities stop the task before its sandbox is created.

Host-side values passed to `agentctl project add --setup`, `--check`, `--cpu`,
or `--memory` take precedence. Repository configuration otherwise overrides the
global CPU and memory defaults. Repositories cannot select images, providers,
models, branches, or network policies.

The setup command runs after cloning and branch creation. The check command is
included in the Codex prompt and enforced again before commit or publication. A
failing check prevents commit, push, and pull-request creation.

Treat `.agent/project.yaml` and its referenced scripts like CI configuration:
they execute inside future task sandboxes with the project's providers and
network policy. agentctl reads only the trusted base-branch version.

An optional `AGENTS.md` can provide coding instructions:

```markdown
# Agent instructions

- Use pnpm, not npm.
- Run `./scripts/agent-check` before committing.
- Never merge pull requests automatically.
```

Projects may instead keep setup and checks in host configuration:

```bash
agentctl project add example \
  --repo YOUR-ORG/YOUR-REPO \
  --setup 'corepack enable && pnpm install --frozen-lockfile' \
  --check 'pnpm test'
```

## GitHub build variables

For each task, agentctl imports GitHub Actions configuration variables in the
same precedence order as Actions:

1. Organization variables shared with the repository
2. Repository variables
3. Variables from the selected GitHub environment

Later scopes override earlier scopes. The selected environment comes from the
project's host-side `--github-environment` value, or from the repository-level
Actions variable `AGENTCTL_ENVIRONMENT`. The host-side project setting wins.
`AGENTCTL_ENVIRONMENT` is control metadata and is not exported to the task.

The variables are fetched by `gh` inside the task sandbox on task startup and
again before `task open`. Their values are stored only in a mode-`0600` file
under `/sandbox/.agentctl`, outside the cloned repository. Setup, Codex, the
project check, and an interactively resumed Codex session receive the imported
environment. The trusted commit, push, and pull-request wrapper does not.

Variable import is strict. A task does not proceed if any enabled scope cannot
be read, the selected environment does not exist, a variable name is not a
valid shell environment name, or a variable collides with agentctl, Codex,
OpenShell, GitHub, shell-loader, runtime-loader, or Git configuration controls.

These are configuration values, not secrets. GitHub Actions secret values
cannot be read back through the API. API tokens, credentials, and other actual
secrets must be supplied with an OpenShell provider so their real values remain
gateway-side and are released only according to provider policy.

For issue-driven automatic project registration, define a repository Actions
variable before assigning work:

```text
AGENTCTL_ENVIRONMENT=staging
```

If it is missing or inaccessible, agentctl marks the issue
`configuration-required`, comments once with remediation, and creates no task
sandbox. Fix the configuration and retry it with:

```bash
agentctl issue retry YOUR-ORG/YOUR-REPO#123
```

## Task commands

Issue polling is the primary workflow. These commands inspect and control it:

```bash
agentctl issue poll --dry-run
agentctl issue poll
agentctl issue list
agentctl issue retry OWNER/REPO#NUMBER
agentctl issue disable
```

Manual tasks use the same sandbox, policy, verification, and publication flow:

```bash
agentctl task start example "Implement password-reset emails" --dry-run
agentctl task start example "Implement password-reset emails"
agentctl task start example "Inspect the repository" --no-push --no-pr
```

Manage task sandboxes and logs with:

```bash
agentctl task list
agentctl task logs example-001 --follow
agentctl task open example-001
agentctl task stop example-001
agentctl task delete example-001
agentctl task cleanup --dry-run
agentctl task cleanup
```

Autonomous runs persist their Codex session in the task sandbox. After a run
finishes, `task open` starts a stopped sandbox when necessary and resumes that
exact conversation in the Codex TUI, including its transcript and repository
state. A task that is still running must finish before it can be opened; use
`task logs --follow` in the meantime. Prepared tasks without an autonomous run
open a new Codex session.

`task stop` retains the workspace and persisted Codex session. `task delete`
requires confirmation because it permanently deletes both.

## Automatic cleanup

Cleanup is disabled by default. To enable it, change the generated `cleanup`
object in `config.json`:

```json
"cleanup": {
  "enabled": true,
  "success_retention_hours": 24,
  "failure_retention_hours": 168,
  "stop_terminal_immediately": true
}
```

The issue poller applies the same policy after reconciliation. Active and
manually stopped tasks, untracked sandboxes, and the persistent
`agentctl-issues` monitor are never automatic cleanup targets.

## Trust boundary

Run agentctl only on a trusted host account. The host process can create, stop,
and delete OpenShell sandboxes and attach configured providers. Agents never
receive the host's OpenShell control credentials.

Each task receives exactly one built-in GitHub provider and one built-in Codex
provider. The GitHub provider's baseline permits read, clone, and fetch; the
task policy adds push and pull-request creation only for the selected
repository. Package installation is limited to the registries declared in the
task policy.

## Known limits

- GitHub is the only supported repository host.
- Project names are limited to 15 characters so generated task IDs fit
  OpenShell's sandbox-name limit.
- Empty repositories receive an initialization commit on the configured base
  branch before the first task branch is created.
- Task and issue allocation uses an advisory host lock; dry runs do not reserve
  task IDs.
- General web access, idle shutdown, and external queues are intentionally out
  of scope.
- Failed clones, setup commands, agent runs, and checks retain their sandbox for
  inspection until cleanup policy removes it.

## Upgrading from an older schema

Version 0.9 intentionally does not migrate earlier configuration or state.
After installing the new executable, disable polling and reinitialize:

```bash
systemctl --user disable --now agentctl-issues.timer

agentctl init --force \
  --image localhost/agentctl-codex:0.1 \
  --provider github \
  --provider codex \
  --model gpt-5.6-sol \
  --cpu 2 \
  --memory 4Gi \
  --issue-org YOUR-ORG \
  --issue-assignee YOUR-AGENT

agentctl project add example \
  --repo YOUR-ORG/YOUR-REPO \
  --base-branch main \
  --github-environment staging

agentctl issue enable --provider github --interval 60 --max-active 3
```

`init --force` replaces agentctl's config and task/issue state files. It does
not delete existing OpenShell sandboxes; inspect or remove obsolete sandboxes
separately before reusing their generated task names.

## Development

Run the test suite and syntax check:

```bash
python3 -m unittest -v
python3 -m py_compile agentctl
```

## License

agentctl is available under the [MIT License](LICENSE).
