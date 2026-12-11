"""Tests for finding the orders that stores have shipped."""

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
from custom_components.mail_and_packages.coordinator.store_orders import (
    StoreOrdersState,
    parse_delivered_email,
    parse_store_email,
    same_sender,
    update_orders,
)
from custom_components.mail_and_packages.sensor import PackagesSensor

UPS = "1Z9999999999999999"
MODULE = "custom_components.mail_and_packages.coordinator."
TRACK = '<a href="https://shop.example/t">Track package</a>'


def _email(sender, subject, html="x", days_ago=0):
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = subject
    msg["Date"] = dt_util.now() - dt.timedelta(days=days_ago)
    msg.set_content("plain")
    msg.add_alternative(html, subtype="html")
    return msg


TODAY = dt_util.now().date().isoformat()


@pytest.mark.parametrize(
    ("sender", "subject", "html", "expected"),
    [
        (
            "Vinyl <a@vinyl.example>",
            "A shipment from order #12345 is on the way",
            (
                f"UPS tracking number: {UPS}"
                '<a href="https://vinyl.example/o/1">View your order</a>'
            ),
            {
                "sender": "Vinyl",
                "order": "12345",
                "order_url": "https://vinyl.example/o/1",
                "tracking_url": f"https://www.ups.com/track?tracknum={UPS}",
                "number": UPS,
                "carrier": "UPS",
            },
        ),
        (
            "Grill <a@grill.example>",
            "Grill Order Shipped",
            f"Tracking Number: 123456789012 by FedEx {TRACK}",
            {
                "sender": "Grill",
                "tracking_url": "https://www.fedex.com/fedextrack/?trknbr=123456789012",
                "number": "123456789012",
                "carrier": "FedEx",
            },
        ),
        # A number of another carrier gets the store's own link
        (
            "Far <a@far.example>",
            "a shipment from order FAR-99 is on the way!",
            f"YunExpress tracking number: YT1234567890123456 {TRACK}",
            {
                "sender": "Far",
                "order": "FAR-99",
                "tracking_url": "https://shop.example/t",
                "number": "YT1234567890123456",
            },
        ),
        (
            "Post <a@post.example>",
            "Your order has shipped",
            "USPS 9400 1000 0000 0000 0000 00",
            {
                "sender": "Post",
                "tracking_url": "https://tools.usps.com/go/TrackConfirmAction"
                "?tLabels=9400100000000000000000",
                "number": "9400100000000000000000",
            },
        ),
        # The number only in a carrier's link
        (
            "Link <a@link.example>",
            "Your order is on its way",
            (
                '<a href="https://[bad">x</a><a href="https://x.example/?trknbr=99999999999">'
                'x</a><a href="https://www.fedex.com/fedextrack/?trknbr=123456789012">Go</a>'
            ),
            {
                "sender": "Link",
                "tracking_url": "https://www.fedex.com/fedextrack/?trknbr=123456789012",
                "number": "123456789012",
            },
        ),
        # No number: the store's links will do
        (
            "Chow <a@chow.example>",
            "Part of your order is on the way!",
            '<a href="https://chow.example/t">Track Your Order</a>',
            {"sender": "Chow", "tracking_url": "https://chow.example/t"},
        ),
        (
            "a@bare.example",
            "Order 7001 shipped",
            "x",
            {"sender": "bare.example", "order": "7001"},
        ),
        # Nothing to show, or not a store's shipping email
        ("Shop <a@shop.example>", "Your order has shipped", "x", None),
        ("Shop <a@shop.example>", "Order now: gifts on the way", "Sale", None),
        ("Shop <a@shop.example>", "20% off your order, shipped free", TRACK, None),
        (
            "Shop <a@shop.example>",
            "Your return for order 7001 is on its way",
            TRACK,
            None,
        ),
        ("Shop <a@shop.example>", "Your order 7001 is confirmed", TRACK, None),
        ("UPS <a@ups.com>", "Order 7001 shipped", TRACK, None),
        ("Amazon <a@amazon.com>", "Order 7001 shipped", TRACK, None),
        ("Ali <a@notice.aliexpress.com>", "Order 7001: order shipped", TRACK, None),
        ("service@paypal.com", "Yay! Your order just shipped", TRACK, None),
    ],
)
def test_parse_store_email(sender, subject, html, expected):
    """A store's shipping email gives the order, its number and its links."""
    if expected:
        expected["shipped"] = TODAY
    assert parse_store_email(_email(sender, subject, html)) == expected


def test_parse_store_email_without_date():
    """An email without a date counts as today's."""
    msg = _email("a@shop.example", "Order 7001 shipped")
    del msg["Date"]
    assert parse_store_email(msg)["shipped"] == TODAY


@pytest.mark.parametrize(
    ("one", "other", "expected"),
    [
        ("Chewy", "Chewy.com", True),
        ("The Vinyl Vista", "THE VINYL VISTA, INC", True),
        ("Nordstrom Rack", "Nordstrom", True),
        ("IKEA", "Weber", False),
        ("UPS", "Upstart", False),
    ],
)
def test_same_sender(one, other, expected):
    """Names match when one begins with the other."""
    assert same_sender(one, other) is expected
    assert same_sender(other, one) is expected


def _fedex(text, subject, days_ago=0):
    return _email(
        "FedEx <a@fedex.com>", subject, f"Your shipment from {text} is here", days_ago
    )


def test_parse_delivered_email():
    """Only an email that says so and names the sender counts."""
    assert parse_delivered_email(
        _fedex("Chow.com", "Your package has been delivered")
    ) == {"sender": "Chow.com", "delivered": TODAY}
    assert not parse_delivered_email(_fedex("Chow", "Delivery: not delivered"))
    assert not parse_delivered_email(_email("UPS <a@ups.com>", "Delivered"))


async def _run(shipped, delivered=(), about=(), data=None, state=None, error=None):
    """Run a scan; ``about`` are the emails that mention a tracking number."""
    emails = {b"%d" % i: m for i, m in enumerate([*shipped, *delivered, *about])}
    uids = list(emails)
    n, d = len(shipped), len(delivered)

    async def search(_account, query):
        if error and error in query:
            raise AioImapException("x")
        if query.startswith(("FROM", "OR FROM")):
            return []
        if query.startswith("TEXT"):
            number = query.split('"')[1]
            return [u for u in uids[n + d :] if number in str(emails[u])]
        return uids[n : n + d] if '"delivered"' in query else uids[:n]

    cache = MagicMock()
    cache.fetch = AsyncMock(
        side_effect=lambda uid, _p: ("OK", [b"1", emails[uid].as_bytes()])
    )
    data = {} if data is None else data
    state = state or StoreOrdersState()
    with (
        patch(f"{MODULE}store_orders._execute_single_search", search),
        patch(f"{MODULE}package_orders._execute_single_search", search),
    ):
        await update_orders(MagicMock(), cache, data, state)
    return data, cache, state


def _names(data):
    return [order["sender"] for order in data[STORE_ORDERS]]


NUMBERED = _email("Vinyl <a@v.example>", "Order 12345 shipped", UPS)
PLAIN = _email("Chow <a@c.example>", "Your order is on the way", TRACK, days_ago=3)


@pytest.mark.asyncio
async def test_listed():
    """Shipped orders are listed, oldest first, and read only once."""
    data, cache, state = await _run([NUMBERED, PLAIN])
    assert _names(data) == ["Chow", "Vinyl"]
    assert cache.fetch.await_count == 2
    _, cache, _ = await _run([NUMBERED, PLAIN], state=state)
    assert cache.fetch.await_count == 0
    data, _, _ = await _run([PLAIN], state=StoreOrdersState())
    assert _names(data) == ["Chow"]


@pytest.mark.asyncio
async def test_same_order_once():
    """Two emails about one order or number are one row, and old ones are none."""
    orders = [
        _email("Vinyl <a@v.example>", "Order 12345 shipped", days_ago=2),
        NUMBERED,
        _email("PayPal <service@paypal.com>", "Your Vinyl order is on its way", UPS),
        _email("Shoe <a@s.example>", "Order 888 shipped", days_ago=2),
        _email("Shoe <a@s.example>", "Order 888 is on the way"),
        _email("Old <a@o.example>", "Order 999 shipped", days_ago=15),
    ]
    data, _, _ = await _run(orders)
    assert _names(data) == ["Vinyl", "Shoe"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {"ups_tracking": [UPS]},
        {"ups_delivered_tracking": [UPS]},
        {"etsy_tracking": ["12345"]},
    ],
)
async def test_carrier_takes_over(data):
    """An order isn't listed when a shipper has its number or order."""
    data, _, _ = await _run([NUMBERED], data=data)
    assert data[STORE_ORDERS] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "left"),
    [
        ("UPS Update: Package Delivered", []),
        ("UPS Update: Package Scheduled for Delivery Today", ["Vinyl"]),
        ("Your package will be delivered today", ["Vinyl"]),
    ],
)
async def test_delivered_by_number(subject, left):
    """A delivered email that mentions the number closes the order."""
    data, _, _ = await _run([NUMBERED], about=[_email("UPS <a@ups.com>", subject, UPS)])
    assert _names(data) == left


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("msg", "left"),
    [
        (_fedex("Chow.com", "Your package has been delivered"), []),
        (_fedex("Other", "Your package has been delivered"), ["Chow"]),
        # Delivered before this one shipped
        (_fedex("Chow", "Your package has been delivered", 5), ["Chow"]),
    ],
)
async def test_delivered_by_name(msg, left):
    """An order without a number is closed by its sender's delivery."""
    data, _, _ = await _run([PLAIN], [msg])
    assert _names(data) == left


@pytest.mark.asyncio
async def test_delivered_by_store():
    """A store's own delivered email closes the order it names."""
    orders = [
        _email("Shoe <a@s.example>", f"Order {n} shipped", days_ago=2)
        for n in (111, 222)
    ]
    done = _email("Shoe <a@s.example>", "Order 222 has been delivered")
    data, _, _ = await _run(orders, [done])
    assert [order["order"] for order in data[STORE_ORDERS]] == ["111"]


@pytest.mark.asyncio
async def test_package_on_the_way_by_name():
    """A tracked package from the same sender gets the order's details."""
    about = _fedex("Chow.com", "Your package is arriving 123456789012")
    about_text = about.as_string()
    assert "123456789012" in about_text
    data, _, _ = await _run(
        [PLAIN], about=[about], data={"fedex_tracking": ["123456789012"]}
    )
    assert data[STORE_ORDERS] == []
    assert data[PACKAGE_ORDER_DETAILS] == {
        "123456789012": {"sender": "Chow", "tracking_url": "https://shop.example/t"}
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["shipped", '"delivered"', "TEXT"])
async def test_failure(error):
    """A failed search doesn't raise, and what was known stays."""
    _, _, state = await _run([NUMBERED, PLAIN])
    data, _, _ = await _run([NUMBERED, PLAIN], state=state, error=error)
    assert _names(data) == ["Chow", "Vinyl"]


@pytest.mark.parametrize(
    ("key", "shown"), [("zpackages_transit", True), ("ups_packages", False)]
)
def test_sensor_attribute(key, shown):
    """Only the total of packages on their way carries the list."""
    description = MagicMock(key=key)
    description.name = "x"
    coordinator = MagicMock(data={STORE_ORDERS: [{"sender": "Vinyl"}]})
    attrs = PackagesSensor(MagicMock(), description, coordinator).extra_state_attributes
    assert attrs.get("store_orders") == ([{"sender": "Vinyl"}] if shown else None)
