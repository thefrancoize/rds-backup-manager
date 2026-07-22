# RDS Backup Manager

Automated PostgreSQL backup system for AWS RDS with OneDrive storage and web management UI.

## Stack

- **Python 3.12** / FastAPI / Uvicorn
- **PostgreSQL** (pg_dump / pg_restore)
- **Microsoft Graph API** (OneDrive storage + email alerts)
- **JWT + TOTP 2FA** authentication
- **Docker** deployment (Coolify-ready)

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `RDS_URL` | Yes | PostgreSQL connection string for RDS |
| `AZURE_CLIENT_ID` | Yes | Azure AD app client ID |
| `AZURE_CLIENT_SECRET` | Yes | Azure AD app client secret |
| `AZURE_TENANT_ID` | Yes | Azure AD tenant ID |
| `ONEDRIVE_USER` | Yes | OneDrive user email for Graph API |
| `WEB_USERNAME` | No | Web UI username (default: admin) |
| `WEB_PASSWORD` | Yes | Web UI password |
| `ONEDRIVE_ROOT` | No | OneDrive folder name (default: AWS RDS Backups) |
| `RETENTION_DAYS` | No | Days to keep backups (default: 7) |
| `BACKUP_CRON` | No | Cron schedule (default: 0 4 * * *) |
| `ALERT_TO` | No | Email address for backup notifications |
| `ALERT_FROM` | No | Sender email (defaults to ONEDRIVE_USER) |

## Quick Start

### Docker (recommended)

```bash
cp .env.example .env   # fill in your values
docker compose up -d
```

### Local development

```bash
pip install -r requirements.txt
cd app && python backup.py    # run backup
cd app && python web.py       # start web UI on :8080
```

## Architecture

```
app/
  web.py       - FastAPI server (dashboard, auth, restore API)
  auth.py      - JWT sessions + TOTP 2FA
  backup.py    - pg_dump → split → upload to OneDrive
  restore.py   - download from OneDrive → reassemble → pg_restore
  graph.py     - Microsoft Graph API client (OneDrive + email)
  templates/   - Jinja2 HTML templates
  static/      - CSS
```

## Backup Flow

1. Query RDS for all user databases
2. Run `pg_dump -Fc --compress=9` on each
3. If dump > 100MB, split into parts (.000, .001, ...)
4. Upload to OneDrive under `/{db_name}/{timestamp}.dump`
5. Delete backups older than RETENTION_DAYS
6. Send email notification (success/failure)
