# RB-002: Currency Settlement Cutoff Miss Runbook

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
