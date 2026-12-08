import html
import os
from hashlib import sha256
from typing import Iterable, Optional

import resend
from sqlalchemy.orm import Session

import models
from marketing import send_push_to_latest_user_token


def notify_mayu_payment_operations(
    event: str, *, transaction_id=None, authorization_code=None,
    payment_id=None, reference=None, amount=None, currency="USD",
    status=None, order_code=None, tracking_number=None,
):
    """Internal notice. Only explicit operational fields; never provider payloads."""
    recipient = os.getenv("MAYU_PAYMENT_OPERATIONS_EMAIL", "juliorenatovicencio@gmail.com").strip()
    fields = {
        "ID de transacción Nuvei": transaction_id,
        "Código de autorización": authorization_code,
        "Pago Mayu": payment_id,
        "Referencia": reference,
        "Importe": f"{float(amount):.2f} {currency}" if amount is not None else None,
        "Estado": status,
        "Orden": order_code,
        "Guía": tracking_number,
    }
    body = "".join(
        f"<li><strong>{label}:</strong> {html.escape(str(value))}</li>"
        for label, value in fields.items() if value is not None and value != ""
    )
    return safe_send_email(recipient, f"Mayu Wellness Club: {event}", f"<ul>{body}</ul>")

MAYU_EMAIL_LOGO_URL = os.getenv(
    "MAYU_EMAIL_LOGO_URL",
    "https://mayuwellnesclub.com/mayu-email-logo.png",
)


def mayu_email_header(title: str) -> str:
    return f"""
    <div style="text-align:center;background:#006054;padding:22px;border-radius:18px 18px 0 0">
      <img src="{MAYU_EMAIL_LOGO_URL}" alt="Mayu Salud Funcional"
        width="210" style="display:block;width:210px;max-width:80%;height:auto;margin:0 auto;border:0" />
      <div style="color:#ffffff;font-size:18px;font-weight:bold;margin-top:12px">{html.escape(title)}</div>
    </div>
    """


def safe_send_email(
    to_email: Optional[str],
    subject: str,
    html_body: str,
    *,
    idempotency_key: Optional[str] = None,
) -> bool:
    if not to_email:
        return False

    try:
        api_key = os.getenv("RESEND_API_KEY")
        if not api_key:
            raise Exception("Falta RESEND_API_KEY")

        resend.api_key = api_key
        resend.Emails.send(
            {
                "from": os.getenv("FROM_EMAIL", "onboarding@resend.dev"),
                "to": [to_email],
                "subject": subject,
                "html": html_body,
            },
            options={"idempotency_key": idempotency_key} if idempotency_key else None,
        )
        return True
    except Exception as exc:
        print(f"[marketplace-notification] email error: {exc}")
        return False


def safe_send_push_to_user(
    db: Session,
    user_id: Optional[int],
    title: str,
    message: str,
) -> bool:
    if not user_id:
        return False

    try:
        send_push_to_latest_user_token(
            db=db,
            user_id=user_id,
            title=title,
            message=message,
        )
        return True
    except Exception as exc:
        print(f"[marketplace-notification] push user {user_id} error: {exc}")
        return False


def safe_send_push_to_roles(
    db: Session,
    roles: Iterable[str],
    title: str,
    message: str,
) -> int:
    users = (
        db.query(models.User)
        .filter(
            models.User.role.in_(set(roles)),
            models.User.is_active == True,
        )
        .all()
    )

    sent = 0
    for user in users:
        if safe_send_push_to_user(db, user.id, title, message):
            sent += 1
    return sent


def _order_items_html(order: models.MarketplaceOrder) -> str:
    rows = []
    for item in order.items:
        rows.append(
            "<tr>"
            f"<td>{html.escape(item.product_name_snapshot)}</td>"
            f"<td>{item.quantity}</td>"
            f"<td>${float(item.unit_price_snapshot or 0):.2f}</td>"
            f"<td>${float(item.total_snapshot or 0):.2f}</td>"
            "</tr>"
        )
    return "".join(rows)


def marketplace_whatsapp_contact() -> str:
    return """
    <p>Si necesita más información sobre su pedido, contáctenos por WhatsApp.</p>
    <p style="margin:18px 0 0">
      <a href="https://wa.me/593960245139"
        style="display:inline-block;padding:12px 18px;background:#006054;border-radius:8px;color:#ffffff;font-weight:bold;text-decoration:none">
        Contactar por WhatsApp
      </a>
    </p>
    """


def notify_customer_order(
    db: Session,
    order: models.MarketplaceOrder,
    subject: str,
    message: str,
    include_summary: bool = False,
    *,
    include_shipping: bool = False,
    marketplace_branding: bool = False,
    include_contact: bool = False,
    include_purchase_details: bool = False,
) -> bool:
    email = order.customer_email or order.billing_email
    detail = ""
    doctor_notice = ""
    closing = (
        "<p>Gracias por confiar en Mayu.</p>"
        if marketplace_branding
        else "<p>Gracias por confiar en Mayu Wellness Club.</p>"
    )
    header_title = "Marketplace Mayu" if marketplace_branding else "Farmacia Mayu"
    if include_summary:
        header_title = "Marketplace Mayu"
        closing = f"""
        <p>Gracias por confiar en Marketplace Mayu.</p>
        <p>En un plazo de 24 horas laborables, le enviaremos por correo electrónico el número de guía de su pedido.</p>
        {marketplace_whatsapp_contact()}
        """
        if getattr(order, "doctor_prescriber_identifier", None):
            doctor_notice = f"""
            <div style="margin:16px 0;padding:14px 16px;border-radius:14px;background:#f4f4f1;border:1px solid #d8e6e2">
              <p style="margin:0 0 8px 0"><strong>Doctor afiliado:</strong> {html.escape(order.doctor_prescriber_identifier or "")}</p>
              <p style="margin:0 0 6px 0"><strong>Beneficio Doctor Prescriptor:</strong> 30% en efectivo/WhatsApp o 22% con tarjeta/PayPhone.</p>
              <p style="margin:0"><strong>Pago administrativo:</strong> mensual, cada día 21.</p>
            </div>
            """
    if include_summary or include_purchase_details:
        detail = f"""
        <table style="width:100%;border-collapse:collapse">
          <thead><tr><th>Producto</th><th>Cant.</th><th>Precio</th><th>Total</th></tr></thead>
          <tbody>{_order_items_html(order)}</tbody>
        </table>
        <p>Subtotal: ${float(order.subtotal or 0):.2f}</p>
        <p>Descuento: ${float(order.discount_amount or 0):.2f}</p>
        <p><strong>Total: ${float(order.total or 0):.2f} {order.currency}</strong></p>
        {doctor_notice}
        """

    tracking = ""
    if order.tracking_number or order.tracking_url:
        tracking = f"""
        <p>Transportista: {html.escape(order.carrier or "-")}</p>
        <p>Guía: {html.escape(order.tracking_number or "-")}</p>
        <p><a href="{html.escape(order.tracking_url or "#")}">Ver seguimiento</a></p>
        """

    if include_shipping:
        header_title = "Marketplace Mayu"
        closing = f"""
        <p>Una vez generada la guía, la entrega toma entre 24 y 48 horas laborables, según la dirección de entrega.</p>
        {marketplace_whatsapp_contact()}
        <p>Gracias por confiar en Mayu.</p>
        """

    if include_contact:
        closing = marketplace_whatsapp_contact() + closing

    body = f"""
    <div style="font-family:Arial,sans-serif;max-width:680px;margin:auto;padding:24px;color:#1d2525">
      {mayu_email_header(header_title)}
      <div style="padding:24px;border:1px solid #d8e6e2;border-top:0;border-radius:0 0 18px 18px">
      <p>Hola {html.escape(order.customer_name or "cliente Mayu")},</p>
      <p>{html.escape(message)}</p>
      <p><strong>Pedido: {html.escape(order.order_code)}</strong></p>
      {detail}
      {tracking}
      {closing}
      </div>
    </div>
    """
    idempotency_key = None
    if include_shipping:
        digest = sha256(f"{email}\n{body}".encode()).hexdigest()
        idempotency_key = f"marketplace-tracking/{order.id}/{digest}"
    sent = safe_send_email(email, subject, body, idempotency_key=idempotency_key)
    if not include_shipping or sent:
        safe_send_push_to_user(db, order.user_id, subject, message)
    return sent


def add_tracking_history(
    db: Session,
    order: models.MarketplaceOrder,
    status: str,
    note: Optional[str] = None,
    created_by: Optional[int] = None,
) -> models.MarketplaceOrderTrackingHistory:
    history = models.MarketplaceOrderTrackingHistory(
        marketplace_order_id=order.id,
        status=status,
        note=note,
        carrier=order.carrier,
        tracking_number=order.tracking_number,
        tracking_url=order.tracking_url,
        created_by=created_by,
    )
    db.add(history)
    return history
