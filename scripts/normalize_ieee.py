
import json
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit


# ============================================================
# CONFIG
# ============================================================

SEARCH_FILE = Path("data/ieee_upcoming.json")
DETAIL_DIR = Path("data/ieee_details")

OUTPUT_FILE = Path(
    "data/ieee_conferences.json"
)


# ============================================================
# HELPERS
# ============================================================

def clean_string(value):
    if value is None:
        return ""

    return " ".join(str(value).split()).strip()


def split_keywords(value):
    if not value:
        return []

    return [
        clean_string(item)
        for item in str(value).split(",")
        if clean_string(item)
    ]


def split_semicolon(value):
    if not value:
        return []

    return [
        clean_string(item)
        for item in str(value).split(";")
        if clean_string(item)
    ]


# ============================================================
# URL NORMALIZATION
# ============================================================

PLACEHOLDER_URLS = {
    "under development",
    "under construction",
    "not available",
    "not yet available",
    "not operational yet",
    "coming soon",
    "tba",
    "n/a",
    "na",
    "none",
    "null",
}


def is_valid_http_url(value):
    """
    Validate an absolute HTTP/HTTPS URL.
    """

    if not isinstance(value, str):
        return False

    value = value.strip()

    if not value or any(c.isspace() for c in value):
        return False

    try:
        parsed = urlsplit(value)

        if parsed.scheme.lower() not in ("http", "https"):
            return False

        if not parsed.netloc or not parsed.hostname:
            return False

        parsed.port
        parsed.hostname.encode("idna")

        return True

    except (ValueError, UnicodeError, AttributeError):
        return False


def normalize_url(value):
    """
    Normalize IEEE conference URLs.

    - Preserve valid HTTP/HTTPS URLs.
    - Add HTTPS to legitimate scheme-less URLs.
    - Remove recognized explanatory suffixes.
    - Reject malformed URLs and placeholders.
    """

    if value is None or not isinstance(value, str):
        return None

    value = value.strip()

    if not value:
        return None

    placeholders = {
        "under development",
        "under construction",
        "not available",
        "not yet available",
        "not operational yet",
        "coming soon",
        "tba",
        "n/a",
        "na",
        "none",
        "null",
    }

    if value.lower() in placeholders:
        return None

    # Remove only recognized explanatory suffixes.
    suffixes = (
        " (under construction)",
        " (not operational yet)",
        " (under development)",
    )

    for suffix in suffixes:
        if value.lower().endswith(suffix):
            value = value[:-len(suffix)].strip()
            break

    # Reject remaining whitespace instead of guessing.
    if any(character.isspace() for character in value):
        return None

    # Already has a scheme: validate without rewriting.
    if "://" in value:
        return value if is_valid_http_url(value) else None

    # Reject protocol-relative URLs and other malformed schemes.
    if value.startswith("//") or ":" in value.split("/")[0]:
        return None

    # Add HTTPS to scheme-less domains.
    candidate = "https://" + value

    if is_valid_http_url(candidate):
        return candidate

    return None

    """
    Normalize IEEE conference website URLs.

    - Preserve valid HTTP/HTTPS URLs.
    - Convert empty and invalid URLs to None.
    - Reject placeholder URLs.
    - Remove only recognized explanatory suffixes
      when the remaining URL is independently valid.
    - Never blindly truncate malformed URLs.
    """

    if value is None:
        return None

    if not isinstance(value, str):
        return None

    value = value.strip()

    if not value:
        return None

    if value.lower() in PLACEHOLDER_URLS:
        return None

    # Reject obvious placeholder values.
    if any(
        placeholder in value.lower()
        for placeholder in (
            "under development",
            "under construction",
            "not operational",
            "coming soon",
        )
    ):
        # Allow a recognized explanatory suffix to be
        # evaluated below instead of rejecting immediately.
        pass

    # First, accept the complete value if valid.
    if is_valid_http_url(value):
        return value

    # Some IEEE records append explanatory notes.
    # Strip only these known suffixes.
    known_suffixes = (
        " (under construction)",
        " (not operational yet)",
        " (under development)",
    )

    for suffix in known_suffixes:

        if value.lower().endswith(suffix):

            candidate = value[:-len(suffix)].strip()

            if is_valid_http_url(candidate):
                return candidate

    # Do not guess or truncate malformed URLs.
    return None


def normalize_date(value):
    value = clean_string(value)

    if not value:
        return None

    return value


def normalize_bool(value):
    value = clean_string(value).upper()

    if value == "Y":
        return True

    if value == "N":
        return False

    return None


# ============================================================
# NORMALIZE ONE CONFERENCE
# ============================================================

def normalize_conference(search_record, detail_response):

    entity = detail_response.get("entity", {})

    detail = entity.get("eventDetail")

    if not detail:
        return None

    location = detail.get("location") or {}

    event_id = detail.get(
        "eventId",
        search_record.get("eventId")
    )

    # Categories came from our multi-category search
    categories = search_record.get(
        "matched_categories",
        []
    )

    conference = {
        # ----------------------------------------------------
        # Identity
        # ----------------------------------------------------

        "source": "IEEE",

        "event_id": event_id,

        "title": clean_string(
            detail.get("eventTitle")
            or search_record.get("eventTitle")
        ),

        # ----------------------------------------------------
        # Categories
        # ----------------------------------------------------

        "categories": categories,

        # ----------------------------------------------------
        # Dates
        # ----------------------------------------------------

        "start_date": normalize_date(
            detail.get("startDate")
        ),

        "end_date": normalize_date(
            detail.get("endDate")
        ),

        "paper_deadline": normalize_date(
            detail.get("callForPapers")
        ),

        # ----------------------------------------------------
        # Location
        # ----------------------------------------------------

        "city": clean_string(
            location.get("city")
        ),

        "region": clean_string(
            location.get("region")
        ),

        "country": clean_string(
            location.get("country")
        ),

        "venue": clean_string(
            detail.get("venues")
        ),

        # ----------------------------------------------------
        # Description
        # ----------------------------------------------------

        "scope": clean_string(
            detail.get("scope")
        ),

        "about": clean_string(
            detail.get("about")
        ),

        # ----------------------------------------------------
        # Topics
        # ----------------------------------------------------

        "keywords": split_keywords(
            detail.get("keywords")
        ),

        # ----------------------------------------------------
        # Sponsors
        # ----------------------------------------------------

        "sponsors": split_semicolon(
            detail.get("sponsors")
        ),

        # ----------------------------------------------------
        # Format
        # ----------------------------------------------------

        "format": clean_string(
            detail.get("eventFormat")
        ).lower(),

        "is_virtual": normalize_bool(
            detail.get("isvirtual")
        ),

        # ----------------------------------------------------
        # External information
        # ----------------------------------------------------

        "website": normalize_url(
            detail.get("url")
        ),

        "event_contact": clean_string(
            detail.get("eventContact")
        ),

        # ----------------------------------------------------
        # IEEE metadata
        # ----------------------------------------------------

        "ieee_region": clean_string(
            detail.get("region")
        ),

        "sponsor_types": split_semicolon(
            detail.get("sponsorTypes")
        ),

        # ----------------------------------------------------
        # Source tracking
        # ----------------------------------------------------

        "ieee_detail_url": (
            "https://conference-api.ieee.org/"
            f"conf/details?id={event_id}"
        ),

        "last_verified": date.today().isoformat(),
    }

    return conference


# ============================================================
# VALIDATION
# ============================================================

def validate_conferences(conferences):

    event_ids = set()

    duplicate_ids = []
    missing_titles = []
    invalid_start_dates = []
    invalid_end_dates = []
    missing_dates = []
    invalid_date_ranges = []

    def parsed_iso_date(value):
        if not isinstance(value, str):
            return None

        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            return None

        return parsed if parsed.isoformat() == value else None

    for conference in conferences:

        event_id = conference.get("event_id")

        # -----------------------------------------------
        # Duplicate ID
        # -----------------------------------------------

        if event_id in event_ids:
            duplicate_ids.append(event_id)

        event_ids.add(event_id)

        # -----------------------------------------------
        # Title
        # -----------------------------------------------

        if not conference.get("title"):
            missing_titles.append(event_id)

        # -----------------------------------------------
        # Start date
        # -----------------------------------------------

        start_date = conference.get("start_date")

        parsed_start_date = parsed_iso_date(start_date)

        if parsed_start_date is None:
            invalid_start_dates.append(event_id)

        # -----------------------------------------------
        # End date
        # -----------------------------------------------

        end_date = conference.get("end_date")

        parsed_end_date = parsed_iso_date(end_date)

        if parsed_end_date is None:
            invalid_end_dates.append(event_id)

        # -----------------------------------------------
        # Both dates
        # -----------------------------------------------

        if not start_date or not end_date:
            missing_dates.append(event_id)

        if (
            parsed_start_date is not None
            and parsed_end_date is not None
            and parsed_start_date > parsed_end_date
        ):
            invalid_date_ranges.append(event_id)

    return {
        "duplicate_ids": duplicate_ids,
        "missing_titles": missing_titles,
        "invalid_start_dates": invalid_start_dates,
        "invalid_end_dates": invalid_end_dates,
        "missing_dates": missing_dates,
        "invalid_date_ranges": invalid_date_ranges,
    }


# ============================================================
# MAIN
# ============================================================

def main():

    print("=" * 80)
    print("IEEE CONFERENCE NORMALIZATION")
    print("=" * 80)

    # --------------------------------------------------------
    # Load upcoming search records
    # --------------------------------------------------------

    with open(
        SEARCH_FILE,
        "r",
        encoding="utf-8"
    ) as f:

        search_records = json.load(f)

    print(
        f"\nSearch records: "
        f"{len(search_records)}"
    )

    # --------------------------------------------------------
    # Normalize
    # --------------------------------------------------------

    normalized = []

    missing_details = []
    invalid_details = []

    for index, search_record in enumerate(
        search_records,
        start=1
    ):

        event_id = search_record.get("eventId")

        detail_file = (
            DETAIL_DIR /
            f"{event_id}.json"
        )

        # ----------------------------------------------------
        # Detail missing
        # ----------------------------------------------------

        if not detail_file.exists():

            missing_details.append(event_id)

            print(
                f"[{index}/{len(search_records)}] "
                f"MISSING: {event_id}"
            )

            continue

        # ----------------------------------------------------
        # Read detail
        # ----------------------------------------------------

        try:

            with open(
                detail_file,
                "r",
                encoding="utf-8"
            ) as f:

                detail_response = json.load(f)

        except Exception as e:

            invalid_details.append({
                "event_id": event_id,
                "error": str(e),
            })

            continue

        # ----------------------------------------------------
        # Normalize
        # ----------------------------------------------------

        conference = normalize_conference(
            search_record,
            detail_response
        )

        if conference is None:

            invalid_details.append({
                "event_id": event_id,
                "error": "eventDetail missing",
            })

            continue

        normalized.append(conference)

    # --------------------------------------------------------
    # Validate
    # --------------------------------------------------------

    validation = validate_conferences(
        normalized
    )

    # --------------------------------------------------------
    # Website summary
    # --------------------------------------------------------

    valid_websites = sum(
        1
        for conference in normalized
        if conference.get("website") is not None
    )

    missing_websites = len(normalized) - valid_websites

    print("\nWEBSITE NORMALIZATION")
    print("-" * 80)
    print(f"Valid websites       : {valid_websites}")
    print(f"Missing/invalid URLs : {missing_websites}")

    # --------------------------------------------------------
    # Save normalized dataset
    # --------------------------------------------------------

    OUTPUT_FILE.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    with open(
        OUTPUT_FILE,
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            normalized,
            f,
            indent=2,
            ensure_ascii=False
        )

    # ========================================================
    # SUMMARY
    # ========================================================

    print("\n")
    print("=" * 80)
    print("NORMALIZATION COMPLETE")
    print("=" * 80)

    print(
        f"\nInput records       : "
        f"{len(search_records)}"
    )

    print(
        f"Normalized records  : "
        f"{len(normalized)}"
    )

    print(
        f"Missing details     : "
        f"{len(missing_details)}"
    )

    print(
        f"Invalid details     : "
        f"{len(invalid_details)}"
    )

    print("\n")
    print("=" * 80)
    print("VALIDATION")
    print("=" * 80)

    print(
        f"\nDuplicate event IDs : "
        f"{len(validation['duplicate_ids'])}"
    )

    print(
        f"Missing titles      : "
        f"{len(validation['missing_titles'])}"
    )

    print(
        f"Invalid start dates : "
        f"{len(validation['invalid_start_dates'])}"
    )

    print(
        f"Invalid end dates   : "
        f"{len(validation['invalid_end_dates'])}"
    )

    print(
        f"Missing dates       : "
        f"{len(validation['missing_dates'])}"
    )

    print(
        f"Invalid date ranges : "
        f"{len(validation['invalid_date_ranges'])}"
    )

    print(
        f"\nSaved to:\n"
        f"{OUTPUT_FILE}"
    )

    # ========================================================
    # SAMPLE
    # ========================================================

    if normalized:

        print("\n")
        print("=" * 80)
        print("SAMPLE RECORD")
        print("=" * 80)

        print(
            json.dumps(
                normalized[0],
                indent=2,
                ensure_ascii=False
            )
        )

    # ========================================================
    # WARNINGS
    # ========================================================

    if missing_details:

        print("\nMissing detail IDs:")

        for event_id in missing_details[:20]:
            print(event_id)

        if len(missing_details) > 20:
            print(
                f"... and "
                f"{len(missing_details) - 20} more"
            )

    if invalid_details:

        print("\nInvalid detail records:")

        for item in invalid_details[:20]:
            print(item)


if __name__ == "__main__":
    main()
