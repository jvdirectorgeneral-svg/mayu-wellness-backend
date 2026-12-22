from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
import team_email as team
from team_access import is_control_master
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel, EmailStr, ConfigDict, Field
from typing import Optional
from datetime import datetime, timedelta
from database import SessionLocal
from auth import hash_password, verify_password, create_access_token
from dependencies import get_current_user
import models
from marketing_contacts import upsert_marketing_contact

import os
import secrets
import string
from threading import Lock
from time import monotonic
import resend

router = APIRouter()

BASE_PUBLIC_URL = "https://mayu-wellness-backend-v1.onrender.com"


STAFF_ROLES = {
    "admin",
    "supervisor",
    "logistics",
    "marketing",
    "pharmacy_admin",
    "education_admin",
}

VISIBLE_ROLES = [
    "superadmin",
    "admin",
    "supervisor",
    "logistics",
    "marketing",
    "pharmacy_admin",
    "education_admin",
    "ambassador",
    "member",
]

PROTECTED_TEAM_ROLES = [
    "admin",
    "superadmin",
    "supervisor",
    "logistics",
    "marketing",
    "pharmacy_admin",
    "education_admin",
]


class UserCreate(BaseModel):
    name: str
    email: EmailStr
    password: str
    phone: str
    cedula: str
    city: str
    address: str
    reference: str
    delivery_notes: str
    phone_secondary: Optional[str] = None
    ambassador_code: Optional[str] = None
    accepted_terms: bool = False
    accepted_privacy_policy: bool = False
    accepted_digital_policy: bool = False


class MembershipUpdate(BaseModel):
    level: int
    active: bool


class LoginRequest(BaseModel):
    email: EmailStr
    password: str
    team_access_code: Optional[str] = None


class TeamAccessRequest(BaseModel):
    code: str


_team_access_attempts = {}
_team_access_lock = Lock()


def require_team_code(code):
    expected = os.environ.get("MAYU_TEAM_ACCESS_CODE", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Acceso Mayu Team no configurado")
    if not secrets.compare_digest(
        (code or "").strip().encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="Código Mayu Team inválido")


@router.post("/mayu-team/verify-access", status_code=204, response_class=Response)
def verify_team_access(payload: TeamAccessRequest, request: Request):
    address = request.client.host if request.client else "unknown"
    now = monotonic()
    with _team_access_lock:
        for key, (expiry, _) in list(_team_access_attempts.items()):
            if expiry <= now:
                del _team_access_attempts[key]
        expiry, attempts = _team_access_attempts.get(address, (now + 60, 0))
        if attempts >= 5 or len(_team_access_attempts) >= 4096:
            raise HTTPException(status_code=429, detail="Demasiados intentos")
        _team_access_attempts[address] = (expiry, attempts + 1)
    require_team_code(payload.code)
    return Response(status_code=204)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class VerifyRecoveryCodeRequest(BaseModel):
    email: EmailStr
    code: str


class ResetPasswordWithCodeRequest(BaseModel):
    email: EmailStr
    code: str
    new_password: str


class StaffCreate(BaseModel):
    name: str
    email: EmailStr
    password: str
    phone: str
    cedula: str
    role: str


class PharmacyBuyerLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    email: EmailStr


class PharmacyBuyerTransfer(PharmacyBuyerLookup):
    user_id: int = Field(gt=0)
    name: str = Field(min_length=2, max_length=160)
    cedula: str = Field(pattern=r"^[0-9]{10}$")


class StaffUpdate(BaseModel):
    name: str
    email: EmailStr
    phone: str
    cedula: str
    role: str


class StaffPasswordResetRequest(BaseModel):
    new_password: str


class UserPasswordResetRequest(BaseModel):
    new_password: str


class StaffStatusUpdate(BaseModel):
    is_active: bool


class UserStatusUpdate(BaseModel):
    is_active: bool


class SuperAdminProfileUpdate(BaseModel):
    name: str
    email: EmailStr
    phone: str
    cedula: str


class SuperAdminPasswordUpdate(BaseModel):
    new_password: str


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def normalize_role(role: str) -> str:
    return role.strip().lower()


def require_superadmin(current_user: models.User):
    if not current_user:
        raise HTTPException(status_code=401, detail="No autenticado")
    if not getattr(current_user, "is_active", True):
        raise HTTPException(status_code=403, detail="Usuario inactivo")
    if current_user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Acceso solo para superadmin")


def generate_recovery_code() -> str:
    return "".join(secrets.choice(string.digits) for _ in range(4))


def send_reset_email(to_email: str, code: str):
    resend_api_key = os.getenv("RESEND_API_KEY")
    from_email = os.getenv("FROM_EMAIL", "onboarding@resend.dev")

    if not resend_api_key:
        raise Exception("Falta RESEND_API_KEY en Render")

    resend.api_key = resend_api_key

    params = {
        "from": from_email,
        "to": [to_email],
        "subject": "Código de recuperación - Mayu Wellness Club",
        "html": f"""
        <div style="font-family: Arial, sans-serif; max-width: 520px; margin: auto; padding: 24px;">
            <h2>Mayu Wellness Club</h2>
            <p>Tu código de recuperación es:</p>
            <h1 style="font-size: 42px; letter-spacing: 8px;">{code}</h1>
            <p>Este código expira en 10 minutos.</p>
            <p>Si no solicitaste este cambio, puedes ignorar este correo.</p>
            <br>
            <p>Equipo Mayu Wellness Club</p>
        </div>
        """,
    }

    resend.Emails.send(params)


def user_response(user: models.User):
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "phone": user.phone,
        "cedula": user.cedula,
        "city": user.city,
        "address": user.address,
        "reference": user.reference,
        "delivery_notes": user.delivery_notes,
        "phone_secondary": user.phone_secondary,
        "status": user.status,
        "membership_level": user.membership_level,
        "membership_active": user.membership_active,
        "is_active": getattr(user, "is_active", True),
        "role": user.role,
        "accepted_terms": getattr(user, "accepted_terms", False),
        "accepted_privacy_policy": getattr(user, "accepted_privacy_policy", False),
        "accepted_digital_policy": getattr(user, "accepted_digital_policy", False),
        "accepted_terms_at": getattr(user, "accepted_terms_at", None),
        "accepted_privacy_policy_at": getattr(user, "accepted_privacy_policy_at", None),
        "accepted_digital_policy_at": getattr(user, "accepted_digital_policy_at", None),
    }


@router.get("/superadmin/me")
def get_superadmin_profile(current_user: models.User = Depends(get_current_user)):
    require_superadmin(current_user)

    return {
        "can_choose_module": is_control_master(current_user),
        "id": current_user.id,
        "name": current_user.name,
        "email": current_user.email,
        "phone": current_user.phone,
        "cedula": current_user.cedula,
        "role": current_user.role,
        "is_active": getattr(current_user, "is_active", True),
    }


@router.put("/superadmin/me")
def update_superadmin_profile(
    payload: SuperAdminProfileUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    user = db.query(models.User).filter(models.User.id == current_user.id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    email = payload.email.strip().lower()
    cedula = payload.cedula.strip()

    if db.query(models.User).filter(
        models.User.email == email,
        models.User.id != user.id,
    ).first():
        raise HTTPException(status_code=400, detail="El correo ya está registrado por otro usuario")

    if db.query(models.User).filter(
        models.User.cedula == cedula,
        models.User.id != user.id,
    ).first():
        raise HTTPException(status_code=400, detail="La cédula ya está registrada por otro usuario")

    user.name = payload.name.strip()
    user.email = email
    user.phone = payload.phone.strip()
    user.cedula = cedula

    db.commit()
    db.refresh(user)

    return {
        "message": "Perfil superadmin actualizado correctamente",
        "user": user_response(user),
    }


@router.put("/superadmin/me/password")
def update_superadmin_password(
    payload: SuperAdminPasswordUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    user = db.query(models.User).filter(models.User.id == current_user.id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if not payload.new_password or payload.new_password.strip() == "":
        raise HTTPException(status_code=400, detail="La nueva contraseña es obligatoria")

    user.password = hash_password(payload.new_password.strip())

    db.commit()
    db.refresh(user)

    return {"message": "Contraseña superadmin actualizada correctamente", "user_id": user.id}


@router.get("/users")
def get_users(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    require_superadmin(current_user)
    users = db.query(models.User).all()
    return {"users": [user_response(u) for u in users]}


@router.post("/users")
def create_user(payload: UserCreate, db: Session = Depends(get_db)):
    # El alta publica de socios no puede existir antes de que Nuvei confirme
    # el primer cobro. Se conserva esta ruta solamente para detectar clientes
    # antiguos y obligarlos a usar el flujo atomico seguro.
    raise HTTPException(
        status_code=409,
        detail="El socio solo se registra despues de que Nuvei confirme el pago",
    )

    # Flujo legado (inalcanzable): se mantiene temporalmente para facilitar una
    # migracion controlada de clientes antiguos.
    email = payload.email.strip().lower()
    cedula = payload.cedula.strip()

    if not payload.name.strip():
        raise HTTPException(status_code=400, detail="El nombre es obligatorio")
    if not payload.phone.strip():
        raise HTTPException(status_code=400, detail="El teléfono es obligatorio")
    if not cedula:
        raise HTTPException(status_code=400, detail="La cédula es obligatoria")
    if not payload.city.strip():
        raise HTTPException(status_code=400, detail="La ciudad es obligatoria")
    if not payload.address.strip():
        raise HTTPException(status_code=400, detail="La dirección es obligatoria")
    if not payload.reference.strip():
        raise HTTPException(status_code=400, detail="La referencia es obligatoria")
    if not payload.delivery_notes.strip():
        raise HTTPException(status_code=400, detail="Los datos de facturación son obligatorios")
    if not payload.accepted_terms:
        raise HTTPException(status_code=400, detail="Debes aceptar los términos y condiciones")
    if not payload.accepted_privacy_policy:
        raise HTTPException(status_code=400, detail="Debes aceptar el tratamiento de datos personales")
    if not payload.accepted_digital_policy:
        raise HTTPException(status_code=400, detail="Debes aceptar la política digital y notificaciones")

    if db.query(models.User).filter(models.User.email == email).first():
        raise HTTPException(status_code=400, detail="El correo ya está registrado")

    if db.query(models.User).filter(models.User.cedula == cedula).first():
        raise HTTPException(status_code=400, detail="La cédula ya está registrada")

    ambassador = None
    cleaned_ambassador_code = None

    if payload.ambassador_code and payload.ambassador_code.strip():
        cleaned_ambassador_code = payload.ambassador_code.strip()

        ambassador = db.query(models.Ambassador).filter(
            models.Ambassador.ambassador_code == cleaned_ambassador_code
        ).first()

        if not ambassador:
            raise HTTPException(status_code=400, detail="Código de embajador inválido")

    now = datetime.utcnow()

    new_user = models.User(
        name=payload.name.strip(),
        email=email,
        password=hash_password(payload.password),
        phone=payload.phone.strip(),
        cedula=cedula,
        city=payload.city.strip(),
        address=payload.address.strip(),
        reference=payload.reference.strip(),
        delivery_notes=payload.delivery_notes.strip(),
        phone_secondary=payload.phone_secondary.strip() if payload.phone_secondary else None,
        role="member",
        is_active=True,
        accepted_terms=True,
        accepted_privacy_policy=True,
        accepted_digital_policy=True,
        accepted_terms_at=now,
        accepted_privacy_policy_at=now,
        accepted_digital_policy_at=now,
    )

    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    upsert_marketing_contact(
        db, name=new_user.name, email=new_user.email, phone=new_user.phone,
        source="mayu_wellness", user_id=new_user.id,
        marketing_consent=True, consent_source="digital_policy",
    )
    db.commit()

    if ambassador:
        referral = models.AmbassadorReferral(
            ambassador_id=ambassador.id,
            user_id=new_user.id,
            referral_code=cleaned_ambassador_code,
            status="active",
        )
        db.add(referral)
        db.commit()

    response = user_response(new_user)
    response["ambassador_code"] = cleaned_ambassador_code
    return response


@router.put("/users/{user_id}/membership")
def update_membership(user_id: int, payload: MembershipUpdate, db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.id == user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    user.membership_level = payload.level
    user.membership_active = payload.active

    db.commit()
    db.refresh(user)

    return user_response(user)


@router.post("/login")
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()

    db_user = db.query(models.User).filter(models.User.email == email).first()

    if not db_user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if not getattr(db_user, "is_active", True):
        raise HTTPException(status_code=403, detail="Usuario inactivo")

    try:
        password_ok = verify_password(payload.password, db_user.password)
    except Exception:
        raise HTTPException(status_code=401, detail="Contraseña inválida o hash dañado")

    if not password_ok:
        raise HTTPException(status_code=401, detail="Contraseña incorrecta")

    role = team.role(db_user)
    if role in team.STAFF or payload.team_access_code is not None:
        require_team_code(payload.team_access_code)
        if role not in team.SCREEN_ROLES:
            raise HTTPException(403, "Cuenta sin acceso al equipo")
        # Refresh after acquiring the same lock used for password changes.
        prior = team.session_stamp(db_user)
        account = team.lock_user(db, id=db_user.id)
        if not account or not account.is_active or not secrets.compare_digest(prior, team.session_stamp(account)):
            raise HTTPException(401, "Vuelve a iniciar sesión")
        challenge = team.issue(db, account, "login")
        return JSONResponse(status_code=202, content=challenge,
                            headers={"Cache-Control": "no-store"})
    return login_response(db_user)


def login_response(db_user, stamp=None):
    claims = {"sub": str(db_user.id), "email": db_user.email}
    if stamp:
        claims["team_verified"] = stamp
    token = create_access_token(claims)

    return {
        "message": "Login exitoso",
        "access_token": token,
        "token_type": "bearer",
        "user": user_response(db_user),
    }


@router.post("/mayu-team/verify-login")
def verify_team_login(payload: team.VerifyLogin, response: Response, db: Session = Depends(get_db)):
    user, stamp = team.verify_login(db, payload)
    response.headers["Cache-Control"] = "no-store"
    return login_response(user, stamp)


@router.post("/mayu-team/recover", status_code=202)
def recover_team_password(payload: team.Recovery, request: Request, background: BackgroundTasks):
    verify_team_access(TeamAccessRequest(code=payload.team_access_code), request)
    background.add_task(team.request_reset, SessionLocal, payload.email.strip().lower())
    return {"message": team.GENERIC}


@router.post("/mayu-team/reset-password")
def reset_team_password(payload: team.Reset, db: Session = Depends(get_db)):
    require_team_code(payload.team_access_code)
    return team.change_password(db, payload)


def _require_member_recovery(db, email):
    # Staff must never use the separate consumer recovery codes, including old ones.
    account = db.query(models.User).filter_by(email=email).first()
    if account and team.role(account) in team.STAFF:
        raise HTTPException(400, "Usa Cambiar contraseña en la pantalla de Mayu Team.")


@router.post("/forgot-password")
def forgot_password(payload: ForgotPasswordRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    _require_member_recovery(db, email)

    db_user = db.query(models.User).filter(models.User.email == email).first()

    if not db_user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if not getattr(db_user, "is_active", True):
        raise HTTPException(status_code=403, detail="Usuario inactivo")

    code = generate_recovery_code()
    expires_at = datetime.utcnow() + timedelta(minutes=10)

    db.query(models.PasswordResetCode).filter(
        models.PasswordResetCode.email == email,
        models.PasswordResetCode.used == False,
    ).update({"used": True}, synchronize_session=False)

    reset_code = models.PasswordResetCode(
        user_id=db_user.id,
        email=email,
        code=code,
        used=False,
        expires_at=expires_at,
    )

    db.add(reset_code)
    db.commit()

    try:
        send_reset_email(db_user.email, code)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"No se pudo enviar el correo: {str(e)}")

    return {"message": "Código de recuperación enviado al correo registrado"}


@router.post("/verify-recovery-code")
def verify_recovery_code(payload: VerifyRecoveryCodeRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    _require_member_recovery(db, email)
    code = payload.code.strip()

    reset_code = (
        db.query(models.PasswordResetCode)
        .filter(
            models.PasswordResetCode.email == email,
            models.PasswordResetCode.code == code,
            models.PasswordResetCode.used == False,
        )
        .order_by(models.PasswordResetCode.created_at.desc())
        .first()
    )

    if not reset_code:
        raise HTTPException(status_code=400, detail="Código incorrecto")

    if datetime.utcnow() > reset_code.expires_at:
        reset_code.used = True
        db.commit()
        raise HTTPException(status_code=400, detail="Código expirado")

    return {"message": "Código válido"}


@router.post("/reset-password-with-code")
def reset_password_with_code(
    payload: ResetPasswordWithCodeRequest,
    db: Session = Depends(get_db),
):
    email = payload.email.strip().lower()
    _require_member_recovery(db, email)
    code = payload.code.strip()
    new_password = payload.new_password.strip()

    if not new_password or len(new_password) < 6:
        raise HTTPException(status_code=400, detail="La contraseña debe tener al menos 6 caracteres")

    reset_code = (
        db.query(models.PasswordResetCode)
        .filter(
            models.PasswordResetCode.email == email,
            models.PasswordResetCode.code == code,
            models.PasswordResetCode.used == False,
        )
        .order_by(models.PasswordResetCode.created_at.desc())
        .first()
    )

    if not reset_code:
        raise HTTPException(status_code=400, detail="Código incorrecto")

    if datetime.utcnow() > reset_code.expires_at:
        reset_code.used = True
        db.commit()
        raise HTTPException(status_code=400, detail="Código expirado")

    user = db.query(models.User).filter(models.User.email == email).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    user.password = hash_password(new_password)
    reset_code.used = True

    db.commit()
    db.refresh(user)

    return {
        "message": "Contraseña actualizada correctamente",
        "user": {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "role": user.role,
            "apple_wallet_url": f"{BASE_PUBLIC_URL}/member-cards/apple-wallet/{user.id}",
            "google_wallet_url": f"{BASE_PUBLIC_URL}/member-cards/google-wallet/{user.id}",
            "card_web_url": f"{BASE_PUBLIC_URL}/member-cards/user/{user.id}/web",
        },
    }


def _pharmacy_buyer(db: Session, email: str, *, lock=False):
    query = db.query(models.User).filter(func.lower(func.trim(models.User.email)) == email)
    if lock:
        query = query.populate_existing().with_for_update()
    matches = query.limit(2).all()
    if not matches:
        raise HTTPException(404, "No hay un comprador con ese correo. Para una cuenta nueva usa Crear.")
    if len(matches) != 1:
        raise HTTPException(409, "Hay más de un perfil con ese correo. Revisa las cuentas.")
    buyer = matches[0]
    if (buyer.role != "education_buyer" or buyer.status != "education_buyer"
            or buyer.reference != "Marketplace Educación" or not buyer.cedula.startswith("EDU-")
            or buyer.membership_active or buyer.membership_level is not None or not buyer.is_active):
        raise HTTPException(409, "Solo puedes incorporar un perfil de compra sin membresía ni acceso al equipo.")
    return buyer


@router.post("/superadmin/internal-users/pharmacy-buyer/preview")
def preview_pharmacy_buyer(
    payload: PharmacyBuyerLookup, response: Response, db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)
    response.headers["Cache-Control"] = "no-store"
    buyer = _pharmacy_buyer(db, payload.email.lower())
    return {"user_id": buyer.id, "name": buyer.name, "email": buyer.email}


@router.post("/superadmin/internal-users/pharmacy-buyer")
def transfer_pharmacy_buyer(
    payload: PharmacyBuyerTransfer, response: Response, db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)
    response.headers["Cache-Control"] = "no-store"
    email = payload.email.lower()
    buyer = _pharmacy_buyer(db, email, lock=True)
    if buyer.id != payload.user_id or buyer.name.strip() != payload.name:
        raise HTTPException(409, "El perfil cambió. Vuelve a buscar el correo y confirma los datos.")
    if db.query(models.User.id).filter(func.trim(models.User.cedula) == payload.cedula).first():
        raise HTTPException(409, "La cédula ya está registrada. Revisa las cuentas.")

    # Keep the buyer ID and every order intact. Only the team email reset flow
    # can establish the first usable password after conversion.
    buyer.cedula = payload.cedula
    buyer.email = email
    buyer.role = "pharmacy_admin"
    buyer.status = "staff"
    buyer.password = hash_password(secrets.token_urlsafe(32))
    db.query(models.TeamEmailChallenge).filter_by(user_id=buyer.id).delete(synchronize_session=False)
    reset = models.PasswordResetCode
    db.query(reset).filter(or_(reset.user_id == buyer.id, func.lower(reset.email) == email),
                           reset.used.is_(False)).update({"used": True}, synchronize_session=False)
    result = {"user_id": buyer.id, "role": buyer.role}
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "El correo o la cédula ya están registrados. Revisa las cuentas.") from None
    return result


@router.post("/superadmin/internal-users")
def create_staff(
    payload: StaffCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    role = normalize_role(payload.role)

    if role not in STAFF_ROLES:
        raise HTTPException(
            status_code=400,
            detail="Rol inválido. Solo se permite admin, supervisor, logistics, marketing, pharmacy_admin o education_admin",
        )

    existing = db.query(models.User).filter(func.lower(models.User.email) == payload.email.strip().lower()).first()
    if existing:
        if role == "pharmacy_admin" and existing.role == "education_buyer":
            raise HTTPException(409, "Este correo tiene un perfil de compra. Usa Pasar a Mayu Team para revisarlo.")
        raise HTTPException(status_code=400, detail="El correo ya está registrado")

    if db.query(models.User).filter(models.User.cedula == payload.cedula.strip()).first():
        raise HTTPException(status_code=400, detail="La cédula ya está registrada")

    now = datetime.utcnow()

    new_staff = models.User(
        name=payload.name.strip(),
        email=payload.email.strip().lower(),
        password=hash_password(payload.password),
        phone=payload.phone.strip(),
        cedula=payload.cedula.strip(),
        city="N/A",
        address="N/A",
        reference="N/A",
        delivery_notes="N/A",
        phone_secondary=None,
        role=role,
        status="staff",
        membership_level=None,
        membership_active=False,
        is_active=True,
        accepted_terms=True,
        accepted_privacy_policy=True,
        accepted_digital_policy=True,
        accepted_terms_at=now,
        accepted_privacy_policy_at=now,
        accepted_digital_policy_at=now,
    )

    db.add(new_staff)
    db.commit()
    db.refresh(new_staff)

    return {
        "message": "Usuario staff creado correctamente",
        "user": user_response(new_staff),
    }


@router.get("/superadmin/internal-users")
def list_staff(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    users = (
        db.query(models.User)
        .filter(models.User.role.in_(VISIBLE_ROLES))
        .order_by(models.User.created_at.desc())
        .all()
    )

    items = []

    for u in users:
        item = user_response(u)
        ambassador_code = None

        if u.role == "ambassador":
            ambassador = db.query(models.Ambassador).filter(
                models.Ambassador.user_id == u.id
            ).first()

            if ambassador:
                ambassador_code = ambassador.ambassador_code

        item["ambassador_code"] = ambassador_code
        items.append(item)

    return {"items": items}


@router.put("/superadmin/internal-users/{user_id}")
def update_staff(
    user_id: int,
    payload: StaffUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    role = normalize_role(payload.role)

    if role not in STAFF_ROLES:
        raise HTTPException(
            status_code=400,
            detail="Rol inválido. Solo se permite admin, supervisor, logistics, marketing, pharmacy_admin o education_admin",
        )

    user = db.query(models.User).filter(models.User.id == user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if user.role not in STAFF_ROLES:
        raise HTTPException(status_code=400, detail="Solo se puede editar usuarios internos")

    if db.query(models.User).filter(
        models.User.email == payload.email.strip().lower(),
        models.User.id != user_id,
    ).first():
        raise HTTPException(status_code=400, detail="El correo ya está registrado por otro usuario")

    if db.query(models.User).filter(
        models.User.cedula == payload.cedula.strip(),
        models.User.id != user_id,
    ).first():
        raise HTTPException(status_code=400, detail="La cédula ya está registrada por otro usuario")

    user.name = payload.name.strip()
    user.email = payload.email.strip().lower()
    user.phone = payload.phone.strip()
    user.cedula = payload.cedula.strip()
    user.role = role

    db.commit()
    db.refresh(user)

    return {
        "message": "Usuario interno actualizado correctamente",
        "user": user_response(user),
    }


@router.put("/superadmin/internal-users/{user_id}/reset-password")
def reset_staff_password(
    user_id: int,
    payload: StaffPasswordResetRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    user = db.query(models.User).filter(models.User.id == user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    allowed_roles = {
        "admin",
        "supervisor",
        "logistics",
        "marketing",
        "pharmacy_admin",
        "education_admin",
        "ambassador",
        "member",
    }

    if user.role not in allowed_roles:
        raise HTTPException(status_code=400, detail="No se puede resetear la contraseña de este usuario desde aquí")

    user.password = hash_password(payload.new_password.strip())

    db.commit()
    db.refresh(user)

    return {
        "message": "Contraseña actualizada correctamente",
        "user_id": user.id,
        "email": user.email,
        "role": user.role,
    }


@router.put("/superadmin/users/{user_id}/reset-password")
def reset_any_user_password(
    user_id: int,
    payload: UserPasswordResetRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    user = db.query(models.User).filter(models.User.id == user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if user.role == "superadmin":
        raise HTTPException(status_code=403, detail="La clave del superadmin se cambia desde /superadmin/me/password")

    if not payload.new_password or payload.new_password.strip() == "":
        raise HTTPException(status_code=400, detail="La nueva contraseña es obligatoria")

    user.password = hash_password(payload.new_password.strip())

    db.commit()
    db.refresh(user)

    return {
        "message": "Contraseña actualizada correctamente",
        "user": user_response(user),
    }


@router.put("/superadmin/internal-users/{user_id}/status")
def update_staff_status(
    user_id: int,
    payload: StaffStatusUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    user = db.query(models.User).filter(models.User.id == user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if user.role == "superadmin":
        raise HTTPException(status_code=403, detail="No se puede desactivar el superadmin desde Control Maestro")

    allowed_roles = {
        "admin",
        "supervisor",
        "logistics",
        "marketing",
        "pharmacy_admin",
        "education_admin",
        "ambassador",
        "member",
    }

    if user.role not in allowed_roles:
        raise HTTPException(status_code=400, detail="No se puede activar o desactivar este usuario")

    user.is_active = payload.is_active

    db.commit()
    db.refresh(user)

    return {
        "message": "Estado actualizado correctamente",
        "user": user_response(user),
    }


@router.put("/superadmin/users/{user_id}/status")
def update_any_user_status(
    user_id: int,
    payload: UserStatusUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    user = db.query(models.User).filter(models.User.id == user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if user.role == "superadmin":
        raise HTTPException(status_code=403, detail="No se puede desactivar el superadmin")

    user.is_active = payload.is_active

    db.commit()
    db.refresh(user)

    return {
        "message": "Estado actualizado correctamente",
        "user": user_response(user),
    }


@router.delete("/superadmin/users/{user_id}")
def delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    user = db.query(models.User).filter(models.User.id == user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if user.role in PROTECTED_TEAM_ROLES:
        raise HTTPException(status_code=403, detail="No puedes eliminar usuarios del sistema Mayu Team")

    # Compatibilidad con versiones antiguas de Flutter que todavía llaman a
    # este endpoint. Usa el mismo borrado completo para no dejar referencias
    # huérfanas ni fallar por claves foráneas.
    return delete_user_full(user_id, db, current_user)


@router.delete("/superadmin/users/{user_id}/full-delete")
def delete_user_full(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_superadmin(current_user)

    user = db.query(models.User).filter(models.User.id == user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if user.role in PROTECTED_TEAM_ROLES:
        raise HTTPException(status_code=403, detail="No puedes eliminar usuarios internos del sistema")

    try:
        # Estos registros pueden existir incluso cuando la membresía está
        # inactiva y bloquean el DELETE final del usuario.
        # Los eventos deben eliminarse antes que sus destinatarios porque
        # ambos conservan claves foráneas hacia el socio.
        if hasattr(models, "MarketingEvent"):
            if hasattr(models, "MarketingCampaignRecipient"):
                db.query(models.MarketingEvent).filter(
                    models.MarketingEvent.recipient_id.in_(
                        db.query(models.MarketingCampaignRecipient.id).filter(
                            models.MarketingCampaignRecipient.user_id == user_id
                        )
                    )
                ).delete(synchronize_session=False)

            db.query(models.MarketingEvent).filter(
                models.MarketingEvent.user_id == user_id
            ).delete(synchronize_session=False)

        if hasattr(models, "MarketingCampaignRecipient"):
            db.query(models.MarketingCampaignRecipient).filter(
                models.MarketingCampaignRecipient.user_id == user_id
            ).delete(synchronize_session=False)

        if hasattr(models, "MarketingContact"):
            db.query(models.MarketingContact).filter(
                models.MarketingContact.user_id == user_id
            ).delete(synchronize_session=False)

        if hasattr(models, "MemberAppleWalletRegistration"):
            db.query(models.MemberAppleWalletRegistration).filter(
                models.MemberAppleWalletRegistration.card_id.in_(
                    db.query(models.MemberCard.id).filter(
                        models.MemberCard.user_id == user_id
                    )
                )
            ).delete(synchronize_session=False)

        if (user.role or "").strip().lower() == "member":
            db.query(models.NuveiRecurringAttempt).filter(
                models.NuveiRecurringAttempt.user_id == user_id
            ).delete(synchronize_session=False)
            db.query(models.NuveiMembershipCard).filter(
                models.NuveiMembershipCard.user_id == user_id
            ).delete(synchronize_session=False)

        orders = db.query(models.Order).filter(models.Order.user_id == user_id).all()

        for order in orders:
            if hasattr(models, "OrderTrackingHistory"):
                db.query(models.OrderTrackingHistory).filter(
                    models.OrderTrackingHistory.order_id == order.id
                ).delete(synchronize_session=False)

            db.query(models.OrderItem).filter(
                models.OrderItem.order_id == order.id
            ).delete(synchronize_session=False)

        db.query(models.MembershipPayment).filter(
            models.MembershipPayment.order_id.in_(
                db.query(models.Order.id).filter(models.Order.user_id == user_id)
            )
        ).delete(synchronize_session=False)

        db.query(models.Order).filter(
            models.Order.user_id == user_id
        ).delete(synchronize_session=False)

        db.query(models.MembershipPayment).filter(
            models.MembershipPayment.user_id == user_id
        ).delete(synchronize_session=False)

        db.query(models.MembershipPayment).filter(
            models.MembershipPayment.admin_verified_by == user_id
        ).update(
            {"admin_verified_by": None},
            synchronize_session=False,
        )

        selections = db.query(models.MonthlySelection).filter(
            models.MonthlySelection.user_id == user_id
        ).all()

        for selection in selections:
            db.query(models.MonthlySelectionItem).filter(
                models.MonthlySelectionItem.monthly_selection_id == selection.id
            ).delete(synchronize_session=False)

        db.query(models.MonthlySelection).filter(
            models.MonthlySelection.user_id == user_id
        ).delete(synchronize_session=False)

        db.query(models.MemberCard).filter(
            models.MemberCard.user_id == user_id
        ).delete(synchronize_session=False)

        db.query(models.Commission).filter(
            models.Commission.referred_user_id == user_id
        ).delete(synchronize_session=False)

        db.query(models.AmbassadorReferral).filter(
            models.AmbassadorReferral.user_id == user_id
        ).delete(synchronize_session=False)

        ambassador = db.query(models.Ambassador).filter(
            models.Ambassador.user_id == user_id
        ).first()

        if ambassador:
            db.query(models.AmbassadorReferral).filter(
                models.AmbassadorReferral.ambassador_id == ambassador.id
            ).delete(synchronize_session=False)

            db.query(models.Commission).filter(
                models.Commission.ambassador_id == ambassador.id
            ).delete(synchronize_session=False)

            db.query(models.Ambassador).filter(
                models.Ambassador.id == ambassador.id
            ).delete(synchronize_session=False)

        db.delete(user)
        db.commit()

        return {
            "message": "Usuario eliminado completamente",
            "user_id": user_id,
        }

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error eliminando usuario: {str(e)}",
        )
