import csv
import hashlib
import io
import json
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SEED = 42
OUR_BIC = "ROVOUS33XXX"
OUR_LEI = "549300ROVOOPS0000001"

BASE_DIR = Path(__file__).parent
FROZEN_DIR = BASE_DIR / "frozen"
RUNBOOKS_DIR = BASE_DIR / "runbooks"

PAIRS = [
    ("EUR", "USD"),
    ("GBP", "USD"),
    ("USD", "JPY"),
    ("USD", "CHF"),
    ("EUR", "GBP"),
    ("EUR", "JPY"),
    ("USD", "CAD"),
    ("AUD", "USD"),
]

BREAK_CLASSES = [
    "SSI mismatch",
    "cutoff miss",
    "confirmation mismatch",
    "insufficient funds",
    "reference-data error",
]

ERROR_CODE_MAP = {
    "SSI mismatch": ("ERR_SSI_001", "HIGH"),
    "cutoff miss": ("ERR_CUTOFF_002", "CRITICAL"),
    "confirmation mismatch": ("ERR_CONF_003", "HIGH"),
    "insufficient funds": ("ERR_LIQ_004", "CRITICAL"),
    "reference-data error": ("ERR_REF_005", "MEDIUM"),
}

CURRENCY_CUTOFFS = {
    "EUR": ("TARGET2", "16:00:00"),
    "USD": ("FEDWIRE", "20:30:00"),
    "GBP": ("CHAPS", "15:30:00"),
    "JPY": ("BOJ-NET", "06:00:00"),
    "CHF": ("SIC", "15:00:00"),
    "CAD": ("LYNX", "21:00:00"),
    "AUD": ("RITS", "07:00:00"),
}

HOLIDAYS_2026 = [
    ("USD", "FEDWIRE", "2026-10-12", "Columbus Day"),
    ("USD", "FEDWIRE", "2026-11-11", "Veterans Day"),
    ("USD", "FEDWIRE", "2026-11-26", "Thanksgiving Day"),
    ("JPY", "BOJ-NET", "2026-10-12", "Sports Day"),
    ("JPY", "BOJ-NET", "2026-11-03", "Culture Day"),
    ("JPY", "BOJ-NET", "2026-11-23", "Labor Thanksgiving Day"),
    ("CAD", "LYNX", "2026-10-12", "Thanksgiving Day (Canada)"),
    ("CAD", "LYNX", "2026-11-11", "Remembrance Day"),
]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_jsonl(path: Path, records: list[dict]) -> str:
    lines = [json.dumps(r, sort_keys=True, ensure_ascii=False) for r in records]
    text = "\n".join(lines) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")
    return sha256_text(text)


def write_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    text = buf.getvalue()
    path.write_text(text, encoding="utf-8", newline="\n")
    return sha256_text(text)


def load_public_inputs() -> tuple[dict[str, dict[str, float]], list[dict]]:
    rates_raw = json.loads((FROZEN_DIR / "public_fx_rates.json").read_text(encoding="utf-8"))
    banks = json.loads((FROZEN_DIR / "public_counterparties.json").read_text(encoding="utf-8"))

    by_date: dict[str, dict[str, float]] = {}
    for row in rates_raw:
        by_date.setdefault(row["date"], {"EUR": 1.0})[row["quote"]] = float(row["rate"])
    return by_date, banks


def cross_rate(eur_rates: dict[str, float], buy_ccy: str, sell_ccy: str) -> float:
    raw = eur_rates[sell_ccy] / eur_rates[buy_ccy]
    return round(raw, 4 if sell_ccy == "JPY" else 6)


def add_business_days(start: date, days: int) -> date:
    cur = start
    added = 0
    while added < days:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            added += 1
    return cur


def make_common_ref_22c(bic_a: str, bic_b: str, rate: float) -> str:
    rate_digits = f"{rate:.6f}".replace(".", "").lstrip("0")[:4].zfill(4)
    p1, p2 = sorted([bic_a[:4] + bic_a[4:6], bic_b[:4] + bic_b[4:6]])
    return f"{p1}{rate_digits}{p2}"


def build_mt300_payload(
    sender_bic: str,
    receiver_bic: str,
    tag_20: str,
    tag_22c: str,
    trade_dt: date,
    value_dt: date,
    rate: float,
    buy_ccy: str,
    buy_amt: float,
    sell_ccy: str,
    sell_amt: float,
    account_with_bic: str,
    uti: str,
) -> str:
    t_str = trade_dt.strftime("%Y%m%d")
    v_str = value_dt.strftime("%Y%m%d")
    rate_str = f"{rate:.6f}".rstrip("0").rstrip(".").replace(".", ",")
    buy_str = f"{buy_amt:.2f}".replace(".", ",")
    sell_str = f"{sell_amt:.2f}".replace(".", ",")
    return (
        f"{{1:F01{sender_bic}0000000000}}"
        f"{{2:I300{receiver_bic}N}}"
        f"{{3:{{121:{uti}}}}}"
        f"{{4:\n"
        f":15A:\n"
        f":20:{tag_20}\n"
        f":22A:NEWT\n"
        f":22C:{tag_22c}\n"
        f":82A:{sender_bic}\n"
        f":87A:{receiver_bic}\n"
        f":15B:\n"
        f":30T:{t_str}\n"
        f":30V:{v_str}\n"
        f":36:{rate_str}\n"
        f":32B:{buy_ccy}{buy_str}\n"
        f":57A:{account_with_bic}\n"
        f":33B:{sell_ccy}{sell_str}\n"
        f":57A:{OUR_BIC}\n"
        f"-}}"
    )


def build_ssi_and_cutoffs(banks: list[dict]) -> tuple[list[dict], list[dict], dict]:
    currencies = list(CURRENCY_CUTOFFS.keys())
    ssi_rows: list[dict] = []
    ssi_lookup: dict[tuple[str, str], dict[int, dict]] = {}

    correspondent_v1_prefix = {
        "EUR": "DEUTDEFF",
        "USD": "CITIUS33",
        "GBP": "BARCGB22",
        "JPY": "BOTKJPJT",
        "CHF": "UBSWCHZH",
        "CAD": "ROYCCAT2",
        "AUD": "ANZBAU3M",
    }
    correspondent_v2_prefix = {
        "EUR": "COBADEFF",
        "USD": "CHASUS33",
        "GBP": "MIDLGB22",
        "JPY": "SMBCJPJT",
        "CHF": "CRESCHZZ",
        "CAD": "TDOMCATTTOR"[:8],
        "AUD": "NATAAU33",
    }

    idx = 1
    for bank in banks:
        lei = bank["lei"]
        lei_suffix = lei[-6:]
        for ccy in currencies:
            v1_bic = f"{correspondent_v1_prefix[ccy]}XXX"
            v2_bic = f"{correspondent_v2_prefix[ccy]}XXX"
            v1_row = {
                "ssi_id": f"SSI-{idx:04d}-V1",
                "counterparty_lei": lei,
                "currency": ccy,
                "correspondent_bic": v1_bic,
                "beneficiary_account": f"{ccy}4400{lei_suffix}01",
                "settlement_method": "CLS" if ccy in {"EUR", "USD", "GBP", "JPY", "CHF"} else "RTGS",
                "version_num": 1,
                "effective_from": "2026-01-01",
                "effective_to": "2026-10-31",
                "is_active": 0,
            }
            v2_row = {
                "ssi_id": f"SSI-{idx:04d}-V2",
                "counterparty_lei": lei,
                "currency": ccy,
                "correspondent_bic": v2_bic,
                "beneficiary_account": f"{ccy}8800{lei_suffix}02",
                "settlement_method": "CLS" if ccy in {"EUR", "USD", "GBP", "JPY", "CHF"} else "RTGS",
                "version_num": 2,
                "effective_from": "2026-11-01",
                "effective_to": "",
                "is_active": 1,
            }
            ssi_rows.extend([v1_row, v2_row])
            ssi_lookup[(lei, ccy)] = {1: v1_row, 2: v2_row}
            idx += 1

    cutoff_rows: list[dict] = []
    rule_idx = 1
    for ccy, (cal, cutoff_utc) in CURRENCY_CUTOFFS.items():
        cutoff_rows.append(
            {
                "rule_id": f"RULE-CUT-{rule_idx:03d}",
                "currency": ccy,
                "market_calendar": cal,
                "cutoff_time_utc": cutoff_utc,
                "holiday_date": "",
                "holiday_name": "",
                "effective_from": "2026-01-01",
                "effective_to": "",
            }
        )
        rule_idx += 1

    for ccy, cal, h_date, h_name in HOLIDAYS_2026:
        cutoff_rows.append(
            {
                "rule_id": f"RULE-HOL-{rule_idx:03d}",
                "currency": ccy,
                "market_calendar": cal,
                "cutoff_time_utc": CURRENCY_CUTOFFS[ccy][1],
                "holiday_date": h_date,
                "holiday_name": h_name,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
            }
        )
        rule_idx += 1

    return ssi_rows, cutoff_rows, ssi_lookup


def build_runbooks() -> dict[str, str]:
    RUNBOOKS_DIR.mkdir(parents=True, exist_ok=True)
    docs = {
        "RB-001_ssi_mismatch.md": """# RB-001: Standing Settlement Instruction (SSI) Mismatch Runbook

## 1. Break Definition & Detection
An **SSI mismatch** (`ERR_SSI_001`) occurs when the counterparty's inbound SWIFT MT300 field `:57A:` (Account With Institution BIC) or beneficiary account diverges from the active effective-dated record in `ssi_reference_versioned` for the trade's value date and settlement currency.

## 2. Immediate Triage & Data Checks
1. Query `ssi_reference_versioned` using `(counterparty_lei, currency)` filtered by `effective_from <= value_date AND (effective_to IS NULL OR effective_to >= value_date)`.
2. Check if a recent SSI version rollover (for example, `version_num = 2` effective `2026-11-01`) expired the correspondent BIC sent by the counterparty.
3. Compare inbound MT300 `:57A:` against both `version_num = 1` (expired) and `version_num = 2` (active).

## 3. Resolution Procedure
- **Counterparty sent expired v1 SSI:** Contact counterparty FX Confirmations desk via authenticated SWIFT MT399/email requesting an MT300 `AMND` updating `:57A:` to the active v2 correspondent BIC. Do NOT override active SSI in SQL Server without Static Data approval.
- **Internal SSI outdated:** Raise a P2 Static Data ticket with dual-signoff verification against ALERT / SSI Plus before re-enriching the trade in FXDI.
- **Pre-settlement hold:** Keep trade in `REPAIR_QUEUE` until MT300 re-matches (`MATCHED`).

## 4. Escalation Matrix & Cutoff SLAs
- Escalate to **FX Static Data & Middle Office Lead** if unresolved within **90 minutes** of the sell currency's RTGS/CLS cutoff.
- Never release payment instructions manually without matching `:57A:` BIC confirmation.

## 5. Mandatory Audit Evidence
Record canonical `trade_id`, active `ssi_id` and `version_num`, mismatched `:57A:` BIC, and counterparty confirmation timestamp in `copilot_audit_log`.
""",
        "RB-002_cutoff_miss.md": """# RB-002: Currency Settlement Cutoff Miss Runbook

## 1. Break Definition & Detection
A **cutoff miss** (`ERR_CUTOFF_002`) triggers when trade release, confirmation matching, or payment instruction generation occurs after the currency's published settlement cutoff in `currency_cutoffs_holidays` (e.g., JPY BOJ-NET `06:00:00 UTC`, AUD RITS `07:00:00 UTC`, CHF SIC `15:00:00 UTC`, GBP CHAPS `15:30:00 UTC`, EUR TARGET2 `16:00:00 UTC`, USD FEDWIRE `20:30:00 UTC`).

## 2. Immediate Triage & Data Checks
1. Verify `trade_timestamp_utc`, `detected_at_utc`, and `value_date` against `currency_cutoffs_holidays` for both `buy_ccy` and `sell_ccy`.
2. Determine whether the trade is eligible for **CLS late-window settlement** or bilateral **RTGS extension**.
3. Check whether the delay originated upstream in Agile Markets booking or FXDI enrichment latency.

## 3. Resolution Procedure
- **Within 15 minutes of RTGS cutoff:** Contact Treasury Cash Management to request a bilateral payment-window extension or manual high-priority MT202 release.
- **Hard cutoff passed:** Agree a **value-date roll (T+1)** with the counterparty via bilateral FX swap or value-date amendment (`MT300 AMND`) and log potential late-settlement interest claims.
- **CLS trades:** If CLS pay-in deadline is breached, split settlement to gross bilateral RTGS only after Credit Risk sign-off.

## 4. Escalation Matrix & Cutoff SLAs
- **Severity: CRITICAL.** Notify **FX Settlements Desk Head** and **Treasury Liquidity Desk** immediately upon detection.
- Document root cause for fail-cost attribution before EOD close.

## 5. Mandatory Audit Evidence
Log `trade_id`, breached `rule_id`, currency `cutoff_time_utc`, actual detection timestamp, and agreed rolled `value_date` (if rolled).
""",
        "RB-003_confirmation_mismatch.md": """# RB-003: Trade Confirmation Mismatch Runbook

## 1. Break Definition & Detection
A **confirmation mismatch** (`ERR_CONF_003`) occurs when the counterparty's inbound SWIFT MT300 economic fields—specifically `:36:` (exchange rate), `:32B:` (buy amount), `:33B:` (sell amount), or `:30V:` (value date)—fail to match the executed record in `canonical_trades` from Agile Markets.

## 2. Immediate Triage & Data Checks
1. Compare `canonical_trades.execution_rate`, `notional_buy`, and `notional_sell` against the inbound `swift_messages` record (`tag_36_rate` and raw MT300 `:32B:`/`:33B:` blocks).
2. Calculate the exact rate discrepancy in pips and implied counter-amount variance.
3. Verify whether the discrepancy exceeds the desk's zero-tolerance economic threshold (any rate variance >= 1 pip requires formal dispute resolution).

## 3. Resolution Procedure
- **Verify front-office execution record:** Pull original Agile Markets execution blotter and Bloomberg/Reuters chat blotter to confirm our booked rate is authoritative.
- **If counterparty booked wrong rate:** Issue a formal rate dispute via SWIFT MT395/confirmations portal requesting a corrected MT300 `AMND`.
- **If our desk misbooked:** Obtain Front-Office Trader and Middle-Office supervisor dual approval to book an Agile Markets trade amendment, which automatically emits an updated outbound MT300 `AMND`.

## 4. Escalation Matrix & Cutoff SLAs
- Escalate rate discrepancies exceeding **$50,000 equivalent economic impact** immediately to **FX Trading Desk Head** and **Confirmations Manager**.
- Must resolve at least **2 hours before** the earliest currency cutoff on `value_date`.

## 5. Mandatory Audit Evidence
Capture `trade_id`, `msg_id`, booked `execution_rate`, inbound `:36:` rate, pip variance, and front-office verification ID.
""",
        "RB-004_insufficient_funds.md": """# RB-004: Nostro Liquidity / Insufficient Funds Runbook

## 1. Break Definition & Detection
An **insufficient funds** break (`ERR_LIQ_004`) occurs when the FXDI pre-settlement funding check detects that the projected intraday balance in our Nostro settlement account for `sell_ccy` cannot cover `notional_sell` within the active settlement window.

## 2. Immediate Triage & Data Checks
1. Verify `sell_ccy`, `notional_sell`, `value_date`, and settlement method (`CLS` vs `RTGS`) from `canonical_trades` and `ssi_reference_versioned`.
2. Inspect pending inbound receivables in the same currency to confirm whether this is a **timing mismatch** (inbound funds not yet settled) or a **genuine funding deficit**.
3. Check the currency's RTGS cutoff in `currency_cutoffs_holidays` to quantify time remaining.

## 3. Resolution Procedure
- **Timing mismatch (inbound expected):** Hold release in payment queue and set an automated balance-trigger sweep; notify Treasury Cash Management of queued release priority.
- **Genuine Nostro shortfall:** Escalate immediately to **Intraday Treasury Liquidity Desk** to execute an intraday FX swap, inter-account Nostro sweep, or central bank collateralized liquidity draw.
- **Split settlement option:** For notionals above $20M, evaluate partial/tranched release only if bilateral settlement rules permit.

## 4. Escalation Matrix & Cutoff SLAs
- **Severity: CRITICAL.** Mandatory escalation to **Treasury Intraday Liquidity Lead** within **15 minutes** of `ERR_LIQ_004` alert.
- Never bypass pre-funding controls or force-release an uncovered payment instruction.

## 5. Mandatory Audit Evidence
Record `trade_id`, `sell_ccy`, `notional_sell`, shortfall amount from FXDI log, Treasury funding ticket ID, and payment release timestamp.
""",
        "RB-005_reference_data_error.md": """# RB-005: Reference-Data & Holiday Calendar Error Runbook

## 1. Break Definition & Detection
A **reference-data error** (`ERR_REF_005`) occurs when trade enrichment or settlement validation fails due to invalid or stale static reference data—most commonly a `value_date` landing on an observed local currency holiday in `currency_cutoffs_holidays`, a missing/lapsed counterparty LEI, or an unmapped BIC routing code.

## 2. Immediate Triage & Data Checks
1. Join `canonical_trades.value_date` against `currency_cutoffs_holidays` for both `buy_ccy` and `sell_ccy` to check if the value date hits a published market holiday (e.g., Fedwire Veterans Day `2026-11-11` or BOJ-NET Culture Day `2026-11-03`).
2. Verify counterparty `counterparty_lei` and `counterparty_bic` against the active GLEIF/static directory.
3. Confirm whether the booking platform (Agile Markets) used a stale holiday calendar snapshot.

## 3. Resolution Procedure
- **Value date falls on a currency holiday:** Roll `value_date` forward to the **next good business day** for both currencies (Modified Following convention) via an agreed front-office amendment and trigger fresh MT300 `AMND` generation.
- **Missing BIC/LEI mapping:** Submit an urgent Reference Data Maintenance request with authoritative GLEIF/SWIFT directory proof, refresh the effective-dated table, and replay the trade through `fx-ingest`.

## 4. Escalation Matrix & Cutoff SLAs
- Assign to **Reference Data Operations** with a **4-hour SLA** (or **1 hour** if `value_date` is T+0/T+1).
- Notify **Market Data Engineering** to patch the stale calendar feed so subsequent trades do not fail on the same date.

## 5. Mandatory Audit Evidence
Record `trade_id`, offending `rule_id` / `holiday_date` / `holiday_name`, adjusted good business `value_date`, and static-data patch ticket reference.
""",
    }

    hashes: dict[str, str] = {}
    for filename, content in docs.items():
        path = RUNBOOKS_DIR / filename
        path.write_text(content, encoding="utf-8", newline="\n")
        hashes[filename] = sha256_text(content)
    return hashes


def main() -> None:
    rng = random.Random(SEED)
    eur_rates_by_date, banks = load_public_inputs()
    trading_dates = sorted(eur_rates_by_date.keys())
    nov_dates = [d for d in trading_dates if d >= "2026-11-02"]

    ssi_rows, cutoff_rows, ssi_lookup = build_ssi_and_cutoffs(banks)

    # Plan 100 trades: indices 0..74 clean, 75..99 broken (5 per break class)
    break_plan: dict[int, str] = {}
    for offset, b_class in enumerate(BREAK_CLASSES):
        for k in range(5):
            break_plan[75 + offset * 5 + k] = b_class

    agile_trades: list[dict] = []
    swift_messages: list[dict] = []
    fxdi_logs: list[dict] = []
    stp_errors: list[dict] = []
    ops_incidents: list[dict] = []
    golden_breaks: list[dict] = []

    holiday_scenarios = [
        ("USD", "EUR", "2026-11-09", "2026-11-11", "Veterans Day"),
        ("JPY", "USD", "2026-10-30", "2026-11-03", "Culture Day"),
        ("USD", "GBP", "2026-11-24", "2026-11-26", "Thanksgiving Day"),
        ("JPY", "EUR", "2026-11-19", "2026-11-23", "Labor Thanksgiving Day"),
        ("CAD", "USD", "2026-11-09", "2026-11-11", "Remembrance Day"),
    ]
    ref_err_idx = 0

    for i in range(100):
        seq = i + 1
        trade_id = f"TRD-2026-{seq:04d}"
        agile_id = f"AGL-2026-{10000 + seq}"
        uti = f"{OUR_LEI}FX2026{seq:06d}"
        swift_ref_out = f"ROVO300{seq:05d}"
        swift_ref_in = f"CPTY300{seq:05d}"

        break_class = break_plan.get(i)
        bank = banks[i % len(banks)]
        buy_ccy, sell_ccy = PAIRS[i % len(PAIRS)]

        if break_class == "SSI mismatch":
            t_date_str = nov_dates[(i * 3) % len(nov_dates)]
        elif break_class == "reference-data error":
            h_ccy, other_ccy, t_date_str, forced_val_date, forced_h_name = holiday_scenarios[ref_err_idx]
            ref_err_idx += 1
            if (other_ccy, h_ccy) in PAIRS:
                buy_ccy, sell_ccy = other_ccy, h_ccy
            else:
                buy_ccy, sell_ccy = h_ccy, other_ccy
        elif break_class == "cutoff miss":
            t_date_str = nov_dates[(i * 2) % len(nov_dates)]
        else:
            t_date_str = trading_dates[(i * 7) % len(trading_dates)]

        t_date = date.fromisoformat(t_date_str)
        rate = cross_rate(eur_rates_by_date[t_date_str], buy_ccy, sell_ccy)

        if break_class == "insufficient funds":
            notional_buy = float(rng.choice([18_000_000, 24_000_000, 32_000_000, 40_000_000]))
        else:
            notional_buy = float(rng.choice([500_000, 1_000_000, 2_500_000, 5_000_000, 10_000_000]))

        notional_sell = round(notional_buy * rate, 2)
        product_type = "SPOT" if i % 5 != 0 else "FWD"

        if break_class == "reference-data error":
            val_date = date.fromisoformat(forced_val_date)
        elif break_class == "cutoff miss":
            val_date = t_date  # T+0 same-day settlement hitting cutoff
        else:
            val_date = add_business_days(t_date, 2 if product_type == "SPOT" else 10)

        # Trade timestamp
        if break_class == "cutoff miss":
            cutoff_h, cutoff_m, _ = map(int, CURRENCY_CUTOFFS[sell_ccy][1].split(":"))
            trade_dt_utc = datetime(
                t_date.year, t_date.month, t_date.day,
                min(cutoff_h, 23), min(cutoff_m + 18, 59), 12,
                tzinfo=timezone.utc,
            )
            if cutoff_m + 18 >= 60:
                trade_dt_utc = datetime(
                    t_date.year, t_date.month, t_date.day,
                    min(cutoff_h + 1, 23), (cutoff_m + 18) - 60, 12,
                    tzinfo=timezone.utc,
                )
        else:
            trade_dt_utc = datetime(
                t_date.year, t_date.month, t_date.day,
                rng.randint(8, 13), rng.randint(0, 55), rng.randint(0, 59),
                tzinfo=timezone.utc,
            )

        ssi_ver = 2 if val_date >= date(2026, 11, 1) else 1
        active_ssi = ssi_lookup[(bank["lei"], buy_ccy)][ssi_ver]
        expired_ssi = ssi_lookup[(bank["lei"], buy_ccy)][1]

        common_ref = make_common_ref_22c(OUR_BIC, bank["primary_bic"], rate)
        stp_status = "SETTLED" if break_class is None else "BREAK_OPEN"

        # 1. Agile Markets Trade
        agile_trades.append(
            {
                "external_agile_id": agile_id,
                "uti": uti,
                "currency_pair": f"{buy_ccy}/{sell_ccy}",
                "buy_ccy": buy_ccy,
                "sell_ccy": sell_ccy,
                "notional_buy": notional_buy,
                "notional_sell": notional_sell,
                "execution_rate": rate,
                "product_type": product_type,
                "counterparty_lei": bank["lei"],
                "counterparty_name": bank["legal_name"],
                "counterparty_bic": bank["primary_bic"],
                "trade_timestamp_utc": trade_dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "value_date": val_date.isoformat(),
                "stp_status": stp_status,
            }
        )

        # 2. SWIFT MT300 Messages (Outbound + Inbound)
        out_payload = build_mt300_payload(
            OUR_BIC, bank["primary_bic"], swift_ref_out, common_ref,
            t_date, val_date, rate, buy_ccy, notional_buy, sell_ccy, notional_sell,
            active_ssi["correspondent_bic"], uti,
        )
        in_rate = rate
        in_sell_amt = notional_sell
        in_account_bic = active_ssi["correspondent_bic"]
        match_status = "MATCHED"

        if break_class == "SSI mismatch":
            in_account_bic = expired_ssi["correspondent_bic"]
            match_status = "UNMATCHED_SSI"
        elif break_class == "confirmation mismatch":
            pip_delta = 0.0025 if sell_ccy != "JPY" else 0.35
            in_rate = round(rate + pip_delta, 4 if sell_ccy == "JPY" else 6)
            in_sell_amt = round(notional_buy * in_rate, 2)
            match_status = "UNMATCHED_ECON"

        in_payload = build_mt300_payload(
            bank["primary_bic"], OUR_BIC, swift_ref_in, common_ref,
            t_date, val_date, in_rate, buy_ccy, notional_buy, sell_ccy, in_sell_amt,
            in_account_bic, uti,
        )

        swift_messages.append(
            {
                "msg_id": f"MSG-OUT-{seq:04d}",
                "uti": uti,
                "msg_type": "MT300",
                "direction": "OUTBOUND",
                "sender_bic": OUR_BIC,
                "receiver_bic": bank["primary_bic"],
                "tag_20_ref": swift_ref_out,
                "tag_22c_common_ref": common_ref,
                "tag_57a_account_with": active_ssi["correspondent_bic"],
                "tag_36_rate": rate,
                "match_status": match_status,
                "raw_payload": out_payload,
                "received_at_utc": (trade_dt_utc + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            }
        )
        swift_messages.append(
            {
                "msg_id": f"MSG-IN-{seq:04d}",
                "uti": uti,
                "msg_type": "MT300",
                "direction": "INBOUND",
                "sender_bic": bank["primary_bic"],
                "receiver_bic": OUR_BIC,
                "tag_20_ref": swift_ref_in,
                "tag_22c_common_ref": common_ref,
                "tag_57a_account_with": in_account_bic,
                "tag_36_rate": in_rate,
                "match_status": match_status,
                "raw_payload": in_payload,
                "received_at_utc": (trade_dt_utc + timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            }
        )

        # 3. FXDI Logs
        fxdi_logs.append(
            {
                "log_id": f"FXDI-{seq:04d}-1",
                "source_ref_type": "AGILE_ID",
                "source_ref": agile_id,
                "uti": uti,
                "stage": "ENRICHMENT",
                "level": "INFO",
                "message": f"Enriched {buy_ccy}/{sell_ccy} trade for {bank['primary_bic']} using SSI {active_ssi['ssi_id']}.",
                "logged_at_utc": (trade_dt_utc + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            }
        )

        # 4. STP Break Events (25 broken trades)
        if break_class is not None:
            err_code, severity = ERROR_CODE_MAP[break_class]
            detected_dt = trade_dt_utc + timedelta(minutes=4)
            if break_class == "SSI mismatch":
                err_msg = (
                    f"Inbound MT300 {swift_ref_in} field :57A: {in_account_bic} does not match active "
                    f"v{active_ssi['version_num']} SSI {active_ssi['correspondent_bic']} ({active_ssi['ssi_id']}, "
                    f"effective {active_ssi['effective_from']})."
                )
                src_sys, src_ref = "SWIFT_MATCHER", swift_ref_in
            elif break_class == "cutoff miss":
                cal_name, cut_time = CURRENCY_CUTOFFS[sell_ccy]
                err_msg = (
                    f"Same-day {sell_ccy} payment release at {detected_dt.strftime('%H:%M:%S')} UTC breached "
                    f"{cal_name} cutoff ({cut_time} UTC) for value date {val_date.isoformat()}."
                )
                src_sys, src_ref = "FXDI_SETTLEMENT", agile_id
            elif break_class == "confirmation mismatch":
                err_msg = (
                    f"Inbound MT300 {swift_ref_in} rate :36:={in_rate} conflicts with booked Agile Markets rate "
                    f"{rate} on {buy_ccy}/{sell_ccy}; counter-amount variance {round(in_sell_amt - notional_sell, 2)} {sell_ccy}."
                )
                src_sys, src_ref = "SWIFT_MATCHER", swift_ref_in
            elif break_class == "insufficient funds":
                shortfall = round(notional_sell * 0.35, 2)
                err_msg = (
                    f"Nostro pre-funding check failed for {sell_ccy} settlement of {notional_sell:,.2f}; "
                    f"projected shortfall {shortfall:,.2f} {sell_ccy} on account {active_ssi['beneficiary_account']}."
                )
                src_sys, src_ref = "FXDI_LIQUIDITY", agile_id
            else:
                err_msg = (
                    f"Value date {val_date.isoformat()} falls on observed {h_ccy} market holiday ({forced_h_name}); "
                    f"stale calendar metadata detected in booking feed."
                )
                src_sys, src_ref = "STP_VALIDATOR", agile_id

            fxdi_logs.append(
                {
                    "log_id": f"FXDI-{seq:04d}-2",
                    "source_ref_type": "SWIFT_20" if src_sys == "SWIFT_MATCHER" else "AGILE_ID",
                    "source_ref": src_ref,
                    "uti": uti,
                    "stage": "STP_GATE",
                    "level": "ERROR",
                    "message": err_msg,
                    "logged_at_utc": detected_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                }
            )
            stp_errors.append(
                {
                    "break_id": f"BRK-2026-{seq:04d}",
                    "source_system": src_sys,
                    "source_ref": src_ref,
                    "uti": uti,
                    "error_code": err_code,
                    "break_class": break_class,
                    "severity": severity,
                    "error_message": err_msg,
                    "detected_at_utc": detected_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "resolved_at_utc": None,
                }
            )
            golden_breaks.append(
                {
                    "trade_id": trade_id,
                    "external_agile_id": agile_id,
                    "swift_ref_in": swift_ref_in,
                    "currency_pair": f"{buy_ccy}/{sell_ccy}",
                    "counterparty_bic": bank["primary_bic"],
                    "break_class": break_class,
                    "error_code": err_code,
                }
            )

            # Link 10 active open incidents (2 per break class)
            if (i - 75) % 5 < 2:
                ops_incidents.append(
                    {
                        "incident_id": f"INC-OPEN-{seq:04d}",
                        "uti": uti,
                        "break_class": break_class,
                        "currency_pair": f"{buy_ccy}/{sell_ccy}",
                        "counterparty_lei": bank["lei"],
                        "priority": "P1" if severity == "CRITICAL" else "P2",
                        "status": "OPEN",
                        "summary": f"{break_class} on {buy_ccy}/{sell_ccy} with {bank['legal_name']} ({agile_id})",
                        "root_cause_notes": err_msg,
                        "resolution_steps": "Pending analyst triage via ROVO Copilot.",
                        "created_at_utc": (detected_dt + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                        "closed_at_utc": None,
                    }
                )

    # 5. Historical Closed Incidents (30 tickets: 6 per break class) for similarity search
    hist_templates = {
        "SSI mismatch": (
            "Counterparty MT300 :57A: quoted expired correspondent BIC after quarterly SSI rollover.",
            "Verified active v2 SSI in static master, issued SWIFT MT399 to counterparty confirmations desk, received corrected MT300 AMND within 35 minutes, and auto-matched trade in STP.",
        ),
        "cutoff miss": (
            "Late trade enrichment missed currency RTGS cutoff on T+0 settlement window.",
            "Coordinated with Treasury Cash Management for bilateral value-date roll to T+1 via MT300 AMND and logged upstream FXDI queue latency incident.",
        ),
        "confirmation mismatch": (
            "Inbound MT300 :36: rate differed from Agile Markets execution blotter by 20+ pips.",
            "Verified Front-Office trade capture ticket, sent formal rate dispute to counterparty via MT395, received amended MT300 matching our booked execution rate.",
        ),
        "insufficient funds": (
            "Intraday Nostro balance fell short of high-notional sell leg prior to settlement cutoff.",
            "Escalated to Intraday Treasury Liquidity Desk; executed USD/EUR liquidity sweep into Nostro account and released queued payment 22 minutes before cutoff.",
        ),
        "reference-data error": (
            "Spot trade value date landed on local currency bank holiday due to stale booking calendar.",
            "Rolled value date to next good business day under Modified Following convention, issued MT300 AMND, and patched holiday table in Reference Data Operations.",
        ),
    }

    hist_idx = 1
    for b_class in BREAK_CLASSES:
        rc_note, res_steps = hist_templates[b_class]
        for k in range(6):
            bank = banks[k % len(banks)]
            buy_c, sell_c = PAIRS[(hist_idx + k) % len(PAIRS)]
            created = datetime(2026, 9, 5 + (hist_idx % 20), 10, 15, 0, tzinfo=timezone.utc)
            closed = created + timedelta(hours=1, minutes=40)
            ops_incidents.append(
                {
                    "incident_id": f"INC-HIST-{hist_idx:04d}",
                    "uti": None,
                    "break_class": b_class,
                    "currency_pair": f"{buy_c}/{sell_c}",
                    "counterparty_lei": bank["lei"],
                    "priority": "P1" if b_class in {"cutoff miss", "insufficient funds"} else "P2",
                    "status": "CLOSED",
                    "summary": f"Resolved {b_class} on {buy_c}/{sell_c} for {bank['legal_name']}",
                    "root_cause_notes": f"{rc_note} Counterparty BIC: {bank['primary_bic']}.",
                    "resolution_steps": res_steps,
                    "created_at_utc": created.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "closed_at_utc": closed.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                }
            )
            hist_idx += 1

    # Write all 7 frozen sources + 5 runbooks
    file_hashes = {
        "agile_markets_trades.jsonl": write_jsonl(FROZEN_DIR / "agile_markets_trades.jsonl", agile_trades),
        "swift_mt300_messages.jsonl": write_jsonl(FROZEN_DIR / "swift_mt300_messages.jsonl", swift_messages),
        "fxdi_logs.jsonl": write_jsonl(FROZEN_DIR / "fxdi_logs.jsonl", fxdi_logs),
        "stp_errors.jsonl": write_jsonl(FROZEN_DIR / "stp_errors.jsonl", stp_errors),
        "ssi_reference_versioned.csv": write_csv(
            FROZEN_DIR / "ssi_reference_versioned.csv",
            list(ssi_rows[0].keys()),
            ssi_rows,
        ),
        "currency_cutoffs_holidays.csv": write_csv(
            FROZEN_DIR / "currency_cutoffs_holidays.csv",
            list(cutoff_rows[0].keys()),
            cutoff_rows,
        ),
        "incident_tickets.jsonl": write_jsonl(FROZEN_DIR / "incident_tickets.jsonl", ops_incidents),
    }
    runbook_hashes = build_runbooks()

    manifest = {
        "seed": SEED,
        "counts": {
            "agile_markets_trades": len(agile_trades),
            "swift_mt300_messages": len(swift_messages),
            "fxdi_logs": len(fxdi_logs),
            "stp_errors": len(stp_errors),
            "ssi_reference_versioned": len(ssi_rows),
            "currency_cutoffs_holidays": len(cutoff_rows),
            "incident_tickets": len(ops_incidents),
            "runbooks": len(runbook_hashes),
        },
        "sha256_frozen": file_hashes,
        "sha256_runbooks": runbook_hashes,
        "sample_golden_breaks": golden_breaks[::5],  # 1 representative trade per break class
    }
    manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    (FROZEN_DIR / "dataset_manifest.json").write_text(manifest_text, encoding="utf-8", newline="\n")
    print(manifest_text)


if __name__ == "__main__":
    main()