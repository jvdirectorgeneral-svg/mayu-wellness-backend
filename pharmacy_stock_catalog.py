"""Group measured presentations; legacy sale quantities never initialize a physical count."""
from collections import defaultdict
from hashlib import sha256
import json
import logging
import re
import unicodedata

from sqlalchemy import or_, text
from sqlalchemy.orm import selectinload
import models

Pool, Product, Variant = models.MarketplaceStockPool, models.MarketplaceProduct, models.MarketplaceStockPresentation

# Fixed catalogue IDs keep the inventory rule attached when a listing is renamed.
PACKAGED_SKUS = frozenset({
    87,   # Urea 10% + Coloidal Antifugyx
    284,  # Chocomedical
    285,  # Chocomedical + Melena de León
    287,  # Cannacutis Care · Belleza radiante
    288,  # Cannawell · Ungüento tópico
})
OIL_BLEND_CATEGORY = "mezclas de aceites esenciales"


def normalize(s):
    return " ".join(unicodedata.normalize("NFC", s or "").casefold().split())


def is_packaged_product(product):
    return product.id in PACKAGED_SKUS or bool(
        product.category_rel and normalize(product.category_rel.name) == OIL_BLEND_CATEGORY
    )


def family(product):
    if is_packaged_product(product):
        return None
    label = normalize(product.presentation)
    match = re.fullmatch(r"([1-9]\d{0,8})\s*(c[áa]p(?:s(?:ulas?)?)?|gr(?:amos?)?|g|ml|mililitros?)\.?", label)
    if not match:
        return None
    amount, unit = match.groups()
    unit = "capsule" if unit.startswith("c") else "g" if unit.startswith("g") else "ml"
    name = (product.name or "").strip()
    parts = re.split(r"\s+[—–-]\s+", name)
    if len(parts) > 1 and normalize(parts[-1]) == label:
        name = name[:name.rfind(parts[-1])].rstrip()[:-1].rstrip()
    if not name or product.category_id is None:
        return None
    key = sha256(json.dumps([product.category_id, normalize(name), unit], ensure_ascii=False).encode()).hexdigest()
    return key, name, unit, int(amount)


def catalog_lock(db):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(472892032)"))


def reconcile(db, only_key=None, new_id=None):
    """May add metadata, never update any product.stock or pool.balance."""
    catalog_lock(db)
    db.flush()
    groups = defaultdict(list)
    products = db.query(Product).options(selectinload(Product.stock_presentation).selectinload(Variant.pool)).order_by(Product.id)
    pool_families = defaultdict(set)
    for product in products:
        meta = family(product)
        if product.stock_presentation:
            pool_families[product.stock_presentation.pool_id].add(meta[0] if meta else None)
        if product.archived_at is None and meta and (only_key is None or only_key == meta[0]):
            groups[meta[0]].append((product, meta))
    for key, rows in groups.items():
        missing = [(p, m) for p, m in rows if p.stock_presentation is None]
        if not missing:
            continue
        _, name, unit, _ = missing[0][1]
        pool = db.query(Pool).filter_by(catalog_key=key).one_or_none()
        if pool is None:
            linked = [p.stock_presentation for p, _ in rows if p.stock_presentation]
            if linked and len({v.pool_id for v in linked}) == 1 and pool_families[linked[0].pool_id] == {key}:
                if linked[0].pool.unit == unit and all(p.stock_presentation.amount == m[3]
                        for p, m in rows if p.stock_presentation):
                    pool = db.query(Pool).filter_by(id=linked[0].pool_id).with_for_update().populate_existing().one()
        if pool is None:
            if db.query(Pool).filter_by(name=name).first():
                name = f"{name} ({rows[0][0].category_rel.name} · {unit} · {rows[0][0].id})"
            counts = {p.stock for p, _ in missing}
            pool = Pool(name=name, unit=unit, balance=None, catalog_key=key,
                        opening_reference=counts.pop() if len(counts) == 1 else None)
            db.add(pool)
            db.flush()
        if pool.catalog_key and pool.balance is None and any(p.stock != pool.opening_reference for p, _ in missing):
            pool.opening_reference = None
        for product, (_, _, _, amount) in missing:
            # Joining an already configured pool must not change existing listings
            # on deployment. Unlock this size at the next explicit physical count.
            revision = (pool.count_revision + 1 if pool.catalog_key is None and product.id != new_id else None)
            product.stock_presentation = Variant(pool_id=pool.id, amount=amount, first_count_revision=revision)
        db.flush()


def migrate_packaged_products(db):
    """Retire single-product measured pools. Their original balances remain auditable."""
    catalog_lock(db)
    rows = (db.query(Product).outerjoin(Product.category_rel)
            .options(selectinload(Product.stock_presentation).selectinload(Variant.pool))
            .filter(or_(Product.id.in_(PACKAGED_SKUS), models.MarketplaceCategory.name.ilike(OIL_BLEND_CATEGORY)))
            .order_by(Product.id).with_for_update(of=Product).all())
    for product in rows:
        link = product.stock_presentation
        if link is None:
            continue
        pool = db.query(Pool).filter_by(id=link.pool_id).with_for_update().populate_existing().one()
        if pool.unit not in {"g", "ml", "unit"} or link.amount < 1 or db.query(Variant).filter_by(pool_id=pool.id).count() != 1:
            logging.getLogger(__name__).warning("El saldo %s requiere separar las existencias por producto", pool.id)
            continue
        if not uses_legacy(link, pool):
            # Farmacia entered finished packages in the measured balance field.
            product.stock = pool.balance if pool.balance is not None else 0
        pool.packaged_product_id = product.id
        pool.legacy_amount_per_package = link.amount
        pool.catalog_key = None
        db.delete(link)
        db.flush()
        db.expire(product, ["stock_presentation"])


def uses_legacy(variant, pool):
    return ((pool.catalog_key is not None and pool.balance is None)
            or (variant.first_count_revision is not None and pool.count_revision < variant.first_count_revision))


def admin_inventory(variant):
    pool = variant.pool
    pending = uses_legacy(variant, pool)
    display = pool.name
    if pending:
        display += " · Conteo por confirmar"
        if pool.opening_reference is not None:
            display += f" (referencia anterior: {pool.opening_reference})"
    return dict(id=pool.id, name=display, unit=pool.unit, balance=pool.balance,
                amount=variant.amount, pending_count=pending,
                reference_balance=pool.opening_reference if pending else None)
