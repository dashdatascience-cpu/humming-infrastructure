# Service environments

The JSON files in this directory are the source of truth for the five Humming
service environments. Jenkins resolves each file and synchronizes its complete
environment to the corresponding Kubernetes Secret in `humming-dev`:

| Service | JSON file | Kubernetes Secret |
| --- | --- | --- |
| auth | `auth.json` | `humming-auth-env` |
| catalog | `catalog.json` | `humming-catalog-env` |
| ingestion | `ingestion.json` | `humming-ingestion-env` |
| playback | `playback.json` | `humming-playback-env` |
| library | `library.json` | `humming-library-env` |

The application container is named `app`. Its Deployment must reference only
its corresponding service Secret through `envFrom`. The auth Deployment template
is in `kubernetes/services/auth/deployment.yaml`; the other application
Deployments are managed by their application repositories.

## JSON format

Ordinary values are strings, including numeric-looking values. Sensitive values
must use a Secret Manager reference; never commit credentials or connection
strings in JSON.

```json
{
  "NODE_ENV": "production",
  "PORT": "3000",
  "DATABASE_URL": {
    "secretManager": {
      "secret": "humming-catalog-database-url",
      "version": "latest"
    }
  }
}
```

Environment names must match `[A-Za-z_][A-Za-z0-9_]*`. Duplicate keys, empty
objects, non-string ordinary values, NUL values, and malformed Secret Manager
references fail validation. Deleting a key removes it from the Kubernetes
Secret on the next sync. A final empty environment is unsupported.

Run local, offline checks:

```sh
python3 -m unittest discover -s tests -v
python3 scripts/sync_service_env.py validate --service auth
```

`validate` checks syntax and shape only. Secret Manager access and Kubernetes
permissions are checked by Jenkins. Empty environment files are rejected and
must be completed with the application's actual settings before syncing.

Before the first sync, apply `jenkins/jenkins-environment-rbac.yaml` so the
Jenkins identity can create the managed Secrets. Kubernetes RBAC cannot limit
the `create` verb with `resourceNames`; the added permission is therefore
namespace-scoped to `humming-dev`. Existing get/patch and cleanup access remains
restricted to the named resources in that Role.

## Secret Manager

Create each referenced Secret Manager secret and grant the existing Jenkins GCP
identity `roles/secretmanager.secretAccessor` on that secret only. The identity
and its Workload Identity binding are managed outside this repository; do not
add service-account keys or project-wide access.

Secret values are read as raw bytes, kept out of logs, and passed to Kubernetes
without writing them to workspace files or command arguments. Keep tracing off
for environment operations. Python cannot guarantee memory zeroization, so use
the existing trusted Jenkins agent and do not enable external debug tracing.

## Routine Jenkins sync

Select `DEPLOY_MODE=ENV_SYNC_ONLY` and `ENV_SERVICE=auth` (the Jenkins defaults).
The pipeline validates `kubernetes/environments/auth.json` and resolves every
selected Secret Manager reference before its first Kubernetes write. Each
Secret's complete data map is reconciled; unrelated metadata is preserved.
After creating or updating the Secret, Jenkins reads it back and verifies the
complete expected key/value map without printing values. Only changed values
update the Deployment's
`humming.io/environment-sha256` pod-template annotation and trigger a rollout.
No-op syncs still verify rollout health. A failed rollout is reported as
pending, never as success.

The `ENV_SYNC_ONLY` choice is first so it is Jenkins' default; a Traefik-only
build does not process service environments. Auth sync accepts either the
managed `humming-auth-env` reference or the known legacy configuration
(`humming-auth-service-config`, `humming-auth-runtime-secrets`, and the optional
explicit `DATABASE_URL` reference to `humming-auth-db`). For that legacy
configuration, Jenkins creates and verifies `humming-auth-env` first, then
patches the app container to use it and removes the explicit override so the
JSON-managed `DATABASE_URL` takes effect. It preserves all three legacy
resources. Unexpected or incomplete wiring fails before mutation with an
actionable setup error. Do not select `LEGACY_CLEANUP` while recovering Auth;
that is a separate, explicitly confirmed migration cleanup.

If a non-Auth service has no Deployment in this repository, the sync prepares
its Secret and reports that application deployment is pending. Its application
owner must ensure its `app` container references the matching
`humming-<service>-env` Secret before deploying. Auth must already have its
Deployment so Jenkins can verify the rollout; a missing Auth Deployment fails
the sync as incomplete setup.

## Guarded legacy cleanup

After all five services use their JSON-managed Secrets, run Jenkins manually
with `DEPLOY_MODE=LEGACY_CLEANUP` and confirm the separate cleanup-stage prompt.
This stage checks that every service Deployment references only its new Secret,
that the Secret matches its pod-template hash annotation, and that every
Deployment rollout is healthy. It does not run as part of environment sync or
Traefik deployment.

Before cleanup, pause workload/configuration writers. The cleanup script scans
Deployments, StatefulSets, DaemonSets, ReplicaSets, ReplicationControllers,
Jobs, CronJobs, and Pods in `humming-dev`; it checks all containers, including
sidecars and init containers, environment references, image pull Secrets, and
Secret/ConfigMap volumes. A resource still referenced anywhere is preserved.

The delete allowlist is intentionally limited to the exact legacy resources
identified in the auth Deployment before migration:

- ConfigMap `humming-auth-service-config`
- Secret `humming-auth-db`
- Secret `humming-auth-runtime-secrets`

There are no legacy ConfigMap or Secret resource manifests in this repository;
these names exist only in the guarded cleanup allowlist and its narrow RBAC rule.
Only an allowlisted resource with no current workload references can be deleted.
The cleanup does not use labels, selectors, wildcards, or dynamic resource
discovery for deletion. It never deletes `humming-<service>-env` Secrets and
never accesses, modifies, or deletes Secret Manager entries. Add another legacy
resource to the allowlist only after reviewing its exact name and scanning all
workload references. The cleanup stage must be run only after successful JSON
migration and healthy rollout verification; local tests do not contact or
delete live Kubernetes resources.

The Jenkins Role in `jenkins/jenkins-environment-rbac.yaml` grants
namespace-scoped Secret creation, named get/patch access to the five new
environment Secrets, and named delete access only to the allowlisted legacy
resources. Its namespace-scoped workload list permissions are used solely for
reference checks.
