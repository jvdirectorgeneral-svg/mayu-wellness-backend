"""Exact-once release is coordinated by the locked payment or order state."""
from fastapi import HTTPException
import models
from pharmacy_stock_catalog import uses_legacy
from pharmacy_stock_launch import stock_operation_lock

def restore_pharmacy_reservation(db, marketplace):
    if marketplace.get("inventory_reserved") is not True:
        return False
    stock_operation_lock(db)
    error = "No se pudo identificar el saldo original de la reserva. Revisa el inventario antes de continuar."
    debits = marketplace.get("inventory_debits")
    if debits is None:
        # Old links recorded cart lines only. Presentation bindings cannot be
        # reassigned through the catalog. Essential oils could never be bought
        # before they had a pool. Other products might since have been linked.
        debits = []
        for item in marketplace.get("items") or []:
            if not isinstance(item, dict) or type(item.get("product_id")) is not int:
                raise HTTPException(409, error)
            product = db.get(models.MarketplaceProduct, item["product_id"])
            qty = item.get("quantity")
            if not product or type(qty) is not int or qty <= 0:
                raise HTTPException(409, error)
            variant = product.stock_presentation
            if variant is None or variant.pool.catalog_key or variant.first_count_revision is not None:
                debits.append({"kind": "product", "id": product.id, "amount": qty, "unit": "unit"})
            elif _is_essential_oil(product) and variant.pool.unit == "ml":
                debits.append({"kind": "pool", "id": variant.pool_id, "amount": qty * variant.amount, "unit": "ml"})
            else:
                raise HTTPException(409, error)
    if not isinstance(debits, list) or not debits:
        raise HTTPException(409, error)
    totals = {}
    for line in debits:
        if not isinstance(line, dict) or line.get("kind") not in {"pool", "product"} or type(line.get("id")) is not int or type(line.get("amount")) is not int or line["amount"] <= 0 or not isinstance(line.get("unit"), str):
            raise HTTPException(409, error)
        key = (line["kind"], line["id"], line["unit"])
        totals[key] = totals.get(key, 0) + line["amount"]
    # Translate reservations made before a packaged product switched to per-item stock.
    pool_ids = [i for kind, i, _ in totals if kind == "pool"]
    archived = db.query(models.MarketplaceStockPool).filter(
        models.MarketplaceStockPool.id.in_(pool_ids),
        models.MarketplaceStockPool.packaged_product_id.isnot(None),
    ).all() if pool_ids else []
    for pool in archived:
        key = ("pool", pool.id, pool.unit)
        amount = totals.pop(key, None)
        if amount is None or not pool.legacy_amount_per_package or amount % pool.legacy_amount_per_package:
            raise HTTPException(409, error)
        dest = ("product", pool.packaged_product_id, "unit")
        totals[dest] = totals.get(dest, 0) + amount // pool.legacy_amount_per_package
    product_ids = {i for kind, i, _ in totals if kind == "product"}
    products = {p.id: p for p in db.query(models.MarketplaceProduct).filter(
        models.MarketplaceProduct.id.in_(product_ids)).order_by(models.MarketplaceProduct.id)
        .with_for_update().populate_existing().all()}
    pool_ids = {i for kind, i, _ in totals if kind == "pool"}
    pool_ids.update(p.stock_presentation.pool_id for p in products.values() if p.stock_presentation)
    pools = {p.id: p for p in db.query(models.MarketplaceStockPool).filter(
        models.MarketplaceStockPool.id.in_(pool_ids)).order_by(models.MarketplaceStockPool.id)
        .with_for_update().populate_existing().all()}
    credits = []
    for (kind, row_id, unit), amount in totals.items():
        if kind == "pool":
            pool = pools.get(row_id)
            if pool is None or pool.balance is None or pool.unit != unit:
                raise HTTPException(409, error)
            credits.append((pool, "balance", amount))
        else:
            row = products.get(row_id)
            if row is None or unit != "unit":
                raise HTTPException(409, error)
            variant = row.stock_presentation
            if variant:
                pool = pools[variant.pool_id]
                if not pool.catalog_key and variant.first_count_revision is None:
                    raise HTTPException(409, error)
                if not uses_legacy(variant, pool) and pool.balance is not None:
                    credits.append((pool, "balance", amount * variant.amount))
                    continue
            credits.append((row, "stock", amount))
    for row, field, amount in credits:
        setattr(row, field, getattr(row, field) + amount)
    return True



def _is_essential_oil(product):
    from marketplace import is_essential_oil
    return is_essential_oil(product)
