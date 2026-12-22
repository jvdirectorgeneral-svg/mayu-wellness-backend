import os
import secrets
import math
from pathlib import Path
from urllib.parse import quote, urlsplit
import pharmacy_payment_window as window
import pharmacy_handoff as handoff
import time
import json
import html
import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional, Literal, List

import requests
from pharmacy_checkout_privacy import checkout_consent
from pharmacy_offers import active_offers, price_line, quantities
from pharmacy_shipping import DESTINATION_DESCRIPTION, validate_shipping_channel
from pharmacy_billing import BILLING_RULE, pharmacy_amounts, pharmacy_shipping, validate_pharmacy_billing
from fastapi import APIRouter, Depends, HTTPException, Form, Request
from fastapi.responses import RedirectResponse, HTMLResponse, Response
from pydantic import Field, StrictInt, BaseModel
from sqlalchemy.orm import Session

from database import SessionLocal
from dependencies import get_checkout_user, get_current_user
import models
from member_cards import get_or_create_card
from marketplace_paypal import (
    fulfill_education_payment_if_needed,
    fulfill_pharmacy_payment_if_needed,
    pharmacy_order_for_payment,
    get_original_payment_payload,
    resolve_marketplace_buyer_user,
)
from pharmacy_loyalty import sync_marketplace_loyalty_wallet_after_commit
from pharmacy_stock_launch import was_test
from pharmacy_stock_release import restore_pharmacy_reservation
from marketplace import (
    check_inventory,
    is_essential_oil,
    sync_marketplace_doctor_wallet_after_commit,
    validate_doctor_prescriber_identifier,
    validate_member_discount_code,
)
from marketplace_email_style import marketplace_email
from notification_service import (
    add_tracking_history,
    notify_pharmacy_new_order,
    PHARMACY_NEW_ORDER_TEAM_EMAIL,
    pharmacy_order_product_rows,
    notify_pharmacy_purchase_confirmed,
    send_pharmacy_order_received_email,
    mayu_email_header,
    safe_send_email,
    safe_send_push_to_roles,
)

router = APIRouter(prefix="/payphone", tags=["payphone"])


PAYPHONE_TOKEN = os.getenv("PAYPHONE_TOKEN")
PAYPHONE_STORE_ID = os.getenv("PAYPHONE_STORE_ID")
PAYPHONE_BASE_URL = os.getenv(
    "PAYPHONE_BASE_URL",
    "https://pay.payphonetodoesposible.com/api",
)
PAYPHONE_RESPONSE_URL = os.getenv(
    "PAYPHONE_RESPONSE_URL",
    "https://mayu-wellness-backend-v1.onrender.com/payphone/response",
)
PAYPHONE_WEB_RETURN_URL = os.getenv(
    "PAYPHONE_WEB_RETURN_URL",
    "https://mayuwellnesclub.com/marketplacefarmaciamayu",
)

DEFAULT_PHARMACY_ORDER_ALERT_EMAILS = (
    "auxfarmaciaquito@gmail.com,"
    "auxiliarcontablefarmacia@gmail.com"
)


def send_pharmacy_payphone_request_alert(
    client_transaction_id: str,
    buyer_name: str,
    buyer_email: str,
    buyer_phone: str,
    total: float,
    items: list,
    doctor_identifier: Optional[str],
):
    recipients = [
        email.strip()
        for email in os.getenv(
            "PHARMACY_ORDER_ALERT_EMAILS",
            DEFAULT_PHARMACY_ORDER_ALERT_EMAILS,
        ).split(",")
        if email.strip() and email.strip().casefold() != PHARMACY_NEW_ORDER_TEAM_EMAIL.casefold()
    ]
    product_rows = pharmacy_order_product_rows(items)
    body = f"""
    <div style="max-width:680px;margin:auto;color:#17201f">
      {mayu_email_header("Nueva solicitud PayPhone · Farmacia")}
      <div style="padding:24px;border:1px solid #d9e4e1;border-top:0">
        <h2 style="margin-top:0">Tienes una compra reciente por verificar</h2>
        <p>Se generó una solicitud PayPhone para Marketplace Farmacia.</p>
        <p><strong>No la confirmes todavía:</strong> primero comprueba que la referencia
        figure efectivamente cobrada en PayPhone Business.</p>
        <table style="width:100%;border-collapse:collapse">
          <tr><td><strong>Referencia</strong></td><td>{html.escape(client_transaction_id)}</td></tr>
          <tr><td><strong>Cliente</strong></td><td>{html.escape(buyer_name)}</td></tr>
          <tr><td><strong>Correo</strong></td><td>{html.escape(buyer_email)}</td></tr>
          <tr><td><strong>Teléfono</strong></td><td>{html.escape(buyer_phone)}</td></tr>
          <tr><td><strong>Total</strong></td><td>${total:.2f} USD</td></tr>
          <tr><td><strong>Doctor</strong></td><td>{html.escape(doctor_identifier or 'No vinculado')}</td></tr>
        </table>
        <h3>Productos</h3><ul>{product_rows}</ul>
        <p>Después de verificar el cobro, ingresa al panel Administrador Farmacia
        y pulsa <strong>Confirmar</strong> sobre esta misma referencia para procesar
        el pedido y enviarlo a Logística.</p>
      </div>
    </div>
    """
    return {
        recipient: safe_send_email(
            recipient,
            f"Compra PayPhone por verificar · {client_transaction_id}",
            marketplace_email(body),
        )
        for recipient in recipients
    }


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def require_payphone_pharmacy_admin(user: models.User):
    if not user or not getattr(user, "is_active", True):
        raise HTTPException(status_code=403, detail="Usuario no autorizado")
    if user.role not in {"superadmin", "admin", "pharmacy_admin"}:
        raise HTTPException(status_code=403, detail="Acceso solo para Farmacia Mayu")


class PayphoneCreateLinkRequest(BaseModel):
    amount: float
    description: str
    payment_type: Literal[
        "membership_initial",
        "membership_monthly",
        "marketplace_farmacy",
        "marketplace_education",
    ]
    reference_id: Optional[int] = None
    buyer_email: Optional[str] = None
    buyer_name: Optional[str] = None


class PayphoneMembershipInitialRequest(BaseModel):
    user_id: int
    plan_level: int
    accepted_recurring_debit: bool = True


class PayphoneConfirmRequest(BaseModel):
    id: Optional[int] = None
    clientTransactionId: Optional[str] = None
    transactionId: Optional[str] = None


class PharmacyTestOrdersCleanupRequest(BaseModel):
    confirmation: str


class PayphoneMarketplaceCartItem(BaseModel):
    product_id: int
    quantity: int = 1


class PayphoneMarketplaceCartRequest(BaseModel):
    checkout_privacy_version: Optional[str] = None
    checkout_total_cents: Optional[StrictInt] = None
    item_type: str = "pharmacy"
    user_id: Optional[int] = None
    buyer_name: Optional[str] = None
    buyer_phone: Optional[str] = None
    buyer_email: Optional[str] = None
    city: Optional[str] = Field(default=None, description=DESTINATION_DESCRIPTION)
    address: Optional[str] = None
    delivery_notes: Optional[str] = None

    billing_name: Optional[str] = None
    billing_identification: Optional[str] = None
    billing_email: Optional[str] = None
    billing_phone: Optional[str] = None
    billing_address: Optional[str] = None

    discount_code: Optional[str] = None
    pharmacy_loyalty_identifier: Optional[str] = None
    doctor_prescriber_identifier: Optional[str] = None
    currency: str = "USD"
    items: List[PayphoneMarketplaceCartItem]


def cents(amount: float) -> int:
    return int(round(float(amount) * 100))


def generate_client_transaction_id(prefix: str = "MW") -> str:
    raw = f"{prefix}{int(time.time() * 1000)}"
    return raw[:15]


def payphone_headers():
    if not PAYPHONE_TOKEN:
        raise HTTPException(
            status_code=500,
            detail="PAYPHONE_TOKEN no configurado en Render",
        )

    return {
        "Authorization": f"Bearer {PAYPHONE_TOKEN}",
        "Content-Type": "application/json",
    }


def get_monthly_amount_by_level(level: int) -> float:
    prices = {
        1: 42.00,
        2: 52.00,
        3: 62.00,
    }

    if level not in prices:
        raise HTTPException(status_code=400, detail="Nivel de plan inválido")

    return prices[level]


def get_signup_amount_by_level(level: int) -> float:
    return 0.00


def get_first_payment_amount_by_level(level: int) -> float:
    return get_monthly_amount_by_level(level) + get_signup_amount_by_level(level)


def get_ambassador_commission_amount(level: int) -> float:
    return round(get_monthly_amount_by_level(level) * 0.14, 2)


def safe_set(obj, attr, value):
    if hasattr(obj, attr):
        setattr(obj, attr, value)


def extract_payphone_link(data):
    if isinstance(data, str):
        value = data.strip()
        return value if value.startswith(("http://", "https://")) else None

    if isinstance(data, dict):
        link_keys = {
            "link", "url", "paymentUrl", "payment_url", "approvalUrl",
            "approval_url", "shortUrl", "short_url", "paymentLink", "payment_link",
            "payWithPayPhone", "payWithCard",
        }
        for key in link_keys:
            value = data.get(key)
            if isinstance(value, str) and value.strip().startswith(("http://", "https://")):
                return value.strip()
        for value in data.values():
            nested = extract_payphone_link(value)
            if nested:
                return nested

    if isinstance(data, list):
        for value in data:
            nested = extract_payphone_link(value)
            if nested:
                return nested

    return None


def pharmacy_link_description(product_count: int) -> str:
    # Keep the original API Link reference. Navigation instructions belong in Mayu.
    return f"Mayu Marketplace Farmacia - {product_count} productos"


def create_payphone_link(
    amount: float,
    description: str,
    client_transaction_id: str,
    buyer_email: Optional[str] = None,
    buyer_name: Optional[str] = None,
    expire_hours: int = 0,
):
    if not PAYPHONE_STORE_ID:
        raise HTTPException(
            status_code=500,
            detail="PAYPHONE_STORE_ID no configurado en Render",
        )

    subtotal = cents(amount)
    safe_reference = (description or "Mayu Wellness Club")[:100]

    body = {
        "amount": subtotal,
        "amountWithoutTax": subtotal,
        "amountWithTax": 0,
        "tax": 0,
        "service": 0,
        "tip": 0,
        "currency": "USD",
        "reference": safe_reference,
        "clientTransactionId": client_transaction_id,
        "storeId": str(PAYPHONE_STORE_ID),
        "additionalData": description,
        "oneTime": True,
        "expireIn": expire_hours,
        "isAmountEditable": False,
    }

    url = f"{PAYPHONE_BASE_URL}/Links"

    try:
        response = requests.post(
            url,
            json=body,
            headers=payphone_headers(),
            timeout=30,
        )
    except requests.RequestException as e:
        logging.getLogger(__name__).warning("PayPhone API Link transport failure: %s", type(e).__name__)
        raise HTTPException(
            status_code=502,
            detail=f"Error conectando con PayPhone: {str(e)}",
        )

    if response.status_code not in [200, 201]:
        # Never record headers, buyer data, the provider response body or the payment URL.
        logging.getLogger(__name__).warning("PayPhone API Link HTTP %s", response.status_code)
        provider_message = response.text.lower()
        if response.status_code in {401, 403} or "no está autorizada" in provider_message:
            raise HTTPException(
                status_code=503,
                detail=(
                    "PayPhone requiere credenciales WEB habilitadas para completar "
                    "el pago y regresar automáticamente a Mayu. Contacta al administrador."
                ),
            )
        raise HTTPException(
            status_code=502,
            detail="PayPhone no pudo iniciar el pago. Intenta nuevamente.",
        )

    try:
        data = response.json()
    except Exception:
        data = response.text

    return {
        "raw": data,
        "link": extract_payphone_link(data),
        "clientTransactionId": client_transaction_id,
        "sent_body": body,
    }


def confirm_payphone_button_transaction(payphone_id: int, client_transaction_id: str):
    try:
        response = requests.post(
            f"{PAYPHONE_BASE_URL}/button/V2/Confirm",
            json={"id": payphone_id, "clientTxId": client_transaction_id},
            headers=payphone_headers(),
            timeout=30,
        )
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Error confirmando PayPhone: {exc}")

    if response.status_code not in [200, 201]:
        provider_message = response.text.lower()
        if response.status_code in {401, 403} or "no está autorizada" in provider_message:
            raise HTTPException(
                status_code=503,
                detail=(
                    "PayPhone requiere credenciales WEB habilitadas para completar "
                    "el pago y regresar automáticamente a Mayu. Contacta al administrador."
                ),
            )
        raise HTTPException(
            status_code=502,
            detail="PayPhone no pudo confirmar la transacción. Intenta nuevamente.",
        )
    try:
        return response.json()
    except Exception:
        raise HTTPException(status_code=502, detail="PayPhone devolvió una confirmación inválida")


def is_payphone_paid(data: dict) -> bool:
    status = str(
        data.get("status")
        or data.get("transactionStatus")
        or data.get("paymentStatus")
        or data.get("state")
        or ""
    ).lower()

    if status in [
        "approved",
        "success",
        "paid",
        "completed",
        "aprobado",
        "aprobada",
        "approved_for_capture",
    ]:
        return True

    return False


def get_plan_for_user(db: Session, user: models.User):
    level = getattr(user, "membership_level", None)

    if not level:
        raise HTTPException(
            status_code=400,
            detail="El usuario no tiene membership_level asignado",
        )

    plan = (
        db.query(models.Plan)
        .filter(
            models.Plan.level == level,
            models.Plan.active == True,
        )
        .first()
    )

    if not plan:
        raise HTTPException(
            status_code=404,
            detail=f"No existe plan activo para el nivel {level}",
        )

    return plan


def create_initial_monthly_selection_if_possible(db: Session, user: models.User):
    now = datetime.utcnow()
    plan = get_plan_for_user(db, user)

    existing = (
        db.query(models.MonthlySelection)
        .filter(
            models.MonthlySelection.user_id == user.id,
            models.MonthlySelection.month == now.month,
            models.MonthlySelection.year == now.year,
        )
        .first()
    )

    if existing:
        existing.plan_id = plan.id
        existing.editable = True
        db.flush()
        return existing

    selection = models.MonthlySelection(
        user_id=user.id,
        plan_id=plan.id,
        month=now.month,
        year=now.year,
        status="draft",
        editable=True,
    )

    db.add(selection)
    db.flush()

    return selection


def find_local_payment(
    db: Session,
    client_transaction_id: Optional[str] = None,
    transaction_id: Optional[str] = None,
    payphone_id: Optional[int] = None,
):
    payment = None

    if client_transaction_id:
        payment = (
            db.query(models.MembershipPayment)
            .filter(models.MembershipPayment.payment_reference == client_transaction_id)
            .first()
        )

        if not payment:
            payment = (
                db.query(models.MembershipPayment)
                .filter(models.MembershipPayment.paypal_order_id == client_transaction_id)
                .first()
            )

    if not payment and transaction_id:
        payment = (
            db.query(models.MembershipPayment)
            .filter(models.MembershipPayment.payment_reference == transaction_id)
            .first()
        )

    if not payment and payphone_id:
        search_text = str(payphone_id)
        payments = (
            db.query(models.MembershipPayment)
            .filter(models.MembershipPayment.provider == "payphone")
            .order_by(models.MembershipPayment.id.desc())
            .limit(50)
            .all()
        )

        for item in payments:
            if item.raw_payload and search_text in item.raw_payload:
                payment = item
                break

    return payment


def activate_membership_from_payment(
    db: Session,
    payment: models.MembershipPayment,
    payphone_payload: dict,
):
    user = db.query(models.User).filter(models.User.id == payment.user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    now = datetime.utcnow()

    payment.status = "verified"
    payment.paid_at = now
    payment.admin_verified = True
    payment.admin_verified_at = now
    payment.raw_payload = json.dumps(payphone_payload)

    payment_plan_level = getattr(payment, "plan_level", None)

    if payment_plan_level:
        user.membership_level = payment_plan_level

    if not user.membership_level:
        raise HTTPException(
            status_code=400,
            detail="No se puede activar membresía porque el usuario no tiene plan asignado",
        )

    user.membership_active = True
    user.is_active = True

    db.flush()

    create_initial_monthly_selection_if_possible(db, user)

    user, card = get_or_create_card(db, user.id)

    db.commit()
    db.refresh(payment)
    db.refresh(user)
    db.refresh(card)

    return {
        "success": True,
        "message": "Primer pago confirmado. Socio activado, selección mensual creada y tarjeta generada.",
        "payment_id": payment.id,
        "payment_status": payment.status,
        "user_id": user.id,
        "membership_active": user.membership_active,
        "membership_level": user.membership_level,
        "member_card_id": card.id,
        "member_code": card.member_code,
        "qr_token": card.qr_token,
        "payphone": payphone_payload,
    }


def process_membership_initial_confirmation(
    payload: PayphoneConfirmRequest,
    db: Session,
):
    client_transaction_id = payload.clientTransactionId
    transaction_id = payload.transactionId
    payphone_id = payload.id

    payment = find_local_payment(
        db=db,
        client_transaction_id=client_transaction_id,
        transaction_id=transaction_id,
        payphone_id=payphone_id,
    )

    if not payment:
        raise HTTPException(
            status_code=404,
            detail="Pago local no encontrado para este identificador",
        )

    if payment.payment_type.startswith("marketplace_"):
        raise HTTPException(400, "Este pago pertenece al Marketplace.")

    if payment.status == "verified":
        user = db.query(models.User).filter(models.User.id == payment.user_id).first()
        card = None

        if user:
            user, card = get_or_create_card(db, user.id)
            db.commit()
            db.refresh(user)
            db.refresh(card)

        return {
            "success": True,
            "message": "El pago ya estaba confirmado anteriormente.",
            "payment_id": payment.id,
            "payment_status": payment.status,
            "user_id": payment.user_id,
            "membership_active": user.membership_active if user else None,
            "membership_level": user.membership_level if user else None,
            "member_card_id": card.id if card else None,
            "member_code": card.member_code if card else None,
            "qr_token": card.qr_token if card else None,
        }

    payphone_payload = {
        "id": payphone_id,
        "clientTransactionId": client_transaction_id,
        "transactionId": transaction_id,
        "source": "manual_confirm_after_link_payment",
        "note": (
            "API Link de PayPhone no retorna confirmación automática al sistema. "
            "Se confirma contra el pago local creado y el comprobante/link pagado."
        ),
    }

    return activate_membership_from_payment(
        db=db,
        payment=payment,
        payphone_payload=payphone_payload,
    )


def build_marketplace_payphone_payment(
    payload: PayphoneMarketplaceCartRequest,
    db: Session,
    buyer_account_id=None,
):
    clean_item_type = payload.item_type.strip().lower()

    if clean_item_type not in {"pharmacy", "education"}:
        raise HTTPException(status_code=400, detail="item_type debe ser pharmacy o education")

    consent = checkout_consent(payload.checkout_privacy_version) if clean_item_type == "pharmacy" else None
    if clean_item_type == "pharmacy":
        validate_shipping_channel(payload.city, "payphone")
    if not payload.items:
        raise HTTPException(status_code=400, detail="El carrito está vacío")

    subtotal = 0.0
    items_data = []
    inventory_lines = []

    offers = active_offers()
    locked_by_product = {}
    cart_lines = (quantities(payload.items) if clean_item_type == "pharmacy"
                  else ((row.product_id, row.quantity) for row in payload.items))
    for product_id, quantity in cart_lines:
        if quantity <= 0:
            raise HTTPException(status_code=400, detail="La cantidad debe ser mayor a cero")

        if clean_item_type == "education":
            resource = (
                db.query(models.EducationResource)
                .filter(models.EducationResource.id == product_id)
                .filter(models.EducationResource.active == True)
                .first()
            )

            if not resource:
                raise HTTPException(status_code=404, detail=f"Contenido educativo {product_id} no encontrado")

            unit_price = float(resource.price or 0)
            line_total = round(unit_price * quantity, 2)
            subtotal += line_total

            items_data.append({
                "resource_id": resource.id,
                "title": resource.title,
                "quantity": quantity,
                "unit_price": unit_price,
                "total": line_total,
            })
            continue

        product = (
            db.query(models.MarketplaceProduct)
            .filter(models.MarketplaceProduct.id == product_id)
            .filter(models.MarketplaceProduct.active == True)
            .first()
        )

        if not product:
            raise HTTPException(status_code=404, detail=f"Producto {product_id} no encontrado")

        inventory_lines.append((product, quantity))

        unit_price, line_total, locked = price_line(product, quantity, offers)
        if locked:
            locked_by_product[str(product_id)] = locked
        subtotal += line_total

        items_data.append({
            "product_id": product.id,
            "title": product.name,
            "quantity": quantity,
            "unit_price": unit_price,
            "total": line_total,
        })

    check_inventory(db, inventory_lines)
    subtotal = round(subtotal, 2)
    discount_code = (
        payload.discount_code.strip()
        if clean_item_type == "pharmacy" and payload.discount_code and payload.discount_code.strip()
        else None
    )
    discount_info = validate_member_discount_code(db, discount_code) if clean_item_type == "pharmacy" else None
    doctor_info = (
        validate_doctor_prescriber_identifier(
            db,
            payload.doctor_prescriber_identifier,
        )
        if clean_item_type == "pharmacy"
        else None
    )
    discount_percent = 0.0
    discount_amount = 0.0

    if discount_info:
        discount_code = discount_info["discount_code"]
        discount_percent = discount_info["discount_percent"]

    if clean_item_type == "pharmacy":
        discount_amount, total = pharmacy_amounts(subtotal, discount_percent, locked_cents=sum(locked_by_product.values()))
        validate_pharmacy_billing(total, payload)
        shipping_fee, total = pharmacy_shipping(total, payload.checkout_total_cents, payload.city)
    else:
        total = subtotal

    user = resolve_marketplace_buyer_user(
        db,
        buyer_account_id if clean_item_type == "pharmacy" else payload.user_id,
        payload.buyer_name,
        payload.buyer_phone,
        payload.buyer_email,
    )

    buyer_name = (payload.buyer_name or user.name or "").strip()
    buyer_phone = (payload.buyer_phone or user.phone or "").strip()
    buyer_email = (payload.buyer_email or user.email or "").strip()

    if clean_item_type == "pharmacy" and not buyer_account_id:
        buyer_name = (payload.buyer_name or "").strip()
        buyer_phone = (payload.buyer_phone or "").strip()
        buyer_email = (payload.buyer_email or "").strip()
    if not buyer_name:
        raise HTTPException(status_code=400, detail="El nombre es obligatorio")

    if not buyer_phone:
        raise HTTPException(status_code=400, detail="El teléfono es obligatorio")

    if clean_item_type == "education" and not buyer_email:
        raise HTTPException(status_code=400, detail="El email es obligatorio para compras de Mayu Educación")

    if total <= 0:
        raise HTTPException(status_code=400, detail="El total debe ser mayor a cero")

    client_transaction_id = ("MP" + secrets.token_hex(7)[:13].upper() if clean_item_type == "pharmacy" else generate_client_transaction_id("MP"))
    description = (
        f"Mayu Educación - {len(items_data)} contenidos"
        if clean_item_type == "education"
        else pharmacy_link_description(len(items_data))
    )

    reserved = clean_item_type == "pharmacy"
    inventory_debits = check_inventory(db, inventory_lines, consume=True) if reserved else []
    key = secrets.token_urlsafe(32) if reserved else None
    if reserved:
        # No PayPhone link exists until the customer explicitly starts payment.
        payphone_headers()
        if not PAYPHONE_STORE_ID:
            raise HTTPException(503, "PayPhone no está disponible.")
        payphone_data = None
    else:
        payphone_data = create_payphone_link(amount=total, description=description,
            client_transaction_id=client_transaction_id, buyer_email=buyer_email, buyer_name=buyer_name)

    payment = models.MembershipPayment(
        user_id=user.id,
        order_id=None,
        amount=total,
        currency=payload.currency,
        status=window.WAITING if reserved else "created",
        provider="payphone",
        payment_type=f"marketplace_{clean_item_type}",
        payment_reference=client_transaction_id,
        payer_email=buyer_email,
        raw_payload=json.dumps({
            "payphone": payphone_data,
            **({"checkout_window": {"key_hash": window.digest(key), "description": description}} if reserved else {}),
            "marketplace": {
                "item_type": clean_item_type,
                "inventory_reserved": reserved,
                **({"checkout_privacy": consent, "shipping_fee": shipping_fee, "offer_cents": locked_by_product} if reserved else {}),
                "buyer_account_id": buyer_account_id if reserved else None,
                "inventory_debits": inventory_debits,
                "items": [
                    {
                        "product_id": item.get("product_id") or item.get("resource_id"),
                        "resource_id": item.get("resource_id"),
                        "title": item["title"],
                        "quantity": item["quantity"],
                        "unit_price": item["unit_price"],
                        "total": item["total"],
                    }
                    for item in items_data
                ],
                "quantity": sum(item["quantity"] for item in items_data),
                "subtotal": subtotal,
                "discount_code": discount_code,
                "pharmacy_loyalty_identifier": (
                    payload.pharmacy_loyalty_identifier.strip()
                    if payload.pharmacy_loyalty_identifier and payload.pharmacy_loyalty_identifier.strip()
                    else None
                ),
                "doctor_prescriber_identifier": (
                    doctor_info["doctor_prescriber_identifier"] if doctor_info else None
                ),
                "discount_percent": discount_percent,
                "discount_amount": discount_amount,
                "total": total,
            },
            "buyer": {
                "user_id": user.id,
                "name": buyer_name,
                "email": buyer_email,
                "phone": buyer_phone,
                "city": payload.city,
                "address": payload.address,
                "delivery_notes": payload.delivery_notes,
            },
            "billing": {
                "name": payload.billing_name,
                "identification": payload.billing_identification,
                "email": payload.billing_email,
                "phone": payload.billing_phone,
                "address": payload.billing_address,
            },
        }),
    )

    safe_set(payment, "paypal_order_id", client_transaction_id)

    db.add(payment)
    db.commit()
    db.refresh(payment)

    pharmacy_alerts = None
    buyer_order_email = None
    if clean_item_type == "pharmacy":
        notify_pharmacy_new_order(reference=client_transaction_id, channel="PayPhone", total=total, created_at=payment.created_at)
        buyer_order_email = send_pharmacy_order_received_email(
            created_at=payment.created_at,
            client_transaction_id=client_transaction_id,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            total=total,
            items=items_data,
            city=payload.city,
            address=payload.address,
            doctor_identifier=(
                doctor_info["doctor_prescriber_identifier"] if doctor_info else None
            ),
            pharmacy_loyalty_identifier=(
                payload.pharmacy_loyalty_identifier.strip()
                if payload.pharmacy_loyalty_identifier
                and payload.pharmacy_loyalty_identifier.strip()
                else None
            ),
            wellness_code=discount_code,
            discount_amount=discount_amount, shipping_fee=shipping_fee,
        )
        pharmacy_alerts = send_pharmacy_payphone_request_alert(
            client_transaction_id=client_transaction_id,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            buyer_phone=buyer_phone,
            total=total,
            items=items_data,
            doctor_identifier=(
                doctor_info["doctor_prescriber_identifier"] if doctor_info else None
            ),
        )

    public_link = f"{window.CHECKOUT_BASE}/{payment.id}#{key}" if reserved else payphone_data["link"]
    return {
        "message": (
            "Link PayPhone carrito educación creado"
            if clean_item_type == "education"
            else "Link PayPhone carrito farmacia creado"
        ),
        "payment_id": payment.id,
        "clientTransactionId": client_transaction_id,
        "item_type": clean_item_type,
        "items": items_data,
        "subtotal": subtotal,
        "discount_code": discount_code,
        "discount_percent": discount_percent,
        "discount_amount": discount_amount,
        **({"shipping_fee": shipping_fee} if reserved else {}),
        "amount": total,
        "currency": payload.currency,
        "buyer_name": buyer_name,
        "buyer_phone": buyer_phone,
        "buyer_email": buyer_email,
        "buyer_order_email": buyer_order_email,
        "pharmacy_alerts": pharmacy_alerts,
        "payment_url": public_link,
        "payphone": {"link": public_link} if reserved else payphone_data,
    }


def confirm_marketplace_payphone_payment(
    payload: PayphoneConfirmRequest,
    db: Session,
    approved_by: Optional[int] = None,
):
    payment = find_local_payment(
        db=db,
        client_transaction_id=payload.clientTransactionId,
        transaction_id=payload.transactionId,
        payphone_id=payload.id,
    )

    if not payment:
        raise HTTPException(status_code=404, detail="Pago marketplace PayPhone no encontrado")

    if payment.payment_type not in {"marketplace_pharmacy", "marketplace_education"}:
        raise HTTPException(status_code=400, detail="Este pago no pertenece a Marketplace")

    if payment.provider != "payphone":
        raise HTTPException(404, "Pago no encontrado")
    if payment.payment_type == "marketplace_pharmacy":
        if payload.clientTransactionId not in {payment.payment_reference, payment.paypal_order_id} or not payload.clientTransactionId:
            raise HTTPException(404, "Pago no encontrado")
        if not approved_by:
            ensure_not_declined(payment)
            if payment.status == "provider_failed":
                raise HTTPException(409, "Pago rechazado por PayPhone. Conservamos los productos en tu carrito.")
            order = pharmacy_order_for_payment(db, payment)
            if order and order.admin_verified and order.admin_verified_by and order.payment_status == "paid":
                return {"success": True, "payment_status": "paid",
                        "pharmacy_fulfillment": {"marketplace_order_code": order.order_code}}
            raise HTTPException(409, "Pago pendiente de verificación manual por Administración.")

    payment = lock_payment(db, payment.id)
    if window.expire_locked(db, payment, window.utcnow(), restore_pharmacy_reservation):
        db.commit()
    ensure_not_declined(payment)
    if payment.status not in ["paid", "verified"]:
        raise HTTPException(
            status_code=409,
            detail=(
                "PayPhone todavía no confirmó el pago. Completa el checkout "
                "en PayPhone y espera la confirmación automática."
            ),
        )

    pharmacy_fulfillment = fulfill_pharmacy_payment_if_needed(payment, db, manual_admin_id=approved_by)
    education_fulfillment = fulfill_education_payment_if_needed(payment, db)

    # Cuando Farmacia confirma manualmente un cobro PayPhone, esa misma acción
    # constituye la aprobación administrativa. La orden debe quedar visible de
    # inmediato en Logística, sin exigir un segundo botón oculto en otro panel.
    logistics_notified = False
    if approved_by and payment.payment_type == "marketplace_pharmacy" and not pharmacy_fulfillment:
        raise HTTPException(409, "No se pudo formar el pedido. Revisa su reserva.")
    if pharmacy_fulfillment and approved_by:
        order_id = pharmacy_fulfillment.get("marketplace_order_id")
        order = (
            db.query(models.MarketplaceOrder)
            .filter(models.MarketplaceOrder.id == order_id)
            .first()
        )
        if order:
            was_approved = bool(order.admin_verified) and order.status == "admin_approved"
            order.admin_verified = True
            order.admin_verified_at = datetime.utcnow()
            order.admin_verified_by = approved_by
            order.approved_at = order.approved_at or datetime.utcnow()
            order.payment_status = "paid"
            order.status = "admin_approved"
            if not was_approved:
                add_tracking_history(
                    db,
                    order,
                    "admin_approved",
                    "Pago PayPhone verificado por Farmacia. Pedido enviado a Logística.",
                    approved_by,
                )
                logistics_notified = True

    db.commit()
    db.refresh(payment)

    if logistics_notified:
        if not pharmacy_fulfillment.get("already_created") or json.loads(order.raw_payment_payload or "{}").get("payphone_handoff"):
            notify_pharmacy_purchase_confirmed(db, order)

    if pharmacy_fulfillment and pharmacy_fulfillment.get("loyalty"):
        pharmacy_fulfillment["loyalty"] = sync_marketplace_loyalty_wallet_after_commit(
            db,
            pharmacy_fulfillment.get("loyalty"),
            pharmacy_fulfillment.get("marketplace_order_code"),
        )
    if pharmacy_fulfillment and pharmacy_fulfillment.get("doctor_commission"):
        pharmacy_fulfillment["doctor_commission"] = (
            sync_marketplace_doctor_wallet_after_commit(
                db,
                pharmacy_fulfillment.get("doctor_commission"),
                pharmacy_fulfillment.get("marketplace_order_code"),
            )
        )

    return {
        "success": True,
        "message": "Pago PayPhone confirmado y pedido marketplace procesado.",
        "payment_id": payment.id,
        "payment_status": payment.status,
        "payment_type": payment.payment_type,
        "clientTransactionId": payload.clientTransactionId or payment.paypal_order_id,
        "transactionId": payload.transactionId,
        "amount": float(payment.amount or 0),
        "currency": payment.currency,
        "pharmacy_fulfillment": pharmacy_fulfillment,
        "education_fulfillment": education_fulfillment,
        "logistics_notified": logistics_notified,
    }


@router.get("/health")
def payphone_health():
    return {
        "status": "ok",
        "provider": "PayPhone",
        "store_id_configured": bool(PAYPHONE_STORE_ID),
        "token_configured": bool(PAYPHONE_TOKEN),
        "base_url": PAYPHONE_BASE_URL,
        "response_url": PAYPHONE_RESPONSE_URL,
    }


@router.post("/create-link")
def create_payment_link(
    payload: PayphoneCreateLinkRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    client_transaction_id = generate_client_transaction_id("MW")

    data = create_payphone_link(
        amount=payload.amount,
        description=payload.description,
        client_transaction_id=client_transaction_id,
        buyer_email=payload.buyer_email,
        buyer_name=payload.buyer_name,
    )

    return {
        "success": True,
        "payment_type": payload.payment_type,
        "amount": payload.amount,
        "clientTransactionId": client_transaction_id,
        "reference_id": payload.reference_id,
        "payphone": data,
    }


@router.post("/membership/create-initial-payment")
def create_membership_initial_payment(
    payload: PayphoneMembershipInitialRequest,
    db: Session = Depends(get_db),
):
    user = db.query(models.User).filter(models.User.id == payload.user_id).first()

    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if payload.plan_level not in [1, 2, 3]:
        raise HTTPException(status_code=400, detail="Nivel de plan inválido")

    if not payload.accepted_recurring_debit:
        raise HTTPException(
            status_code=400,
            detail="Debe aceptar el acuerdo de afiliación y débito mensual recurrente",
        )

    signup_amount = get_signup_amount_by_level(payload.plan_level)
    monthly_amount = get_monthly_amount_by_level(payload.plan_level)
    first_payment_amount = get_first_payment_amount_by_level(payload.plan_level)
    ambassador_commission = get_ambassador_commission_amount(payload.plan_level)

    client_transaction_id = generate_client_transaction_id("MW")
    description = f"MWC Primer Pago Nivel {payload.plan_level}"

    user.membership_level = payload.plan_level
    safe_set(user, "accepted_recurring_debit", True)
    safe_set(user, "recurring_debit_provider", "payphone")
    safe_set(user, "recurring_debit_accepted_at", datetime.utcnow())
    safe_set(user, "monthly_amount", monthly_amount)

    payphone_data = create_payphone_link(
        amount=first_payment_amount,
        description=description,
        client_transaction_id=client_transaction_id,
        buyer_email=user.email,
        buyer_name=user.name,
    )

    payment = models.MembershipPayment(
        user_id=user.id,
        order_id=None,
        amount=first_payment_amount,
        currency="USD",
        status="created",
        provider="payphone",
        payment_type="membership_initial",
        payment_reference=client_transaction_id,
        raw_payload=json.dumps(payphone_data),
    )

    safe_set(payment, "paypal_order_id", client_transaction_id)
    safe_set(payment, "signup_amount", signup_amount)
    safe_set(payment, "monthly_amount", monthly_amount)
    safe_set(payment, "plan_level", payload.plan_level)
    safe_set(payment, "accepted_recurring_debit", True)

    db.add(payment)
    db.commit()
    db.refresh(payment)

    return {
        "success": True,
        "message": "Link de primer pago PayPhone creado",
        "payment_id": payment.id,
        "user_id": user.id,
        "plan_level": payload.plan_level,
        "signup_amount": signup_amount,
        "monthly_amount": monthly_amount,
        "first_payment_amount": first_payment_amount,
        "ambassador_commission_monthly_14_percent": ambassador_commission,
        "accepted_recurring_debit": True,
        "clientTransactionId": client_transaction_id,
        "payphone": payphone_data,
    }


@router.post("/marketplace/create-cart-order", description=BILLING_RULE)
def create_marketplace_payphone_cart_order(
    payload: PayphoneMarketplaceCartRequest,
    db: Session = Depends(get_db),
    buyer: Annotated[Optional[models.User], Depends(get_checkout_user)] = None,
):
    return build_marketplace_payphone_payment(payload, db, buyer.id if buyer else None)


@router.post("/marketplace/confirm-order")
def confirm_marketplace_payphone_order(
    payload: PayphoneConfirmRequest,
    db: Session = Depends(get_db),
):
    return confirm_marketplace_payphone_payment(payload, db)


@router.get("/marketplace/admin/pending-pharmacy")
def list_pending_pharmacy_payphone_payments(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Pagos PayPhone de Farmacia separados en pendientes (items), vencidos (expired) y no confirmados por el administrador (declined)."""
    require_payphone_pharmacy_admin(current_user)
    payments = (
        db.query(models.MembershipPayment)
        .filter(
            models.MembershipPayment.provider == "payphone",
            models.MembershipPayment.payment_type == "marketplace_pharmacy",
            models.MembershipPayment.status.in_(["created", "pending", "provider_review", "provider_failed", "failed", window.WAITING]),
        )
        .order_by(models.MembershipPayment.created_at.desc())
        .limit(100)
        .all()
    )
    items = []
    for payment in payments:
        original = get_original_payment_payload(payment)
        buyer = original.get("buyer", {}) or {}
        marketplace = original.get("marketplace", {}) or {}
        items.append({
            "payment_id": payment.id,
            "client_transaction_id": payment.payment_reference or payment.paypal_order_id,
            "created_at": payment.created_at,
            "awaiting_attempt": payment.status == window.WAITING,
            "review_status": payment.status,
            "amount": float(payment.amount or 0),
            "currency": payment.currency,
            "buyer_name": buyer.get("name"),
            "buyer_phone": buyer.get("phone"),
            "buyer_email": buyer.get("email"),
            "city": buyer.get("city"),
            "address": buyer.get("address"),
            "delivery_notes": buyer.get("delivery_notes"),
            "doctor_prescriber_identifier": marketplace.get("doctor_prescriber_identifier"),
            "items": marketplace.get("items") or [],
        })
    rejected = db.query(models.MembershipPayment.paypal_order_id, models.MembershipPayment.created_at).filter_by(
        provider="payphone", payment_type="marketplace_pharmacy", status=window.EXPIRED
    ).order_by(models.MembershipPayment.created_at.desc()).limit(100).all()
    declined = db.query(models.MembershipPayment.payment_reference, models.MembershipPayment.paypal_order_id).filter_by(
        provider="payphone", payment_type="marketplace_pharmacy", status="not_confirmed"
    ).order_by(models.MembershipPayment.created_at.desc()).limit(100).all()
    return {"items": items, "total": len(items), "declined": [
        {"reference": reference or fallback} for reference, fallback in declined
    ], "expired": [
        {"reference": ref, "expired_at": (created + window.WINDOW).isoformat() + "Z"} for ref, created in rejected
    ]}


@router.delete("/marketplace/admin/test-orders")
def delete_pharmacy_marketplace_test_orders(
    payload: PharmacyTestOrdersCleanupRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_payphone_pharmacy_admin(current_user)
    if payload.confirmation.strip().upper() != "ELIMINAR PEDIDOS FARMACIA":
        raise HTTPException(
            status_code=400,
            detail="Escribe ELIMINAR PEDIDOS FARMACIA para confirmar.",
        )

    order_ids = [row[0] for row in db.query(models.MarketplaceOrder.id).all()]
    deleted_tracking = 0
    deleted_items = 0
    deleted_orders = 0
    detached_points_transactions = 0
    if order_ids:
        detached_points_transactions = (
            db.query(models.PharmacyPointsTransaction)
            .filter(models.PharmacyPointsTransaction.marketplace_order_id.in_(order_ids))
            .update(
                {models.PharmacyPointsTransaction.marketplace_order_id: None},
                synchronize_session=False,
            )
        )
        deleted_tracking = (
            db.query(models.MarketplaceOrderTrackingHistory)
            .filter(models.MarketplaceOrderTrackingHistory.marketplace_order_id.in_(order_ids))
            .delete(synchronize_session=False)
        )
        deleted_items = (
            db.query(models.MarketplaceOrderItem)
            .filter(models.MarketplaceOrderItem.order_id.in_(order_ids))
            .delete(synchronize_session=False)
        )
        deleted_orders = (
            db.query(models.MarketplaceOrder)
            .filter(models.MarketplaceOrder.id.in_(order_ids))
            .delete(synchronize_session=False)
        )

    pending_payphone_requests = (
        db.query(models.MembershipPayment)
        .filter(
            models.MembershipPayment.provider == "payphone",
            models.MembershipPayment.payment_type == "marketplace_pharmacy",
            models.MembershipPayment.status.in_(["created", "pending"]),
        )
        .with_for_update()
        .all()
    )
    deleted_payphone_requests = 0
    for request in pending_payphone_requests:
        if get_original_payment_payload(request).get("marketplace", {}).get("inventory_reserved") is True:
            continue
        db.delete(request)
        deleted_payphone_requests += 1
    db.commit()
    return {
        "message": "Bandejas de Administrador y Logística Farmacia limpiadas.",
        "deleted_orders": deleted_orders,
        "deleted_items": deleted_items,
        "deleted_tracking": deleted_tracking,
        "deleted_payphone_requests": deleted_payphone_requests,
        "detached_points_transactions": detached_points_transactions,
        "financial_balances_preserved": True,
    }


def lock_payment(db, payment_id):
    return db.query(models.MembershipPayment).filter_by(id=payment_id).with_for_update().populate_existing().first()


def provider_sale_outcome(reference, amount, currency):
    """Read the merchant's transaction. Missing or conflicting evidence leaves stock reserved."""
    try:
        response = requests.get(f"{PAYPHONE_BASE_URL}/Sale/client/{quote(reference, safe='')}",
                                headers=payphone_headers(), timeout=(3, 5), allow_redirects=False)
        if response.status_code != 200:
            return None
        body = response.json()
    except (HTTPException, requests.RequestException, ValueError):
        return None
    records = body if isinstance(body, list) else [body]
    if not records:
        return None
    status = None
    transaction_ids = []
    for row in records:
        if not isinstance(row, dict) or row.get("clientTransactionId") != reference:
            return None
        if (row.get("amount") != cents(amount) or str(row.get("currency") or currency).upper() != currency
                or (row.get("storeId") and str(row["storeId"]) != str(PAYPHONE_STORE_ID))):
            return None
        transaction = str(row.get("transactionId") or "")
        if not transaction.isascii() or not transaction.isdigit() or int(transaction) <= 0:
            return None
        pair = (str(row.get("statusCode")), str(row.get("transactionStatus", "")).lower())
        if pair == ("3", "approved"):
            status = "provider_review"
        elif pair in {("2", "canceled"), ("2", "cancelled")}:
            status = status or "provider_failed"
        else:
            return None
        transaction_ids.append(transaction)
    return status, transaction_ids


def reconcile_due_pharmacy_payment(sessions=SessionLocal, now=None):
    now = now or window.utcnow()
    P = models.MembershipPayment
    with sessions() as db:
        # Claim a single lookup across workers, then release the database lock before HTTP.
        payment = db.query(P).filter(
            P.provider == "payphone", P.payment_type == "marketplace_pharmacy",
            P.status.in_(("pending", "provider_failed", handoff.PENDING)), P.admin_verified.is_(False),
            P.paid_at.is_(None), P.order_id.is_(None),
            (P.pharmacy_payphone_check_at <= now) |
            (P.pharmacy_payphone_check_at.is_(None) & (P.created_at >= now - timedelta(days=2))),
        ).order_by(P.pharmacy_payphone_check_at.asc().nullsfirst(), P.id).with_for_update(skip_locked=True).first()
        if not payment:
            return False
        payment_id, reference, amount, currency = payment.id, payment.paypal_order_id, payment.amount, payment.currency
        original = get_original_payment_payload(payment)
        link = (original.get("payphone") or {}).get("sent_body") or {}
        started = (original.get("checkout_window") or {}).get("attempted_at")
        try:
            start = datetime.fromisoformat(started.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
        except (AttributeError, TypeError, ValueError, OverflowError):
            start = None
        eligible = (reference and start and link.get("oneTime") is True and link.get("clientTransactionId") == reference
                    and type(link.get("expireIn")) is int and 0 < link["expireIn"] <= 24)
        if not eligible:
            # Older or unbounded links remain available for manual review only.
            payment.pharmacy_payphone_check_at = datetime.max
            db.commit()
            return True
        # A single-use link can still be paid after a decline. Allow for the final open
        # form's ten-minute validity and the bounded link-creation request.
        closes = start + timedelta(hours=link["expireIn"], minutes=11)
        interval = timedelta(seconds=30) if now < closes else timedelta(minutes=5)
        if now > closes + timedelta(days=1):
            interval = timedelta(hours=12)
        payment.pharmacy_payphone_check_at = now + interval if now < closes + timedelta(days=7) else datetime.max
        db.commit()
    evidence = provider_sale_outcome(reference, amount, currency)
    if evidence:
        status, transaction_ids = evidence
        with sessions() as db:
            payment = lock_payment(db, payment_id)
            if payment and payment.status == handoff.PENDING:
                order = pharmacy_order_for_payment(db, payment, lock=True)
                if order and order.payment_status == "pending" and order.status == "created":
                    if status == "provider_review":
                        handoff.mark_review(db, payment, order)
                    elif now >= closes:
                        # The WhatsApp order owns the original debit until staff resolve it.
                        payment.pharmacy_payphone_check_at = datetime.max
                    db.commit()
                return True
            if (not payment or payment.status not in {"pending", "provider_failed"} or payment.paid_at
                    or payment.admin_verified or payment.order_id or pharmacy_order_for_payment(db, payment)):
                return True
            original = get_original_payment_payload(payment)
            if status == "provider_failed" and now >= closes:
                historical = was_test(db, payment_id=payment.id)
                released = not historical and restore_pharmacy_reservation(db, original["marketplace"])
                if not released and not historical:
                    raise ValueError("Unverified pharmacy inventory reservation")
                payment.raw_payload = json.dumps({"previous_payload": payment.raw_payload,
                    "pharmacy_decline": {"source": "payphone_sale", "transaction_ids": transaction_ids,
                                         "at": now.isoformat(), "inventory_released": released}})
                status = "not_confirmed"
            payment.status = status
            db.commit()
    return True


def pharmacy_admin_payment(db, payment_id, current_user):
    require_payphone_pharmacy_admin(current_user)
    payment = lock_payment(db, payment_id)
    if not payment or payment.payment_type != "marketplace_pharmacy" or payment.provider != "payphone":
        raise HTTPException(status_code=404, detail="Pago PayPhone de Farmacia no encontrado")
    return payment


def ensure_not_declined(payment):
    if payment.status == window.EXPIRED:
        raise HTTPException(409, window.EXPIRED_TEXT)
    if payment.status == "not_confirmed":
        raise HTTPException(status_code=409, detail="Pago no confirmado. Puedes volver al carrito.")


@router.post("/marketplace/admin/payments/{payment_id}/decline")
def admin_decline_pharmacy_payphone_payment(
    payment_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    payment = pharmacy_admin_payment(db, payment_id, current_user)
    if payment.status in {"not_confirmed", window.EXPIRED}:
        return {"payment_status": payment.status, "already_declined": True, "inventory_released": False}
    refs = [ref for ref in {payment.paypal_order_id, payment.payment_reference} if ref]
    has_order = any(db.query(models.MarketplaceOrder.id).filter(
        models.MarketplaceOrder.raw_payment_payload.contains(json.dumps(ref))
    ).first() for ref in refs)
    if payment.status not in {"created", "pending", "provider_review", "provider_failed", "failed", window.WAITING} or payment.paid_at or payment.admin_verified or payment.order_id or has_order:
        raise HTTPException(409, "Solo se puede liberar un pago pendiente sin pedido confirmado.")
    original = get_original_payment_payload(payment)
    if not isinstance(original.get("marketplace"), dict):
        raise HTTPException(409, "No se pudo verificar la reserva original.")
    released = False if was_test(db, payment_id=payment.id) else restore_pharmacy_reservation(db, original["marketplace"])
    payment.status = "not_confirmed"
    payment.raw_payload = json.dumps({
        "previous_payload": payment.raw_payload,
        "pharmacy_decline": {"by": current_user.id, "at": datetime.now(timezone.utc).isoformat(),
                             "inventory_released": released},
    })
    db.commit()
    return {"payment_status": "not_confirmed", "already_declined": False, "inventory_released": released}


def record_late_payment(db, payment, transaction_id):
    # Keep a provider approval received after a manual release for reconciliation.
    # Never create a logistics order from stock that is already available for sale.
    payload = json.loads(payment.raw_payload)
    if "approval_after_decline" not in payload:
        payload["approval_after_decline"] = {"transaction_id": transaction_id, "at": datetime.now(timezone.utc).isoformat()}
        payment.raw_payload = json.dumps(payload)
        db.commit()
        logging.getLogger(__name__).warning("PayPhone approval after stock release; reconcile payment id %s", payment.id)


@router.post("/marketplace/admin/payments/{payment_id}/confirm")
def admin_confirm_pharmacy_payphone_payment(
    payment_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    payment = pharmacy_admin_payment(db, payment_id, current_user)
    if window.expire_locked(db, payment, window.utcnow(), restore_pharmacy_reservation):
        db.commit()
    ensure_not_declined(payment)
    if payment.status == window.WAITING:
        raise HTTPException(409, "Todavía no se inició el pago.")
    if payment.status.startswith("whatsapp_"):
        raise HTTPException(409, "Esta referencia pasó a WhatsApp. Actualiza la lista de pedidos.")
    existing = pharmacy_order_for_payment(db, payment, lock=True)
    if existing and existing.status in {"cancelled","returned","refunded"}:
        raise HTTPException(409, "El pedido ya está cerrado.")
    if existing and existing.admin_verified and existing.payment_status == "paid":
        return {"success": True, "payment_status":"paid","already_confirmed":True}
    if existing and existing.status in {"shipped","delivered","prepared"}:
        raise HTTPException(409, "Revisa este pedido que ya pasó a Logística.")
    if existing and existing.payment_status == "provider_review" and json.loads(existing.raw_payment_payload or "{}").get("payphone_handoff"):
        if payment.status != "provider_review" or existing.payment_method != "payphone":
            raise HTTPException(409, "Revisa el canal de pago.")
        existing.payment_status = "paid"
        existing.paid_at = datetime.utcnow()
        db.flush()
    if not payment.admin_verified_by or not payment.admin_verified or payment.status not in {"paid","verified"}:
        payment.status = "paid"
        payment.paid_at = datetime.utcnow()
        payment.admin_verified = True
        payment.admin_verified_at = datetime.utcnow()
        payment.admin_verified_by = current_user.id
        previous_payload = payment.raw_payload
        payment.raw_payload = json.dumps({
            "previous_payload": previous_payload,
            "manual_pharmacy_confirmation": {
                "confirmed_by": current_user.id,
                "confirmed_at": datetime.utcnow().isoformat(),
                "note": "Pago comprobado manualmente en PayPhone Business",
            },
        })
        db.flush()
    return confirm_marketplace_payphone_payment(
        PayphoneConfirmRequest(
            clientTransactionId=payment.payment_reference or payment.paypal_order_id
        ),
        db,
        approved_by=payment.admin_verified_by,
    )


@router.post("/confirm")
def confirm_payment(
    payload: PayphoneConfirmRequest,
    db: Session = Depends(get_db),
):
    return process_membership_initial_confirmation(payload, db)


@router.post("/membership/confirm-initial-payment")
def confirm_membership_initial_payment(
    payload: PayphoneConfirmRequest,
    db: Session = Depends(get_db),
):
    return process_membership_initial_confirmation(payload, db)


@router.get("/membership/confirm-initial-payment")
def confirm_membership_initial_payment_get(
    id: Optional[int] = None,
    clientTransactionId: Optional[str] = None,
    transactionId: Optional[str] = None,
    db: Session = Depends(get_db),
):
    payload = PayphoneConfirmRequest(
        id=id,
        clientTransactionId=clientTransactionId,
        transactionId=transactionId,
    )

    return process_membership_initial_confirmation(payload, db)


@router.post("/webhook")
async def payphone_webhook(
    payload: dict,
    db: Session = Depends(get_db),
):
    client_transaction_id = (
        payload.get("clientTransactionId")
        or payload.get("client_transaction_id")
        or payload.get("reference")
    )

    if not client_transaction_id:
        return {
            "success": True,
            "message": "Webhook recibido sin clientTransactionId",
            "payload": payload,
        }

    payment = find_local_payment(
        db=db,
        client_transaction_id=client_transaction_id,
        transaction_id=payload.get("transactionId"),
        payphone_id=payload.get("id"),
    )

    if not payment:
        return {
            "success": True,
            "message": "Webhook recibido, pero no se encontró pago local",
            "clientTransactionId": client_transaction_id,
        }

    if payment.payment_type == "marketplace_pharmacy":
        # This public notice has no authority over payment, stock or fulfillment.
        return {"success": True}

    if is_payphone_paid(payload):
        if payment.payment_type in {"marketplace_pharmacy", "marketplace_education"}:
            previous_payload = payment.raw_payload
            payment.status = "paid"
            payment.paid_at = datetime.utcnow()
            payment.admin_verified = True
            payment.admin_verified_at = datetime.utcnow()
            payment.raw_payload = json.dumps({
                "previous_payload": previous_payload,
                "payphone_webhook": payload,
            })
            if payload.get("transactionId"):
                payment.payment_reference = payload.get("transactionId")
            db.commit()
            confirm_payload = PayphoneConfirmRequest(
                id=payload.get("id"),
                clientTransactionId=client_transaction_id,
                transactionId=payload.get("transactionId"),
            )
            return confirm_marketplace_payphone_payment(confirm_payload, db)

        return activate_membership_from_payment(
            db=db,
            payment=payment,
            payphone_payload=payload,
        )

    previous_payload = payment.raw_payload
    payment.status = "pending"
    payment.raw_payload = json.dumps({
        "previous_payload": previous_payload,
        "payphone_pending": payload,
    })
    db.commit()

    return {
        "success": True,
        "message": "Webhook PayPhone procesado",
        "clientTransactionId": client_transaction_id,
        "paid": False,
    }


def pharmacy_purchase_complete(order_code=None):
    # This response is only returned after a server-side payment confirmation.
    order_line = f"Pedido <strong>{html.escape(str(order_code))}</strong>." if order_code else ""
    return HTMLResponse((_CHECKOUT_TEMPLATES / "pharmacy_purchase_complete.html").read_text()
                        .replace("{{order}}", order_line).replace("{{catalog}}", window.PUBLIC_MARKETPLACE),
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def pharmacy_review_page(reference, *, allow_inquiry=False):
    template = (_CHECKOUT_TEMPLATES / "pharmacy_manual_review.html").read_text()
    inquiry = ""
    if allow_inquiry:
        url = html.escape(pharmacy_advisor_url(reference, verify_only=True), quote=True)
        inquiry = f'<p><a rel="noreferrer" href="{url}">¿Problemas con PayPhone? Consultar por WhatsApp</a></p>'
    return HTMLResponse(template.replace("{{inquiry}}", inquiry).replace("{{order}}",html.escape(str(reference))).replace("{{catalog}}",window.PUBLIC_MARKETPLACE),
                        headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})


def pharmacy_advisor_url(reference, *, amount=None, verify_only=False):
    # The public return may repeat the reference, never the private reservation
    # URL or customer details. A chat does not create an order or move stock.
    total = f" · Total USD {amount:.2f}" if amount is not None else ""
    request = (
        "Tuve un problema con PayPhone y quisiera continuar por WhatsApp. ¿Puede verificar primero si hubo un cobro?"
        if verify_only else
        "No pude completar el pago con PayPhone y quiero pagar por WhatsApp. "
        "Por favor, verifique primero que no haya un cobro y que haya disponibilidad. "
        "Solo si corresponde, envíeme el código QR o los datos de la cuenta para pagar."
    )
    message = f"Hola, quisiera hablar con una asesora de Farmacia Mayu. Referencia {reference}{total}. {request}"
    return "https://wa.me/593960245139?text=" + quote(message, safe="")


def pharmacy_failed_page(reference=None, transfer_id=None):
    action = ""
    if reference:
        url = html.escape(pharmacy_advisor_url(reference), quote=True)
        action = f'<a class="advisor" rel="noreferrer" href="{url}">Continuar por WhatsApp con una asesora</a>'
    if transfer_id:
        action = (f'<form method="post" action="/payphone/response/{int(transfer_id)}/whatsapp">'
                  '<button style="color:white;background:#087749;font:inherit;font-weight:700;'
                  'border:0;border-radius:1rem;padding:1rem;cursor:pointer">'
                  'Continuar por WhatsApp con una asesora</button></form>')
    return HTMLResponse((_CHECKOUT_TEMPLATES / "pharmacy_payment_failed.html").read_text()
                        .replace("{{advisor}}", action)
                        .replace("{{catalog}}", window.PUBLIC_MARKETPLACE),
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/response")
def payphone_response(
    id: Optional[int] = None,
    clientTransactionId: Optional[str] = None,
    clientTransactionID: Optional[str] = None,
    transactionId: Optional[str] = None,
    db: Session = Depends(get_db),
):
    clientTransactionId = clientTransactionId or clientTransactionID
    if not id or not clientTransactionId:
        return RedirectResponse(f"{PAYPHONE_WEB_RETURN_URL}?payphone=invalid", status_code=302)

    payment = find_local_payment(
        db=db,
        client_transaction_id=clientTransactionId,
        transaction_id=transactionId,
        payphone_id=id,
    )
    if not payment or payment.provider != "payphone":
        return RedirectResponse(f"{PAYPHONE_WEB_RETURN_URL}?payphone=not_found", status_code=302)

    if payment.payment_type == "marketplace_pharmacy":
        if clientTransactionId != payment.paypal_order_id:
            return RedirectResponse(window.PUBLIC_MARKETPLACE, status_code=302)
        if payment.status == window.WAITING:
            return RedirectResponse(window.PUBLIC_MARKETPLACE, status_code=302)
        if get_original_payment_payload(payment).get("checkout_window"):
            # Links use the Sale lookup. Visiting a return URL is not a payment decision.
            order = pharmacy_order_for_payment(db, payment)
            if order and order.status in {"cancelled", "returned", "refunded"}:
                return pharmacy_failed_page()
            if order and order.admin_verified and order.payment_status == "paid":
                return pharmacy_purchase_complete(order.order_code)
            if (payment.status in {"provider_failed", "not_confirmed", window.EXPIRED}
                    and not (payment.paid_at or payment.admin_verified or payment.order_id or order)
                    and not json.loads(payment.raw_payload).get("approval_after_decline")):
                checkout = get_original_payment_payload(payment)["checkout_window"]
                can_continue = (checkout.get("return_hash") and handoff.eligible(payment, json.loads(payment.raw_payload))
                                and payment.created_at >= window.utcnow() - timedelta(days=1))
                return pharmacy_failed_page(clientTransactionId, payment.id if can_continue else None)
            return pharmacy_review_page(clientTransactionId, allow_inquiry=(
                payment.status == "failed" and not (order or payment.paid_at or payment.admin_verified or payment.order_id)))
        # Provider evidence is only advisory. A transient error must not change a decision.
        try:
            evidence = confirm_payphone_button_transaction(id, clientTransactionId)
        except HTTPException:
            evidence = None
        payment = lock_payment(db, payment.id)
        order = pharmacy_order_for_payment(db, payment)
        if order and order.admin_verified and order.payment_status == "paid":
            return pharmacy_purchase_complete(order.order_code)
        if payment.status in {"not_confirmed", window.EXPIRED} or (order and order.status in {"cancelled","returned","refunded"}):
            late = isinstance(evidence, dict) and is_payphone_paid(evidence)
            if late and not order:
                record_late_payment(db, payment, evidence.get("transactionId"))
            return RedirectResponse(f"{window.PUBLIC_MARKETPLACE}?payphone={'review' if late else 'failed'}", status_code=302)
        if isinstance(evidence,dict) and payment.status in {"pending","created","provider_failed","provider_review","failed"}:
            if is_payphone_paid(evidence):
                payment.status = "provider_review"
            elif payment.status != "provider_review" and str(evidence.get("transactionStatus","")).lower() in {"canceled","cancelled","rejected"}:
                payment.status = "provider_failed"
            db.commit()
        if payment.status == "provider_failed" and not (order or payment.paid_at or payment.admin_verified or payment.order_id):
            return pharmacy_failed_page(clientTransactionId)
        return pharmacy_review_page(clientTransactionId, allow_inquiry=(
            payment.status == "failed" and not (order or payment.paid_at or payment.admin_verified or payment.order_id)))
    confirmation = confirm_payphone_button_transaction(id, clientTransactionId)
    if not is_payphone_paid(confirmation):
        previous_payload = payment.raw_payload
        payment.status = "failed"
        payment.raw_payload = json.dumps({
            "previous_payload": previous_payload,
            "payphone_confirmation": confirmation,
        })
        db.commit()
        return RedirectResponse(f"{PAYPHONE_WEB_RETURN_URL}?payphone=failed", status_code=302)

    previous_payload = payment.raw_payload
    payment.status = "paid"
    payment.paid_at = datetime.utcnow()
    payment.admin_verified = True
    payment.admin_verified_at = datetime.utcnow()
    payment.raw_payload = json.dumps({
        "previous_payload": previous_payload,
        "payphone_confirmation": confirmation,
    })
    if confirmation.get("transactionId"):
        payment.payment_reference = str(confirmation.get("transactionId"))
    db.commit()

    if payment.payment_type in {"marketplace_pharmacy", "marketplace_education"}:
        fulfilled = confirm_marketplace_payphone_payment(
            PayphoneConfirmRequest(
                id=id,
                clientTransactionId=clientTransactionId,
                transactionId=str(confirmation.get("transactionId") or transactionId or ""),
            ),
            db,
        )
        if payment.payment_type == "marketplace_pharmacy":
            return pharmacy_purchase_complete((fulfilled.get("pharmacy_fulfillment") or {}).get("marketplace_order_code"))
    else:
        activate_membership_from_payment(db=db, payment=payment, payphone_payload=confirmation)

    return RedirectResponse(f"{PAYPHONE_WEB_RETURN_URL}?payphone=success", status_code=302)


_CHECKOUT_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"


@router.get("/marketplace/reserva.js", include_in_schema=False)
def pharmacy_reservation_script():
    return Response((_CHECKOUT_TEMPLATES / "pharmacy_payphone_reservation.js").read_text(), media_type="application/javascript")


@router.get("/marketplace/reservas/{payment_id}", response_class=HTMLResponse)
def pharmacy_reservation_page(payment_id: int):
    # No order information on GET. Link previews cannot start a payment.
    return HTMLResponse((_CHECKOUT_TEMPLATES / "pharmacy_payphone_reservation.html").read_text())


def gated_payment(db, payment_id, key):
    p = lock_payment(db, payment_id)
    if not p or p.provider != "payphone" or p.payment_type != "marketplace_pharmacy":
        raise HTTPException(404, "Reserva no encontrada.")
    checkout = window.check_key(p, key)
    if window.expire_locked(db, p, window.utcnow(), restore_pharmacy_reservation):
        db.commit()
    return p, checkout


@router.post("/marketplace/reservas/{payment_id}/estado")
def pharmacy_reservation_status(payment_id: int, key: str = Form(..., max_length=100), db: Session = Depends(get_db)):
    p, checkout = gated_payment(db, payment_id, key)
    waiting = p.status == window.WAITING and not (p.paid_at or p.admin_verified or p.order_id)
    started = p.status == "pending" and bool(checkout.get("attempted_at"))
    outcome = "pending"
    advisor = None
    late_approval = p.status in {"not_confirmed", window.EXPIRED} and json.loads(p.raw_payload).get("approval_after_decline")
    raw = json.loads(p.raw_payload)
    can_transfer = (handoff.eligible(p, raw) and bool(checkout.get("attempted_at"))
                    and p.created_at >= window.utcnow() - timedelta(days=1))
    if p.status.startswith("whatsapp_"):
        order = pharmacy_order_for_payment(db,p)
        outcome, title, msg = handoff.receipt(p,order)
        if p.status == handoff.PENDING and order and order.payment_status == "pending":
            advisor = handoff.link(order)
    elif late_approval:
        title, msg = "Pago en revisión", "Mayu está revisando un posible cobro. No vuelvas a pagar."
    elif waiting:
        title, msg = "Inicia tu pago", "Tienes 15 minutos desde que se creó la reserva para iniciar el pago. Si no lo inicias, los productos volverán al inventario."
    elif started:
        title, msg = "Pago iniciado", "Si ya pagaste, vuelve a la pestaña de Mayu para consultar tu pedido. No vuelvas a pagar."
    elif p.status == window.EXPIRED:
        outcome = "declined"
        title, msg = "Orden rechazada", window.EXPIRED_TEXT
    elif p.status in {"provider_failed", "not_confirmed"}:
        outcome = "declined"
        title, msg = "Error de compra", "El pago no se confirmó. Conservamos los productos en tu carrito."
    elif p.status in {"provider_review","failed"}:
        if p.status == "provider_review":
            outcome = "review"
        title, msg = "Pago en revisión", "Administración revisará el pago. Recibirás la confirmación por correo."
    elif p.status in {"paid", "verified"}:
        order = pharmacy_order_for_payment(db, p)
        if order and order.status in {"cancelled","returned","refunded"}:
            outcome = "declined"
            title, msg = "Pedido cerrado", "Consulta a Marketplace Mayu si necesitas ayuda con el pedido."
        elif order and order.admin_verified and order.payment_status == "paid":
            outcome = "paid"
            title, msg = "Pago aprobado", "Tu compra está confirmada. Revisa tu correo electrónico."
        else:
            title, msg = "Pago en revisión", "Administración comprobará el pago."
    else:
        title, msg = "Pago no confirmado", "Esta reserva ya no está disponible para pagar."
    if (p.status in {"failed", "provider_failed", "not_confirmed", window.EXPIRED}
            and not (late_approval or p.paid_at or p.admin_verified or p.order_id)):
        advisor = pharmacy_advisor_url(p.paypal_order_id, amount=p.amount, verify_only=outcome != "declined")
    return {"outcome": outcome, "title": title, "message": msg, "reference": p.paypal_order_id,
            "can_transfer": bool(can_transfer), "whatsapp_pending": p.status == handoff.PENDING,
            "advisor_url": advisor, "retryable_decline": p.status == "provider_failed",
            "amount": f"{p.amount:.2f}", "can_start": waiting or started, "started": started,
            "remaining_seconds": max(0, math.ceil((p.created_at + window.WINDOW - window.utcnow()).total_seconds())) if waiting else None}


@router.post("/marketplace/reservas/{payment_id}/whatsapp")
def continue_via_whatsapp(payment_id: int, key: str = Form(..., max_length=100), db: Session = Depends(get_db)):
    payment, checkout = gated_payment(db, payment_id, key)
    return handoff.transfer_response(db, payment, checkout, provider_sale_outcome)


@router.post("/response/{payment_id}/whatsapp")
def continue_after_return(payment_id: int, request: Request, db: Session = Depends(get_db)):
    # A public return URL is never proof that the visitor owns the reservation.
    cookie = request.cookies.get("mayu_return")
    payment = lock_payment(db, payment_id)
    if not payment or payment.provider != "payphone" or payment.payment_type != "marketplace_pharmacy":
        return pharmacy_failed_page()
    checkout = get_original_payment_payload(payment).get("checkout_window") or {}
    if not cookie or not secrets.compare_digest(checkout.get("return_hash", ""), window.digest(cookie)):
        return pharmacy_failed_page(payment.paypal_order_id)
    return handoff.transfer_response(db, payment, checkout, provider_sale_outcome)


@router.post("/marketplace/reservas/{payment_id}/iniciar")
def start_pharmacy_reservation(payment_id: int, key: str = Form(..., max_length=100), db: Session = Depends(get_db)):
    p, checkout = gated_payment(db, payment_id, key)
    nonce = None
    back = f"{window.CHECKOUT_BASE}/{payment_id}#{key}"
    if p.paid_at or p.admin_verified or p.order_id:
        return RedirectResponse(back, status_code=303)
    if p.status == window.WAITING:
        original = get_original_payment_payload(p)
        buyer = original.get("buyer", {})
        now = window.utcnow()
        if window.expire_locked(db, p, now, restore_pharmacy_reservation):
            db.commit()
            return RedirectResponse(back, status_code=303)
        # Pending reservations may still carry the previous, longer instruction.
        # Only rebuild the description before the first link has been issued.
        items = original.get("marketplace", {}).get("items")
        if items:
            checkout["description"] = pharmacy_link_description(len(items))
        try:
            data = create_payphone_link(amount=p.amount, description=checkout["description"],
                client_transaction_id=p.paypal_order_id, buyer_email=buyer.get("email"),
                buyer_name=buyer.get("name"), expire_hours=1)
            target = data.get("link") or ""
            if urlsplit(target).scheme != "https" or not urlsplit(target).hostname:
                raise HTTPException(502, "PayPhone no devolvió un enlace de pago.")
        except (HTTPException, ValueError) as exc:
            logging.getLogger(__name__).warning(
                "PayPhone pharmacy link unavailable for reservation %s (%s)",
                payment_id, getattr(exc, "status_code", "invalid URL"),
            )
            db.rollback()
            advisor = html.escape(pharmacy_advisor_url(p.paypal_order_id, amount=p.amount), quote=True)
            return HTMLResponse('<html lang="es"><meta name="viewport" content="width=device-width,initial-scale=1">'
                '<meta charset="utf-8"><style>body{max-width:32rem;margin:10vh auto;padding:1rem;font:1rem/1.5 system-ui;color:#163830}'
                'a{display:block;padding:1rem;color:#015850}a:first-of-type{border-radius:1rem;background:#015850;color:white}</style>'
                '<h1>No se pudo abrir PayPhone</h1><p>Puedes volver a tu reserva o pedir ayuda a Farmacia por WhatsApp. '
                'Si ves un débito, consulta con la asesora antes de volver a pagar.</p>'
                f'<a rel="noreferrer" href="{advisor}">Continuar por WhatsApp con una asesora</a>'
                f'<a href="{html.escape(back, quote=True)}">Volver a mi reserva</a></html>',status_code=503,
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        checkout["attempted_at"] = now.isoformat() + "Z"
        nonce = secrets.token_urlsafe(24)
        checkout["return_hash"] = window.digest(nonce)
        original["checkout_window"] = checkout
        original["payphone"] = data
        p.raw_payload = json.dumps(original)
        p.status = "pending"
        db.commit()
    elif p.status == "pending" and checkout.get("attempted_at"):
        target = get_original_payment_payload(p)["payphone"]["link"]
    else:
        return RedirectResponse(back, status_code=303)
    response = RedirectResponse(target, status_code=303)
    if nonce:
        response.set_cookie("mayu_return", nonce, secure=True, httponly=True, samesite="strict",
                            path=f"/payphone/response/{payment_id}/whatsapp", max_age=86400)
    return response
