"""One-time transition from the pharmacy's test inventory to real counts."""
import json
from sqlalchemy import inspect, text
import models
from pharmacy_stock_catalog import catalog_lock

KEY = "pharmacy_marketplace_ec_real_inventory_20261210"


def stock_operation_lock(db):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock_shared(472892032)"))


def was_test(db, *, order_id=None, payment_id=None):
    stock_operation_lock(db)
    if db.get_bind().dialect.name == "sqlite" and not inspect(db.connection()).has_table("app_cleanup_log"):
        return False
    data = db.execute(text("SELECT details FROM app_cleanup_log WHERE cleanup_key=:k"), {"k":KEY+"_tests"}).scalar()
    if data is None:
        return False
    ids = json.loads(data)
    return order_id in ids["orders"] or payment_id in ids["payments"]


def initialize_real_inventory(db):
    """Call inside one transaction. A retry must never erase subsequent counts."""
    catalog_lock(db)
    if db.execute(text("SELECT 1 FROM app_cleanup_log WHERE cleanup_key=:k"),{"k":KEY}).scalar():
        return False
    P, S, V = models.MarketplaceProduct, models.MarketplaceStockPool, models.MarketplaceStockPresentation
    products=db.query(P).order_by(P.id).with_for_update().all()
    pools=db.query(S).order_by(S.id).with_for_update().all()
    variants=db.query(V).order_by(V.product_id).all()
    if not products or not pools:
        raise RuntimeError("Se requiere el catálogo de farmacia organizado antes del primer conteo.")
    snapshot={"products":[[p.id,p.stock] for p in products],
              "pools":[[s.id,s.unit,s.balance,s.count_revision,s.opening_reference] for s in pools],
              "presentations":[[v.product_id,v.pool_id,v.amount,v.first_count_revision] for v in variants]}
    tests={"orders":[i for i, in db.query(models.MarketplaceOrder.id)],
           "payments":[i for i, in db.query(models.MembershipPayment.id).filter_by(payment_type="marketplace_pharmacy")]}
    db.execute(text("INSERT INTO app_cleanup_log (cleanup_key,details) VALUES (:k,:d)"),
        [{"k":KEY,"d":json.dumps(snapshot)},{"k":KEY+"_tests","d":json.dumps(tests)}])
    for p in products:
        p.stock=0
    for s in pools:
        s.balance=0
        s.count_revision+=1
    db.flush()
    return True
