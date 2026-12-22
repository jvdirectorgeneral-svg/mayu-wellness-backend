"""Permissions evaluated on the authenticated database user, never on form data."""
from fastapi import HTTPException

from models import User


MASTER_EMAIL = "jvdirectorgeneral@mayuecuador.com"


def is_control_master(user: User) -> bool:
    return bool(user and user.is_active and user.role == "superadmin"
                and (user.email or "").strip().casefold() == MASTER_EMAIL)


def require_marketing_user(current_user: User):
    if not current_user:
        raise HTTPException(status_code=401, detail="No autenticado")
    if not current_user.is_active:
        raise HTTPException(status_code=403, detail="Usuario inactivo")
    if current_user.role != "marketing" and not is_control_master(current_user):
        raise HTTPException(status_code=403, detail="Acceso solo para marketing")
