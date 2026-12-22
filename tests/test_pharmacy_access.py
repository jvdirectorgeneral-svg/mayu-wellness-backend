"""Exercise the real HTTP handlers with isolated, pre-authenticated staff fixtures."""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import doctor_prescribers
import marketplace
import models
import pharmacy_access as access
import pharmacy_loyalty
from routers import payphone
import superadmin
import team_access


class PharmacyAccessTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread":False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        models.Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, autoflush=False)
        self.current = 1
        self.app = FastAPI()
        def session():
            with self.sessions() as db:
                yield db
        def current():
            with self.sessions() as db:
                yield db.get(models.User, self.current)

        for mod in (access, marketplace, superadmin, doctor_prescribers, pharmacy_loyalty, payphone):
            self.app.include_router(mod.router)
            self.app.dependency_overrides[mod.get_db] = session
        self.app.dependency_overrides[access.get_current_user] = current
        self.api = self.enterContext(TestClient(self.app))
        self.enterContext(patch.object(team_access, "MASTER_EMAIL", "1@example.org"))
        self.defaults = self.enterContext(patch.object(access, "INITIAL", {}))
        roles = ["superadmin", "pharmacy_admin", "pharmacy_admin", "pharmacy_admin",
                 "pharmacy_admin", "pharmacy_admin", "pharmacy_admin", "admin", "superadmin",
                 "member", "education_buyer", "pharmacy_admin", "logistics"]
        with self.sessions() as db:
            for i,role in enumerate(roles,1):
                user = models.User(id=i, name="Fixture "+str(i), email=f"{i}@example.org", role=role,
                                   phone="0", cedula=str(i), reference="", address="", city="",delivery_notes="",
                                   password="!", is_active=i!=12)
                if i in (2,3,4,10,11,12):
                    self.defaults[access.account_key(user)]=access.ALL
                elif i in (5,6,13):
                    self.defaults[access.account_key(user)]=frozenset({access.LOGISTICS})
                elif i==7:
                    self.defaults[access.account_key(user)]=frozenset({access.POINTS,access.DOCTORS})
                db.add(user)
            for i,(verified,paid) in enumerate([(True,True),(False,True),(True,False)],1):
                db.add(models.MarketplaceOrder(id=i,customer_name="Test",customer_phone="000",
                       order_code=f"TEST-{i}",admin_verified=verified,payment_status="paid" if paid else "pending"))
            db.commit()

    def test_six_accounts_plus_master_and_no_implicit_role_grants(self):
        for i in (1,2,3,4,5,6,7,8,9,13):
            self.current=i
            expected = access.ALL if i<=4 else (self.defaults.get(access.account_key(
                models.User(email=f"{i}@example.org")), access.NONE))
            result=self.api.get("/pharmacy-access/me")
            self.assertEqual(set(result.json()["modules"]),expected)
            self.assertEqual(result.headers["cache-control"],"no-store")
            for module in access.MODULES:
                response=self.api.post("/superadmin/pharmacy-access/verify",json={"module":module})
                self.assertEqual(response.status_code,200 if module in expected else 403,(i,module))
        for i in (10,11,12):
            self.current=i
            self.assertEqual(self.api.get("/marketplace/admin/categories").status_code,403)
        self.app.dependency_overrides.pop(access.get_current_user)
        self.assertIn(self.api.get("/pharmacy-access/me").status_code,(401,403))

    def test_module_boundaries_for_reads_and_writes(self):
        for i in (2,5,7,8,9):
            self.current=i
            for path,allowed in [
                ("/marketplace/admin/products", (2,)), ("/marketplace/admin/categories",(2,)),
                ("/doctor-prescribers/admin/doctors",(2,7)), ("/pharmacy-loyalty/admin/customers",(2,7)),
                ("/payphone/marketplace/admin/pending-pharmacy",(2,)),
                ("/marketplace/admin/orders",(2,5))
            ]:
                self.assertEqual(self.api.get(path).status_code,200 if i in allowed else 403,(i,path))
            if i!=2:
                self.assertEqual(self.api.put("/marketplace/admin/orders/1/admin",json={}).status_code,403)
                self.assertEqual(self.api.delete("/marketplace/products/1").status_code,403)
                self.assertEqual(self.api.put("/marketplace/inventory/pools/1/balance",json={"balance":1}).status_code,403)
                self.assertEqual(self.api.post("/payphone/marketplace/admin/payments/1/confirm").status_code,403)
                self.assertEqual(self.api.get("/marketplace/admin/reportes-ventas").status_code,403)
            if i not in (2,5):
                self.assertEqual(self.api.put("/marketplace/admin/orders/1/logistics",json={}).status_code,403)
            if i not in (2,7):
                self.assertEqual(self.api.get("/pharmacy-loyalty/resolve/test").status_code,403)
                self.assertEqual(self.api.get("/doctor-prescribers/resolve/test").status_code,403)
            self.assertEqual(self.api.get("/marketplace/categories").status_code,200)

    def test_logistics_filters_even_if_team_role_is_pharmacy_admin(self):
        for i in (5,6,13):
            self.current=i
            orders=self.api.get("/marketplace/admin/orders").json()["items"]
            self.assertEqual([o["id"] for o in orders],[1])
            self.assertEqual(self.api.get("/marketplace/orders/1").status_code,200)
            for order in (2,3):
                self.assertEqual(self.api.get(f"/marketplace/orders/{order}").status_code,404)
                self.assertEqual(self.api.put(f"/marketplace/admin/orders/{order}/logistics",json={}).status_code,403)
        self.current=7
        self.assertEqual(self.api.get("/marketplace/orders/1").status_code,404)

    def staff(self, i):
        return next(u for u in self.api.get("/pharmacy-access/staff").json()["items"] if u["id"]==i)

    def save(self, profile, modules):
        data={k:profile[k] for k in ("email","role","revision")}
        return self.api.put("/pharmacy-access/staff/"+str(profile["id"]),json=dict(data,modules=modules))

    def test_master_only_and_no_changes_to_roles_or_other_users(self):
        profile=self.staff(2)
        self.assertEqual(set(profile),{"id","name","email","role","modules","revision"})
        self.assertEqual(self.save(profile,["unknown"]).status_code,422)
        self.assertEqual(self.save(profile,[access.ADMIN,access.ADMIN]).status_code,422)
        for i in (1,9,10,11,12):
            self.assertEqual(self.save({**profile,"id":i},[access.ADMIN]).status_code,403)
        for i in (2,5,7,8,9):
            self.current=i
            self.assertEqual(self.api.get("/pharmacy-access/staff").status_code,403)
            self.assertEqual(self.save(profile,[access.ADMIN]).status_code,403)
        self.current=1
        self.assertEqual(self.staff(2),profile)

    def test_grant_revoke_immediate_and_stale_update(self):
        initial=self.staff(2)
        change=self.save(initial,[access.POINTS])
        self.assertEqual(change.status_code,200)
        self.assertEqual(self.save(initial,[access.LOGISTICS]).status_code,409)
        self.current=2
        self.assertEqual(self.api.get("/pharmacy-loyalty/admin/customers").status_code,200)
        self.assertEqual(self.api.get("/doctor-prescribers/admin/doctors").status_code,403)
        self.assertEqual(self.api.get("/marketplace/admin/products").status_code,403)
        self.current=1
        self.assertEqual(self.save(self.staff(2),[]).json()["modules"],[])
        self.assertEqual(set(self.staff(3)["modules"]),access.ALL)
        self.assertEqual(self.staff(2)["role"],"pharmacy_admin")
        self.current=2
        self.assertEqual(self.api.get("/pharmacy-access/me").json()["modules"],[])
        self.assertEqual(self.api.get("/pharmacy-loyalty/admin/customers").status_code,403)

    def test_assignment_does_not_follow_account_email_replacement(self):
        profile=self.save(self.staff(7),[access.CATALOG]).json()
        with self.sessions() as db:
            db.get(models.User,7).email="changed@example.org"
            db.commit()
        self.assertEqual(self.save(profile,[access.ADMIN]).status_code,409)
        self.assertEqual(self.staff(7)["modules"],[])
