#!/usr/bin/env python3
"""Synchronize service environments without logging values. Python standard library only."""

import argparse
import base64
import copy
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

SERVICES = ("auth", "catalog", "ingestion", "playback", "library")
PROJECT = "project-3ae33600-7198-48d4-a61"
NAMESPACE = "humming-dev"
ANNOTATION = "humming.io/environment-sha256"
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SECRET_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
VERSION = re.compile(r"^(latest|[1-9][0-9]*)$")


class SafeError(Exception):
    """Only identifiers and fixed messages may be included in this exception."""


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SafeError("Duplicate JSON key; check selected environment file")
        result[key] = value
    return result


def load_config(path):
    try:
        config = json.loads(path.read_text(), object_pairs_hook=unique_object)
    except (OSError, ValueError):
        raise SafeError(f"{path.name}: cannot read valid JSON") from None
    if not isinstance(config, dict) or not config:
        raise SafeError(f"{path.name}: supply a non-empty environment object before sync")
    for key, value in config.items():
        if not NAME.fullmatch(key):
            raise SafeError(f"{path.name}: invalid environment variable name")
        if isinstance(value, str):
            if "\x00" in value:
                raise SafeError(f"{path.name}: NUL is not allowed in environment values")
            continue
        if not isinstance(value, dict) or set(value) != {"secretManager"}:
            raise SafeError(f"{path.name}: values must be strings or secretManager references")
        ref = value["secretManager"]
        if (not isinstance(ref, dict) or set(ref) != {"secret", "version"}
                or not isinstance(ref["secret"], str) or not SECRET_NAME.fullmatch(ref["secret"])
                or not isinstance(ref["version"], str) or not VERSION.fullmatch(ref["version"])):
            raise SafeError(f"{path.name}: invalid Secret Manager reference")
    return config


def digest(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode()).hexdigest()


def encode(values):
    return {key: base64.b64encode(value.encode()).decode() for key, value in values.items()}


def decode(resource):
    try:
        return {key: base64.b64decode(value, validate=True).decode("utf-8")
                for key, value in resource.get("data", {}).items()}
    except (ValueError, UnicodeError):
        raise SafeError("Kubernetes Secret contains invalid base64 or non-UTF-8 values") from None


class Client:
    def run(self, args, payload=None):
        # Never echo stdout/stderr on errors: server messages may contain the payload.
        try:
            result = subprocess.run(args, input=payload, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, check=False)
        except OSError:
            raise SafeError(f"Unable to execute {args[0]}") from None
        if result.returncode:
            raise SafeError(f"{args[0]} operation failed; check identity, permissions and resource availability")
        return result.stdout

    def kubectl(self, *args, payload=None):
        return self.run(["kubectl", "-n", NAMESPACE, *args], payload)

    def get(self, kind, name):
        raw = self.kubectl("get", kind, name, "--ignore-not-found", "-o", "json")
        return json.loads(raw) if raw.strip() else None

    def resolve(self, config):
        values = {}
        for key, value in config.items():
            if isinstance(value, str):
                values[key] = value
                continue
            ref = value["secretManager"]
            try:
                # --out-file=- returns raw bytes; unlike formatted CLI output it preserves
                # trailing newlines. No resolved value goes in argv or a disk file.
                raw = self.run(["gcloud", "secrets", "versions", "access", ref["version"],
                                "--secret", ref["secret"], "--project", PROJECT,
                                "--out-file=-"])
                values[key] = raw.decode("utf-8")
            except (SafeError, UnicodeError):
                raise SafeError(f"Cannot resolve Secret Manager reference for {key}") from None
            if "\x00" in values[key]:
                raise SafeError(f"Secret Manager value for {key} contains NUL")
        return values

    def write_secret(self, name, old, values):
        if old is not None and decode(old) == values:
            return False
        if old is None:
            body = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                    "metadata": {"name": name, "namespace": NAMESPACE}, "data": encode(values)}
            self.kubectl("create", "-f", "-", payload=json.dumps(body).encode())
        else:
            if old.get("immutable"):
                raise SafeError(f"{name}: immutable Secret cannot be updated")
            # Replace the ENTIRE data map, including deleted keys, with an optimistic
            # concurrency guard. JSON Patch leaves all other metadata untouched.
            patch = [{"op": "test", "path": "/metadata/resourceVersion",
                      "value": old["metadata"]["resourceVersion"]},
                     {"op": "add", "path": "/data", "value": encode(values)}]
            self.kubectl("patch", "secret", name, "--type=json", "--patch-file=/dev/stdin",
                         payload=json.dumps(patch).encode())
        return True

    def verify_secret(self, name, expected):
        actual = self.get("secret", name)
        if actual is None or decode(actual) != expected:
            raise SafeError(f"{name}: Kubernetes Secret verification failed; expected environment keys are missing or differ")

    def patch_deployment(self, deployment, values):
        template = copy.deepcopy(deployment["spec"]["template"])
        template.setdefault("metadata", {}).setdefault("annotations", {})[ANNOTATION] = digest(values)
        patch = [{"op": "test", "path": "/metadata/resourceVersion",
                  "value": deployment["metadata"]["resourceVersion"]},
                 {"op": "replace", "path": "/spec/template", "value": template}]
        self.kubectl("patch", "deployment", deployment["metadata"]["name"],
                     "--type=json", "--patch-file=/dev/stdin", payload=json.dumps(patch).encode())

    def rollout(self, name):
        try:
            self.kubectl("rollout", "status", f"deployment/{name}", "--timeout=600s")
        except SafeError:
            raise SafeError(f"{name}: rollout failed or timed out; environment is PENDING. Rerun to recover/check it") from None


def application(deployment):
    containers = deployment["spec"]["template"]["spec"]["containers"]
    matches = [(i, item) for i, item in enumerate(containers) if item["name"] == "app"]
    if len(matches) != 1:
        raise SafeError("Expected exactly one application container named app; review Deployment first")
    return matches[0]


def managed(app, secret_name):
    return (app.get("envFrom") == [{"secretRef": {"name": secret_name}}]
            and all(set(item.get("valueFrom", {})) in ({"fieldRef"}, {"resourceFieldRef"})
                    for item in app.get("env", [])))


def legacy_auth_environment(app):
    refs = app.get("envFrom", [])
    expected_refs = [
        {"configMapRef": {"name": "humming-auth-service-config"}},
        {"secretRef": {"name": "humming-auth-runtime-secrets"}},
    ]
    if len(refs) != 2 or {json.dumps(ref, sort_keys=True) for ref in refs} != {
            json.dumps(ref, sort_keys=True) for ref in expected_refs}:
        return False
    expected_database_url = {
        "name": "DATABASE_URL",
        "valueFrom": {"secretKeyRef": {"name": "humming-auth-db", "key": "DATABASE_URL"}},
    }
    return app.get("env", []) in ([], [expected_database_url])


def migrate_auth_environment(deployment):
    _, app = application({"spec": {"template": deployment["spec"]["template"]}})
    app["envFrom"] = [{"secretRef": {"name": "humming-auth-env"}}]
    app.pop("env", None)


def execute(client, mode, services, directory):
    # All config validation and ALL secret resolution precede Kubernetes mutation.
    configs = {service: load_config(directory / f"{service}.json") for service in services}
    if mode == "validate":
        print(f"Validated {len(configs)} environment file(s); no values displayed")
        return
    if mode != "sync":
        raise SafeError("Unsupported environment operation")
    resolved = {service: client.resolve(config) for service, config in configs.items()}
    plans = []
    for service in services:
        name, secret_name = f"humming-{service}-service", f"humming-{service}-env"
        deployment = client.get("deployment", name)
        if service == "auth" and deployment is None:
            raise SafeError(f"{name}: initial migration incomplete; deploy the Auth workload in {NAMESPACE} before environment sync")
        old = client.get("secret", secret_name)
        values = resolved[service]
        migrate_auth = False
        if deployment is not None:
            _, app = application(deployment)
            if not managed(app, secret_name):
                if service == "auth" and legacy_auth_environment(app):
                    migrate_auth = True
                    dynamic = []
                else:
                    raise SafeError(f"{name}: initial migration incomplete; expected {secret_name} or the known legacy Auth configuration; review the Deployment before sync")
            else:
                dynamic = app.get("env", [])
        else:
            dynamic = []
        if dynamic and set(values) & {item["name"] for item in dynamic}:
            raise SafeError(f"{name}: JSON conflicts with preserved downward/resource API variable")
        if old and old.get("immutable") and decode(old) != values:
            raise SafeError(f"{secret_name}: immutable Secret cannot be updated")
        if sum(len(key.encode()) + len(value.encode()) for key, value in values.items()) > 1000000:
            raise SafeError(f"{name}: environment exceeds Kubernetes Secret size limit")
        plans.append((name, secret_name, deployment, old, values, migrate_auth))
    for name, secret_name, deployment, old, values, migrate_auth in plans:
        changed = client.write_secret(secret_name, old, values)
        client.verify_secret(secret_name, values)
        print(f"{secret_name}: {'updated' if changed else 'unchanged'}; verified {len(values)} environment keys")
        if deployment is None:
            print(f"{name}: Secret prepared; application deployment PENDING (no restart)")
            continue
        annotation = deployment["spec"]["template"].get("metadata", {}).get("annotations", {}).get(ANNOTATION)
        if migrate_auth or annotation != digest(values):
            if migrate_auth:
                migrate_auth_environment(deployment)
            client.patch_deployment(deployment, values)
            print(f"{name}: rollout requested")
        # Always check even a no-op: last attempt may have failed after writing the
        # Secret or annotation. Never record success before rollout status succeeds.
        client.rollout(name)
        print(f"{name}: rollout verified")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("validate", "sync"))
    parser.add_argument("--service", choices=("all", *SERVICES), required=True)
    parser.add_argument("--directory", type=Path,
                        default=Path(__file__).resolve().parents[1] / "kubernetes/environments")
    args = parser.parse_args()
    try:
        execute(Client(), args.mode, SERVICES if args.service == "all" else (args.service,), args.directory)
    except SafeError as error:
        print(f"Environment operation failed: {error}", file=sys.stderr)
        return 1
    except Exception:
        # Do not let tracebacks, decode errors, or API payloads disclose values.
        print("Environment operation failed unexpectedly; inspect configuration/permissions without logging values",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
