"""Find who sent a package and which order it belongs to.

Carrier emails name the sender ("Your shipment from Acme is out for delivery"),
and many stores put the carrier's tracking number in their own shipping email.
So any email that mentions a tracked package's number can tell whose order it is.
"""

from __future__ import annotations

import datetime as dt
import email
import logging
import re
from email.header import decode_header, make_header
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from aioimaplib import IMAP4_SSL, AioImapException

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
    r"\border\s*(?:number|no\.?)?\s*:?\s*#?\s*((?=[\w#-]*\d)[A-Z0-9][\w#-]{2,40})"
    r"|\(#((?=[\w-]*\d)[\w-]{3,40})\)",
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


def _parse_html(html: str) -> tuple[str, list[tuple[str, str]]]:
    """Return the visible text and the (text, href) links of an HTML email."""
    parser = _EmailHTMLParser()
    parser.feed(html)
    return _squash(" ".join(parser.text)), parser.links


def _carrier_domain(address: str) -> str | None:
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


def _order_url(links: list[tuple[str, str]]) -> str | None:
    """Return the link that best leads to the order."""
    for pattern in ORDER_LINKS:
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


def parse_package_email(msg: email.message.Message) -> dict[str, str]:
    """Return what one email says about the sender and order of a package.

    A carrier's email can give "sender"; a store's "sender", "order",
    "order_url" and "tracking_url". An email that is neither gives nothing.
    """
    name, address = parseaddr(str(msg.get("From", "")))
    text, links = _parse_html(get_html_body(msg))

    if domain := _carrier_domain(address):
        pattern = CARRIER_SENDERS[domain]
        if pattern is None or not (found := pattern.search(text)):
            return {}
        sender = found.group(1).strip(" .,:")
        return {"sender": sender.title() if sender.isupper() else sender}

    if details := _aliexpress_details(links):
        return details
    if found := SUBJECT_ORDER.search(get_decoded_subject(msg)):
        details["order"] = found.group(1) or found.group(2)
    if url := _order_url(links):
        details["order_url"] = url
    if details and (store := _decode_name(name) or address.rpartition("@")[2]):
        details["sender"] = store
    return details


def _decode_name(name: str) -> str:
    """Return a From display name as plain text."""
    try:
        return str(make_header(decode_header(name))).strip()
    except (LookupError, UnicodeError, ValueError):
        return name.strip()


def _is_carrier_email(msg: email.message.Message) -> bool:
    """Return True if a carrier sent the email."""
    return _carrier_domain(parseaddr(str(msg.get("From", "")))[1]) is not None


async def _read_emails(uids: list[bytes], cache: EmailCache) -> dict[str, str]:
    """Combine what several emails say about a package.

    The store's email that says most wins, the newest of equals; a carrier's
    only fills in what it lacks.
    """
    from_store: dict[str, str] = {}
    from_carrier: dict[str, str] = {}
    for uid in reversed(uids[-MAX_EMAILS:]):
        result, lines = await cache.fetch(uid, "(RFC822)")
        if result != "OK":
            continue
        for part in lines:
            if not isinstance(part, (bytes, bytearray)):
                continue
            msg = email.message_from_bytes(part)
            if "From" not in msg:
                continue
            found = parse_package_email(msg)
            if _is_carrier_email(msg):
                from_carrier = from_carrier or found
            elif len(found) > len(from_store):
                from_store = found
    return {**from_carrier, **from_store}


async def update_package_orders(
    account: IMAP4_SSL,
    cache: EmailCache,
    data: dict[str, Any],
    known: dict[str, tuple[list[bytes], dict[str, str]]],
) -> None:
    """Look up the sender and order of every tracked package.

    ``known`` keeps the emails seen and the answer for each package between
    scans, so an email is only read when it is new. The lookup is an extra:
    when it fails, the scan goes on with the previous answers.
    """
    wanted = [
        number
        for shipper in SHIPPERS
        if shipper != "amazon"
        for number in data.get(f"{shipper}_tracking") or []
        if isinstance(number, str) and TRACKING_NUMBER.fullmatch(number)
    ]
    wanted = list(dict.fromkeys(wanted))[:MAX_PACKAGES]
    for number in set(known) - set(wanted):
        del known[number]

    since = (dt.datetime.now() - dt.timedelta(days=SEARCH_DAYS)).strftime("%d-%b-%Y")
    try:
        for number in wanted:
            uids = await _execute_single_search(
                account, f'TEXT "{clean_search_string(number)}" SINCE {since}'
            )
            if number not in known or known[number][0] != uids:
                known[number] = (uids, await _read_emails(uids, cache))
    except (
        AioImapException,
        AttributeError,
        LookupError,
        OSError,
        TypeError,
        ValueError,
    ) as err:
        _LOGGER.debug("Could not look up package orders: %s", err)

    data[PACKAGE_ORDER_DETAILS] = {
        number: details for number, (_, details) in known.items() if details
    }
