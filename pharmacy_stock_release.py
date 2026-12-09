"""Exact-once release is coordinated by the locked payment or order state."""
from fastapi import HTTPException
import models

def restore_pharmacy_reservation(db, marketplace):
    if marketplace.get("inventory_reserved") is not True:
        return False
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
            if variant is None:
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
    credits = []
    for (kind, row_id, unit), amount in sorted(totals.items()):
        model = models.MarketplaceStockPool if kind == "pool" else models.MarketplaceProduct
        row = db.query(model).filter_by(id=row_id).with_for_update().populate_existing().first()
        if row is None or (kind == "pool" and (row.balance is None or row.unit != unit)) or (
            kind == "product" and (row.stock_presentation is not None or unit != "unit")
        ):
            raise HTTPException(409, error)
        credits.append((row, "balance" if kind == "pool" else "stock", amount))
    for row, field, amount in credits:
        setattr(row, field, getattr(row, field) + amount)
    return True



def _is_essential_oil(product):
    from marketplace import is_essential_oil
    return is_essential_oil(product)
