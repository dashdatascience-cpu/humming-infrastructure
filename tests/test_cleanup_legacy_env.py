import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("cleanup", ROOT / "scripts/cleanup_legacy_env.py")
cleanup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cleanup)

SYNC_SPEC = importlib.util.spec_from_file_location("sync", ROOT / "scripts/sync_service_env.py")
sync = importlib.util.module_from_spec(SYNC_SPEC)
SYNC_SPEC.loader.exec_module(sync)


class FakeKubernetes:
    def __init__(self):
        self.resources = {}
        self.workload_items = []
        self.rollouts = []
        self.deletions = []
        self.fail_rollout = False

    def get(self, kind, name):
        return self.resources.get((kind, name))

    def workloads(self):
        return self.workload_items

    def rollout(self, name):
        self.rollouts.append(name)
        if self.fail_rollout:
            raise cleanup.CleanupError(f"{name}: healthy rollout verification failed")

    def delete(self, kind, name):
        self.deletions.append((kind, name))


def migrated_client():
    client = FakeKubernetes()
    for service in cleanup.SERVICES:
        secret_name = f"humming-{service}-env"
        environment = {"A": service}
        secret = {"data": sync.encode(environment)}
        client.resources[("secret", secret_name)] = secret
        client.resources[("deployment", f"humming-{service}-service")] = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            cleanup.ANNOTATION: cleanup.environment_digest(secret)
                        }
                    },
                    "spec": {
                        "containers": [
                            {
                                "name": "app",
                                "envFrom": [{"secretRef": {"name": secret_name}}],
                            }
                        ]
                    },
                }
            }
        }
    return client


class LegacyCleanupTests(unittest.TestCase):
    def test_scans_container_job_cronjob_pod_env_and_volume_references(self):
        workloads = [
            {
                "spec": {
                    "template": {
                        "spec": {
                            "initContainers": [
                                {"name": "init", "envFrom": [
                                    {"configMapRef": {"name": "humming-auth-service-config"}}
                                ]}
                            ],
                            "containers": [
                                {"name": "sidecar", "env": [{
                                    "name": "DB",
                                    "valueFrom": {"secretKeyRef": {"name": "humming-auth-db"}},
                                }]}
                            ],
                            "volumes": [
                                {"name": "legacy", "secret": {
                                    "secretName": "humming-auth-runtime-secrets"
                                }}
                            ],
                        }
                    }
                }
            },
            {
                "spec": {
                    "jobTemplate": {
                        "spec": {
                            "template": {
                                "spec": {
                                    "containers": [{"name": "worker", "envFrom": [
                                        {"secretRef": {"name": "humming-library-env"}}
                                    ]}],
                                    "volumes": [{"name": "projected", "projected": {
                                        "sources": [{"configMap": {"name": "other-settings"}}]
                                    }}],
                                }
                            }
                        }
                    }
                }
            },
            {
                "spec": {
                    "containers": [{"name": "pod", "imagePullSecrets": [
                        {"name": "image-auth"}
                    ]}]
                }
            },
        ]
        found = set().union(*(cleanup.references(workload) for workload in workloads))
        self.assertTrue(set(cleanup.LEGACY_RESOURCES).issubset(found))
        self.assertIn(("secret", "humming-library-env"), found)
        self.assertIn(("secret", "image-auth"), found)
        self.assertIn(("configmap", "other-settings"), found)

    def test_only_explicit_unreferenced_legacy_resources_are_deleted(self):
        client = migrated_client()
        client.workload_items = [{
            "kind": "CronJob",
            "spec": {"jobTemplate": {"spec": {"template": {"spec": {
                "containers": [{"name": "sidecar", "envFrom": [
                    {"secretRef": {"name": "humming-auth-db"}}
                ]}]
            }}}}},
        }]

        cleanup.execute(client)

        self.assertEqual(
            client.deletions,
            [
                ("configmap", "humming-auth-service-config"),
                ("secret", "humming-auth-runtime-secrets"),
            ],
        )
        self.assertEqual(client.rollouts, [
            f"humming-{service}-service" for service in cleanup.SERVICES
        ])
        self.assertFalse(any(name.endswith("-env") for _, name in client.deletions))

    def test_no_deletion_before_every_service_is_verified_healthy(self):
        client = migrated_client()
        client.resources.pop(("deployment", "humming-library-service"))

        with self.assertRaises(cleanup.CleanupError):
            cleanup.execute(client)

        self.assertEqual(client.deletions, [])

    def test_unhealthy_rollout_stops_before_deletion(self):
        client = migrated_client()
        client.fail_rollout = True

        with self.assertRaises(cleanup.CleanupError):
            cleanup.execute(client)

        self.assertEqual(client.deletions, [])

    def test_candidate_allowlist_is_fixed_and_new_secrets_are_not_candidates(self):
        self.assertEqual(cleanup.LEGACY_RESOURCES, (
            ("configmap", "humming-auth-service-config"),
            ("secret", "humming-auth-db"),
            ("secret", "humming-auth-runtime-secrets"),
        ))
        self.assertNotIn(("secret", "humming-auth-env"), cleanup.LEGACY_RESOURCES)


if __name__ == "__main__":
    unittest.main()
