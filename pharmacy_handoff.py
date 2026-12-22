"""Continue one verified, rejected PayPhone reservation via the existing WhatsApp queue."""
import json
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

import models
from pharmacy_stock_launch import was_test

PENDING = "whatsapp_pending"
CLOSED = {"cancelled", "returned", "refunded"}
CONTACT = "https://wa.me/593960245139?text="
HEADERS = {"Cache-Control":"no-store", "Referrer-Policy":"no-referrer"}


def eligible(payment, raw):
    """Only a provider refusal, never an operator cancellation, error or abandoned cart."""
    if (payment.paid_at or payment.admin_verified or payment.order_id or raw.get("approval_after_decline")
            or not payment.paypal_order_id or payment.currency != "USD"):
        return False
    release = raw.get("pharmacy_decline") or {}
    return payment.status == "provider_failed" or (
        payment.status == "not_confirmed" and release.get("source") == "payphone_sale"
        and release.get("inventory_released") is True)


def link(order):
    products = [f"{item.quantity} × {item.product_name_snapshot}" for item in order.items]
    message = (f"Hola, Farmacia Mayu. Quiero continuar por WhatsApp el pedido {order.order_code}. "
               "PayPhone rechazó el intento.\n" + "\n".join(products)
               + f"\nTotal del pedido: USD {order.total:.2f}. "
               "Por favor, verifiquen que no haya un cobro anterior antes de indicarme cómo pagar.")
    return CONTACT + quote(message, safe="")


def receipt(payment, order):
    if order and order.admin_verified and order.payment_status == "paid" and order.status not in CLOSED:
        return "paid", "Compra confirmada", "Tu pago está confirmado. Revisa tu correo."
    if order and order.status in CLOSED:
        return "declined", "Pedido cerrado", "Este pedido ya está cerrado. No vuelvas a pagar."
    if payment.status == PENDING and order and order.payment_status == "pending":
        return "review", "Pago pendiente por WhatsApp", (
            "Farmacia conserva tu pedido. Envía el mensaje a la asesora. No vuelvas a usar el enlace de PayPhone.")
    return "review", "Pago en revisión", "Farmacia verificará el cobro. No vuelvas a pagar."


def request_transfer(db, p, checkout, lookup):
    from marketplace_paypal import pharmacy_order_for_payment, _materialize_pharmacy_order
    raw = json.loads(p.raw_payload)
    if not checkout.get("attempted_at") or was_test(db, payment_id=p.id):
        raise HTTPException(409, "Reserva no habilitada.")
    if p.status == PENDING:
        order = pharmacy_order_for_payment(db, p, lock=True)
        if not order or order.status != "created" or order.payment_status != "pending":
            raise HTTPException(409, "Revisa el pedido con Farmacia.")
        return order
    if not eligible(p, raw) or pharmacy_order_for_payment(db, p, lock=True):
        raise HTTPException(409, "No se puede iniciar otro pago.")
    # A declined link might have been retried in another tab since the last poll.
    evidence = lookup(p.paypal_order_id, p.amount, p.currency)
    if not evidence or evidence[0] != "provider_failed":
        if evidence and evidence[0] == "provider_review" and p.status == "provider_failed":
            p.status = "provider_review"
            db.commit()
        elif evidence and evidence[0] == "provider_review":
            raw["approval_after_decline"] = {"at": datetime.utcnow().isoformat(), "source":"sale"}
            p.raw_payload = json.dumps(raw)
            db.commit()
        raise HTTPException(409, "Farmacia debe revisar el pago.")
    if p.created_at < datetime.utcnow() - timedelta(days=1):
        raise HTTPException(409, "Revisa la reserva con Farmacia.")
    stamp = {"from":"payphone", "to":"whatsapp", "at":datetime.utcnow().isoformat(),
             "released":p.status == "not_confirmed", "result":"provider_failed"}
    order = _materialize_pharmacy_order(p, db, None, transfer=stamp)
    if not order:
        raise HTTPException(409, "No se pudo comprobar el pedido.")
    p.status = PENDING
    p.raw_payload = json.dumps({"previous_payload":p.raw_payload, "payphone_handoff":stamp})
    db.commit()
    return order


def transfer_response(db, payment, checkout, lookup):
    from routers.payphone import pharmacy_advisor_url
    try:
        order = request_transfer(db, payment, checkout, lookup)
        return RedirectResponse(link(order), status_code=303, headers=HEADERS)
    except HTTPException:
        db.rollback()
        url = pharmacy_advisor_url(payment.paypal_order_id, verify_only=True)
        return HTMLResponse('<!doctype html><html lang="es"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Verifica tu pedido · Mayu</title><main style="font:17px/1.5 system-ui;max-width:32rem;margin:8vh auto;padding:1rem;color:#163830">'
            '<h1>Revisa tu pedido con Farmacia</h1><p>Necesitamos comprobar el pago o la disponibilidad. '
            'No vuelvas a pagar hasta que una asesora lo verifique.</p>'
            f'<a style="color:#006356" rel="noreferrer" href="{url}">Consultar por WhatsApp</a><p>'
            '<a href="https://mayuecuador.com/marketplacemayu/">Volver al Marketplace</a></p></main></html>',
            status_code=409,headers=HEADERS)


def mark_review(db, p, order):
    """A later provider approval takes priority over the requested channel."""
    from notification_service import add_tracking_history
    p.status = "provider_review"
    order.payment_method = "payphone"
    order.payment_status = "provider_review"
    add_tracking_history(db, order, "provider_review",
        "PayPhone registró un cobro posterior. No cobrar por WhatsApp. Revisar en PayPhone.", None)


def prepare_admin_action(db, payment, order, *, cancel, actor):
    from routers.payphone import provider_sale_outcome
    if (not payment or payment.status != PENDING or payment.admin_verified or payment.paid_at
            or payment.order_id or payment.paypal_order_id != order.order_code
            or payment.provider != "payphone" or payment.payment_type != "marketplace_pharmacy"
            or order.payment_method != "whatsapp" or order.payment_status != "pending"
            or round(payment.amount * 100) != round(order.total * 100)):
        raise HTTPException(409, "Actualiza los pedidos y revisa el canal de pago.")
    evidence = provider_sale_outcome(payment.paypal_order_id, payment.amount, payment.currency)
    if not evidence:
        raise HTTPException(409, "No se pudo verificar PayPhone. No repitas el cobro. Inténtalo más tarde.")
    if evidence[0] != "provider_failed":
        mark_review(db,payment,order)
        db.commit()
        raise HTTPException(409, "PayPhone registra un cobro. No cobres por WhatsApp. Actualiza y verifica en PayPhone.")
    # Keep the original provider outcome in the audit record. Only the order
    # represents the sale. Never label this as a paid PayPhone transaction.
    payment.status = "whatsapp_cancelled" if cancel else "whatsapp_confirmed"
    payment.raw_payload = json.dumps({"previous_payload":payment.raw_payload,
        "whatsapp_resolution":{"by":actor, "at":datetime.utcnow().isoformat(),"cancelled":cancel}})
