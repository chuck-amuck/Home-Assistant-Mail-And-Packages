"""Tests for the emails that announce a package before its day of delivery."""

import datetime as dt
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aioimaplib import AioImapException
from homeassistant.util import dt as dt_util

from custom_components.mail_and_packages.const import (
    PACKAGE_ORDER_DETAILS,
    STORE_ORDERS,
)
from custom_components.mail_and_packages.coordinator.notices import (
    EBAY_SEARCH,
    parse_carrier_notice,
    parse_ebay_email,
)
from custom_components.mail_and_packages.coordinator.store_orders import (
    StoreOrdersState,
    parse_store_email,
    update_orders,
)

UPS = "1Z9999999999999999"
FEDEX = "123456789012"
MODULE = "custom_components.mail_and_packages.coordinator."
NOW = dt_util.now()
EBAY_ID = "17-12345-12345"


def _day(days):
    return (NOW + dt.timedelta(days=days)).date()


def _email(sender, subject, html="x", days_ago=0):
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = subject
    msg["Date"] = NOW - dt.timedelta(days=days_ago)
    msg.set_content("plain")
    msg.add_alternative(html, subtype="html")
    return msg


def _ups(
    subject="Package Scheduled for Delivery Tomorrow",
    days=1,
    sender="ACME INC",
    number=UPS,
    ago=0,
):
    return _email(
        "UPS <mcinfo@ups.com>",
        f"UPS Update: {subject}",
        f"<p>Hi Sam,</p><p>Your package is arriving tomorrow.</p><b>From</b> <a>{sender}</a>"
        f"<p>Estimated Delivery</p><p>{_day(days):%A %m/%d/%Y}</p>between 11:00 AM - 3:00 PM"
        f"<p>Ship To</p>UPS Ground <a href='https://www.ups.com/x'>{number}</a>",
        ago,
    )


def _fedex(
    subject="Your shipment is on the way", days=3, sender="Chow", number=FEDEX, ago=0
):
    return _email(
        "FedEx <TrackingUpdates@fedex.com>",
        f"{subject} {number}",
        f"<p>Your shipment from {sender} is on the way.</p><p>Estimated delivery date</p>"
        f"<p>{_day(days):%a %m/%d/%Y}</p>Estimated between 10:30am",
        ago,
    )


def _ebay(subject, start=None, end=None, carrier=None, ago=0, order=EBAY_ID, extra=""):
    due = f"Estimated delivery:</p><p>{start:%a, %b %d}" if start else ""
    due += f" - {end:%a, %b %d}" if end else ""
    return _email(
        "eBay <ebay@ebay.com>",
        subject,
        f"<p>Here we go!</p><a href='https://www.ebay.com/t?x=1'>Track order</a>"
        f"<p>Order number:</p><p>{order}</p><p>{due}</p>"
        + (f"<p>Carrier:</p>{carrier}" if carrier else "")
        + extra,
        ago,
    )


@pytest.mark.parametrize(
    ("msg", "expected"),
    [
        (
            _ups(),
            {
                "number": UPS,
                "carrier": "UPS",
                "sender": "Acme Inc",
                "due": _day(1).isoformat(),
                "tracking_url": f"https://www.ups.com/track?tracknum={UPS}",
            },
        ),
        (
            _fedex(),
            {
                "number": FEDEX,
                "carrier": "FedEx",
                "sender": "Chow",
                "due": _day(3).isoformat(),
                "tracking_url": f"https://www.fedex.com/fedextrack/?trknbr={FEDEX}",
            },
        ),
        # FedEx's "updated" email names the sender differently
        (
            _email(
                "FedEx <TrackingUpdates@fedex.com>",
                f"We’ve updated your estimated delivery {FEDEX}",
                "We’ve updated the estimated delivery of your shipment from Chow.com."
                " Estimated delivery date Thu 11/12/2099",
            ),
            {
                "number": FEDEX,
                "carrier": "FedEx",
                "sender": "Chow.com",
                "due": "2099-11-12",
                "tracking_url": f"https://www.fedex.com/fedextrack/?trknbr={FEDEX}",
            },
        ),
        # UPS's "rescheduled" email
        (
            _email(
                "UPS <mcinfo@ups.com>",
                "UPS Update: New Scheduled Delivery Date and Estimated Delivery Time",
                f"Rescheduled Delivery Friday 05/08/2099 10:45 AM {UPS}",
            ),
            {
                "number": UPS,
                "carrier": "UPS",
                "due": "2099-05-08",
                "tracking_url": f"https://www.ups.com/track?tracknum={UPS}",
            },
        ),
        # No date, or one that doesn't exist
        (
            _email(
                "FedEx <TrackingUpdates@fedex.com>",
                f"Your shipment is on the way {FEDEX}",
                "Scheduled delivery: 13/45/2026",
            ),
            {
                "number": FEDEX,
                "carrier": "FedEx",
                "tracking_url": f"https://www.fedex.com/fedextrack/?trknbr={FEDEX}",
            },
        ),
        (
            _email(
                "FedEx <TrackingUpdates@fedex.com>",
                f"Your shipment is scheduled for delivery tomorrow {FEDEX}",
                "x",
            ),
            {
                "number": FEDEX,
                "carrier": "FedEx",
                "due": _day(1).isoformat(),
                "tracking_url": f"https://www.fedex.com/fedextrack/?trknbr={FEDEX}",
            },
        ),
        (_ups("Package Scheduled for Delivery Today"), None),
        (_ups(number="soon"), None),
        (_ups(sender="AMAZON.COM"), None),
        (_fedex("Your shipment was delivered"), None),
        (_email("Shop <a@shop.example>", "Your shipment is on the way", UPS), None),
        (_email("UPS <a@notups.com>", "Scheduled for delivery tomorrow", UPS), None),
    ],
)
def test_parse_carrier_notice(msg, expected):
    """A carrier's early email gives the number, the sender and the date."""
    if expected:
        expected["shipped"] = _day(0).isoformat()
    assert parse_carrier_notice(msg) == expected


def test_parse_ebay_email():
    """An eBay email gives the order, the item and the dates."""
    assert parse_ebay_email(
        _ebay("📦 Order update:  Samsung SSD 5...", _day(2), _day(8))
    ) == {
        "kind": "update",
        "item": "Samsung SSD 5",
        "order": EBAY_ID,
        "date": _day(0).isoformat(),
        "due": _day(2).isoformat(),
        "due_end": _day(8).isoformat(),
        "tracking_url": "https://www.ebay.com/t?x=1",
    }
    out = parse_ebay_email(_ebay("OUT FOR DELIVERY: Samsung", _day(0), carrier="USPS"))
    assert (out["kind"], out["carrier"], out["due"]) == (
        "delivery",
        "usps",
        _day(0).isoformat(),
    )
    update = _ebay("DELIVERY UPDATE: Game", extra=f"Tracking Number: {UPS}")
    assert parse_ebay_email(update)["number"] == UPS
    assert (
        parse_ebay_email(_ebay(f"Order {EBAY_ID} has been canceled"))["kind"]
        == "canceled"
    )
    done = parse_ebay_email(_ebay("PACKAGE DELIVERED: Samsung", order="none"))
    assert done["kind"] == "delivered"
    assert "order" not in done


@pytest.mark.parametrize(
    "msg",
    [
        _ebay("Order confirmed: Samsung SSD"),
        _ebay("macbook: 5 matches"),
        _ebay("Order update: Samsung", order="none"),
        _email("eBay <a@members.ebay.example>", "Order update: Samsung", EBAY_ID),
    ],
)
def test_parse_other_ebay_email(msg):
    """Other eBay emails give nothing."""
    assert parse_ebay_email(msg) is None


def test_ebay_is_not_a_store():
    """An eBay email isn't read as a store's too."""
    assert parse_store_email(_ebay("Your order has shipped")) is None


def test_ebay_dates():
    """Dates have no year, and may not exist."""
    msg = _ebay(
        "Order update: Samsung", extra="Estimated delivery: Sat, Jan 02 - Sat, Jan 09"
    )
    del msg["Date"]
    msg["Date"] = "Mon, 28 Dec 2026 12:00:00 -0600"
    found = parse_ebay_email(msg)
    assert (found["due"], found["due_end"]) == ("2027-01-02", "2027-01-09")
    for text in ("Sat, Xyz 02", "Mon, Feb 31"):
        msg = _ebay("Order update: Samsung", extra=f"Estimated delivery: {text}")
        assert "due" not in parse_ebay_email(msg)


async def _run(
    notices=(),
    ebay=(),
    stores=(),
    delivered=(),
    about=(),
    data=None,
    state=None,
    error=None,
):
    """Run a scan; ``about`` are more emails that mention a tracking number."""
    groups = [list(g) for g in (notices, ebay, stores, delivered, about)]
    emails = {b"%d" % i: m for i, m in enumerate(m for g in groups for m in g)}
    uids = list(emails)
    ends = [sum(map(len, groups[: n + 1])) for n in range(5)]

    async def search(_account, query):
        if error and query.startswith(error):
            raise AioImapException("x")
        if query.startswith("TEXT"):
            number = query.split('"')[1]
            return [u for u in uids if number in str(emails[u])]
        if query.startswith("OR FROM"):
            return uids[: ends[0]]
        if query.startswith("FROM"):
            return uids[ends[0] : ends[1]]
        if query.startswith('SUBJECT "delivered"'):
            return uids[ends[2] : ends[3]]
        return uids[ends[1] : ends[2]]

    cache = MagicMock()
    cache.fetch = AsyncMock(
        side_effect=lambda uid, _p: ("OK", [emails[uid].as_bytes()])
    )
    data = {} if data is None else data
    state = state or StoreOrdersState()
    with (
        patch(f"{MODULE}store_orders._execute_single_search", search),
        patch(f"{MODULE}package_orders._execute_single_search", search),
    ):
        await update_orders(MagicMock(), cache, data, state)
    return data, state


def _rows(data, *keys):
    return [tuple(order.get(key) for key in keys) for order in data[STORE_ORDERS]]


@pytest.mark.asyncio
async def test_notice_listed():
    """An announced package is listed once, with its newest date."""
    data, state = await _run(
        [
            _fedex(days=3, ago=2),
            _fedex("We’ve updated your estimated delivery", days=4),
            _ups(days=1),
        ]
    )
    assert _rows(data, "sender", "carrier", "due") == [
        ("Chow", "FedEx", _day(4).isoformat()),
        ("Acme Inc", "UPS", _day(1).isoformat()),
    ]
    # A failed search keeps them
    data, _ = await _run([_fedex(ago=2), _ups()], state=state, error="OR FROM")
    assert len(data[STORE_ORDERS]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "left"),
    [
        ({"data": {"fedex_tracking": [FEDEX]}}, 0),
        ({"data": {"fedex_delivered_tracking": [FEDEX]}}, 0),
        ({"about": [_fedex("Your shipment was delivered")]}, 0),
        ({"notices": [_fedex(days=-2, ago=5)]}, 1),
        ({"notices": [_fedex(days=-3, ago=5)]}, 0),
        (
            {
                "notices": [
                    _email(
                        "F <a@fedex.com>",
                        f"Your shipment is on the way {FEDEX}",
                        "x",
                        8,
                    )
                ]
            },
            0,
        ),
    ],
)
async def test_notice_ends(kwargs, left):
    """It ends when the carrier delivers it, or days after its date."""
    data, _ = await _run(**{"notices": [_fedex()], **kwargs})
    assert len(data[STORE_ORDERS]) == left


@pytest.mark.asyncio
async def test_notice_and_store_order():
    """A package a store and a carrier announced is one row."""
    store = _email(
        "Vinyl <a@v.example>",
        "Order 12345 shipped",
        f"{UPS} <a href='https://v.example/o'>View your order</a>",
        1,
    )
    data, _ = await _run([_ups()], stores=[store])
    assert _rows(data, "sender", "order", "carrier", "due") == [
        ("Vinyl", "12345", "UPS", _day(1).isoformat())
    ]


@pytest.mark.asyncio
async def test_notice_takes_order_by_name():
    """An order without a number goes to the sender's first package."""
    store = _email(
        "Chow <a@c.example>",
        "Your order 777 is on the way",
        "<a href='https://c.example/t'>Track package</a>",
        1,
    )
    two = [_fedex(), _fedex(number="999999999999")]
    data, _ = await _run(two, stores=[store])
    assert _rows(data, "sender", "order", "number") == [
        ("Chow", "777", FEDEX),
        ("Chow", None, "999999999999"),
    ]
    assert data[STORE_ORDERS][0]["tracking_url"].endswith(FEDEX)
    # Shipped after the package, so it's another one
    store = _email("Chow <a@c.example>", "Your order 777 is on the way", "x")
    data, _ = await _run([_fedex(ago=1)], stores=[store])
    assert len(data[STORE_ORDERS]) == 2


@pytest.mark.asyncio
async def test_ebay_listed():
    """An eBay order is listed until it's delivered."""
    update = _ebay("Order update: Samsung SSD 5...", _day(2), _day(8), ago=1)
    data, _ = await _run(ebay=[update])
    assert _rows(data, "sender", "item", "order", "due", "due_end") == [
        ("eBay", "Samsung SSD 5", EBAY_ID, _day(2).isoformat(), _day(8).isoformat())
    ]
    for done in (
        _ebay("ORDER DELIVERED: Samsung SS..."),
        _ebay("ORDER DELIVERED: Samsung SS...", order="none"),
        _ebay(f"Order {EBAY_ID} has been canceled"),
    ):
        data, _ = await _run(ebay=[update, done])
        assert data[STORE_ORDERS] == []
    other = _ebay("ORDER DELIVERED: Something else", order="none")
    data, _ = await _run(ebay=[update, other])
    assert len(data[STORE_ORDERS]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("msg", "left"),
    [
        (_ebay("Order update: Samsung", _day(-6), _day(-2), ago=9), 1),
        (_ebay("Order update: Samsung", _day(-6), _day(-3), ago=9), 0),
        (_ebay("Order update: Samsung", ago=14), 1),
        (_ebay("Order update: Samsung", ago=15), 0),
        (_ebay("OUT FOR DELIVERY: Samsung", _day(-3), ago=3), 0),
    ],
)
async def test_ebay_gets_old(msg, left):
    """An eBay order that never was delivered goes away."""
    data, _ = await _run(ebay=[msg])
    assert len(data[STORE_ORDERS]) == left


@pytest.mark.asyncio
async def test_ebay_out_for_delivery():
    """Only today's email counts as out for delivery, and only once."""
    update = _ebay("Order update: Samsung", _day(-1), _day(4), ago=3)
    for ago, out in ((0, True), (1, False)):
        msg = _ebay("OUT FOR DELIVERY: Samsung", _day(-ago), carrier="USPS", ago=ago)
        data, _ = await _run(
            ebay=[update, msg], data={"ebay_delivering": 3, "ebay_packages": 3}
        )
        assert _rows(data, "out", "due", "due_end") == [
            (out, _day(-ago).isoformat(), None)
        ]
        assert (data["ebay_delivering"], data["ebay_packages"]) == (out, out)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tracking", "delivering", "merged"),
    [
        (["94001"], 1, True),
        (["94001", "94002"], 2, False),
        (["94001"], 0, False),
        ([], 1, False),
    ],
)
async def test_ebay_by_carrier(tracking, delivering, merged):
    """The carrier's only package is the order's, if it's on the truck too."""
    msg = _ebay("OUT FOR DELIVERY: Samsung", _day(0), carrier="USPS")
    data, _ = await _run(
        ebay=[msg],
        data={
            "usps_tracking": tracking,
            "usps_delivering": delivering,
            "ebay_delivering": 1,
        },
    )
    details = {"94001": {"sender": "eBay", "order": EBAY_ID, "item": "Samsung"}}
    assert data[PACKAGE_ORDER_DETAILS] == (details if merged else {})
    assert len(data[STORE_ORDERS]) == data["ebay_delivering"] == (0 if merged else 1)


@pytest.mark.asyncio
async def test_ebay_with_number():
    """An eBay order a carrier has isn't listed."""
    msg = _ebay("DELIVERY UPDATE: Game", _day(2), extra=f"Tracking Number: {UPS}")
    data, _ = await _run(ebay=[msg])
    assert len(data[STORE_ORDERS]) == 1
    data, _ = await _run(ebay=[msg], data={"ups_tracking": [UPS]})
    assert data[STORE_ORDERS] == []
    done = _email("UPS <mcinfo@ups.com>", "Your UPS Package was delivered", UPS)
    data, _ = await _run(ebay=[msg], about=[done])
    assert data[STORE_ORDERS] == []


def _with_carrier(carrier="FedEx", days=3, ago=0, order=EBAY_ID):
    """EBay's email when the seller hands the package over."""
    return _ebay(
        "Your package is now with its carrier!",
        _day(days),
        carrier=carrier,
        ago=ago,
        order=order,
    )


@pytest.mark.parametrize(
    "subject",
    [
        "Order update: Samsung",
        "DELIVERY UPDATE: Game",
        "OUT FOR DELIVERY: Samsung",
        "ORDER DELIVERED: Samsung",
        "PACKAGE DELIVERED: Samsung",
        "Your package is now with its carrier!",
        f"Order {EBAY_ID} has been canceled",
    ],
)
def test_ebay_search_finds(subject):
    """The search asks for every eBay email the parser reads."""
    assert parse_ebay_email(_ebay(subject)) is not None
    subjects = EBAY_SEARCH.split('SUBJECT "')[1:]
    assert any(s.split('"')[0] in subject.lower() for s in subjects)


def test_parse_ebay_with_carrier():
    """EBay's carrier email gives the order, the carrier and the date, no item."""
    found = parse_ebay_email(_with_carrier())
    assert (found["kind"], found["order"], found["carrier"], found["due"]) == (
        "update",
        EBAY_ID,
        "fedex",
        _day(3).isoformat(),
    )
    assert "item" not in found


@pytest.mark.asyncio
async def test_ebay_and_notice():
    """The carrier's package from a person, shipped when eBay says, is the order's."""
    update = _ebay("Order update: Laptop Pro 13", _day(4), _day(5), ago=1)
    data, _ = await _run(
        [_fedex(sender="Pat Doe", days=3)], ebay=[update, _with_carrier()]
    )
    assert _rows(data, "sender", "item", "order", "number", "due", "due_end") == [
        ("eBay", "Laptop Pro 13", EBAY_ID, FEDEX, _day(3).isoformat(), None)
    ]
    row = data[STORE_ORDERS][0]
    assert row["tracking_url"].endswith(FEDEX)
    assert row["order_url"] == "https://www.ebay.com/t?x=1"
    # Once the carrier has delivered it or its sensor has it, eBay's order isn't
    # listed again: the package's details say what it is.
    done = _fedex("Your shipment was delivered")
    for kwargs in ({"about": [done]}, {"data": {"fedex_tracking": [FEDEX]}}):
        data, _ = await _run(
            [_fedex(sender="Pat Doe")], ebay=[update, _with_carrier()], **kwargs
        )
        assert data[STORE_ORDERS] == []
        assert {
            key: data[PACKAGE_ORDER_DETAILS][FEDEX].get(key)
            for key in ("sender", "order", "item", "order_url")
        } == {
            "sender": "eBay",
            "order": EBAY_ID,
            "item": "Laptop Pro 13",
            "order_url": "https://www.ebay.com/t?x=1",
        }


@pytest.mark.asyncio
async def test_ebay_and_delivered_store_package():
    """A delivered package a store's order had isn't eBay's."""
    store = _email(
        "Chow <a@c.example>",
        "Your order 777 has shipped",
        f"{FEDEX} <a href='https://c.example/o'>View your order</a>",
        1,
    )
    done = _fedex("Your shipment was delivered")
    data, _ = await _run(
        [_fedex(sender="Pat Doe")],
        ebay=[_with_carrier()],
        stores=[store],
        about=[done],
    )
    eBay = [row for row in data[STORE_ORDERS] if row["sender"] == "eBay"]
    assert [(row["order"], row.get("number")) for row in eBay] == [(EBAY_ID, None)]
    assert FEDEX not in data[PACKAGE_ORDER_DETAILS]


@pytest.mark.asyncio
async def test_ebay_and_notice_out():
    """EBay's out-for-delivery email counts once, on the joined package."""
    out = _ebay("OUT FOR DELIVERY: Laptop", _day(0), carrier="FedEx")
    data, _ = await _run(
        [_fedex(sender="Pat Doe")],
        ebay=[_with_carrier(ago=1), out],
        data={"ebay_delivering": 2, "ebay_packages": 2},
    )
    assert _rows(data, "order", "out", "due") == [(EBAY_ID, True, _day(0).isoformat())]
    assert (data["ebay_delivering"], data["ebay_packages"]) == (1, 1)


OTHER_ID = "17-99999-99999"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("notices", "ebay"),
    [
        # Another carrier
        ([_fedex(sender="Pat Doe")], [_with_carrier("UPS")]),
        # eBay doesn't say which carrier
        ([_fedex(sender="Pat Doe")], [_ebay("Order update: Laptop", _day(3))]),
        # Shipped days apart
        ([_fedex(sender="Pat Doe")], [_with_carrier(ago=2)]),
        ([_fedex(sender="Pat Doe", ago=2)], [_with_carrier()]),
        # Two packages could be it
        (
            [_fedex(sender="Pat Doe"), _fedex(sender="Lee Roe", number="999999999999")],
            [_with_carrier()],
        ),
        # Two orders could be it
        ([_fedex(sender="Pat Doe")], [_with_carrier(), _with_carrier(order=OTHER_ID)]),
    ],
)
async def test_ebay_and_notice_not_joined(notices, ebay):
    """Without one clear pair, both are listed."""
    data, _ = await _run(notices, ebay=ebay)
    eBay = [row for row in data[STORE_ORDERS] if row["sender"] == "eBay"]
    assert len(data[STORE_ORDERS]) == len(notices) + len(eBay)
    assert all("number" not in row for row in eBay)


@pytest.mark.asyncio
async def test_ebay_and_store_notice():
    """A package a store's order already has isn't eBay's."""
    store = _email(
        "Chow <a@c.example>",
        "Your order 777 is on the way",
        "<a href='https://c.example/t'>Track package</a>",
        1,
    )
    data, _ = await _run([_fedex()], ebay=[_with_carrier()], stores=[store])
    assert sorted(_rows(data, "sender", "order")) == [
        ("Chow", "777"),
        ("eBay", EBAY_ID),
    ]
