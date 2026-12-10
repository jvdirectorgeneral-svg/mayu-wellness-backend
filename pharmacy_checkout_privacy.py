"""The published checkout copy, versioned separately from any marketing permissions."""
from datetime import datetime, timezone

from fastapi import HTTPException

VERSION = "mayu-marketplace-2026-12-10"


NOTICE_ES = "Acepto el tratamiento de mis datos personales por parte de Mayu para la gestión de mi compra, facturación y envío de notificaciones relacionadas con mi pedido online, conforme a la Política de Privacidad y la Ley Orgánica de Protección de Datos Personales del Ecuador."


def checkout_consent(version):
    if version != VERSION:
        raise HTTPException(422, "Para continuar, acepta el tratamiento de tus datos personales. Si no ves la casilla, actualiza el Marketplace.")
    return {"version": VERSION, "notice_es": NOTICE_ES, "accepted_at": datetime.now(timezone.utc).isoformat()}
