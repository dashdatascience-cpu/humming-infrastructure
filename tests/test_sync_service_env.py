import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("sync", Path(__file__).resolve().parents[1] / "scripts/sync_service_env.py")
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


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

    def run(self, args, payload=None):
        self.calls.append((args, payload))
        if args[0] == "gcloud":
            name = args[args.index("--secret") + 1]
            if name not in self.secret_versions:
                raise sync.SafeError("inaccessible")
            return self.secret_versions[name]
        args = args[3:]
        if args[0] == "get":
            value = self.resources.get((args[1], args[2]))
            return json.dumps(value).encode() if value else b""
        if args[0] == "rollout":
            if self.fail_rollout:
                raise sync.SafeError("timeout")
            return b"success"
        self.mutations.append((args, payload))
        body = json.loads(payload)
        if args[0] == "create":
            body["metadata"]["resourceVersion"] = "1"
            self.resources[("secret", body["metadata"]["name"])] = body
            if self.corrupt_created_secret:
                body["data"] = {}
        elif args[0] == "patch":
            obj = self.resources[(args[1], args[2])]
            assert body[0]["value"] == obj["metadata"]["resourceVersion"]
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

    def config(self, value, service="auth"):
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
        with self.assertRaisesRegex(sync.SafeError, "Cannot resolve"):
            self.execute(services=("auth", "catalog"))
        self.assertEqual(self.client.mutations, [])
        self.assertFalse(any(args[0] == "kubectl" for args, _ in self.client.calls))
        (self.directory / "catalog.json").write_text('{"B":false}')
        self.client.calls.clear()
        with self.assertRaises(sync.SafeError):
            self.execute(services=("auth", "catalog"))
        self.assertEqual(self.client.calls, [])

    def test_values_exact_removal_metadata_and_no_leak(self):
        value = ' spaces "quotes" $HOME $(touch /tmp/never) \'single\'\nline\n\n'
        self.config({"A": value, "B": {"secretManager": {"secret": "database", "version": "latest"}}})
        self.client.secret_versions["database"] = value.encode()
        self.client.resources[("secret", "humming-auth-env")] = secret({"DELETED": "old"})
        self.execute()
        obj = self.client.resources[("secret", "humming-auth-env")]
        self.assertEqual(sync.decode(obj), {"A": value, "B": value})
        self.assertEqual(obj["metadata"]["labels"], {"keep": "yes"})
        self.assertEqual(obj["metadata"]["annotations"], {"other": "keep"})
        self.assertNotIn(value, self.output.getvalue())
        for argv, _ in self.client.calls:
            self.assertNotIn(value, " ".join(argv))
        self.assertIn("--out-file=-", self.client.calls[0][0])

    def test_secret_is_read_back_before_deployment_change_and_preserves_legacy_resources(self):
        self.config({
            "A": "expected",
            "DATABASE_URL": {"secretManager": {"secret": "auth-database", "version": "latest"}},
        })
        self.client.secret_versions["auth-database"] = b"resolved-database-url"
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
            ("secret", "humming-auth-runtime-secrets"): secret({"KEEP": "yes"}),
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
        self.assertEqual(sync.decode(self.client.resources[("secret", "humming-auth-env")])["DATABASE_URL"],
                         "resolved-database-url")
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
        self.client.secret_versions["one"] = b"a"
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
        self.client.resources[("secret", "humming-auth-env")] = secret({"A": "value"})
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


if __name__ == "__main__":
    unittest.main()
