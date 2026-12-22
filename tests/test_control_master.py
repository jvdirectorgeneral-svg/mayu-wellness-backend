import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")
from fastapi import HTTPException

import admin_dashboard
import education
import marketing
import marketing_uploads
import marketplace
import marketplace_paypal
import models
import orders
import supervisor_dashboard
import team_access
import test_team_email
import users


PATH = "/superadmin/internal-users/pharmacy-buyer"


class ControlTests(unittest.TestCase):
    setUp = test_team_email.TeamTests.setUp
    post = test_team_email.TeamTests.post
    start = test_team_email.TeamTests.start
    signed_in = test_team_email.TeamTests.signed_in

    def sign_in(self, role="superadmin"):
        with self.sessions() as db:
            db.get(models.User, 1).role = role
            db.commit()
        result = self.post("verify-login", **self.start())
        self.assertEqual(result.status_code, 200)
        token = result.json()["access_token"]
        self.headers = {"Authorization": "Bearer " + token}

    def test_only_verified_master_and_six_destinations(self):
        self.assertIn(self.api.get("/superadmin/me").status_code, (401, 403))
        self.sign_in()
        response = self.api.get("/superadmin/me", headers=self.headers)
        self.assertFalse(response.json()["can_choose_module"])
        with patch.object(team_access, "MASTER_EMAIL", self.email):
            response = self.api.get("/superadmin/me", headers=self.headers)
            self.assertTrue(response.json()["can_choose_module"])
            with self.sessions() as db:
                account = db.get(models.User, 1)
                for guard in (admin_dashboard.require_admin_or_superadmin,
                              supervisor_dashboard.require_supervisor_admin_or_superadmin,
                              orders.require_logistics_or_admin, marketing.require_marketing_user,
                              marketing_uploads.require_marketing_user, marketplace.require_pharmacy_admin,
                              education.require_education_admin):
                    guard(account)
                    self.assertEqual(account.role, "superadmin")
                account.email = "other@example.org"
                db.commit()
            self.assertEqual(self.api.get("/superadmin/me", headers=self.headers).status_code, 401)

    def test_no_marketing_expansion_by_role_or_email_alone(self):
        for role, email, active in (("superadmin", "other@example.org", True),
                                    ("admin", team_access.MASTER_EMAIL, True),
                                    ("superadmin", team_access.MASTER_EMAIL, False),
                                    ("member", team_access.MASTER_EMAIL, True)):
            account = SimpleNamespace(role=role, email=email, is_active=active)
            self.assertFalse(team_access.is_control_master(account))
            for check in (marketing.require_marketing_user, marketing_uploads.require_marketing_user):
                with self.assertRaises(HTTPException):
                    check(account)
        marketing.require_marketing_user(SimpleNamespace(role="marketing", is_active=True))
        self.assertTrue(team_access.is_control_master(SimpleNamespace(
            role="superadmin", is_active=True, email="  "+team_access.MASTER_EMAIL.upper()+" ")))

    def guest(self):
        models.MarketplaceOrder.__table__.create(self.engine)
        with self.sessions() as db:
            guest = marketplace_paypal.resolve_marketplace_buyer_user(
                db, None, "Compra Prueba", "0000000000", "guest@example.org")
            data = dict(email=guest.email, name=guest.name, user_id=guest.id, cedula="0100000000")
            db.add(models.MarketplaceOrder(order_code="TEST", user_id=guest.id, customer_name=guest.name,
                                           customer_phone=guest.phone, total=12))
            db.add(models.PasswordResetCode(user_id=guest.id, email=guest.email, code="123456",
                                             expires_at=datetime.utcnow()+timedelta(minutes=2)))
            self.before = users.login_response(guest)["access_token"]
            db.commit()
            return data

    def test_same_profile_preserves_order_requires_registered_email(self):
        self.sign_in()
        data = self.guest()
        lookup = {"email": data["email"].upper()}
        preview = self.api.post(PATH + "/preview", headers=self.headers, json=lookup)
        self.assertEqual(preview.json(), {k:v for k,v in data.items() if k != "cedula"})
        self.assertEqual(preview.headers["cache-control"], "no-store")
        self.assertEqual(self.signed_in(self.before), 200)
        duplicate = self.api.post("/superadmin/internal-users", headers=self.headers, json=dict(
            **lookup, name=data["name"], phone="test", role="pharmacy_admin",
            cedula=data["cedula"], password="test-only-duplicate"))
        self.assertEqual(duplicate.status_code, 409)
        count = self.mail.call_count
        response = self.api.post(PATH, headers=self.headers, json=data)
        self.assertEqual(response.json(), {"role":"pharmacy_admin", "user_id":data["user_id"]})
        self.assertEqual(self.mail.call_count, count)
        self.assertEqual(self.api.post(PATH, headers=self.headers, json=data).status_code, 409)
        self.assertEqual(self.signed_in(self.before), 401)
        with self.sessions() as db:
            account = db.query(models.User).filter_by(email=data["email"]).one()
            self.assertEqual(account.cedula, data["cedula"])
            self.assertEqual((account.role, account.status), ("pharmacy_admin", "staff"))
            self.assertFalse(account.accepted_terms)
            self.assertTrue(db.query(models.PasswordResetCode).one().used)
            order = db.query(models.MarketplaceOrder).one()
            self.assertEqual((order.user_id, order.total), (account.id, 12))
        listed = self.api.get("/superadmin/internal-users", headers=self.headers).json()["items"]
        self.assertEqual([u["role"] for u in listed if u["email"]==data["email"]], ["pharmacy_admin"])
        recovery = dict(email=data["email"], team_access_code="test-gate")
        self.assertEqual(self.post("recover", **recovery).status_code, 202)
        self.assertEqual(self.mail.call_args.args[:2], (data["email"], "reset"))
        self.assertEqual(self.post("reset-password", **recovery, new_password="synthetic-login",
                                   code=self.mail.call_args.args[2]).status_code, 200)
        result = self.api.post("/login", json=dict(**recovery, password="synthetic-login"))
        self.assertEqual(result.status_code, 202)
        login = self.post("verify-login", challenge_id=result.json()["challenge_id"],
                          code=self.mail.call_args.args[2])
        self.assertEqual(login.json()["user"]["role"], "pharmacy_admin")
        self.assertEqual(self.signed_in(login.json()["access_token"]), 200)

    def test_only_superadmin_can_review_and_confirm(self):
        self.sign_in("admin")
        data = self.guest()
        for headers in ({}, self.headers):
            self.assertIn(self.api.get("/users",headers=headers).status_code, (401, 403))
            self.assertIn(self.api.post(PATH+"/preview", headers=headers,
                                        json={"email":data["email"]}).status_code, (401,403))
            self.assertIn(self.api.post(PATH, headers=headers, json=data).status_code, (401,403))

    def test_block_different_person_conflict_membership_and_other_roles(self):
        self.sign_in()
        data = self.guest()
        with self.sessions() as db:
            db.get(models.User, 2).cedula = "0000000001"
            db.commit()
        for change, status in [({"user_id":1},409), ({"email":"staff@example.org"},409),
                               ({"name":"Different Name"},409), ({"email":"new@example.org"},404),
                               ({"cedula":"0000000001"},409), ({"cedula":"A"},422),
                               ({"role":"superadmin"},422), ({"email":"buyer@example.org"},409)]:
            res = self.api.post(PATH, headers=self.headers, json={**data, **change})
            self.assertEqual(res.status_code, status)
        with self.sessions() as db:
            account = db.get(models.User, data["user_id"])
            self.assertEqual(account.role, "education_buyer")
            self.assertTrue(account.cedula.startswith("EDU-"))
            account.membership_active=True
            db.commit()
        self.assertEqual(self.api.post(PATH, headers=self.headers, json=data).status_code,409)
