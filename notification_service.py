import html
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from hashlib import sha256
from typing import Iterable, Optional

import resend
from pharmacy_billing import order_shipping_fee, order_shipping_quote_pending, shipping_label
from sqlalchemy.orm import Session

import models
from marketplace_email_style import FONT_STACK, marketplace_email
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
        unit_price = float(item.unit_price_snapshot or 0)
        price_text = f"${unit_price:.2f}"
        if round(unit_price * item.quantity, 2) != round(float(item.total_snapshot or 0), 2):
            price_text += " por unidad suelta · oferta aplicada al total"
        rows.append(
            "<tr>"
            f"<td>{html.escape(item.product_name_snapshot)}</td>"
            f"<td>{item.quantity}</td>"
            f"<td>{price_text}</td>"
            f"<td>${float(item.total_snapshot or 0):.2f}</td>"
            "</tr>"
        )
    return "".join(rows)


def pharmacy_order_date(created_at: Optional[datetime]) -> str:
    if created_at is None:
        return "No registrada"
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(ZoneInfo("America/Guayaquil")).strftime("%d/%m/%Y %H:%M (Ecuador continental)")


def pharmacy_order_product_rows(items: list) -> str:
    return "".join(
        f"<li>{html.escape(str(item.get('title') or 'Producto'))} "
        f"x{int(item.get('quantity') or 0)} — "
        f"${float(item.get('total') or 0):.2f} USD</li>"
        for item in items
    )


PHARMACY_NEW_ORDER_TEAM_EMAIL = "liderfarmaciacuenca@gmail.com"


def notify_pharmacy_new_order(*, reference: str, channel: str, total: float, created_at: datetime):
    """First event only. Never send a customer's address, ID or payment instructions."""
    body = f"""
    <div style="max-width:680px;margin:auto;color:#17201f">
      {mayu_email_header("Nuevo pedido · Marketplace Mayu")}
      <div style="padding:24px">
        <p>Se registró un nuevo pedido por {html.escape(channel)}.</p>
        <p><strong>Referencia</strong> {html.escape(reference)}</p>
        <p><strong>Fecha del pedido</strong> {pharmacy_order_date(created_at)}</p>
        <p><strong>Total</strong> ${float(total):.2f} USD</p>
        <p>El pago está pendiente de verificación. Revisa la referencia en el panel de Farmacia.</p>
      </div>
    </div>
    """
    return safe_send_email(PHARMACY_NEW_ORDER_TEAM_EMAIL, "Nuevo pedido", marketplace_email(body),
                           idempotency_key=f"marketplace-new-order/{channel.lower()}/{reference}")


def send_pharmacy_order_received_email(
    client_transaction_id: str,
    buyer_name: str,
    buyer_email: str,
    total: float,
    items: list,
    city: Optional[str],
    address: Optional[str],
    doctor_identifier: Optional[str] = None,
    pharmacy_loyalty_identifier: Optional[str] = None,
    wellness_code: Optional[str] = None,
    discount_amount: float = 0,
    *,
    created_at: datetime,
    shipping_fee: Optional[float] = None,
    shipping_quote_pending: bool = False,
):
    """Correo comercial para el comprador, sin instrucciones administrativas."""
    if not buyer_email or not buyer_email.strip():
        return {"sent": False, "detail": "Compra sin correo del cliente"}

    shipping_row = (f"<tr><td><strong>Envío</strong></td><td>{shipping_label(shipping_fee, shipping_quote_pending)}</td></tr>"
                    if shipping_fee is not None or shipping_quote_pending else "")
    total_label = "Total de productos" if shipping_quote_pending else "Total"
    order_notice = (
        "Recibimos tu pedido por el valor de los productos. Comunícate con el equipo Mayu por "
        "WhatsApp para cotizar el envío y confirmar el importe antes del pago."
        if shipping_quote_pending else
        "Estamos verificando el pago de tu pedido. Te enviaremos un nuevo correo "
        "cuando la compra esté confirmada y entre a preparación."
    )
    order_state = "Envío por cotizar" if shipping_quote_pending else "Pago en verificación"
    product_rows = pharmacy_order_product_rows(items)
    delivery_rows = ""
    if city or address:
        delivery_rows = f"""
        <h3>Datos de entrega</h3>
        <table style="width:100%;border-collapse:collapse">
          <tr><td><strong>Ciudad</strong></td><td>{html.escape(city or '-')}</td></tr>
          <tr><td><strong>Dirección</strong></td><td>{html.escape(address or '-')}</td></tr>
        </table>
        """
    benefit_rows = []
    if doctor_identifier:
        benefit_rows.append(
            "<li><strong>Doctor Prescriptor:</strong> código registrado para este pedido.</li>"
        )
    if pharmacy_loyalty_identifier:
        benefit_rows.append(
            "<li><strong>Tarjeta de puntos Mayu:</strong> los puntos se acreditan "
            "cuando Farmacia confirma el pago.</li>"
        )
    if wellness_code and not discount_amount:
        benefit_rows.append("<li>Socio Mayu Wellness Club. Se mantuvieron los precios finales de los productos.</li>")
    elif wellness_code:
        benefit_rows.append(
            f"<li><strong>Socio Mayu Wellness Club:</strong> descuento del 10% "
            f"aplicado (${float(discount_amount or 0):.2f} USD).</li>"
        )
    benefits_section = (
        "<h3>Beneficios aplicados</h3><ul>" + "".join(benefit_rows) + "</ul>"
        if benefit_rows
        else "<p><strong>Modalidad:</strong> compra directa sin afiliaciones.</p>"
    )
    body = f"""
    <div style="max-width:680px;margin:auto;color:#17201f">
      {mayu_email_header("Compra recibida · Marketplace Mayu")}
      <div style="padding:24px;border:1px solid #d9e4e1;border-top:0">
        <h2 style="margin-top:0">Hemos recibido tu compra</h2>
        <p>Hola {html.escape(buyer_name or 'Cliente')},</p>
        <p>{order_notice}</p>
        <table style="width:100%;border-collapse:collapse">
          <tr><td><strong>Pedido</strong></td><td>{html.escape(client_transaction_id)}</td></tr>
          <tr><td><strong>Fecha del pedido</strong></td><td>{pharmacy_order_date(created_at)}</td></tr>
          <tr><td><strong>Estado</strong></td><td>{order_state}</td></tr>
          {shipping_row}
          <tr><td><strong>{total_label}</strong></td><td>${total:.2f} USD</td></tr>
        </table>
        <h3>Resumen de tu compra</h3><ul>{product_rows}</ul>
        {benefits_section}
        {delivery_rows}
        <p>Cuando el pedido sea enviado recibirás la transportadora, el número de
        guía y el enlace de seguimiento.</p>
        <p>Gracias por confiar en Mayu.</p>
      </div>
    </div>
    """
    return safe_send_email(
        buyer_email.strip(),
        f"Recibimos tu compra · {client_transaction_id}",
        marketplace_email(body),
    )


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


SHIPPING_CALL_NOTICE = (
    "Su pedido ha sido enviado. Servientrega le llamará a su celular para coordinar la entrega. "
    "Por favor, esté pendiente de las llamadas."
)


def shipment_notes(notes: Optional[str]) -> str:
    extra = (notes or "").replace(SHIPPING_CALL_NOTICE, "").strip()
    if extra in {"Pedido preparado por logística", "Pedido aprobado por farmacia", "Despachado por logística"}:
        extra = ""
    return SHIPPING_CALL_NOTICE + ("\n" + extra if extra else "")


PHARMACY_CATALOG_URL = "https://mayuecuador.com/marketplacemayu/"
DELIVERED_ORDER_MESSAGES = (
    "Tu salud se construye cada día. Gracias por permitirnos acompañarte en este camino.",
    "Reconectar con la naturaleza es reconectar con tu salud. Gracias por elegir MAYU.",
    "Cada decisión consciente es una oportunidad para transformar tu bienestar.",
    "Aprender a cuidar tu salud es una de las mejores inversiones de tu vida.",
    "Más que productos, compartimos contigo una forma consciente y natural de vivir.",
)


def delivered_order_closing(order_code: str, customer_name: Optional[str] = None) -> str:
    # Vary the message between orders and keep it stable if the same email is resent.
    digest = sha256(order_code.encode("utf-8")).digest()
    message = DELIVERED_ORDER_MESSAGES[int.from_bytes(digest, "big") % len(DELIVERED_ORDER_MESSAGES)]
    name_parts = (customer_name or "").split(maxsplit=1)
    if name_parts:
        message = f"{name_parts[0]}, {message[0].lower()}{message[1:]}"
    return (
        marketplace_whatsapp_contact()
        + f'''<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
                    style="width:100%;margin:20px 0 12px">
                <tr><td bgcolor="#E1F2EF" style="background-color:#E1F2EF;color:#015850;
                    border-left:4px solid #FFAC28;border-radius:8px;padding:16px 20px;
                    font-family:{FONT_STACK};font-size:18px;line-height:1.5;font-weight:bold">
                  <p style="margin:0">{html.escape(message)}</p>
                </td></tr></table>'''
        + f'<p><a href="{PHARMACY_CATALOG_URL}" style="color:#006054;font-weight:bold">'
          'Ver el catálogo de Marketplace Mayu</a></p>'
    )


def notify_customer_order(
    db: Session,
    order: models.MarketplaceOrder,
    subject: str,
    message: str,
    include_summary: bool = False,
    *,
    include_shipping: bool = False,
    include_delivery: bool = False,
) -> bool:
    email = order.customer_email or order.billing_email
    detail = ""
    shipping_notice = ""
    order_date = ""
    doctor_notice = ""
    closing = (
        delivered_order_closing(order.order_code, order.customer_name)
        if include_delivery
        else "<p>Gracias por confiar en Mayu Wellness Club.</p>"
    )
    header_title = "Marketplace Mayu" if include_delivery else "Farmacia Mayu"
    if include_summary:
        header_title = "Marketplace Mayu"
        shipping_notice = (
            "<p>Te enviaremos un nuevo correo cuando tu pedido esté enviado. "
            "Tu envío puede tardar de 24 a 48 horas desde que recibas tu guía, "
            "dependiendo de tu dirección en Ecuador.</p>"
        )
        order_date = f"<p><strong>Fecha del pedido:</strong> {pharmacy_order_date(order.created_at)}</p>"
        closing = marketplace_whatsapp_contact() + "<p>Gracias por confiar en Mayu.</p>"
        if getattr(order, "doctor_prescriber_identifier", None):
            doctor_notice = f"""
            <div style="margin:16px 0;padding:14px 16px;border-radius:14px;background:#f4f4f1;border:1px solid #d8e6e2">
              <p style="margin:0 0 8px 0"><strong>Doctor afiliado:</strong> {html.escape(order.doctor_prescriber_identifier or "")}</p>
              <p style="margin:0 0 6px 0"><strong>Beneficio Doctor Prescriptor:</strong> 30% en efectivo/WhatsApp o 22% con tarjeta/PayPhone.</p>
              <p style="margin:0"><strong>Pago administrativo:</strong> mensual, cada día 21.</p>
            </div>
            """
    if include_summary or include_delivery:
        fee = order_shipping_fee(order)
        pending = order_shipping_quote_pending(order)
        shipping_line = f"<p>Envío: {shipping_label(fee, pending)}</p>" if fee is not None or pending else ""
        total_label = "Total de productos" if pending else "Total"
        detail = f"""
        <table style="width:100%;border-collapse:collapse">
          <thead><tr><th>Producto</th><th>Cant.</th><th>Precio</th><th>Total</th></tr></thead>
          <tbody>{_order_items_html(order)}</tbody>
        </table>
        <p>Subtotal: ${float(order.subtotal or 0):.2f}</p>
        <p>Descuento: ${float(order.discount_amount or 0):.2f}</p>
        {shipping_line}
        <p><strong>{total_label}: ${float(order.total or 0):.2f} {order.currency}</strong></p>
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
        <p><strong>Nota de envío</strong><br>{SHIPPING_CALL_NOTICE}</p>
        <p>Una vez generada la guía, la entrega toma entre 24 y 48 horas laborables, según la dirección de entrega.</p>
        {marketplace_whatsapp_contact()}
        <p>Gracias por confiar en Mayu.</p>
        """

    body = f"""
    <div style="max-width:680px;margin:auto;padding:24px;color:#1d2525">
      {mayu_email_header(header_title)}
      <div style="padding:24px;border:1px solid #d8e6e2;border-top:0;border-radius:0 0 18px 18px">
      <p>Hola {html.escape(order.customer_name or "cliente Mayu")},</p>
      <p>{html.escape(message)}</p>
      {shipping_notice}
      <p><strong>Pedido: {html.escape(order.order_code)}</strong></p>
      {order_date}
      {detail}
      {tracking}
      {closing}
      </div>
    </div>
    """
    body = marketplace_email(body)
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


def notify_pharmacy_purchase_confirmed(db: Session, order: models.MarketplaceOrder) -> bool:
    return notify_customer_order(
        db, order, "Compra confirmada",
        f"Tu compra {order.order_code} ha sido confirmada por Marketplace Mayu.",
        include_summary=True,
    )
