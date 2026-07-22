import os
import json
import logging
import threading
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from dotenv import load_dotenv
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import uvicorn
import pyotp
from auth import (
    verify_password, create_token, verify_token,
    generate_totp_secret, save_totp_secret, get_totp_secret,
    get_totp_provisioning_uri, verify_totp,
    WEB_USERNAME, TEMP_TOKEN_EXPIRE_MINUTES, ACCESS_TOKEN_EXPIRE_MINUTES
)

load_dotenv("/data/.env") if os.path.exists("/data/.env") else None
load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("web")

BASE_DIR = Path(__file__).parent
RDS_URL = os.environ.get("RDS_URL", "")
MANIFEST_FILE = "/data/manifest.json"
LOG_FILE = "/data/backup.log"

PUBLIC_PATHS = {"/login", "/setup-2fa", "/verify-2fa"}

class AuthTemplates(Jinja2Templates):
    def TemplateResponse(self, name, context):
        context.setdefault("user", getattr(context["request"].state, "user", None))
        return super().TemplateResponse(name, context)

app = FastAPI(title="RDS Backup Manager")
templates = AuthTemplates(directory=str(BASE_DIR / "templates"))

if (BASE_DIR / "static").exists():
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

RESTORE_TASKS = {}

@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path in PUBLIC_PATHS or path.startswith("/static/"):
        return await call_next(request)

    token = request.cookies.get("session")
    user = None
    if token:
        payload = verify_token(token)
        if payload:
            user = payload.get("sub")
            request.state.user = user

    if not user:
        if path.startswith("/api/"):
            return JSONResponse(status_code=401, content={"error": "Unauthorized"})
        return RedirectResponse(url="/login", status_code=302)

    return await call_next(request)

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str = None):
    return templates.TemplateResponse("login.html", {
        "request": request,
        "error": error,
    })

@app.post("/login")
async def login_post(request: Request):
    data = await request.form()
    username = data.get("username", "")
    password = data.get("password", "")

    if username != WEB_USERNAME or not verify_password(password):
        return await login_page(request, error="Invalid username or password")

    temp_token = create_token(
        {"sub": username, "purpose": "temp"},
        timedelta(minutes=TEMP_TOKEN_EXPIRE_MINUTES),
    )

    if get_totp_secret():
        resp = RedirectResponse(url=f"/verify-2fa?token={temp_token}", status_code=302)
    else:
        resp = RedirectResponse(url=f"/setup-2fa?token={temp_token}", status_code=302)
    resp.delete_cookie("session")
    return resp

@app.get("/setup-2fa", response_class=HTMLResponse)
async def setup_2fa_page(request: Request, token: str = None, error: str = None, secret: str = None):
    payload = verify_token(token)
    if not payload or payload.get("purpose") != "temp":
        return RedirectResponse(url="/login", status_code=302)

    if not secret:
        secret = generate_totp_secret()
    uri = get_totp_provisioning_uri(secret)

    import qrcode
    from io import BytesIO
    import base64
    qr = qrcode.make(uri)
    buf = BytesIO()
    qr.save(buf, format="PNG")
    qr_b64 = base64.b64encode(buf.getvalue()).decode()

    return templates.TemplateResponse("setup_2fa.html", {
        "request": request,
        "token": token,
        "secret": secret,
        "qr": qr_b64,
        "error": error,
    })

@app.post("/setup-2fa")
async def setup_2fa_post(request: Request):
    data = await request.form()
    token = data.get("token", "")
    code = data.get("code", "")
    secret = data.get("secret", "")

    payload = verify_token(token)
    if not payload or payload.get("purpose") != "temp":
        return RedirectResponse(url="/login", status_code=302)

    if not secret or not pyotp.TOTP(secret).verify(code):
        return await setup_2fa_page(request, token=token, secret=secret, error="Invalid code. Try again.")

    save_totp_secret(secret)

    session_token = create_token({"sub": payload["sub"], "purpose": "session"})
    resp = RedirectResponse(url="/", status_code=302)
    resp.set_cookie(
        key="session", value=session_token,
        httponly=True, secure=True, samesite="lax",
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60, path="/",
    )
    return resp

@app.get("/verify-2fa", response_class=HTMLResponse)
async def verify_2fa_page(request: Request, token: str = None, error: str = None):
    payload = verify_token(token)
    if not payload or payload.get("purpose") != "temp":
        return RedirectResponse(url="/login", status_code=302)

    return templates.TemplateResponse("verify_2fa.html", {
        "request": request,
        "token": token,
        "error": error,
    })

@app.post("/verify-2fa")
async def verify_2fa_post(request: Request):
    data = await request.form()
    token = data.get("token", "")
    code = data.get("code", "")

    payload = verify_token(token)
    if not payload or payload.get("purpose") != "temp":
        return RedirectResponse(url="/login", status_code=302)

    if not verify_totp(code):
        return await verify_2fa_page(request, token=token, error="Invalid code. Try again.")

    session_token = create_token({"sub": payload["sub"], "purpose": "session"})
    resp = RedirectResponse(url="/", status_code=302)
    resp.set_cookie(
        key="session", value=session_token,
        httponly=True, secure=True, samesite="lax",
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60, path="/",
    )
    return resp

@app.get("/logout")
async def logout():
    resp = RedirectResponse(url="/login", status_code=302)
    resp.delete_cookie("session", path="/")
    return resp

async def get_graph():
    from graph import GraphClient
    return GraphClient()

def read_manifest():
    try:
        with open(MANIFEST_FILE) as f:
            return json.load(f)
    except:
        return {"run": None, "databases": []}

def read_logs(limit=100):
    try:
        with open(LOG_FILE) as f:
            lines = f.readlines()
        return lines[-limit:]
    except:
        return ["No log file found"]

def get_databases_from_rds():
    import psycopg2
    try:
        conn = psycopg2.connect(RDS_URL)
        cur = conn.cursor()
        cur.execute("SELECT datname FROM pg_database WHERE datistemplate = false AND datname NOT IN ('postgres', 'rdsadmin', 'template0', 'template1')")
        dbs = [row[0] for row in cur.fetchall()]
        cur.close()
        conn.close()
        return dbs
    except Exception as e:
        logger.error(f"RDS query failed: {e}")
        return []

def format_size(size):
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


def group_files_by_timestamp(files):
    from collections import defaultdict
    groups = defaultdict(list)
    for f in files:
        ts = f["name"][:15]
        groups[ts].append(f)
    snapshots = []
    for ts, parts in sorted(groups.items(), reverse=True):
        total_size = sum(p["size"] for p in parts)
        latest = max(parts, key=lambda x: x["modified"])
        snapshots.append({
            "name": parts[0]["name"] if len(parts) == 1 else f"{ts}.dump",
            "timestamp": ts,
            "size": total_size,
            "modified": latest["modified"],
            "parts": len(parts),
            "id": latest["id"],
        })
    return snapshots

def time_ago(dt_str):
    try:
        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        delta = datetime.now(timezone.utc) - dt
        days = delta.days
        hours = delta.seconds // 3600
        if days > 0:
            return f"{days}d {hours}h ago"
        if hours > 0:
            return f"{hours}h ago"
        return f"{delta.seconds // 60}m ago"
    except:
        return ""

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    one_drive_dbs = []
    manifest = read_manifest()
    rds_dbs = get_databases_from_rds()

    try:
        g = await get_graph()
        one_drive_dbs = await g.list_databases()
        await g.close()
    except Exception as e:
        logger.warning(f"Graph not available: {e}")

    all_db_names = sorted(set(rds_dbs + one_drive_dbs))

    async def get_db_info(name):
        last_run = [d for d in manifest.get("databases", []) if d["database"] == name]
        last = last_run[-1] if last_run else None
        try:
            g2 = await get_graph()
            files = await g2.list_files(name)
            await g2.close()
        except:
            files = []
        snapshots = group_files_by_timestamp(files)
        file_count = len(snapshots)
        total_size = sum(f["size"] for f in files)
        latest_file = max(files, key=lambda x: x["modified"]) if files else None
        return {
            "name": name,
            "in_rds": name in rds_dbs,
            "in_onedrive": name in one_drive_dbs,
            "last_status": last["status"] if last else None,
            "last_time": last["timestamp"] if last else None,
            "last_size": last.get("size") if last else None,
            "file_count": file_count,
            "total_size": total_size,
            "latest_file_name": latest_file["name"] if latest_file else None,
            "latest_file_time": latest_file["modified"] if latest_file else None,
            "latest_file_size": latest_file["size"] if latest_file else None,
        }

    db_list = await asyncio.gather(*[get_db_info(name) for name in all_db_names])

    total_dbs = len(db_list)
    backed_up = sum(1 for d in db_list if d["file_count"] > 0)
    failed = sum(1 for d in db_list if d["last_status"] == "failed")
    total_storage = sum(d["total_size"] for d in db_list)

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "databases": db_list,
        "total": total_dbs,
        "backed_up": backed_up,
        "failed": failed,
        "storage": format_size(total_storage),
        "format_size": format_size,
        "time_ago": time_ago,
    })

@app.get("/db/{name}", response_class=HTMLResponse)
async def db_detail(request: Request, name: str):
    files = []
    try:
        g = await get_graph()
        files = await g.list_files(name)
        await g.close()
    except:
        pass
    snapshots = group_files_by_timestamp(files)
    manifest = read_manifest()
    runs = [d for d in manifest.get("databases", []) if d["database"] == name]

    return templates.TemplateResponse("db_detail.html", {
        "request": request,
        "db_name": name,
        "snapshots": snapshots,
        "runs": runs,
        "format_size": format_size,
        "time_ago": time_ago,
    })

@app.get("/restore/{db}/{timestamp}", response_class=HTMLResponse)
async def restore_page(request: Request, db: str, timestamp: str):
    return templates.TemplateResponse("restore.html", {
        "request": request,
        "db_name": db,
        "timestamp": timestamp,
    })

@app.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request):
    logs = read_logs(500)
    return templates.TemplateResponse("logs.html", {
        "request": request,
        "logs": logs,
    })

@app.get("/api/status")
async def api_status():
    dbs = []
    try:
        g = await get_graph()
        dbs = await g.list_databases()
        await g.close()
    except:
        pass
    manifest = read_manifest()
    return {
        "onedrive_databases": dbs,
        "last_run": manifest.get("run"),
        "database_count": len(dbs),
    }

@app.get("/api/databases")
async def api_databases():
    rds_dbs = get_databases_from_rds()
    one_drive_dbs = []
    try:
        g = await get_graph()
        one_drive_dbs = await g.list_databases()
        await g.close()
    except:
        pass
    manifest = read_manifest()
    result = []
    for name in sorted(set(rds_dbs + one_drive_dbs)):
        files = []
        try:
            g2 = await get_graph()
            files = await g2.list_files(name)
            await g2.close()
        except:
            pass
        snapshots = group_files_by_timestamp(files)
        runs = [d for d in manifest.get("databases", []) if d["database"] == name]
        result.append({
            "name": name,
            "in_rds": name in rds_dbs,
            "in_onedrive": name in one_drive_dbs,
            "snapshot_count": len(snapshots),
            "last_run": runs[-1] if runs else None,
        })
    return result

@app.get("/api/databases/{name}")
async def api_database_detail(name: str):
    files = []
    try:
        g = await get_graph()
        files = await g.list_files(name)
        await g.close()
    except:
        pass
    snapshots = group_files_by_timestamp(files)
    return {"name": name, "snapshots": snapshots}

@app.post("/api/restore")
async def api_restore(request: Request):
    data = await request.json()
    db = data.get("db")
    timestamp = data.get("timestamp")
    target = data.get("target")

    if not all([db, timestamp, target]):
        raise HTTPException(400, "Missing db, timestamp, or target")

    task_id = f"{db}_{timestamp}_{datetime.now().timestamp()}"
    RESTORE_TASKS[task_id] = {"status": "running", "logs": []}

    def run_restore():
        import asyncio
        from restore import verify_schema, do_restore
        try:
            RESTORE_TASKS[task_id]["logs"].append("Verifying schema...")
            schema = verify_schema(db, target)
            RESTORE_TASKS[task_id]["schema"] = schema
            if schema.get("error"):
                RESTORE_TASKS[task_id]["status"] = "error"
                RESTORE_TASKS[task_id]["logs"].append(f"Error: {schema['error']}")
                return
            RESTORE_TASKS[task_id]["logs"].append(f"Tables match: {schema['match']}")
            if not schema["match"]:
                RESTORE_TASKS[task_id]["logs"].append(f"Only in backup: {schema['only_in_backup']}")
                RESTORE_TASKS[task_id]["logs"].append(f"Only in target: {schema['only_in_target']}")
            RESTORE_TASKS[task_id]["logs"].append("Starting pg_restore...")
            result = asyncio.run(do_restore(db, timestamp, target))
            RESTORE_TASKS[task_id]["logs"].append("Restore completed")
            RESTORE_TASKS[task_id]["status"] = "success"
            RESTORE_TASKS[task_id]["result"] = result
        except Exception as e:
            RESTORE_TASKS[task_id]["status"] = "error"
            RESTORE_TASKS[task_id]["logs"].append(f"Error: {str(e)}")

    thread = threading.Thread(target=run_restore, daemon=True)
    thread.start()
    RESTORE_TASKS[task_id]["thread"] = thread

    return {"task_id": task_id}

@app.get("/api/restore/status/{task_id}")
async def api_restore_status(task_id: str):
    task = RESTORE_TASKS.get(task_id)
    if not task:
        raise HTTPException(404, "Task not found")

    async def event_stream():
        last_len = 0
        while True:
            current = RESTORE_TASKS.get(task_id, {})
            status = current.get("status", "unknown")
            logs = current.get("logs", [])
            new_logs = logs[last_len:]
            last_len = len(logs)

            data = json.dumps({"status": status, "new_logs": new_logs, "all_logs": logs})
            yield f"data: {data}\n\n"

            if status in ("success", "error"):
                break
            await asyncio.sleep(1)

    return StreamingResponse(event_stream(), media_type="text/event-stream")

@app.get("/api/logs")
async def api_logs(limit: int = 100):
    return {"logs": read_logs(limit)}

if __name__ == "__main__":
    uvicorn.run("web:app", host="0.0.0.0", port=8080)
