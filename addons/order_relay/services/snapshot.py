"""Strict, minimal reading of a WooCommerce REST v3 order.

Only what fulfillment needs survives parsing. Names, addresses, e-mail and phone numbers are never
copied out of the payload, so they cannot reach Odoo tables, logs or the browser.
"""
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

STATUSES = frozenset({
    "pending", "processing", "on-hold", "completed", "cancelled", "refunded", "failed", "trash",
    "auto-draft", "checkout-draft",
})
RELAY_META_KEY = "_order_relay_ref"
MAX_LINES = 200


class InvalidOrder(ValueError):
    """The store returned something that cannot be read as an order."""


@dataclass(frozen=True)
class SnapshotLine:
    external_line_id: str
    product_id: str
    variation_id: str
    sku: str
    name: str
    quantity: Decimal
    subtotal: Decimal
    total: Decimal
    total_tax: Decimal

    @property
    def product_key(self):
        return self.product_id, self.variation_id


@dataclass(frozen=True)
class OrderSnapshot:
    external_id: str
    number: str
    status: str
    currency: str
    customer_id: str
    created_at: datetime
    modified_at: datetime
    total: Decimal
    total_tax: Decimal
    shipping_total: Decimal
    discount_total: Decimal
    fee_total: Decimal
    fee_count: int
    coupon_count: int
    refund_count: int
    relay_ref: str
    lines: tuple[SnapshotLine, ...]

    @property
    def fingerprint(self) -> str:
        """Hash of the commercial content.

        Status and timestamps are left out on purpose: a status echo or a touched note is not a
        change to what must be delivered.
        """
        content = {
            "currency": self.currency,
            "customer": self.customer_id,
            "amounts": [_plain(v) for v in (
                self.total, self.total_tax, self.shipping_total, self.discount_total, self.fee_total)],
            "counts": [self.fee_count, self.coupon_count, self.refund_count],
            "lines": sorted(
                [line.external_line_id, *line.product_key, _plain(line.quantity), _plain(line.total),
                 _plain(line.subtotal), _plain(line.total_tax)]
                for line in self.lines
            ),
        }
        return digest(content)


def digest(content) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _plain(value: Decimal) -> str:
    """Representation that is stable across '2', '2.0' and '2.00'."""
    return format(value.normalize(), "f")


def external_id(value, field="id", allow_zero=False) -> str:
    """Canonical decimal text of a WooCommerce numeric ID."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise InvalidOrder(f"{field} is not a numeric ID")
    text = str(value)
    if not (text.isascii() and text.isdigit()) or len(text) > 19 or (text != "0" and text[0] == "0"):
        raise InvalidOrder(f"{field} is not a numeric ID")
    if text == "0" and not allow_zero:
        raise InvalidOrder(f"{field} is missing")
    return text


def parse_gmt(value, field) -> datetime:
    """Naive UTC datetime, which is what both the WooCommerce *_gmt fields and Odoo use."""
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        raise InvalidOrder(f"{field} is not a UTC timestamp") from None


def _decimal(value, field) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise InvalidOrder(f"{field} is not a number")
    try:
        number = Decimal(str(value) or "0")
    except InvalidOperation:
        raise InvalidOrder(f"{field} is not a number") from None
    if not number.is_finite() or abs(number) >= Decimal(10) ** 12:
        raise InvalidOrder(f"{field} is out of range")
    return number


def _list(payload, field) -> list:
    value = payload.get(field)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise InvalidOrder(f"{field} is not a list")
    return value


def parse_order(payload) -> OrderSnapshot:
    if not isinstance(payload, dict):
        raise InvalidOrder("the order is not an object")
    status = payload.get("status")
    if not isinstance(status, str) or not status or len(status) > 40:
        raise InvalidOrder("status is missing")
    raw_lines = _list(payload, "line_items")
    if len(raw_lines) > MAX_LINES:
        raise InvalidOrder(f"more than {MAX_LINES} order lines")
    fees = _list(payload, "fee_lines")
    currency = payload.get("currency")
    if not isinstance(currency, str) or len(currency) != 3:
        raise InvalidOrder("currency is missing")
    lines = tuple(
        SnapshotLine(
            external_line_id=external_id(line.get("id"), "line id"),
            # A product deleted from the store is reported as 0; it then simply has no mapping.
            product_id=external_id(line.get("product_id"), "product_id", allow_zero=True),
            variation_id=external_id(line.get("variation_id") or 0, "variation_id", allow_zero=True),
            sku=str(line.get("sku") or "")[:64],
            name=str(line.get("name") or "")[:128],
            quantity=_decimal(line.get("quantity"), "quantity"),
            subtotal=_decimal(line.get("subtotal"), "line subtotal"),
            total=_decimal(line.get("total"), "line total"),
            total_tax=_decimal(line.get("total_tax"), "line tax"),
        )
        for line in raw_lines
    )
    relay_refs = [str(m.get("value")) for m in _list(payload, "meta_data") if m.get("key") == RELAY_META_KEY]
    return OrderSnapshot(
        external_id=external_id(payload.get("id")),
        number=str(payload.get("number") or payload["id"])[:32],
        status=status,
        currency=currency.upper(),
        customer_id=external_id(payload.get("customer_id"), "customer_id", allow_zero=True),
        created_at=parse_gmt(payload.get("date_created_gmt"), "date_created_gmt"),
        modified_at=parse_gmt(payload.get("date_modified_gmt"), "date_modified_gmt"),
        total=_decimal(payload.get("total"), "total"),
        total_tax=_decimal(payload.get("total_tax"), "total_tax"),
        shipping_total=_decimal(payload.get("shipping_total"), "shipping_total"),
        discount_total=_decimal(payload.get("discount_total"), "discount_total"),
        fee_total=sum((_decimal(fee.get("total"), "fee total") for fee in fees), Decimal(0)),
        fee_count=len(fees),
        coupon_count=len(_list(payload, "coupon_lines")),
        refund_count=len(_list(payload, "refunds")),
        relay_ref=relay_refs[-1] if relay_refs else "",
        lines=lines,
    )
