import os
import re
from pathlib import Path

import pyodbc
from dotenv import load_dotenv

load_dotenv()

HOST = os.environ["MSSQL_HOST"]
PORT = os.environ["MSSQL_PORT"]
USER = os.environ["MSSQL_USER"]
PWD = os.environ["MSSQL_SA_PASSWORD"]
DB_NAME = os.environ["MSSQL_DB"]


def connect(database: str) -> pyodbc.Connection:
    conn_str = (
        "DRIVER={ODBC Driver 18 for SQL Server};"
        f"SERVER={HOST},{PORT};"
        f"DATABASE={database};"
        f"UID={USER};"
        f"PWD={PWD};"
        "TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, autocommit=True, timeout=15)


def main() -> None:
    with connect("master") as conn:
        conn.cursor().execute(
            f"IF DB_ID(N'{DB_NAME}') IS NULL CREATE DATABASE [{DB_NAME}];"
        )

    sql_path = Path(__file__).parent / "sql" / "001_init_schema.sql"
    batches = [
        b.strip()
        for b in re.split(r"^\s*GO\s*$", sql_path.read_text(encoding="utf-8"), flags=re.IGNORECASE | re.MULTILINE)
        if b.strip()
    ]

    with connect(DB_NAME) as conn:
        cur = conn.cursor()
        for batch in batches:
            cur.execute(batch)

        tables = [
            row[0]
            for row in cur.execute(
                "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME"
            ).fetchall()
        ]

    print(f"Database '{DB_NAME}' ready | {len(tables)} tables:")
    for t in tables:
        print(f"  - {t}")


if __name__ == "__main__":
    main()