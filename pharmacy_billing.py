"""Rules for invoicing pharmacy purchases in USD."""
from decimal import Decimal, ROUND_HALF_UP
import json
import re

from fastapi import HTTPException
from pharmacy_shipping import destination_fee

BILLING_RULE = "En pedidos de farmacia mayores de USD 50,00 después de descuentos, los datos de facturación son obligatorios."
FIELDS = {
    "billing_name": "nombre o razón social",
    "billing_identification": "cédula o RUC",
    "billing_email": "correo",
    "billing_phone": "teléfono",
    "billing_address": "dirección",
}
CENT = Decimal("0.01")


def pharmacy_amounts(subtotal, percent, *, locked_cents=0):
    gross = Decimal(str(subtotal)).quantize(CENT, rounding=ROUND_HALF_UP)
    eligible = gross - Decimal(locked_cents) / 100
    discount = (eligible * Decimal(str(percent)) / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    return float(discount), float(gross - discount)


def pharmacy_shipping(net, checkout_total_cents, city):
    """Quote a nonempty pharmacy cart and check the total the customer saw."""
    goods_cents = int(Decimal(str(net)).quantize(CENT, rounding=ROUND_HALF_UP) * 100)
    fee_cents = destination_fee(city, goods_cents)
    total_cents = goods_cents + fee_cents
    if checkout_total_cents != total_cents and (checkout_total_cents is not None or fee_cents):
        raise HTTPException(409, "Actualiza el carrito y revisa el total con envío antes de continuar.")
    return fee_cents / 100, total_cents / 100


def order_shipping_fee(order):
    """Historical orders with no shipping snapshot keep their original amount."""
    raw = getattr(order, "raw_payment_payload", None)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    marketplace = data.get("marketplace") if isinstance(data, dict) else None
    return marketplace.get("shipping_fee") if isinstance(marketplace, dict) else None


def merchandise_total(order):
    return round(float(order.total or 0) - (order_shipping_fee(order) or 0), 2)


def shipping_label(fee):
    return "Gratis" if fee == 0 else f"${fee:.2f} USD"


def validate_pharmacy_billing(total, payload):
    if Decimal(str(total)).quantize(CENT, rounding=ROUND_HALF_UP) <= 50:
        return
    missing = [label for key, label in FIELDS.items() if not (getattr(payload, key, None) or "").strip()]
    if missing:
        raise HTTPException(422, BILLING_RULE + " Completa " + ", ".join(missing) + ".")
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", payload.billing_email.strip()):
        raise HTTPException(422, "El correo de facturación no es válido.")
