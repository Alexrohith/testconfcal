from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import urlsplit


_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_DEADLINE_DAYS = (1, 3, 7)
_MISSING_TITLE = "Conference details unavailable"


@dataclass(frozen=True)
class EmailTemplateContext:
    app_url: str
    preferences_url: str
    unsubscribe_url: str
    recipient_name: str | None = None
    include_images: bool = True


@dataclass(frozen=True)
class EmailConference:
    conference_id: int
    title: str | None = None
    start_date: date | str | None = None
    end_date: date | str | None = None
    paper_deadline: date | str | None = None
    categories: Sequence[str] | None = ()
    days_until_deadline: int | None = None
    website_url: str | None = None


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    html: str
    text: str


def _template(name: str) -> Template:
    return Template((_TEMPLATE_DIR / name).read_text(encoding="utf-8"))


def _absolute_http_url(value: str, *, https_only: bool) -> str:
    if not isinstance(value, str) or not value.strip() or any(char.isspace() for char in value):
        raise ValueError("Email URLs must be absolute HTTP or HTTPS URLs.")

    normalized = value.strip()
    try:
        parsed = urlsplit(normalized)
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise ValueError("Email URLs must be absolute HTTP or HTTPS URLs.") from exc

    allowed_schemes = ("https",) if https_only else ("http", "https")
    if (
        parsed.scheme.lower() not in allowed_schemes
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Email URLs must be absolute HTTP or HTTPS URLs.")
    return normalized


def _app_origin(app_url: str) -> str:
    normalized = _absolute_http_url(app_url, https_only=True)
    parsed = urlsplit(normalized)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("The email app URL must be an HTTPS origin without a path or query.")
    return f"https://{parsed.netloc}"


def _same_origin_url(value: str, app_origin: str) -> str:
    normalized = _absolute_http_url(value, https_only=True)
    parsed = urlsplit(normalized)
    expected = urlsplit(app_origin)
    if parsed.netloc.lower() != expected.netloc.lower():
        raise ValueError("Email preference and unsubscribe links must use the app origin.")
    return normalized


def _plain(value: object, fallback: str) -> str:
    if value is None:
        return fallback
    normalized = " ".join(str(value).split())
    return normalized or fallback


def _html(value: str) -> str:
    return escape(value, quote=True)


def _format_date(value: date | str | None, fallback: str) -> str:
    parsed: date | None
    if isinstance(value, datetime):
        parsed = value.date()
    elif isinstance(value, date):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = date.fromisoformat(value.strip())
        except ValueError:
            parsed = None
    else:
        parsed = None

    if parsed is None:
        return fallback
    return f"{parsed.strftime('%B')} {parsed.day}, {parsed.year}"


def _conference_url(conference_id: int, app_origin: str) -> str:
    if isinstance(conference_id, bool) or not isinstance(conference_id, int) or conference_id < 1:
        raise ValueError("Conference IDs must be positive integers.")
    return f"{app_origin}/conferences/{conference_id}"


def _website_url(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return _absolute_http_url(value, https_only=False)
    except ValueError:
        return None


def _header(context: EmailTemplateContext, app_origin: str) -> str:
    logo = ""
    banner = ""
    if context.include_images:
        logo_url = _html(f"{app_origin}/confcal-logo.svg")
        banner_url = _html(f"{app_origin}/confcal-email-header.png")
        logo = (
            f'<img src="{logo_url}" width="40" height="40" alt="" '
            'style="display:block;width:40px;height:40px;border:0;border-radius:9px;">'
        )
        banner = (
            '<tr><td style="padding:0 28px 20px;">'
            f'<img src="{banner_url}" width="584" '
            'alt="ConfCal — Academic Conference Companion. Discover, track, never miss a deadline." '
            'style="display:block;width:100%;max-width:584px;height:auto;border:0;'
            'border-radius:8px;color:#182421;font-family:Arial,sans-serif;font-size:16px;">'
            "</td></tr>"
        )

    return (
        '<tr><td class="email-header" style="padding:26px 32px 18px;">'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0">'
        "<tr>"
        f'<td style="padding-right:11px;vertical-align:middle;">{logo}</td>'
        '<td style="vertical-align:middle;color:#182421;font-family:Arial,sans-serif;'
        'font-size:23px;font-weight:700;letter-spacing:-.3px;">ConfCal</td>'
        "</tr></table>"
        "</td></tr>"
        f"{banner}"
        '<tr><td style="padding:0 32px 22px;color:#166b50;'
        'font-family:Arial,sans-serif;font-size:12px;font-weight:700;'
        'letter-spacing:1.2px;text-transform:uppercase;">'
        "Discover. Track. Never miss a deadline."
        "</td></tr>"
    )


def _footer(
    preferences_url: str,
    unsubscribe_url: str,
    unsubscribe_label: str,
) -> str:
    preferences_url = _html(preferences_url)
    unsubscribe_url = _html(unsubscribe_url)
    unsubscribe_label = _html(unsubscribe_label)
    return (
        '<tr><td style="border-top:1px solid #dfe5df;padding:24px 32px 28px;'
        'background-color:#f8f8f4;color:#53615c;font-family:Arial,sans-serif;'
        'font-size:12px;line-height:1.6;">'
        '<p style="margin:0 0 10px;color:#182421;font-size:14px;font-weight:700;">'
        "ConfCal · Academic Conference Companion"
        "</p>"
        '<p style="margin:0 0 14px;">You are receiving this email because you enabled this digest.</p>'
        '<p style="margin:0 0 14px;">'
        f'<a href="{preferences_url}" style="color:#0e4d3a;text-decoration:underline;'
        'font-weight:700;">Manage email preferences</a>'
        " &nbsp;|&nbsp; "
        f'<a href="{unsubscribe_url}" aria-label="{unsubscribe_label}" '
        'style="color:#0e4d3a;text-decoration:underline;font-weight:700;">'
        f"{unsubscribe_label}"
        "</a></p>"
        '<p style="margin:0;color:#66736e;font-size:11px;">'
        "ConfCal · Discover, track, and never miss a deadline."
        "</p>"
        "</td></tr>"
    )


def _daily_deadline_label(days_until_deadline: int | None) -> str:
    if days_until_deadline is None:
        return "Deadline timing unavailable"
    if (
        isinstance(days_until_deadline, bool)
        or not isinstance(days_until_deadline, int)
        or days_until_deadline not in _DEADLINE_DAYS
    ):
        raise ValueError("Deadline indicators must be 1, 3, or 7 days.")
    unit = "day" if days_until_deadline == 1 else "days"
    return f"{days_until_deadline} {unit} to deadline"


def _daily_conference_html(item: EmailConference, app_origin: str) -> str:
    title = _html(_plain(item.title, _MISSING_TITLE))
    deadline = _html(_format_date(item.paper_deadline, "Deadline not listed"))
    indicator = _html(_daily_deadline_label(item.days_until_deadline))
    conference_url = _html(_conference_url(item.conference_id, app_origin))
    website_url = _website_url(item.website_url)
    website_link = ""
    if website_url:
        website_link = (
            " &nbsp;|&nbsp; "
            f'<a href="{_html(website_url)}" style="color:#0e4d3a;'
            'text-decoration:underline;">Conference website</a>'
        )

    return (
        '<tr><td style="padding:0 0 12px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="border:1px solid #dfe5df;border-left:4px solid #166b50;'
        'border-radius:7px;background-color:#ffffff;">'
        '<tr><td style="padding:17px 18px 16px;">'
        '<p style="margin:0 0 9px;color:#0e4d3a;font-family:Arial,sans-serif;'
        'font-size:12px;font-weight:700;">'
        f"{indicator}</p>"
        '<h2 style="margin:0 0 9px;color:#182421;font-family:Arial,sans-serif;'
        'font-size:18px;line-height:1.35;font-weight:700;">'
        f"{title}</h2>"
        '<p style="margin:0 0 13px;color:#53615c;font-family:Arial,sans-serif;'
        'font-size:14px;line-height:1.5;">'
        f"Paper deadline: <strong style=\"color:#182421;\">{deadline}</strong></p>"
        '<p style="margin:0;font-family:Arial,sans-serif;font-size:13px;line-height:1.5;">'
        f'<a href="{conference_url}" style="color:#0e4d3a;text-decoration:underline;'
        'font-weight:700;">View conference</a>'
        f"{website_link}</p>"
        "</td></tr></table></td></tr>"
    )


def _weekly_categories(categories: Sequence[str] | None) -> str:
    if not categories:
        return "Category not listed"
    names = [_plain(category, "") for category in categories if isinstance(category, str)]
    return ", ".join(name for name in names if name) or "Category not listed"


def _weekly_dates(item: EmailConference) -> str:
    start_date = _format_date(item.start_date, "Date not listed")
    end_date = _format_date(item.end_date, "Date not listed")
    if start_date == "Date not listed" and end_date == "Date not listed":
        return "Dates to be announced"
    return f"{start_date} – {end_date}"


def _weekly_conference_html(item: EmailConference, app_origin: str) -> str:
    title = _html(_plain(item.title, _MISSING_TITLE))
    dates = _html(_weekly_dates(item))
    categories = _html(_weekly_categories(item.categories))
    deadline = _html(_format_date(item.paper_deadline, "No paper deadline listed"))
    conference_url = _html(_conference_url(item.conference_id, app_origin))
    website_url = _website_url(item.website_url)
    website_link = ""
    if website_url:
        website_link = (
            " &nbsp;|&nbsp; "
            f'<a href="{_html(website_url)}" style="color:#0e4d3a;'
            'text-decoration:underline;">Conference website</a>'
        )

    return (
        '<tr><td style="padding:0 0 12px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="border:1px solid #dfe5df;border-radius:7px;background-color:#ffffff;">'
        '<tr><td style="padding:17px 18px 16px;">'
        '<h2 style="margin:0 0 9px;color:#182421;font-family:Arial,sans-serif;'
        'font-size:18px;line-height:1.35;font-weight:700;">'
        f"{title}</h2>"
        '<p style="margin:0 0 7px;color:#53615c;font-family:Arial,sans-serif;'
        'font-size:13px;line-height:1.5;">'
        f"<strong style=\"color:#182421;\">Dates:</strong> {dates}</p>"
        '<p style="margin:0 0 7px;color:#53615c;font-family:Arial,sans-serif;'
        'font-size:13px;line-height:1.5;">'
        f"<strong style=\"color:#182421;\">Category:</strong> {categories}</p>"
        '<p style="margin:0 0 13px;color:#53615c;font-family:Arial,sans-serif;'
        'font-size:13px;line-height:1.5;">'
        f"<strong style=\"color:#182421;\">Paper deadline:</strong> {deadline}</p>"
        '<p style="margin:0;font-family:Arial,sans-serif;font-size:13px;line-height:1.5;">'
        f'<a href="{conference_url}" style="color:#0e4d3a;text-decoration:underline;'
        'font-weight:700;">View conference</a>'
        f"{website_link}</p>"
        "</td></tr></table></td></tr>"
    )


def _render_empty_state(message: str) -> str:
    return (
        '<tr><td style="padding:18px;border:1px solid #dfe5df;border-radius:7px;'
        'background-color:#ffffff;color:#53615c;font-family:Arial,sans-serif;'
        'font-size:14px;line-height:1.6;">'
        f"{_html(message)}</td></tr>"
    )


def _render_cta(href: str, label: str) -> str:
    safe_href = _html(href)
    safe_label = _html(label)
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
        'style="margin:22px 0 8px;">'
        "<tr><td bgcolor=\"#166b50\" style=\"border-radius:6px;\">"
        f'<a href="{safe_href}" style="display:inline-block;border:1px solid #166b50;'
        'border-radius:6px;padding:13px 20px;color:#ffffff;font-family:Arial,sans-serif;'
        f'font-size:14px;font-weight:700;text-decoration:none;">{safe_label}</a>'
        "</td></tr></table>"
    )


def _context_values(context: EmailTemplateContext) -> tuple[str, str, str]:
    app_origin = _app_origin(context.app_url)
    preferences_url = _same_origin_url(context.preferences_url, app_origin)
    unsubscribe_url = _same_origin_url(context.unsubscribe_url, app_origin)
    return app_origin, preferences_url, unsubscribe_url


def render_daily_deadline_digest(
    context: EmailTemplateContext,
    conferences: Sequence[EmailConference],
) -> RenderedEmail:
    app_origin, preferences_url, unsubscribe_url = _context_values(context)
    greeting = _plain(context.recipient_name, "there")
    items = tuple(conferences)
    cards = (
        "".join(_daily_conference_html(item, app_origin) for item in items)
        if items
        else _render_empty_state("No upcoming saved-conference deadlines to show today.")
    )
    html_body = _template("daily_deadline_digest.html").substitute(
        header=_header(context, app_origin),
        greeting=_html(greeting),
        conference_cards=cards,
        cta=_render_cta(f"{app_origin}/saved", "View saved conferences"),
        footer=_footer(
            preferences_url,
            unsubscribe_url,
            "Unsubscribe from daily deadline digest",
        ),
    )
    text_items = []
    for item in items:
        title = _plain(item.title, _MISSING_TITLE)
        deadline = _format_date(item.paper_deadline, "Deadline not listed")
        indicator = _daily_deadline_label(item.days_until_deadline)
        text_items.append(
            f"- {title}\n  {indicator} · Paper deadline: {deadline}\n"
            f"  View conference: {_conference_url(item.conference_id, app_origin)}"
        )
        website_url = _website_url(item.website_url)
        if website_url:
            text_items[-1] += f"\n  Conference website: {website_url}"
    text_body = _template("daily_deadline_digest.txt").substitute(
        greeting=greeting,
        conference_items="\n\n".join(text_items)
        if text_items
        else "No upcoming saved-conference deadlines to show today.",
        cta_url=f"{app_origin}/saved",
        preferences_url=preferences_url,
        unsubscribe_url=unsubscribe_url,
        unsubscribe_label="Unsubscribe from daily deadline digest",
    )
    return RenderedEmail(
        subject="Upcoming deadlines for your saved conferences",
        html=html_body,
        text=text_body,
    )


def render_weekly_new_conference_digest(
    context: EmailTemplateContext,
    conferences: Sequence[EmailConference],
) -> RenderedEmail:
    app_origin, preferences_url, unsubscribe_url = _context_values(context)
    greeting = _plain(context.recipient_name, "there")
    items = tuple(conferences)
    cards = (
        "".join(_weekly_conference_html(item, app_origin) for item in items)
        if items
        else _render_empty_state("No new conferences were added during this digest period.")
    )
    html_body = _template("weekly_new_conference_digest.html").substitute(
        header=_header(context, app_origin),
        greeting=_html(greeting),
        conference_cards=cards,
        cta=_render_cta(f"{app_origin}/explore", "Explore conferences"),
        footer=_footer(
            preferences_url,
            unsubscribe_url,
            "Unsubscribe from weekly new conference digest",
        ),
    )
    text_items = []
    for item in items:
        title = _plain(item.title, _MISSING_TITLE)
        dates = _weekly_dates(item)
        categories = _weekly_categories(item.categories)
        deadline = _format_date(item.paper_deadline, "No paper deadline listed")
        text_items.append(
            f"- {title}\n  Dates: {dates}\n  Categories: {categories}\n"
            f"  Paper deadline: {deadline}\n"
            f"  View conference: {_conference_url(item.conference_id, app_origin)}"
        )
        website_url = _website_url(item.website_url)
        if website_url:
            text_items[-1] += f"\n  Conference website: {website_url}"
    text_body = _template("weekly_new_conference_digest.txt").substitute(
        greeting=greeting,
        conference_items="\n\n".join(text_items)
        if text_items
        else "No new conferences were added during this digest period.",
        cta_url=f"{app_origin}/explore",
        preferences_url=preferences_url,
        unsubscribe_url=unsubscribe_url,
        unsubscribe_label="Unsubscribe from weekly new conference digest",
    )
    return RenderedEmail(
        subject="New conferences added to ConfCal",
        html=html_body,
        text=text_body,
    )
