# RB-005: Reference-Data & Holiday Calendar Error Runbook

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
