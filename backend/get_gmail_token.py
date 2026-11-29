"""
Run this ONCE locally to get your Gmail (+ Calendar) OAuth2 refresh token.
Usage (either):
  python get_gmail_token.py                         -> asks for the client ID and secret
                                                       (copy GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET from Railway)
  python get_gmail_token.py path/to/client_secret.json
A browser window opens — log in as contact@wondershopexperiences.com and allow
everything. Then replace GMAIL_REFRESH_TOKEN on Railway with the value printed.
"""
import sys
import json

try:
    from google_auth_oauthlib.flow import InstalledAppFlow
except ImportError:
    print("Installing required package...")
    import subprocess
    subprocess.run([sys.executable, "-m", "pip", "install", "google-auth-oauthlib", "--break-system-packages"], check=True)
    from google_auth_oauthlib.flow import InstalledAppFlow

# gmail.send for the emails; calendar.events for the Slack meeting bot's
# Google Calendar invites (2026-11-29, routers/slack_meetings.py).
SCOPES = ["https://www.googleapis.com/auth/gmail.send", "https://www.googleapis.com/auth/calendar.events"]

def main():
    if len(sys.argv) >= 2:
        with open(sys.argv[1]) as f:
            raw = json.load(f)
        client_info = raw.get("installed") or raw.get("web") or {}
        client_id, client_secret = client_info["client_id"], client_info["client_secret"]
    else:
        # 2026-11-29: Google no longer lets you download the secret of newer
        # OAuth clients, so the values Railway already has are typed in instead.
        client_id = input("GMAIL_CLIENT_ID (from Railway): ").strip()
        client_secret = input("GMAIL_CLIENT_SECRET (from Railway): ").strip()
    config = {"installed": {
        "client_id": client_id, "client_secret": client_secret,
        "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token",
        "redirect_uris": ["http://localhost"]}}
    flow = InstalledAppFlow.from_client_config(config, SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")

    print("\n" + "="*60)
    print("✅ On Railway, replace GMAIL_REFRESH_TOKEN with:")
    print("="*60)
    print(creds.refresh_token)
    print("="*60)
    print("(GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET stay the same.)\n")


if __name__ == "__main__":
    main()
