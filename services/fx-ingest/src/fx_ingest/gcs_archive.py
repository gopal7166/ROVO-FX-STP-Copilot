from pathlib import Path
from urllib.parse import quote

import httpx

from rovo_shared.config import settings

RAW_FEED_FILES = (
    "agile_markets_trades.jsonl",
    "swift_mt300_messages.jsonl",
    "fxdi_logs.jsonl",
    "stp_errors.jsonl",
    "ssi_reference_versioned.csv",
    "currency_cutoffs_holidays.csv",
    "incident_tickets.jsonl",
    "dataset_manifest.json",
)


def ensure_bucket(client: httpx.Client, bucket: str) -> None:
    resp = client.post(
        f"{settings.gcs_emulator_host}/storage/v1/b",
        json={"name": bucket},
    )
    if resp.status_code not in (200, 201, 409):
        resp.raise_for_status()


def upload_file(client: httpx.Client, bucket: str, object_name: str, path: Path) -> str:
    content_type = "text/markdown" if path.suffix == ".md" else (
        "text/csv" if path.suffix == ".csv" else "application/json"
    )
    encoded_name = quote(object_name, safe="")
    resp = client.post(
        f"{settings.gcs_emulator_host}/upload/storage/v1/b/{bucket}/o",
        params={"uploadType": "media", "name": object_name},
        content=path.read_bytes(),
        headers={"Content-Type": content_type},
    )
    resp.raise_for_status()
    return f"gs://{bucket}/{object_name}"


def list_archived_objects(client: httpx.Client, bucket: str) -> list[dict]:
    resp = client.get(f"{settings.gcs_emulator_host}/storage/v1/b/{bucket}/o")
    resp.raise_for_status()
    return resp.json().get("items") or []


def archive_all_raw_assets() -> dict[str, str]:
    bucket = settings.gcs_raw_bucket
    uris: dict[str, str] = {}

    with httpx.Client(timeout=30.0) as client:
        ensure_bucket(client, bucket)

        for filename in RAW_FEED_FILES:
            src = settings.frozen_data_dir / filename
            if not src.exists():
                raise FileNotFoundError(f"Missing frozen feed: {src}")
            uris[filename] = upload_file(client, bucket, f"raw/frozen/{filename}", src)

        for rb_path in sorted(settings.runbooks_dir.glob("*.md")):
            uris[rb_path.name] = upload_file(client, bucket, f"raw/runbooks/{rb_path.name}", rb_path)

        items = list_archived_objects(client, bucket)

    print(f"GCS bucket '{bucket}' verified | {len(items)} objects archived:")
    for item in sorted(items, key=lambda x: x["name"]):
        print(f"  - gs://{bucket}/{item['name']} ({item.get('size', '?')} bytes)")
    return uris


if __name__ == "__main__":
    archive_all_raw_assets()