import csv
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import duckdb
import pyodbc

from rovo_shared.config import settings


def read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def read_csv(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def parse_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).replace(tzinfo=None)


def none_if_empty(value: str | None) -> str | None:
    return value if value else None


def derive_trade_id(external_agile_id: str) -> str:
    seq = int(external_agile_id.split("-")[-1]) - 10000
    return f"TRD-2026-{seq:04d}"


def load_normalized_datasets() -> dict[str, list[tuple]]:
    d = settings.frozen_data_dir
    bucket = settings.gcs_raw_bucket

    agile_raw = read_jsonl(d / "agile_markets_trades.jsonl")
    swift_raw = read_jsonl(d / "swift_mt300_messages.jsonl")
    fxdi_raw = read_jsonl(d / "fxdi_logs.jsonl")
    stp_raw = read_jsonl(d / "stp_errors.jsonl")
    ssi_raw = read_csv(d / "ssi_reference_versioned.csv")
    cutoffs_raw = read_csv(d / "currency_cutoffs_holidays.csv")
    incidents_raw = read_jsonl(d / "incident_tickets.jsonl")
    fx_rates_raw = json.loads((d / "public_fx_rates.json").read_text(encoding="utf-8"))

    # Index outbound SWIFT refs by UTI so canonical_trades captures primary SWIFT tags
    swift_out_by_uti: dict[str, dict] = {}
    swift_in_by_uti: dict[str, dict] = {}
    for msg in swift_raw:
        if msg["direction"] == "OUTBOUND":
            swift_out_by_uti[msg["uti"]] = msg
        else:
            swift_in_by_uti[msg["uti"]] = msg

    uti_to_trade_id: dict[str, str] = {}
    ref_to_trade_id: dict[str, str] = {}
    crosswalk_rows: list[tuple] = []
    canonical_trade_rows: list[tuple] = []

    for row in agile_raw:
        trade_id = derive_trade_id(row["external_agile_id"])
        uti = row["uti"]
        out_msg = swift_out_by_uti.get(uti)
        in_msg = swift_in_by_uti.get(uti)

        uti_to_trade_id[uti] = trade_id
        ref_to_trade_id[row["external_agile_id"]] = trade_id
        ref_to_trade_id[uti] = trade_id

        crosswalk_rows.append(("AGILE_MARKETS", row["external_agile_id"], trade_id))
        crosswalk_rows.append(("UTI", uti, trade_id))

        if out_msg:
            ref_to_trade_id[out_msg["tag_20_ref"]] = trade_id
            crosswalk_rows.append(("SWIFT_OUT", out_msg["tag_20_ref"], trade_id))
        if in_msg:
            ref_to_trade_id[in_msg["tag_20_ref"]] = trade_id
            crosswalk_rows.append(("SWIFT_IN", in_msg["tag_20_ref"], trade_id))

        canonical_trade_rows.append(
            (
                trade_id,
                row["external_agile_id"],
                uti,
                out_msg["tag_20_ref"] if out_msg else None,
                out_msg["tag_22c_common_ref"] if out_msg else None,
                row["currency_pair"],
                row["buy_ccy"],
                row["sell_ccy"],
                Decimal(str(row["notional_buy"])),
                Decimal(str(row["notional_sell"])),
                Decimal(str(row["execution_rate"])),
                row["product_type"],
                row["counterparty_lei"],
                row["counterparty_name"],
                row["counterparty_bic"],
                parse_utc(row["trade_timestamp_utc"]),
                row["value_date"],
                row["stp_status"],
            )
        )

    ssi_rows = [
        (
            r["ssi_id"],
            r["counterparty_lei"],
            r["currency"],
            r["correspondent_bic"],
            r["beneficiary_account"],
            r["settlement_method"],
            int(r["version_num"]),
            r["effective_from"],
            none_if_empty(r["effective_to"]),
            int(r["is_active"]),
        )
        for r in ssi_raw
    ]

    cutoff_rows = [
        (
            r["rule_id"],
            r["currency"],
            r["market_calendar"],
            r["cutoff_time_utc"],
            none_if_empty(r["holiday_date"]),
            none_if_empty(r["holiday_name"]),
            r["effective_from"],
            none_if_empty(r["effective_to"]),
        )
        for r in cutoffs_raw
    ]

    swift_rows = [
        (
            m["msg_id"],
            uti_to_trade_id[m["uti"]],
            m["msg_type"],
            m["direction"],
            m["sender_bic"],
            m["receiver_bic"],
            m["tag_20_ref"],
            m["tag_22c_common_ref"],
            m["tag_57a_account_with"],
            Decimal(str(m["tag_36_rate"])),
            m["match_status"],
            m["raw_payload"],
            f"gs://{bucket}/raw/frozen/swift_mt300_messages.jsonl#{m['msg_id']}",
            parse_utc(m["received_at_utc"]),
        )
        for m in swift_raw
    ]

    # Entity resolution via fragmented source_ref -> canonical trade_id
    stp_rows: list[tuple] = []
    for e in stp_raw:
        resolved_id = ref_to_trade_id[e["source_ref"]]
        if resolved_id != uti_to_trade_id[e["uti"]]:
            raise ValueError(f"Crosswalk mismatch on {e['break_id']}")
        crosswalk_rows.append(("STP_BREAK", e["break_id"], resolved_id))
        stp_rows.append(
            (
                e["break_id"],
                resolved_id,
                e["source_system"],
                e["error_code"],
                e["break_class"],
                e["severity"],
                e["error_message"],
                parse_utc(e["detected_at_utc"]),
                parse_utc(e["resolved_at_utc"]),
                f"gs://{bucket}/raw/frozen/stp_errors.jsonl#{e['break_id']}",
            )
        )

    incident_rows = [
        (
            inc["incident_id"],
            uti_to_trade_id[inc["uti"]] if inc.get("uti") else None,
            inc["break_class"],
            inc["currency_pair"],
            inc["counterparty_lei"],
            inc["priority"],
            inc["status"],
            inc["summary"],
            inc["root_cause_notes"],
            inc["resolution_steps"],
            parse_utc(inc["created_at_utc"]),
            parse_utc(inc["closed_at_utc"]),
        )
        for inc in incidents_raw
    ]

    fxdi_rows = [
        (
            log["log_id"],
            ref_to_trade_id[log["source_ref"]],
            log["source_ref_type"],
            log["source_ref"],
            log["stage"],
            log["level"],
            log["message"],
            parse_utc(log["logged_at_utc"]),
        )
        for log in fxdi_raw
    ]

    fx_rate_rows = [
        (r["date"], r["base"], r["quote"], float(r["rate"]))
        for r in fx_rates_raw
    ]

    return {
        "canonical_trades": canonical_trade_rows,
        "trade_id_crosswalk": crosswalk_rows,
        "ssi_reference_versioned": ssi_rows,
        "currency_cutoffs_holidays": cutoff_rows,
        "swift_messages": swift_rows,
        "stp_break_events": stp_rows,
        "ops_incidents": incident_rows,
        "fxdi_logs": fxdi_rows,
        "daily_fx_rates": fx_rate_rows,
    }


def load_sql_server(data: dict[str, list[tuple]]) -> dict[str, int]:
    tables_clear_order = [
        "ops_incidents",
        "stp_break_events",
        "swift_messages",
        "trade_id_crosswalk",
        "canonical_trades",
        "ssi_reference_versioned",
        "currency_cutoffs_holidays",
    ]

    with pyodbc.connect(settings.mssql_conn_str, autocommit=False, timeout=20) as conn:
        cur = conn.cursor()
        for tbl in tables_clear_order:
            cur.execute(f"DELETE FROM dbo.{tbl};")

        cur.executemany(
            """
            INSERT INTO dbo.canonical_trades (
                trade_id, external_agile_id, uti, swift_ref_20, common_ref_22c,
                currency_pair, buy_ccy, sell_ccy, notional_buy, notional_sell,
                execution_rate, product_type, counterparty_lei, counterparty_name,
                counterparty_bic, trade_timestamp_utc, value_date, stp_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            data["canonical_trades"],
        )
        cur.executemany(
            "INSERT INTO dbo.trade_id_crosswalk (source_system, source_ref, trade_id) VALUES (?, ?, ?)",
            data["trade_id_crosswalk"],
        )
        cur.executemany(
            """
            INSERT INTO dbo.ssi_reference_versioned (
                ssi_id, counterparty_lei, currency, correspondent_bic,
                beneficiary_account, settlement_method, version_num,
                effective_from, effective_to, is_active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            data["ssi_reference_versioned"],
        )
        cur.executemany(
            """
            INSERT INTO dbo.currency_cutoffs_holidays (
                rule_id, currency, market_calendar, cutoff_time_utc,
                holiday_date, holiday_name, effective_from, effective_to
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            data["currency_cutoffs_holidays"],
        )
        cur.executemany(
            """
            INSERT INTO dbo.swift_messages (
                msg_id, trade_id, msg_type, direction, sender_bic, receiver_bic,
                tag_20_ref, tag_22c_common_ref, tag_57a_account_with, tag_36_rate,
                match_status, raw_payload, gcs_uri, received_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            data["swift_messages"],
        )
        cur.executemany(
            """
            INSERT INTO dbo.stp_break_events (
                break_id, trade_id, source_system, error_code, break_class,
                severity, error_message, detected_at_utc, resolved_at_utc, raw_log_gcs_uri
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            data["stp_break_events"],
        )
        cur.executemany(
            """
            INSERT INTO dbo.ops_incidents (
                incident_id, trade_id, break_class, currency_pair, counterparty_lei,
                priority, status, summary, root_cause_notes, resolution_steps,
                created_at_utc, closed_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            data["ops_incidents"],
        )
        conn.commit()

        counts = {}
        for tbl in reversed(tables_clear_order):
            counts[tbl] = cur.execute(f"SELECT COUNT(*) FROM dbo.{tbl}").fetchone()[0]

        sample = cur.execute(
            """
            SELECT c.source_ref, t.trade_id, t.currency_pair, b.break_class, b.error_code
            FROM dbo.trade_id_crosswalk c
            JOIN dbo.canonical_trades t ON t.trade_id = c.trade_id
            JOIN dbo.stp_break_events b ON b.trade_id = t.trade_id
            WHERE c.source_ref = 'CPTY30000076'
            """
        ).fetchone()

    print("SQL Server 'rovo_fx_ops' loaded:")
    for tbl, cnt in counts.items():
        print(f"  - {tbl:28s}: {cnt}")
    print(f"  Crosswalk check: {tuple(sample)}")
    return counts


def load_duckdb(data: dict[str, list[tuple]]) -> dict[str, int]:
    db_path = settings.resolved_duckdb_path
    db_path.parent.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect(str(db_path))
    try:
        con.execute("""
            CREATE OR REPLACE TABLE canonical_trades (
                trade_id VARCHAR, external_agile_id VARCHAR, uti VARCHAR,
                swift_ref_20 VARCHAR, common_ref_22c VARCHAR, currency_pair VARCHAR,
                buy_ccy VARCHAR, sell_ccy VARCHAR, notional_buy DOUBLE, notional_sell DOUBLE,
                execution_rate DOUBLE, product_type VARCHAR, counterparty_lei VARCHAR,
                counterparty_name VARCHAR, counterparty_bic VARCHAR,
                trade_timestamp_utc TIMESTAMP, value_date DATE, stp_status VARCHAR
            );
            CREATE OR REPLACE TABLE stp_break_events (
                break_id VARCHAR, trade_id VARCHAR, source_system VARCHAR,
                error_code VARCHAR, break_class VARCHAR, severity VARCHAR,
                error_message VARCHAR, detected_at_utc TIMESTAMP,
                resolved_at_utc TIMESTAMP, raw_log_gcs_uri VARCHAR
            );
            CREATE OR REPLACE TABLE fxdi_logs (
                log_id VARCHAR, trade_id VARCHAR, source_ref_type VARCHAR,
                source_ref VARCHAR, stage VARCHAR, level VARCHAR,
                message VARCHAR, logged_at_utc TIMESTAMP
            );
            CREATE OR REPLACE TABLE ops_incidents (
                incident_id VARCHAR, trade_id VARCHAR, break_class VARCHAR,
                currency_pair VARCHAR, counterparty_lei VARCHAR, priority VARCHAR,
                status VARCHAR, summary VARCHAR, root_cause_notes VARCHAR,
                resolution_steps VARCHAR, created_at_utc TIMESTAMP, closed_at_utc TIMESTAMP
            );
            CREATE OR REPLACE TABLE daily_fx_rates (
                rate_date DATE, base_ccy VARCHAR, quote_ccy VARCHAR, rate DOUBLE
            );
        """)

        con.executemany(
            "INSERT INTO canonical_trades VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [tuple(float(v) if isinstance(v, Decimal) else v for v in r) for r in data["canonical_trades"]],
        )
        con.executemany(
            "INSERT INTO stp_break_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            data["stp_break_events"],
        )
        con.executemany(
            "INSERT INTO fxdi_logs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            data["fxdi_logs"],
        )
        con.executemany(
            "INSERT INTO ops_incidents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            data["ops_incidents"],
        )
        con.executemany(
            "INSERT INTO daily_fx_rates VALUES (?, ?, ?, ?)",
            data["daily_fx_rates"],
        )
        con.execute("""
            CREATE OR REPLACE VIEW v_break_summary AS
            SELECT break_class, severity, COUNT(*) AS break_count
            FROM stp_break_events
            GROUP BY break_class, severity
            ORDER BY break_count DESC, break_class;
        """)

        tables = ["canonical_trades", "stp_break_events", "fxdi_logs", "ops_incidents", "daily_fx_rates"]
        counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
        summary = con.execute("SELECT * FROM v_break_summary").fetchall()
    finally:
        con.close()

    print(f"\nDuckDB '{db_path.name}' loaded:")
    for tbl, cnt in counts.items():
        print(f"  - {tbl:28s}: {cnt}")
    print("  Break summary view:", summary)
    return counts


def main() -> None:
    data = load_normalized_datasets()
    load_sql_server(data)
    load_duckdb(data)


if __name__ == "__main__":
    main()