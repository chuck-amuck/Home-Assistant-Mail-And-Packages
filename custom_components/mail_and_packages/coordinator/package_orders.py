"""Find who sent a package and which order it belongs to.

Carrier emails name the sender ("Your shipment from Acme is out for delivery"),
and many stores put the carrier's tracking number in their own shipping email.
So any email that mentions a tracked package's number can tell whose order it is.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import email
import logging
import re
from collections.abc import Iterable
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlencode, urlsplit

from aioimaplib import IMAP4_SSL, AioImapException
from homeassistant.util import dt as dt_util

from custom_components.mail_and_packages.const import (
    PACKAGE_ORDER_DETAILS,
    SHIPPERS,
)
from custom_components.mail_and_packages.utils.amazon import (
    get_decoded_subject,
    get_html_body,
)
from custom_components.mail_and_packages.utils.cache import EmailCache
from custom_components.mail_and_packages.utils.imap import (
    _execute_single_search,
    clean_search_string,
)

_LOGGER = logging.getLogger(__name__)

SEARCH_DAYS = 30
MAX_PACKAGES = 25
MAX_EMAILS = 10
MAX_URL_LENGTH = 2000

# What a lookup may raise; it is an extra and must not stop the scan.
LOOKUP_ERRORS = (
    AioImapException,
    AttributeError,
    LookupError,
    OSError,
    TypeError,
    ValueError,
)

TRACKING_NUMBER = re.compile(r"[A-Za-z0-9-]{5,40}")

# How each carrier's emails name the sender. Carriers without a pattern (USPS
# names the postage reseller) only keep their emails from counting as a store's.
CARRIER_SENDERS: dict[str, re.Pattern | None] = {
    "fedex.com": re.compile(
        r"\bshipment from (.{2,60}?) (?:is|was|has|will)\b", re.IGNORECASE
    ),
    "ups.com": re.compile(
        r"\bFrom:? (.{2,60}?) (?:Estimated|Scheduled|Delivered|Delivery|Ship To)\b"
    ),
    "usps.com": None,
    "usps.gov": None,
    "dhl.com": None,
}

# An order number has a digit, so "order is on the way" doesn't match.
SUBJECT_ORDER = re.compile(
    r"\b(?:order|receipt)\s*(?:number|no\.?)?\s*:?\s*#?\s*((?=[\w#-]*\d)[A-Z0-9][\w#-]{2,40})"
    r"|\(#((?=[\w-]*\d)[\w-]{3,40})\)",
    re.IGNORECASE,
)

# The same in the body, when the subject has none ("Order Number: ECOM-1000-1").
BODY_ORDER = re.compile(
    r"\border\s+(?:number|no\.?|#|id)\s*:?\s*#?\s*((?=[\w-]*\d)[A-Z0-9][\w-]{2,40})",
    re.IGNORECASE,
)

# A forwarded email's header names who first sent it.
FORWARDED = re.compile(
    r"(?:-{2,}\s*Forwarded message\s*-{2,}|Begin forwarded message\s*:|-{2,}\s*Original Message\s*-{2,})"
    r"\s*From\s*:\s*(.{1,160}?)\s+(?:Date|Sent|Subject|To)\s*:",
    re.IGNORECASE,
)

# Link texts that lead to the order, best first.
ORDER_LINKS = (
    re.compile(r"\b(?:view|see|manage|check)\b.*\border\b", re.IGNORECASE),
    re.compile(r"\border\s+(?:details?|status)\b", re.IGNORECASE),
    re.compile(r"\btrack\b.*\border\b", re.IGNORECASE),
)

# AliExpress links to its tracking page with the order and package in the query.
ALIEXPRESS_HOST = "www.aliexpress.com"
ALIEXPRESS_TRACKING_PATH = "/p/tracking/index.html"

# A store's email gives the carrier's number ("UPS tracking number: 1Z...") and lists
# what the shipment holds ("Items in this shipment Board Game × 2").
CARRIER_NUMBER = re.compile(
    r"\b(UPS|FedEx|USPS|DHL)\s+tracking\s+(?:number|no\.?|#)\s*:?\s*#?\s*([A-Z0-9]{8,34})\b",
    re.IGNORECASE,
)
# UPS services that USPS delivers at the end ("UPS Ground Saver® 1Z...").
USPS_DELIVERS = re.compile(
    r"\bUPS\s+(Ground\s+Saver|SurePost|Mail\s+Innovations)\b", re.IGNORECASE
)
CARRIER_NAMES = {"ups": "UPS", "fedex": "FedEx", "usps": "USPS", "dhl": "DHL"}
# A tracking number without the carrier's name ("Tracking Number: 9200..."), whose format names it.
TRACKING_LABEL = re.compile(
    r"\btracking\s+(?:number|no\.?|#)\s*:?\s*#?\s*((?=[A-Z]*\d)[A-Z0-9]{10,34})\b",
    re.IGNORECASE,
)
ITEMS = re.compile(r"\bItems in this shipment\b(.{0,600})", re.IGNORECASE)
ITEM = re.compile(r"\s*(\S.{0,79}?)\s+×\s*\d+\b")

DELIVERED_SUBJECT = re.compile(
    r"(?<!not )(?<!not been )(?<!be )\bdelivered\b", re.IGNORECASE
)


class PackageEmails(NamedTuple):
    """What the emails that mention a package say about it."""

    uids: list[bytes]
    details: dict[str, str]
    delivered: bool = False
    out_for_delivery: dt.date | None = None


class _EmailHTMLParser(HTMLParser):
    """Collect the visible text and the links of an HTML email."""

    def __init__(self) -> None:
        super().__init__()
        self.text: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._hidden = 0
        self._href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Note the start of a link, or of text that isn't shown."""
        if tag in ("style", "script"):
            self._hidden += 1
        elif tag == "a":
            self._href = dict(attrs).get("href")
            self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        """Store a finished link."""
        if tag in ("style", "script") and self._hidden:
            self._hidden -= 1
        elif tag == "a" and self._href:
            self.links.append((_squash(" ".join(self._link_text)), self._href))
            self._href = None

    def handle_data(self, data: str) -> None:
        """Collect visible text."""
        if self._hidden:
            return
        self.text.append(data)
        if self._href:
            self._link_text.append(data)


def _squash(text: str) -> str:
    """Return text with every run of white space as one space."""
    return " ".join(text.split())


def parse_html(html: str) -> tuple[str, list[tuple[str, str]]]:
    """Return the visible text and the (text, href) links of an HTML email."""
    parser = _EmailHTMLParser()
    parser.feed(html)
    return _squash(" ".join(parser.text)), parser.links


def carrier_of_number(number: str, text: str = "") -> str | None:
    """Return the carrier a tracking number's format names, when it is certain.

    FedEx's 12 and 15 digit numbers only count when the text names FedEx.
    """
    if number.startswith("1Z"):
        return "UPS"
    if re.fullmatch(r"9[2-5]\d{20}", number):
        return "USPS"
    if re.fullmatch(r"\d{12}|\d{15}", number) and "fedex" in text.lower():
        return "FedEx"
    return None


def email_from(msg: email.message.Message, text: str | None = None) -> tuple[str, str]:
    """Return the name and address an email is from: for one forwarded by hand, its first sender's."""
    if text is None:
        text = parse_html(get_html_body(msg))[0]
    if found := FORWARDED.search(text):
        name, address = parseaddr(found.group(1))
        if "@" in address:
            return name.strip(), address.strip()
    name, address = parseaddr(str(msg.get("From", "")))
    with contextlib.suppress(LookupError, UnicodeError, ValueError):
        name = str(make_header(decode_header(name)))
    return name.strip(), address


def carrier_domain(address: str) -> str | None:
    """Return the carrier domain an address belongs to, if any."""
    host = address.rpartition("@")[2].lower()
    return next(
        (
            domain
            for domain in CARRIER_SENDERS
            if host == domain or host.endswith(f".{domain}")
        ),
        None,
    )


def link_url(
    links: list[tuple[str, str]], patterns: tuple[re.Pattern, ...]
) -> str | None:
    """Return the first link whose text matches; the first pattern is the best."""
    for pattern in patterns:
        for text, href in links:
            if not pattern.search(text) or len(href) > MAX_URL_LENGTH:
                continue
            try:
                parts = urlsplit(href.strip())
            except ValueError:
                continue
            if parts.scheme == "https" and parts.hostname:
                return href.strip()
    return None


def _aliexpress_details(links: list[tuple[str, str]]) -> dict[str, str]:
    """Return the order and tracking page of an AliExpress email."""
    for _, href in links:
        try:
            parts = urlsplit(href.strip())
        except ValueError:
            continue
        if (parts.hostname, parts.path) != (ALIEXPRESS_HOST, ALIEXPRESS_TRACKING_PATH):
            continue
        query = parse_qs(parts.query)
        params = {
            key: query[key][0]
            for key in ("tradeOrderId", "trackingNumber")
            if key in query
        }
        if order := params.get("tradeOrderId"):
            return {
                "sender": "AliExpress",
                "order": order,
                "tracking_url": f"https://{ALIEXPRESS_HOST}{ALIEXPRESS_TRACKING_PATH}"
                f"?{urlencode(params)}",
            }
    return {}


def _carrier_details(domain: str, text: str) -> dict[str, str]:
    """Return what a carrier's email says: the sender, and whether USPS brings the package."""
    details = {}
    if (pattern := CARRIER_SENDERS[domain]) and (found := pattern.search(text)):
        details["sender"] = _title(found.group(1).strip(" .,:"))
    if domain == "ups.com" and (service := USPS_DELIVERS.search(text)):
        details["service"] = "UPS " + " ".join(service.group(1).split()).title()
        details["delivered_by"] = "USPS"
    return details


def parse_package_email(msg: email.message.Message) -> dict[str, str]:
    """Return what one email says about the sender and order of a package.

    A carrier's email can give "sender"; a store's "sender", "order",
    "order_url" and "tracking_url". An email that is neither gives nothing.
    """
    text, links = parse_html(get_html_body(msg))
    name, address = email_from(msg, text)

    if domain := carrier_domain(address):
        return _carrier_details(domain, text)

    if details := _aliexpress_details(links):
        return details
    if found := SUBJECT_ORDER.search(get_decoded_subject(msg)):
        details["order"] = found.group(1) or found.group(2)
    elif found := BODY_ORDER.search(text):
        details["order"] = found.group(1)
    if url := link_url(links, ORDER_LINKS):
        details["order_url"] = url
    if found := CARRIER_NUMBER.search(text):
        details["carrier"] = CARRIER_NAMES[found.group(1).lower()]
        details["number"] = found.group(2).upper()
    elif (found := TRACKING_LABEL.search(text)) and (
        carrier := carrier_of_number(found.group(1).upper(), text)
    ):
        details["carrier"] = carrier
        details["number"] = found.group(1).upper()
    if item := _items(text):
        details["item"] = item
    if details and (store := name or address.rpartition("@")[2]):
        details["sender"] = store
    return details


def _title(name: str) -> str:
    """Return a name a carrier wrote in capitals as "BKS Warehouse" or "Amazon.com"."""
    if not name.isupper():
        return name
    words = [
        word if len(word) <= 3 and not re.search(r"[AEIOUY]", word) else word.title()
        for word in name.split()
    ]
    return re.sub(r"\.Com\b", ".com", " ".join(words))


def _items(text: str) -> str | None:
    """Return what a store's email says the shipment holds: the first item, and how many more."""
    if not (block := ITEMS.search(text)):
        return None
    items = []
    position = 0
    while len(items) < 10 and (found := ITEM.match(block.group(1), position)):
        items.append(found.group(1))
        position = found.end()
    if not items:
        return None
    return items[0] + (f" and {len(items) - 1} more" if len(items) > 1 else "")


def sender_name(msg: email.message.Message) -> str:
    """Return the name an email is from, or else the domain of its address."""
    name, address = email_from(msg)
    return name or address.rpartition("@")[2]


def email_date(msg: email.message.Message) -> dt.date:
    """Return the local date of an email, or today's when it has none."""
    try:
        return dt_util.as_local(parsedate_to_datetime(str(msg["Date"]))).date()
    except (TypeError, ValueError):
        return dt_util.now().date()


def _is_carrier_email(msg: email.message.Message) -> bool:
    """Return True if a carrier sent the email."""
    return carrier_domain(parseaddr(str(msg.get("From", "")))[1]) is not None


def is_delivered_subject(subject: str) -> bool:
    """Return True if an email's subject says the package was delivered."""
    return bool(DELIVERED_SUBJECT.search(subject))


def since_date(days: int) -> str:
    """Return the IMAP date that many days ago."""
    return (dt_util.now() - dt.timedelta(days=days)).strftime("%d-%b-%Y")


async def email_messages(uid: bytes, cache: EmailCache) -> list[email.message.Message]:
    """Fetch an email; a list, empty when it can't be read."""
    result, lines = await cache.fetch(uid, "(RFC822)")
    if result != "OK":
        return []
    messages = [
        email.message_from_bytes(part)
        for part in lines
        if isinstance(part, (bytes, bytearray))
    ]
    return [msg for msg in messages if "From" in msg]


async def _read_emails(uids: list[bytes], cache: EmailCache) -> PackageEmails:
    """Combine what several emails say about a package.

    The store's email that says most wins, the newest of equals; a carrier's
    only fills in what it lacks.
    """
    from_store: dict[str, str] = {}
    from_carrier: dict[str, str] = {}
    delivered = False
    out_for_delivery = None
    for uid in reversed(uids[-MAX_EMAILS:]):
        for msg in await email_messages(uid, cache):
            subject = get_decoded_subject(msg)
            delivered = delivered or is_delivered_subject(subject)
            if out_for_delivery is None and "out for delivery" in subject.lower():
                out_for_delivery = email_date(msg)
            found = parse_package_email(msg)
            if _is_carrier_email(msg):
                from_carrier = from_carrier or found
            elif len(found) > len(from_store):
                from_store = found
    return PackageEmails(
        uids, {**from_carrier, **from_store}, delivered, out_for_delivery
    )


async def update_package_orders(
    account: IMAP4_SSL,
    cache: EmailCache,
    data: dict[str, Any],
    known: dict[str, PackageEmails],
    more_numbers: Iterable[str] = (),
) -> None:
    """Look up the emails of every tracked or delivered package, and of ``more_numbers``.

    ``known`` keeps the answers between scans, so an email is only read when it
    is new. When a lookup fails, the previous answers stay.
    """
    tracked = [
        number
        for key in ("tracking", "delivered_tracking")
        for shipper in SHIPPERS
        if shipper != "amazon"
        for number in data.get(f"{shipper}_{key}") or []
    ]
    wanted = [
        number
        for number in dict.fromkeys([*tracked, *more_numbers])
        if isinstance(number, str) and TRACKING_NUMBER.fullmatch(number)
    ][:MAX_PACKAGES]
    for number in set(known) - set(wanted):
        del known[number]

    since = since_date(SEARCH_DAYS)
    try:
        for number in wanted:
            uids = await _execute_single_search(
                account, f'TEXT "{clean_search_string(number)}" SINCE {since}'
            )
            if number not in known or known[number].uids != uids:
                known[number] = await _read_emails(uids, cache)
    except LOOKUP_ERRORS as err:
        _LOGGER.debug("Could not look up package orders: %s", err)

    data[PACKAGE_ORDER_DETAILS] = {
        number: package.details
        for number, package in known.items()
        if package.details and number in tracked
    }
    _count_aliexpress(data, known)


def _count_aliexpress(data: dict[str, Any], known: dict[str, PackageEmails]) -> None:
    """Count only AliExpress packages that are out for delivery today.

    Its status emails start weeks earlier, and each one counts a package as
    "delivering" for the day.
    """
    if data.get("aliexpress_delivering"):
        today = dt_util.now().date()
        data["aliexpress_delivering"] = sum(
            number in known and known[number].out_for_delivery == today
            for number in data.get("aliexpress_tracking") or []
        )
