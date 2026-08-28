import importlib.machinery
import importlib.util
import base64
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path


SCRIPT = Path(__file__).with_name("agentctl")
loader = importlib.machinery.SourceFileLoader("agentctl_module", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
agentctl = importlib.util.module_from_spec(spec)
loader.exec_module(agentctl)


class SlugTests(unittest.TestCase):
    def test_slug_normalizes_prompt(self):
        self.assertEqual(
            agentctl.slug("Add password-reset emails!"),
            "add-password-reset-emails",
        )

    def test_slug_has_fallback(self):
        self.assertEqual(agentctl.slug("---"), "task")

    def test_one_line_collapses_whitespace_and_limits_title(self):
        self.assertEqual(agentctl.one_line(" First\n  second "), "First second")
        self.assertEqual(agentctl.one_line("abcdef", 4), "abcd")

    def test_environment_text_encoding_is_single_line_and_round_trips(self):
        value = "First line\nSecond line\n\N{SNOWMAN}"
        encoded = agentctl.encode_environment_text(value)
        self.assertNotIn("\n", encoded)
        self.assertEqual(base64.b64decode(encoded).decode("utf-8"), value)

    def test_project_name_rejects_transformation(self):
        with self.assertRaises(agentctl.AgentCtlError):
            agentctl.project_name("Foo Bar")

    def test_project_name_respects_openshell_task_name_limit(self):
        self.assertEqual(agentctl.project_name("abcdefghijklmno"), "abcdefghijklmno")
        with self.assertRaises(agentctl.AgentCtlError):
            agentctl.project_name("abcdefghijklmnop")


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.original_config = agentctl.CONFIG_PATH
        self.original_state = agentctl.STATE_PATH
        self.original_systemd = agentctl.SYSTEMD_USER_DIR
        root = Path(self.temporary.name)
        agentctl.CONFIG_PATH = root / "config.json"
        agentctl.STATE_PATH = root / "tasks.json"
        agentctl.SYSTEMD_USER_DIR = root / "systemd"

    def tearDown(self):
        agentctl.CONFIG_PATH = self.original_config
        agentctl.STATE_PATH = self.original_state
        agentctl.SYSTEMD_USER_DIR = self.original_systemd
        self.temporary.cleanup()

    @staticmethod
    def init_args(**overrides):
        values = {
            "image": "localhost/agentctl-codex:0.1",
            "cpu": "2",
            "memory": "4Gi",
            "model": "gpt-5.6-sol",
            "provider": ["github", "codex"],
            "issue_org": "example-org",
            "issue_assignee": "agent-bot",
            "force": False,
        }
        values.update(overrides)
        return type("Args", (), values)()

    def test_init_persists_required_issue_identity_and_current_schemas(self):
        agentctl.cmd_init(self.init_args())
        config = agentctl.load_config()
        state = agentctl.load_state()
        self.assertEqual(config["version"], agentctl.CONFIG_SCHEMA_VERSION)
        self.assertEqual(config["issues"]["org"], "example-org")
        self.assertEqual(config["issues"]["assignee"], "agent-bot")
        self.assertFalse(config["issues"]["enabled"])
        self.assertTrue(config["defaults"]["github_variables"])
        self.assertEqual(state["version"], agentctl.STATE_SCHEMA_VERSION)

    def test_init_parser_can_disable_github_variables(self):
        args = agentctl.parser().parse_args(
            [
                "init",
                "--issue-org",
                "example-org",
                "--issue-assignee",
                "agent-bot",
                "--no-github-variables",
            ]
        )
        self.assertFalse(args.github_variables)

    def test_init_parser_requires_issue_identity(self):
        with self.assertRaises(SystemExit):
            agentctl.parser().parse_args(["init"])

    def test_init_rejects_blank_issue_identity_before_writing(self):
        with self.assertRaisesRegex(agentctl.AgentCtlError, "must not be blank"):
            agentctl.cmd_init(self.init_args(issue_org=" "))
        self.assertFalse(agentctl.CONFIG_PATH.exists())
        self.assertFalse(agentctl.STATE_PATH.exists())

    def test_old_config_and_state_schemas_require_reinitialization(self):
        agentctl.cmd_init(self.init_args())
        config = json.loads(agentctl.CONFIG_PATH.read_text())
        config["version"] = agentctl.CONFIG_SCHEMA_VERSION - 1
        agentctl.write_json(agentctl.CONFIG_PATH, config)
        with self.assertRaisesRegex(agentctl.AgentCtlError, "init --force"):
            agentctl.load_config()

        agentctl.cmd_init(self.init_args(force=True))
        state = json.loads(agentctl.STATE_PATH.read_text())
        state["version"] = agentctl.STATE_SCHEMA_VERSION - 1
        agentctl.write_json(agentctl.STATE_PATH, state)
        with self.assertRaisesRegex(agentctl.AgentCtlError, "init --force"):
            agentctl.load_state()

    def test_issue_enable_uses_identity_configured_by_init(self):
        agentctl.cmd_init(self.init_args())
        original_monitor = agentctl.ensure_issue_monitor
        original_run = agentctl.run
        original_capture = agentctl.run_capture
        monitor_configs = []
        try:
            agentctl.ensure_issue_monitor = lambda config, **kwargs: monitor_configs.append(
                config
            )
            agentctl.run = lambda *args, **kwargs: None
            agentctl.run_capture = lambda command, **kwargs: subprocess.CompletedProcess(
                command, 0, "yes\n", ""
            )
            agentctl.cmd_issue_enable(
                type(
                    "Args",
                    (),
                    {"provider": "github", "interval": 60, "max_active": 3},
                )()
            )
        finally:
            agentctl.ensure_issue_monitor = original_monitor
            agentctl.run = original_run
            agentctl.run_capture = original_capture
        config = agentctl.load_config()
        self.assertTrue(config["issues"]["enabled"])
        self.assertEqual(config["issues"]["org"], "example-org")
        self.assertEqual(config["issues"]["assignee"], "agent-bot")
        self.assertEqual(monitor_configs[0]["issues"], config["issues"])


class RepositoryTests(unittest.TestCase):
    def test_owner_repo(self):
        self.assertEqual(agentctl.normalize_repo("owner/repo"), "owner/repo")

    def test_https_url(self):
        self.assertEqual(
            agentctl.normalize_repo("https://github.com/owner/repo.git"),
            "owner/repo",
        )

    def test_rejects_non_github_host(self):
        with self.assertRaises(agentctl.AgentCtlError):
            agentctl.normalize_repo("https://example.com/owner/repo")

    def test_clone_script_handles_empty_and_branch_pinned_repositories(self):
        script = agentctl.build_clone_script("owner/repo", "main", "/sandbox/work")
        self.assertIn("git ls-remote --exit-code --heads", script)
        self.assertIn("refs/heads/main", script)
        self.assertIn("git clone https://github.com/owner/repo.git /sandbox/work", script)
        self.assertIn("git clone --branch main --single-branch", script)
        self.assertNotIn("--jq .size", script)

    def test_empty_repository_bootstrap_creates_configured_base(self):
        script = agentctl.build_empty_repo_bootstrap_script("main")
        self.assertIn(agentctl.EMPTY_REPO_PATH, script)
        self.assertIn("git commit --allow-empty", script)
        self.assertIn("git push --set-upstream origin main", script)


class GitHubVariableTests(unittest.TestCase):
    @staticmethod
    def config(enabled=True):
        return {"defaults": {"github_variables": enabled}}

    def test_project_environment_inherits_selector_or_explicitly_opts_out(self):
        inherited = agentctl.project_github_variable_settings(
            self.config(), {"github_variables": None, "github_environment": None}
        )
        self.assertEqual(inherited["source"], "repository")
        explicit = agentctl.project_github_variable_settings(
            self.config(False),
            {"github_variables": True, "github_environment": "production"},
        )
        self.assertEqual(explicit["environment"], "production")
        disabled = agentctl.project_github_variable_settings(
            self.config(), {"github_variables": False, "github_environment": None}
        )
        self.assertFalse(disabled["enabled"])

    def test_generator_applies_precedence_and_writes_shell_safe_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def response(name, variables):
                path = root / name
                path.write_text(json.dumps([{"variables": variables}]))
                return path

            org = response(
                "org.json",
                [
                    {"name": "SHARED", "value": "organization"},
                    {"name": "ORG_ONLY", "value": "yes"},
                ],
            )
            repo = response(
                "repo.json",
                [
                    {"name": "SHARED", "value": "repository"},
                    {"name": "AGENTCTL_ENVIRONMENT", "value": "staging"},
                    {"name": "QUOTED", "value": "first'line\nsecond"},
                ],
            )
            environment = response(
                "environment.json", [{"name": "SHARED", "value": "environment"}]
            )
            output = root / "exports"
            result_path = root / "selected-environment"
            env = os.environ.copy()
            env.update(
                {
                    "AGENTCTL_REPO_VARIABLES_JSON": str(repo),
                    "AGENTCTL_ORG_VARIABLES_JSON": str(org),
                    "AGENTCTL_ENV_VARIABLES_JSON": str(environment),
                    "AGENTCTL_ENVIRONMENT_RESULT": str(result_path),
                    "AGENTCTL_VARIABLES_OUTPUT": str(output),
                    "AGENTCTL_GITHUB_ENVIRONMENT_SOURCE": "repository",
                    "AGENTCTL_GITHUB_ENVIRONMENT": "",
                }
            )
            subprocess.run(
                ["node", "-e", agentctl.build_github_variables_generator()],
                check=True,
                env=env,
            )
            loaded = subprocess.run(
                [
                    "/bin/bash",
                    "-c",
                    '. "$VARIABLE_FILE"; printf "%s\\0%s\\0%s\\0%s" '
                    '"$SHARED" "$ORG_ONLY" "$QUOTED" "${AGENTCTL_ENVIRONMENT-unset}"',
                ],
                check=True,
                capture_output=True,
                env=os.environ | {"VARIABLE_FILE": str(output)},
            ).stdout.split(b"\0")
            selected = result_path.read_text()
        self.assertEqual(loaded[0], b"environment")
        self.assertEqual(loaded[1], b"yes")
        self.assertEqual(loaded[2], b"first'line\nsecond")
        self.assertEqual(loaded[3], b"unset")
        self.assertEqual(selected, "staging\n")

    def test_generator_rejects_reserved_environment_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            empty = root / "empty.json"
            bad = root / "bad.json"
            empty.write_text(json.dumps([{"variables": []}]))
            bad.write_text(
                json.dumps([{"variables": [{"name": "NODE_OPTIONS", "value": "x"}]}])
            )
            env = os.environ | {
                "AGENTCTL_REPO_VARIABLES_JSON": str(bad),
                "AGENTCTL_ORG_VARIABLES_JSON": str(empty),
                "AGENTCTL_ENV_VARIABLES_JSON": str(empty),
                "AGENTCTL_ENVIRONMENT_RESULT": str(root / "selected"),
                "AGENTCTL_VARIABLES_OUTPUT": str(root / "exports"),
                "AGENTCTL_GITHUB_ENVIRONMENT_SOURCE": "explicit",
                "AGENTCTL_GITHUB_ENVIRONMENT": "staging",
            }
            result = subprocess.run(
                ["node", "-e", agentctl.build_github_variables_generator()],
                capture_output=True,
                text=True,
                env=env,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reserved environment name", result.stderr)

    def test_refresh_fetches_all_scopes_with_pagination(self):
        script = agentctl.build_github_variables_refresh_script()
        self.assertIn("actions/organization-variables", script)
        self.assertIn("actions/variables", script)
        self.assertIn("/environments/$encoded_environment/variables", script)
        self.assertGreaterEqual(script.count("--paginate --slurp"), 3)
        self.assertIn(agentctl.GITHUB_VARIABLES_PATH, script)

    def test_issue_preflight_reads_repository_selector_and_checks_every_scope(self):
        calls = []
        original = agentctl.monitor_gh
        try:
            def monitor(command):
                calls.append(command)
                stdout = "staging\n" if "--jq" in command else ""
                return subprocess.CompletedProcess(command, 0, stdout, "")

            agentctl.monitor_gh = monitor
            selected = agentctl.preflight_issue_github_variables(
                self.config(),
                {
                    "repo": "owner/repo",
                    "github_variables": None,
                    "github_environment": None,
                },
            )
        finally:
            agentctl.monitor_gh = original
        self.assertEqual(selected, "staging")
        joined = "\n".join(" ".join(call) for call in calls)
        self.assertIn("actions/organization-variables", joined)
        self.assertIn("actions/variables", joined)
        self.assertIn("environments/staging/variables", joined)


class RepositoryProjectConfigTests(unittest.TestCase):
    def test_parses_supported_project_yaml(self):
        config = agentctl.parse_project_yaml(
            """\
# Repository-owned agent configuration
setup: ./scripts/agent-setup
check: ./scripts/agent-check
resources:
  cpu: 2
  memory: 4Gi
"""
        )
        self.assertEqual(config["setup"], "./scripts/agent-setup")
        self.assertEqual(config["check"], "./scripts/agent-check")
        self.assertEqual(config["resources"], {"cpu": "2", "memory": "4Gi"})

    def test_rejects_unknown_keys_and_invalid_resources(self):
        with self.assertRaises(agentctl.AgentCtlError):
            agentctl.parse_project_yaml("image: untrusted\n")
        with self.assertRaises(agentctl.AgentCtlError):
            agentctl.parse_project_yaml("resources:\n  memory: lots\n")

    def test_explicit_host_settings_override_repository_config(self):
        config = {
            "defaults": {
                "image": "base",
                "cpu": "2",
                "memory": "4Gi",
                "model": "model",
                "providers": ["github"],
            },
            "projects": {
                "repo": {
                    "repo": "owner/repo",
                    "base_branch": "main",
                    "setup": None,
                    "check": "host-check",
                    "image": None,
                    "cpu": None,
                    "memory": "8Gi",
                    "model": None,
                    "providers": [],
                }
            },
        }
        merged = agentctl.project_settings(
            config,
            "repo",
            {
                "setup": "repo-setup",
                "check": "repo-check",
                "resources": {"cpu": "1", "memory": "1Gi"},
            },
        )
        self.assertEqual(merged["setup"], "repo-setup")
        self.assertEqual(merged["check"], "host-check")
        self.assertEqual(merged["cpu"], "1")
        self.assertEqual(merged["memory"], "8Gi")

    def test_project_config_policy_is_read_only_and_path_scoped(self):
        policy = agentctl.PROJECT_CONFIG_POLICY_YAML
        self.assertIn('method: GET, path: "/repos/**/contents/.agent/project.yaml*"', policy)
        self.assertNotIn("method: POST", policy)
        self.assertNotIn("git-receive-pack", policy)

    def test_loads_project_yaml_from_base_branch_contents_api(self):
        source = "setup: ./scripts/setup\nresources:\n  cpu: 1.5\n"
        body = {
            "type": "file",
            "encoding": "base64",
            "size": len(source.encode()),
            "content": base64.b64encode(source.encode()).decode(),
        }
        output = "HTTP/1.1 200 OK\n\n" + json.dumps(body)
        calls = []
        original_reader = agentctl.ensure_project_config_reader
        original_exec = agentctl.exec_capture
        try:
            agentctl.ensure_project_config_reader = lambda *args, **kwargs: "reader"
            agentctl.exec_capture = lambda sandbox, command, **kwargs: (
                calls.append((sandbox, command, kwargs))
                or subprocess.CompletedProcess(command, 0, output, "")
            )
            loaded = agentctl.load_repository_project_config(
                {},
                {
                    "repo": "owner/repo",
                    "base_branch": "feature/config",
                    "providers": ["github"],
                },
            )
        finally:
            agentctl.ensure_project_config_reader = original_reader
            agentctl.exec_capture = original_exec
        self.assertEqual(loaded["setup"], "./scripts/setup")
        self.assertEqual(loaded["resources"]["cpu"], "1.5")
        self.assertIn("?ref=feature%2Fconfig", calls[0][1][-1])


class WorkerScriptTests(unittest.TestCase):
    def test_codex_auth_uses_gateway_placeholders_and_parseable_id_token(self):
        with tempfile.TemporaryDirectory() as directory:
            env = os.environ.copy()
            env.update(
                {
                    "CODEX_HOME": directory,
                    "CODEX_AUTH_ACCESS_TOKEN": "access-placeholder",
                    "CODEX_AUTH_REFRESH_TOKEN": "refresh-placeholder",
                    "CODEX_AUTH_ACCOUNT_ID": "account-placeholder",
                }
            )
            subprocess.run(
                ["/bin/bash", "-c", agentctl.build_codex_auth_script()],
                check=True,
                env=env,
            )
            auth = json.loads((Path(directory) / "auth.json").read_text())
        self.assertEqual(auth["auth_mode"], "chatgpt")
        self.assertEqual(auth["tokens"]["access_token"], "access-placeholder")
        self.assertEqual(auth["tokens"]["refresh_token"], "refresh-placeholder")
        self.assertEqual(auth["tokens"]["account_id"], "account-placeholder")
        self.assertEqual(len(auth["tokens"]["id_token"].split(".")), 3)

    def test_worker_is_only_a_retained_supervisor(self):
        script = agentctl.build_worker_script()
        self.assertEqual(script, "mkdir -p /sandbox/.agentctl; exec sleep infinity")

    def test_worker_decodes_prompt_from_single_line_environment_value(self):
        script = agentctl.build_agent_script()
        self.assertIn("AGENTCTL_PROMPT_B64", script)
        self.assertIn("AGENTCTL_MODEL", script)
        self.assertIn("codex exec", script)
        self.assertIn("--sandbox danger-full-access", script)
        self.assertIn("--json", script)
        self.assertNotIn("--ephemeral", script)
        self.assertIn(agentctl.CODEX_EVENTS_PATH, script)
        self.assertIn(agentctl.CODEX_SESSION_ID_PATH, script)
        self.assertIn("thread.started", script)
        self.assertIn('rm -f "$CODEX_HOME/auth.json"', script)
        self.assertIn("base64 --decode", script)
        self.assertIn("| tee /sandbox/.agentctl/agent.log", script)
        self.assertIn("PIPESTATUS[0]", script)
        self.assertIn("git add -A", script)
        self.assertIn('git commit -m "$AGENTCTL_COMMIT_MESSAGE"', script)
        self.assertIn('git push --set-upstream origin "$AGENTCTL_BRANCH"', script)
        self.assertIn('gh api --method POST "repos/$AGENTCTL_REPO/pulls"', script)
        self.assertIn("AGENTCTL_PR_BODY_B64", script)
        self.assertIn("AGENTCTL_CHECK_B64", script)
        self.assertIn(agentctl.GITHUB_VARIABLES_PATH, script)
        self.assertIn("agentctl: verifying task", script)
        self.assertLess(script.index("run_check 2>&1"), script.index("commit_and_push 2>&1"))
        self.assertLess(script.rindex(agentctl.GITHUB_VARIABLES_PATH), script.index("commit_and_push()"))
        self.assertIn('--raw-field "body=$pr_body"', script)
        self.assertNotIn('body=$AGENTCTL_PR_BODY"', script)
        self.assertIn('> /sandbox/.agentctl/pr-url', script)
        self.assertIn(agentctl.NO_CHANGES_PATH, script)
        self.assertIn('"${AGENTCTL_CREATE_PR:-1}"', script)
        self.assertIn('"${AGENTCTL_PUSH:-1}"', script)
        prompt = agentctl.build_agent_prompt(
            {
                "id": "foo-001",
                "branch": "agent/foo-001-test",
                "prompt": "First line\nSecond line",
            },
            {},
        )
        encoded = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
        self.assertNotIn("\n", encoded)
        self.assertEqual(base64.b64decode(encoded).decode("utf-8"), prompt)

    def test_codex_event_formatter_records_session_and_keeps_output_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            events_path = Path(directory) / "events.log"
            session_path = Path(directory) / "session-id"
            env = os.environ.copy()
            env.update(
                {
                    "AGENTCTL_CODEX_EVENTS_PATH": str(events_path),
                    "AGENTCTL_CODEX_SESSION_ID_PATH": str(session_path),
                }
            )
            session_id = "0199a213-81c0-7800-8aa1-bbab2a035a53"
            events = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": session_id}),
                    json.dumps(
                        {
                            "type": "item.completed",
                            "item": {"type": "agent_message", "text": "Finished work."},
                        }
                    ),
                ]
            )
            result = subprocess.run(
                ["node", "-e", agentctl.build_codex_event_formatter()],
                input=events + "\n",
                text=True,
                capture_output=True,
                check=True,
                env=env,
            )
            self.assertEqual(session_path.read_text(), session_id + "\n")
            self.assertEqual(events_path.read_text(), events + "\n")
            self.assertIn(f"agentctl: Codex session {session_id}", result.stdout)
            self.assertIn("Finished work.", result.stdout)

    def test_interactive_script_resumes_exact_persisted_session(self):
        script = agentctl.build_interactive_agent_script("gpt-5.6-sol")
        self.assertIn(f"[ -s {agentctl.CODEX_SESSION_ID_PATH} ]", script)
        self.assertIn("codex resume --model gpt-5.6-sol", script)
        self.assertIn('"$session_id"', script)
        self.assertIn("no persisted Codex session", script)
        self.assertIn("codex --model gpt-5.6-sol", script)
        self.assertIn('rm -f "$CODEX_HOME/auth.json"', script)
        self.assertIn(agentctl.GITHUB_VARIABLES_PATH, script)

    def test_task_open_rejects_concurrent_autonomous_session(self):
        original = agentctl.require_task
        try:
            agentctl.require_task = lambda task_id: {
                "id": task_id,
                "phase": "running",
            }
            with self.assertRaisesRegex(agentctl.AgentCtlError, "still running"):
                agentctl.cmd_task_open(type("Args", (), {"task": "foo-001"})())
        finally:
            agentctl.require_task = original

    def test_task_policy_update_is_repository_scoped(self):
        calls = []
        original = agentctl.run

        def record(command, **kwargs):
            policy = Path(command[command.index("--policy") + 1]).read_text()
            calls.append((command, kwargs, policy))

        try:
            agentctl.run = record
            agentctl.configure_task_policy("foo-001", "owner/repo")
        finally:
            agentctl.run = original

        self.assertEqual(len(calls), 1)
        command, _, policy = calls[0]
        self.assertEqual(command[:4], ["openshell", "policy", "set", "foo-001"])
        self.assertIn("--wait", command)
        self.assertIn("host: registry.npmjs.org", policy)
        self.assertIn("allow_encoded_slash: true", policy)
        self.assertIn("path: /usr/bin/npm", policy)
        self.assertIn("host: pypi.org", policy)
        self.assertIn('path: "/owner/repo.git/git-receive-pack"', policy)
        self.assertIn('path: "/repos/owner/repo/pulls"', policy)
        self.assertNotIn('/other/repo.git/git-receive-pack', policy)

class ProviderValidationTests(unittest.TestCase):
    def test_requires_v2_and_builtin_provider_types(self):
        original = agentctl.run_capture
        responses = {
            "settings": {"settings": {"providers_v2_enabled": "true"}},
            "provider": [
                {
                    "name": "github",
                    "type": "github",
                    "credential_keys": ["GITHUB_TOKEN"],
                },
                {
                    "name": "codex",
                    "type": "codex",
                    "credential_keys": [
                        "CODEX_AUTH_ACCESS_TOKEN",
                        "CODEX_AUTH_REFRESH_TOKEN",
                        "CODEX_AUTH_ACCOUNT_ID",
                        "CODEX_AUTH_ID_TOKEN",
                    ],
                },
            ],
        }

        def capture(command, **kwargs):
            key = "settings" if "settings" in command else "provider"
            return subprocess.CompletedProcess(command, 0, json.dumps(responses[key]), "")

        try:
            agentctl.run_capture = capture
            agentctl.require_providers_v2()
            agentctl.validate_task_providers(["github", "codex"])
            agentctl.validate_github_provider("github")
        finally:
            agentctl.run_capture = original

    def test_unset_v2_fails_with_actionable_error(self):
        original = agentctl.run_capture
        try:
            agentctl.run_capture = lambda command, **kwargs: subprocess.CompletedProcess(
                command,
                0,
                json.dumps({"settings": {"providers_v2_enabled": "<unset>"}}),
                "",
            )
            with self.assertRaisesRegex(agentctl.AgentCtlError, "settings set --global"):
                agentctl.require_providers_v2()
        finally:
            agentctl.run_capture = original


class IssueHelperTests(unittest.TestCase):
    def test_parse_included_github_response(self):
        status, headers, body = agentctl.parse_included_response(
            'HTTP/1.1 200 OK\r\nETag: "abc"\r\n\r\n{"items": []}\n'
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["etag"], '"abc"')
        self.assertEqual(body, {"items": []})

    def test_repository_from_api_url(self):
        self.assertEqual(
            agentctl.repository_from_api_url(
                "https://api.github.com/repos/example-org/hello-world"
            ),
            "example-org/hello-world",
        )

    def test_automatic_project_name_handles_collision(self):
        config = {"projects": {"hello-world": {"repo": "other/hello-world"}}}
        name = agentctl.automatic_project_name(
            config, "example-org/hello-world"
        )
        self.assertLessEqual(len(name), 15)
        self.assertNotEqual(name, "hello-world")
        self.assertTrue(name.startswith("hello-wor"))

    def test_issue_prompt_contains_selected_content(self):
        prompt = agentctl.build_issue_prompt(
            {
                "repo": "owner/repo",
                "number": 42,
                "html_url": "https://github.com/owner/repo/issues/42",
                "title": "Fix it",
                "body": "Detailed requirements",
                "labels": [{"name": "bug"}, {"name": "urgent"}],
            }
        )
        self.assertIn("owner/repo#42", prompt)
        self.assertIn("Detailed requirements", prompt)
        self.assertIn("bug, urgent", prompt)

    def test_systemd_timer_uses_configured_interval(self):
        service, timer = agentctl.systemd_unit_text(60)
        self.assertIn("issue poll", service)
        self.assertIn("OnActiveSec=30s", timer)
        self.assertIn("OnUnitInactiveSec=60s", timer)
        self.assertIn("AccuracySec=1s", timer)
        self.assertNotIn("OnBootSec", timer)
        self.assertNotIn("OnUnitActiveSec", timer)
        self.assertNotIn("Persistent", timer)

    def test_issue_monitor_policy_allows_only_exact_comment_write(self):
        policy = agentctl.ISSUE_MONITOR_POLICY_YAML
        self.assertIn('method: POST, path: "/repos/**/issues/*/comments"', policy)
        self.assertNotIn("git-receive-pack", policy)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.original_state = agentctl.STATE_PATH
        self.original_config = agentctl.CONFIG_PATH
        agentctl.STATE_PATH = Path(self.temporary.name) / "tasks.json"
        agentctl.CONFIG_PATH = Path(self.temporary.name) / "config.json"
        agentctl.write_json(
            agentctl.CONFIG_PATH,
            {
                "version": agentctl.CONFIG_SCHEMA_VERSION,
                "defaults": {"github_variables": True},
                "projects": {},
                "issues": {
                    "enabled": False,
                    "org": "example-org",
                    "assignee": "agent-bot",
                },
                "cleanup": {
                    "enabled": True,
                    "success_retention_hours": 24,
                    "failure_retention_hours": 168,
                    "stop_terminal_immediately": True,
                },
            },
        )

    def tearDown(self):
        agentctl.STATE_PATH = self.original_state
        agentctl.CONFIG_PATH = self.original_config
        self.temporary.cleanup()

    @staticmethod
    def task(task_id, phase, created_at, finished_at=None, **extra):
        task = {
            "id": task_id,
            "sandbox": task_id,
            "project": "repo",
            "branch": f"agent/{task_id}",
            "phase": phase,
            "created_at": created_at,
            "updated_at": created_at,
        }
        if finished_at:
            task["finished_at"] = finished_at
        task.update(extra)
        return task

    def write_tasks(self, *tasks):
        agentctl.write_json(
            agentctl.STATE_PATH,
            {
                "version": agentctl.STATE_SCHEMA_VERSION,
                "counters": {},
                "tasks": {task["id"]: task for task in tasks},
                "issues": {},
                "issue_cache": {},
            },
        )

    def test_cleanup_applies_retention_and_preserves_non_terminal_tasks(self):
        self.write_tasks(
            self.task(
                "success-old",
                "succeeded",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T01:00:00+00:00",
            ),
            self.task(
                "failure-recent",
                "failed",
                "2026-01-09T00:00:00+00:00",
                "2026-01-09T01:00:00+00:00",
            ),
            self.task("manual-stop", "stopped", "2026-01-01T00:00:00+00:00"),
            self.task("active", "running", "2026-01-09T00:00:00+00:00"),
            self.task("missing-error", "error", "2026-01-01T00:00:00+00:00"),
        )
        records = [
            {"name": "success-old", "phase": "Ready"},
            {"name": "failure-recent", "phase": "Ready"},
            {"name": "manual-stop", "phase": "Stopped"},
            {"name": "active", "phase": "Ready"},
        ]
        calls = []
        original_list = agentctl.list_sandboxes
        original_run = agentctl.run
        try:
            agentctl.list_sandboxes = lambda: records
            agentctl.run = lambda command, **kwargs: calls.append((command, kwargs))
            summary = agentctl.cleanup_tasks(
                current_time=datetime(2026, 1, 10, tzinfo=timezone.utc)
            )
        finally:
            agentctl.list_sandboxes = original_list
            agentctl.run = original_run

        self.assertEqual(summary["deleted"], 1)
        self.assertEqual(summary["stopped"], 1)
        self.assertEqual(summary["missing"], 1)
        self.assertEqual(
            [call[0][1:3] for call in calls],
            [["sandbox", "delete"], ["sandbox", "stop"]],
        )
        state = agentctl.load_state()["tasks"]
        self.assertEqual(state["success-old"]["phase"], "deleted")
        self.assertEqual(state["success-old"]["result_phase"], "succeeded")
        self.assertEqual(state["failure-recent"]["phase"], "failed")
        self.assertIn("sandbox_stopped_at", state["failure-recent"])
        self.assertEqual(state["missing-error"]["phase"], "deleted")
        self.assertEqual(state["missing-error"]["result_phase"], "error")
        self.assertEqual(state["manual-stop"]["phase"], "stopped")
        self.assertEqual(state["active"]["phase"], "running")

    def test_cleanup_dry_run_does_not_mutate_or_call_openshell(self):
        task = self.task(
            "success",
            "succeeded",
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T01:00:00+00:00",
        )
        self.write_tasks(task)
        before = agentctl.STATE_PATH.read_text()
        calls = []
        original_list = agentctl.list_sandboxes
        original_run = agentctl.run
        try:
            agentctl.list_sandboxes = lambda: [{"name": "success", "phase": "Ready"}]
            agentctl.run = lambda command, **kwargs: calls.append(command)
            summary = agentctl.cleanup_tasks(
                dry_run=True,
                current_time=datetime(2026, 1, 3, tzinfo=timezone.utc),
            )
        finally:
            agentctl.list_sandboxes = original_list
            agentctl.run = original_run
        self.assertEqual(summary["deleted"], 1)
        self.assertEqual(calls, [])
        self.assertEqual(agentctl.STATE_PATH.read_text(), before)

    def test_cleanup_operation_failure_is_recorded_and_does_not_block_next_task(self):
        self.write_tasks(
            self.task(
                "stop-fails",
                "succeeded",
                "2026-01-09T00:00:00+00:00",
                "2026-01-09T01:00:00+00:00",
            ),
            self.task(
                "stop-works",
                "succeeded",
                "2026-01-09T00:01:00+00:00",
                "2026-01-09T01:01:00+00:00",
            ),
        )
        original_list = agentctl.list_sandboxes
        original_run = agentctl.run
        try:
            agentctl.list_sandboxes = lambda: [
                {"name": "stop-fails", "phase": "Ready"},
                {"name": "stop-works", "phase": "Ready"},
            ]

            def stop(command, **kwargs):
                if command[-1] == "stop-fails":
                    raise agentctl.AgentCtlError("simulated stop failure")

            agentctl.run = stop
            summary = agentctl.cleanup_tasks(
                current_time=datetime(2026, 1, 9, 2, tzinfo=timezone.utc)
            )
        finally:
            agentctl.list_sandboxes = original_list
            agentctl.run = original_run
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(summary["stopped"], 1)
        state = agentctl.load_state()["tasks"]
        self.assertIn("simulated stop failure", state["stop-fails"]["cleanup_error"])
        self.assertIn("sandbox_stopped_at", state["stop-works"])

    def test_missing_cleanup_setting_is_rejected(self):
        config = agentctl.load_config()
        config["cleanup"].pop("enabled")
        with self.assertRaises(agentctl.AgentCtlError):
            agentctl.cleanup_settings(config)

    def test_cleanup_settings_reject_negative_retention(self):
        config = agentctl.load_config()
        config["cleanup"]["failure_retention_hours"] = -1
        with self.assertRaises(agentctl.AgentCtlError):
            agentctl.cleanup_settings(config)

    def test_logs_temporarily_restart_auto_stopped_sandbox(self):
        task = self.task(
            "success",
            "succeeded",
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T01:00:00+00:00",
            sandbox_stopped_at="2026-01-01T02:00:00+00:00",
        )
        self.write_tasks(task)
        run_calls = []
        exec_calls = []
        original_list = agentctl.list_sandboxes
        original_run = agentctl.run
        original_exec = agentctl.exec_in
        try:
            agentctl.list_sandboxes = lambda: [{"name": "success", "phase": "Stopped"}]
            agentctl.run = lambda command, **kwargs: run_calls.append(command)
            agentctl.exec_in = lambda *args, **kwargs: exec_calls.append((args, kwargs))
            agentctl.cmd_task_logs(
                type("Args", (), {"task": "success", "lines": 20, "follow": False})()
            )
        finally:
            agentctl.list_sandboxes = original_list
            agentctl.run = original_run
            agentctl.exec_in = original_exec
        self.assertEqual(
            [call[1:3] for call in run_calls],
            [["sandbox", "start"], ["sandbox", "stop"]],
        )
        self.assertEqual(len(exec_calls), 1)


class IssueStateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.original_state = agentctl.STATE_PATH
        self.original_config = agentctl.CONFIG_PATH
        agentctl.STATE_PATH = Path(self.temporary.name) / "tasks.json"
        agentctl.CONFIG_PATH = Path(self.temporary.name) / "config.json"
        agentctl.write_json(
            agentctl.CONFIG_PATH,
            {
                "version": agentctl.CONFIG_SCHEMA_VERSION,
                "defaults": {"github_variables": True},
                "projects": {},
                "cleanup": {
                    "enabled": False,
                    "success_retention_hours": 24,
                    "failure_retention_hours": 168,
                    "stop_terminal_immediately": True,
                },
                "issues": {
                    "enabled": True,
                    "org": "owner",
                    "assignee": "bot",
                    "provider": "github",
                    "max_active": 3,
                },
            },
        )
        agentctl.write_json(
            agentctl.STATE_PATH,
            {
                "version": agentctl.STATE_SCHEMA_VERSION,
                "counters": {},
                "tasks": {},
                "issues": {},
                "issue_cache": {},
            },
        )

    def tearDown(self):
        agentctl.STATE_PATH = self.original_state
        agentctl.CONFIG_PATH = self.original_config
        self.temporary.cleanup()

    @staticmethod
    def issue(key="I_1"):
        return {
            "issue_key": key,
            "node_id": key,
            "repo": "owner/repo",
            "number": 1,
            "title": "Do the work",
            "body": "Body",
            "labels": [],
            "html_url": "https://github.com/owner/repo/issues/1",
            "created_at": "2026-01-01T00:00:00Z",
        }

    def test_sync_deduplicates_and_cancels_unassigned_queue(self):
        agentctl.sync_discovered_issues([self.issue()])
        agentctl.sync_discovered_issues([self.issue()])
        state = agentctl.load_state()
        self.assertEqual(len(state["issues"]), 1)
        self.assertEqual(state["issues"]["I_1"]["status"], "queued")

        agentctl.sync_discovered_issues([])
        self.assertEqual(
            agentctl.load_state()["issues"]["I_1"]["status"], "canceled"
        )

    def test_started_issue_is_not_canceled_when_unassigned(self):
        agentctl.sync_discovered_issues([self.issue()])
        agentctl.allocate_task(
            "repo", "Prompt", "issue-1", issue_key="I_1"
        )
        agentctl.sync_discovered_issues([])
        self.assertEqual(
            agentctl.load_state()["issues"]["I_1"]["status"], "starting"
        )

    def test_allocate_task_links_issue_atomically(self):
        agentctl.sync_discovered_issues([self.issue()])
        task = agentctl.allocate_task(
            "repo",
            "Prompt",
            "issue-1",
            issue_key="I_1",
            metadata={"source": "github-issue", "issue_key": "I_1"},
        )
        state = agentctl.load_state()
        self.assertEqual(state["issues"]["I_1"]["task_id"], task["id"])
        self.assertEqual(state["issues"]["I_1"]["attempts"], [task["id"]])
        self.assertEqual(state["issues"]["I_1"]["status"], "starting")

    def test_search_normalizes_issue_and_caches_response(self):
        body = {
            "total_count": 1,
            "incomplete_results": False,
            "items": [
                {
                    "node_id": "I_1",
                    "number": 7,
                    "title": "Task",
                    "body": "Body",
                    "labels": [],
                    "html_url": "https://github.com/owner/repo/issues/7",
                    "repository_url": "https://api.github.com/repos/owner/repo",
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ],
        }
        output = "HTTP/1.1 200 OK\nETag: abc\n\n" + json.dumps(body)
        original = agentctl.monitor_gh
        try:
            agentctl.monitor_gh = lambda command: subprocess.CompletedProcess(
                command, 0, output, ""
            )
            issues = agentctl.search_assigned_issues(
                {"org": "owner", "assignee": "bot"}
            )
        finally:
            agentctl.monitor_gh = original
        self.assertEqual(issues[0]["repo"], "owner/repo")
        self.assertEqual(issues[0]["issue_key"], "I_1")
        self.assertIn("assigned-search:1", agentctl.load_state()["issue_cache"])

    def test_poll_respects_capacity_across_all_active_tasks(self):
        issues = [self.issue(f"I_{number}") | {"number": number} for number in range(1, 4)]
        launched = []
        originals = {
            "require_providers_v2": agentctl.require_providers_v2,
            "ensure_issue_monitor": agentctl.ensure_issue_monitor,
            "reconcile_tasks": agentctl.reconcile_tasks,
            "retry_pending_issue_comments": agentctl.retry_pending_issue_comments,
            "search_assigned_issues": agentctl.search_assigned_issues,
            "ensure_project_for_issue": agentctl.ensure_project_for_issue,
            "launch_issue_task": agentctl.launch_issue_task,
        }
        try:
            agentctl.require_providers_v2 = lambda: None
            agentctl.ensure_issue_monitor = lambda config: None
            agentctl.reconcile_tasks = lambda **kwargs: 2
            agentctl.retry_pending_issue_comments = lambda: None
            agentctl.search_assigned_issues = lambda settings, **kwargs: issues
            agentctl.ensure_project_for_issue = lambda issue: "repo"
            agentctl.launch_issue_task = lambda issue, project: launched.append(
                issue["issue_key"]
            ) or True
            agentctl.cmd_issue_poll(type("Args", (), {"dry_run": False})())
        finally:
            for name, value in originals.items():
                setattr(agentctl, name, value)
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0], "I_1")

    def test_auto_project_requires_environment_selector_and_comments_once(self):
        agentctl.sync_discovered_issues([self.issue()])
        issue = agentctl.load_state()["issues"]["I_1"]
        comments = []
        original_json = agentctl.monitor_json
        original_gh = agentctl.monitor_gh
        original_comment = agentctl.post_issue_comment
        try:
            agentctl.monitor_json = lambda endpoint: {
                "archived": False,
                "default_branch": "main",
                "id": 123,
            }
            agentctl.monitor_gh = lambda command: subprocess.CompletedProcess(
                command, 0, "", ""
            )
            agentctl.post_issue_comment = lambda record, body: comments.append(body)
            self.assertIsNone(agentctl.ensure_project_for_issue(issue))
            self.assertIsNone(agentctl.ensure_project_for_issue(issue))
        finally:
            agentctl.monitor_json = original_json
            agentctl.monitor_gh = original_gh
            agentctl.post_issue_comment = original_comment
        state = agentctl.load_state()
        self.assertEqual(state["issues"]["I_1"]["status"], "configuration-required")
        self.assertEqual(agentctl.load_config()["projects"], {})
        self.assertEqual(len(comments), 1)
        self.assertIn("AGENTCTL_ENVIRONMENT", comments[0])

    def test_issue_launch_builds_closing_pr_and_start_comment(self):
        agentctl.sync_discovered_issues([self.issue()])
        captured = {}
        comments = []
        original_start = agentctl.cmd_task_start
        original_comment = agentctl.post_issue_comment
        try:
            agentctl.cmd_task_start = lambda args: captured.setdefault("args", args)
            agentctl.post_issue_comment = lambda issue, body: comments.append(body)
            self.assertTrue(
                agentctl.launch_issue_task(
                    agentctl.load_state()["issues"]["I_1"], "repo"
                )
            )
        finally:
            agentctl.cmd_task_start = original_start
            agentctl.post_issue_comment = original_comment
        self.assertIn("Closes #1", captured["args"].pr_body)
        self.assertIn("Issue #1: Do the work", captured["args"].pr_title)
        self.assertIn("started task", comments[0])
        self.assertEqual(
            agentctl.load_state()["issues"]["I_1"]["status"], "running"
        )

    def test_issue_preflight_failure_marks_allocated_task_error(self):
        agentctl.sync_discovered_issues([self.issue()])
        original_start = agentctl.cmd_task_start
        original_comment = agentctl.post_issue_comment
        original_list = agentctl.list_sandboxes
        try:
            agentctl.cmd_task_start = lambda args: (_ for _ in ()).throw(
                agentctl.AgentCtlError("invalid repository config")
            )
            agentctl.post_issue_comment = lambda issue, body: None
            agentctl.list_sandboxes = lambda: []
            self.assertFalse(
                agentctl.launch_issue_task(
                    agentctl.load_state()["issues"]["I_1"], "repo"
                )
            )
        finally:
            agentctl.cmd_task_start = original_start
            agentctl.post_issue_comment = original_comment
            agentctl.list_sandboxes = original_list
        state = agentctl.load_state()
        task = state["tasks"][state["issues"]["I_1"]["task_id"]]
        self.assertEqual(task["phase"], "error")
        self.assertEqual(state["issues"]["I_1"]["status"], "failed")

    def test_success_comment_links_pr_once(self):
        agentctl.sync_discovered_issues([self.issue()])
        task = agentctl.allocate_task(
            "repo",
            "Prompt",
            "issue-1",
            issue_key="I_1",
            metadata={"source": "github-issue", "issue_key": "I_1"},
        )
        comments = []
        original_comment = agentctl.post_issue_comment
        try:
            agentctl.post_issue_comment = lambda issue, body: comments.append(body)
            issue = agentctl.load_state()["issues"]["I_1"]
            agentctl.comment_once_for_success(task, issue, "https://example.test/pr/1")
            issue = agentctl.load_state()["issues"]["I_1"]
            agentctl.comment_once_for_success(task, issue, "https://example.test/pr/1")
        finally:
            agentctl.post_issue_comment = original_comment
        self.assertEqual(len(comments), 1)
        self.assertIn("https://example.test/pr/1", comments[0])

    def test_task_completion_parses_current_marker_format(self):
        original_exec = agentctl.exec_capture
        try:
            agentctl.exec_capture = lambda *args, **kwargs: subprocess.CompletedProcess(
                args, 0, "finished\n0\n0\nhttps://github.com/owner/repo/pull/3\n", ""
            )
            completion = agentctl.task_completion({"id": "repo-001", "sandbox": "repo-001"})
        finally:
            agentctl.exec_capture = original_exec
        self.assertEqual(completion["exit_code"], 0)
        self.assertFalse(completion["no_changes"])
        self.assertEqual(completion["pr_url"], "https://github.com/owner/repo/pull/3")

    def test_github_pr_url_validation(self):
        self.assertTrue(agentctl.is_github_pr_url("https://github.com/owner/repo/pull/3"))
        self.assertFalse(agentctl.is_github_pr_url("0"))


if __name__ == "__main__":
    unittest.main()
