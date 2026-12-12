"""Find orders that stores have shipped, from the stores' own emails.

A carrier's first email often comes on the day of delivery. The store's "your
order has shipped" comes days earlier, so it fills the gap: an order is listed
until a carrier takes over the package, reports it delivered, or it gets old.
The carriers' and eBay's early emails (notices.py) join the same list.
"""

from __future__ import annotations

import datetime as dt
import email
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from aioimaplib import IMAP4_SSL
from homeassistant.util import dt as dt_util

from custom_components.mail_and_packages.const import (
    PACKAGE_ORDER_DETAILS,
    SHIPPERS,
    STORE_ORDERS,
)
from custom_components.mail_and_packages.utils.amazon import (
    get_decoded_subject,
    get_html_body,
)
from custom_components.mail_and_packages.utils.cache import EmailCache
from custom_components.mail_and_packages.utils.imap import _execute_single_search

from .notices import (
    CARRIER_SEARCH,
    EBAY_SEARCH,
    ebay_orders,
    open_notices,
    parse_carrier_notice,
    parse_ebay_email,
)
from .package_orders import (
    LOOKUP_ERRORS,
    PackageEmails,
    carrier_domain,
    carrier_of_number,
    email_date,
    email_from,
    email_messages,
    is_delivered_subject,
    link_url,
    parse_html,
    parse_package_email,
    sender_name,
    since_date,
    update_package_orders,
)

_LOGGER = logging.getLogger(__name__)

SEARCH_DAYS = 30
NO_NUMBER_DAYS = 14
NOTICE_DAYS = 14
MAX_EMAILS = 40
MAX_ORDERS = 20
# How many days apart eBay's email and the carrier's can say a package shipped.
SHIPPED_DAYS = 1

STORE_SEARCH = (
    'SUBJECT "order" OR SUBJECT "shipped" '
    'OR SUBJECT "on the way" SUBJECT "on its way" SINCE {}'
)
DELIVERED_SEARCH = 'SUBJECT "delivered" SINCE {}'

# These have shippers of their own that know more.
SKIPPED_SENDERS = re.compile(
    r"(?:^|\.)(?:amazon\.[a-z.]+|aliexpress\.com|ebay\.com|temu\.com)$"
)

SHIPPED_SUBJECT = re.compile(
    r"(?=.*\border\b).*\b(?:shipped|on (?:the|its) way)\b", re.IGNORECASE
)
OTHER_SUBJECT = re.compile(
    r"%|\b(?:returns?|refund\w*|delivered|cancel\w*|delay\w*|free shipping|sale|not|hasn.t"
    r"|before|until)\b",
    re.IGNORECASE,
)

TRACKING_NUMBERS = (
    re.compile(r"\b(1Z[0-9A-Z]{16})\b"),
    re.compile(r"\b(9[2-5](?: ?\d){20})\b"),
    # "Tracking number: X", "Tracking #X"; with six digits or more
    re.compile(
        r"\btracking\s*(?:numbers?|no\.?|id|code)?\s*[:#]*\s*"
        r"((?=(?:[A-Z]*\d){6})[A-Z0-9]{10,34})\b",
        re.IGNORECASE,
    ),
)
CARRIER_LINK = re.compile(
    r"(?:tracknums?|trknbr|tracknumbers|tLabels\d?|tracking-id)=([A-Z0-9]{10,34})",
    re.IGNORECASE,
)
TRACK_LINKS = (re.compile(r"\btrack\b", re.IGNORECASE),)


@dataclass
class StoreOrdersState:
    """What is remembered between scans, so an email is read only once."""

    packages: dict[str, PackageEmails] = field(default_factory=dict)
    shipped: dict[bytes, dict[str, str] | None] = field(default_factory=dict)
    delivered: dict[bytes, dict[str, str] | None] = field(default_factory=dict)
    notices: dict[bytes, dict[str, str] | None] = field(default_factory=dict)
    ebay: dict[bytes, dict[str, str] | None] = field(default_factory=dict)


def _tracking_number(text: str, links: list[tuple[str, str]]) -> str | None:
    """Return the carrier's tracking number in a store's email."""
    for pattern in TRACKING_NUMBERS:
        if found := pattern.search(text):
            return found.group(1).replace(" ", "").upper()
    for _, href in links:
        try:
            host = urlsplit(href.strip()).hostname or ""
        except ValueError:
            continue
        if carrier_domain(f"@{host}") and (found := CARRIER_LINK.search(href)):
            return found.group(1).upper()
    return None


def _carrier_url(number: str, text: str) -> str | None:
    """Return the carrier's tracking page, when the carrier is certain."""
    return {
        "UPS": f"https://www.ups.com/track?tracknum={number}",
        "USPS": f"https://tools.usps.com/go/TrackConfirmAction?tLabels={number}",
        "FedEx": f"https://www.fedex.com/fedextrack/?trknbr={number}",
    }.get(carrier_of_number(number, text))


def parse_store_email(msg: email.message.Message) -> dict[str, str] | None:
    """Return the order a store's email says has shipped, or None."""
    subject = " ".join(get_decoded_subject(msg).split())
    if not SHIPPED_SUBJECT.search(subject) or OTHER_SUBJECT.search(subject):
        return None
    text, links = parse_html(get_html_body(msg))
    address = email_from(msg, text)[1].lower()
    host = address.rpartition("@")[2]
    if carrier_domain(address) or SKIPPED_SENDERS.search(host):
        return None

    number = _tracking_number(text, links)
    order = parse_package_email(msg)
    track = (number and _carrier_url(number, f"{text} {links}")) or link_url(
        links, TRACK_LINKS
    )
    # PayPal repeats the store's own email, and doesn't say which order it is.
    if not (order or track or number) or (host.endswith("paypal.com") and not number):
        return None

    order.setdefault("sender", sender_name(msg))
    if track and track == order.get("order_url"):
        del order["order_url"]
    if track:
        order["tracking_url"] = track
    if number:
        order["number"] = number
    order["shipped"] = email_date(msg).isoformat()
    return order


def parse_delivered_email(msg: email.message.Message) -> dict[str, str] | None:
    """Return whose package an email says was delivered, or None."""
    found = parse_package_email(msg)
    if "sender" not in found or not is_delivered_subject(get_decoded_subject(msg)):
        return None
    return {**found, "delivered": email_date(msg).isoformat()}


def _name(sender: str) -> str:
    """Return a sender's name reduced to what carriers and stores share."""
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\.com\b", "", sender.lower()))


def same_sender(one: str, other: str) -> bool:
    """Return True if two names are likely one store ("Chewy", "Chewy.com")."""
    short, long = sorted((_name(one), _name(other)), key=len)
    return len(short) >= 4 and long.startswith(short)


async def _read_new(
    account: IMAP4_SSL,
    cache: EmailCache,
    query: str,
    seen: dict[bytes, dict[str, str] | None],
    parse: Any,
) -> list[dict[str, str]]:
    """Search for emails and parse the ones not seen yet; oldest first.

    When that fails, what was known stays.
    """
    try:
        uids = (await _execute_single_search(account, query))[-MAX_EMAILS:]
        for uid in set(seen) - set(uids):
            del seen[uid]
        for uid in uids:
            if uid not in seen:
                for msg in await email_messages(uid, cache):
                    seen[uid] = parse(msg)
    except LOOKUP_ERRORS as err:
        _LOGGER.debug("Could not look up emails for the package list: %s", err)
        uids = list(seen)
    return [dict(found) for uid in uids if (found := seen.get(uid))]


def _identifiers(data: dict[str, Any], suffix: str) -> set[str]:
    """Return every number the shippers hold under a key suffix."""
    return {
        str(number)
        for shipper in SHIPPERS
        if shipper != "amazon"
        for number in data.get(f"{shipper}_{suffix}") or []
    }


def open_orders(
    shipped: list[dict[str, str]],
    packages: dict[str, PackageEmails],
    known: set[str],
    today: dt.date,
) -> list[dict[str, str]]:
    """Return the shipped orders that no carrier has or delivered; oldest first."""
    numbered: dict[str, dict[str, str]] = {}
    for order in shipped:
        # The email that says most wins, the newest of equals.
        number = order.get("number")
        if number and len(order) >= len(numbered.get(number, {})):
            numbered[number] = order
    covered = {(o["sender"], o.get("order")) for o in shipped if "number" in o}

    others: dict[tuple, dict[str, str]] = {}
    oldest = (today - dt.timedelta(days=NO_NUMBER_DAYS)).isoformat()
    for index, order in enumerate(shipped):
        key = (order["sender"], order.get("order"))
        if "number" in order or key in covered or order["shipped"] < oldest:
            continue
        others[key if order.get("order") else (index,)] = order

    result = [
        order
        for number, order in numbered.items()
        if number not in known
        and not (number in packages and packages[number].delivered)
    ]
    result += others.values()
    return sorted(
        (order for order in result if order.get("order") not in known),
        key=lambda order: order["shipped"],
    )


def match_by_name(
    orders: list[dict[str, str]],
    delivered: list[dict[str, str]],
    data: dict[str, Any],
) -> None:
    """Settle orders without a number by the sender that other emails name.

    Each delivery closes the oldest matching order. A package on its way gets
    the order's details instead, and the order is no longer listed apart.
    """

    def take(sender: str, until: str, number: str = "") -> dict[str, str] | None:
        for order in orders:
            if (
                "number" not in order
                and order["shipped"] <= until
                and same_sender(order["sender"], sender)
                and (not number or order.get("order", number) == number)
            ):
                orders.remove(order)
                return order
        return None

    for delivery in delivered:
        take(delivery["sender"], delivery["delivered"], delivery.get("order", ""))

    details = data.get(PACKAGE_ORDER_DETAILS) or {}
    tracked = _identifiers(data, "tracking")
    for number, package in details.items():
        if number not in tracked or "sender" not in package or "order" in package:
            continue
        if "order_url" not in package and (order := take(package["sender"], "9")):
            details[number] = {
                key: order[key]
                for key in ("sender", "order", "order_url", "tracking_url")
                if key in order
            }


def add_notices(
    orders: list[dict[str, str]],
    notices: dict[str, dict[str, str]],
    packages: dict[str, PackageEmails],
    known: set[str],
) -> None:
    """Add the packages that carriers announced to the stores' orders.

    An order with the same number gets the carrier and the date. One without a
    number is settled by the sender's name.
    """
    numbered = {order["number"]: order for order in orders if "number" in order}
    for number, notice in notices.items():
        emails = packages.get(number)
        if number in known or (emails and emails.delivered):
            continue
        if number in numbered:
            for key in ("carrier", "due"):
                if key in notice:
                    numbered[number][key] = notice[key]
            continue
        package = {"sender": notice["carrier"], **notice}
        if emails:
            package = {**package, **emails.details}
        if "order" not in package and "order_url" not in package:
            for order in orders:
                if (
                    "number" not in order
                    and order["shipped"] <= notice["shipped"]
                    and same_sender(order["sender"], package["sender"])
                ):
                    orders.remove(order)
                    package = {**order, **notice, "sender": order["sender"]}
                    break
        package["tracking_url"] = notice["tracking_url"]
        orders.append(package)
    orders.sort(key=lambda order: order["shipped"])


def _fits(order: dict[str, Any], carrier: str, notice: dict[str, Any]) -> bool:
    """Return True if a carrier's announced package could be an eBay order's."""
    if (
        "number" not in notice
        or "order" in notice
        or "order_url" in notice
        or notice.get("carrier", "").lower() != carrier
    ):
        return False
    days = dt.date.fromisoformat(notice["shipped"]) - dt.date.fromisoformat(
        order["shipped"]
    )
    return abs(days.days) <= SHIPPED_DAYS


def _announced(
    order: dict[str, Any],
    carrier: str | None,
    orders: list[dict[str, Any]],
    ebay: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the one announced package that is this eBay order's, or None.

    eBay names the carrier but not the number. A package that carrier announced,
    from no store's order and shipped about when eBay says, is the order's when
    neither has another that fits.
    """
    if not carrier or "number" in order:
        return None
    found = [notice for notice in orders if _fits(order, carrier, notice)]
    if len(found) != 1:
        return None
    rivals = [
        other
        for other in ebay
        if "number" not in other
        and other.get("carrier")
        and _fits(other, other["carrier"], found[0])
    ]
    return found[0] if rivals == [order] else None


def _join(
    order: dict[str, Any], notice: dict[str, Any], details: dict[str, Any]
) -> bool:
    """Make an eBay order and its carrier's package one; True if it's out today.

    The package keeps the carrier's number, link and date, and takes eBay's name,
    item and order. One that isn't listed gets them in its details.
    """
    ebay = {key: order[key] for key in ("sender", "order", "item") if key in order}
    if "tracking_url" in order:
        ebay["order_url"] = order["tracking_url"]
    if notice.get("taken"):
        details[notice["number"]] = {**details.get(notice["number"], {}), **ebay}
        return False
    notice.update(ebay)
    if "due" not in notice:
        notice.update({key: order[key] for key in ("due", "due_end") if key in order})
    if not order.get("out"):
        return False
    notice.update(out=True, due=order["due"])
    notice.pop("due_end", None)
    return True


def add_ebay(
    orders: list[dict[str, Any]],
    ebay: list[dict[str, Any]],
    notices: dict[str, dict[str, str]],
    packages: dict[str, PackageEmails],
    known: set[str],
    data: dict[str, Any],
) -> None:
    """Add the eBay orders that no carrier's package stands for.

    eBay doesn't give a tracking number, only the carrier's name. A package that
    carrier announced can be the order's (see _announced), listed or not: once the
    carrier has it, or has delivered it, its details get eBay's. On the day of delivery,
    if that carrier has just one package of an unknown order, it's it.
    """
    details = data.setdefault(PACKAGE_ORDER_DETAILS, {})
    out = 0

    # Announced packages that aren't listed, because a carrier's sensor has them
    # or they're delivered. What their emails say about them is in their details
    # (a sensor's) or in packages (any).
    def is_store_order(number: str) -> bool:
        emails = packages[number].details if number in packages else {}
        return any(
            key in info
            for info in (emails, details.get(number, {}))
            for key in ("order", "order_url")
        )

    taken = [
        {**notice, "taken": True}
        for number, notice in notices.items()
        if (number in known or (number in packages and packages[number].delivered))
        and not is_store_order(number)
    ]
    candidates = orders + taken
    announced = [
        _announced(order, order.get("carrier"), candidates, ebay) for order in ebay
    ]
    for order, notice in zip(ebay, announced, strict=True):
        number = order.get("number")
        carrier = order.pop("carrier", None)
        if number in known or (number in packages and packages[number].delivered):
            continue
        if notice:
            out += _join(order, notice, details)
            continue
        if order.get("out") and carrier and data.get(f"{carrier}_delivering"):
            unknown = [
                tracked
                for tracked in data.get(f"{carrier}_tracking") or []
                if "order" not in details.get(tracked, {})
            ]
            if len(unknown) == 1:
                details[unknown[0]] = {
                    key: order[key]
                    for key in ("sender", "order", "item")
                    if key in order
                }
                continue
        out += bool(order.get("out"))
        orders.append(order)
    # The integration counts eBay's "out for delivery" emails of several days.
    for key in ("ebay_delivering", "ebay_packages"):
        if key in data:
            data[key] = out


async def update_orders(
    account: IMAP4_SSL,
    cache: EmailCache,
    data: dict[str, Any],
    state: StoreOrdersState,
) -> None:
    """Link packages to their orders, and list shipped orders without one.

    This is an extra: when it fails, the scan goes on with what it knew.
    """
    today = dt_util.now().date()

    async def find(query: str, days: int, seen: dict, parse: Any) -> list:
        return await _read_new(
            account, cache, query.format(since_date(days)), seen, parse
        )

    shipped = await find(STORE_SEARCH, SEARCH_DAYS, state.shipped, parse_store_email)
    notices = open_notices(
        await find(CARRIER_SEARCH, NOTICE_DAYS, state.notices, parse_carrier_notice),
        today,
    )
    ebay = ebay_orders(
        await find(EBAY_SEARCH, SEARCH_DAYS, state.ebay, parse_ebay_email), today
    )

    numbers = [*notices] + [
        order["number"] for order in (*ebay, *reversed(shipped)) if "number" in order
    ]
    await update_package_orders(account, cache, data, state.packages, numbers)

    known = _identifiers(data, "tracking") | _identifiers(data, "delivered_tracking")
    orders = open_orders(shipped, state.packages, known, today)
    add_notices(orders, notices, state.packages, known)

    if any("number" not in order for order in orders):
        delivered = await find(
            DELIVERED_SEARCH, NO_NUMBER_DAYS, state.delivered, parse_delivered_email
        )
        match_by_name(orders, delivered, data)
    add_ebay(orders, ebay, notices, state.packages, known, data)

    data[STORE_ORDERS] = orders[-MAX_ORDERS:]
    _LOGGER.debug(
        "Store orders: %d emails found, %d say shipped, %d announced, %d from eBay, "
        "%d listed",
        len(state.shipped),
        len(shipped),
        len(notices),
        len(ebay),
        len(data[STORE_ORDERS]),
    )
