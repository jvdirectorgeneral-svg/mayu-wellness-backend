"""Second step and self-service recovery scoped to Mayu Team."""
import hashlib
import hmac
import json
import math
import os
import secrets
from datetime import datetime, timedelta, timezone

import resend
from fastapi import HTTPException
from pydantic import BaseModel, EmailStr, Field

import auth
import models

STAFF = frozenset({"admin", "superadmin", "supervisor", "logistics", "pharmacy_logistics",
                   "marketing", "pharmacy_admin", "education_admin"})
# Ambassadors can also use the staff screen. Their separate portal keeps its own login.
SCREEN_ROLES = STAFF | {"ambassador"}
LIFETIME = timedelta(minutes=10)
COOLDOWN = timedelta(minutes=1)
WINDOW = timedelta(minutes=15)
GENERIC = "Si el correo pertenece a una cuenta activa del equipo, recibirás un código."
INVALID = "Código incorrecto o vencido. Comprueba el último correo o solicita otro código."
LIMIT = "Demasiados intentos. Espera 15 minutos y vuelve a intentarlo."


class VerifyLogin(BaseModel):
    challenge_id: str = Field(min_length=32, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$')
    code: str = Field(pattern=r'^[0-9]{6}$')


class Recovery(BaseModel):
    email: EmailStr
    team_access_code: str = Field(min_length=1, max_length=256)


class Reset(Recovery):
    code: str = Field(pattern=r'^[0-9]{6}$')
    new_password: str = Field(min_length=12, max_length=128)


def role(user):
    return (user.role or "").strip().lower()


def _mac(*values):
    data = json.dumps(values, separators=(",", ":")).encode()
    return hmac.new(auth.SECRET_KEY.encode(), data, hashlib.sha256).hexdigest()


def session_stamp(user):
    return _mac("mayu-team-session-v1", user.id, user.email, role(user), user.password)


def session_current(user, claims):
    stamp = claims.get("team_verified")
    if role(user) not in STAFF and stamp is None:
        return True
    return bool(user.is_active and isinstance(stamp, str)
                and secrets.compare_digest(stamp, session_stamp(user)))


def _digest(user, challenge, code):
    return _mac("mayu-team-code-v1", session_stamp(user), challenge.purpose, challenge.handle, code)


def send_code(email, purpose, code):
    action = "ingresar a Mayu Team" if purpose == "login" else "cambiar tu contraseña de Mayu Team"
    subject = "Código de ingreso · Mayu Team" if purpose == "login" else "Cambio de contraseña · Mayu Team"
    body = f"""<div style="background:#f1f6f5;padding:28px 12px;font:16px/1.55 Arial;color:#163632">
    <div style="max-width:460px;margin:auto;border-radius:16px;background:white;overflow:hidden">
    <div style="background:#005750;color:white;font-size:22px;padding:18px 26px">Mayu Team</div>
    <div style="padding:8px 26px 22px">
    <p>Usa este código para {action}.</p>
    <div style="background:#e8f6f3;border-radius:12px;text-align:center;color:#005750;font-size:32px;font-weight:bold;letter-spacing:6px;padding:14px">{code}</div>
    <p>Vence en 10 minutos y solo puedes usarlo una vez. No lo compartas con nadie.</p>
    <p style="font-size:14px;color:#476560">Si no lo solicitaste, ignora este correo y avisa al administrador de Mayu.</p>
    </div></div></div>"""
    try:
        resend.api_key = os.environ["RESEND_API_KEY"]
        resend.Emails.send({"from": os.environ.get("FROM_EMAIL", "onboarding@resend.dev"),
                            "to": [email], "subject": subject, "html": body})
    except Exception:
        # Provider exceptions can contain request details. Never return or log them.
        raise HTTPException(503, "No se pudo enviar el correo. Inténtalo de nuevo.") from None


def lock_user(db, **lookup):
    return db.query(models.User).filter_by(**lookup).with_for_update().populate_existing().first()


def _challenge(db, user, purpose):
    return (db.query(models.TeamEmailChallenge).filter_by(user_id=user.id, purpose=purpose)
            .with_for_update().populate_existing().first())


def _check_lock(row, now):
    if row.locked_until and row.locked_until > now:
        raise HTTPException(429, LIMIT)


def issue(db, user, purpose):
    """Caller holds the account lock. Never replace a working code on delivery failure."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    row = _challenge(db, user, purpose)
    if row:
        _check_lock(row, now)
        if now < row.issued_at + COOLDOWN:
            # Reopen the prompt after cancellation or a lost response, without another email.
            if purpose == "login" and row.digest and row.expires_at > now:
                return {"challenge_id": row.handle,
                        "expires_in": math.ceil((row.expires_at - now).total_seconds()),
                        "retry_after": math.ceil((row.issued_at + COOLDOWN - now).total_seconds())}
            raise HTTPException(429, "Espera un minuto antes de solicitar otro código.")
        if now >= row.window_start + WINDOW:
            row.window_start, row.sends = now, 0
        if row.sends >= 4:
            raise HTTPException(429, LIMIT)
        if now >= row.expires_at:
            row.failures = 0
    else:
        row = models.TeamEmailChallenge(user_id=user.id, purpose=purpose,
                                        window_start=now, sends=0, failures=0)
        db.add(row)
    code = f"{secrets.randbelow(1_000_000):06d}"
    handle = secrets.token_urlsafe(32)
    row.handle = handle
    row.issued_at, row.expires_at = now, now + LIFETIME
    row.sends += 1
    row.digest = _digest(user, row, code)
    db.flush()
    try:
        send_code(user.email, purpose, code)
    except HTTPException:
        db.rollback()
        raise
    db.commit()
    return {"challenge_id": handle, "expires_in": int(LIFETIME.total_seconds())}


def request_reset(sessions, email):
    # Run after the same response for every address, including unknown / disabled users.
    with sessions() as db:
        user = lock_user(db, email=email)
        if user and user.is_active and role(user) in SCREEN_ROLES:
            try:
                issue(db, user, "reset")
            except HTTPException:
                db.rollback()


def consume(db, user, purpose, code, handle=None):
    if not user or not user.is_active or role(user) not in SCREEN_ROLES:
        raise HTTPException(400, INVALID)
    row = _challenge(db, user, purpose)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if not row or (handle and not secrets.compare_digest(handle, row.handle)):
        raise HTTPException(400, INVALID)
    _check_lock(row, now)
    if not row.digest or row.expires_at <= now:
        raise HTTPException(400, INVALID)
    if not secrets.compare_digest(row.digest, _digest(user, row, code)):
        row.failures += 1
        blocked = row.failures >= 5
        if blocked:
            row.digest = None
            row.locked_until = now + WINDOW
        db.commit()
        raise HTTPException(429 if blocked else 400, LIMIT if blocked else INVALID)
    row.digest, row.failures = None, 0


def verify_login(db, payload):
    user_id = (db.query(models.TeamEmailChallenge.user_id)
               .filter_by(handle=payload.challenge_id, purpose="login").scalar())
    if not user_id:
        raise HTTPException(400, INVALID)
    user = lock_user(db, id=user_id)
    consume(db, user, "login", payload.code, payload.challenge_id)
    stamp = session_stamp(user)
    db.commit()
    return user, stamp


def change_password(db, payload):
    password = payload.new_password
    if password.strip() != password or len(password.strip()) < 12:
        raise HTTPException(400, "Usa al menos 12 caracteres, sin espacios al inicio ni al final.")
    user = lock_user(db, email=payload.email.strip().lower())
    consume(db, user, "reset", payload.code)
    user.password = auth.hash_password(password)
    login = _challenge(db, user, "login")
    if login:
        # The new password must work immediately, even after a recent login attempt.
        db.delete(login)
    db.query(models.PasswordResetCode).filter_by(email=user.email, used=False).update(
        {"used": True}, synchronize_session=False)
    db.commit()
    return {"message": "Contraseña actualizada. Ingresa con tu nueva contraseña."}
