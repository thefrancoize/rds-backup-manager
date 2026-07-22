import os
import sys
import json
import logging
import subprocess
import tempfile
import asyncio
from datetime import datetime
from dotenv import load_dotenv

load_dotenv("/data/.env") if os.path.exists("/data/.env") else None
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler("/data/backup.log"), logging.StreamHandler()],
)
logger = logging.getLogger("backup")

RDS_URL = os.environ["RDS_URL"]
LOG_FILE = "/data/backup.log"
MANIFEST_FILE = "/data/manifest.json"
SPLIT_SIZE = 100 * 1024 * 1024  # 100MB - split files larger than this for Graph API compatibility

def get_databases():
    import psycopg2
    conn = psycopg2.connect(RDS_URL)
    cur = conn.cursor()
    cur.execute("SELECT datname FROM pg_database WHERE datistemplate = false AND datname NOT IN ('postgres', 'rdsadmin', 'template0', 'template1')")
    dbs = [row[0] for row in cur.fetchall()]
    cur.close()
    conn.close()
    return sorted(dbs)

def dump_database(db_name, output_path):
    url = RDS_URL.rsplit("/", 1)[0] + "/" + db_name
    with open(output_path, "wb") as f:
        result = subprocess.run(
            ["pg_dump", "-Fc", "--compress=9", "--no-owner", "--no-acl", "--dbname=" + url],
            stdout=f, stderr=subprocess.PIPE, timeout=7200
        )
    if result.returncode != 0:
        os.unlink(output_path)
        raise Exception(f"pg_dump failed: {result.stderr.decode()[:500]}")
    return output_path

def split_file(file_path, chunk_size):
    size = os.path.getsize(file_path)
    if size <= chunk_size:
        return [(file_path, os.path.basename(file_path))]
    base_name = os.path.basename(file_path)
    parts = []
    with open(file_path, "rb") as f:
        part_num = 0
        while True:
            data = f.read(chunk_size)
            if not data:
                break
            part_name = f"{base_name}.{part_num:03d}"
            part_path = os.path.join(os.path.dirname(file_path), part_name)
            with open(part_path, "wb") as pf:
                pf.write(data)
            parts.append((part_path, part_name))
            part_num += 1
    logger.info(f"Split {base_name} ({size / 1024 / 1024:.1f} MB) into {len(parts)} parts")
    return parts


async def main():
    from graph import GraphClient
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    graph = GraphClient()
    results = []
    failed = False

    try:
        databases = get_databases()
        logger.info(f"Found databases: {databases}")

        for db in databases:
            logger.info(f"Backing up: {db}")
            try:
                with tempfile.NamedTemporaryFile(suffix=".dump", delete=False) as tmp:
                    dump_path = tmp.name
                dump_database(db, dump_path)
                size = os.path.getsize(dump_path)
                filename = f"{timestamp}.dump"
                parts = split_file(dump_path, SPLIT_SIZE)
                for part_path, part_name in parts:
                    await graph.upload_file(db, part_name, part_path)
                    os.unlink(part_path)
                if len(parts) <= 1:
                    os.unlink(dump_path)
                deleted = await graph.cleanup_old_backups(db)
                result = {"database": db, "status": "success", "timestamp": timestamp, "size": size, "file": filename, "deleted": deleted}
                if len(parts) > 1:
                    result["parts"] = len(parts)
                    logger.info(f"  OK - {size / 1024 / 1024:.1f} MB ({len(parts)} parts), cleaned {len(deleted)} old files")
                else:
                    logger.info(f"  OK - {size / 1024 / 1024:.1f} MB, cleaned {len(deleted)} old files")
            except Exception as e:
                result = {"database": db, "status": "failed", "timestamp": timestamp, "error": str(e)}
                logger.error(f"  FAILED: {e}")
                failed = True
            results.append(result)

        manifest = {"run": timestamp, "databases": results}
        with open(MANIFEST_FILE, "w") as f:
            json.dump(manifest, f, indent=2)

        if failed:
            await graph.send_email("RDS Backup: Some databases failed", json.dumps(results, indent=2))
        else:
            total_size = sum(r.get("size", 0) for r in results) / 1024 / 1024
            body = f"All {len(results)} databases backed up successfully.\nTotal size: {total_size:.1f} MB\n\nDatabases:\n" + "\n".join(f"  {r['database']}: {r['size']/1024/1024:.1f} MB" for r in results)
            await graph.send_email(f"RDS Backup: Success - {len(results)} databases", body)
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        await graph.send_email("RDS Backup: Fatal error", str(e))
    finally:
        await graph.close()

if __name__ == "__main__":
    asyncio.run(main())
