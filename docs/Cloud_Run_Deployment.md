# Cloud Run Deployment — Startup Kit App

This document covers deploying the Startup Kit app to Google Cloud Run in the real
`toptal-delivery-apps` project, building on the Firestore/Cloud Storage backend set up in
`docs/GCP_Firestore_CloudStorage_Setup.md`. That document covers the storage layer; this one
covers running the app itself in the cloud. For a plain-language overview of what the app actually
does and how it uses AI, see `docs/How_the_Startup_Kit_App_Works.md`.

Every step below is written to be re-run from scratch by someone who has never done this
before — each check includes the actual command to run, not just a statement of what was found.

## Architecture

![Startup Kit App architecture: browser through IAP, load balancer, Cloud Run, to Firestore, Cloud Storage, Secret Manager, and the external Anthropic API](cloud-run-architecture.svg)

A request from a browser is authenticated by Identity-Aware Proxy, passes through the load
balancer (`startup-kit.toptal.tech`, managed certificate), and reaches the Cloud Run service,
which runs as the `cloudrun-sa` identity. From there, the running app reads and writes Firestore
and Cloud Storage, reads the Anthropic API key from Secret Manager, and calls the external
Anthropic API for LLM extraction (the only component outside this GCP project entirely).

---

## 1. Prerequisites

- Real Firestore database and composite index live in `toptal-delivery-apps` (see the other doc)
- Real Cloud Storage bucket `toptal-startup-kit-outputs`, correctly bucket-scoped (not
  project-wide) IAM
- Service account `cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com` already has:
  - `Cloud Datastore User` (Firestore read/write)
  - `Storage Object Admin`, scoped to `toptal-startup-kit-outputs` specifically
- `FirestoreReviewStorage` fully implemented, tested against local emulators, and confirmed
  working end-to-end through the real browser UI (`HTL-14`, `HTL-38`)
- A reviewed `Dockerfile` and `.dockerignore` in the repo root, using `python:3.14-slim` to match
  the real locally-tested interpreter, with no secrets or emulator host variables baked in

### Install and authenticate the `gcloud` CLI (one time, per machine)

1. Download and run the installer from `https://cloud.google.com/sdk/docs/install`
   (`GoogleCloudSDKInstaller.exe` on Windows).
2. Open a **brand new** terminal window after install finishes (PATH changes don't apply to
   already-open windows).
3. Confirm it installed:
   ```powershell
   gcloud --version
   ```
4. Authenticate as your real work account (not a personal Gmail — watch for this if the sign-in
   browser prompt defaults to an already-logged-in account):
   ```powershell
   gcloud auth login
   ```
5. Point it at the right project (it may default to an unrelated project from prior work):
   ```powershell
   gcloud config set project toptal-delivery-apps
   ```
6. Confirm both:
   ```powershell
   gcloud auth list
   gcloud config get-value project
   ```
   `gcloud auth list` should show your real work account marked active (`*`);
   `gcloud config get-value project` should print `toptal-delivery-apps`.

---

## 2. Required APIs

### Check what's currently enabled

```powershell
gcloud services list --enabled
```

### Required for this deployment

| API | Why |
|---|---|
| `firestore.googleapis.com` | Run storage backend |
| `storage.googleapis.com` | Generated file storage |
| `run.googleapis.com` | Cloud Run itself |
| `artifactregistry.googleapis.com` | Stores the built container image |
| `cloudbuild.googleapis.com` | Builds the container image from source |
| `secretmanager.googleapis.com` | Stores the LLM API key and shared secrets outside the image |
| `drive.googleapis.com` | Saves generated artifacts directly to Toptal Workspace Google Drive in native format (`DEL-01`) |
| `sqladmin.googleapis.com` | Manages the Cloud SQL instance used for the governance-platform bridge export (`BRG-01`) |

### If any are missing

Enabling an API requires `roles/serviceusage.serviceUsageAdmin` (or equivalent). If you hit:

```
Missing required permission
You are missing the required permission serviceusage.services.enable on project toptal-delivery-apps.
```

you do not have this role. Request IT enable the **specific missing API by name** (not a broad
admin role) — e.g.: *"Could you enable `secretmanager.googleapis.com` and
`cloudbuild.googleapis.com` on `toptal-delivery-apps`? I'm missing `serviceusage.services.enable`
to do it myself."* Re-run the `gcloud services list --enabled` check above once they confirm.

---

## 3. Required IAM roles

### For the account running `gcloud` (the person deploying)

| Role | Why | How to request if missing |
|---|---|---|
| `roles/artifactregistry.writer` | Required for `gcloud run deploy --source` to create/push to an Artifact Registry repo, **and** required to pull a pre-built image back out for deployment (confirmed: `gcr.io` pushes are backed by Artifact Registry under the hood as of this writing, so this role is needed regardless of which deploy path is used — see Section 5's deviation log) | *"I need `roles/artifactregistry.writer` on `toptal-delivery-apps` to deploy to Cloud Run — both `gcloud run deploy --source` and deploying a pre-built image need it."* |
| `roles/storage.admin` | Creating the Cloud Build staging bucket if it doesn't already exist (Section 5) | Already granted project-wide as of this writing |

### For `cloudrun-sa` (the identity the deployed service runs as)

| Role | Scope | Why |
|---|---|---|
| `roles/datastore.user` | Project-wide | Already granted |
| `roles/storage.objectAdmin` | `toptal-startup-kit-outputs` bucket only | Already granted |
| `roles/storage.legacyBucketReader` | `toptal-startup-kit-outputs` bucket only | **Deviation log, confirmed real:** `objectAdmin` alone is not enough. A real Generate-documents run failed with `403 ... does not have storage.buckets.get access`. `storage.buckets.get` (reading the bucket's own metadata, which the client library calls to confirm the bucket exists before uploading) is a distinct permission from reading/writing/deleting the objects inside it, which is all `objectAdmin` actually covers. Grant both roles together: `gcloud storage buckets add-iam-policy-binding gs://toptal-startup-kit-outputs --member="serviceAccount:cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com" --role="roles/storage.legacyBucketReader"`. This takes effect immediately -- no redeploy needed. |
| `roles/secretmanager.secretAccessor` | The `anthropic-api-key` secret only | Granted in Section 4 below |

### How to check your own current roles

Open in a browser:
```
https://console.cloud.google.com/iam-admin/iam?project=toptal-delivery-apps
```
Find your own email in the list and read the roles shown next to it. (If this page itself denies
you with a `resourcemanager.projects.getIamPolicy` error, you don't have permission to view IAM
on this project at all — request `roles/iam.roleViewer` from IT, or just ask them to confirm your
current roles directly.)

---

## 4. Create the Secret Manager secret

**Deviation log, confirmed real on this project — do not use `echo ... | gcloud secrets create ...`
for this.** This was tried first and failed twice, for two different real reasons:

1. The placeholder text in an earlier draft of this instruction (`<your real Anthropic API key>`)
   was literally piped in as the secret's value instead of being replaced with a real key first —
   Secret Manager has no way to know a value isn't real, so it stored the placeholder text as-is,
   and the app failed trying to use it as an API credential.
2. Once the real key was used instead, it *still* failed the same way — PowerShell's `echo` (an
   alias for `Write-Output`) always appends a trailing newline to its output, and
   `--data-file=-` reads stdin completely literally, so that trailing newline became part of the
   stored secret value. An HTTP header can't legally contain a newline, so every real API call
   failed with `httpcore2.LocalProtocolError: Illegal header value b'sk-ant-...\r\n'` — surfaced
   confusingly by higher layers as a generic `anthropic.APIConnectionError: Connection error`,
   which looks like a network problem and is not one.

**The correct way**, which writes the value with no trailing newline:

```powershell
$key = "<your real Anthropic API key, pasted directly — not a placeholder>"
[System.IO.File]::WriteAllText("$env:TEMP\anthropic-key.txt", $key)
gcloud secrets create anthropic-api-key --data-file="$env:TEMP\anthropic-key.txt"
Remove-Item "$env:TEMP\anthropic-key.txt"
```

If the secret already exists and you're rotating the key instead of creating it for the first
time, use `gcloud secrets versions add anthropic-api-key --data-file="$env:TEMP\anthropic-key.txt"`
in place of the `create` line, then redeploy (Section 6) so the running revision picks up the new
version — Cloud Run reads a referenced secret at container startup, not continuously, so an
existing running revision won't see a new secret version until it's redeployed.

Confirm it was created:

```powershell
gcloud secrets describe anthropic-api-key
```

Grant `cloudrun-sa` permission to read it:

```powershell
gcloud secrets add-iam-policy-binding anthropic-api-key `
  --member="serviceAccount:cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com" `
  --role="roles/secretmanager.secretAccessor"
```

Confirm the binding:

```powershell
gcloud secrets get-iam-policy anthropic-api-key
```
You should see `cloudrun-sa@...` listed under `roles/secretmanager.secretAccessor`.

### Generation Passphrase Secret (HTL-46)

The shared generation passphrase gate (`HTL-46`) protects billed LLM generation actions (uploading files on Generate and clicking "Generate documents" on Fact Review). Provision the dedicated secret `generation-passphrase` and bind accessor permissions for Cloud Run:

```powershell
gcloud secrets create generation-passphrase --replication-policy="automatic"
echo -n "<passphrase>" | gcloud secrets versions add generation-passphrase --data-file=-
gcloud secrets add-iam-policy-binding generation-passphrase `
  --member="serviceAccount:cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com" `
  --role="roles/secretmanager.secretAccessor"
```

Confirm the binding:

```powershell
gcloud secrets get-iam-policy generation-passphrase
```

### Google Drive Export Secrets (DEL-01)

The optional Google Drive native-format export (`DEL-01`) uses one shared OAuth connection (Desktop client `startup-kit-drive-export-oneoff`, Internal consent screen, `drive.file` scope) stored across three Secret Manager secrets:

- `drive-export-refresh-token` (exposed as `DRIVE_EXPORT_REFRESH_TOKEN`)
- `drive-export-client-id` (exposed as `DRIVE_EXPORT_CLIENT_ID`)
- `drive-export-client-secret` (exposed as `DRIVE_EXPORT_CLIENT_SECRET`)

Grant `cloudrun-sa` `roles/secretmanager.secretAccessor` on all three secrets (already provisioned for `toptal-delivery-apps`):

```powershell
foreach ($secret in @("drive-export-refresh-token", "drive-export-client-id", "drive-export-client-secret")) {
  gcloud secrets add-iam-policy-binding $secret `
    --member="serviceAccount:cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com" `
    --role="roles/secretmanager.secretAccessor"
}
```

### Cloud SQL IAM Database Access (BRG-01)

The governance-platform bridge export (`BRG-01`) persists run state to Cloud SQL PostgreSQL 16,
on the existing shared instance `pg16-private` (database `startup_kit`), which is private-IP-only.
Rather than a password-based secret, `cloudrun-sa` authenticates via Cloud SQL IAM database
authentication — no Secret Manager secret is needed for this credential:

```powershell
gcloud sql users create cloudrun-sa@toptal-delivery-apps.iam `
  --instance=pg16-private `
  --type=cloud_iam_service_account
```

This requires the deploying account to hold `roles/cloudsql.admin` (or equivalent) on the
project. Confirm the user was created:

```powershell
gcloud sql users list --instance=pg16-private
```

The instance has `requireSsl: false` (`sslMode: ALLOW_UNENCRYPTED_AND_ENCRYPTED`) — the Cloud SQL
Python Connector always encrypts connections with TLS 1.3 regardless of that instance-level setting.
The app connects via `src/storage/cloud_sql_client.py` using `pg8000`, `refresh_strategy="LAZY"`,
`enable_iam_auth=True`, and `ip_type=IPTypes.PRIVATE`.

#### One-time database grants (run after the initial Alembic migration)

A newly created IAM database user only has `PUBLIC` access until explicit PostgreSQL grants are
applied. After running the initial Alembic migration (`alembic/versions/0001_initial_brg01_schema.py`),
run these statements once as a privileged PostgreSQL user in database `startup_kit`:

```sql
GRANT USAGE ON SCHEMA public TO "cloudrun-sa@toptal-delivery-apps.iam";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "cloudrun-sa@toptal-delivery-apps.iam";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "cloudrun-sa@toptal-delivery-apps.iam";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "cloudrun-sa@toptal-delivery-apps.iam";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "cloudrun-sa@toptal-delivery-apps.iam";
```

#### Running the migration and grants via a one-off Cloud Run Job

Because `pg16-private` is private-IP-only, run both `alembic upgrade head` and the idempotent
`GRANT` statements above from inside `cloudrun-vpc` using the manual entrypoint
`scripts/run_brg01_migration.py` (never invoked automatically by the app, deploy scripts, or
container startup):

**Note (confirmed 2026-12-30):** `gcloud run jobs create --source` and `--set-env-vars-file` are
**not** available on every gcloud SDK version (both were unrecognized here, and `gcloud components
update` itself failed with an `Access is denied` error on the DLLs under the SDK's install path —
a local elevation/file-lock issue, not a project or IAM problem). Rather than chase that, build the
image manually with Cloud Build and point the job at it with `--image` — this works regardless of
gcloud version and reuses the exact Artifact Registry repo `deploy-and-verify.ps1`'s own
`gcloud run deploy --source .` already pushes into (confirmed via
`gcloud run services describe startup-kit-app --region us-east1 --format="value(spec.template.spec.containers[0].image)"`).
If `gcloud builds submit` reports that it can't stream logs live (a log-viewer permission/VPC-SC
limitation, separate from the build itself, which keeps running server-side regardless), poll its
real status instead of waiting on the stream:

```powershell
gcloud builds describe <BUILD_ID> --format="value(status)"
# once SUCCESS (or FAILURE, then: gcloud builds log <BUILD_ID>):
```

```powershell
gcloud builds submit --tag us-east1-docker.pkg.dev/toptal-delivery-apps/cloud-run-source-deploy/brg01-migration:latest .
gcloud run jobs create brg01-migration `
  --image us-east1-docker.pkg.dev/toptal-delivery-apps/cloud-run-source-deploy/brg01-migration:latest `
  --region us-east1 `
  --service-account cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com `
  --network=cloudrun-vpc --subnet=cloudrun-subnet --vpc-egress=private-ranges-only `
  --env-vars-file env-vars.yaml `
  --command python --args scripts/run_brg01_migration.py `
  --max-retries 0
gcloud run jobs execute brg01-migration --region us-east1 --wait
gcloud run jobs delete brg01-migration --region us-east1 --quiet
```

(On a gcloud install where `--source` and `--set-env-vars-file` do work, the simpler single-step
form Junie originally documented — `gcloud run jobs create brg01-migration --source . ... --set-env-vars-file env-vars.yaml ...` —
is equivalent and skips the manual build step.)

`env-vars.yaml` provides `GOOGLE_CLOUD_PROJECT: "toptal-delivery-apps"`; explicit `CLOUD_SQL_*`
overrides are optional and fall back to the matching defaults in `src/config.py`
(`toptal-delivery-apps:us-east1:pg16-private`, database `startup_kit`, IAM user
`cloudrun-sa@toptal-delivery-apps.iam`). Re-running the job is safe because both `alembic upgrade
head` and PostgreSQL `GRANT` statements are idempotent.

**Never** put the real key value directly in a deploy command, a committed file, or a plain
`--set-env-vars` value — only ever via `--set-secrets`, which keeps the real value out of Cloud
Run's own revision metadata and logs.

---

## 5. Build the container image

### Preferred path: let `gcloud run deploy --source` build it automatically

```powershell
gcloud run deploy startup-kit-app `
  --source . `
  --region us-east1 `
  --service-account cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com `
  --env-vars-file env-vars.yaml `
  --set-secrets ANTHROPIC_API_KEY=anthropic-api-key:latest `
  --set-secrets ADMIN_PASSPHRASE=admin-passphrase:latest `
  --set-secrets GENERATION_PASSPHRASE=generation-passphrase:latest `
  --set-secrets DRIVE_EXPORT_REFRESH_TOKEN=drive-export-refresh-token:latest `
  --set-secrets DRIVE_EXPORT_CLIENT_ID=drive-export-client-id:latest `
  --set-secrets DRIVE_EXPORT_CLIENT_SECRET=drive-export-client-secret:latest `
  --network=cloudrun-vpc `
  --subnet=cloudrun-subnet `
  --vpc-egress=private-ranges-only `
  --timeout=1800 `
  --min-instances=2 `
  --session-affinity `
  --no-allow-unauthenticated
```

This single command builds the image via Cloud Build **and** deploys it — skip the manual build
steps below entirely if this works. It requires `roles/artifactregistry.writer` (Section 3).

### If you hit the Cloud Build staging-bucket soft-delete error

```
ERROR: (gcloud.builds.submit) HTTPError 412: '604800' violates constraint 'constraints/storage.softDeletePolicySeconds'
```

This org has a policy rejecting the default 7-day soft-delete duration on new buckets. Cloud
Build auto-creates a staging bucket named `<PROJECT_ID>_cloudbuild` the first time it's used in a
project, and that auto-creation uses the rejected default. Fix by pre-creating it yourself with
soft delete disabled, **before** running the build:

```powershell
gcloud storage buckets create gs://toptal-delivery-apps_cloudbuild `
  --location=us-east1 `
  --soft-delete-duration=0
```

Confirm it exists with the right settings:

```powershell
gcloud storage buckets describe gs://toptal-delivery-apps_cloudbuild
```
Check `retentionDurationSeconds: '0'` in the output. Then retry the build/deploy command above.

**Deviation log, confirmed real on this project — a SECOND, separate bucket hits the same
issue.** `gcloud run deploy --source` (as opposed to plain `gcloud builds submit`) stages its
source upload through a *different* auto-created bucket, named `run-sources-<PROJECT_ID>-<REGION>`
— fixing the `<PROJECT_ID>_cloudbuild` bucket above does **not** cover this one; it hit the exact
same `softDeletePolicySeconds` error independently. Pre-create it the same way, with the real
project ID and region substituted in:

```powershell
gcloud storage buckets create gs://run-sources-toptal-delivery-apps-us-east1 `
  --location=us-east1 `
  --soft-delete-duration=0
```

Confirm it exists with `retentionDurationSeconds: '0'` the same way as above, then retry.

### Manual two-step build (only if `--source` genuinely can't be used)

**Deviation log, confirmed real on this project:** a manual two-step build (build separately, then
deploy from the built image) was tried here as an attempted workaround for a missing
`artifactregistry.writer` grant, on the theory that pushing to the legacy `gcr.io` Container
Registry name might avoid needing Artifact Registry access. **This did not work** — `gcr.io`
pushes are backed by Artifact Registry storage under the hood as of this writing, so the build
step succeeded, but the subsequent deploy step failed pulling the image back out with the same
underlying permission error (`artifactregistry.repositories.downloadArtifacts`). **Conclusion:
`roles/artifactregistry.writer` is required regardless of which path is used — don't spend time on
this workaround again.** The two-step commands are recorded here only for reference:

```powershell
gcloud builds submit --tag gcr.io/toptal-delivery-apps/startup-kit-app
# Check real build status directly if log streaming is denied (see note below):
gcloud builds describe <BUILD_ID> --format="value(status)"

gcloud run deploy startup-kit-app `
  --image gcr.io/toptal-delivery-apps/startup-kit-app `
  --region us-east1 `
  --service-account cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com `
  --env-vars-file env-vars.yaml `
  --set-secrets ANTHROPIC_API_KEY=anthropic-api-key:latest `
  --set-secrets ADMIN_PASSPHRASE=admin-passphrase:latest `
  --set-secrets GENERATION_PASSPHRASE=generation-passphrase:latest `
  --timeout=1800 `
  --min-instances=2 `
  --session-affinity `
  --no-allow-unauthenticated
```

**Note on log streaming:** `gcloud builds submit` may return
`This tool can only stream logs if you are Viewer/Owner of the project` even when the build itself
succeeds. This is a separate, narrower permission (live log streaming) from what's needed for the
build to actually complete. Don't treat this message alone as a failure — check the real status
directly via `gcloud builds describe <BUILD_ID> --format="value(status)"` or the Console link
printed alongside the error.

---

## 6. Real deployment command (once `artifactregistry.writer` is granted)

**Deviation log, confirmed real on this project — use a YAML file for environment variables, not
the inline `--set-env-vars a=1,b=2,c=3` form.** The inline comma-separated form was tried first
and failed: in this PowerShell invocation, all four variables were collapsed into a single string
and assigned entirely to `REVIEW_STORAGE_BACKEND`, which the app correctly rejected
(`Unknown REVIEW_STORAGE_BACKEND: 'gcp gcs_bucket_name=... ...'`). Rather than fight PowerShell's
quoting/comma handling, create a YAML file and pass it instead — `gcloud` parses this directly
with no shell-escaping ambiguity:

```powershell
cd C:\Users\james\PycharmProjects\PythonProject\Startup_Kit
@"
REVIEW_STORAGE_BACKEND: "gcp"
GCS_BUCKET_NAME: "toptal-startup-kit-outputs"
GOOGLE_CLOUD_PROJECT: "toptal-delivery-apps"
LLM_PROVIDER: "anthropic"
MAX_TOKENS: "65536"
"@ | Set-Content -Path env-vars.yaml -Encoding utf8
```

(`MAX_TOKENS` is explained below, under "If extraction fails with a truncated-response error.")
This file is local-only scaffolding for the deploy command, not part of the app's own source —
add it to `.gitignore` rather than committing it, and regenerate it (or edit it directly) whenever
a value needs to change, before the next deploy.

```powershell
gcloud run deploy startup-kit-app `
  --source . `
  --region us-east1 `
  --service-account cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com `
  --env-vars-file env-vars.yaml `
  --set-secrets ANTHROPIC_API_KEY=anthropic-api-key:latest `
  --set-secrets ADMIN_PASSPHRASE=admin-passphrase:latest `
  --set-secrets GENERATION_PASSPHRASE=generation-passphrase:latest `
  --set-secrets DRIVE_EXPORT_REFRESH_TOKEN=drive-export-refresh-token:latest `
  --set-secrets DRIVE_EXPORT_CLIENT_ID=drive-export-client-id:latest `
  --set-secrets DRIVE_EXPORT_CLIENT_SECRET=drive-export-client-secret:latest `
  --network=cloudrun-vpc `
  --subnet=cloudrun-subnet `
  --vpc-egress=private-ranges-only `
  --timeout=1800 `
  --min-instances=2 `
  --session-affinity `
  --no-allow-unauthenticated
```

### If extraction fails with a truncated-response error

```
extraction failed: Anthropic response was truncated due to reaching max_tokens (16384). Payload is incomplete and cannot be parsed safely.
```

This means the model's real response for a given SOW was larger than the configured `MAX_TOKENS`
ceiling, and the app correctly refused to parse an incomplete payload rather than silently
producing wrong data. The configured model (`claude-sonnet-5-5`, as of this writing) supports up
to 128K output tokens on the standard synchronous API — well above the default `MAX_TOKENS=16384`
some SOWs can exceed, especially larger or more structurally complex ones, or ones that produce
many distinct deliverables (see `MAP-16` in the spec). Raise `MAX_TOKENS` in `env-vars.yaml` (e.g.
to `32768` or `65536` — a conservative step up rather than jumping straight to the full 128K, since
a higher ceiling can mean higher cost/latency if the model actually uses that much space) and
redeploy.

### Why each flag is set the way it is

- **`--source .`** — builds the container from the repo's own `Dockerfile` via Cloud Build
  automatically, as part of this one command.
- **`--region us-east1`** — matches Firestore and Cloud Storage's region.
- **`--service-account cloudrun-sa@...`** — the identity the running container authenticates as.
  With no `FIRESTORE_EMULATOR_HOST`/`STORAGE_EMULATOR_HOST` set, the real client libraries fall
  through to Application Default Credentials — i.e. this service account's real identity.
- **`REVIEW_STORAGE_BACKEND=gcp`** — selects `FirestoreReviewStorage` over the local-file backend.
- **`GCS_BUCKET_NAME` / `GOOGLE_CLOUD_PROJECT`** — read by `src/storage/firestore_client.py` and
  `src/storage/gcs_client.py` as their defaults; set explicitly for clarity.
- **`--set-secrets ANTHROPIC_API_KEY=anthropic-api-key:latest`** — injects the real key at
  container start from Secret Manager; `:latest` means "always use the most recent version"
  without needing to redeploy when the key rotates.
- **`--set-secrets ADMIN_PASSPHRASE=admin-passphrase:latest`** — **deviation log, confirmed
  real:** this was missing from every deploy command after the interim app-wide passphrase gate
  was reverted (see Section 0 history) — but the revert only removed the *outer* gate; the app's
  administrative controls across three distinct surfaces (the Generate/Re-ingest "Advanced (admin)"
  section and Startup Kit checkbox, Fact Review diagnostic trace JSON downloads, and the Manage Runs
  admin dashboard) read `config.admin_passphrase` at runtime.
  With no secret wired in, the deployed container silently fell back to `config.py`'s hardcoded
  default, `"dev-only-change-me"` — meaning real admin sections were accessible in production
  with a well-known, publicly-visible-in-source-code value, not actually protected at all. Confirm
  the real secret's value and access are in place (see Section 4) before relying on this.
- **`--set-secrets GENERATION_PASSPHRASE=generation-passphrase:latest`** — **HTL-46:** protects
  all billed LLM generation actions (SOW uploads and document generation on approved runs) behind a
  dedicated generation passphrase gate, separate from `ADMIN_PASSPHRASE`. With this secret wired in,
  the deployed container reads the production passphrase from Secret Manager, refusing all generation
  actions to users who do not possess it while leaving fact review and inspection ungated.
- **`--set-secrets DRIVE_EXPORT_REFRESH_TOKEN=...` / `DRIVE_EXPORT_CLIENT_ID=...` / `DRIVE_EXPORT_CLIENT_SECRET=...`** — **DEL-01:** injects the shared OAuth credentials for internal Toptal Workspace Google Drive native-format export (see Section 4).
- **`--network=cloudrun-vpc` / `--subnet=cloudrun-subnet` / `--vpc-egress=private-ranges-only`** —
  **BRG-01:** gives the service Direct VPC egress into the VPC that `pg16-private` (the Cloud SQL
  instance backing the governance-platform bridge export) is peered into — confirmed via
  `gcloud sql instances describe`'s `privateNetwork` field matching this exact VPC, not just a
  similarly-named one. Without this, the service has no path to the instance's private IP at all.
  `private-ranges-only` routes only RFC1918 traffic through the VPC, leaving internet-bound traffic
  (e.g. the Anthropic API call) on the normal public path, unaffected.
- **`--min-instances=2`** — **deviation log, confirmed real:** without this, Cloud Run's default
  (`minScale` unset, i.e. `0`) lets the service scale down to zero containers whenever idle. The
  next request after any idle period then triggers a full cold start — pulling the image, starting
  Python, importing this app's genuinely large dependency tree (`pandas`, `python-docx`,
  `python-pptx`, `openpyxl`, the Anthropic/LangChain SDKs, `google-cloud-firestore`,
  `google-cloud-storage`, `pymupdf`, and more), then initializing Streamlit itself — confirmed as
  the real cause of a slow startup noticed in practice, by checking the service's actual
  `minScale` annotation (it was empty/unset).
  Keeping instances warm at all times prevents scale-to-zero delays, at a real, honest tradeoff: the
  service is never fully "off," so there's a small ongoing cost for warm instances even when nobody's
  using the app. Moving from `1` to `2` warm instances provides redundancy against single-instance
  recycling events (like the one confirmed via real Cloud Run logs this morning, where a lone instance
  was recycled by the infrastructure and forced an unexpected cold start on the next user request),
  rather than promising blanket cold-start elimination.
  **Confirmed real behavior worth knowing:** changing `--min-instances` (or any config flag)
  creates a *new* revision, and that new revision's first warm instances still take a moment to
  actually finish starting up right after the rollout — a request landing in that brief window can
  still see one cold-start-like delay even with `--min-instances=2` already set. This is expected
  and temporary, confirmed by testing twice in a row shortly after applying the change: the first
  attempt was still slow, the second (moments later) was not.
- **`--session-affinity`** — **deviation log, confirmed real (HTL-108):** ensures that all HTTP
  requests originating from a given client session route to the same Cloud Run container instance.
  In multi-instance scaling (`--min-instances=2` or higher), Streamlit's in-memory media file download
  mechanism (`st.download_button`, which registers generated files in container memory and serves
  downloads via `/_stcore/media/<hash>.bin` / `/media/<hash>.bin`) requires session affinity.
  Without it, standalone HTTP GET requests for media downloads are load-balanced across instances
  and return HTTP 404 ("File wasn't available on site") whenever routed to an instance that did not
  generate the in-memory media file.
- **`--no-allow-unauthenticated`** — deliberate choice given this app handles real client SOW
  content: nobody can reach the deployed URL without being explicitly granted access (Section 7).

### Explicitly NOT set

`FIRESTORE_EMULATOR_HOST`, `STORAGE_EMULATOR_HOST` — their absence is what makes real cloud auth
work; these exist only for local development against the emulators.

---

## 7. Grant access

**Update — superseded by IAP, which is now the real, working access method.** As of the real IAP
rollout (see `docs/IAP_Setup_Plan.md` Section 0), the app is reachable at
**`https://startup-kit.toptal.tech/`** with a genuine Google sign-in redirect — no `gcloud`, no
proxy, no CLI needed. This is now the normal way to use the app; the `run.invoker` /
`gcloud run services proxy` method below still works as a fallback (e.g., accessing the service
directly during troubleshooting) but is no longer the primary access path for real users.

Confirm the service exists and check who currently has `run.invoker` (the fallback path):

```powershell
gcloud run services describe startup-kit-app --region us-east1 --format="value(status.url)"
gcloud run services get-iam-policy startup-kit-app --region us-east1
```

Grant each person who needs the fallback access:

```powershell
gcloud run services add-iam-policy-binding startup-kit-app `
  --region us-east1 `
  --member="user:james.mora@toptal.com" `
  --role="roles/run.invoker"
```

Repeat with a different `--member` value (e.g. `user:colleague@toptal.com`) for each additional
person.

**For real, day-to-day use, grant access via IAP instead** — see `docs/IAP_Setup_Plan.md`
Section 0 for the real, current status of how new colleagues are granted access through
`startup-kit.toptal.tech` (confirming with IT whether this is self-service or needs to go through
them is still an open item as of this writing).

---

## 8. Post-deployment verification (do this for real, every time — don't assume success)

1. Get the real service URL:
   ```powershell
   gcloud run services describe startup-kit-app --region us-east1 --format="value(status.url)"
   ```
2. Open it in a browser as a granted, authenticated user; confirm the app actually loads (not a
   403 or a blank page).
3. Run a real Generate against a real SOW, through Fact Review, approve, and Generate documents.
4. Confirm the run's data genuinely lands in the real Firestore database:
   `https://console.cloud.google.com/firestore/databases/-default-/data/panel?project=toptal-delivery-apps`
5. Confirm the generated files genuinely land in the real bucket:
   `https://console.cloud.google.com/storage/browser/toptal-startup-kit-outputs`
6. Confirm download buttons work against the real deployed Cloud Storage data (this exact path
   was the subject of `HTL-38`'s fix — re-confirm it specifically against the real cloud
   deployment, not just the local emulators).

### Operational Helper Scripts

The repository includes three automated PowerShell helper scripts to manage deployments, credentials, and access:

1. **`deploy-and-verify.ps1`**: Packages the complete build, redeploy, and post-deployment verification sequence into a single command: pushes pending commits, confirms `env-vars.yaml` exists, builds the container image via Cloud Build, deploys to Cloud Run with Secret Manager secret bindings, reports active `run.invoker` grants, and launches the authenticated proxy with on-screen verification prompts.
   ```powershell
   .\deploy-and-verify.ps1
   ```
   It stops immediately if any build or deployment step fails, preventing execution against broken releases.

2. **`rotate-anthropic-api-key.ps1`**: Automates secret rotation in Google Secret Manager without manual console edits. It reads the new API key, adds a new secret version to `anthropic-api-key`, and triggers a rolling Cloud Run service update so running containers adopt the new credential.
   ```powershell
   .\rotate-anthropic-api-key.ps1 -ApiKey "sk-ant-api..."
   ```

3. **`open-deployed-app.ps1`**: For reconnecting to the deployed app under IAM authentication without redeploying:
   ```powershell
   .\open-deployed-app.ps1
   ```
   *Note*: When accessing via IAP (`startup-kit.toptal.tech`), users navigate directly to the URL in their browser without running proxy scripts.

---

## 9. Status as of this writing

- [x] `gcloud` installed, authenticated as `james.mora@toptal.com`, project set correctly
- [x] `secretmanager.googleapis.com` and `cloudbuild.googleapis.com` enabled
- [x] `roles/artifactregistry.writer` granted — this did resolve both deploy-path permission
      errors described in Section 5's deviation log
- [x] Cloud Build staging bucket soft-delete issue hit and fixed (`<PROJECT_ID>_cloudbuild`)
- [x] A **second**, different staging bucket required the same fix: `gcloud run deploy --source`
      uses its own bucket, named `run-sources-<PROJECT_ID>-<REGION>`, separate from the
      `<PROJECT_ID>_cloudbuild` one `gcloud builds submit` uses — pre-create it the same way
      (`gcloud storage buckets create gs://run-sources-toptal-delivery-apps-us-east1 --location=us-east1 --soft-delete-duration=0`)
      before the first `--source` deploy
- [x] The first real `gcloud run deploy` succeeded — service `startup-kit-app` is live in
      `us-east1`
- [x] Confirmed reachable via `gcloud run services proxy` (which required installing the
      `cloud-run-proxy` component on first use — accept the prompt)
- [x] `roles/run.invoker` granted to `james.mora@toptal.com`
- [x] **Real deviation, now fixed in Section 4 above:** the secret was created twice incorrectly
      before working — once with a literal placeholder string piped in by mistake, and once with
      the real key but a trailing newline appended by PowerShell's `echo`, which produced an
      illegal HTTP header value. Both surfaced as a misleading `anthropic.APIConnectionError:
      Connection error` that looked like a network problem and wasn't one. Section 4 now uses
      `[System.IO.File]::WriteAllText` instead of `echo | ...`, which avoids the trailing newline.
      **A redeploy is required after adding a new secret version** — Cloud Run reads a referenced
      secret at container startup only, not continuously, so an already-running revision keeps
      using whatever value it started with.
- [x] **Real deviation, now fixed in Section 6 above:** the inline `--set-env-vars a=1,b=2,c=3`
      form failed in PowerShell, collapsing all four variables into one and being assigned
      entirely to `REVIEW_STORAGE_BACKEND`. Switched to `--env-vars-file env-vars.yaml`, which
      sidesteps shell quoting/comma-splitting ambiguity entirely.
- [x] **Real deviation, now fixed:** once connectivity and the secret were both correct,
      extraction still failed with `Anthropic response was truncated due to reaching max_tokens
      (16384)` — the configured ceiling was too low for a real SOW's full response (the model
      supports up to 128K). Raised `MAX_TOKENS` via `env-vars.yaml` (see Section 6).
- [x] **Real deviation, now fixed (Section 3 above):** `storage.objectAdmin` alone was not
      enough for Generate documents to succeed — it covers objects inside the bucket but not
      `storage.buckets.get` (reading the bucket's own metadata), which the client library checks
      first. Real failure: `403 ... does not have storage.buckets.get access`. Fixed by also
      granting `roles/storage.legacyBucketReader` on the same bucket. Took effect immediately,
      no redeploy needed.
- [x] **Confirmed: a real Generate succeeded end-to-end** against the deployed service — a real
      run (`Pilot-Ready_Product_Implementation_20261021_024339`) was created, reviewed in Fact
      Review, approved, and successfully generated documents, with the corrected secret, the
      raised `MAX_TOKENS`, and both `cloudrun-sa` Storage roles in place.
- [ ] Independently re-confirm the generated run's data in the real Firestore Console and the
      real bucket browser directly (Section 8, steps 4-5) — the in-app success was observed, but
      hasn't yet been independently cross-checked against the Firestore/Storage Console UIs the
      way local-emulator runs were earlier this project
- [ ] Confirm download buttons work against the real deployed Cloud Storage data specifically
      (Section 8, step 6; `HTL-38`'s original fix was confirmed working against the local
      emulators, not yet re-confirmed against this real deployment)
- [x] **Interim access control attempted, then reverted — do not retry this approach.** An
      app-level `ADMIN_PASSPHRASE` gate (replacing the per-person `run.invoker` IAM model with
      `--allow-unauthenticated` plus a shared in-app passphrase) was built, tested, and committed,
      then deployed. The deploy succeeded, but Cloud Run's own `Setting IAM Policy` step failed
      with a warning when granting `allUsers` the `run.invoker` role needed for
      `--allow-unauthenticated` to actually work. Investigation confirmed the real cause: this
      org's effective `constraints/iam.allowedPolicyMemberDomains` policy permits only specific
      Workspace customer IDs, and `allUsers` can never satisfy a domain restriction by definition
      — meaning **unauthenticated public access to this service is permanently disallowed by org
      policy**, not a temporary permission gap. The passphrase-gate commit was reverted
      (`git revert`) and the service redeployed with `--no-allow-unauthenticated`, the original,
      correct posture. **Conclusion: real Google-account-based access (per-person `run.invoker`
      grants, Section 7) is the only access model this org's policy permits short of a proper
      Identity-Aware Proxy setup — don't attempt a shared-passphrase/public-access workaround
      again.** IAP remains the right path for a smoother, no-CLI browser experience for
      colleagues, and is still a real, separate piece of future work, not yet started.
- [x] **`BRG-01` infra confirmed live (2026-12-30):** Cloud SQL instance `pg16-private`
      (PostgreSQL 16, private-IP-only, database `startup_kit`) confirmed on the exact same VPC
      (`cloudrun-vpc`) now attached to `startup-kit-app` via Direct VPC egress (not just a
      similarly-configured one — verified via the instance's own `privateNetwork` field).
      `cloudrun-sa` added as a Cloud SQL IAM database user (`cloud_iam_service_account` type, no
      password). `--network=cloudrun-vpc --subnet=cloudrun-subnet --vpc-egress=private-ranges-only`
      applied via `gcloud run services update` and confirmed via `gcloud run services describe`
      annotations. **Application code to actually read/write this connection has not been written
      yet** — this item covers infra/identity only; see `BRG-01` in the Consolidated Spec for
      current implementation status.
- [ ] **Known gap:** the one-off `gcloud run services update` that applied the VPC egress flags
      above was run manually, separately from `deploy-and-verify.ps1`'s own `gcloud run deploy`
      command (Section 6, now updated above to include the same flags). Confirm the *next* full
      deploy via the script actually preserves this VPC configuration rather than resetting it,
      since Section 6's command is now the only place these flags are codified going forward.

---

## 10. Schema Migration Playbook (Cloud SQL, private-IP instance)

This numbered runbook generalizes the live-verified process used for `BRG-01`'s initial Cloud SQL
migration (`alembic/versions/0001_initial_brg01_schema.py`, `scripts/run_brg01_migration.py`, and
`scripts/check_brg01_row_counts.py`). Reuse it for future schema changes so you do not have to
rediscover the same environment or Alembic gotchas.

### 1. Why a one-off Cloud Run Job, not a local run

`pg16-private` is private-IP-only; a laptop has no network path into `cloudrun-vpc`. Do not try to
run Alembic locally against the production instance. Instead, run migrations through a dedicated,
one-off **Cloud Run Job** that uses the same container image, service account
(`cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com`), and Direct VPC egress
(`--network=cloudrun-vpc --subnet=cloudrun-subnet --vpc-egress=private-ranges-only`) as the main
`startup-kit-app` service.

Keep migration scripts strictly manual — never invoke them automatically from the Streamlit app,
deploy scripts, or container startup.

### 2. Build and run commands (plus the real gotchas)

1. **Build the image with Cloud Build — not `gcloud run jobs create --source`.**
   On this `gcloud` install, `gcloud run jobs create --source` is unsupported. Build explicitly
   into the existing Artifact Registry repo instead:

   ```powershell
   gcloud builds submit --tag us-east1-docker.pkg.dev/toptal-delivery-apps/cloud-run-source-deploy/<job-name>:latest .
   ```

   **Gotcha — log streaming fails due to VPC-SC policy:** This environment cannot stream build
   logs live and will report a VPC-SC / log-streaming policy error even while the build continues
   server-side. Do not abort or assume failure. Poll the build status directly until it reaches
   `SUCCESS` (or `FAILURE`):

   ```powershell
   gcloud builds describe <BUILD_ID> --format="value(status)"
   ```

2. **Create the one-off Cloud Run Job:**

   ```powershell
   gcloud run jobs create <job-name> `
     --image us-east1-docker.pkg.dev/toptal-delivery-apps/cloud-run-source-deploy/<job-name>:latest `
     --region us-east1 `
     --service-account cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com `
     --network=cloudrun-vpc `
     --subnet=cloudrun-subnet `
     --vpc-egress=private-ranges-only `
     --env-vars-file env-vars.yaml `
     --command python `
     --args scripts/<migration_script>.py `
     --max-retries 0
   ```

   **Gotcha — job already exists:** If `<job-name>` already exists from an earlier attempt,
   `gcloud run jobs create` fails with an `"already exists"` error. Re-run with
   `gcloud run jobs update` using the exact same flags instead of `create`:

   ```powershell
   gcloud run jobs update <job-name> `
     --image us-east1-docker.pkg.dev/toptal-delivery-apps/cloud-run-source-deploy/<job-name>:latest `
     --region us-east1 `
     --service-account cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com `
     --network=cloudrun-vpc `
     --subnet=cloudrun-subnet `
     --vpc-egress=private-ranges-only `
     --env-vars-file env-vars.yaml `
     --command python `
     --args scripts/<migration_script>.py `
     --max-retries 0
   ```

3. **Execute the job and wait for completion:**

   ```powershell
   gcloud run jobs execute <job-name> --region us-east1 --wait
   ```

4. **Pull execution logs to a file (not inline):**
   Per our logging discipline, redirect `gcloud logging read` output to a local file instead of
   pasting raw JSON/log dumps inline:

   ```powershell
   gcloud logging read `
     'resource.type="cloud_run_job" AND resource.labels.job_name="<job-name>"' `
     --project=toptal-delivery-apps `
     --limit=200 `
     --format=json | Set-Content -Path "<job-name>-logs.json" -Encoding utf8
   ```

   Inspect the saved file to confirm every expected step line actually emitted.

5. **Clean up when done (optional):**

   ```powershell
   gcloud run jobs delete <job-name> --region us-east1 --quiet
   ```

### 3. The Alembic logging gotcha (and the three-layer fix)

This cost real debugging time on `BRG-01`:

- Alembic's `command.upgrade()` internally calls `logging.config.fileConfig(alembic.ini)` with
  `disable_existing_loggers=True` by default.
- If your migration-runner script configures its own logger before calling `command.upgrade()`,
  Alembic silently disables that logger and resets the root logger level to `WARNING`.
- Every subsequent `logger.info(...)` call still runs without raising an error or warning — it
  simply emits **nothing** to Cloud Logging.

Apply all three defenses together:

1. **Keep existing loggers enabled in `alembic/env.py`:** pass `disable_existing_loggers=False`
   to `fileConfig(...)` (already set in `alembic/env.py:17`).
2. **Defensively restore logger state in your runner's `finally:` block:** immediately after
   `command.upgrade()`, re-enable the script logger (`logger.disabled = False`), set it back to
   `logging.INFO`, and lower the root logger back to `logging.INFO` if it was reset (see
   `scripts/run_brg01_migration.py:70-79`).
3. **Force-flush logs before exit:** flush all active handlers and `sys.stderr.flush()` inside
   `finally:`, then call `logging.shutdown()` and `sys.stderr.flush()` in the `__main__` block
   (see `scripts/run_brg01_migration.py:147-159,193,198-199`).

### 4. Never trust a clean exit code alone

A clean `exit(0)` only proves the process did not crash — it does **not** prove that a step with
side effects invisible in a schema diff (for example, `GRANT` or `ALTER DEFAULT PRIVILEGES`
statements) actually executed and took effect.

- Log an explicit **start** line and an explicit **complete** line for each discrete step (for
  example: `"Step 2/2: Running 5 GRANT statements..."` and
  `"Step 2/2 complete: 5/5 GRANT statements executed..."`).
- Whenever a step's effect is externally checkable, query PostgreSQL directly to verify it and log
  each boolean result. For IAM `GRANT`s, run `has_table_privilege(<iam_user>, <table>, 'SELECT')`
  and `'INSERT'` per table and fail non-zero if any table returns `False` (see
  `verify_iam_table_privileges()` in `scripts/run_brg01_migration.py:107-144`).

### 5. Verifying real data lands after the feature goes live

After deploying the application code that writes to the new tables, confirm real production writes
independently of the app itself:

1. **Write a small, strictly read-only verification script** modeled on
   `scripts/check_brg01_row_counts.py`.
2. **Reuse the app's existing DB connector/engine** (`get_cloud_sql_engine(pool_size=1, max_overflow=0)`
   and `close_cloud_sql_connector()` from `src/storage/cloud_sql_client.py`) — do not open a
   second connection path.
3. **Run two kinds of checks:**
   - `SELECT COUNT(*)` against each relevant table.
   - A "most recent N rows" query (for `BRG-01`:
     `SELECT run_id, created_at FROM project_baselines ORDER BY created_at DESC LIMIT 5`) so you
     confirm the counts are tied to a real, identifiable run rather than stale or unexpected data.
4. **Enforce read-only access in code and tests:** use `engine.connect()`, never
   `engine.begin()`, and assert that explicitly in unit tests (e.g.,
   `engine.begin.assert_not_called()` in `tests/test_check_brg01_row_counts.py:63`).
5. **Follow the same logging and flush discipline** as the migration runner, then build and run it
   as its own one-off Cloud Run Job using Step 2 above (pulling logs to a file to inspect the
   actual counts and recent `run_id` lines).
