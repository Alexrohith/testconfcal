import argparse
import json
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import func, literal_column, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.database import engine
from app.models.conference import Conference


BASE_DIR = Path(__file__).resolve().parents[2]
DATA_FILE = BASE_DIR / "data" / "ieee_conferences.json"
SOURCE = "IEEE"

SOURCE_FIELDS = (
    "title",
    "start_date",
    "end_date",
    "paper_deadline",
    "city",
    "region",
    "country",
    "venue",
    "scope",
    "about",
    "format",
    "is_virtual",
    "website",
    "event_contact",
    "ieee_region",
    "ieee_detail_url",
    "last_verified",
)

REQUIRED_FIELDS = ("title", "start_date", "end_date")
OPTIONAL_TEXT_FIELDS = (
    "city",
    "region",
    "country",
    "venue",
    "scope",
    "about",
    "format",
    "website",
    "event_contact",
    "ieee_region",
    "ieee_detail_url",
)
OPTIONAL_NULLABLE_FIELDS = ("paper_deadline", "is_virtual")
PRESERVABLE_FIELDS = OPTIONAL_TEXT_FIELDS + OPTIONAL_NULLABLE_FIELDS
MATERIAL_FIELDS = REQUIRED_FIELDS + PRESERVABLE_FIELDS
DATE_FIELDS = ("start_date", "end_date", "paper_deadline", "last_verified")


def parse_iso_date(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        return None

    normalized = value.strip()
    try:
        parsed = date.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == normalized else None


def website_is_valid(value):
    if not isinstance(value, str) or any(character.isspace() for character in value):
        return False

    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        if (
            parsed.scheme.lower() not in ("http", "https")
            or not parsed.netloc
            or not hostname
        ):
            return False
        parsed.port
        hostname.encode("idna")
    except (UnicodeError, ValueError):
        return False
    return True


def validate_conference(conference):
    if not isinstance(conference, dict):
        return [("record", "must be an object")]

    issues = []
    event_id = conference.get("event_id")
    if (
        isinstance(event_id, bool)
        or not isinstance(event_id, (int, str))
        or (isinstance(event_id, str) and not event_id.strip())
    ):
        issues.append(("event_id", "is required"))

    title = conference.get("title")
    if not isinstance(title, str) or not title.strip():
        issues.append(("title", "is required and must not be blank"))

    parsed_dates = {}
    for field in ("start_date", "end_date"):
        value = conference.get(field)
        parsed = parse_iso_date(value)
        if parsed is None:
            if value is None or (isinstance(value, str) and not value.strip()):
                issues.append((field, "is required"))
            else:
                issues.append((field, "must be a valid ISO date in YYYY-MM-DD format"))
        else:
            parsed_dates[field] = parsed

    for field in ("paper_deadline", "last_verified"):
        value = conference.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if parse_iso_date(value) is None:
            issues.append((field, "must be a valid ISO date in YYYY-MM-DD format"))

    if (
        "start_date" in parsed_dates
        and "end_date" in parsed_dates
        and parsed_dates["start_date"] > parsed_dates["end_date"]
    ):
        issues.append(("end_date", "must be on or after start_date"))

    website = conference.get("website")
    if website is not None and not (
        isinstance(website, str) and not website.strip()
    ):
        if not website_is_valid(website):
            issues.append((
                "website",
                "must be an absolute HTTP or HTTPS URL with a valid host and port",
            ))

    return issues


def validate_records(conferences):
    rejected_records = 0
    for conference in conferences:
        issues = validate_conference(conference)
        if not issues:
            continue

        rejected_records += 1
        if isinstance(conference, dict):
            event_id = conference.get("event_id")
        else:
            event_id = None
        event_label = event_id if event_id is not None else "<unavailable>"
        for field, reason in issues:
            print(
                f"Rejected conference event_id={event_label} "
                f"field={field}: {reason}"
            )
    return rejected_records


def upsert_statement(values, dialect_name):
    table = Conference.__table__
    if dialect_name == "postgresql":
        insert = postgresql_insert
    elif dialect_name == "sqlite":
        insert = sqlite_insert
    else:
        raise ValueError(f"Unsupported database dialect for conference upsert: {dialect_name}")

    statement = insert(table).values(**values)
    excluded = statement.excluded
    assignments = {}
    material_changes = []

    for field in REQUIRED_FIELDS:
        incoming = excluded[field]
        assignments[field] = incoming
        material_changes.append(table.c[field].is_distinct_from(incoming))

    for field in OPTIONAL_TEXT_FIELDS:
        incoming = func.coalesce(
            func.nullif(func.trim(excluded[field]), ""),
            table.c[field],
        )
        assignments[field] = incoming
        material_changes.append(table.c[field].is_distinct_from(incoming))

    for field in OPTIONAL_NULLABLE_FIELDS:
        incoming = func.coalesce(excluded[field], table.c[field])
        assignments[field] = incoming
        material_changes.append(table.c[field].is_distinct_from(incoming))

    assignments["last_verified"] = excluded.last_verified
    assignments["updated_at"] = (
        func.timezone("UTC", func.current_timestamp())
        if dialect_name == "postgresql"
        else func.current_timestamp()
    )

    statement = statement.on_conflict_do_update(
        index_elements=[table.c.source, table.c.event_id],
        set_=assignments,
        where=or_(*material_changes),
    )
    if dialect_name == "postgresql":
        return statement.returning(
            table.c.id,
            literal_column("(xmax = 0)").label("inserted"),
        )
    return statement.returning(table.c.id)


def record_values(conference):
    values = {
        field: conference.get(field)
        for field in SOURCE_FIELDS
    }
    values["is_virtual"] = conference.get("is_virtual", False)

    for field in PRESERVABLE_FIELDS:
        value = values[field]
        if isinstance(value, str) and not value.strip():
            values[field] = None

    for field in DATE_FIELDS:
        value = values[field]
        if isinstance(value, str):
            value = value.strip()
            values[field] = date.fromisoformat(value) if value else None

    values["source"] = SOURCE
    values["event_id"] = conference["event_id"]
    return values


def load_categories(conn):
    result = conn.execute(text("SELECT id, name FROM categories"))
    return {row.name: row.id for row in result}


def load_existing(conn):
    columns = ", ".join(SOURCE_FIELDS)
    result = conn.execute(
        text(f"SELECT event_id, {columns} FROM conferences WHERE source = :source"),
        {"source": SOURCE},
    )
    conferences = {row.event_id: row._mapping for row in result}

    result = conn.execute(text("""
        SELECT c.event_id, cc.category_id
        FROM conference_categories AS cc
        JOIN conferences AS c ON c.id = cc.conference_id
        WHERE c.source = :source
    """), {"source": SOURCE})
    category_links = {}
    for row in result:
        category_links.setdefault(row.event_id, set()).add(row.category_id)

    return conferences, category_links


def values_differ(existing, values):
    for field in MATERIAL_FIELDS:
        current = existing[field]
        expected = values[field]
        if field in PRESERVABLE_FIELDS and expected is None:
            expected = current
        if hasattr(current, "isoformat") and isinstance(expected, str):
            current = current.isoformat()
        elif hasattr(expected, "isoformat") and isinstance(current, str):
            expected = expected.isoformat()
        if current != expected:
            return True
    return False


def update_verification_date(conn, values):
    table = Conference.__table__
    conn.execute(
        update(table)
        .where(
            table.c.source == values["source"],
            table.c.event_id == values["event_id"],
            table.c.last_verified.is_distinct_from(values["last_verified"]),
        )
        .values(last_verified=values["last_verified"])
    )


def report(stats, source_count, dry_run, failed=False):
    if failed:
        heading = "SYNC FAILED"
    else:
        heading = "SYNC DRY RUN" if dry_run else "SYNC COMPLETE"
    print(f"\n{heading}")
    print(f"Source records: {source_count}")
    print(f"Inserted: {stats['inserted']}")
    print(f"Updated: {stats['updated']}")
    print(f"Unchanged: {stats['unchanged']}")
    print(f"Category links added: {stats['category_links_added']}")
    print(f"Errors: {stats['errors']}")
    if dry_run:
        print("No database changes were made.")


def sync(conferences, dry_run=False, stats_out=None):
    stats = {
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "category_links_added": 0,
        "errors": 0,
    }
    current_event_id = None

    rejected_records = validate_records(conferences)
    if rejected_records:
        stats["errors"] = rejected_records
        print(
            f"\nRejected {rejected_records} conference record(s); "
            "no database writes were attempted."
        )
        report(stats, len(conferences), dry_run, failed=True)
        if stats_out is not None:
            stats_out.update(stats)
        return 1

    try:
        connection = engine.connect() if dry_run else engine.begin()
        with connection as conn:
            category_map = load_categories(conn)
            existing = {}
            existing_links = {}
            if dry_run:
                existing, existing_links = load_existing(conn)

            for conference in conferences:
                current_event_id = conference.get("event_id")
                values = record_values(conference)

                if dry_run:
                    previous = existing.get(current_event_id)
                    if previous is None:
                        stats["inserted"] += 1
                    elif values_differ(previous, values):
                        stats["updated"] += 1
                    else:
                        stats["unchanged"] += 1
                    conference_id = None
                else:
                    existing_id = None
                    if conn.dialect.name == "sqlite":
                        existing_id = conn.execute(
                            select(Conference.id).where(
                                Conference.source == values["source"],
                                Conference.event_id == current_event_id,
                            )
                        ).scalar_one_or_none()

                    result = conn.execute(
                        upsert_statement(values, conn.dialect.name)
                    ).first()
                    if result is None:
                        update_verification_date(conn, values)
                        stats["unchanged"] += 1
                        conference_id = conn.execute(text("""
                            SELECT id FROM conferences
                            WHERE source = :source AND event_id = :event_id
                        """), values).scalar_one()
                    elif conn.dialect.name == "postgresql" and result.inserted:
                        stats["inserted"] += 1
                        conference_id = result.id
                    elif conn.dialect.name == "sqlite" and existing_id is None:
                        stats["inserted"] += 1
                        conference_id = result.id
                    else:
                        stats["updated"] += 1
                        conference_id = result.id

                for category_name in dict.fromkeys(conference.get("categories", [])):
                    category_id = category_map.get(category_name)
                    if category_id is None:
                        print(
                            f"WARNING: Unknown category '{category_name}' "
                            f"for event {current_event_id}"
                        )
                        continue

                    if dry_run:
                        if category_id not in existing_links.get(current_event_id, set()):
                            stats["category_links_added"] += 1
                    else:
                        result = conn.execute(text("""
                            INSERT INTO conference_categories (conference_id, category_id)
                            VALUES (:conference_id, :category_id)
                            ON CONFLICT (conference_id, category_id) DO NOTHING
                        """), {
                            "conference_id": conference_id,
                            "category_id": category_id,
                        })
                        stats["category_links_added"] += result.rowcount

        report(stats, len(conferences), dry_run)
        if stats_out is not None:
            stats_out.update(stats)
        return 0
    except Exception as exc:
        for key in ("inserted", "updated", "unchanged", "category_links_added"):
            stats[key] = 0
        stats["errors"] = 1
        print("\nAll database writes were rolled back.")
        print(f"Error category: {type(exc).__name__}")
        report(stats, len(conferences), dry_run, failed=True)
        if stats_out is not None:
            stats_out.update(stats)
        return 1


def main():
    parser = argparse.ArgumentParser(description="Sync IEEE conferences into the database.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compare source data without modifying the database.",
    )
    args = parser.parse_args()

    print(f"Loading source data from {DATA_FILE}")
    try:
        with DATA_FILE.open("r", encoding="utf-8") as data_file:
            conferences = json.load(data_file)
        if not isinstance(conferences, list):
            raise ValueError("Source JSON must contain a list of conferences")
    except Exception as exc:
        print(f"Unable to load source data: error_category={type(exc).__name__}")
        print("Errors: 1")
        return 1

    print(f"Loaded {len(conferences)} conferences")
    return sync(conferences, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())