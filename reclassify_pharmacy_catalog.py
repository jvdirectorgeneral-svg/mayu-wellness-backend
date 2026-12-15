"""Reclassify existing pharmacy SKUs without editing their commercial data."""

import argparse
import re
import unicodedata

from sqlalchemy import text
from sqlalchemy.orm import selectinload

from database import SessionLocal
from models import MarketplaceCategory, MarketplaceProduct
from pharmacy_stock_catalog import Pool, Variant, catalog_lock, family


def normalized(value):
    return "".join(
        char for char in unicodedata.normalize("NFD", value.casefold().strip())
        if not unicodedata.combining(char)
    )


def move_fitocannabinoides(db, *, apply=False):
    """Move the + Fitos formulas together, retaining each existing stock pool."""
    catalog_lock(db)
    target = db.query(MarketplaceCategory).filter_by(name="Fitocannabinoides", active=True).one_or_none()
    if target is None:
        return []

    products = (db.query(MarketplaceProduct)
                .options(selectinload(MarketplaceProduct.stock_presentation).selectinload(Variant.pool))
                .filter(MarketplaceProduct.archived_at.is_(None),
                        MarketplaceProduct.category_id.is_distinct_from(target.id),
                        MarketplaceProduct.name.ilike("%+%fito%"))
                .order_by(MarketplaceProduct.id).with_for_update().all())
    moves = []
    new_keys = {}
    for product in products:
        if not re.search(r"\+\s*(?:fitos?|fitocannabinoides?)\b", normalized(product.name)):
            continue
        moves.append((product.id, product.name, target.id))
        if not apply:
            continue
        product.category_rel = target
        product.category_id = target.id
        link = product.stock_presentation
        if link and link.pool.catalog_key:
            # The category is part of the key for matching future sizes. Existing
            # reservations and balances remain attached to the original pool ID.
            group = family(product)
            if not group or (link.pool.unit, link.amount) != group[2:]:
                raise ValueError(f"Revisar el vínculo de inventario del producto {product.id}")
            key = group[0]
            if link.pool in new_keys and new_keys[link.pool] != key:
                raise ValueError(f"El saldo {link.pool.id} corresponde a varias fórmulas")
            new_keys[link.pool] = key

    if new_keys:
        pool_ids = [pool.id for pool in new_keys]
        other = db.query(Variant).join(MarketplaceProduct).filter(
            Variant.pool_id.in_(pool_ids),
            ~Variant.product_id.in_([pid for pid, _, _ in moves]),
            MarketplaceProduct.archived_at.is_(None),
        ).first()
        keys = set(new_keys.values())
        conflict = db.query(Pool).filter(Pool.catalog_key.in_(keys), ~Pool.id.in_(pool_ids)).first()
        if other or conflict or len(keys) != len(new_keys):
            raise ValueError("Revisar saldos compartidos antes de reclasificar Fitocannabinoides")
        for pool, key in new_keys.items():
            pool.catalog_key = key
    return moves


def migrate_fitocannabinoides(db):
    """Run only once so later edits by Farmacia are respected."""
    catalog_lock(db)
    claimed = db.execute(text(
        "INSERT INTO app_cleanup_log (cleanup_key) VALUES ('pharmacy_fitocannabinoides_20261215') "
        "ON CONFLICT (cleanup_key) DO NOTHING RETURNING cleanup_key"
    )).scalar()
    if claimed:
        move_fitocannabinoides(db, apply=True)


def reclassify(db, *, apply=False):
    moves = move_fitocannabinoides(db, apply=apply)
    categories = db.query(MarketplaceCategory).all()

    def category_id(name):
        return next(c.id for c in categories if normalized(c.name) == name)

    oils_from = category_id("aceites esenciales")
    oils_to = category_id("aceites esenciales de grado terapeutico")
    moved = {pid for pid, _, _ in moves}
    products = db.query(MarketplaceProduct).filter(
        MarketplaceProduct.category_id == oils_from, ~MarketplaceProduct.id.in_(moved)
    ).with_for_update().all()
    for product in products:
        moves.append((product.id, product.name, oils_to))
        if apply:
            product.category_id = oils_to

    for product_id, name, target in sorted(moves):
        print(f"{product_id}\t{name}\t{target}")
    if apply:
        db.commit()
    else:
        db.rollback()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    with SessionLocal() as session:
        reclassify(session, apply=parser.parse_args().apply)
