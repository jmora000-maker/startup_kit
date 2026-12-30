# Drive Export OAuth Setup (DEL-01)

**Status:** GCP/credentials setup complete (2026-12-30). Blocked on IT enabling `drive.googleapis.com` on `toptal-delivery-apps` (Slack request sent 2026-12-29 to `@guilherme.barile`/`@infrastructure-team`).

## Purpose

`DEL-01` lets generated SOW artifacts be saved directly to Google Drive in native Google format (Doc/Sheet/Slides), in addition to the existing local-download path. Per the explicit scope decision, this is **internal-only**: destination folders are always within the Toptal Google Workspace, on `@toptal.com`-style accounts, never a client's own external Google account.

Per the auth-model decision, this uses **one shared connection, not per-user**: a single person (the user) authorizes once via a local one-time OAuth consent flow; the app reuses that one stored refresh token for every future Drive save, regardless of who clicks Generate. This was chosen because the app currently has zero per-user identity (it never reads IAP's injected `X-Goog-Authenticated-User-*` headers), so building per-user Drive auth would have required building per-user identity first.

Practical implication: the deployed Streamlit app itself never needs to handle an OAuth redirect or read `st.query_params` — the one-time consent happens via Google's "installed app"/loopback OAuth flow, run locally once, producing a refresh token stored permanently in Secret Manager.

Only one new GCP API is needed: `drive.googleapis.com`. Drive's own upload-with-conversion (`files.create` with a target Google-native mimeType) handles the format conversion; `docs.googleapis.com`/`sheets.googleapis.com`/`slides.googleapis.com` are not needed unless the app later needs to edit content after creation (out of scope for now).

## Step 1 — Check / enable the Drive API

```
gcloud services list --enabled --project=toptal-delivery-apps
```

Confirmed `drive.googleapis.com` was **not** in the enabled list.

```
gcloud services enable drive.googleapis.com --project=toptal-delivery-apps
```

This failed with a real `PERMISSION_DENIED` (missing `serviceusage.services.enable`), authenticated as `james.mora@toptal.com`. Resolution: a Slack message was sent to `@guilherme.barile`/`@infrastructure-team` asking them to enable `drive.googleapis.com` on `toptal-delivery-apps` by name — this is the established pattern for this project (ask IT for the specific missing API/role by name, citing the exact missing permission).

## Step 2 — Configure the OAuth consent screen ("Google Auth Platform")

Initial assumption (later corrected): that an OAuth consent screen already existed, reused from the IAP setup. This was **wrong** — the Google Cloud Console showed "Google Auth Platform not configured yet" when attempting to create a Drive OAuth client. IAP's native Cloud Run integration evidently uses Google's own auto-managed OAuth client behind the scenes and never created a project-visible consent-screen configuration.

Resolution: completed Google's "Auth Platform" setup wizard from scratch in the Cloud Console:
- App name: `Startup Kit Drive Export`
- Audience: **Internal** (restricts to the Toptal Google Workspace, consistent with the internal-only scope decision)

No permission error at any step — confirms `roles/oauthconfig.editor` (already granted to the user from the IAP work) was sufficient. No additional devops request was needed for this part.

## Step 3 — Create the OAuth Client ID

In the Cloud Console, under the new Auth Platform / Credentials page:
- Create OAuth client ID → Application type: **Desktop app**
- Left the "Use this client for an AI-powered agent" checkbox **unchecked** — confirmed via web search that this relates to Google's separate Agent Identity / Vertex AI Agent Engine / ADK product, not relevant to a standard installed-app OAuth flow.

Result (2026-12-29):
- Client ID: `315105360213-hfj6sn4rftava0h4ktd7gash2f2bv1q2.apps.googleusercontent.com`
- Client secret: issued at creation time (shown once in the console; stored directly into Secret Manager — see Step 5)

## Step 4 — Run the one-time local OAuth consent flow

A local script (`authorize_drive.py`, run on the user's machine, never committed with real values) performs the one-time "installed app" consent:

```python
# authorize_drive.py
import os
from google_auth_oauthlib.flow import InstalledAppFlow

client_config = {
    "installed": {
        "client_id": os.environ["DRIVE_OAUTH_CLIENT_ID"],
        "client_secret": os.environ["DRIVE_OAUTH_CLIENT_SECRET"],
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "redirect_uris": ["http://localhost"],
    }
}

flow = InstalledAppFlow.from_client_config(
    client_config,
    scopes=["https://www.googleapis.com/auth/drive.file"],
)
creds = flow.run_local_server(port=0)

print("refresh_token:", creds.refresh_token)
print("client_id:", creds.client_id)
print("client_secret:", creds.client_secret)
```

Run as:
```
DRIVE_OAUTH_CLIENT_ID=<client id> DRIVE_OAUTH_CLIENT_SECRET=<client secret> python authorize_drive.py
```

This opens a browser consent screen for the `drive.file` scope (access only to files this app creates — not the user's whole Drive) and, on approval, prints a real `refresh_token` alongside the `client_id`/`client_secret`.

**Security note:** Desktop/Installed-app OAuth clients are not designed by Google to keep the client secret fully confidential (unlike a server-side web-app client). This is lower-stakes than a typical secret, but the values still must never be committed to the repo — the script reads them from environment variables rather than hardcoding them, and any downloaded client-config JSON from the console should be deleted immediately after use, not kept in the working directory.

## Step 5 — Store credentials in Secret Manager

Following the same pattern already established for `anthropic-api-key`/`admin-passphrase`/`generation-passphrase` (using `[System.IO.File]::WriteAllText` to a temp file rather than `echo`, to avoid a previously-encountered trailing-newline bug in PowerShell that corrupted the Anthropic key):

```powershell
$refreshToken = "<refresh token from Step 4>"
[System.IO.File]::WriteAllText("$env:TEMP\drive-refresh-token.txt", $refreshToken)
gcloud secrets create drive-export-refresh-token --data-file="$env:TEMP\drive-refresh-token.txt"
Remove-Item "$env:TEMP\drive-refresh-token.txt"

$clientId = "<client id from Step 3>"
[System.IO.File]::WriteAllText("$env:TEMP\drive-client-id.txt", $clientId)
gcloud secrets create drive-export-client-id --data-file="$env:TEMP\drive-client-id.txt"
Remove-Item "$env:TEMP\drive-client-id.txt"

$clientSecret = "<client secret from Step 3>"
[System.IO.File]::WriteAllText("$env:TEMP\drive-client-secret.txt", $clientSecret)
gcloud secrets create drive-export-client-secret --data-file="$env:TEMP\drive-client-secret.txt"
Remove-Item "$env:TEMP\drive-client-secret.txt"
```

Then grant the Cloud Run service account read access to each secret:

```powershell
gcloud secrets add-iam-policy-binding drive-export-refresh-token `
  --member="serviceAccount:cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com" `
  --role="roles/secretmanager.secretAccessor"

gcloud secrets add-iam-policy-binding drive-export-client-id `
  --member="serviceAccount:cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com" `
  --role="roles/secretmanager.secretAccessor"

gcloud secrets add-iam-policy-binding drive-export-client-secret `
  --member="serviceAccount:cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com" `
  --role="roles/secretmanager.secretAccessor"
```

All three `gcloud secrets create` calls and all three `add-iam-policy-binding` calls were confirmed via real command output (2026-12-30): each secret shows `Created version [1]`, and each binding shows `Updated IAM policy for secret [...]` with `cloudrun-sa` granted `roles/secretmanager.secretAccessor`.

**Known PowerShell gotcha:** multi-line commands using backtick (`` ` ``) line continuation can appear to "hang" at the `>>` continuation prompt with no output — this is the same class of fragile-paste issue documented in `Cloud_Run_Deployment.md` for `--set-env-vars`. Fix: press Enter once more to force the command to execute, or retype it as a single line.

## Result

Three new secrets exist in Secret Manager (`drive-export-refresh-token`, `drive-export-client-id`, `drive-export-client-secret`), each readable by `cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com`. The deployed app can mint a fresh Drive access token at runtime from these three values (via the standard OAuth refresh-token flow) without ever needing a user-facing OAuth redirect.

## Outstanding

- IT confirmation that `drive.googleapis.com` is enabled on `toptal-delivery-apps`.
- Implementation of the actual "Save to Drive" code path in the app (tracked as `DEL-01` in the Consolidated Spec) — not yet started; blocked on the above.
