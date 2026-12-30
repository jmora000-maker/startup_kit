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