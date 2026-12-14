# RB-003: Trade Confirmation Mismatch Runbook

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
