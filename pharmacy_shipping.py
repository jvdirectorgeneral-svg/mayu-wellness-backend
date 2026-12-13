"""Servientrega destination zones used by pharmacy checkout and the web catalog."""
from pathlib import Path
import json

from fastapi import HTTPException

DESTINATIONS = json.loads((Path(__file__).parent / "assets/pharmacy_shipping_destinations.json").read_text())
RATES_CENTS = {"quito": 300, "pichincha": 400, "continental": 500}
FREE_FROM_CENTS = 2000
OUTSIDE_PREFIX = "Fuera de cobertura: "
DESTINATION_DESCRIPTION = "Localidad y provincia de entrega. Para Galápagos y sectores fuera de cobertura se crea el pedido por el valor de los productos y Mayu cotiza el envío por WhatsApp."
MANUAL_PREFIX = "Coordinar envío en "
UNCONFIRMED_PREFIX = "Verificar cobertura en "
ZONES = {
    f"{city}, {province}": zone
    for province, cities in DESTINATIONS.items()
    for city, zone in cities.items()
}


def is_outside_coverage(city):
    destination = (city or "").strip()
    if not destination.startswith(OUTSIDE_PREFIX):
        return False
    sector, separator, province = destination[len(OUTSIDE_PREFIX):].rpartition(", ")
    return bool(separator and sector.strip() and len(sector) <= 100 and province in DESTINATIONS)


def requires_shipping_quote(city):
    return is_outside_coverage(city) or ZONES.get((city or "").strip()) == "coordinar"


def validate_shipping_channel(city, channel):
    if requires_shipping_quote(city) and channel != "whatsapp":
        raise HTTPException(422, "Continúa la compra por WhatsApp para que el equipo Mayu cotice el envío.")


def destination_fee(city, goods_cents):
    destination = (city or "").strip()
    if requires_shipping_quote(destination):
        return None
    zone = ZONES.get(destination)
    if zone not in RATES_CENTS:
        raise HTTPException(422, "Selecciona la provincia y la localidad o sector de entrega.")
    return 0 if goods_cents >= FREE_FROM_CENTS else RATES_CENTS[zone]
