"""Deadline for new pharmacy checkouts. All transitions lock the payment first."""
import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from pharmacy_stock_launch import was_test
import models
from database import SessionLocal
from marketplace_paypal import get_original_payment_payload

WAITING = "awaiting_payphone_attempt"
EXPIRED = "rejected_no_attempt"
WINDOW = timedelta(minutes=15)
EXPIRED_TEXT = "Orden rechazada. Pasaron 15 minutos sin iniciar el pago. El inventario reservado se liberó."
PUBLIC_MARKETPLACE = "https://mayuecuador.com/marketplacemayu/"
CHECKOUT_BASE = "https://mayu-wellness-backend-v1.onrender.com/payphone/marketplace/reservas"
log = logging.getLogger(__name__)


def utcnow():
    # Existing payment.created_at is UTC, stored without a timezone.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def check_key(payment, key):
    checkout = get_original_payment_payload(payment).get("checkout_window", {}) if payment else {}
    if not checkout.get("key_hash") or not hmac.compare_digest(checkout["key_hash"], digest(key)):
        raise HTTPException(404, "Reserva no encontrada.")
    return checkout


def expire_locked(db, payment, now, restore_inventory):
    if (payment.status != WAITING or payment.provider != "payphone" or payment.payment_type != "marketplace_pharmacy"
            or payment.created_at + WINDOW > now):
        return False
    original = get_original_payment_payload(payment)
    if (not original.get("checkout_window", {}).get("key_hash") or payment.admin_verified or payment.paid_at
            or payment.order_id or original.get("payphone") or original.get("checkout_window", {}).get("attempted_at")):
        return False
    # WAITING is issued only by the gated checkout. No provider link or
    # payment order can have been issued while it is in this state.
    historical = was_test(db, payment_id=payment.id)
    if not historical and not restore_inventory(db, original["marketplace"]):
        raise HTTPException(409, "No se pudo comprobar el inventario reservado.")
    payment.status = EXPIRED
    payment.raw_payload = json.dumps({"previous_payload": payment.raw_payload,
        "pharmacy_expiry": {"reason": "no_payment_attempt", "expired_at": (payment.created_at + WINDOW).isoformat(),
                            "released_at": None if historical else now.isoformat(), "inventory_released": not historical, "prelaunch_test": historical}})
    return True


def sweep(restore_inventory, sessions=SessionLocal, now=None):
    now = now or utcnow()
    cursor = 0
    released = 0
    while True:
        with sessions() as db:
            ids = [p.id for p in db.query(models.MembershipPayment.id).filter(
                models.MembershipPayment.id > cursor, models.MembershipPayment.status == WAITING,
                models.MembershipPayment.provider == "payphone",
                models.MembershipPayment.payment_type == "marketplace_pharmacy",
                models.MembershipPayment.created_at <= now - WINDOW,
            ).order_by(models.MembershipPayment.id).limit(100)]
        if not ids:
            return released
        for pid in ids:
            with sessions() as db:
                try:
                    p = db.query(models.MembershipPayment).filter_by(id=pid).with_for_update(skip_locked=True).first()
                    if p and expire_locked(db, p, now, restore_inventory):
                        db.commit()
                        released += 1
                except Exception:
                    db.rollback()
                    log.exception("Cannot expire pharmacy reservation id=%s", pid)
        cursor = ids[-1]
