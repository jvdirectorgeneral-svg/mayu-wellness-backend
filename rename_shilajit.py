"""Rename Shilajit presentations without changing shared stock or reservations."""
import logging

from sqlalchemy import text
from sqlalchemy.orm import selectinload

from pharmacy_stock_catalog import Pool, Product, Variant, catalog_lock, family

OLD_NAME = "Shilajit - cápsulas"
NEW_NAME = "Shilajit purificado - cápsulas"


def migrate_shilajit_name(db):
    catalog_lock(db)
    claimed = db.execute(text(
        "INSERT INTO app_cleanup_log (cleanup_key) VALUES ('pharmacy_shilajit_purificado') "
        "ON CONFLICT (cleanup_key) DO NOTHING RETURNING cleanup_key"
    )).scalar()
    if claimed is None:
        return

    products = (db.query(Product)
                .options(selectinload(Product.stock_presentation).selectinload(Variant.pool))
                .filter(Product.archived_at.is_(None), Product.name.like(f"{OLD_NAME} — %"))
                .order_by(Product.id).with_for_update().all())
    if not products:
        return

    pool_keys = {}
    for product in products:
        previous_family = family(product)
        product.name = NEW_NAME + product.name[len(OLD_NAME):]
        group = family(product)
        link = product.stock_presentation
        if link and link.pool.catalog_key:
            if not group or not previous_family or (link.pool.unit, link.amount) != group[2:]:
                raise ValueError(f"Inconsistent stock metadata for Shilajit presentation {product.id}")
            if link.pool.catalog_key != previous_family[0]:
                raise ValueError(f"Unexpected Shilajit stock key for presentation {product.id}")
            if pool_keys.setdefault(link.pool, group[0]) != group[0]:
                raise ValueError("Shilajit stock pool contains distinct product families")

    if pool_keys:
        pool_ids = [pool.id for pool in pool_keys]
        other = db.query(Variant).join(Product).filter(
            Variant.pool_id.in_(pool_ids),
            ~Variant.product_id.in_([product.id for product in products]),
            Product.archived_at.is_(None),
        ).first()
        new_keys = set(pool_keys.values())
        conflict = db.query(Pool).filter(Pool.catalog_key.in_(new_keys), ~Pool.id.in_(pool_ids)).first()
        if other or conflict or len(new_keys) != len(pool_keys):
            raise ValueError("Shilajit name update would merge or split existing stock pools")
        for pool, key in pool_keys.items():
            pool.catalog_key = key
            if pool.name.startswith(OLD_NAME):
                new_name = NEW_NAME + pool.name[len(OLD_NAME):]
                if db.query(Pool).filter(Pool.name == new_name, Pool.id != pool.id).first() is None:
                    pool.name = new_name

    logging.getLogger(__name__).info("Renamed %s Shilajit presentations", len(products))
