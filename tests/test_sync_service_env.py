import base64
import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("sync", Path(__file__).resolve().parents[1] / "scripts/sync_service_env.py")
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)
DATABASE_URL = "postgresql://test-user:dummy%40password@db.example.test:5432/auth"
AUTH_CREDENTIALS = {
    "JWT_PRIVATE_KEY": "test-private\n\n",
    "JWT_PUBLIC_KEYS": '{"keys":["test-public"]}\n',
    "VERIFICATION_SECRET": "verification-secret-for-testing-only",
}


def auth_values(values):
    return {"DATABASE_URL": DATABASE_URL, **AUTH_CREDENTIALS, **values}


def gcloud_payload(value):
    return base64.urlsafe_b64encode(value) + b"\n"


def deployment(service="auth"):
    app = {"name": "app", "image": "existing-image", "resources": {"limits": {"cpu": "500m"}},
           "envFrom": [{"secretRef": {"name": f"humming-{service}-env"}}]}
    return {"metadata": {"name": f"humming-{service}-service", "resourceVersion": "1"},
            "spec": {"template": {"metadata": {"labels": {"keep": "yes"}},
                                  "spec": {"serviceAccountName": "keep", "containers": [app,
                                            {"name": "cloud-sql-proxy", "args": ["keep"]}]}}}}


def secret(values):
    return {"metadata": {"resourceVersion": "1", "labels": {"keep": "yes"},
                         "annotations": {"other": "keep"}}, "data": sync.encode(values)}


class FakeClient(sync.Client):
    """Exercise real JSON/CLI boundary code against an in-memory API."""
    def __init__(self):
        self.resources = {}
        self.secret_versions = {}
        self.calls = []
        self.mutations = []
        self.fail_rollout = False
        self.corrupt_created_secret = False
        self.identity = sync.JENKINS_IDENTITY.encode()
        self.denied = None
        self.before_write = None

    def run(self, args, operation, target, *, payload=None, timeout=60):
        self.calls.append((args, payload))
        if args[0] == "gcloud":
            name = args[args.index("--secret") + 1]
            if name not in self.secret_versions:
                raise sync.CommandError(operation, target, "Not found", 1)
            return self.secret_versions[name]
        args = args[3:]
        if args[:2] == ["auth", "whoami"]:
            return self.identity
        if args[:2] == ["auth", "can-i"]:
            if tuple(args[2:]) == self.denied:
                raise sync.CommandError(operation, target, "Forbidden", 1)
            return b"yes\n"
        if args[0] == "get":
            value = self.resources.get((args[1], args[2]))
            return json.dumps(value).encode() if value else b""
        if args[0] == "rollout":
            if self.fail_rollout:
                raise sync.CommandError(operation, target, "Timeout", 1)
            name = args[2].split("/")[1]
            return f'deployment "{name}" successfully rolled out\n'.encode()
        self.mutations.append((args, payload))
        body = json.loads(payload)
        if self.before_write is not None:
            self.before_write(args, body, operation, target)
        if args[0] == "create":
            body["metadata"]["resourceVersion"] = "1"
            self.resources[("secret", body["metadata"]["name"])] = body
            if self.corrupt_created_secret:
                body["data"] = {}
        elif args[0] == "patch":
            obj = self.resources[(args[1], args[2])]
            assert body[0] == {"op": "replace", "path": "/metadata/resourceVersion",
                               "value": obj["metadata"]["resourceVersion"]}
            if body[1]["path"] == "/data":
                obj["data"] = body[1]["value"]
            else:
                obj["spec"]["template"] = body[1]["value"]
            obj["metadata"]["resourceVersion"] = str(int(obj["metadata"]["resourceVersion"]) + 1)
        else:
            raise AssertionError(args)
        return b"{}"


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.client = FakeClient()
        self.client.resources[("deployment", "humming-auth-service")] = deployment()
        self.output = io.StringIO()

    def config(self, value, service="auth", *, auth_defaults=True):
        if service == "auth" and auth_defaults:
            value = auth_values(value)
        (self.directory / f"{service}.json").write_text(json.dumps(value))

    def execute(self, mode="sync", services=("auth",)):
        with contextlib.redirect_stdout(self.output):
            sync.execute(self.client, mode, services, self.directory)

    def test_invalid_json_names_types_and_duplicates(self):
        for raw in ('{', '{"A":"x","A":"y"}', '{}', '[]', '{"BAD-NAME":"x"}',
                    '{"A":12}', '{"A":true}', '{"A":null}', '{"A":["x"]}',
                    '{"A":{"secretManager":{"secret":"bad name","version":"latest"}}}',
                    '{"A":{"secretManager":{"secret":"valid","version":1}}}',
                    '{"A":{"secretManager":{"secret":"valid","version":"latest","extra":"x"}}}',
                    '{"A":"\\u0000"}'):
            with self.subTest(raw=raw):
                (self.directory / "auth.json").write_text(raw)
                with self.assertRaises(sync.SafeError):
                    self.execute()
                self.assertEqual(self.client.calls, [])

    def test_missing_selected_environment_file_fails(self):
        with self.assertRaisesRegex(sync.SafeError, "cannot read valid JSON"):
            self.execute()
        self.assertEqual(self.client.mutations, [])

    def test_all_validation_and_resolution_precedes_mutations(self):
        self.config({"A": "value"})
        self.config({"B": {"secretManager": {"secret": "missing", "version": "latest"}}}, "catalog")
        with self.assertRaisesRegex(sync.SafeError, "Secret Manager access missing/versions/latest for B.*Not found"):
            self.execute(services=("auth", "catalog"))
        self.assertEqual(self.client.mutations, [])
        self.assertFalse(any(args[0] == "kubectl" for args, _ in self.client.calls))
        (self.directory / "catalog.json").write_text('{"B":false}')
        self.client.calls.clear()
        with self.assertRaises(sync.SafeError):
            self.execute(services=("auth", "catalog"))
        self.assertEqual(self.client.calls, [])

    def test_empty_secret_manager_stdout_or_payload_fails_before_kubernetes(self):
        ref = {"secretManager": {"secret": "auth-database", "version": "latest"}}
        self.config({"DATABASE_URL": ref})
        for stdout in (b"", b" \r\n\t", gcloud_payload(b" \r\n\t"), gcloud_payload("\u2003".encode())):
            with self.subTest(stdout=stdout):
                self.client.calls.clear()
                self.client.secret_versions["auth-database"] = stdout
                with self.assertRaisesRegex(sync.SafeError, "empty or whitespace-only value for DATABASE_URL"):
                    self.execute()
                self.assertEqual([args[0] for args, _ in self.client.calls], ["gcloud"])
                self.assertEqual(self.client.mutations, [])

    def test_invalid_resolved_database_urls_prevent_all_selected_mutations(self):
        self.config({"A": "value"}, "catalog")
        ref = {"secretManager": {"secret": "auth-database", "version": "latest"}}
        self.config({"DATABASE_URL": ref})
        for value in ("https://db.example.test/auth", "postgresql:///auth", "postgres://db.example.test:65536/auth",
                      "postgresql://user:dummy%zz@db.example.test/auth", f"{DATABASE_URL}\n"):
            with self.subTest(value=value):
                self.client.secret_versions["auth-database"] = gcloud_payload(value.encode())
                with self.assertRaisesRegex(sync.SafeError, "^auth: DATABASE_URL must be a non-empty PostgreSQL connection URL$"):
                    self.execute(services=("catalog", "auth"))
                self.assertEqual(self.client.mutations, [])

    def test_auth_requires_database_and_brevo_credentials_before_writes(self):
        for overrides, omitted, expected in (({}, "DATABASE_URL", "DATABASE_URL"),
                                              ({"EMAIL_MODE": "brevo"}, "", "BREVO_API_KEY"),
                                              ({"EMAIL_MODE": "brevo", "BREVO_API_KEY": " \t"}, "", "BREVO_API_KEY")):
            with self.subTest(expected=expected, omitted=omitted):
                values = auth_values(overrides)
                values.pop(omitted, None)
                self.config(values, auth_defaults=False)
                with self.assertRaisesRegex(sync.SafeError, expected):
                    self.execute()
                self.assertEqual(self.client.mutations, [])

    def test_auth_rejects_incomplete_credentials_and_short_verification_secret(self):
        for field in (*AUTH_CREDENTIALS, "short-verification"):
            with self.subTest(field=field):
                values = auth_values({})
                if field == "short-verification":
                    values["VERIFICATION_SECRET"] = "short"
                else:
                    del values[field]
                self.config(values, auth_defaults=False)
                with self.assertRaisesRegex(sync.SafeError, "VERIFICATION_SECRET" if field == "short-verification" else field):
                    self.execute()
                self.assertEqual(self.client.mutations, [])

    def test_auth_repairs_empty_database_and_brevo_preserving_existing_credentials(self):
        self.config({
            "DATABASE_URL": {"secretManager": {"secret": "database", "version": "latest"}},
            "EMAIL_MODE": "brevo",
            "BREVO_API_KEY": {"secretManager": {"secret": "brevo", "version": "4"}},
            "TRUST_PROXY": "",
        }, auth_defaults=False)
        self.client.secret_versions.update(database=gcloud_payload(DATABASE_URL.encode()),
                                           brevo=gcloud_payload(b" dummy-brevo-key \n"))
        legacy_credentials = {**AUTH_CREDENTIALS, "JWT_PRIVATE_KEY": "stale-key"}
        self.client.resources[("secret", "humming-auth-runtime-secrets")] = secret(legacy_credentials)
        active = ("secret", "humming-auth-env")
        self.client.resources[active] = secret(auth_values({"DATABASE_URL": "", "BREVO_API_KEY": ""}))
        self.execute()
        self.assertEqual(sync.decode(self.client.resources[active]), auth_values({
            "EMAIL_MODE": "brevo", "BREVO_API_KEY": " dummy-brevo-key \n", "TRUST_PROXY": "",
        }))
        self.assertEqual([args for args, _ in self.client.calls if args[0] == "gcloud"], [
            ["gcloud", "secrets", "versions", "access", version, "--secret", name, "--project", sync.PROJECT,
             "--format=get(payload.data)"] for name, version in (("database", "latest"), ("brevo", "4"))
        ])
        self.assertNotIn("dummy-brevo-key", self.output.getvalue())

    def test_non_brevo_mode_accepts_intentionally_empty_optional_values(self):
        values = auth_values({"EMAIL_MODE": "disabled", "BREVO_API_KEY": "", "TRUST_PROXY": ""})
        self.config(values)
        self.execute()
        self.assertEqual(sync.decode(self.client.resources[("secret", "humming-auth-env")]), values)

    def test_checked_in_auth_config_recovers_credentials_from_legacy_secret(self):
        config_file = Path(sync.__file__).resolve().parents[1] / "kubernetes/environments/auth.json"
        self.config(json.loads(config_file.read_text()), auth_defaults=False)
        self.client.secret_versions.update({
            "humming-auth-database-url": gcloud_payload(DATABASE_URL.encode()),
            "humming-auth-brevo-api-key": gcloud_payload(b"dummy-key"),
        })
        active = ("secret", "humming-auth-env")
        legacy = ("secret", "humming-auth-runtime-secrets")
        self.client.resources[active] = secret({"DATABASE_URL": "", "BREVO_API_KEY": ""})
        self.client.resources[legacy] = secret({**AUTH_CREDENTIALS, "BREVO_API_KEY": "stale-key"})
        original_legacy = copy.deepcopy(self.client.resources[legacy])
        self.execute()
        repaired = sync.decode(self.client.resources[active])
        self.assertEqual({key: repaired[key] for key in AUTH_CREDENTIALS}, AUTH_CREDENTIALS)
        self.assertEqual(repaired["DATABASE_URL"], DATABASE_URL)
        self.assertEqual(repaired["BREVO_API_KEY"], "dummy-key")
        self.assertEqual(self.client.resources[legacy], original_legacy)
        self.assertIn("humming-auth-service: rollout verified", self.output.getvalue())

    def test_values_exact_removal_metadata_and_no_leak(self):
        value = ' spaces "quotes" $HOME $(touch /tmp/never) \'single\'\nline\n\n'
        self.config({"A": value, "B": {"secretManager": {"secret": "database", "version": "latest"}}})
        self.client.secret_versions["database"] = gcloud_payload(value.encode())
        self.client.resources[("secret", "humming-auth-env")] = secret({"DELETED": "old"})
        self.execute()
        obj = self.client.resources[("secret", "humming-auth-env")]
        self.assertEqual(sync.decode(obj), auth_values({"A": value, "B": value}))
        self.assertEqual(obj["metadata"]["labels"], {"keep": "yes"})
        self.assertEqual(obj["metadata"]["annotations"], {"other": "keep"})
        self.assertNotIn(value, self.output.getvalue())
        for argv, _ in self.client.calls:
            self.assertNotIn(value, " ".join(argv))
        self.assertEqual(self.client.calls[0], (["gcloud", "secrets", "versions", "access", "latest",
                                               "--secret", "database", "--project", sync.PROJECT,
                                               "--format=get(payload.data)"], None))

    def test_secret_is_read_back_before_deployment_change_and_preserves_legacy_resources(self):
        self.config({
            "A": "expected",
            "DATABASE_URL": {"secretManager": {"secret": "auth-database", "version": "latest"}},
        }, auth_defaults=False)
        self.client.secret_versions["auth-database"] = gcloud_payload(DATABASE_URL.encode())
        app = self.client.resources[("deployment", "humming-auth-service")]["spec"]["template"]["spec"]["containers"][0]
        app["envFrom"] = [
            {"configMapRef": {"name": "humming-auth-service-config"}},
            {"secretRef": {"name": "humming-auth-runtime-secrets"}},
        ]
        app["env"] = [{
            "name": "DATABASE_URL",
            "valueFrom": {"secretKeyRef": {"name": "humming-auth-db", "key": "DATABASE_URL"}},
        }]
        preserved = {
            ("configmap", "humming-auth-service-config"): {"data": {"KEEP": "yes"}},
            ("secret", "humming-auth-runtime-secrets"): secret({"KEEP": "yes", **AUTH_CREDENTIALS}),
            ("secret", "humming-auth-db"): secret({"DATABASE_URL": "keep"}),
        }
        self.client.resources.update(copy.deepcopy(preserved))

        self.execute()

        create_index = next(i for i, (args, _) in enumerate(self.client.calls)
                            if args[0] == "kubectl" and args[3] == "create")
        verify_index = next(i for i, (args, _) in enumerate(self.client.calls)
                            if i > create_index and args[0] == "kubectl"
                            and args[3:6] == ["get", "secret", "humming-auth-env"])
        deployment_patch_index = next(i for i, (args, _) in enumerate(self.client.calls)
                                      if args[0] == "kubectl" and args[3:5] == ["patch", "deployment"])
        self.assertLess(create_index, verify_index)
        self.assertLess(verify_index, deployment_patch_index)
        auth_environment = self.client.resources[("deployment", "humming-auth-service")]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(auth_environment["envFrom"], [{"secretRef": {"name": "humming-auth-env"}}])
        self.assertNotIn("env", auth_environment)
        self.assertEqual(sync.decode(self.client.resources[("secret", "humming-auth-env")]),
                         auth_values({"A": "expected"}))
        for resource, value in preserved.items():
            self.assertEqual(self.client.resources[resource], value)

    def test_unknown_auth_environment_fails_without_changes(self):
        self.config({"A": "expected"})
        app = self.client.resources[("deployment", "humming-auth-service")]["spec"]["template"]["spec"]["containers"][0]
        app["envFrom"] = [{"configMapRef": {"name": "unexpected-config"}}]

        with self.assertRaisesRegex(sync.SafeError, "initial migration incomplete"):
            self.execute()

        self.assertEqual(self.client.mutations, [])

    def test_secret_verification_failure_stops_before_deployment_change(self):
        self.config({"A": "expected"})
        self.client.corrupt_created_secret = True

        with self.assertRaisesRegex(sync.SafeError, "Secret verification failed"):
            self.execute()

        self.assertEqual([args[0] for args, _ in self.client.mutations], ["create"])

    def test_noop_order_version_and_service_isolation(self):
        self.config({"B": "b", "A": {"secretManager": {"secret": "one", "version": "latest"}}})
        self.client.secret_versions["one"] = gcloud_payload(b"a")
        untouched = secret({"CATALOG": "keep"})
        self.client.resources[("secret", "humming-catalog-env")] = copy.deepcopy(untouched)
        self.execute()
        count = len(self.client.mutations)
        self.config({"A": {"secretManager": {"secret": "one", "version": "2"}}, "B": "b"})
        self.execute()
        self.assertEqual(len(self.client.mutations), count)
        self.assertEqual(self.client.resources[("secret", "humming-catalog-env")], untouched)
        self.assertEqual(sum(args[3:5] == ["rollout", "status"] for args, _ in self.client.calls), 2)

    def test_legacy_sync_blocked_before_any_selected_mutation(self):
        self.config({"A": "value"})
        self.config({"B": "value"}, "catalog")
        dep = deployment("catalog")
        dep["spec"]["template"]["spec"]["containers"][0]["envFrom"] = [
            {"configMapRef": {"name": "old-settings"}}
        ]
        self.client.resources[("deployment", "humming-catalog-service")] = dep
        with self.assertRaisesRegex(sync.SafeError, "initial migration incomplete"):
            self.execute(services=("auth", "catalog"))
        self.assertEqual(self.client.mutations, [])

    def test_failed_rollout_retry_checks_without_second_rollout(self):
        self.config({"A": "value"})
        self.client.fail_rollout = True
        with self.assertRaisesRegex(sync.SafeError, "PENDING"):
            self.execute()
        self.assertNotIn("rollout verified", self.output.getvalue())
        count = len(self.client.mutations)
        self.client.fail_rollout = False
        self.execute()
        self.assertEqual(len(self.client.mutations), count)
        self.assertIn("rollout verified", self.output.getvalue())

    def test_retry_after_secret_write_but_before_annotation(self):
        self.config({"A": "value"})
        self.client.resources[("secret", "humming-auth-env")] = secret(auth_values({"A": "value"}))
        self.execute()
        self.assertEqual(len(self.client.mutations), 1)
        self.assertEqual(self.client.mutations[0][0][1], "deployment")

    def test_missing_deployment_prepares_secret_only(self):
        self.config({"A": "value"}, "catalog")
        self.execute(services=("catalog",))
        self.assertIn("application deployment PENDING", self.output.getvalue())
        self.assertNotIn("rollout verified", self.output.getvalue())
        self.assertEqual(len(self.client.mutations), 1)

    def test_missing_auth_deployment_fails_initial_migration(self):
        self.config({"A": "value"})
        self.client.resources.pop(("deployment", "humming-auth-service"))

        with self.assertRaisesRegex(sync.SafeError, "initial migration incomplete"):
            self.execute()

        self.assertEqual(self.client.mutations, [])

    def test_changed_environment_one_new_rollout(self):
        self.config({"A": "old"})
        self.execute()
        self.config({"A": "new"})
        count = len(self.client.mutations)
        self.execute()
        self.assertEqual(len(self.client.mutations) - count, 2)
        self.execute()
        self.assertEqual(len(self.client.mutations) - count, 2)

    def test_preflight_checks_all_services_without_impersonation(self):
        self.execute(mode="preflight", services=sync.SERVICES)
        commands = [args[3:] for args, _ in self.client.calls]
        self.assertEqual(commands[0][:2], ["auth", "whoami"])
        self.assertEqual(commands[1:], [
            ["auth", "can-i", "create", "secrets"],
            *(["auth", "can-i", verb, f"{kind}/humming-{service}-{suffix}"]
              for service in sync.SERVICES
              for kind, suffix, verbs in (("secrets", "env", ("get", "patch")),
                                          ("deployments.apps", "service", ("get", "patch", "list", "watch")))
              for verb in verbs),
            ["auth", "can-i", "get", "secrets/humming-auth-runtime-secrets"],
        ])
        self.assertIn(sync.JENKINS_IDENTITY, self.output.getvalue())
        self.assertEqual(self.client.mutations, [])

    def test_identity_mismatch_rejects_untrusted_username_before_permission_checks(self):
        self.client.identity = b"credential-like-untrusted-username"
        with self.assertRaisesRegex(sync.SafeError, f"identity mismatch.*{sync.JENKINS_IDENTITY}") as caught:
            self.execute(mode="preflight")
        self.assertNotIn(self.client.identity.decode(), str(caught.exception))
        self.assertEqual(len(self.client.calls), 1)

    def test_permission_denial_for_any_selected_service_prevents_all_writes(self):
        self.config({"A": "value"})
        self.config({"B": "value"}, "library")
        for verb, resource in (("create", "secrets"), ("get", "secrets/humming-library-env"),
                               ("patch", "secrets/humming-library-env"),
                               *((verb, "deployments.apps/humming-library-service")
                                 for verb in ("get", "patch", "list", "watch"))):
            with self.subTest(verb=verb, resource=resource):
                self.client.denied = (verb, resource)
                with self.assertRaises(sync.CommandError) as caught:
                    self.execute(services=("auth", "library"))
                self.assertIn(f"{verb} {resource} in namespace humming-dev: Forbidden", str(caught.exception))
                self.assertEqual(self.client.mutations, [])

    def test_create_and_patch_failures_report_the_target_and_are_not_retried(self):
        self.config({"A": "expected"})
        for operation, resource, category in (("create", "secret/humming-auth-env", "Forbidden"),
                                               ("patch", "secret/humming-auth-env", "Invalid resource"),
                                               ("patch", "deployment/humming-auth-service", "Unauthorized")):
            with self.subTest(operation=operation, resource=resource):
                self.client = FakeClient()
                self.client.resources[("deployment", "humming-auth-service")] = deployment()
                if operation == "patch":
                    value = "expected" if resource.startswith("deployment/") else "old"
                    self.client.resources[("secret", "humming-auth-env")] = secret(auth_values({"A": value}))

                def reject(args, body, operation_name, target):
                    raise sync.CommandError(operation_name, target, category, 1)

                self.client.before_write = reject
                with self.assertRaises(sync.CommandError) as caught:
                    self.execute()
                self.assertEqual(str(caught.exception),
                                 f"kubectl {operation} {resource} in namespace humming-dev: {category} (exit 1)")
                self.assertEqual(len(self.client.mutations), 1)
                self.assertNotIn("rollout verified", self.output.getvalue())

    def test_conflicts_retry_from_current_versions_and_preserve_unrelated_changes(self):
        self.config({"A": "expected"})
        self.client.resources[("secret", "humming-auth-env")] = secret({"OBSOLETE": "old"})
        attempted = set()

        def conflict_once(args, body, operation, target):
            resource = tuple(args[1:3])
            if resource in attempted:
                return
            attempted.add(resource)
            current = self.client.resources[resource]
            current["metadata"]["resourceVersion"] = "2"
            if args[1] == "secret":
                current["metadata"]["labels"]["concurrent"] = "keep"
            else:
                template = current["spec"]["template"]
                template["metadata"]["annotations"] = {"concurrent": "keep"}
                template["spec"]["containers"][1]["image"] = "new-sidecar"
            raise sync.CommandError(operation, target, "Resource version conflict", 1)

        self.client.before_write = conflict_once
        self.execute()
        self.assertEqual([json.loads(payload)[0]["value"] for _, payload in self.client.mutations],
                         ["1", "2", "1", "2"])
        synced = self.client.resources[("secret", "humming-auth-env")]
        self.assertEqual(sync.decode(synced), auth_values({"A": "expected"}))
        self.assertEqual(synced["metadata"]["labels"]["concurrent"], "keep")
        template = self.client.resources[("deployment", "humming-auth-service")]["spec"]["template"]
        self.assertEqual(template["metadata"]["annotations"]["concurrent"], "keep")
        self.assertEqual(template["spec"]["containers"][1]["image"], "new-sidecar")

    def test_rechecks_deployment_wiring_after_a_conflict(self):
        self.config({"A": "expected"})
        self.client.resources[("secret", "humming-auth-env")] = secret(auth_values({"A": "expected"}))

        def change_wiring(args, body, operation, target):
            current = self.client.resources[("deployment", "humming-auth-service")]
            current["metadata"]["resourceVersion"] = "2"
            current["spec"]["template"]["spec"]["containers"][0]["envFrom"] = []
            raise sync.CommandError(operation, target, "Resource version conflict", 1)

        self.client.before_write = change_wiring
        with self.assertRaisesRegex(sync.SafeError, "initial migration incomplete"):
            self.execute()
        self.assertEqual(len(self.client.mutations), 1)

    def test_deployment_conflicts_are_bounded(self):
        self.config({"A": "expected"})
        self.client.resources[("secret", "humming-auth-env")] = secret(auth_values({"A": "expected"}))

        def always_conflict(args, body, operation, target):
            raise sync.CommandError(operation, target, "Resource version conflict", 1)

        self.client.before_write = always_conflict
        with self.assertRaisesRegex(sync.SafeError, "Resource version conflict"):
            self.execute()
        self.assertEqual(len(self.client.mutations), 3)

    def test_deployment_conflict_does_not_overwrite_a_competing_checksum(self):
        self.config({"A": "expected"})
        self.client.resources[("secret", "humming-auth-env")] = secret(auth_values({"A": "expected"}))

        def change_checksum(args, body, operation, target):
            current = self.client.resources[("deployment", "humming-auth-service")]
            current["metadata"]["resourceVersion"] = "2"
            current["spec"]["template"]["metadata"]["annotations"] = {sync.ANNOTATION: "competing"}
            raise sync.CommandError(operation, target, "Resource version conflict", 1)

        self.client.before_write = change_checksum
        with self.assertRaisesRegex(sync.SafeError, "concurrent environment annotation change"):
            self.execute()
        self.assertEqual(len(self.client.mutations), 1)
        current = self.client.resources[("deployment", "humming-auth-service")]
        self.assertEqual(sync.environment_annotation(current), "competing")

    def test_concurrent_secret_creation_only_accepts_identical_values(self):
        self.config({"A": "expected"})
        for value in ("expected", "concurrent"):
            with self.subTest(value=value):
                self.client = FakeClient()
                self.client.resources[("deployment", "humming-auth-service")] = deployment()
                competing = secret(auth_values({"A": value}))

                def concurrent_create(args, body, operation, target):
                    if args[0] == "create":
                        self.client.resources[("secret", "humming-auth-env")] = competing
                        raise sync.CommandError(operation, target, "Already exists", 1)

                self.client.before_write = concurrent_create
                if value == "expected":
                    self.execute()
                    self.assertIn("rollout verified", self.output.getvalue())
                else:
                    with self.assertRaisesRegex(sync.SafeError, "concurrent Secret change"):
                        self.execute()
                    self.assertEqual(len(self.client.mutations), 1)
                self.assertEqual(sync.decode(competing), auth_values({"A": value}))

    def test_secret_data_changed_by_another_writer_is_never_overwritten_on_retry(self):
        self.config({"A": "expected"})
        self.client.resources[("secret", "humming-auth-env")] = secret({"A": "old"})

        def change_secret(args, body, operation, target):
            current = self.client.resources[("secret", "humming-auth-env")]
            current["metadata"]["resourceVersion"] = "2"
            current["data"] = sync.encode({"A": "competing"})
            raise sync.CommandError(operation, target, "Resource version conflict", 1)

        self.client.before_write = change_secret
        with self.assertRaisesRegex(sync.SafeError, "concurrent Secret change"):
            self.execute()
        self.assertEqual(len(self.client.mutations), 1)
        self.assertEqual(sync.decode(self.client.resources[("secret", "humming-auth-env")]), {"A": "competing"})


class CommandDiagnosticTests(unittest.TestCase):
    def test_recognized_failures_emit_only_sanitized_fields(self):
        payload = b"database-url jwt-key api-key bearer-token base64-data"
        for stderr, category in (
            (b"Error from server (Forbidden):", "Forbidden"),
            (b"error: You must be logged in to the server (Unauthorized)", "Unauthorized"),
            (b"Error from server (NotFound):", "Not found"),
            (b"Error from server (AlreadyExists):", "Already exists"),
            (b"Error from server (Conflict):", "Resource version conflict"),
            (b"The request is invalid: the server rejected our request due to an error in our request", "Invalid resource"),
            (b"Error from server (Invalid):", "Invalid resource"),
            (b"Unable to connect to the server: dial tcp: connection refused", "API connectivity failure"),
            (b"error: timed out waiting for the condition", "Timeout"),
            (b"unknown admission error", "Unknown error"),
        ):
            with self.subTest(category=category), patch.object(sync.subprocess, "run", return_value=
                    subprocess.CompletedProcess([], 7, payload, stderr + b"\n" + payload)):
                with self.assertRaises(sync.CommandError) as caught:
                    sync.Client().kubectl("patch", "secret/humming-auth-env", "patch", payload=payload)
                self.assertEqual(str(caught.exception),
                                 f"kubectl patch secret/humming-auth-env in namespace humming-dev: {category} (exit 7)")

    def test_permission_denial_and_subprocess_timeout_do_not_leak_output(self):
        with patch.object(sync.subprocess, "run", return_value=
                subprocess.CompletedProcess([], 1, b"no - credential", b"token")):
            with self.assertRaisesRegex(sync.SafeError, r"^kubectl auth can-i watch deployments.apps/humming-auth-service in namespace humming-dev: Forbidden \(exit 1\)$"):
                sync.Client().require_permission("watch", "deployments.apps/humming-auth-service")
        with patch.object(sync.subprocess, "run", side_effect=
                subprocess.TimeoutExpired(["kubectl"], 60, output=b"credential", stderr=b"token")):
            with self.assertRaisesRegex(sync.SafeError, r"^kubectl get secret/humming-auth-env in namespace humming-dev: Timeout \(exit unavailable\)$"):
                sync.Client().get("secret", "humming-auth-env")


if __name__ == "__main__":
    unittest.main()
