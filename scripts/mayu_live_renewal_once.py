"""Prueba Mayu: vista previa sin cobro; envío solo con confirmación humana."""
import argparse
import json
from datetime import datetime

from database import SessionLocal
from models import NuveiMembershipCard, NuveiRecurringAttempt, User
import nuvei_membership as nuvei


INITIAL_ID = "MD-18353122"
REFERENCE = "MWC-MAYU-ONCE-MD-18353122"
AMOUNT = 1.00


def eligible(db, *, lock=False):
    query = db.query(NuveiRecurringAttempt).filter_by(transaction_id=INITIAL_ID)
    if lock:
        query = query.with_for_update()
    initial = query.one_or_none()
    if not initial or not (
        initial.attempt_type == "subscription"
        and initial.status in nuvei.SUCCESS_STATUSES
        and initial.status_detail == 3
        and initial.membership_payment_id
        and json.loads(initial.request_payload or "{}").get("mayu_live_signup") is True
    ):
        raise SystemExit("No se encontró la afiliación aprobada en Mayu live.")
    if db.query(NuveiRecurringAttempt.id).filter(
        NuveiRecurringAttempt.user_id == initial.user_id,
        NuveiRecurringAttempt.attempt_type == "subscription_renewal",
    ).first():
        raise SystemExit("Ya hay un intento de renovación. No se enviará otro.")
    card = db.query(NuveiMembershipCard).filter_by(
        id=initial.card_id, user_id=initial.user_id, is_active=True, is_default=True
    ).one_or_none()
    user = db.query(User).filter_by(
        id=initial.user_id, role="member", is_active=True, membership_active=True
    ).one_or_none()
    if not card or not user or card.status != "valid":
        raise SystemExit("La tarjeta original no está activa y válida para este socio.")
    return user, card


@nuvei._mayu_signup_route
def send_once():
    with SessionLocal() as db:
        user, card = eligible(db, lock=True)
        month, year = nuvei.current_cycle()
        payload = {
            "user": {
                "id": nuvei.nuvei_user_id_for_card(user, card),
                "email": user.email,
                "phone": user.phone,
            },
            "order": nuvei.nuvei_order(AMOUNT, "Mayu prueba única de renovación", REFERENCE),
            "card": {"token": nuvei.token_for_provider(card)},
        }
        attempt = NuveiRecurringAttempt(
            user_id=user.id, card_id=card.id, dev_reference=REFERENCE,
            amount=AMOUNT, currency="USD", month=month, year=year,
            attempt_type="subscription_renewal", status="created",
            request_payload=json.dumps({"mayu_live_signup": True, "manual_once": True}),
        )
        db.add(attempt)
        db.flush()
        attempt_id = attempt.id
        db.commit()  # La reserva única sobrevive a un timeout o caída.
        try:
            response = nuvei.nuvei_request("POST", "/v2/transaction/debit/", payload)
        except Exception:
            nuvei.notify_nuvei_attempt("Renovación de prueba: resultado no confirmado", attempt)
            raise SystemExit("Respuesta no confirmada. No reintente: revise " + REFERENCE) from None
        tx = response.get("transaction") or response
        attempt = db.query(NuveiRecurringAttempt).filter_by(id=attempt_id).with_for_update().one()
        if not attempt.membership_payment_id:
            attempt.transaction_id = tx.get("id")
            attempt.authorization_code = tx.get("authorization_code")
            attempt.status = str(tx.get("status") or "unknown")
            attempt.status_detail = nuvei.status_detail_as_int(tx.get("status_detail"))
            attempt.response_payload = json.dumps(nuvei._sanitize(response))
            attempt.charged_at = datetime.utcnow()
            if nuvei.is_nuvei_success(response):
                if not tx.get("id") or round(float(tx.get("amount") or 0), 2) != AMOUNT:
                    raise SystemExit("Respuesta no coincide con $1,00. Revise " + REFERENCE)
                payment = nuvei.create_payment_from_success(db, user, attempt, response)
                nuvei.reconcile_subscription_renewal(db, payment, sync_wallet=True)
        db.commit()
        nuvei.notify_nuvei_attempt("Resultado de renovación de prueba", attempt)
        print(f"Estado Nuvei: {attempt.status}. Referencia: {REFERENCE}. No reintentar.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--confirmar", action="store_true")
    args = parser.parse_args()
    with SessionLocal() as db:
        eligible(db)
    print(f"Nuvei producción — afiliación {INITIAL_ID} — un débito de USD 1,00.")
    if not args.confirmar:
        print("Vista previa: no se envió ningún débito.")
        return
    if input(f"Escriba COBRAR 1 {INITIAL_ID} para autorizar: ") != f"COBRAR 1 {INITIAL_ID}":
        raise SystemExit("Cancelado; sin débito.")
    send_once()


if __name__ == "__main__":
    main()
