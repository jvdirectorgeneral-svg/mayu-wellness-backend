"""Rules for invoicing pharmacy purchases in USD."""
from decimal import Decimal, ROUND_HALF_UP
import re

from fastapi import HTTPException

BILLING_RULE = "En pedidos de farmacia mayores de USD 50,00 después de descuentos, los datos de facturación son obligatorios."
FIELDS = {
    "billing_name": "nombre o razón social",
    "billing_identification": "cédula o RUC",
    "billing_email": "correo",
    "billing_phone": "teléfono",
    "billing_address": "dirección",
}
CENT = Decimal("0.01")


def pharmacy_amounts(subtotal, percent):
    gross = Decimal(str(subtotal)).quantize(CENT, rounding=ROUND_HALF_UP)
    discount = (gross * Decimal(str(percent)) / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    return float(discount), float(gross - discount)


def validate_pharmacy_billing(total, payload):
    if Decimal(str(total)).quantize(CENT, rounding=ROUND_HALF_UP) <= 50:
        return
    missing = [label for key, label in FIELDS.items() if not (getattr(payload, key, None) or "").strip()]
    if missing:
        raise HTTPException(422, BILLING_RULE + " Completa " + ", ".join(missing) + ".")
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", payload.billing_email.strip()):
        raise HTTPException(422, "El correo de facturación no es válido.")
