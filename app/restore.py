import os
import sys
import json
import logging
import subprocess
import tempfile
import asyncio
from dotenv import load_dotenv

load_dotenv("/data/.env") if os.path.exists("/data/.env") else None
load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("restore")

RDS_URL = os.environ["RDS_URL"]

async def list_backups():
    from graph import GraphClient
    graph = GraphClient()
    try:
        dbs = await graph.list_databases()
        result = {}
        for db in dbs:
            files = await graph.list_files(db)
            result[db] = files
        return result
    finally:
        await graph.close()

def verify_schema(backup_db_name, target_url):
    import psycopg2
    backup_tables = set()
    try:
        url = RDS_URL.rsplit("/", 1)[0] + "/" + backup_db_name
        conn = psycopg2.connect(url)
        cur = conn.cursor()
        cur.execute("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'")
        backup_tables = set(row[0] for row in cur.fetchall())
        cur.close()
        conn.close()
    except Exception as e:
        return {"error": f"Cannot read backup source: {e}", "match": False}

    target_tables = set()
    try:
        conn = psycopg2.connect(target_url)
        cur = conn.cursor()
        cur.execute("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'")
        target_tables = set(row[0] for row in cur.fetchall())
        cur.close()
        conn.close()
    except Exception as e:
        return {"error": f"Cannot connect to target: {e}", "match": False}

    only_in_backup = backup_tables - target_tables
    only_in_target = target_tables - backup_tables
    common = backup_tables & target_tables
    match = len(only_in_backup) == 0 and len(only_in_target) == 0

    return {
        "match": match,
        "backup_tables": sorted(backup_tables),
        "target_tables": sorted(target_tables),
        "common_tables": sorted(common),
        "only_in_backup": sorted(only_in_backup),
        "only_in_target": sorted(only_in_target),
    }

async def do_restore(backup_db, timestamp, target_url):
    from graph import GraphClient
    graph = GraphClient()
    try:
        files = await graph.list_files(backup_db)
        matches = sorted(
            [f for f in files if f["name"].startswith(timestamp)],
            key=lambda x: x["name"]
        )
        if not matches:
            raise Exception(f"No backup found for {backup_db} at {timestamp}")

        parts = [f for f in matches if ".dump." in f["name"]]
        single = [f for f in matches if f["name"] == f"{timestamp}.dump"]

        with tempfile.NamedTemporaryFile(suffix=".dump", delete=False) as tmp:
            local_path = tmp.name

        if parts:
            logger.info(f"Downloading {len(parts)} parts for {backup_db}...")
            with open(local_path, "wb") as out:
                for part in parts:
                    logger.info(f"  Downloading {part['name']}...")
                    with tempfile.NamedTemporaryFile(suffix=".part", delete=False) as part_tmp:
                        part_path = part_tmp.name
                    await graph.download_file(backup_db, part["name"], part_path)
                    with open(part_path, "rb") as pf:
                        while True:
                            chunk = pf.read(8192)
                            if not chunk:
                                break
                            out.write(chunk)
                    os.unlink(part_path)
        else:
            filename = single[0]["name"] if single else matches[0]["name"]
            logger.info(f"Downloading {filename}...")
            await graph.download_file(backup_db, filename, local_path)

        logger.info(f"Running pg_restore...")
        result = subprocess.run(
            ["pg_restore", "--verbose", "--clean", "--if-exists", "--no-owner", "--no-acl", "--dbname=" + target_url, local_path],
            capture_output=True, timeout=7200
        )
        os.unlink(local_path)
        if result.returncode != 0:
            raise Exception(f"pg_restore failed: {result.stderr.decode()[:1000]}")
        return {"status": "success", "output": result.stdout.decode()[:2000]}
    finally:
        await graph.close()

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="RDS Backup Restore")
    parser.add_argument("--list", action="store_true", help="List available backups")
    parser.add_argument("--db", help="Database name to restore")
    parser.add_argument("--timestamp", help="Backup timestamp (YYYYMMDD_HHMMSS)")
    parser.add_argument("--target", help="Target connection URL")
    parser.add_argument("--verify", action="store_true", help="Verify schema only")
    args = parser.parse_args()

    if args.list:
        backups = asyncio.run(list_backups())
        for db, files in backups.items():
            print(f"\n{db}:")
            for f in files:
                print(f"  {f['name']}  ({f['size'] / 1024 / 1024:.1f} MB)")
    elif args.verify and args.db and args.target:
        result = verify_schema(args.db, args.target)
        print(json.dumps(result, indent=2))
    elif args.db and args.timestamp and args.target:
        if args.verify:
            result = verify_schema(args.db, args.target)
            print("Schema check:", "MATCH" if result.get("match") else "MISMATCH")
            if not result.get("match"):
                print("Only in backup:", result.get("only_in_backup"))
                print("Only in target:", result.get("only_in_target"))
                confirm = input("Proceed anyway? (y/N): ")
                if confirm.lower() != "y":
                    print("Cancelled")
                    sys.exit(0)
        result = asyncio.run(do_restore(args.db, args.timestamp, args.target))
        print(json.dumps(result, indent=2))
    else:
        parser.print_help()
