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
from urllib.parse import urlsplit

SERVICES = ("auth", "catalog", "ingestion", "playback", "library")
PROJECT = "project-3ae33600-7198-48d4-a61"
NAMESPACE = "humming-dev"
JENKINS_IDENTITY = "system:serviceaccount:jenkins:jenkins-gcp-agent"
WRITE_ATTEMPTS = 3
AUTH_LEGACY_SECRET = "humming-auth-runtime-secrets"
AUTH_CREDENTIAL_GROUPS = (("JWT_PRIVATE_KEY", "JWT_PUBLIC_KEYS"), ("VERIFICATION_SECRET",))
ANNOTATION = "humming.io/environment-sha256"
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SECRET_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
VERSION = re.compile(r"^(latest|[1-9][0-9]*)$")


class SafeError(Exception):
    """Only identifiers and fixed messages may be included in this exception."""


class CommandError(SafeError):
    def __init__(self, operation, target, category, exit_code):
        self.category = category
        super().__init__(f"{operation} {target}: {category} (exit {exit_code})")


KUBERNETES_REASONS = {
    b"AlreadyExists": "Already exists",
    b"BadRequest": "Invalid resource",
    b"Conflict": "Resource version conflict",
    b"Forbidden": "Forbidden",
    b"Invalid": "Invalid resource",
    b"NotFound": "Not found",
    b"ServerTimeout": "Timeout",
    b"ServiceUnavailable": "API connectivity failure",
    b"Timeout": "Timeout",
    b"Unauthorized": "Unauthorized",
}


def failure_category(stderr):
    # Match known markers privately. An API error can include the request body.
    status = re.search(rb"^Error from server \(([A-Za-z]+)\):", stderr, re.MULTILINE)
    reason = KUBERNETES_REASONS.get(status[1]) if status else None
    if reason is not None:
        return reason
    patterns = (
        ("Forbidden", rb"\bPERMISSION_DENIED\b|\bis forbidden:|Permission 'secretmanager\.versions\.access' denied"),
        ("Unauthorized", rb"\(Unauthorized\)|\bUNAUTHENTICATED\b|server has asked for the client to provide credentials|"
                         rb"^error: Unauthorized|no configuration has been provided"),
        ("Not found", rb"\bNOT_FOUND\b|^error: object has been deleted$|Secret (?:Version )?\[.+\] not found"),
        ("Already exists", rb"\bALREADY_EXISTS\b"),
        ("Resource version conflict", rb"the object has been modified;"),
        ("Invalid resource", rb"\b(?:INVALID_ARGUMENT|FAILED_PRECONDITION)\b|^The .+ is invalid:|"
                             rb"^(?:error: )?The request is invalid:"),
        ("Timeout", rb"\bDEADLINE_EXCEEDED\b|timed out|context deadline exceeded|exceeded its progress deadline|i/o timeout"),
        ("API connectivity failure", rb"\bUNAVAILABLE\b|unable to connect to the server|connection refused|connection reset|"
                                    rb"no such host|no route to host|x509:|TLS handshake|network is unreachable"),
    )
    for category, pattern in patterns:
        if re.search(pattern, stderr, re.IGNORECASE | re.MULTILINE):
            return category
    return "Unknown error"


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
    def run(self, args, operation, target, *, payload=None, timeout=60):
        # Never echo stdout/stderr on errors: server messages may contain the payload.
        try:
            result = subprocess.run(args, input=payload, capture_output=True,
                                    check=False, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise CommandError(operation, target, "Timeout", "unavailable") from None
        except OSError:
            raise CommandError(operation, target, "Unable to execute", "unavailable") from None
        if result.returncode:
            category = failure_category(result.stderr)
            if (operation == "kubectl auth can-i" and result.returncode == 1
                    and (result.stdout.strip() == b"no" or result.stdout.startswith(b"no - "))):
                category = "Forbidden"
            raise CommandError(operation, target, category, result.returncode)
        return result.stdout

    def kubectl(self, operation, resource, *args, **kwargs):
        return self.run(["kubectl", "-n", NAMESPACE, *args], f"kubectl {operation}",
                        f"{resource} in namespace {NAMESPACE}", **kwargs)

    def preflight(self, services):
        raw = self.kubectl("auth whoami", "runtime identity", "auth", "whoami",
                           "-o", "jsonpath={.status.userInfo.username}")
        if raw.strip() != JENKINS_IDENTITY.encode():
            raise SafeError(f"Kubernetes runtime identity mismatch in namespace {NAMESPACE}; "
                            f"expected {JENKINS_IDENTITY}. Check the agent ServiceAccount and kubeconfig")
        print(f"Kubernetes runtime identity verified: {JENKINS_IDENTITY}", flush=True)
        self.require_permission("create", "secrets")
        for service in services:
            for verb in ("get", "patch"):
                self.require_permission(verb, f"secrets/humming-{service}-env")
            for verb in ("get", "patch", "list", "watch"):
                # rollout status lists and watches with a metadata.name field selector.
                self.require_permission(verb, f"deployments.apps/humming-{service}-service")
        if "auth" in services:
            self.require_permission("get", f"secrets/{AUTH_LEGACY_SECRET}")
        print(f"Kubernetes permissions verified for {len(services)} service(s) in {NAMESPACE}")

    def require_permission(self, verb, resource):
        raw = self.kubectl("auth can-i", f"{verb} {resource}", "auth", "can-i", verb, resource)
        if raw.strip() != b"yes":
            raise SafeError(f"Unexpected permission response for {verb} {resource} in namespace {NAMESPACE}")

    def get(self, kind, name):
        raw = self.kubectl("get", f"{kind}/{name}", "get", kind, name, "--ignore-not-found", "-o", "json")
        return json.loads(raw) if raw.strip() else None

    def resolve(self, config):
        values = {}
        for key, value in config.items():
            if isinstance(value, str):
                values[key] = value
                continue
            ref = value["secretManager"]
            raw = self.run(["gcloud", "secrets", "versions", "access", ref["version"],
                            "--secret", ref["secret"], "--project", PROJECT, "--format=get(payload.data)"],
                           "Secret Manager access",
                           f"{ref['secret']}/versions/{ref['version']} for {key} in project {PROJECT}")
            # Strip framing from the CLI's base64 representation, never from the decoded value.
            encoded = raw.strip()
            try:
                values[key] = base64.b64decode(encoded, altchars=b"-_", validate=True).decode("utf-8")
            except UnicodeError:
                raise SafeError(f"Secret Manager value for {key} is not UTF-8") from None
            except ValueError:
                raise SafeError(f"Secret Manager returned invalid base64 for {key}") from None
            if not values[key].strip():
                raise SafeError(f"Secret Manager returned an empty or whitespace-only value for {key}")
            if "\x00" in values[key]:
                raise SafeError(f"Secret Manager value for {key} contains NUL")
        return values

    def write_secret(self, name, original, values):
        original_values = decode(original) if original is not None else None
        for attempt in range(WRITE_ATTEMPTS):
            current = self.get("secret", name)
            current_values = decode(current) if current is not None else None
            if current_values == values:
                return False
            if (current_values != original_values or resource_uid(current) != resource_uid(original)):
                raise SafeError(f"secret/{name} in namespace {NAMESPACE}: concurrent Secret change; review before retrying")
            try:
                if current is None:
                    body = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                            "metadata": {"name": name, "namespace": NAMESPACE}, "data": encode(values)}
                    self.kubectl("create", f"secret/{name}", "create", "-f", "-",
                                 payload=json.dumps(body).encode())
                else:
                    if current.get("immutable"):
                        raise SafeError(f"{name}: immutable Secret cannot be updated")
                    # A JSON Patch add replaces the whole map even if data already exists.
                    self.patch("secret", name, current, "add", "/data", encode(values))
                return True
            except CommandError as error:
                retry_category = "Already exists" if current is None else "Resource version conflict"
                if error.category != retry_category or attempt == WRITE_ATTEMPTS - 1:
                    raise

    def verify_secret(self, name, expected):
        actual = self.get("secret", name)
        if actual is None or decode(actual) != expected:
            raise SafeError(f"{name}: Kubernetes Secret verification failed; expected environment keys are missing or differ")

    def patch(self, kind, name, current, operation, path, value):
        # Supply the read version so the API server returns a native conflict for stale writes.
        patch = [{"op": "replace", "path": "/metadata/resourceVersion",
                  "value": current["metadata"]["resourceVersion"]},
                 {"op": operation, "path": path, "value": value}]
        self.kubectl("patch", f"{kind}/{name}", "patch", kind, name, "--type=json",
                     "--patch-file=/dev/stdin", payload=json.dumps(patch).encode())

    def rollout(self, name):
        try:
            raw = self.kubectl("rollout status", f"deployment/{name}", "rollout", "status",
                               f"deployment/{name}", "--timeout=600s", timeout=660)
        except CommandError as error:
            raise SafeError(f"{error}; environment rollout is PENDING") from None
        if f'deployment "{name}" successfully rolled out'.encode() not in raw.splitlines():
            raise SafeError(f"deployment/{name} in namespace {NAMESPACE}: rollout was not confirmed; environment is PENDING")


def resource_uid(resource):
    return resource["metadata"].get("uid") if resource is not None else None


def environment_annotation(deployment):
    return deployment["spec"]["template"].get("metadata", {}).get("annotations", {}).get(ANNOTATION)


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
        {"secretRef": {"name": AUTH_LEGACY_SECRET}},
    ]
    if len(refs) != 2 or {json.dumps(ref, sort_keys=True) for ref in refs} != {
            json.dumps(ref, sort_keys=True) for ref in expected_refs}:
        return False
    expected_database_url = {
        "name": "DATABASE_URL",
        "valueFrom": {"secretKeyRef": {"name": "humming-auth-db", "key": "DATABASE_URL"}},
    }
    return app.get("env", []) in ([], [expected_database_url])


def validate_deployment(service, name, secret_name, deployment, values):
    if deployment is None:
        if service == "auth":
            raise SafeError(f"{name}: initial migration incomplete; deploy the Auth workload in {NAMESPACE} before environment sync")
        return False
    _, app = application(deployment)
    if not managed(app, secret_name):
        if service == "auth" and legacy_auth_environment(app):
            return True
        raise SafeError(f"{name}: initial migration incomplete; expected {secret_name} or the known legacy Auth configuration; review the Deployment before sync")
    if set(values) & {item["name"] for item in app.get("env", [])}:
        raise SafeError(f"{name}: JSON conflicts with preserved downward/resource API variable")
    return False


def reconcile_deployment(client, service, name, secret_name, original, values):
    checksum = digest(values)
    original_annotation = environment_annotation(original) if original is not None else None
    original_migration = validate_deployment(service, name, secret_name, original, values)
    for attempt in range(WRITE_ATTEMPTS):
        current = client.get("deployment", name)
        if original is not None and (current is None or resource_uid(original) != resource_uid(current)):
            raise SafeError(f"deployment/{name} in namespace {NAMESPACE}: Deployment disappeared or was replaced; review before retrying")
        migrate_auth = validate_deployment(service, name, secret_name, current, values)
        if current is None:
            print(f"{name}: Secret prepared; application deployment PENDING (no restart)")
            return
        if migrate_auth and not original_migration:
            raise SafeError(f"deployment/{name} in namespace {NAMESPACE}: Auth environment wiring changed during sync; review before retrying")
        annotation = environment_annotation(current)
        if annotation not in (original_annotation, checksum):
            raise SafeError(f"deployment/{name} in namespace {NAMESPACE}: concurrent environment annotation change; review before retrying")
        if not migrate_auth and annotation == checksum:
            break
        desired = copy.deepcopy(current)
        template = desired["spec"]["template"]
        template.setdefault("metadata", {}).setdefault("annotations", {})[ANNOTATION] = checksum
        if migrate_auth:
            _, app = application(desired)
            app["envFrom"] = [{"secretRef": {"name": secret_name}}]
            app.pop("env", None)
        try:
            client.patch("deployment", name, current, "replace", "/spec/template", template)
        except CommandError as error:
            if error.category != "Resource version conflict" or attempt == WRITE_ATTEMPTS - 1:
                raise
        else:
            print(f"{name}: rollout requested")
            break

    # A previous attempt may have written the annotation and then failed the rollout.
    client.rollout(name)
    rolled_out = client.get("deployment", name)
    if (rolled_out is None or resource_uid(rolled_out) != resource_uid(current)
            or environment_annotation(rolled_out) != checksum
            or validate_deployment(service, name, secret_name, rolled_out, values)):
        raise SafeError(f"deployment/{name} in namespace {NAMESPACE}: environment configuration changed during rollout")
    client.verify_secret(secret_name, values)
    print(f"{name}: rollout verified")


def preserve_auth_credentials(client, values, managed_secret, migrating):
    missing_groups = [group for group in AUTH_CREDENTIAL_GROUPS if any(key not in values for key in group)]
    if not missing_groups:
        return
    sources = (AUTH_LEGACY_SECRET, managed_secret) if migrating else (managed_secret, AUTH_LEGACY_SECRET)
    for source in sources:
        resource = client.get("secret", source) if isinstance(source, str) else source
        data = resource.get("data", {}) if resource is not None else {}
        for group in missing_groups[:]:
            existing = decode({"data": {key: data[key] for key in group if key in data}})
            if any(value.strip() for value in existing.values()):
                # Keep a JWT pair together rather than merging partial pairs from different Secrets.
                for key, value in existing.items():
                    values.setdefault(key, value)
                missing_groups.remove(group)
        if not missing_groups:
            return


def postgres_url(value):
    if (not value.startswith(("postgres://", "postgresql://"))
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
            or re.search(r"%(?![0-9a-fA-F]{2})", value)):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return bool(parsed.hostname and "#" not in value and port != 0)


def validate_environment(service, values):
    size = 0
    for key, value in values.items():
        if "\x00" in value:
            raise SafeError(f"{service}: {key} contains NUL")
        try:
            size += len(key.encode("utf-8")) + len(value.encode("utf-8"))
        except UnicodeError:
            raise SafeError(f"{service}: {key} is not valid UTF-8") from None
    if size > 1000000:
        raise SafeError(f"humming-{service}-service: environment exceeds Kubernetes Secret size limit")
    if (service == "auth" or "DATABASE_URL" in values) and not postgres_url(values.get("DATABASE_URL", "")):
        raise SafeError(f"{service}: DATABASE_URL must be a non-empty PostgreSQL connection URL")
    if values.get("EMAIL_MODE") == "brevo" and not values.get("BREVO_API_KEY", "").strip():
        raise SafeError(f"{service}: BREVO_API_KEY is required when EMAIL_MODE is brevo")
    if service == "auth":
        missing = [key for group in AUTH_CREDENTIAL_GROUPS for key in group if not values.get(key, "").strip()]
        if missing:
            raise SafeError(f"auth: missing existing credentials: {', '.join(missing)}")
        if len(values["VERIFICATION_SECRET"].encode("utf-16-le")) < 64:
            raise SafeError("auth: VERIFICATION_SECRET must be at least 32 characters")
        if values.get("EMAIL_MODE") == "webhook" and not (
                values.get("EMAIL_WEBHOOK_URL", "").startswith("https://")
                and len(values.get("EMAIL_WEBHOOK_TOKEN", "")) >= 16
                and values["EMAIL_WEBHOOK_TOKEN"].strip()):
            raise SafeError("auth: webhook email requires an HTTPS EMAIL_WEBHOOK_URL and an EMAIL_WEBHOOK_TOKEN of at least 16 characters")


def execute(client, mode, services, directory):
    if mode == "preflight":
        client.preflight(services)
        return
    # All config validation and ALL secret resolution precede Kubernetes mutation.
    configs = {service: load_config(directory / f"{service}.json") for service in services}
    if mode == "validate":
        print(f"Validated {len(configs)} environment file(s); no values displayed")
        return
    if mode != "sync":
        raise SafeError("Unsupported environment operation")
    resolved = {service: client.resolve(config) for service, config in configs.items()}
    # The CLI also enforces preflight when invoked outside Jenkins.
    client.preflight(services)
    plans = []
    for service in services:
        name, secret_name = f"humming-{service}-service", f"humming-{service}-env"
        deployment = client.get("deployment", name)
        old = client.get("secret", secret_name)
        values = resolved[service]
        migrating = validate_deployment(service, name, secret_name, deployment, values)
        if service == "auth":
            preserve_auth_credentials(client, values, old, migrating)
            validate_deployment(service, name, secret_name, deployment, values)
        validate_environment(service, values)
        if old and old.get("immutable") and decode(old) != values:
            raise SafeError(f"{secret_name}: immutable Secret cannot be updated")
        plans.append((service, name, secret_name, deployment, old, values))
    for service, name, secret_name, deployment, old, values in plans:
        changed = client.write_secret(secret_name, old, values)
        client.verify_secret(secret_name, values)
        print(f"{secret_name}: {'updated' if changed else 'unchanged'}; verified {len(values)} environment keys")
        reconcile_deployment(client, service, name, secret_name, deployment, values)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("validate", "preflight", "sync"))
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
