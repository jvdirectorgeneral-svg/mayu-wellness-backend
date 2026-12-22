from fastapi.responses import FileResponse
from marketplace_email_style import EMAIL_FONT_DIR, marketplace_email
from pharmacy_offers import active_offers, catalog_offer, quantities, price_line
from pharmacy_shipping import DESTINATION_DESCRIPTION, validate_shipping_channel
from pharmacy_billing import (BILLING_RULE, merchandise_total, order_shipping_fee, order_shipping_quote_pending, pharmacy_amounts,
                              pharmacy_shipping, shipping_label, validate_pharmacy_billing)
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy.orm import Session, selectinload
from pydantic import BaseModel
from pydantic import Field, StrictInt
from pharmacy_checkout_privacy import checkout_consent
from pharmacy_stock_launch import was_test, stock_operation_lock
from inventory_quantities import InventoryUnit
from pharmacy_stock_catalog import PACKAGED_SKUS, admin_inventory, catalog_lock, family, is_packaged_product, reconcile, uses_legacy
from typing import Annotated, Literal, Optional, List
import json
import secrets
from pharmacy_stock_release import restore_pharmacy_reservation
from datetime import date, datetime
from urllib.parse import urlsplit
import os
import html
import cloudinary
import cloudinary.uploader

from database import SessionLocal
from dependencies import get_current_user, get_checkout_user
import models
from marketing_contacts import upsert_marketing_contact
from notification_service import (
    SHIPPING_CALL_NOTICE,
    shipment_notes,
    notify_pharmacy_new_order,
    add_tracking_history,
    mayu_email_header,
    notify_customer_order,
    notify_pharmacy_purchase_confirmed,
    pharmacy_order_date,
    send_pharmacy_order_received_email,
    safe_send_email,
    safe_send_push_to_roles,
)
from pharmacy_loyalty import (
    credit_marketplace_order_if_paid,
    sync_marketplace_loyalty_wallet_after_commit,
)
from doctor_prescribers import (
    safe_send_doctor_apple_wallet_update_pushes,
    safe_update_doctor_google_wallet_object,
)

router = APIRouter(prefix="/marketplace", tags=["marketplace"])


@router.get("/email-fonts/{filename}", response_class=FileResponse)
def marketplace_email_font(filename: Literal["MontserratAlternates-Regular.woff2", "MontserratAlternates-Bold.woff2"]):
    return FileResponse(
        EMAIL_FONT_DIR / filename, media_type="font/woff2",
        headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=604800"},
    )


class CategoryCreate(BaseModel):
    name: str
    description: Optional[str] = None
    active: bool = True


class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    active: Optional[bool] = None


class ProductCreate(BaseModel):
    name: str
    category_id: Optional[int] = None
    price: float = 0
    stock: int = 0
    image_url: Optional[str] = None
    video_url: Optional[str] = None
    short_description: Optional[str] = None
    description: Optional[str] = None
    benefits: Optional[str] = None
    ingredients: Optional[str] = None
    suggested_dose: Optional[str] = None
    usage_instructions: Optional[str] = None
    warnings: Optional[str] = None
    presentation: Optional[str] = None
    active: bool = True


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    category_id: Optional[int] = None
    price: Optional[float] = None
    stock: Optional[int] = None
    image_url: Optional[str] = None
    video_url: Optional[str] = None
    short_description: Optional[str] = None
    description: Optional[str] = None
    benefits: Optional[str] = None
    ingredients: Optional[str] = None
    suggested_dose: Optional[str] = None
    usage_instructions: Optional[str] = None
    warnings: Optional[str] = None
    presentation: Optional[str] = None
    active: Optional[bool] = None


class MarketplaceOrderItemCreate(BaseModel):
    product_id: int
    quantity: int = 1


class MarketplaceOrderCreate(BaseModel):
    customer_name: str
    customer_phone: str
    customer_email: Optional[str] = None
    city: Optional[str] = Field(default=None, description=DESTINATION_DESCRIPTION)
    address: Optional[str] = None
    delivery_notes: Optional[str] = None

    billing_name: Optional[str] = None
    billing_identification: Optional[str] = None
    billing_email: Optional[str] = None
    billing_phone: Optional[str] = None
    billing_address: Optional[str] = None

    items: List[MarketplaceOrderItemCreate]
    discount_code: Optional[str] = None
    pharmacy_loyalty_identifier: Optional[str] = None
    doctor_prescriber_identifier: Optional[str] = None
    payment_method: str = "whatsapp"
    checkout_privacy_version: Optional[str] = None
    checkout_total_cents: Optional[StrictInt] = None


class MarketplaceOrderAdminUpdate(BaseModel):
    restock_return: Optional[bool] = None
    refund_reference: Optional[str] = None
    payment_status: Optional[str] = None
    status: Optional[str] = None
    shipping_notes: Optional[str] = None


class MarketplaceOrderLogisticsUpdate(BaseModel):
    status: Optional[str] = None
    carrier: Optional[str] = None
    tracking_number: Optional[str] = None
    tracking_url: Optional[str] = None
    shipping_notes: Optional[str] = None


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def require_pharmacy_admin(current_user: models.User):
    if not current_user:
        raise HTTPException(status_code=401, detail="No autenticado")

    if not getattr(current_user, "is_active", True):
        raise HTTPException(status_code=403, detail="Usuario inactivo")

    if current_user.role not in {"superadmin", "admin", "pharmacy_admin"}:
        raise HTTPException(status_code=403, detail="Acceso solo para Farmacia Mayu")


def require_pharmacy_admin_or_logistics(current_user: models.User):
    if not current_user:
        raise HTTPException(status_code=401, detail="No autenticado")

    if not getattr(current_user, "is_active", True):
        raise HTTPException(status_code=403, detail="Usuario inactivo")

    if current_user.role not in {
        "superadmin",
        "admin",
        "pharmacy_admin",
        "pharmacy_logistics",
        "logistics",
    }:
        raise HTTPException(
            status_code=403,
            detail="Acceso solo para Farmacia o Logística Mayu",
        )


def require_pharmacy_logistics(current_user: models.User):
    if not current_user:
        raise HTTPException(status_code=401, detail="No autenticado")

    if not getattr(current_user, "is_active", True):
        raise HTTPException(status_code=403, detail="Usuario inactivo")

    if current_user.role not in {
        "superadmin",
        "admin",
        "pharmacy_admin",
        "pharmacy_logistics",
        "logistics",
    }:
        raise HTTPException(status_code=403, detail="Acceso solo para logística")


def category_to_dict(category: models.MarketplaceCategory):
    return {
        "id": category.id,
        "name": category.name,
        "description": category.description,
        "active": category.active,
        "created_at": category.created_at,
    }


def is_essential_oil(product):
    category = product.category_rel
    return product.category_id == 1 or (
        category is not None and category.name.strip().casefold() in {
            "aceites esenciales de grado terapeutico",
            "aceites esenciales de grado terapéutico",
        }
    )


def inventory_stock(product):
    variant = product.stock_presentation
    if variant is None or uses_legacy(variant, variant.pool):
        # Imported essential-oil stock is not a confirmed physical count.
        return 0 if is_essential_oil(product) else product.stock
    return variant.pool.balance // variant.amount if variant.pool.balance is not None else 0


def check_inventory(db, lines, *, consume=False):
    """Validate the whole basket (including repeated IDs and mixed sizes)."""
    from collections import Counter

    if consume:
        stock_operation_lock(db)
    quantities = Counter()
    for product, quantity in lines:
        if type(quantity) is not int or quantity <= 0:
            raise HTTPException(400, "Cantidad de producto inválida")
        quantities[product.id] += quantity
    q = db.query(models.MarketplaceProduct).filter(
        models.MarketplaceProduct.id.in_(quantities),
        models.MarketplaceProduct.archived_at.is_(None),
    ).order_by(models.MarketplaceProduct.id)
    products = (q.with_for_update() if consume else q).populate_existing().all()
    if len(products) != len(quantities):
        raise HTTPException(409, "Cambió el catálogo. Vuelve a revisar tu carrito.")
    ids = {p.stock_presentation.pool_id for p in products if p.stock_presentation}
    q = db.query(models.MarketplaceStockPool).filter(models.MarketplaceStockPool.id.in_(ids)).order_by(models.MarketplaceStockPool.id)
    pools = {r.id: r for r in (q.with_for_update() if consume else q).populate_existing().all()}
    totals = Counter()
    entries = []
    for product in products:
        variant = product.stock_presentation
        qty = quantities[product.id]
        pool = pools[variant.pool_id] if variant else None
        if pool is not None and not uses_legacy(variant, pool):
            totals[pool.id] += qty * variant.amount
        else:
            if (0 if is_essential_oil(product) else product.stock) < qty:
                raise HTTPException(400, f"Stock insuficiente: {product.name}")
            entries.append((product, "stock", qty, "product", "unit"))
    for pool_id, amount in totals.items():
        pool = pools[pool_id]
        if pool.balance is None or pool.balance < amount:
            raise HTTPException(400, f"Stock insuficiente: {pool.name}")
        entries.append((pool, "balance", amount, "pool", pool.unit))
    debits = []
    if consume:
        for row, field, amount, kind, unit in entries:
            setattr(row, field, getattr(row, field) - amount)
            debits.append(dict(kind=kind, id=row.id, amount=amount, unit=unit))
    return debits


class StockVariantInput(BaseModel):
    product_id: StrictInt
    amount: StrictInt


class StockPoolInput(BaseModel):
    name: str
    unit: InventoryUnit
    presentations: List[StockVariantInput]


class StockBalanceInput(BaseModel):
    balance: StrictInt


@router.post("/inventory/pools")
def configure_stock_pool(payload: StockPoolInput, db: Session = Depends(get_db),
                         current_user: models.User = Depends(get_current_user)):
    require_pharmacy_admin(current_user)
    catalog_lock(db)
    name = payload.name.strip()
    ids = {v.product_id for v in payload.presentations}
    if not name or not ids or len(ids) != len(payload.presentations):
        raise HTTPException(status_code=400, detail="Nombre o presentaciones inválidos")
    if any(v.amount < 1 or (payload.unit == InventoryUnit.UNIT and v.amount != 1)
           for v in payload.presentations):
        raise HTTPException(status_code=400, detail="Contenido por presentación inválido")
    products = db.query(models.MarketplaceProduct).filter(
        models.MarketplaceProduct.id.in_(ids), models.MarketplaceProduct.archived_at.is_(None)
    ).order_by(models.MarketplaceProduct.id).with_for_update().all()
    if len(products) != len(ids) or any(p.stock_presentation for p in products):
        raise HTTPException(status_code=409, detail="Presentación inexistente o ya vinculada")
    if any(is_packaged_product(p) for p in products):
        raise HTTPException(400, "Este producto se cuenta por unidad en su propia fila de inventario.")
    if any(is_essential_oil(p) for p in products) and (
        payload.unit != InventoryUnit.ML or any(not is_essential_oil(p) for p in products)
    ):
        raise HTTPException(status_code=400, detail="Los aceites esenciales requieren un saldo en ml")
    if db.query(models.MarketplaceStockPool).filter_by(name=name).first():
        raise HTTPException(status_code=409, detail="Ya existe un saldo con ese nombre")
    pool = models.MarketplaceStockPool(name=name, unit=payload.unit.value, balance=None)
    db.add(pool)
    db.flush()
    db.add_all([models.MarketplaceStockPresentation(product_id=v.product_id, pool_id=pool.id,
                                                     amount=v.amount) for v in payload.presentations])
    db.commit()
    return {"id": pool.id}


@router.put("/inventory/pools/{pool_id}/balance")
def set_stock_balance(pool_id: int, payload: StockBalanceInput, db: Session = Depends(get_db),
                      current_user: models.User = Depends(get_current_user)):
    require_pharmacy_admin_or_logistics(current_user)
    if payload.balance < 0:
        raise HTTPException(status_code=400, detail="El saldo no puede ser negativo")
    pool = db.query(models.MarketplaceStockPool).filter_by(id=pool_id).with_for_update().first()
    if pool is None:
        raise HTTPException(status_code=404, detail="Saldo de inventario no encontrado")
    if pool.packaged_product_id is not None:
        raise HTTPException(409, "Este producto se cuenta por unidad. Recarga el inventario.")
    pool.count_revision += 1
    pool.balance = payload.balance
    db.commit()
    return {"id": pool.id, "balance": pool.balance, "unit": pool.unit}


def product_to_dict(product: models.MarketplaceProduct, *, admin=False, include_suggested_dose=True):
    name, presentation = product.name, product.presentation
    packaged = is_packaged_product(product)
    if not admin and packaged:
        size = (presentation or "").strip()
        if product.id in PACKAGED_SKUS:
            presentation = "1 unidad"
        elif size.lower().endswith(("ml", "mililitros")):
            presentation = f"1 unidad de {size}"
        if size and name.endswith(f" — {size}"):
            name = name.removesuffix(size) + presentation
    return {
        "id": product.id,
        "name": name,
        "category_id": product.category_id,
        "category_name": product.category_rel.name if product.category_rel else None,
        "price": product.price,
        **({} if admin else catalog_offer(product.id)),
        "stock": inventory_stock(product),
        **({"stock_unit": product.stock_presentation.pool.unit if product.stock_presentation else "unit"}
           if packaged else {}),
        **({"requires_inventory_setup": is_essential_oil(product) and product.stock_presentation is None} if admin else {}),
        **({"inventory": admin_inventory(product.stock_presentation)}
           if admin and product.stock_presentation else {}),
        "image_url": product.image_url,
        "video_url": getattr(product, "video_url", None),
        "short_description": product.short_description,
        "description": product.description,
        "benefits": product.benefits,
        "ingredients": product.ingredients,
        **({"suggested_dose": product.suggested_dose} if include_suggested_dose else {}),
        "usage_instructions": product.usage_instructions,
        "warnings": product.warnings,
        "presentation": presentation,
        "active": product.active,
        "created_by": product.created_by,
        "created_at": product.created_at,
        "updated_at": product.updated_at,
    }


class BulkStockChange(BaseModel):
    kind: Literal["pool", "product"]
    id: StrictInt
    expected: Optional[StrictInt]
    balance: StrictInt


class BulkStockInput(BaseModel):
    changes: List[BulkStockChange]


@router.put("/inventory/bulk-balances")
def set_bulk_stock_balances(
    payload: BulkStockInput,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)
    changes = {(item.kind, item.id): item for item in payload.changes}
    if not changes or len(changes) != len(payload.changes) or len(changes) > 5000:
        raise HTTPException(status_code=422, detail="La lista de saldos es inválida o contiene duplicados.")
    if any(change.id <= 0 or not 0 <= change.balance <= 2147483647 for change in changes.values()):
        raise HTTPException(status_code=422, detail="Cada saldo debe ser un entero válido no negativo.")

    pool_ids = [key for kind, key in changes if kind == "pool"]
    product_ids = [key for kind, key in changes if kind == "product"]
    products = db.query(models.MarketplaceProduct).filter(
        models.MarketplaceProduct.id.in_(product_ids), models.MarketplaceProduct.archived_at.is_(None)
    ).order_by(models.MarketplaceProduct.id).with_for_update().all()
    pools = db.query(models.MarketplaceStockPool).filter(
        models.MarketplaceStockPool.id.in_(pool_ids)
    ).order_by(models.MarketplaceStockPool.id).with_for_update().all()
    if len(pools) != len(pool_ids) or len(products) != len(product_ids):
        raise HTTPException(status_code=409, detail="Cambió el catálogo. Recarga el inventario antes de guardar.")

    for pool in pools:
        if pool.packaged_product_id is not None or pool.balance != changes["pool", pool.id].expected:
            raise HTTPException(status_code=409, detail=f"Cambió el saldo de {pool.name}. Recarga el inventario.")
    for product in products:
        if product.stock_presentation or is_essential_oil(product):
            raise HTTPException(status_code=409, detail=f"Revisa el saldo compartido de {product.name}.")
        if product.stock != changes["product", product.id].expected:
            raise HTTPException(status_code=409, detail=f"Cambió el saldo de {product.name}. Recarga el inventario.")

    for pool in pools:
        pool.count_revision += 1
        pool.balance = changes["pool", pool.id].balance
    for product in products:
        product.stock = changes["product", product.id].balance
    db.commit()
    return {"updated": len(changes)}


TRACKING_EMAIL_SENT = "tracking_email_sent"


def tracking_email_sent(order: models.MarketplaceOrder) -> bool:
    return any(
        event.status == TRACKING_EMAIL_SENT
        and event.carrier == order.carrier
        and event.tracking_number == order.tracking_number
        and event.tracking_url == order.tracking_url
        for event in order.tracking_history
    )


def order_to_dict(order: models.MarketplaceOrder):
    payment_method = (order.payment_method or "").strip().lower()
    doctor_percent = 22.0 if payment_method in {
        "payphone", "paypal", "nuvei", "card", "credit_card", "tarjeta"
    } else 30.0
    goods_total = merchandise_total(order)
    discount_percent = float(getattr(order, "discount_percent", 0) or 0)
    discount_amount = float(getattr(order, "discount_amount", 0) or 0)
    pharmacy_code = getattr(order, "pharmacy_loyalty_identifier", None)
    doctor_code = getattr(order, "doctor_prescriber_identifier", None)
    wellness_code = getattr(order, "discount_code", None)
    billing_requested = bool(
        getattr(order, "billing_identification", None)
        or getattr(order, "billing_name", None)
        or getattr(order, "billing_email", None)
        or getattr(order, "billing_phone", None)
        or getattr(order, "billing_address", None)
    )
    affiliation_summary = {
        "purchase_type": (
            "direct"
            if not pharmacy_code and not doctor_code and not wellness_code
            else "with_benefits"
        ),
        "pharmacy_loyalty": {
            "applies": bool(pharmacy_code),
            "identifier": pharmacy_code,
            "description": (
                "Acumula puntos cuando Farmacia confirma el pago."
                if pharmacy_code
                else "No vinculada."
            ),
        },
        "doctor_prescriber": {
            "applies": bool(doctor_code),
            "identifier": doctor_code,
            "commission_percent": doctor_percent if doctor_code else 0,
            "commission_amount": (
                round(goods_total * doctor_percent / 100, 2) if doctor_code else 0
            ),
            "description": (
                f"Beneficio Doctor Prescriptor {doctor_percent:.0f}% por "
                f"{'tarjeta preferida' if doctor_percent == 22 else 'WhatsApp/efectivo'}."
                if doctor_code
                else "No vinculado."
            ),
        },
        "mayu_wellness": {
            "applies": bool(wellness_code),
            "identifier": wellness_code,
            "discount_percent": discount_percent if wellness_code else 0,
            "discount_amount": round(discount_amount, 2) if wellness_code else 0,
            "description": (
                f"Descuento socio Mayu Wellness Club {discount_percent:.0f}% aplicado."
                if wellness_code
                else "No vinculado."
            ),
        },
        "billing": {
            "requested": billing_requested,
            "description": (
                "Cliente solicitó factura; revisar los datos completos."
                if billing_requested
                else "Compra sin datos adicionales de facturación."
            ),
        },
    }
    return {
        "id": order.id,
        "order_code": order.order_code,
        "user_id": order.user_id,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "customer_email": order.customer_email,
        "city": order.city,
        "address": order.address,
        "delivery_notes": order.delivery_notes,
        "billing_name": getattr(order, "billing_name", None),
        "billing_identification": getattr(order, "billing_identification", None),
        "billing_email": getattr(order, "billing_email", None),
        "billing_phone": getattr(order, "billing_phone", None),
        "billing_address": getattr(order, "billing_address", None),
        "billing_requested": billing_requested,
        "subtotal": order.subtotal,
        "discount_code": getattr(order, "discount_code", None),
        "pharmacy_loyalty_identifier": getattr(order, "pharmacy_loyalty_identifier", None),
        "doctor_prescriber_identifier": getattr(order, "doctor_prescriber_identifier", None),
        "affiliation_summary": affiliation_summary,
        "discount_percent": getattr(order, "discount_percent", 0),
        "discount_amount": getattr(order, "discount_amount", 0),
        "shipping_fee": order_shipping_fee(order),
        "shipping_quote_pending": order_shipping_quote_pending(order),
        "total": order.total,
        "currency": order.currency,
        "payment_method": order.payment_method,
        "continued_from_payphone": '"payphone_handoff"' in (order.raw_payment_payload or ""),
        "payment_status": order.payment_status,
        "paypal_capture_id": (json.loads(order.raw_payment_payload or "{}").get("paypal", {}).get("capture")
                              if payment_method == "paypal" else None),
        "status": order.status,
        "whatsapp_message": order.whatsapp_message,
        "payphone_transaction_id": order.payphone_transaction_id,
        "payphone_payment_url": order.payphone_payment_url,
        "raw_payment_payload": getattr(order, "raw_payment_payload", None),
        "admin_verified": getattr(order, "admin_verified", False),
        "admin_verified_at": getattr(order, "admin_verified_at", None),
        "admin_verified_by": getattr(order, "admin_verified_by", None),
        "carrier": getattr(order, "carrier", None),
        "tracking_number": getattr(order, "tracking_number", None),
        "tracking_url": getattr(order, "tracking_url", None),
        "shipping_notes": getattr(order, "shipping_notes", None),
        "approved_at": getattr(order, "approved_at", None),
        "prepared_at": getattr(order, "prepared_at", None),
        "shipped_at": getattr(order, "shipped_at", None),
        "delivered_at": getattr(order, "delivered_at", None),
        "created_at": order.created_at,
        "order_date_display": pharmacy_order_date(order.created_at),
        "paid_at": order.paid_at,
        "items": [
            {
                "id": item.id,
                "product_id": item.product_id,
                "product_name": item.product_name_snapshot,
                "unit_price": item.unit_price_snapshot,
                "quantity": item.quantity,
                "total": item.total_snapshot,
            }
            for item in order.items
        ],
        "tracking_email_sent": tracking_email_sent(order),
        "tracking_history": [
            {
                "id": event.id,
                "status": event.status,
                "note": event.note,
                "carrier": event.carrier,
                "tracking_number": event.tracking_number,
                "tracking_url": event.tracking_url,
                "created_by": event.created_by,
                "created_at": event.created_at,
            }
            for event in order.tracking_history
            if event.status != TRACKING_EMAIL_SENT
        ],
    }


def build_marketplace_whatsapp_message(order: models.MarketplaceOrder) -> str:
    lines = [
        f"Hola, Mayu. Necesito el código QR o los datos de la cuenta bancaria para pagar el siguiente pedido: {order.order_code}.",
        "",
        "PRODUCTOS:",
    ]

    for item in order.items:
        product_name = item.product_name_snapshot or "Producto Mayu"
        quantity = item.quantity or 1
        line_total = float(item.total_snapshot or 0)
        lines.append(f"- {product_name} x{quantity}: ${line_total:.2f} USD")

    lines.extend(
        [
            "",
            "DATOS DE ENTREGA:",
            f"Cliente: {order.customer_name}",
            f"Teléfono: {order.customer_phone}",
        ]
    )

    if order.customer_email:
        lines.append(f"Email: {order.customer_email}")
    if order.city:
        lines.append(f"Ciudad: {order.city}")
    if order.address:
        lines.append(f"Dirección: {order.address}")
    if order.delivery_notes:
        lines.append(f"Notas de entrega: {order.delivery_notes}")

    if getattr(order, "billing_name", None) or getattr(order, "billing_identification", None):
        lines.extend(["", "DATOS DE FACTURACIÓN:"])
        if order.billing_name:
            lines.append(f"Nombre/Razón social: {order.billing_name}")
        if order.billing_identification:
            lines.append(f"Cédula/RUC: {order.billing_identification}")
        if order.billing_email:
            lines.append(f"Email factura: {order.billing_email}")
        if order.billing_phone:
            lines.append(f"Teléfono factura: {order.billing_phone}")
        if order.billing_address:
            lines.append(f"Dirección factura: {order.billing_address}")

    lines.extend(["", f"Subtotal: ${float(order.subtotal or 0):.2f} USD"])

    discount_amount = float(getattr(order, "discount_amount", 0) or 0)
    if discount_amount > 0:
        if getattr(order, "discount_code", None):
            lines.append(f"Código Mayu Wellness Club: {order.discount_code}")
        lines.append(f"Descuento Mayu Wellness Club 10%: -${discount_amount:.2f} USD")

    if getattr(order, "pharmacy_loyalty_identifier", None):
        lines.append(f"Tarjeta Mayu Magistral: {order.pharmacy_loyalty_identifier}")
        lines.append(
            "Regla de puntos: se acreditan cuando Farmacia Mayu confirma la compra."
        )
    if getattr(order, "doctor_prescriber_identifier", None):
        lines.append(f"Doctor Prescriptor Mayu: {order.doctor_prescriber_identifier}")
        estimated_commission = round(merchandise_total(order) * 0.30, 2)
        lines.append(
            f"Beneficio Doctor Prescriptor: 30% (${estimated_commission:.2f} USD)."
        )
        lines.append(
            "Se acreditará al saldo del doctor después de que Farmacia Mayu confirme la compra."
        )
        lines.append(
            "Este beneficio no reduce el total pagado por el cliente."
        )

    fee = order_shipping_fee(order)
    pending = order_shipping_quote_pending(order)
    if fee is not None or pending:
        lines.append(f"Envío: {shipping_label(fee, pending)}")
    total_label = "Total de productos" if pending else "Total"
    lines.append(f"{total_label}: ${float(order.total or 0):.2f} USD")
    lines.append("")
    if pending:
        lines.append("Mi dirección está fuera de cobertura. Por favor, cotícenme el envío y confirmen la entrega antes del pago.")
    lines.append("Gracias, quedo atento/a a la confirmación.")

    return "\n".join(lines)


def send_marketplace_order_received_email(order: models.MarketplaceOrder):
    return send_pharmacy_order_received_email(
        client_transaction_id=order.order_code,
        buyer_name=order.customer_name,
        buyer_email=order.customer_email or order.billing_email,
        total=float(order.total or 0), shipping_fee=order_shipping_fee(order),
        shipping_quote_pending=order_shipping_quote_pending(order),
        items=[{"title": item.product_name_snapshot, "quantity": item.quantity,
                "total": item.total_snapshot} for item in order.items],
        city=order.city, address=order.address,
        doctor_identifier=order.doctor_prescriber_identifier,
        pharmacy_loyalty_identifier=order.pharmacy_loyalty_identifier,
        wellness_code=order.discount_code, discount_amount=float(order.discount_amount or 0),
        created_at=order.created_at,
    )


def generate_order_code():
    now = datetime.utcnow()
    return f"MP-MAYU-{now:%Y%m%d%H%M%S}-{secrets.token_hex(4).upper()}"


def _normalize_marketplace_identifier(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None

    cleaned = str(value).strip()
    if not cleaned:
        return None

    if "://" in cleaned:
        for marker in (
            "/doctor-prescribers/qr/",
            "/member-cards/validate/",
            "/pharmacy-loyalty/qr/",
        ):
            if marker in cleaned:
                tail = cleaned.split(marker, 1)[1]
                return tail.split("?", 1)[0].split("/", 1)[0].strip() or None
        cleaned = cleaned.rstrip("/").rsplit("/", 1)[-1]
        cleaned = cleaned.split("?", 1)[0].strip()

    return cleaned or None


def validate_member_discount_code(db: Session, discount_code: Optional[str]):
    code = _normalize_marketplace_identifier(discount_code)
    if not code:
        return None

    member_card = (
        db.query(models.MemberCard)
        .filter(
            (models.MemberCard.member_code == code)
            | (models.MemberCard.qr_token == code)
        )
        .first()
    )

    if not member_card:
        raise HTTPException(status_code=400, detail="Código de socio no válido")

    user = db.query(models.User).filter(models.User.id == member_card.user_id).first()

    if not user:
        raise HTTPException(status_code=400, detail="Socio no encontrado")

    if not getattr(user, "is_active", True):
        raise HTTPException(status_code=403, detail="Usuario inactivo. No aplica descuento.")

    if not getattr(user, "membership_active", False):
        raise HTTPException(status_code=403, detail="La membresía no está activa. No aplica descuento.")

    if member_card.status != "active":
        raise HTTPException(status_code=403, detail="Tarjeta de socio inactiva. No aplica descuento.")

    return {
        "user": user,
        "member_card": member_card,
        "discount_code": code,
        "discount_percent": 10.0,
    }


def validate_doctor_prescriber_identifier(db: Session, identifier: Optional[str]):
    cleaned = _normalize_marketplace_identifier(identifier)
    if not cleaned:
        return None

    doctor = (
        db.query(models.DoctorPrescriber)
        .filter(
            (models.DoctorPrescriber.doctor_code == cleaned)
            | (models.DoctorPrescriber.qr_token == cleaned)
        )
        .first()
    )

    if not doctor:
        raise HTTPException(status_code=400, detail="Código de doctor no válido")

    if not getattr(doctor, "is_active", True):
        raise HTTPException(status_code=403, detail="Doctor inactivo. No aplica registro.")

    return {
        "doctor": doctor,
        "doctor_prescriber_identifier": doctor.doctor_code,
        "commission_rate_percent": doctor.commission_rate_bps / 100,
    }


@router.get("/doctor-prescriber/validate/{identifier}")
def validate_marketplace_doctor_prescriber(identifier: str, db: Session = Depends(get_db)):
    doctor_info = validate_doctor_prescriber_identifier(db, identifier)
    doctor = doctor_info["doctor"]
    return {
        "valid": True,
        "doctor": {
            "name": doctor.name,
            "doctor_code": doctor.doctor_code,
        },
        "benefits": {
            "cash_whatsapp_percent": 30.0,
            "credit_card_payphone_percent": 22.0,
        },
        "note": "Beneficio informativo del Doctor Prescriptor; no reduce el total del cliente.",
    }


def credit_marketplace_doctor_if_paid(db: Session, order, sync_wallet: bool = True):
    payment_status = (getattr(order, "payment_status", "") or "").strip().lower()
    if payment_status != "paid":
        return {"credited": False, "detail": "El pedido aún no está pagado"}

    doctor_identifier = _normalize_marketplace_identifier(
        getattr(order, "doctor_prescriber_identifier", None)
    )
    if not doctor_identifier:
        return {"credited": False, "detail": "El pedido no tiene doctor prescriptor"}

    reference = f"marketplace:{getattr(order, 'order_code', '')}"
    existing = (
        db.query(models.DoctorCommissionTransaction)
        .filter(models.DoctorCommissionTransaction.reference == reference)
        .first()
    )
    if existing:
        return {
            "credited": False,
            "already_credited": True,
            "doctor_id": existing.doctor_prescriber_id,
            "transaction_id": existing.id,
            "commission_earned": round((existing.commission_cents or 0) / 100, 2),
        }

    doctor_info = validate_doctor_prescriber_identifier(db, doctor_identifier)
    doctor = doctor_info["doctor"]
    sale_amount = merchandise_total(order)
    sale_cents = int(round(sale_amount * 100))
    if sale_cents <= 0:
        return {"credited": False, "detail": "El total del pedido no permite acreditar comisión"}

    payment_method = (getattr(order, "payment_method", "") or "").strip().lower()
    is_card_payment = payment_method in {
        "payphone", "paypal", "nuvei", "card", "credit_card", "tarjeta"
    }
    applied_rate_bps = 2200 if is_card_payment else 3000
    gross_commission_cents = int(round(sale_cents * applied_rate_bps / 10000))
    transaction = models.DoctorCommissionTransaction(
        doctor_prescriber_id=doctor.id,
        sale_amount_cents=sale_cents,
        gross_commission_cents=gross_commission_cents,
        deduction_bps=0,
        deduction_cents=0,
        commission_cents=gross_commission_cents,
        commission_rate_bps=applied_rate_bps,
        source=(f"marketplace_{payment_method}" if is_card_payment else "marketplace_cash_whatsapp"),
        reference=reference,
        note=("Compra Marketplace con tu tarjeta preferida: beneficio Doctor Prescriptor 22%"
            if is_card_payment else
            "Compra Marketplace efectivo/WhatsApp: beneficio Doctor Prescriptor 30%"),
    )
    doctor.total_sales_cents += sale_cents
    doctor.commission_balance_cents += gross_commission_cents
    doctor.lifetime_commission_cents += gross_commission_cents
    doctor.updated_at = datetime.utcnow()
    db.add(transaction)
    db.flush()

    result = {
        "credited": True,
        "doctor_id": doctor.id,
        "doctor_code": doctor.doctor_code,
        "commission_rate_percent": applied_rate_bps / 100,
        "payment_method": payment_method,
        "sale_amount": round(sale_cents / 100, 2),
        "commission_earned": round(gross_commission_cents / 100, 2),
        "transaction_id": transaction.id,
        "wallet_sync": {"google": None},
    }
    if sync_wallet:
        result = sync_marketplace_doctor_wallet_after_commit(
            db,
            result,
            getattr(order, "order_code", None),
        )
    return result


def sync_marketplace_doctor_wallet_after_commit(
    db: Session,
    doctor_result: Optional[dict],
    order_code: Optional[str] = None,
):
    if not doctor_result or not doctor_result.get("credited"):
        return doctor_result

    doctor_id = doctor_result.get("doctor_id")
    if not doctor_id:
        return doctor_result

    doctor = (
        db.query(models.DoctorPrescriber)
        .filter(models.DoctorPrescriber.id == doctor_id)
        .first()
    )
    if not doctor:
        return doctor_result

    google_sync = safe_update_doctor_google_wallet_object(doctor)
    apple_sync = None  # No purchase-triggered Apple push from this channel.
    commission = float(doctor_result.get("commission_earned") or 0)
    balance = round((doctor.commission_balance_cents or 0) / 100, 2)
    doctor_result["wallet_sync"] = {
        "google": google_sync,
        "apple": apple_sync,
    }
    doctor_result["wallet_notification"] = {
        "event": "doctor_commission_credited",
        "title": "Nueva comisión Doctor Prescriptor",
        "message": (
            f"Se acreditaron ${commission:.2f} por el pedido {order_code or '-'}. "
            f"Saldo pendiente: ${balance:.2f}."
        ),
        "apple_sent": int((apple_sync or {}).get("sent") or 0)
        if isinstance(apple_sync, dict) else 0,
        "google_updated": bool((google_sync or {}).get("updated"))
        if isinstance(google_sync, dict) else False,
    }
    subject = "Nueva comisión acreditada · Doctor Prescriptor Mayu"
    message = doctor_result["wallet_notification"]["message"]
    email_sent = safe_send_email(
        doctor.email,
        subject,
        marketplace_email(f"""
        <div style="max-width:620px;margin:auto;color:#17201f">
          {mayu_email_header("Doctor Prescriptor Mayu")}
          <div style="padding:24px;border:1px solid #dce7e5;border-top:0;border-radius:0 0 18px 18px">
            <p>Hola <strong>{doctor.name}</strong>,</p>
            <p>Una compra vinculada a tu código fue confirmada.</p>
            <p><strong>Pedido:</strong> {order_code or '-'}</p>
            <p><strong>Comisión acreditada:</strong> ${commission:.2f} USD</p>
            <p><strong>Nuevo saldo pendiente:</strong> ${balance:.2f} USD</p>
            <p>Puedes consultar tu saldo en Doctor Prescriptor.</p>
          </div>
        </div>
        """),
    )
    doctor_result["doctor_notification"] = {
        "email_sent": email_sent,
        "email": doctor.email,
        "subject": subject,
        "message": message,
    }
    doctor_result["doctor_code"] = doctor.doctor_code
    doctor_result["order_code"] = order_code
    return doctor_result


@router.post("/upload-image")
def upload_marketplace_image(
    file: UploadFile = File(...),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)

    if file.content_type not in ["image/jpeg", "image/png", "image/webp"]:
        raise HTTPException(status_code=400, detail="Solo se permiten imágenes JPG, PNG o WEBP")

    try:
        cloudinary.config(
            cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
            api_key=os.getenv("CLOUDINARY_API_KEY"),
            api_secret=os.getenv("CLOUDINARY_API_SECRET"),
        )

        result = cloudinary.uploader.upload(
            file.file,
            folder="mayu_marketplace",
            resource_type="image",
        )

        return {
            "message": "Imagen subida correctamente",
            "image_url": result.get("secure_url"),
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error subiendo imagen: {str(e)}")


@router.get("/categories")
def get_public_categories(db: Session = Depends(get_db)):
    category, product = models.MarketplaceCategory, models.MarketplaceProduct
    categories = (
        db.query(category)
        .filter(category.active.is_(True))
        # Keep the original folder in Farmacia, but avoid an empty shop filter.
        .filter((category.name != "Cápsulas con fitocannabinoides") |
                category.products.any(product.active.is_(True) & product.archived_at.is_(None)))
        .order_by(category.name.asc())
        .all()
    )

    return {"items": [category_to_dict(c) for c in categories]}


@router.get("/admin/categories")
def get_admin_categories(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)

    categories = (
        db.query(models.MarketplaceCategory)
        .order_by(models.MarketplaceCategory.id.desc())
        .all()
    )

    return {"items": [category_to_dict(c) for c in categories]}


@router.post("/categories")
def create_category(
    payload: CategoryCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)

    name = payload.name.strip()

    if not name:
        raise HTTPException(status_code=400, detail="El nombre es obligatorio")

    existing = (
        db.query(models.MarketplaceCategory)
        .filter(models.MarketplaceCategory.name == name)
        .first()
    )

    if existing:
        raise HTTPException(status_code=400, detail="La categoría ya existe")

    category = models.MarketplaceCategory(
        name=name,
        description=payload.description,
        active=payload.active,
    )

    db.add(category)
    db.commit()
    db.refresh(category)

    return {
        "message": "Categoría creada correctamente",
        "category": category_to_dict(category),
    }


@router.put("/categories/{category_id}")
def update_category(
    category_id: int,
    payload: CategoryUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)

    category = (
        db.query(models.MarketplaceCategory)
        .filter(models.MarketplaceCategory.id == category_id)
        .first()
    )

    if not category:
        raise HTTPException(status_code=404, detail="Categoría no encontrada")

    if payload.name is not None:
        name = payload.name.strip()

        if not name:
            raise HTTPException(status_code=400, detail="El nombre es obligatorio")

        duplicate = (
            db.query(models.MarketplaceCategory)
            .filter(
                models.MarketplaceCategory.name == name,
                models.MarketplaceCategory.id != category_id,
            )
            .first()
        )

        if duplicate:
            raise HTTPException(status_code=400, detail="Ya existe otra categoría con ese nombre")

        category.name = name

    if payload.description is not None:
        category.description = payload.description

    if payload.active is not None:
        category.active = payload.active

    db.commit()
    db.refresh(category)

    return {
        "message": "Categoría actualizada correctamente",
        "category": category_to_dict(category),
    }


@router.delete("/categories/{category_id}")
def delete_category(
    category_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)
    catalog_lock(db)

    category = (
        db.query(models.MarketplaceCategory)
        .filter(models.MarketplaceCategory.id == category_id)
        .first()
    )

    if not category:
        raise HTTPException(status_code=404, detail="Categoría no encontrada")

    has_products = (
        db.query(models.MarketplaceProduct)
        .filter(models.MarketplaceProduct.category_id == category_id,
                models.MarketplaceProduct.archived_at.is_(None))
        .first()
    )

    if has_products:
        raise HTTPException(
            status_code=400,
            detail="No puedes borrar una categoría que tiene productos. Primero mueve o elimina esos productos.",
        )

    db.delete(category)
    db.commit()

    return {
        "message": "Categoría eliminada correctamente",
        "category_id": category_id,
    }


@router.get("/products")
def get_public_products(
    category_id: Optional[int] = None,
    search: Optional[str] = None,
    db: Session = Depends(get_db),
):
    query = db.query(models.MarketplaceProduct).options(selectinload(models.MarketplaceProduct.stock_presentation).selectinload(models.MarketplaceStockPresentation.pool), selectinload(models.MarketplaceProduct.category_rel)).filter(models.MarketplaceProduct.active == True)
    query = query.filter(models.MarketplaceProduct.archived_at.is_(None))

    if category_id:
        query = query.filter(models.MarketplaceProduct.category_id == category_id)

    if search and search.strip():
        clean_search = f"%{search.strip()}%"
        query = query.filter(models.MarketplaceProduct.name.ilike(clean_search))

    products = query.order_by(models.MarketplaceProduct.id.desc()).all()

    return {"items": [product_to_dict(p, include_suggested_dose=False) for p in products]}


@router.get("/admin/products", description="Inventario general por producto. Saldo físico en cápsulas, gramos o ml por producto. Las pruebas anteriores al inventario real no reponen existencias.")
def get_admin_products(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)

    products = (
        db.query(models.MarketplaceProduct).options(selectinload(models.MarketplaceProduct.stock_presentation).selectinload(models.MarketplaceStockPresentation.pool), selectinload(models.MarketplaceProduct.category_rel))
        .filter(models.MarketplaceProduct.archived_at.is_(None))
        .order_by(models.MarketplaceProduct.id.desc())
        .all()
    )

    return {"items": [product_to_dict(p, admin=True) for p in products]}


@router.post("/products")
def create_product(
    payload: ProductCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)

    name = payload.name.strip()

    if not name:
        raise HTTPException(status_code=400, detail="El nombre del producto es obligatorio")

    if payload.category_id:
        category = (
            db.query(models.MarketplaceCategory)
            .filter(models.MarketplaceCategory.id == payload.category_id)
            .first()
        )

        if not category:
            raise HTTPException(status_code=404, detail="Categoría no encontrada")

    product = models.MarketplaceProduct(
        name=name,
        category_id=payload.category_id,
        price=payload.price,
        stock=payload.stock,
        image_url=payload.image_url,
        video_url=payload.video_url,
        short_description=payload.short_description,
        description=payload.description,
        benefits=payload.benefits,
        ingredients=payload.ingredients,
        suggested_dose=payload.suggested_dose,
        usage_instructions=payload.usage_instructions,
        warnings=payload.warnings,
        presentation=payload.presentation,
        active=payload.active,
        created_by=current_user.id,
    )

    catalog_lock(db)
    db.add(product)
    db.flush()
    group = family(product)
    if group:
        reconcile(db, group[0], new_id=product.id)
    db.commit()
    db.refresh(product)

    return {
        "message": "Producto creado correctamente",
        "product": product_to_dict(product),
    }


@router.put("/products/{product_id}")
def update_product(
    product_id: int,
    payload: ProductUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)

    catalog_lock(db)
    product = (
        db.query(models.MarketplaceProduct)
        .filter(models.MarketplaceProduct.id == product_id, models.MarketplaceProduct.archived_at.is_(None))
        .first()
    )

    if not product:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    old_group = family(product)
    binding = product.stock_presentation
    if payload.category_id is not None:
        if payload.category_id != 0:
            category = (
                db.query(models.MarketplaceCategory)
                .filter(models.MarketplaceCategory.id == payload.category_id)
                .first()
            )

            if not category:
                raise HTTPException(status_code=404, detail="Categoría no encontrada")

            product.category_rel = category
            product.category_id = payload.category_id
        else:
            product.category_rel = None
            product.category_id = None

    for field, value in payload.dict(exclude_unset=True).items():
        if field == "category_id":
            continue

        if field == "name" and value is not None:
            value = value.strip()

            if not value:
                raise HTTPException(status_code=400, detail="El nombre del producto es obligatorio")

        setattr(product, field, value)

    group = family(product)
    if binding and old_group != group and binding.pool.catalog_key:
        db.rollback()
        raise HTTPException(409, "Para cambiar la fórmula o el tamaño vinculado a un saldo, crea otra presentación.")
    if not binding and group:
        reconcile(db, group[0])
    db.commit()
    db.refresh(product)

    return {
        "message": "Producto actualizado correctamente",
        "product": product_to_dict(product),
    }


@router.delete("/products/{product_id}", description="Retira la presentación del catálogo y conserva los pedidos y las reservas anteriores.")
def delete_product(
    product_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    require_pharmacy_admin(current_user)
    catalog_lock(db)

    product = (
        db.query(models.MarketplaceProduct)
        .filter(models.MarketplaceProduct.id == product_id)
        .with_for_update()
        .first()
    )

    if not product:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    # Orders and reservations can still need this SKU and its inventory binding.
    if product.archived_at is None:
        product.archived_at = datetime.utcnow()
        product.active = False
    db.commit()

    return {
        "message": "Producto eliminado correctamente",
        "product_id": product_id,
    }


def reserve_marketplace_order(payload, db, buyer, *, channel):
    """Shared checkout. The caller owns commit, notifications and provider state."""
    validate_shipping_channel(payload.city, payload.payment_method.strip().lower())
    consent = checkout_consent(payload.checkout_privacy_version)
    if not payload.items:
        raise HTTPException(status_code=400, detail="El carrito está vacío")

    customer_name = payload.customer_name.strip()
    customer_phone = payload.customer_phone.strip()

    if not customer_name:
        raise HTTPException(status_code=400, detail="El nombre es obligatorio")

    if not customer_phone:
        raise HTTPException(status_code=400, detail="El teléfono es obligatorio")

    subtotal = 0.0
    order_items_data = []

    offers = active_offers()
    locked_by_product = {}
    for product_id, quantity in quantities(payload.items):
        product = (
            db.query(models.MarketplaceProduct)
            .filter(models.MarketplaceProduct.id == product_id)
            .filter(models.MarketplaceProduct.active == True)
            .first()
        )

        if not product:
            raise HTTPException(status_code=404, detail=f"Producto {product_id} no encontrado")

        unit_price, line_total, locked = price_line(product, quantity, offers)
        if locked:
            locked_by_product[str(product_id)] = locked
        subtotal += line_total

        order_items_data.append(
            {
                "product": product,
                "unit_price": unit_price,
                "quantity": quantity,
                "line_total": line_total,
            }
        )

    discount_info = validate_member_discount_code(db, payload.discount_code)
    doctor_info = validate_doctor_prescriber_identifier(
        db,
        payload.doctor_prescriber_identifier,
    )

    discount_code = None
    discount_percent = 0.0
    discount_amount = 0.0
    user_id = None

    if discount_info:
        discount_code = discount_info["discount_code"]
        discount_percent = discount_info["discount_percent"]
        user_id = discount_info["user"].id

    discount_amount, total = pharmacy_amounts(subtotal, discount_percent, locked_cents=sum(locked_by_product.values()))
    validate_pharmacy_billing(total, payload)
    shipping_fee, total = pharmacy_shipping(total, payload.checkout_total_cents, payload.city)
    if payload.payment_method != channel:
        raise HTTPException(422, "Elige el canal de pago correspondiente.")
    debits = check_inventory(db, [(line["product"], line["quantity"]) for line in order_items_data], consume=True)

    order = models.MarketplaceOrder(
        order_code=generate_order_code(),
        buyer_account_id=buyer.id if buyer else None,
        raw_payment_payload=json.dumps({"marketplace":{"inventory_reserved":True,"inventory_debits":debits,"checkout_privacy":consent,"shipping_fee":shipping_fee,"shipping_quote_pending":shipping_fee is None,"offer_cents":locked_by_product}}),
        user_id=user_id,
        customer_name=customer_name,
        customer_phone=customer_phone,
        customer_email=payload.customer_email,
        city=payload.city,
        address=payload.address,
        delivery_notes=payload.delivery_notes,
        billing_name=payload.billing_name,
        billing_identification=payload.billing_identification,
        billing_email=payload.billing_email,
        billing_phone=payload.billing_phone,
        billing_address=payload.billing_address,
        subtotal=round(subtotal, 2),
        discount_code=discount_code,
        pharmacy_loyalty_identifier=(
            payload.pharmacy_loyalty_identifier.strip()
            if payload.pharmacy_loyalty_identifier and payload.pharmacy_loyalty_identifier.strip()
            else None
        ),
        doctor_prescriber_identifier=(
            doctor_info["doctor_prescriber_identifier"] if doctor_info else None
        ),
        discount_percent=discount_percent,
        discount_amount=discount_amount,
        total=total,
        currency="USD",
        payment_method=payload.payment_method,
        payment_status="pending",
        status="created",
    )

    db.add(order)
    db.flush()
    upsert_marketing_contact(
        db, name=order.customer_name, email=order.customer_email or order.billing_email,
        phone=order.customer_phone or order.billing_phone, source="marketplace",
        user_id=order.user_id, city=order.city, purchase_kind="marketplace",
        purchase_at=order.created_at, increment_purchase=True,
    )

    for item_data in order_items_data:
        product = item_data["product"]
        quantity = item_data["quantity"]
        line_total = item_data["line_total"]

        order_item = models.MarketplaceOrderItem(
            order_id=order.id,
            product_id=product.id,
            product_name_snapshot=product.name,
            unit_price_snapshot=item_data["unit_price"],
            quantity=quantity,
            total_snapshot=round(line_total, 2),
        )

        db.add(order_item)

    db.flush()
    return order


@router.post("/orders", description=BILLING_RULE + " Al crear el pedido se envía un único aviso interno Nuevo pedido.")
def create_marketplace_order(
    payload: MarketplaceOrderCreate,
    db: Session = Depends(get_db),
    buyer: Annotated[Optional[models.User], Depends(get_checkout_user)] = None,
):
    order = reserve_marketplace_order(payload, db, buyer, channel="whatsapp")
    order.whatsapp_message = build_marketplace_whatsapp_message(order)

    db.commit()
    db.refresh(order)

    notify_pharmacy_new_order(reference=order.order_code, channel="WhatsApp", total=order.total, created_at=order.created_at)
    buyer_email = send_marketplace_order_received_email(order)

    return {
        "message": "Orden creada correctamente",
        "order": order_to_dict(order),
        "buyer_email": buyer_email,
    }


@router.get("/orders/{order_id}")
def get_marketplace_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    order = (
        db.query(models.MarketplaceOrder)
        .filter(models.MarketplaceOrder.id == order_id)
        .first()
    )

    staff = current_user.role in {"superadmin","admin","pharmacy_admin"}
    assigned = order and current_user.role in {"pharmacy_logistics","logistics"} and order.admin_verified and order.payment_status == "paid"
    if not order or not (staff or assigned or order.buyer_account_id == current_user.id):
        raise HTTPException(404, "Orden no encontrada")
    return order_to_dict(order)


@router.get("/my-orders")
def get_my_marketplace_orders(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    orders = (
        db.query(models.MarketplaceOrder)
        .filter(models.MarketplaceOrder.buyer_account_id == current_user.id)
        .order_by(models.MarketplaceOrder.id.desc())
        .all()
    )

    return {"items": [order_to_dict(order) for order in orders]}


@router.get("/my-orders/{order_id}")
def get_my_marketplace_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    order = (
        db.query(models.MarketplaceOrder)
        .filter(
            models.MarketplaceOrder.id == order_id,
            models.MarketplaceOrder.buyer_account_id == current_user.id,
        )
        .first()
    )

    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")

    return order_to_dict(order)


@router.get("/admin/orders")
def get_admin_orders(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Lista los pedidos y la nota de envío de Servientrega que se muestra al registrar la guía."""
    require_pharmacy_admin_or_logistics(current_user)

    query = db.query(models.MarketplaceOrder)
    if current_user.role in {"pharmacy_logistics", "logistics"}:
        query = query.filter_by(admin_verified=True, payment_status="paid")
    orders = query.order_by(models.MarketplaceOrder.id.desc()).all()

    return {"items": [order_to_dict(o) for o in orders], "shipping_call_notice": SHIPPING_CALL_NOTICE}


def reverse_pharmacy_order(db, order, payload, actor):
    target = payload.status
    name = (payload.shipping_notes or "").strip()
    if not name or len(name) > 500:
        raise HTTPException(422,"Registra el motivo (hasta 500 caracteres).")
    terminal = order.status in {"cancelled", "returned", "refunded"}
    if target == order.status or (target == "refunded" and order.payment_status == "refunded"):
        return {"message":"Operación ya registrada.", "order":order_to_dict(order)}
    if target == "refunded":
        ref = (payload.refund_reference or "").strip()
        if not terminal or order.payment_status != "refund_pending" or not 1 <= len(ref) <= 150:
            raise HTTPException(409,"Primero registra la cancelación o devolución y el comprobante de reintegro.")
        order.payment_status = "refunded"
        add_tracking_history(db,order,"refunded",f"Reembolso realizado fuera del sistema. Referencia: {ref}. {name}",actor)
    else:
        if terminal:
            raise HTTPException(409,"El pedido ya está cerrado.")
        dispatched = order.status in {"shipped","delivered"} or order.shipped_at or order.delivered_at
        if target == "cancelled" and dispatched:
            raise HTTPException(409,"El pedido fue despachado. Registra la devolución cuando recibas la mercancía.")
        if target == "returned" and (not dispatched or payload.restock_return is None):
            raise HTTPException(409,"La devolución requiere despacho previo y decisión sobre la mercancía recibida.")
        restock = target == "cancelled" or payload.restock_return is True
        raw = json.loads(order.raw_payment_payload or "{}") if restock else {}
        if restock and was_test(db, order_id=order.id, payment_id=raw.get("membership_payment_id")):
            restock = False
            name += " · Pedido de prueba anterior al inventario real."
        if restock:
            ledger = raw.get("marketplace", {})
            if not ledger.get("inventory_debits"):
                # For old orders, never guess a changed shared presentation.
                ledger = {"inventory_reserved": True, "items": [
                    {"product_id":line.product_id,"quantity":line.quantity} for line in order.items]}
            if not restore_pharmacy_reservation(db,ledger):
                raise HTTPException(409,"No se pudo reconciliar el movimiento original. No se modificó el pedido.")
        was_paid = order.payment_status in {"paid", "provider_review"}
        order.status = target
        order.payment_status = "refund_pending" if was_paid else "not_confirmed"
        order.admin_verified = False
        add_tracking_history(db,order,target,name + (" · Stock repuesto." if restock else " · Sin reposición de mercancía."),actor)
    db.commit()
    db.refresh(order)
    if target == "cancelled":
        notify_customer_order(db,order,"Pedido cancelado",f"Tu pedido {order.order_code} fue cancelado. Contáctanos si necesitas ayuda.")
    return {"message":"Gestión registrada por Administración.", "order":order_to_dict(order)}


@router.put("/admin/orders/{order_id}/admin")
def update_order_by_pharmacy_admin(
    order_id: int,
    payload: MarketplaceOrderAdminUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Confirmar el pago envía el correo de compra confirmada con la fecha original del pedido."""
    require_pharmacy_admin(current_user)

    # Same lock order as the provider reconciliation worker: payment, then order.
    prior = db.query(models.MarketplaceOrder.raw_payment_payload).filter_by(id=order_id).scalar()
    transfer = json.loads(prior) if prior and '"payphone_handoff"' in prior else {}
    if transfer.get("payphone_handoff"):
        from routers.payphone import lock_payment
        linked = lock_payment(db, transfer["membership_payment_id"])
    order = (
        db.query(models.MarketplaceOrder)
        .filter(models.MarketplaceOrder.id == order_id)
        .with_for_update().populate_existing()
        .first()
    )

    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")

    if order.payment_method == "paypal":
        if order.payment_status in {"capturing", "provider_pending"}:
            raise HTTPException(409, "PayPal aún está procesando este pago. Espera el resultado antes de modificar el pedido.")
        if payload.status in {"approved", "admin_approved"} and not order.admin_verified:
            if order.payment_status != "provider_review":
                raise HTTPException(409, "PayPal aún no ha confirmado el cobro.")
    if transfer.get("payphone_handoff") and order.status == "created" and (
        payload.status == "cancelled" or (payload.status in {"approved","admin_approved"} and payload.payment_status == "paid")
    ):
        from pharmacy_handoff import prepare_admin_action
        prepare_admin_action(db, linked, order, cancel=payload.status=="cancelled", actor=current_user.id)
    # A reversal is an operator decision, never a callback or a bank refund.
    if payload.status in {"cancelled","returned","refunded"}:
        return reverse_pharmacy_order(db, order, payload, current_user.id)
    if payload.status not in {"approved","admin_approved"} or payload.payment_status != "paid":
        raise HTTPException(422, "Confirma el pago o utiliza la acción de cancelación o devolución.")
    if order.status in {"cancelled","returned","refunded"}:
        raise HTTPException(409, "El pedido está cerrado.")
    if order.admin_verified and order.payment_status == "paid":
        return {"message":"Pago ya confirmado", "order":order_to_dict(order)}
    if order.status not in {"created","pending","paid","approved","admin_approved","approved_for_logistics"}:
        raise HTTPException(409, "El pedido ya avanzó de etapa.")
    order.paid_at = order.paid_at or datetime.utcnow()
    was_paid = order.payment_status == "paid"
    if payload.payment_status is not None:
        order.payment_status = payload.payment_status

    status_changed = False
    if payload.status is not None:
        previous_status = order.status
        status_changed = payload.status != previous_status
        order.status = payload.status

        if payload.status in {"approved", "admin_approved"}:
            order.admin_verified = True
            order.admin_verified_at = datetime.utcnow()
            order.admin_verified_by = current_user.id
            order.approved_at = datetime.utcnow()

        if payload.status == "cancelled":
            order.admin_verified = False

        if status_changed:
            add_tracking_history(
                db,
                order,
                payload.status,
                payload.shipping_notes,
                current_user.id,
            )

    if payload.shipping_notes is not None:
        order.shipping_notes = payload.shipping_notes

    loyalty_result = None
    doctor_result = None
    if (
        payload.payment_status is not None
        and payload.payment_status.strip().lower() == "paid"
    ):
        loyalty_result = credit_marketplace_order_if_paid(
            db,
            order,
            sync_wallet=False,
        )
        doctor_result = credit_marketplace_doctor_if_paid(
            db,
            order,
            sync_wallet=False,
        )

    newly_paid = not was_paid and order.payment_status == "paid"
    db.commit()
    db.refresh(order)
    if loyalty_result:
        loyalty_result = sync_marketplace_loyalty_wallet_after_commit(
            db,
            loyalty_result,
            order.order_code,
        )
    if doctor_result:
        doctor_result = sync_marketplace_doctor_wallet_after_commit(
            db,
            doctor_result,
            order.order_code,
        )

    if newly_paid:
        notify_pharmacy_purchase_confirmed(db, order)

    if status_changed and payload.status == "cancelled":
        notify_customer_order(
            db,
            order,
            "Pedido cancelado",
            f"Tu pedido {order.order_code} fue cancelado. Contáctanos si necesitas ayuda.",
        )

    return {
        "message": "Orden actualizada por farmacia",
        "order": order_to_dict(order),
        "loyalty": loyalty_result,
        "doctor_commission": doctor_result,
    }


@router.put("/admin/orders/{order_id}/logistics")
def update_order_by_pharmacy_logistics(
    order_id: int,
    payload: MarketplaceOrderLogisticsUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Al marcar el pedido como entregado, el cliente recibe el detalle de su compra, una frase con su primer nombre si está disponible y un enlace al catálogo de Marketplace Mayu."""
    require_pharmacy_logistics(current_user)

    order = (
        db.query(models.MarketplaceOrder)
        .filter(models.MarketplaceOrder.id == order_id)
        .with_for_update()
        .first()
    )

    if not order:
        raise HTTPException(status_code=404, detail="Orden no encontrada")

    if order.payment_status != "paid" or order.status in {"cancelled","returned","refunded"} or not getattr(order, "admin_verified", False):
        raise HTTPException(
            status_code=403,
            detail="La orden todavía no ha sido aprobada por Farmacia",
        )

    transitions = {"prepared":{"approved","admin_approved","approved_for_logistics","paid","preparing","prepared"},
                   "shipped":{"prepared","shipped"}, "delivered":{"shipped","delivered"}}
    if payload.status is not None and order.status not in transitions.get(payload.status,set()):
        raise HTTPException(409,"La etapa del pedido ha cambiado. Actualiza Logística.")
    if payload.status == "shipped":
        carrier = (payload.carrier if payload.carrier is not None else order.carrier or "").strip()
        number = (payload.tracking_number if payload.tracking_number is not None else order.tracking_number or "").strip()
        url = (payload.tracking_url if payload.tracking_url is not None else order.tracking_url or "").strip()
        try:
            parsed_url = urlsplit(url)
            valid_url = parsed_url.scheme in {"http", "https"} and bool(parsed_url.hostname)
        except ValueError:
            valid_url = False
        if not carrier or not number or not valid_url:
            raise HTTPException(
                status_code=422,
                detail="Ingrese la transportadora, el número de guía y un enlace de seguimiento válido.",
            )
        payload.carrier = carrier
        payload.tracking_number = number
        payload.tracking_url = url
        notes = payload.shipping_notes if payload.shipping_notes is not None else order.shipping_notes
        payload.shipping_notes = shipment_notes(notes)

    status_changed = False
    if payload.status is not None:
        previous_status = order.status
        status_changed = payload.status != previous_status
        order.status = payload.status

        if payload.status == "prepared":
            order.prepared_at = datetime.utcnow()

        if payload.status == "shipped" and status_changed:
            order.shipped_at = datetime.utcnow()

        if payload.status == "delivered":
            order.delivered_at = datetime.utcnow()

    if payload.carrier is not None:
        order.carrier = payload.carrier

    if payload.tracking_number is not None:
        order.tracking_number = payload.tracking_number

    if payload.tracking_url is not None:
        order.tracking_url = payload.tracking_url

    # The delivery marker belongs in history; do not overwrite the saved shipment note.
    if payload.shipping_notes is not None and not (
        payload.status == "delivered" and payload.shipping_notes == "Pedido entregado"
    ):
        order.shipping_notes = payload.shipping_notes

    if status_changed:
        add_tracking_history(
            db,
            order,
            payload.status,
            payload.shipping_notes,
            current_user.id,
        )

    db.commit()
    db.refresh(order)

    if status_changed and payload.status == "delivered":
        notify_customer_order(
            db, order, "Mayu, pedido entregado",
            f"Tu pedido {order.order_code} fue entregado.",
            include_delivery=True,
        )

    if payload.status == "shipped":
        order = (
            db.query(models.MarketplaceOrder)
            .filter(models.MarketplaceOrder.id == order_id)
            .with_for_update()
            .populate_existing()
            .one()
        )
        if order.status == "shipped" and not tracking_email_sent(order):
            sent = notify_customer_order(
                db,
                order,
                "Mayu, pedido enviado",
                f"Tu pedido {order.order_code} fue enviado. Revisa la información de seguimiento.",
                include_shipping=True,
            )
            if sent:
                add_tracking_history(db, order, TRACKING_EMAIL_SENT, created_by=current_user.id)
        db.commit()
        db.refresh(order)

    return {
        "message": "Orden actualizada por logística",
        "order": order_to_dict(order),
    }


@router.get("/admin/reportes-ventas", summary="Descargar el reporte de ventas e inventario en PDF y Excel")
def admin_sales_reports(desde: Optional[date] = None,
                       hasta: Optional[date] = None,
                       db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """Dos archivos del mismo corte. Solo Administración de Farmacia."""
    from base64 import b64encode
    from fastapi.responses import JSONResponse
    from pharmacy_sales_report import build
    from pharmacy_report_files import export_pdf, export_xlsx
    require_pharmacy_admin(current_user)
    data=build(db,desde,hasta)
    db.rollback()  # end the read-only snapshot before formatting either download
    return JSONResponse(dict(desde=str(data['start']),hasta=str(data['end']),apertura=str(data['launched']),
        corte=data['at'].isoformat(timespec='seconds'),pedidos=data['count'],
        pdf=b64encode(export_pdf(data)).decode('ascii'),xlsx=b64encode(export_xlsx(data)).decode('ascii')),
        headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
