"""Hosted PayPal Checkout for Farmacia. No card details or redirect statuses are accepted."""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from typing import Annotated, Literal, Optional
from urllib.parse import urlsplit
import json
import os
import re

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import Field, StrictInt, UUID4
import requests
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import marketplace as market
from database import SessionLocal, get_db
from dependencies import get_checkout_user
from models import MarketplaceOrder, PharmacyPayPalCheckout as Checkout, User
from pharmacy_stock_release import restore_pharmacy_reservation

PREFIX = "/payments/paypal/pharmacy"
BACK = "https://mayu-wellness-backend-v1.onrender.com" + PREFIX
STORE = "https://mayuecuador.com/marketplacemayu/"
API = "https://api-m.paypal.com"
RECEIVER = "jvdirectorgeneral@mayuecuador.com"
router = APIRouter(prefix=PREFIX, tags=["PayPal Farmacia"])


class Cart(market.MarketplaceOrderCreate):
    checkout_id: UUID4
    checkout_total_cents: StrictInt = Field(gt=0)
    payment_method: Literal["paypal"] = "paypal"
    currency: Literal["USD"] = "USD"
    item_type: Literal["pharmacy"] = "pharmacy"
    customer_name: str = Field(alias="buyer_name")
    customer_email: str = Field(alias="buyer_email", pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    customer_phone: str = Field(alias="buyer_phone")
    address: str = Field(pattern=r"\S", max_length=600)
    city: str


def configured():
    # Never fall back to the subscriptions/education account or sandbox.
    return os.getenv("PHARMACY_PAYPAL_MODE") == "live" and all(
        (os.getenv("PHARMACY_PAYPAL_" + key) or "").strip() for key in ("CLIENT_ID", "CLIENT_SECRET")
    )


@router.get("/availability")
def availability():
    return {"enabled": configured()}


class ProviderError(Exception):
    pass


class CaptureDeclined(ProviderError):
    """The capture request was definitively rejected, not just interrupted."""


def request(method, path, **kwargs):
    try:
        response = requests.request(method, API + path, timeout=(3, 8), allow_redirects=False, **kwargs)
        if method == "POST" and path.endswith("/capture") and response.status_code == 422:
            problem = response.json()
            issues = {item.get("issue") for item in problem.get("details", []) if isinstance(item, dict)}
            if issues & {"INSTRUMENT_DECLINED", "PAYMENT_DENIED", "PAYEE_BLOCKED_TRANSACTION",
                         "TRANSACTION_BLOCKED_BY_PAYEE", "COMPLIANCE_VIOLATION", "PAYER_CANNOT_PAY"}:
                raise CaptureDeclined()
        if response.status_code in (200, 201, 202):
            body = response.json()
            if isinstance(body, dict):
                return body
    except (requests.RequestException, ValueError):
        pass
    # Never propagate provider response bodies, auth headers or request details.
    raise ProviderError()


def authorize():
    if not configured():
        raise ProviderError()
    result = request("POST", "/v1/oauth2/token", data={"grant_type": "client_credentials"},
                     auth=(os.getenv("PHARMACY_PAYPAL_CLIENT_ID"), os.getenv("PHARMACY_PAYPAL_CLIENT_SECRET")))
    if not result.get("access_token"):
        raise ProviderError()
    return {"Authorization": "Bearer " + result["access_token"], "Prefer": "return=representation"}


def digest(value):
    return sha256(str(value).encode()).hexdigest()


def valid_amount(amount, order):
    try:
        return (amount["currency_code"] == order.currency == "USD"
                and Decimal(amount["value"]) == Decimal(str(order.total)) > 0)
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return False


def checked_unit(remote, order, checkout):
    units = remote.get("purchase_units")
    if (remote.get("id") != checkout.provider_order or remote.get("intent") != "CAPTURE"
            or not isinstance(units, list) or len(units) != 1 or not isinstance(units[0], dict)):
        raise ProviderError()
    unit = units[0]
    seller = unit.get("payee") or {}
    if (unit.get("reference_id") != order.order_code or unit.get("invoice_id") != order.order_code
            or not valid_amount(unit.get("amount"), order)
            or str(seller.get("email_address")).lower() != RECEIVER
            or not seller.get("merchant_id")
            or checkout.merchant_id and checkout.merchant_id != seller["merchant_id"]):
        raise ProviderError()
    return unit


def create_remote(order, checkout, headers):
    city, _, province = order.city.strip().rpartition(", ")
    # PayPal selects the merchant from the server's OAuth app. Verify that
    # merchant independently instead of accepting a receiver from the browser.
    unit = {
        "reference_id": order.order_code, "invoice_id": order.order_code,
        "description": "Marketplace Farmacia Mayu",
        "amount": {"currency_code": "USD", "value": f"{order.total:.2f}"},
        "shipping": {"name": {"full_name": order.customer_name[:300]}, "address": {
            "country_code": "EC", "admin_area_1": province, "admin_area_2": city,
            "address_line_1": order.address[:300],
            **({"address_line_2": order.address[300:]} if len(order.address) > 300 else {}),
        }},
    }
    data = {"intent": "CAPTURE", "purchase_units": [unit],
            "payment_source": {"paypal": {"experience_context": {
                "user_action": "PAY_NOW", "landing_page": "BILLING",
                "shipping_preference": "SET_PROVIDED_ADDRESS",
                "return_url": BACK + "/volver", "cancel_url": BACK + "/cancelado",
            }}}}
    remote = request("POST", "/v2/checkout/orders", json=data,
                     headers={**headers, "PayPal-Request-Id": digest("create-" + order.order_code)[:32]})
    identifier = remote.get("id")
    if not isinstance(identifier, str) or not re.fullmatch("[A-Z0-9]{8,32}", identifier):
        raise ProviderError()
    checkout.provider_order = identifier
    details = request("GET", "/v2/checkout/orders/" + identifier, headers=headers)
    checkout.merchant_id = checked_unit(details, order, checkout)["payee"]["merchant_id"]
    if details.get("status") not in {"CREATED", "PAYER_ACTION_REQUIRED"}:
        raise ProviderError()
    for link in remote.get("links", []):
        if link.get("rel") in {"payer-action", "approve"}:
            url = urlsplit(link.get("href", ""))
            if url.scheme == "https" and url.netloc == "www.paypal.com":
                checkout.approval_url = url.geturl()
                return
    raise ProviderError()


def outcome(order):
    if order.status in {"cancelled", "returned", "refunded"}:
        return "declined"
    if order.admin_verified and order.payment_status == "paid":
        return "paid"
    return "review" if order.payment_status == "provider_review" else "pending"


def receipt(checkout, order, payload, cart_hash):
    if checkout.cart_hash != cart_hash:
        raise HTTPException(409, "La solicitud ya se utilizó para otro carrito.")
    if (not checkout.approval_url or order.payment_status != "pending"
            or checkout.expires_at <= datetime.utcnow() or order.status != "created"):
        raise HTTPException(409, "Revisa el estado del pedido antes de volver a pagar.")
    return {"clientTransactionId": order.order_code, "payment_url": f"{BACK}/pagar#{payload.checkout_id}",
            "status_url": f"{BACK}/reservas/{order.id}#{payload.checkout_id}"}


@router.post("/create-cart-order")
def create(payload: Cart, db: Session = Depends(get_db),
           buyer: Annotated[Optional[User], Depends(get_checkout_user)] = None):
    if not configured():
        raise HTTPException(503, "PayPal no está disponible. Elige otra forma de pago.")
    key = digest(payload.checkout_id)
    cart_hash = digest((buyer.id if buyer else None, payload.model_dump_json()))
    previous = db.query(Checkout).filter_by(request_hash=key).first()
    if previous:
        return receipt(previous, db.get(MarketplaceOrder, previous.order_id), payload, cart_hash)
    try:
        market.validate_shipping_channel(payload.city, "paypal")
        market.checkout_consent(payload.checkout_privacy_version)
        if not payload.items:
            raise HTTPException(400, "El carrito está vacío.")
        # Do not take an inventory lock during OAuth.
        headers = authorize()
        order = market.reserve_marketplace_order(payload, db, buyer, channel="paypal")
        now = datetime.utcnow()
        checkout = Checkout(order_id=order.id, request_hash=key, cart_hash=cart_hash,
                            expires_at=now + timedelta(minutes=15), next_check=now + timedelta(seconds=10))
        db.add(checkout)
        db.flush()
        create_remote(order, checkout, headers)
        answer = receipt(checkout, order, payload, cart_hash)
        db.commit()
    except IntegrityError:
        db.rollback()
        previous = db.query(Checkout).filter_by(request_hash=key).first()
        if previous:
            return receipt(previous, db.get(MarketplaceOrder, previous.order_id), payload, cart_hash)
        raise HTTPException(409, "Actualiza el carrito.") from None
    except ProviderError:
        db.rollback()
        raise HTTPException(502, "No se pudo iniciar PayPal. Elige otra forma de pago.") from None
    except Exception:
        db.rollback()
        raise
    market.notify_pharmacy_new_order(reference=order.order_code, channel="PayPal",
                                     total=order.total, created_at=order.created_at)
    market.send_marketplace_order_received_email(order)
    return answer


@router.get("/pagar", include_in_schema=False)
def payment_page():
    nonce = token_urlsafe(24)
    page = Path(__file__).with_name("templates") / "pharmacy_paypal_checkout.html"
    paypal = "https://*.paypal.com https://*.paypalobjects.com"
    policy = (
        f"default-src 'none'; script-src 'nonce-{nonce}' {paypal}; "
        f"style-src 'nonce-{nonce}' {paypal}; connect-src 'self' {paypal}; "
        f"frame-src {paypal}; img-src data: {paypal}; font-src {paypal}; "
        f"form-action {paypal}; frame-ancestors 'none'; base-uri 'none'"
    )
    return HTMLResponse(page.read_text(encoding="utf-8").replace("__NONCE__", nonce),
                        headers={"Content-Security-Policy": policy, "Cache-Control": "no-store",
                                 "Referrer-Policy": "no-referrer"})


@router.post("/pagar", include_in_schema=False)
def payment_options(key: UUID4 = Form(...), db: Session = Depends(get_db)):
    # A read-only view of the existing reservation. Both SDK buttons reuse the
    # verified PayPal order. Only reconcile() may capture it or release stock.
    checkout = db.query(Checkout).filter_by(request_hash=digest(key)).first()
    order = db.get(MarketplaceOrder, checkout.order_id) if checkout else None
    if not order or order.payment_method != "paypal" or order.currency != "USD":
        raise HTTPException(404, "Reserva no encontrada.")
    state = outcome(order)
    if state != "pending":
        return {"state": state}
    if order.payment_status != "pending" or order.status != "created" or checkout.capture_id:
        return {"state": "processing"}
    seconds = int((checkout.expires_at - datetime.utcnow()).total_seconds())
    if seconds <= 0:
        return {"state": "expired"}
    if (not configured() or not checkout.provider_order or not checkout.merchant_id
            or not checkout.approval_url or not checkout.next_check):
        raise HTTPException(503, "No se pudo cargar PayPal.")
    return {"state": "pending", "reference": order.order_code,
            "total": f"{order.total:.2f}", "seconds": seconds,
            "orderID": checkout.provider_order,
            "clientID": os.getenv("PHARMACY_PAYPAL_CLIENT_ID"),
            "approvalUrl": checkout.approval_url}


@router.post("/reservas/{order_id}/estado")
def status(order_id: int, key: UUID4 = Form(...), db: Session = Depends(get_db)):
    checkout = db.query(Checkout).filter_by(order_id=order_id, request_hash=digest(key)).first()
    if not checkout:
        raise HTTPException(404, "Reserva no encontrada.")
    order = db.get(MarketplaceOrder, order_id)
    return {"reference": order.order_code, "outcome": outcome(order)}


def release(db, checkout, order):
    raw = json.loads(order.raw_payment_payload)
    ledger = raw["marketplace"]
    if not restore_pharmacy_reservation(db, ledger):
        raise ProviderError()
    ledger["inventory_reserved"] = False
    order.raw_payment_payload = json.dumps(raw)
    order.status, order.payment_status = "cancelled", "not_confirmed"
    checkout.next_check = None


def lock_pair(db, order_id):
    checkout = db.query(Checkout).filter_by(order_id=order_id).populate_existing().with_for_update().one()
    order = db.query(MarketplaceOrder).filter_by(id=order_id).populate_existing().with_for_update().one()
    return checkout, order


def reconcile(db, order_id):
    checkout, order = lock_pair(db, order_id)
    now = datetime.utcnow()
    if checkout.next_check is None:
        return
    if order.status != "created" or order.payment_method != "paypal" or outcome(order) != "pending":
        checkout.next_check = None
        return
    # Only this service can capture. Expire an unclaimed authorization locally,
    # never a capture in flight or a payment of uncertain outcome.
    if order.payment_status == "pending" and checkout.expires_at <= now:
        release(db, checkout, order)
        return
    headers = authorize()
    path = "/v2/checkout/orders/" + checkout.provider_order
    remote = request("GET", path, headers=headers)
    unit = checked_unit(remote, order, checkout)
    if remote.get("status") == "APPROVED" and not unit.get("payments"):
        if order.payment_status == "provider_pending":
            return
        if order.payment_status == "pending" and datetime.utcnow() >= checkout.expires_at:
            release(db, checkout, order)
            return
        if order.payment_status == "pending":
            # Durable fence before the network call. Manual cancellation is
            # blocked during an ambiguous capture. Retries reuse the same ID.
            order.payment_status = "capturing"
            db.commit()
            checkout, order = lock_pair(db, order_id)
        if order.payment_status != "capturing" or datetime.utcnow() >= checkout.expires_at:
            return
        declined = False
        try:
            request("POST", path + "/capture", json={},
                    headers={**headers, "PayPal-Request-Id": digest("capture-" + order.order_code)[:32]})
        except CaptureDeclined:
            declined = True
        remote = request("GET", path, headers=headers)
        unit = checked_unit(remote, order, checkout)
        if declined and not (unit.get("payments") or {}).get("captures") and remote.get("status") != "COMPLETED":
            release(db, checkout, order)
            return
    captures = (unit.get("payments") or {}).get("captures") or []
    if not captures and remote.get("status") == "VOIDED":
        release(db, checkout, order)
        return
    if not captures:
        if remote.get("status") == "COMPLETED":
            order.payment_status = "provider_pending"
        return
    if len(captures) != 1 or not valid_amount(captures[0].get("amount"), order):
        raise ProviderError()
    capture = captures[0]
    if not capture.get("id") or checkout.capture_id and checkout.capture_id != capture["id"]:
        raise ProviderError()
    checkout.capture_id = capture["id"]
    order.payment_status = "provider_pending"
    if capture.get("status") in {"DECLINED", "DENIED", "FAILED"}:
        release(db, checkout, order)
    elif remote.get("status") == "COMPLETED" and capture.get("status") == "COMPLETED":
        order.payment_status = "provider_review"
        raw = json.loads(order.raw_payment_payload)
        raw["paypal"] = {"order": checkout.provider_order, "capture": checkout.capture_id}
        order.raw_payment_payload = json.dumps(raw)
        checkout.next_check = None


def reconcile_due():
    # A short lease keeps multiple Render workers from polling the same order.
    with SessionLocal() as db:
        now = datetime.utcnow()
        row = (db.query(Checkout).filter(Checkout.next_check <= now).order_by(Checkout.next_check)
               .with_for_update(skip_locked=True).first())
        if not row:
            return False
        order_id = row.order_id
        row.next_check = now + timedelta(seconds=12 if row.expires_at > now else 120)
        db.commit()
        reconcile(db, order_id)
        db.commit()
        return True


def notice(text):
    return HTMLResponse(f"""<!doctype html><html lang="es"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Mayu · PayPal</title>
<style>body{{font:18px/1.6 system-ui;color:#143833;background:#f3f7f6;margin:8vh auto;padding:20px;max-width:32em}}
main{{padding:28px;background:white;border-radius:20px}}a,h1{{color:#005852}}</style>
<main><h1>Mayu · PayPal</h1><p>{text}</p><p>Vuelve a la pestaña del carrito para consultar el estado de tu pedido.</p>
<a href="{STORE}">Abrir Marketplace Mayu</a></main></html>""")


@router.get("/volver", include_in_schema=False)
def returned():
    return notice("Estamos verificando el resultado con PayPal. Recibirás un correo cuando Mayu confirme el pago.")


@router.get("/cancelado", include_in_schema=False)
def cancelled():
    return notice("Has salido de PayPal. Si ves un débito, verifica el estado antes de volver a pagar.")
