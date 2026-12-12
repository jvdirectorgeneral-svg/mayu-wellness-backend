"""Time-limited public pharmacy offers. Catalog prices and inventory stay in base units."""
from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from fastapi import HTTPException

ECUADOR = ZoneInfo("America/Guayaquil")
START = datetime(2026, 12, 1, tzinfo=ECUADOR)
END = datetime(2027, 1, 1, tzinfo=ECUADOR)
# Keys identify individual catalog presentations. Chocolate variants have separate bundles.
CHRISTMAS = {284: (3, 1000), 285: (3, 1000), 282: (1, 2500)}


def active_offers(now=None):
    instant = now or datetime.now(ECUADOR)
    return CHRISTMAS if START <= instant < END else {}


def catalog_offer(product_id):
    offer = active_offers().get(product_id)
    if not offer:
        return {}
    quantity, cents = offer
    return {"christmas_offer": {"quantity": quantity, "price_cents": cents, "until": END.isoformat()}}


def quantities(items):
    totals = Counter()
    for item in items:
        if item.quantity <= 0:
            raise HTTPException(400, "La cantidad debe ser mayor a cero")
        totals[item.product_id] += item.quantity
    return totals.items()


def price_line(product, quantity, offers):
    """Return the unit reference price, line total, and cents excluded from member discounts."""
    regular = int((Decimal(str(product.price or 0)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    offer = offers.get(product.id)
    if not offer:
        return regular / 100, regular * quantity / 100, 0
    bundle_size, bundle_cents = offer
    bundles, singles = divmod(quantity, bundle_size)
    locked = bundles * bundle_cents
    unit = bundle_cents if bundle_size == 1 else regular
    return unit / 100, (locked + singles * regular) / 100, locked
