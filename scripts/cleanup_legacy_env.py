#!/usr/bin/env python3
"""Safely remove explicitly named, unreferenced legacy environment resources."""

import base64
import hashlib
import json
import subprocess
import sys

NAMESPACE = "humming-dev"
SERVICES = ("auth", "catalog", "ingestion", "playback", "library")
ANNOTATION = "humming.io/environment-sha256"
WORKLOAD_TYPES = (
    "deployments,statefulsets,daemonsets,replicasets,"
    "replicationcontrollers,jobs,cronjobs,pods"
)
LEGACY_RESOURCES = (
    ("configmap", "humming-auth-service-config"),
    ("secret", "humming-auth-db"),
    ("secret", "humming-auth-runtime-secrets"),
)


class CleanupError(Exception):
    """Fixed safe errors that never include Kubernetes payloads."""


class Kubernetes:
    def run(self, *args):
        try:
            result = subprocess.run(
                ["kubectl", "-n", NAMESPACE, *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        except OSError:
            raise CleanupError("Unable to execute kubectl") from None
        if result.returncode:
            raise CleanupError("Kubernetes operation failed; check the cleanup Role and cluster state")
        return result.stdout

    def get(self, kind, name):
        raw = self.run("get", kind, name, "--ignore-not-found", "-o", "json")
        return json.loads(raw) if raw.strip() else None

    def workloads(self):
        raw = self.run("get", WORKLOAD_TYPES, "-o", "json")
        return json.loads(raw).get("items", [])

    def rollout(self, name):
        try:
            self.run("rollout", "status", f"deployment/{name}", "--timeout=600s")
        except CleanupError:
            raise CleanupError(f"{name}: healthy rollout verification failed") from None

    def delete(self, kind, name):
        self.run("delete", kind, name, "--ignore-not-found=true", "--wait=true")


def environment_digest(secret):
    try:
        values = {
            key: base64.b64decode(value, validate=True).decode("utf-8")
            for key, value in secret.get("data", {}).items()
        }
    except (ValueError, UnicodeError, TypeError):
        raise CleanupError("A service environment Secret has invalid data") from None
    if any("\x00" in value for value in values.values()):
        raise CleanupError("A service environment Secret has invalid data")
    encoded = json.dumps(
        values, sort_keys=True, ensure_ascii=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def references(workload):
    found = set()

    def add(ref, kind, field="name"):
        if isinstance(ref, dict) and isinstance(ref.get(field), str):
            found.add((kind, ref[field]))

    def visit(value):
        if isinstance(value, dict):
            for item in value.get("envFrom", []):
                add(item.get("configMapRef"), "configmap")
                add(item.get("secretRef"), "secret")
            for item in value.get("env", []):
                source = item.get("valueFrom", {})
                add(source.get("configMapKeyRef"), "configmap")
                add(source.get("secretKeyRef"), "secret")
            for volume in value.get("volumes", []):
                add(volume.get("configMap"), "configmap")
                add(volume.get("secret"), "secret", "secretName")
                projected = volume.get("projected", {}).get("sources", [])
                for source in projected:
                    add(source.get("configMap"), "configmap")
                    add(source.get("secret"), "secret")
            for ref in value.get("imagePullSecrets", []):
                add(ref, "secret")
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(workload)
    return found


def verify_service(client, service):
    deployment_name = f"humming-{service}-service"
    secret_name = f"humming-{service}-env"
    deployment = client.get("deployment", deployment_name)
    secret = client.get("secret", secret_name)
    if deployment is None or secret is None:
        raise CleanupError(f"{service}: migrated Deployment or environment Secret is missing")

    try:
        containers = deployment["spec"]["template"]["spec"]["containers"]
        app = [container for container in containers if container.get("name") == "app"]
        annotations = deployment["spec"]["template"]["metadata"].get("annotations", {})
    except (KeyError, TypeError):
        raise CleanupError(f"{deployment_name}: invalid Deployment template") from None
    if len(app) != 1:
        raise CleanupError(f"{deployment_name}: expected exactly one app container")
    if app[0].get("envFrom") != [{"secretRef": {"name": secret_name}}]:
        raise CleanupError(f"{deployment_name}: app does not use only {secret_name}")
    env = app[0].get("env", [])
    if not isinstance(env, list) or not all(
        isinstance(item, dict)
        and set(item.get("valueFrom", {})) in ({"fieldRef"}, {"resourceFieldRef"})
        for item in env
    ):
        raise CleanupError(f"{deployment_name}: app still has a non-JSON environment source")
    if annotations.get(ANNOTATION) != environment_digest(secret):
        raise CleanupError(f"{deployment_name}: environment Secret and rollout annotation differ")
    client.rollout(deployment_name)


def execute(client):
    for service in SERVICES:
        verify_service(client, service)
        print(f"humming-{service}-service: migrated environment and healthy rollout verified")

    for kind, name in LEGACY_RESOURCES:
        current_references = set()
        for workload in client.workloads():
            current_references.update(references(workload))
        if (kind, name) in current_references:
            print(f"Preserving referenced {kind}/{name}")
            continue
        client.delete(kind, name)
        print(f"Deleted unreferenced {kind}/{name}")


def main():
    try:
        execute(Kubernetes())
    except CleanupError as error:
        print(f"Legacy cleanup stopped: {error}", file=sys.stderr)
        return 1
    except Exception:
        print("Legacy cleanup stopped unexpectedly; no further resources were deleted", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
