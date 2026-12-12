"""Read the emails that announce a package before its day of delivery.

UPS and FedEx say when a package is on its way, and eBay when an order is being
packed. The integration's own sensors only count the day of delivery.
"""

from __future__ import annotations

import datetime as dt
import email
import re
from email.utils import parseaddr
from typing import Any

from custom_components.mail_and_packages.utils.amazon import (
    get_decoded_subject,
    get_html_body,
)

from .package_orders import (
    carrier_domain,
    email_date,
    link_url,
    parse_html,
    parse_package_email,
)

# A package this long past its date is delivered or lost; the list drops it.
LATE_DAYS = 2
# The same, for one that has no date.
NO_DATE_DAYS = {"carrier": 7, "ebay": 14}

CARRIER_SEARCH = (
    'OR FROM "mcinfo@ups.com" OR FROM "pkginfo@ups.com" FROM "TrackingUpdates@fedex.com" '
    'OR SUBJECT "on the way" OR SUBJECT "delivery tomorrow" '
    'OR SUBJECT "estimated delivery" SUBJECT "new scheduled delivery" SINCE {}'
)
EBAY_SEARCH = (
    'FROM "ebay@ebay.com" OR SUBJECT "order update" OR SUBJECT "delivery update" '
    'OR SUBJECT "out for delivery" OR SUBJECT "with its carrier" '
    'OR SUBJECT "delivered" SUBJECT "canceled" SINCE {}'
)

CARRIERS = {
    "ups.com": (
        "UPS",
        re.compile(r"\b(1Z[0-9A-Z]{16})\b"),
        "https://www.ups.com/track?tracknum=",
    ),
    "fedex.com": (
        "FedEx",
        re.compile(r"\b(\d{12}|\d{15}|\d{20}|\d{22})\b"),
        "https://www.fedex.com/fedextrack/?trknbr=",
    ),
}
NOTICE_SUBJECT = re.compile(
    r"\bon the way\b|\bdelivery tomorrow\b|\bupdated your estimated delivery\b"
    r"|\bnew scheduled delivery\b",
    re.IGNORECASE,
)
NOTICE_DUE = re.compile(
    r"\b(?:estimated|scheduled|rescheduled) delivery(?: date)?:? "
    r"(?:[a-z]+,? )?(\d{1,2})/(\d{1,2})/(\d{4})\b",
    re.IGNORECASE,
)
NOTICE_SENDER = re.compile(r"\bshipment from (.{2,60}?)\. Estimated\b", re.IGNORECASE)

EBAY_SUBJECT = re.compile(
    r"\b(order update|delivery update|out for delivery|order delivered|package delivered)"
    r"\s*:\s*(.+)",
    re.IGNORECASE,
)
# Sent when the seller hands the package over: it names the carrier, not the item.
EBAY_WITH_CARRIER = re.compile(
    r"\bpackage is now with (?:its|the) carrier\b", re.IGNORECASE
)
EBAY_CANCELED = re.compile(r"\border\b.*\bcancell?ed\b", re.IGNORECASE)
EBAY_ORDER = re.compile(r"\b(\d{2}-\d{5}-\d{5})\b")
EBAY_DUE = re.compile(
    r"\bestimated delivery:? [a-z]{3}, ([a-z]{3}) (\d{1,2})\b"
    r"(?: ?[-–] ?[a-z]{3}, ([a-z]{3}) (\d{1,2})\b)?",
    re.IGNORECASE,
)
EBAY_CARRIER = re.compile(r"\bcarrier:? (USPS|UPS|FedEx)\b", re.IGNORECASE)
EBAY_LINKS = (re.compile(r"\btrack\b", re.IGNORECASE),)
EBAY_LINK = re.compile(r"https://(?:[\w-]+\.)*ebay\.com/", re.IGNORECASE)
MONTHS = [
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
]


def _date(year: int, month: int, day: int) -> dt.date | None:
    """Return a date, or None when there is no such day."""
    try:
        return dt.date(year, month, day)
    except ValueError:
        return None


def parse_carrier_notice(msg: email.message.Message) -> dict[str, str] | None:
    """Return the package a carrier's email announces, or None."""
    domain = carrier_domain(parseaddr(str(msg.get("From", "")))[1])
    subject = " ".join(get_decoded_subject(msg).split())
    if domain not in CARRIERS or not NOTICE_SUBJECT.search(subject):
        return None
    carrier, pattern, url = CARRIERS[domain]
    text, _ = parse_html(get_html_body(msg))
    found = pattern.search(subject) or pattern.search(text)
    if not found:
        return None

    number = found.group(1)
    sent = email_date(msg)
    notice = {
        "number": number,
        "carrier": carrier,
        "tracking_url": url + number,
        "shipped": sent.isoformat(),
    }
    due = None
    if found := NOTICE_DUE.search(text):
        month, day, year = map(int, found.groups())
        due = _date(year, month, day)
    elif "tomorrow" in subject.lower():
        due = sent + dt.timedelta(days=1)
    if due:
        notice["due"] = due.isoformat()
    if sender := parse_package_email(msg).get("sender"):
        notice["sender"] = sender
    elif found := NOTICE_SENDER.search(text):
        notice["sender"] = found.group(1)
    # Amazon's own emails already list its packages.
    if notice.get("sender", "").lower().startswith("amazon"):
        return None
    return notice


def _is_past(package: dict[str, Any], today: dt.date, kind: str) -> bool:
    """Return True if a package should have come days ago."""
    last = package.get("due_end") or package.get("due")
    days = LATE_DAYS if last else NO_DATE_DAYS[kind]
    return (last or package["shipped"]) < (today - dt.timedelta(days=days)).isoformat()


def open_notices(
    notices: list[dict[str, str]], today: dt.date
) -> dict[str, dict[str, str]]:
    """Return the announced packages that aren't past their date, by number.

    The newest email about a package wins.
    """
    packages: dict[str, dict[str, str]] = {}
    for notice in notices:
        known = packages.get(notice["number"], notice)
        packages[notice["number"]] = {**known, **notice, "shipped": known["shipped"]}
    return {
        number: package
        for number, package in packages.items()
        if not _is_past(package, today, "carrier")
    }


def _near(sent: dt.date, month: str, day: str) -> dt.date | None:
    """Return the date of a month and day soon after an email was sent."""
    if month.lower() not in MONTHS:
        return None
    number = MONTHS.index(month.lower()) + 1
    found = _date(sent.year, number, int(day))
    if found and found < sent - dt.timedelta(days=180):
        found = _date(sent.year + 1, number, int(day))
    return found


def _ebay_due(text: str, sent: dt.date) -> dict[str, str]:
    """Return the first and, if there is one, the last day an eBay email expects."""
    if not (found := EBAY_DUE.search(text)):
        return {}
    start = _near(sent, *found.group(1, 2))
    end = _near(sent, *found.group(3, 4)) if found.group(3) else None
    if not start:
        return {}
    due = {"due": start.isoformat()}
    if end and end > start:
        due["due_end"] = end.isoformat()
    return due


def parse_ebay_email(msg: email.message.Message) -> dict[str, str] | None:
    """Return what an eBay email says about an order, or None."""
    if not parseaddr(str(msg.get("From", "")))[1].lower().endswith("@ebay.com"):
        return None
    subject = " ".join(get_decoded_subject(msg).split())
    event: dict[str, str] = {}
    if found := EBAY_SUBJECT.search(subject):
        # "update", "delivery" (out for) or "delivered"
        event["kind"] = found.group(1).lower().split()[-1]
        event["item"] = found.group(2).rstrip(" .…")
    elif EBAY_WITH_CARRIER.search(subject):
        event["kind"] = "update"
    elif EBAY_CANCELED.search(subject):
        event["kind"] = "canceled"
    else:
        return None

    text, links = parse_html(get_html_body(msg))
    if found := EBAY_ORDER.search(subject) or EBAY_ORDER.search(text):
        event["order"] = found.group(1)
    elif event["kind"] != "delivered":
        return None
    sent = email_date(msg)
    event["date"] = sent.isoformat()
    event.update(_ebay_due(text, sent))
    if found := EBAY_CARRIER.search(text):
        event["carrier"] = found.group(1).lower()
    if found := CARRIERS["ups.com"][1].search(text):
        event["number"] = found.group(1)
    links = [link for link in links if EBAY_LINK.match(link[1].strip())]
    if url := link_url(links, EBAY_LINKS):
        event["tracking_url"] = url
    return event


def _same_item(one: str, other: str) -> bool:
    """Return True if two item names, each cut short, are likely the same."""
    short, long = sorted((re.sub(r"\W", "", n.lower()) for n in (one, other)), key=len)
    return len(short) >= 6 and long.startswith(short)


def ebay_orders(events: list[dict[str, str]], today: dt.date) -> list[dict[str, Any]]:
    """Return the eBay orders that are on their way; oldest first."""
    orders: dict[str, dict[str, Any]] = {}
    for event in events:
        number = event.get("order")
        if event["kind"] in ("delivered", "canceled"):
            if not number:
                number = next(
                    (
                        key
                        for key, order in orders.items()
                        if _same_item(order.get("item", ""), event["item"])
                    ),
                    None,
                )
            orders.pop(number, None)
            continue
        order = orders.setdefault(
            number, {"sender": "eBay", "order": number, "shipped": event["date"]}
        )
        out = event["kind"] == "delivery"
        if "due" in event or out:
            order.pop("due_end", None)
        for key in ("item", "due", "due_end", "number", "carrier", "tracking_url"):
            if key in event:
                order[key] = event[key]
        if out:
            order.pop("due_end", None)
            order["due"] = event["date"]
            order["out"] = event["date"] == today.isoformat()
    return [o for o in orders.values() if not _is_past(o, today, "ebay")]
