# RB-001: Standing Settlement Instruction (SSI) Mismatch Runbook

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
