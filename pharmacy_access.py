"""Per-account Farmacia Mayu rights. These never change a user's Club role."""
from datetime import datetime
from hashlib import sha256

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session, Load

from dependencies import get_current_user
from database import get_db
from models import PharmacyModuleAccess, User
from team_access import is_control_master
from team_email import STAFF


router = APIRouter(prefix="/pharmacy-access", tags=["Farmacia Mayu"])
POINTS = "pharmacy_points"
DOCTORS = "doctor_prescriber"
ADMIN = "pharmacy_admin"
LOGISTICS = "pharmacy_logistics"
CATALOG = "marketplace"
MODULES = (POINTS, DOCTORS, ADMIN, LOGISTICS, CATALOG)
ALL = frozenset(MODULES)
NONE = frozenset()
ELIGIBLE = STAFF - {"superadmin"}

# Initial assignments by normalized, registered team email. Keep staff
# addresses and identity documents out of public assets and source control.
INITIAL = {
    "ea3e3d64cf92bbeeae798f02c2e021fe6abc0875c372d091e0d50a67d95e7cf6": ALL,
    "18a36c18b375960b8d2382ae1c61d6da19d86b24e967765254fe012e63527690": ALL,
    "f42fc134b633846706e7af6bf44f9b2690222409b05113a208f8747ce4fad8a9": ALL,
    "fb15f725e52b73a5b16dca2a780931a043eb4f9ba7599ea46c0ccc0c90d44dc4": frozenset({LOGISTICS}),
    "110b412d715bb7fae6d07477a7592d8516b61a43ad6641e34a0354d0710c5462": frozenset({LOGISTICS}),
    "88e902029822237d5b24384bfed963448c13dc22558b9252ef240ea9d77de02a": frozenset({POINTS, DOCTORS}),
}


def account_key(user):
    return sha256((user.email or "").strip().casefold().encode()).hexdigest()


def active_staff(user):
    return bool(user and user.is_active and user.role in ELIGIBLE)


def effective(user, row):
    if not active_staff(user):
        return NONE
    identity = account_key(user)
    if row is None:
        return INITIAL.get(identity, NONE)
    if row.account != identity:
        return NONE
    return ALL.intersection(row.modules)


def modules_for(user):
    if is_control_master(user):
        return ALL
    if not active_staff(user) or not user.id:
        return NONE
    db = object_session(user)
    if db is None:
        return NONE
    return effective(user, db.get(PharmacyModuleAccess, user.id))


def require_any(user, *modules):
    if not user:
        raise HTTPException(401, "Inicia sesión en Mayu Team.")
    granted = getattr(user, "pharmacy_modules", NONE)
    if not getattr(user, "is_active", False) or granted.isdisjoint(modules):
        raise HTTPException(403, "Tu cuenta no tiene acceso a este módulo de Farmacia.")
    return granted


def require_master(user):
    if not is_control_master(user):
        raise HTTPException(403, "Solo Control Maestro puede administrar los permisos de Farmacia.")


def ordered(modules):
    return [key for key in MODULES if key in modules]


def describe(user, row):
    return {"id": user.id, "name": user.name, "email": user.email, "role": user.role,
            "modules": ordered(effective(user, row)), "revision": row.revision if row else 0}


@router.get("/me")
def my_modules(response: Response, user: User = Depends(get_current_user)):
    if user.role not in STAFF:
        raise HTTPException(403, "Se requiere una cuenta de Mayu Team.")
    response.headers["Cache-Control"] = "no-store"
    return {"modules": ordered(modules_for(user))}


@router.get("/staff")
def list_permissions(response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_master(user)
    response.headers["Cache-Control"] = "no-store"
    entries = (db.query(User, PharmacyModuleAccess)
               .options(Load(User).load_only(User.id, User.role, User.email, User.name, User.is_active))
               .outerjoin(PharmacyModuleAccess, PharmacyModuleAccess.user_id == User.id)
               .filter(User.is_active.is_(True), User.role.in_(ELIGIBLE))
               .order_by(User.name, User.id).all())
    return {"items": [describe(account, row) for account, row in entries]}


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str
    role: str
    revision: int = Field(ge=0)
    modules: list[str] = Field(max_length=len(MODULES))


@router.put("/staff/{user_id}")
def change_permissions(user_id: int, selection: Selection, response: Response,
                       user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_master(user)
    response.headers["Cache-Control"] = "no-store"
    requested = set(selection.modules)
    if not requested <= ALL or len(requested) != len(selection.modules):
        raise HTTPException(422, "Revisa los módulos seleccionados.")
    target = (db.query(User).options(Load(User).load_only(
        User.id, User.role, User.email, User.name, User.is_active))
        .filter_by(id=user_id).with_for_update().populate_existing().first())
    if not active_staff(target) or target.id == user.id:
        raise HTTPException(403, "Selecciona una cuenta activa del equipo.")
    row = db.get(PharmacyModuleAccess, target.id, with_for_update=True)
    if (target.email != selection.email or target.role != selection.role
            or selection.revision != (row.revision if row else 0)):
        raise HTTPException(409, "El perfil o sus permisos cambiaron. Vuelve a abrir la lista.")
    if row is None:
        row = PharmacyModuleAccess(user_id=target.id)
        db.add(row)
    row.account = account_key(target)
    row.modules = ordered(requested)
    row.revision = selection.revision + 1
    row.updated_by = user.id
    row.updated_at = datetime.utcnow()
    result = describe(target, row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "La cuenta cambió. Vuelve a abrir la lista.") from None
    return result
