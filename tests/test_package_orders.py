"""Tests for finding the sender and order of a package."""

import re
from datetime import timedelta
from email import message_from_string
from email.message import EmailMessage
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aioimaplib import AioImapException
from homeassistant.util import dt as dt_util

from custom_components.mail_and_packages.const import (
    PACKAGE_ORDER_DETAILS,
    SENSOR_DATA,
)
from custom_components.mail_and_packages.coordinator.package_orders import (
    PackageEmails,
    parse_package_email,
    update_package_orders,
)
from custom_components.mail_and_packages.sensor import PackagesSensor

UPS_NUMBER = "1Z9999999999999999"
SEARCH = "custom_components.mail_and_packages.coordinator.package_orders._execute_single_search"


def _email(sender: str, subject: str, html: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = subject
    msg.set_content("plain")
    msg.add_alternative(html, subtype="html")
    return msg


UPS_EMAIL = _email(
    "UPS <mcinfo@ups.com>",
    "UPS Update: Package Scheduled for Delivery Today",
    "<style>From nowhere Delivered</style><p>Your package is arriving today.</p>"
    "<td>From</td>\n<td><b>ACME STORE</b></td><td>Estimated Delivery</td>"
    f"<td>{UPS_NUMBER}</td>",
)
STORE_EMAIL = _email(
    "=?utf-8?q?Caf=C3=A9_Gear?= <store@shop.example>",
    "A shipment from order MRBL#12345 is on the way",
    '<a href="https://shop.example/account">My account</a>'
    '<a href="https://shop.example/track?o=1">Track <b>your order</b></a>'
    '<a href=" https://shop.example/orders/abc?key=1&amp;x=2 ">View your\norder</a>'
    f"UPS tracking number: {UPS_NUMBER}",
)
STORE_REMINDER = _email(
    "Café Gear <store@shop.example>", "Hello", f"<p>{UPS_NUMBER}</p>"
)
STORE_DETAILS = {
    "sender": "Café Gear",
    "order": "MRBL#12345",
    "order_url": "https://shop.example/orders/abc?key=1&x=2",
    "carrier": "UPS",
    "number": UPS_NUMBER,
}


@pytest.mark.parametrize(
    ("msg", "expected"),
    [
        (UPS_EMAIL, {"sender": "Acme Store"}),
        (
            _email(
                "FedEx <TrackingUpdates@fedex.com>",
                "Your shipment is out for delivery today",
                "<p>Your shipment from <b>Acme.com</b> is <b>out for delivery</b></p>",
            ),
            {"sender": "Acme.com"},
        ),
        (
            _email(
                "USPS <auto-reply@tracking.usps.com>",
                "Item Delivered",
                "Package Shipped from: POSTAGE RESELLER Delivered",
            ),
            {},
        ),
        (
            _email("UPS <mcinfo@ups.com>", "Your package", "<p>Nothing here</p>"),
            {},
        ),
        (STORE_EMAIL, STORE_DETAILS),
        # UPS's "delivered" email, and names it writes in capitals
        (
            _email(
                "UPS <mcinfo@ups.com>",
                "Your UPS Package was delivered",
                "<p>Your package was delivered.</p><p>From</p><p>AMAZON.COM</p>"
                "<p>Delivered</p><p>Friday 12/11/2026 11:47 AM</p>",
            ),
            {"sender": "Amazon.com"},
        ),
        (
            _email("UPS <mcinfo@ups.com>", "x", "From BKS WAREHOUSE Delivered"),
            {"sender": "BKS Warehouse"},
        ),
        (
            _email("UPS <mcinfo@ups.com>", "x", "From ACME GIFTS INC Delivered"),
            {"sender": "Acme Gifts Inc"},
        ),
        # UPS services that USPS delivers
        (
            _email(
                "UPS <mcinfo@ups.com>",
                "Your UPS Package was delivered",
                "<p>From ACME GIFTS INC Delivered</p><p>UPS Ground Saver&reg;</p><p>1Z0000000000000001</p>",
            ),
            {
                "sender": "Acme Gifts Inc",
                "service": "UPS Ground Saver",
                "delivered_by": "USPS",
            },
        ),
        (
            _email(
                "UPS <mcinfo@ups.com>", "x", "<p>UPS  surepost 1Z0000000000000001</p>"
            ),
            {"service": "UPS Surepost", "delivered_by": "USPS"},
        ),
        (
            _email("FedEx <a@fedex.com>", "x", "UPS Ground Saver"),
            {},
        ),
        # A Shopify store's shipment: the carrier's number and the items
        (
            _email(
                "Game Shop <store+1@t.shopifyemail.com>",
                "A shipment from order #1000123 is on the way",
                "<p>ORDER #1000123</p><p>UPS tracking number: "
                '<a href="https://www.ups.com/track?tracknum=1z9999999999999999">'
                "1z9999999999999999</a></p><p>Items in this shipment</p>"
                "<table><tr><td>Board Game (Deluxe) × 2</td></tr>"
                "<tr><td>Sleeves × 1</td></tr></table>"
                "<p>If you have any questions, reply to this email</p>",
            ),
            {
                "order": "1000123",
                "carrier": "UPS",
                "number": UPS_NUMBER,
                "item": "Board Game (Deluxe) and 1 more",
                "sender": "Game Shop",
            },
        ),
        (
            _email(
                "Game Shop <store+1@t.shopifyemail.com>",
                "A shipment from order #7701 has been delivered",
                "<p>FedEx tracking #: 777777777777</p><p>Items in this shipment</p><p>Dice × 1</p>",
            ),
            {
                "order": "7701",
                "carrier": "FedEx",
                "number": "777777777777",
                "item": "Dice",
                "sender": "Game Shop",
            },
        ),
        (
            _email(
                "Shop <a@shop.example>",
                "Order 5501 shipped",
                "Items in this shipment: see your account",
            ),
            {"order": "5501", "sender": "Shop"},
        ),
        (STORE_REMINDER, {}),
        # AliExpress's tracking link, without the email's own tokens
        (
            _email(
                "AliExpress <transaction@notice.aliexpress.com>",
                "Package ABCDEF000000000001: left the departure region",
                '<a href="https://[bad">x</a>'
                '<a href="https://www.aliexpress.com/p/tracking/index.html">x</a>'
                '<a href="https://www.aliexpress.com/p/tracking/index.html?_login=yes'
                "&amp;tradeOrderId=8000000000000001&amp;trackingNumber=AP00000000000001"
                '&amp;rowan_msg_id=abc">Track delivery</a>',
            ),
            {
                "sender": "AliExpress",
                "order": "8000000000000001",
                "tracking_url": "https://www.aliexpress.com/p/tracking/index.html"
                "?tradeOrderId=8000000000000001&trackingNumber=AP00000000000001",
            },
        ),
        # A broken declaration is skipped
        (
            _email(
                "Shop <a@shop.example>",
                "Hello",
                '<a href="https://shop.example/1">View order</a><![broken[x]]>',
            ),
            {"sender": "Shop", "order_url": "https://shop.example/1"},
        ),
        (
            _email("store@shop.example", "Out for delivery: your order (#5021)", "x"),
            {"sender": "shop.example", "order": "5021"},
        ),
        # "order is" isn't an order number; only safe links count
        (
            _email(
                "Shop <a@notups.com>",
                "Your order is on the way",
                '<a href="http://shop.example/1">View order</a>'
                '<a href="https://[bad">View order</a>'
                f'<a href="https://shop.example/{"x" * 2000}">View order</a>',
            ),
            {},
        ),
        (
            message_from_string(
                "From: =?bad-charset?q?x?= <a@shop.example>\n"
                "Subject: Order 12345 shipped\n\nx"
            ),
            {"sender": "=?bad-charset?q?x?=", "order": "12345"},
        ),
        # The order number in the body, and a tracking number whose format names USPS
        (
            _email(
                "support@books.example",
                "Your Order Has Shipped",
                "<h1>Your Order Has Shipped</h1><p>Hi Test Person,</p><p>Order Number: ECOM-10000001-1</p><p>Order Date: 12/02/2026</p><table><tr><td>Product</td><td>QTY</td></tr><tr><td>Paperback</td><td>2</td></tr></table><p>Tracking Number:<br>9200000000000000000001</p>",
            ),
            {
                "sender": "books.example",
                "order": "ECOM-10000001-1",
                "carrier": "USPS",
                "number": "9200000000000000000001",
            },
        ),
        # The subject's order number wins; a number of no known format gives no carrier
        (
            _email(
                "Shop <a@shop.example>",
                "Order #5501 shipped",
                "<p>Order number: 7701</p><p>Tracking number: YT1234567890123456</p>",
            ),
            {"sender": "Shop", "order": "5501"},
        ),
        # "order" alone, or a word without a digit, isn't an order number
        (
            _email(
                "Shop <a@shop.example>",
                "x",
                "<p>Your order is on its way. Order ID: pending</p>",
            ),
            {},
        ),
        # A 12-digit number is FedEx's only when the email names FedEx
        (
            _email(
                "Shop <a@shop.example>", "Order 5501", "<p>Tracking #: 123456789012</p>"
            ),
            {"sender": "Shop", "order": "5501"},
        ),
        # Forwarded by hand: the first sender is the store
        (
            _email(
                "Test Person <me@example.com>",
                "Fwd: Your order US5501 has shipped",
                '<div>FYI</div><div class="gmail_quote">---------- Forwarded message ---------<br>From: <strong class="gmail_sendername">Acme Store</strong> <span>&lt;<a href="mailto:orders@store.example">orders@store.example</a>&gt;</span><br>Date: Sat, Dec 5, 2026 at 11:17 AM<br>Subject: Your order has shipped<br>To: &lt;me@example.com&gt;<br></div>',
            ),
            {"sender": "Acme Store", "order": "US5501"},
        ),
        (
            _email(
                "Test Person <me@example.com>",
                "Fwd: Your order 5501 has shipped",
                "<p>Begin forwarded message:</p><p>From: orders@grill.example</p><p>Subject: x</p>",
            ),
            {"sender": "grill.example", "order": "5501"},
        ),
        # A forwarded carrier's email is read as the carrier's
        (
            _email(
                "Test Person <me@example.com>",
                "Fwd: UPS Update",
                '<div>FYI</div><div class="gmail_quote">---------- Forwarded message ---------<br>From: <strong class="gmail_sendername">UPS</strong> <span>&lt;<a href="mailto:mcinfo@ups.com">mcinfo@ups.com</a>&gt;</span><br>Date: Sat, Dec 5, 2026 at 11:17 AM<br>Subject: Your order has shipped<br>To: &lt;me@example.com&gt;<br></div><p>From ACME GIFTS INC Delivered</p>',
            ),
            {"sender": "Acme Gifts Inc"},
        ),
        # A header without an address is ignored
        (
            _email(
                "Shop <a@shop.example>",
                "Order 5501",
                "<p>---------- Forwarded message --------- From: someone Date: today</p>",
            ),
            {"sender": "Shop", "order": "5501"},
        ),
    ],
)
def test_parse_package_email(msg, expected):
    """Carriers name the sender; stores give the order and its link."""
    assert parse_package_email(msg) == expected


def _cache(messages: dict[bytes, tuple]) -> MagicMock:
    cache = MagicMock()
    cache.fetch = AsyncMock(side_effect=lambda uid, _parts: messages[uid])
    return cache


def _ok(msg) -> tuple:
    return ("OK", [b"1 FETCH", bytearray(msg.as_bytes()), "text", b")"])


@pytest.mark.asyncio
async def test_update_package_orders():
    """Emails that mention the number are combined, and only read once."""
    cache = _cache(
        {
            b"1": _ok(STORE_EMAIL),
            b"2": _ok(UPS_EMAIL),
            b"3": _ok(STORE_REMINDER),
            b"4": ("NO", []),
        }
    )
    known = {"gone": PackageEmails([b"9"], {"sender": "Old"})}
    data = {
        "ups_tracking": [UPS_NUMBER],
        "amazon_tracking": ["111-1111111-1111111"],
        "fedex_tracking": ['12" OR ALL'],
    }

    with patch(SEARCH, AsyncMock(return_value=[b"1", b"2", b"3", b"4"])) as search:
        await update_package_orders(MagicMock(), cache, data, known)
        assert data[PACKAGE_ORDER_DETAILS] == {UPS_NUMBER: STORE_DETAILS}
        assert list(known) == [UPS_NUMBER]
        assert search.await_count == 1
        assert search.await_args.args[1].startswith(f'TEXT "{UPS_NUMBER}" SINCE ')

        await update_package_orders(MagicMock(), cache, data, known)
        assert cache.fetch.await_count == 4


@pytest.mark.asyncio
async def test_update_delivered_package_orders():
    """Delivered packages are looked up too, Shopify's by its order number."""
    cache = _cache({b"1": _ok(STORE_EMAIL)})
    data = {
        "ups_delivered_tracking": [UPS_NUMBER],
        "shopify_delivered_tracking": ["12345"],
    }
    with patch(SEARCH, AsyncMock(return_value=[b"1"])) as search:
        await update_package_orders(MagicMock(), cache, data, {})
    assert data[PACKAGE_ORDER_DETAILS] == {
        UPS_NUMBER: STORE_DETAILS,
        "12345": STORE_DETAILS,
    }
    assert search.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [AioImapException("x"), TimeoutError(), TypeError()])
async def test_update_package_orders_failure(error):
    """A failed lookup keeps the previous answers and doesn't raise."""
    known = {UPS_NUMBER: PackageEmails([b"1"], STORE_DETAILS)}
    data = {"ups_tracking": [UPS_NUMBER]}
    with patch(SEARCH, AsyncMock(side_effect=error)):
        await update_package_orders(MagicMock(), MagicMock(), data, known)
    assert data[PACKAGE_ORDER_DETAILS] == {UPS_NUMBER: STORE_DETAILS}


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("ups_packages", {UPS_NUMBER: STORE_DETAILS}),
        ("ups_delivered", {"1Z7777777777777777": {"sender": "Delivered"}}),
        ("ups_delivering", None),
    ],
)
def test_sensor_attribute(key, expected):
    """The packages and delivered sensors carry the order details of their own packages."""
    description = MagicMock(key=key)
    description.name = "Mail UPS"
    coordinator = MagicMock()
    coordinator.data = {
        "ups_tracking": [UPS_NUMBER, "1Z8888888888888888"],
        "ups_delivered_tracking": ["1Z7777777777777777"],
        PACKAGE_ORDER_DETAILS: {
            UPS_NUMBER: STORE_DETAILS,
            "1Z7777777777777777": {"sender": "Delivered"},
            "other": {"sender": "X"},
        },
    }
    entry = MagicMock()
    attrs = PackagesSensor(entry, description, coordinator).extra_state_attributes
    assert attrs.get("order_details") == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Package ABCDEF000000000001: left the departure region", "ABCDEF000000000001"),
        ("Package YT0000000000000001 is out for delivery", "YT0000000000000001"),
        ("Order 8000000000000001: order shipped", "8000000000000001"),
        ("Reference 123456789012345678", None),
    ],
)
def test_aliexpress_number(text, expected):
    """The whole number is read, never part of a longer one."""
    found = re.search(SENSOR_DATA["aliexpress_tracking"]["pattern"][0], text)
    assert (found.group(0) if found else None) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "days_ago", "count"),
    [
        ("Package ABCDEF000000000001 is out for delivery", 0, 1),
        ("Package ABCDEF000000000001 is out for delivery", 1, 0),
        ("Package ABCDEF000000000001 has cleared customs", 0, 0),
    ],
)
async def test_aliexpress_count(subject, days_ago, count):
    """An AliExpress package counts only on the day it is out for delivery."""
    number = "ABCDEF000000000001"
    msg = _email("AliExpress <a@notice.aliexpress.com>", subject, number)
    date = dt_util.now() - timedelta(days=days_ago)
    msg["Date"] = format_datetime(date)
    data = {"aliexpress_tracking": [number, "other"], "aliexpress_delivering": 1}
    cache = _cache({b"1": _ok(msg)})
    with patch(SEARCH, AsyncMock(return_value=[b"1"])):
        await update_package_orders(MagicMock(), cache, data, {})
    # "other" is in the same email here, so it counts too
    assert data["aliexpress_delivering"] == count * 2
