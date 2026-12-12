"""Servientrega destination zones used by pharmacy checkout and the web catalog."""
from pathlib import Path
import json

from fastapi import HTTPException

DESTINATIONS = json.loads((Path(__file__).parent / "assets/pharmacy_shipping_destinations.json").read_text())
RATES_CENTS = {"quito": 300, "pichincha": 400, "continental": 500}
FREE_FROM_CENTS = 2000
CONTACT = "Coordina la cobertura y el valor del envío con Mayu por WhatsApp al 096 024 5139."
ZONES = {
    f"{city}, {province}": zone
    for province, cities in DESTINATIONS.items()
    for city, zone in cities.items()
}


def destination_fee(city, goods_cents):
    zone = ZONES.get((city or "").strip())
    if zone not in RATES_CENTS:
        raise HTTPException(422, CONTACT)
    return 0 if goods_cents >= FREE_FROM_CENTS else RATES_CENTS[zone]
