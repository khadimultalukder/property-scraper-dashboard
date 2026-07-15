# config/

This folder holds secrets and runtime state. Nothing in here (except this
file and the `.example.json` templates) is committed to git — see the root
`.gitignore`.

After cloning the repo, create these files yourself:

## `service_account.json`

Your Google service account key (Sheets + Drive access). Download it from
the Google Cloud Console for the service account already shared on the
Google Sheets / Drive folders this app uses.

## `aspc_credentials.json`

Login for aspc.co.uk, used by `scraper/aspc_automation_bot.py` to download
Home Report PDFs. Copy the template and fill in real values:

```bash
cp config/aspc_credentials.example.json config/aspc_credentials.json
```

```json
{
  "email": "your-aspc-login@example.com",
  "password": "your-password"
}
```

Alternatively, skip the file entirely and set environment variables instead
(these take priority over the file if both are present):

```bash
export ASPC_LOGIN_EMAIL="your-aspc-login@example.com"
export ASPC_LOGIN_PASSWORD="your-password"
```

## `last_run.json`

Created automatically by the app the first time you run a Status Check or
Scraper — no setup needed.
