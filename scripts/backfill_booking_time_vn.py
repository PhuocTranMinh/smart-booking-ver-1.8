"""Add a sortable Vietnam creation time to existing booking documents."""
import argparse
from datetime import datetime, timedelta, timezone

from google.cloud import firestore
from google.oauth2 import service_account


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--credentials", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    credentials = service_account.Credentials.from_service_account_file(args.credentials)
    client = firestore.Client(project=args.project, credentials=credentials)
    zone = timezone(timedelta(hours=7))
    changed = 0
    skipped = 0
    for doc in client.collection("bookings").select(["created", "created_vn"]).stream(timeout=30):
        data = doc.to_dict()
        created = data.get("created")
        try:
            if not isinstance(created, datetime):
                created = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            local = created.astimezone(zone).isoformat(timespec="microseconds")
        except (TypeError, ValueError, OverflowError):
            skipped += 1
            continue
        if local != data.get("created_vn"):
            if args.apply:
                doc.reference.update({"created_vn": local})
            changed += 1
    print(f"apply={args.apply}, changed={changed}, missing/invalid creation time={skipped}")


if __name__ == "__main__":
    main()
