import argparse
import csv
import json
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import date, datetime
from difflib import SequenceMatcher
from io import StringIO
from itertools import combinations
from pathlib import Path
from urllib.parse import urlsplit


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_INPUT = REPOSITORY_ROOT / "data" / "ieee_conferences.json"

EXACT = "Exact duplicate candidate"
STRONG = "Strong potential duplicate"
WEAK = "Weak similarity candidate"
COMPANION = "Likely legitimate companion event"

CLASSIFICATION_ORDER = {
    EXACT: 0,
    STRONG: 1,
    WEAK: 2,
    COMPANION: 3,
}

HIGH_SIMILARITY = 0.92
MODERATE_SIMILARITY = 0.80
LOCATION_SIMILARITY = 0.78
NEAR_DATE_DAYS = 30
MAX_TITLE_BLOCK_SIZE = 160

TITLE_STOPWORDS = {
    "a",
    "an",
    "and",
    "annual",
    "challenge",
    "challenges",
    "companion",
    "findings",
    "for",
    "ieee",
    "in",
    "international",
    "of",
    "on",
    "proceedings",
    "the",
    "to",
    "with",
}

COMPANION_MARKERS = {
    "challenge",
    "challenges",
    "companion",
    "demo",
    "demos",
    "findings",
    "workshop",
    "workshops",
}

CSV_FIELDS = (
    "classification",
    "edition_year",
    "similarity",
    "matching_signals",
    "reason",
    "record_a_row",
    "record_a_database_id",
    "record_a_source",
    "record_a_event_id",
    "record_a_title",
    "record_a_start_date",
    "record_a_end_date",
    "record_a_country",
    "record_a_city",
    "record_a_website",
    "record_b_row",
    "record_b_database_id",
    "record_b_source",
    "record_b_event_id",
    "record_b_title",
    "record_b_start_date",
    "record_b_end_date",
    "record_b_country",
    "record_b_city",
    "record_b_website",
)


def normalize_text(value):
    if not isinstance(value, str):
        return ""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.findall(r"[a-z0-9]+", normalized))


def parse_date(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def normalize_website(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = urlsplit(value.strip())
        hostname = parsed.hostname
        if parsed.scheme.lower() not in ("http", "https") or not hostname:
            return None
        port = parsed.port
        hostname = hostname.casefold()
        if hostname.startswith("www."):
            hostname = hostname[4:]
        if port is not None and not (
            (parsed.scheme.lower() == "http" and port == 80)
            or (parsed.scheme.lower() == "https" and port == 443)
        ):
            hostname = f"{hostname}:{port}"
    except ValueError:
        return None

    path = parsed.path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{hostname}{path}{query}"


def source_event_key(record):
    source = record.get("source")
    event_id = record.get("event_id")
    if source is None or event_id is None:
        return None
    source = str(source).strip().casefold()
    event_id = str(event_id).strip()
    if not source or not event_id:
        return None
    return source, event_id


def location_key(record):
    country = normalize_text(record.get("country"))
    city = normalize_text(record.get("city"))
    if not country or not city:
        return None
    return country, city


def record_info(index, record):
    if not isinstance(record, dict):
        record = {}
    start_date = parse_date(record.get("start_date"))
    end_date = parse_date(record.get("end_date"))
    comparison_source = record.get("title")
    title = normalize_text(comparison_source)
    if isinstance(comparison_source, str):
        comparison_source = re.sub(
            r"\s+\([A-Za-z0-9][A-Za-z0-9&/-]*\)\s*$",
            "",
            comparison_source,
        )
    comparison_title = normalize_text(comparison_source)
    title_years = {
        int(year)
        for year in re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", title)
    }
    year_conflict = bool(
        start_date is not None
        and title_years
        and start_date.year not in title_years
    )
    comparison_tokens = [
        token
        for token in comparison_title.split()
        if token not in TITLE_STOPWORDS
        and not (len(token) == 4 and token.isdigit())
        and not re.fullmatch(r"\d+(?:st|nd|rd|th)", token)
    ]
    core_tokens = [
        token
        for token in comparison_tokens
        if token not in COMPANION_MARKERS and token != "proceedings"
    ]
    title_tokens = title.split()
    trailing_companion_marker = any(
        token in COMPANION_MARKERS
        and index >= max(1, int(len(title_tokens) * 0.6))
        for index, token in enumerate(title_tokens)
    )
    return {
        "index": index,
        "record": record,
        "title": title,
        "comparison_tokens": comparison_tokens,
        "comparison_title": " ".join(comparison_tokens),
        "tokens": set(comparison_tokens),
        "trailing_companion_marker": trailing_companion_marker,
        "core_tokens": core_tokens,
        "title_years": sorted(title_years),
        "year_conflict": year_conflict,
        "year": start_date.year if start_date and not year_conflict else None,
        "start_date": start_date,
        "end_date": end_date,
        "website": normalize_website(record.get("website")),
        "source_event_key": source_event_key(record),
        "location": location_key(record),
    }


def candidate_pairs(records):
    by_year = defaultdict(list)
    by_source_event = defaultdict(list)
    for info in records:
        if info["year"] is not None:
            by_year[info["year"]].append(info["index"])
        if info["source_event_key"] is not None:
            by_source_event[info["source_event_key"]].append(info["index"])

    pairs = set()

    def add_block(block):
        for first, second in combinations(sorted(block), 2):
            pairs.add((first, second))

    for block in by_source_event.values():
        add_block(block)

    for indexes in by_year.values():
        exact_titles = defaultdict(list)
        websites = defaultdict(list)
        title_tokens = defaultdict(list)
        for index in indexes:
            info = records[index - 1]
            if info["title"]:
                exact_titles[info["title"]].append(index)
            if info["website"]:
                websites[info["website"]].append(index)
            for token in info["tokens"]:
                title_tokens[token].append(index)

        for block in exact_titles.values():
            add_block(block)
        for block in websites.values():
            add_block(block)
        for block in title_tokens.values():
            if len(block) <= MAX_TITLE_BLOCK_SIZE:
                add_block(block)

    return sorted(pairs)


def companion_marker_pair(first, second):
    if first["trailing_companion_marker"] == second["trailing_companion_marker"]:
        return False
    core_similarity = SequenceMatcher(
        None,
        first["core_tokens"],
        second["core_tokens"],
        autojunk=False,
    ).ratio()
    return core_similarity >= 0.90


def compare_pair(first, second):
    first_record = first["record"]
    second_record = second["record"]
    same_year = first["year"] is not None and first["year"] == second["year"]
    same_source_event = (
        first["source_event_key"] is not None
        and first["source_event_key"] == second["source_event_key"]
    )
    exact_title = (
        same_year
        and bool(first["title"])
        and first["title"] == second["title"]
    )
    similarity = None
    if first["comparison_title"] and second["comparison_title"]:
        similarity = SequenceMatcher(
            None,
            first["comparison_tokens"],
            second["comparison_tokens"],
            autojunk=False,
        ).ratio()

    same_website = (
        same_year
        and first["website"] is not None
        and first["website"] == second["website"]
    )
    same_dates = (
        first["start_date"] is not None
        and first["end_date"] is not None
        and first["start_date"] == second["start_date"]
        and first["end_date"] == second["end_date"]
    )
    same_location = (
        first["location"] is not None
        and first["location"] == second["location"]
    )
    nearby_dates = (
        first["start_date"] is not None
        and second["start_date"] is not None
        and abs((first["start_date"] - second["start_date"]).days) <= NEAR_DATE_DAYS
    )

    if not (
        same_source_event
        or exact_title
        or same_website
        or (
            same_year
            and similarity is not None
            and (
                similarity >= MODERATE_SIMILARITY
                or (
                    similarity >= LOCATION_SIMILARITY
                    and nearby_dates
                    and same_location
                )
            )
        )
    ):
        return None

    signals = []
    if same_year:
        signals.append(f"same edition year ({first['year']})")
    if same_source_event:
        signals.append("matching source/event ID")
    if exact_title:
        signals.append("exact normalized title")
    elif similarity is not None and similarity >= LOCATION_SIMILARITY:
        signals.append("similar normalized titles")
    if same_website:
        signals.append("same normalized website")
    if same_dates:
        signals.append("same start and end dates")
    if nearby_dates:
        signals.append(f"start dates within {NEAR_DATE_DAYS} days")
    if same_location:
        signals.append("matching country and city")

    if (
        exact_title
        and (same_source_event or same_website or (same_dates and same_location))
    ):
        classification = EXACT
        reason = "Exact title and edition year have corroborating identity details."
    elif same_source_event:
        classification = STRONG
        reason = "The source/event key matches; verify identity and any metadata conflict."
    elif (
        not exact_title
        and companion_marker_pair(first, second)
    ):
        classification = COMPANION
        reason = "A companion/workshop-style title marker suggests a related, distinct event."
    elif exact_title:
        classification = STRONG
        reason = "Exact title and edition year match, but further identity evidence is needed."
    elif similarity is not None and (
        similarity >= HIGH_SIMILARITY
        or (
            similarity >= LOCATION_SIMILARITY
            and nearby_dates
            and same_location
        )
    ):
        classification = STRONG
        if similarity >= HIGH_SIMILARITY:
            reason = "High title similarity in the same edition year merits manual review."
        else:
            reason = "Similar titles, nearby dates, and matching location merit manual review."
    else:
        classification = WEAK
        if same_website and (similarity is None or similarity < MODERATE_SIMILARITY):
            reason = "A website is shared, but titles appear unrelated or are not sufficiently similar."
        else:
            reason = "Similarity or shared-site evidence is insufficient to establish identity."

    return {
        "classification": classification,
        "edition_year": first["year"] if same_year else None,
        "similarity": similarity,
        "matching_signals": signals,
        "reason": reason,
        "first": first,
        "second": second,
    }


def analyze_records(source_records):
    records = [
        record_info(index, record)
        for index, record in enumerate(source_records, start=1)
    ]
    candidates = []
    for first_index, second_index in candidate_pairs(records):
        candidate = compare_pair(
            records[first_index - 1],
            records[second_index - 1],
        )
        if candidate is not None:
            candidates.append(candidate)

    candidates.sort(key=lambda item: (
        CLASSIFICATION_ORDER[item["classification"]],
        item["edition_year"] or 0,
        item["first"]["title"],
        item["second"]["title"],
        item["first"]["index"],
        item["second"]["index"],
    ))
    return {
        "record_count": len(records),
        "missing_title_count": sum(not info["title"] for info in records),
        "missing_start_date_count": sum(info["start_date"] is None for info in records),
        "title_year_conflict_count": sum(info["year_conflict"] for info in records),
        "year_conflicts": [info for info in records if info["year_conflict"]],
        "candidates": candidates,
    }


def display(value):
    if value is None or value == "":
        return "—"
    return str(value)


def database_id(record):
    return record.get("id", record.get("conference_id"))


def record_csv_values(info, prefix):
    record = info["record"]
    return {
        f"{prefix}_row": info["index"],
        f"{prefix}_database_id": display(database_id(record))
        if database_id(record) is not None else "",
        f"{prefix}_source": display(record.get("source")),
        f"{prefix}_event_id": display(record.get("event_id")),
        f"{prefix}_title": display(record.get("title")),
        f"{prefix}_start_date": display(record.get("start_date")),
        f"{prefix}_end_date": display(record.get("end_date")),
        f"{prefix}_country": display(record.get("country")),
        f"{prefix}_city": display(record.get("city")),
        f"{prefix}_website": display(record.get("website")),
    }


def render_csv(audit):
    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for candidate in audit["candidates"]:
        row = {
            "classification": candidate["classification"],
            "edition_year": display(candidate["edition_year"]),
            "similarity": (
                f"{candidate['similarity']:.3f}"
                if candidate["similarity"] is not None else ""
            ),
            "matching_signals": "; ".join(candidate["matching_signals"]),
            "reason": candidate["reason"],
        }
        row.update(record_csv_values(candidate["first"], "record_a"))
        row.update(record_csv_values(candidate["second"], "record_b"))
        writer.writerow(row)
    return output.getvalue()


def render_report(audit, input_name):
    counts = {
        classification: sum(
            candidate["classification"] == classification
            for candidate in audit["candidates"]
        )
        for classification in CLASSIFICATION_ORDER
    }
    lines = [
        "Conference Duplicate Review",
        f"Input: {input_name}",
        f"Records inspected: {audit['record_count']}",
        f"Records missing a usable title: {audit['missing_title_count']}",
        f"Records missing a valid start date: {audit['missing_start_date_count']}",
        f"Records with title-year/start-date conflict: {audit['title_year_conflict_count']}",
        "",
        "Candidate summary:",
    ]
    for classification, count in counts.items():
        lines.append(f"  {classification}: {count}")
    lines.extend([
        "",
        "Edition-year conflicts (not title-based duplicate candidates):",
    ])
    if not audit["year_conflicts"]:
        lines.append("  None.")
    for info in audit["year_conflicts"]:
        record = info["record"]
        lines.append(
            f"  Local row {info['index']}; event ID {display(record.get('event_id'))}; "
            f"start date {display(record.get('start_date'))}; "
            f"title year(s) {', '.join(map(str, info['title_years']))}; "
            f"title: {display(record.get('title'))}"
        )
    lines.extend([
        "",
        "Method: candidates are grouped by start-date year for title and website checks.",
        "Title similarity uses token-sequence SequenceMatcher after removing years, edition ordinals,",
        "generic terms, and a final parenthetical acronym.",
        "Thresholds: strong title similarity >= 0.92; moderate >= 0.80;",
        f"similarity >= {LOCATION_SIMILARITY} with matching city/country and dates "
        f"within {NEAR_DATE_DAYS} days is also strong.",
        "Exact candidates require exact normalized title and edition year plus a matching key,",
        "normalized website, or identical dates with matching city/country.",
        "Exact title/year without corroboration is strong; matching source/event keys are strong.",
        "Weak candidates use moderate similarity or a shared website in the same year.",
        "A trailing companion marker with a matching title core is classified separately.",
        "Fuzzy retrieval uses shared distinctive-token blocks; blocks over "
        f"{MAX_TITLE_BLOCK_SIZE} records are skipped to limit noisy comparisons.",
        "Website matching ignores scheme, leading www., and trailing slash; URLs were not contacted.",
        "Different years are not title-based duplicate candidates. Different event IDs alone are not a signal.",
        "Candidates are review leads only; no records were changed or merged.",
        "",
        "Candidate details:",
    ])

    if not audit["candidates"]:
        lines.append("  No candidates found.")

    for index, candidate in enumerate(audit["candidates"], start=1):
        similarity = (
            f"{candidate['similarity']:.3f}"
            if candidate["similarity"] is not None else "unavailable"
        )
        lines.extend([
            "",
            f"{index}. {candidate['classification']} "
            f"(edition year: {display(candidate['edition_year'])}, similarity: {similarity})",
            f"   Reason: {candidate['reason']}",
            f"   Matching signals: {', '.join(candidate['matching_signals']) or 'none'}",
        ])
        for label, info in (("A", candidate["first"]), ("B", candidate["second"])):
            record = info["record"]
            lines.extend([
                f"   Record {label}: local row {info['index']}; "
                f"database ID: {display(database_id(record))}; "
                f"source: {display(record.get('source'))}; "
                f"event ID: {display(record.get('event_id'))}",
                f"     Title: {display(record.get('title'))}",
                f"     Dates: {display(record.get('start_date'))} to "
                f"{display(record.get('end_date'))}",
                f"     Location: {display(record.get('city'))}, "
                f"{display(record.get('country'))}",
                f"     Website: {display(record.get('website'))}",
            ])

    return "\n".join(lines) + "\n"


def validate_output_paths(input_path, output_path=None, csv_path=None):
    resolved_input = Path(input_path).resolve()
    resolved_outputs = [
        Path(path).resolve()
        for path in (output_path, csv_path)
        if path is not None
    ]
    if resolved_input in resolved_outputs:
        raise ValueError("Report output paths must not overwrite the input dataset")
    if len(set(resolved_outputs)) != len(resolved_outputs):
        raise ValueError("Text report and CSV output paths must be different")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Read-only duplicate-candidate review for conference JSON."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT,
        help="Conference JSON file (defaults to the local IEEE import dataset).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional path for the human-readable report.",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        help="Optional path for candidate details in CSV format.",
    )
    args = parser.parse_args(argv)
    validate_output_paths(args.input, args.output, args.csv)
    input_path = args.input.resolve()

    with input_path.open("r", encoding="utf-8") as source_file:
        source_records = json.load(source_file)
    if not isinstance(source_records, list):
        raise ValueError("Input JSON must contain a list of conference records")

    audit = analyze_records(source_records)
    report = render_report(audit, input_path.name)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    print(report, end="")

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
    if args.csv:
        args.csv.parent.mkdir(parents=True, exist_ok=True)
        args.csv.write_text(render_csv(audit), encoding="utf-8", newline="")


if __name__ == "__main__":
    main()
