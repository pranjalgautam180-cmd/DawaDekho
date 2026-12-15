from dotenv import load_dotenv
load_dotenv()

import os
import sys
from pathlib import Path
import psycopg

SQL_FILES = [
    "db/init.sql",
    "db/phase2.sql",
    "db/phase3.sql",
    "db/phase4.sql",
    "db/orders.sql",
]

def main() -> None:
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        print("ERROR: Set DATABASE_URL environment variable first.", file=sys.stderr)
        sys.exit(1)

    root = Path(__file__).resolve().parent.parent
    with psycopg.connect(db_url, autocommit=True) as conn:
        print("Enabling PostGIS and pg_trgm extensions...")
        conn.execute("CREATE EXTENSION IF NOT EXISTS postgis;")
        conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

        for rel_path in SQL_FILES:
            sql_file = root / rel_path
            print(f"Applying {rel_path}...")
            conn.execute(sql_file.read_text(encoding="utf-8"))

        row = conn.execute(
            "SELECT (SELECT COUNT(*) FROM drugs_master), (SELECT COUNT(*) FROM pharmacies);"
        ).fetchone()
        print(f"Cloud DB ready! drugs_master={row[0]}, pharmacies={row[1]}")

if __name__ == "__main__":
    main()
