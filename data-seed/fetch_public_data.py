import hashlib
import json
from pathlib import Path

import httpx

FROZEN_DIR = Path(__file__).parent / "frozen"
DATE_FROM = "2026-10-01"
DATE_TO = "2026-11-30"
BASE_CCY = "EUR"
QUOTES = ["USD", "GBP", "JPY", "CHF", "CAD", "AUD"]

# Pinned institutional FX counterparties (LEI -> preferred head-office BIC fallback)
PINNED_BANKS: dict[str, str] = {
    "7H6GLXDRUGQFU57RNE97": "CHASUS33XXX",  # JPMorgan Chase Bank, N.A.
    "G5GSEF7VJP5I7OUK5573": "BARCGB22XXX",  # Barclays Bank PLC
    "7LTWFZYICNSX8D621K86": "DEUTDEFFXXX",  # Deutsche Bank AG
    "E57ODZWZ7FF32TWEFA76": "CITIUS33XXX",  # Citibank, N.A.
    "MP6I5ZYZBEU3UXPYFY54": "MIDLGB22XXX",  # HSBC Bank PLC
    "BFM8T61CT2L1QCEMIK50": "UBSWCHZH80A",  # UBS AG
}


def write_frozen_json(path: Path, payload: object) -> str:
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fetch_fx_rates(client: httpx.Client) -> list[dict]:
    resp = client.get(
        "https://api.frankfurter.dev/v2/rates",
        params={
            "from": DATE_FROM,
            "to": DATE_TO,
            "base": BASE_CCY,
            "quotes": ",".join(QUOTES),
            "providers": "ecb",
        },
    )
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"Unexpected Frankfurter response: {rows!r}")

    normalized = [
        {
            "date": row["date"],
            "base": row["base"],
            "quote": row["quote"],
            "rate": row["rate"],
        }
        for row in rows
        if DATE_FROM <= row["date"] <= DATE_TO
    ]
    normalized.sort(key=lambda r: (r["date"], r["quote"]))
    return normalized


def fetch_counterparties(client: httpx.Client) -> list[dict]:
    resp = client.get(
        "https://api.gleif.org/api/v1/lei-records",
        params={
            "filter[lei]": ",".join(PINNED_BANKS.keys()),
            "page[size]": 20,
        },
        headers={"Accept": "application/vnd.api+json"},
    )
    resp.raise_for_status()
    items = resp.json().get("data", [])
    if len(items) != len(PINNED_BANKS):
        raise RuntimeError(
            f"Expected {len(PINNED_BANKS)} GLEIF records, got {len(items)}"
        )

    counterparties = []
    for item in items:
        attrs = item["attributes"]
        entity = attrs["entity"]
        lei = attrs["lei"]
        raw_bics = attrs.get("bic") or []
        bics = sorted(raw_bics) if isinstance(raw_bics, list) else [str(raw_bics)]
        preferred = PINNED_BANKS[lei]
        primary_bic = preferred if preferred in bics else (bics[0] if bics else preferred)

        counterparties.append(
            {
                "lei": lei,
                "legal_name": entity["legalName"]["name"],
                "country": entity["legalAddress"]["country"],
                "status": entity["status"],
                "primary_bic": primary_bic,
                "gleif_bics_count": len(bics),
            }
        )

    counterparties.sort(key=lambda c: c["lei"])
    return counterparties


def main() -> None:
    FROZEN_DIR.mkdir(parents=True, exist_ok=True)

    with httpx.Client(
        timeout=30.0,
        follow_redirects=True,
        headers={"User-Agent": "rovo-fx-stp-copilot/0.1"},
    ) as client:
        fx_rates = fetch_fx_rates(client)
        counterparties = fetch_counterparties(client)

    rates_path = FROZEN_DIR / "public_fx_rates.json"
    banks_path = FROZEN_DIR / "public_counterparties.json"
    manifest_path = FROZEN_DIR / "public_manifest.json"

    rates_sha = write_frozen_json(rates_path, fx_rates)
    banks_sha = write_frozen_json(banks_path, counterparties)

    dates = sorted({r["date"] for r in fx_rates})
    manifest = {
        "fx_rates": {
            "provider": "ecb",
            "base": BASE_CCY,
            "quotes": QUOTES,
            "date_range": [dates[0], dates[-1]],
            "trading_days": len(dates),
            "row_count": len(fx_rates),
            "sha256": rates_sha,
        },
        "counterparties": {
            "source": "gleif-api-v1",
            "row_count": len(counterparties),
            "sha256": banks_sha,
            "banks": [
                {"lei": c["lei"], "name": c["legal_name"], "bic": c["primary_bic"]}
                for c in counterparties
            ],
        },
    }
    write_frozen_json(manifest_path, manifest)

    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()