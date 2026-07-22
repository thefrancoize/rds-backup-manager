import os
import json
import logging
from datetime import datetime, timezone, timedelta
from msal import ConfidentialClientApplication
import httpx

logger = logging.getLogger(__name__)

SCOPE = ["https://graph.microsoft.com/.default"]
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024  # Graph's simple PUT /content only supports files up to ~4MB reliably
UPLOAD_CHUNK_SIZE = 10 * 1024 * 1024  # must be a multiple of 320 KiB

class GraphClient:
    def __init__(self):
        self.client_id = os.environ["AZURE_CLIENT_ID"]
        self.client_secret = os.environ["AZURE_CLIENT_SECRET"]
        self.tenant_id = os.environ["AZURE_TENANT_ID"]
        self.one_drive_user = os.environ["ONEDRIVE_USER"]
        self.root = os.environ.get("ONEDRIVE_ROOT", "AWS RDS Backups")
        self.retention_days = int(os.environ.get("RETENTION_DAYS", 7))
        self._app = ConfidentialClientApplication(
            self.client_id,
            authority=f"https://login.microsoftonline.com/{self.tenant_id}",
            client_credential=self.client_secret,
        )
        self._token = None
        self._client = None

    async def _get_client(self):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=120.0)
        return self._client

    def _get_token(self):
        if self._token and self._token.get("expires_on", 0) > datetime.now().timestamp():
            return self._token["access_token"]
        result = self._app.acquire_token_silent(SCOPE, account=None)
        if not result:
            result = self._app.acquire_token_for_client(scopes=SCOPE)
        if "access_token" not in result:
            raise Exception(f"Auth failed: {result.get('error_description', str(result))}")
        self._token = result
        return result["access_token"]

    async def _headers(self):
        return {"Authorization": f"Bearer {self._get_token()}"}

    def _drive_path(self, *parts):
        items = [self.root] + list(parts)
        return "/".join(items)

    async def list_files(self, db_name):
        c = await self._get_client()
        path = self._drive_path(db_name)
        r = await c.get(
            f"{GRAPH_BASE}/users/{self.one_drive_user}/drive/root:/{path}:/children",
            headers=await self._headers()
        )
        if r.status_code == 404:
            return []
        r.raise_for_status()
        items = r.json().get("value", [])
        return [{
            "name": i["name"],
            "size": i.get("size", 0),
            "created": i.get("createdDateTime", ""),
            "modified": i.get("lastModifiedDateTime", ""),
            "id": i["id"],
            "download_url": i.get("@microsoft.graph.downloadUrl", ""),
        } for i in items if not i.get("folder")]

    async def list_databases(self):
        c = await self._get_client()
        path = self._drive_path()
        r = await c.get(
            f"{GRAPH_BASE}/users/{self.one_drive_user}/drive/root:/{path}:/children",
            headers=await self._headers()
        )
        if r.status_code == 404:
            return []
        r.raise_for_status()
        items = r.json().get("value", [])
        return sorted([i["name"] for i in items if i.get("folder")])

    async def upload_file(self, db_name, filename, file_path):
        size = os.path.getsize(file_path)
        if size <= SIMPLE_UPLOAD_LIMIT:
            await self._upload_simple(db_name, filename, file_path)
        else:
            await self._upload_session(db_name, filename, file_path, size)
        return True

    async def _upload_simple(self, db_name, filename, file_path):
        c = await self._get_client()
        path = self._drive_path(db_name, filename)
        with open(file_path, "rb") as f:
            data = f.read()
        r = await c.put(
            f"{GRAPH_BASE}/users/{self.one_drive_user}/drive/root:/{path}:/content",
            headers=await self._headers(),
            content=data,
        )
        r.raise_for_status()

    async def _upload_session(self, db_name, filename, file_path, size):
        c = await self._get_client()
        path = self._drive_path(db_name, filename)
        r = await c.post(
            f"{GRAPH_BASE}/users/{self.one_drive_user}/drive/root:/{path}:/createUploadSession",
            headers={**await self._headers(), "Content-Type": "application/json"},
            json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
        )
        r.raise_for_status()
        upload_url = r.json()["uploadUrl"]

        with open(file_path, "rb") as f:
            start = 0
            while start < size:
                chunk = f.read(UPLOAD_CHUNK_SIZE)
                end = start + len(chunk) - 1
                headers = {
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {start}-{end}/{size}",
                }
                resp = await c.put(upload_url, headers=headers, content=chunk)
                resp.raise_for_status()
                start += len(chunk)

    async def delete_file(self, db_name, filename):
        c = await self._get_client()
        path = self._drive_path(db_name, filename)
        r = await c.delete(
            f"{GRAPH_BASE}/users/{self.one_drive_user}/drive/root:/{path}",
            headers=await self._headers()
        )
        return r.status_code in (200, 204)

    async def cleanup_old_backups(self, db_name):
        files = await self.list_files(db_name)
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        deleted = []
        for f in files:
            mod = datetime.fromisoformat(f["modified"].replace("Z", "+00:00"))
            if mod < cutoff:
                await self.delete_file(db_name, f["name"])
                deleted.append(f["name"])
        return deleted

    async def send_email(self, subject, body):
        c = await self._get_client()
        to_email = os.environ.get("ALERT_TO", "")
        from_email = os.environ.get("ALERT_FROM", self.one_drive_user)
        if not to_email:
            return
        msg = {
            "message": {
                "subject": subject,
                "body": {"contentType": "Text", "content": body},
                "toRecipients": [{"emailAddress": {"address": to_email}}],
            }
        }
        r = await c.post(
            f"{GRAPH_BASE}/users/{from_email}/sendMail",
            headers={**await self._headers(), "Content-Type": "application/json"},
            json=msg
        )
        if r.status_code not in (200, 202):
            logger.error(f"Email failed: {r.status_code} {r.text}")

    async def download_file(self, db_name, filename, dest_path):
        c = await self._get_client()
        path = self._drive_path(db_name, filename)
        r = await c.get(
            f"{GRAPH_BASE}/users/{self.one_drive_user}/drive/root:/{path}:/content",
            headers=await self._headers()
        )
        r.raise_for_status()
        with open(dest_path, "wb") as f:
            async for chunk in r.aiter_bytes(chunk_size=8192):
                f.write(chunk)
        return dest_path

    async def close(self):
        if self._client:
            await self._client.aclose()
