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

Ordinary values are strings, including numeric-looking values. Configure
sensitive values with Secret Manager references. Auth can also carry forward
its existing signing and verification credentials as described below. Keep
credential values and connection strings out of JSON.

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
Secret on the next sync, except for the three Auth credentials carried forward
when omitted. A final empty environment is unsupported.

Run local, offline checks:

```sh
python3 -m unittest discover -s tests -v
python3 scripts/sync_service_env.py validate --service auth
```

`validate` checks syntax and shape only. Secret Manager access and Kubernetes
permissions are checked by Jenkins. Empty environment files are rejected and
must be completed with the application's actual settings before syncing.

## Kubernetes authentication and RBAC

The `humming-node24` Jenkins agent must run in `humming-cluster`, in namespace
`jenkins`, with `serviceAccountName: jenkins-gcp-agent` and the default
Kubernetes API service account token and CA mounted in its `gcloud` container.
Environment sync uses kubectl's in-cluster configuration, including the API
endpoint from the pod environment and its mounted token and CA. Its empty
`KUBECONFIG` prevents loading a user's kubeconfig. The GKE credential plugin
uses Google credentials, which can identify a different Kubernetes subject.

An operator with permission to manage the namespaced Role and RoleBinding
should apply the manifest if that grant is missing or out of date. Use operator
credentials and confirm the target cluster before applying it.

```sh
gcloud container clusters get-credentials humming-cluster \
  --region=asia-south1 --project=project-3ae33600-7198-48d4-a61
kubectl config current-context
kubectl --context=gke_project-3ae33600-7198-48d4-a61_asia-south1_humming-cluster \
  apply -f jenkins/jenkins-environment-rbac.yaml
```

The RoleBinding grants the existing Kubernetes ServiceAccount permissions in
`humming-dev`. The Role grants Secret creation in the namespace because RBAC
cannot restrict top-level `create` by name. Sync uses named Secret get/patch
and named Deployment get/patch/list/watch. Auth preflight also checks the
existing named read grant on `humming-auth-runtime-secrets`.
`kubectl rollout status` uses a `metadata.name` selector for Deployment list
and watch. Cleanup uses additional
workload list and named legacy-resource permissions already in the manifest.

The Jenkins preflight checks the actual API subject and permissions for every
selected service. It expects `system:serviceaccount:jenkins:jenkins-gcp-agent`.
To repeat the preflight without writes, run this in the job checkout in the
same Jenkins `gcloud` container.

```sh
unset KUBERNETES_MASTER
export KUBECONFIG=/dev/null
kubectl -n humming-dev auth whoami -o 'jsonpath={.status.userInfo.username}{"\n"}'
python3 scripts/sync_service_env.py preflight --service auth
```

The `whoami` command requests only the username. A local `--as` check cannot
establish which identity the agent actually uses. If the in-cluster identity
differs, correct the pod template or token mount before running the sync.

## Secret Manager

Create each referenced secret in `project-3ae33600-7198-48d4-a61` and ensure the
referenced version is enabled. Auth uses `humming-auth-database-url` and
`humming-auth-brevo-api-key`. Grant the existing Jenkins Workload Identity
principal or its mapped IAM service account `roles/secretmanager.secretAccessor`
on each referenced secret individually. The Workload Identity configuration is
managed outside this repository. Kubernetes authentication for sync uses the pod
token, and Secret Manager access continues to use the agent's Google credentials.

Secret values are decoded from the CLI's base64 response in memory and passed
to Kubernetes through stdin. Empty and whitespace-only Secret Manager values
fail validation. Spaces and newlines in valid decoded credentials are preserved.
Keep tracing off for environment operations. Python cannot guarantee memory zeroization, so use
the existing trusted Jenkins agent and do not enable external debug tracing.

## Routine Jenkins sync

Select `DEPLOY_MODE=ENV_SYNC_ONLY` and `ENV_SERVICE=auth` (the Jenkins defaults).
The pipeline validates `kubernetes/environments/auth.json`, runs the Kubernetes
preflight and resolves every selected Secret Manager reference before its first
Kubernetes write. Each Secret's complete data map is reconciled, preserving
unrelated metadata. Secret creation races and resource-version conflicts are
checked against fresh reads, up to three write attempts. If another writer
changes Secret values and they differ from the desired values, the sync stops
for review. Deployment patches use a fresh read and revalidate the app wiring.
The sync checks for a valid PostgreSQL `DATABASE_URL` for Auth and wherever
that key is configured, and requires `BREVO_API_KEY` in Brevo mode. Fields
such as development `TRUST_PROXY` may be intentionally empty.

Auth sync preserves `JWT_PRIVATE_KEY`, `JWT_PUBLIC_KEYS` and `VERIFICATION_SECRET`
when omitted from JSON. It prefers the Secret used by the current Deployment
and checks the other existing Auth Secret for missing credentials. The two JWT
keys are carried forward together. The sync stops if a required credential is
unavailable, including in development, so a rollout cannot replace existing
credentials with ephemeral keys. To recover, confirm the original credentials
are available in `humming-auth-env` or `humming-auth-runtime-secrets` before
rerunning the sync.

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

## Troubleshooting and recovery

- An identity mismatch points to the agent ServiceAccount or kubeconfig. Check
  the pod template and repeat `whoami` in its `gcloud` container. For Kubernetes
  `Unauthorized` or `API connectivity failure`, check the mounted token and CA,
  the in-cluster API endpoint and connectivity from the agent.
- For a preflight `Forbidden`, check the exact verb, namespace and resource in
  the message against the live Role and RoleBinding. A preflight pass followed
  by a write failure can indicate admission policy or a permission change.
- For a Secret Manager error, check the referenced ID, version and per-secret
  IAM grant for the agent's Google identity. A `Not found` response can also
  reflect restricted access. Keep payloads, raw Secret output and debug traces
  out of Jenkins logs and shared troubleshooting output.
- For a concurrent change, review the competing writer and the intended
  configuration before rerunning. For an invalid resource or unverified rollout,
  resolve the reported issue first. The rollout timeout remains 600 seconds.
- To resume a partial sync, rerun `ENV_SYNC_ONLY` for the same service after
  correcting the problem. A Secret write can succeed before a Deployment patch
  or rollout fails. The rerun checks Secret contents and the existing annotation
  and verifies rollout health even when no write is needed. To roll back an
  environment value, restore the reviewed JSON or select a known-good Secret
  Manager version, then rerun sync. Preserve the legacy Auth resources during
  recovery.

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
