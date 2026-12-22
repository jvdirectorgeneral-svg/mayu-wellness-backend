from fastapi import FastAPI, Depends, Request
from fastapi.responses import Response
import json
import asyncio
import logging
from time import monotonic
from fastapi.middleware.cors import CORSMiddleware

from database import engine, Base, SessionLocal
from sqlalchemy import text
from renewal_processing import reconcile_all_paid_subscription_renewals

from users import router as users_router
from products import router as products_router
from plans import router as plans_router
from plan_products import router as plan_products_router
from plan_selection import router as plan_selection_router
from monthly_selection import router as monthly_selection_router
from plan_change import router as plan_change_router
from member_cards import router as member_cards_router
from ambassadors import router as ambassadors_router
from commissions import router as commissions_router
from admin_dashboard import router as admin_dashboard_router
from supervisor_dashboard import router as supervisor_dashboard_router
from orders import router as orders_router
from payments_paypal import router as payments_paypal_router
from paypal_subscriptions import router as paypal_subscriptions_router
from superadmin import router as superadmin_router
from marketing import router as marketing_router
from marketing_uploads import router as marketing_uploads_router
from pharmacy_access import router as pharmacy_access_router
from marketplace import router as marketplace_router
from education import router as education_router
from education_orders import router as education_orders_router
from routers.payphone import router as payphone_router, restore_pharmacy_reservation, reconcile_due_pharmacy_payment
from pharmacy_payment_window import sweep as sweep_pharmacy_reservations
from pharmacy_shipping import FREE_FROM_CENTS
from marketplace_paypal import router as marketplace_paypal_router
import pharmacy_paypal
from pharmacy_loyalty import router as pharmacy_loyalty_router
from doctor_prescribers import router as doctor_prescribers_router
from nuvei_membership import router as nuvei_membership_router

from dependencies import get_current_user
import models


Base.metadata.create_all(bind=engine)

# Small, idempotent compatibility migration for installations that created the
# marketing tables before CRM fields were added.
with engine.begin() as connection:
    for statement in (
        "ALTER TABLE marketplace_products ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP",
        "ALTER TABLE marketplace_stock_pools ADD COLUMN IF NOT EXISTS catalog_key VARCHAR",
        "ALTER TABLE marketplace_stock_pools ADD COLUMN IF NOT EXISTS opening_reference INTEGER",
        "ALTER TABLE marketplace_stock_pools ADD COLUMN IF NOT EXISTS packaged_product_id INTEGER",
        "ALTER TABLE marketplace_stock_pools ADD COLUMN IF NOT EXISTS legacy_amount_per_package INTEGER",
        "ALTER TABLE marketplace_stock_pools ADD COLUMN IF NOT EXISTS count_revision INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE marketplace_stock_presentations ADD COLUMN IF NOT EXISTS first_count_revision INTEGER",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_marketplace_stock_pools_catalog_key ON marketplace_stock_pools(catalog_key)",
        "ALTER TABLE marketplace_orders ADD COLUMN IF NOT EXISTS buyer_account_id INTEGER",
        "ALTER TABLE membership_payments ADD COLUMN IF NOT EXISTS pharmacy_payphone_check_at TIMESTAMP",
        "CREATE INDEX IF NOT EXISTS ix_pharmacy_payphone_check ON membership_payments(pharmacy_payphone_check_at) "
        "WHERE provider='payphone' AND payment_type='marketplace_pharmacy' AND status IN ('pending','provider_failed')",
        "CREATE INDEX IF NOT EXISTS ix_marketplace_orders_buyer_account_id ON marketplace_orders(buyer_account_id)",
        "CREATE INDEX IF NOT EXISTS ix_pharmacy_checkout_window ON membership_payments(created_at,id) "
        "WHERE status IN ('awaiting_payphone_attempt','rejected_no_attempt')",
        "ALTER TABLE marketing_contacts ADD COLUMN IF NOT EXISTS city VARCHAR",
        "ALTER TABLE marketing_contacts ADD COLUMN IF NOT EXISTS birth_date TIMESTAMP",
        "ALTER TABLE marketing_contacts ADD COLUMN IF NOT EXISTS email_status VARCHAR NOT NULL DEFAULT 'unknown'",
        "ALTER TABLE marketing_contacts ADD COLUMN IF NOT EXISTS bounce_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE marketing_contacts ADD COLUMN IF NOT EXISTS complaint_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE marketing_contacts ADD COLUMN IF NOT EXISTS last_email_event_at TIMESTAMP",
        "ALTER TABLE marketing_contacts ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP",
        "ALTER TABLE marketing_campaigns ADD COLUMN IF NOT EXISTS audience_tag VARCHAR",
        "ALTER TABLE doctor_prescribers ADD COLUMN IF NOT EXISTS wallet_notification_title VARCHAR",
        "ALTER TABLE doctor_prescribers ADD COLUMN IF NOT EXISTS wallet_notification_message TEXT",
        "ALTER TABLE doctor_prescribers ADD COLUMN IF NOT EXISTS wallet_notification_nonce INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE member_cards ADD COLUMN IF NOT EXISTS wallet_notification_title VARCHAR",
        "ALTER TABLE member_cards ADD COLUMN IF NOT EXISTS wallet_notification_message TEXT",
        "ALTER TABLE member_cards ADD COLUMN IF NOT EXISTS wallet_notification_nonce INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE member_cards ADD COLUMN IF NOT EXISTS wallet_notification_updated_at TIMESTAMP",
        "ALTER TABLE nuvei_recurring_attempts ADD COLUMN IF NOT EXISTS month INTEGER",
        "ALTER TABLE nuvei_recurring_attempts ADD COLUMN IF NOT EXISTS year INTEGER",
        "ALTER TABLE nuvei_recurring_attempts ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMP",
        "ALTER TABLE nuvei_membership_cards ADD COLUMN IF NOT EXISTS next_debit_at TIMESTAMP",
        "ALTER TABLE nuvei_membership_cards ADD COLUMN IF NOT EXISTS last_debit_at TIMESTAMP",
        "ALTER TABLE nuvei_membership_cards ADD COLUMN IF NOT EXISTS failed_attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE nuvei_membership_cards ADD COLUMN IF NOT EXISTS token_fingerprint VARCHAR",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_nuvei_membership_cards_token_fingerprint "
        "ON nuvei_membership_cards (token_fingerprint) WHERE token_fingerprint IS NOT NULL",
        "CREATE TABLE IF NOT EXISTS security_events ("
        "id SERIAL PRIMARY KEY, event_type VARCHAR NOT NULL, severity VARCHAR NOT NULL DEFAULT 'warning', "
        "source VARCHAR NOT NULL DEFAULT 'application', reference VARCHAR, summary TEXT NOT NULL, "
        "metadata_json TEXT, notified BOOLEAN NOT NULL DEFAULT FALSE, notification_error TEXT, "
        "created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)",
        "CREATE INDEX IF NOT EXISTS ix_security_events_event_type ON security_events (event_type)",
        "CREATE INDEX IF NOT EXISTS ix_security_events_created_at ON security_events (created_at)",
    ):
        connection.execute(text(statement))
    connection.execute(text(
        "CREATE TABLE IF NOT EXISTS app_cleanup_log ("
        "cleanup_key VARCHAR PRIMARY KEY, executed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "details TEXT)"
    ))


from pharmacy_catalog_copy import update_beta_glucan_copy, update_fitocannabinoides_copy
from pharmacy_catalog_photos import update_catalog_photos
from pharmacy_stock_catalog import migrate_packaged_products, reconcile as reconcile_stock_catalog
from reclassify_pharmacy_catalog import migrate_fitocannabinoides
from rename_shilajit import migrate_shilajit_name
with SessionLocal.begin() as db:
    migrate_packaged_products(db)
    migrate_fitocannabinoides(db)
    migrate_shilajit_name(db)
    reconcile_stock_catalog(db)
    update_catalog_photos(db)
    update_beta_glucan_copy(db)
    update_fitocannabinoides_copy(db)

# The bounded demo cutover cannot prevent the public storefront starting.
import marketing
from marketing_panel import retire_demo
try:
    with SessionLocal.begin() as db:
        marketing.history_migrated = retire_demo(db)
except Exception:
    marketing.history_migrated = False
    logging.getLogger(__name__).error("Marketing history migration deferred")

app = FastAPI(
    title="Mayu Wellness API",
    version="1.0.0",
)


@app.on_event("startup")
async def start_pharmacy_expiry():
    stop = asyncio.Event()
    app.state.pharmacy_sweep_ok = None
    app.state.pharmacy_provider_check_ok = None

    async def run():
        while not stop.is_set():
            try:
                await asyncio.to_thread(sweep_pharmacy_reservations, restore_pharmacy_reservation)
                app.state.pharmacy_sweep_ok = monotonic()
            except Exception:
                logging.getLogger(__name__).exception("Pharmacy reservation expiry will retry")
            try:
                await asyncio.wait_for(stop.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
    app.state.pharmacy_expiry_stop = stop
    app.state.pharmacy_expiry_task = asyncio.create_task(run())

    async def check_started_payments():
        while not stop.is_set():
            try:
                found = await asyncio.to_thread(reconcile_due_pharmacy_payment)
                app.state.pharmacy_provider_check_ok = monotonic()
            except Exception:
                logging.getLogger(__name__).exception("Pharmacy payment reconciliation will retry")
                found = False
            try:
                await asyncio.wait_for(stop.wait(), timeout=2 if found else 8)
            except asyncio.TimeoutError:
                pass
    app.state.pharmacy_payphone_task = asyncio.create_task(check_started_payments())

    async def check_paypal_orders():
        while not stop.is_set():
            try:
                found = await asyncio.to_thread(pharmacy_paypal.reconcile_due)
            except Exception:
                logging.getLogger(__name__).warning("Pharmacy PayPal reconciliation will retry")
                found = False
            try:
                await asyncio.wait_for(stop.wait(), timeout=1 if found else 6)
            except asyncio.TimeoutError:
                pass
    app.state.pharmacy_paypal_task = asyncio.create_task(check_paypal_orders())


@app.get("/health/pharmacy-reservations")
def pharmacy_reservations_health():
    last = app.state.pharmacy_sweep_ok
    active = last is not None and monotonic() - last < 60 and not app.state.pharmacy_expiry_task.done()
    checked = app.state.pharmacy_provider_check_ok
    return {"worker_active": active, "timeout_minutes": 15,
            "payphone_reconciliation_active": checked is not None and monotonic() - checked < 60
                                             and not app.state.pharmacy_payphone_task.done(),
            "free_shipping_from_cents": FREE_FROM_CENTS}


@app.on_event("shutdown")
async def stop_pharmacy_expiry():
    app.state.pharmacy_expiry_stop.set()
    await app.state.pharmacy_expiry_task
    await app.state.pharmacy_payphone_task
    await app.state.pharmacy_paypal_task


@app.on_event("startup")
def reset_test_doctor_module_once():
    """One-time, scoped cleanup requested for the two original doctor test cards."""
    cleanup_key = "reset_test_doctors_julio_renato_20260811_v1"
    target_emails = {
        "juliovicencio@icloud.com",
        "juliovicenciosalud@gmail.com",
    }
    db = SessionLocal()
    try:
        already_done = db.execute(text(
            "SELECT 1 FROM app_cleanup_log WHERE cleanup_key = :cleanup_key"
        ), {"cleanup_key": cleanup_key}).first()
        if already_done:
            return

        doctors = db.query(models.DoctorPrescriber).filter(
            models.DoctorPrescriber.email.in_(target_emails)
        ).all()
        doctor_ids = [doctor.id for doctor in doctors]
        doctor_codes = [doctor.doctor_code for doctor in doctors]

        deleted_wallets = 0
        deleted_transactions = 0
        cleaned_marketing = 0
        cleared_orders = 0
        if doctor_ids:
            deleted_wallets = db.query(models.DoctorAppleWalletRegistration).filter(
                models.DoctorAppleWalletRegistration.doctor_prescriber_id.in_(doctor_ids)
            ).delete(synchronize_session=False)
            deleted_transactions = db.query(models.DoctorCommissionTransaction).filter(
                models.DoctorCommissionTransaction.doctor_prescriber_id.in_(doctor_ids)
            ).delete(synchronize_session=False)

            marketing_contacts = db.query(models.MarketingContact).filter(
                models.MarketingContact.doctor_prescriber_id.in_(doctor_ids)
            ).all()
            for contact in marketing_contacts:
                remaining_sources = [source for source in (contact.sources or "").split(",")
                    if source and source != "doctor_prescriber"]
                if remaining_sources:
                    contact.sources = ",".join(remaining_sources)
                    contact.doctor_prescriber_id = None
                else:
                    db.delete(contact)
                cleaned_marketing += 1

            if doctor_codes:
                cleared_orders = db.query(models.MarketplaceOrder).filter(
                    models.MarketplaceOrder.doctor_prescriber_identifier.in_(doctor_codes)
                ).update({models.MarketplaceOrder.doctor_prescriber_identifier: None},
                    synchronize_session=False)

            for doctor in doctors:
                db.delete(doctor)

        details = json.dumps({
            "doctor_emails": sorted(target_emails),
            "doctors_deleted": len(doctors),
            "wallet_registrations_deleted": deleted_wallets,
            "commission_transactions_deleted": deleted_transactions,
            "marketing_contacts_cleaned": cleaned_marketing,
            "marketplace_order_references_cleared": cleared_orders,
        })
        db.execute(text(
            "INSERT INTO app_cleanup_log (cleanup_key, details) VALUES (:cleanup_key, :details)"
        ), {"cleanup_key": cleanup_key, "details": details})
        db.commit()
        print("one-time doctor module reset:", details, flush=True)
    except Exception as exc:
        db.rollback()
        print("one-time doctor module reset failed:", str(exc), flush=True)
    finally:
        db.close()


@app.on_event("startup")
def reconcile_existing_subscription_renewals_on_startup():
    """Repair paid renewals received before automatic downstream processing existed."""
    db = SessionLocal()
    try:
        result = reconcile_all_paid_subscription_renewals(db)
        print(
            "subscription renewal reconciliation:",
            {
                "checked": result["checked"],
                "processed": result["processed"],
                # Contains only provider status/counts (never wallet tokens).
                # This makes missing device registrations and APNs failures
                # visible in Render without exposing private identifiers.
                "wallet_sync": result.get("wallet_sync", {}),
            },
            flush=True,
        )
    except Exception as exc:
        db.rollback()
        print("subscription renewal reconciliation failed:", str(exc))
    finally:
        db.close()


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://mayuclub.com",
        "https://www.mayuclub.com",
        "https://mayuwellnesclub.com",
        "https://www.mayuwellnesclub.com",
        "https://mayuecuador.com",
    ],
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Origin", "X-Requested-With"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    is_three_ds_frame = request.url.path.startswith("/payments/nuvei/membership/3ds/")
    is_education_viewer = (
        request.url.path.startswith("/education/resources/")
        and request.url.path.endswith("/view")
    )
    # 3DS is embedded cross-origin by mayuwellnesclub.com. CSP below restricts
    # the allowed parent; X-Frame-Options cannot express that allowlist.
    if not is_three_ds_frame:
        response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if is_three_ds_frame:
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "form-action https:; frame-src https:; frame-ancestors "
            "https://mayuwellnesclub.com https://www.mayuwellnesclub.com"
        )
    elif request.url.path.startswith(("/payphone/marketplace/reserva", "/payments/paypal/pharmacy/")):
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        # Only the PayPal button page supplies its own per-response nonce policy.
        if (request.url.path != pharmacy_paypal.PREFIX + "/pagar"
                or "Content-Security-Policy" not in response.headers):
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
                "form-action 'self' https:; frame-ancestors 'none'; base-uri 'none'"
            )
    elif is_education_viewer:
        # The protected viewer is server-rendered and intentionally uses inline
        # styles plus HTTPS Cloudinary media. Keep every other capability denied.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "img-src https: data:; media-src https:; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'"
        )
    else:
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        )
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/payments/") else response.headers.get("Cache-Control", "no-cache")
    return response


app.include_router(users_router)
app.include_router(products_router)
app.include_router(plans_router)
app.include_router(plan_products_router)
app.include_router(plan_selection_router)
app.include_router(monthly_selection_router)
app.include_router(plan_change_router)
app.include_router(member_cards_router)
app.include_router(ambassadors_router)
app.include_router(commissions_router)
app.include_router(admin_dashboard_router)
app.include_router(supervisor_dashboard_router)
app.include_router(orders_router)
app.include_router(payments_paypal_router)
app.include_router(paypal_subscriptions_router)
app.include_router(superadmin_router)
app.include_router(marketing_router)
app.include_router(marketing_uploads_router)
app.include_router(pharmacy_access_router)
app.include_router(marketplace_router)
app.include_router(education_router)
app.include_router(education_orders_router)
app.include_router(payphone_router)
app.include_router(marketplace_paypal_router)
app.include_router(pharmacy_paypal.router)
app.include_router(pharmacy_loyalty_router)
app.include_router(doctor_prescribers_router)
app.include_router(nuvei_membership_router)


@app.get("/")
def read_root():
    return {"message": "Mayu Wellness Backend funcionando 🚀"}


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/me")
def get_me(current_user: models.User = Depends(get_current_user)):
    return {
        "id": current_user.id,
        "name": current_user.name,
        "email": current_user.email,
        "phone": current_user.phone,
        "cedula": current_user.cedula,
        "city": current_user.city,
        "address": current_user.address,
        "reference": current_user.reference,
        "delivery_notes": current_user.delivery_notes,
        "phone_secondary": current_user.phone_secondary,
        "membership_level": current_user.membership_level,
        "membership_active": current_user.membership_active,
        "role": current_user.role,
        "is_active": current_user.is_active,
        "status": current_user.status,
    }
