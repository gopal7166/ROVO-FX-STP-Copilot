# RB-004: Nostro Liquidity / Insufficient Funds Runbook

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
