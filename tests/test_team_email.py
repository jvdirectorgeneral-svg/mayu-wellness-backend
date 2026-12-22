import os
import secrets
import unittest
from datetime import timedelta
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")
from fastapi import FastAPI, Depends
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import auth
import models
import team_email as team
import users
from dependencies import get_current_user, get_db

render_email = team.send_code


class TeamTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        models.Base.metadata.create_all(self.engine, tables=[c.__table__ for c in (
            models.User, models.TeamEmailChallenge, models.PasswordResetCode)])
        self.sessions = sessionmaker(bind=self.engine, autoflush=False)
        self.enterContext(patch.object(users, "SessionLocal", self.sessions))
        self.enterContext(patch.dict(os.environ, {"MAYU_TEAM_ACCESS_CODE":"test-gate"}))
        self.enterContext(patch.object(users, "_team_access_attempts", {}))
        self.mail = self.enterContext(patch.object(team, "send_code"))
        self.enterContext(patch.object(users, "send_reset_email"))
        self.app = FastAPI()
        self.app.include_router(users.router)
        self.app.dependency_overrides[get_db] = users.get_db

        @self.app.get("/session-test")
        def session_test(u=Depends(get_current_user)):
            return u.role

        self.api = self.enterContext(TestClient(self.app))
        self.email = "staff@example.org"
        self.credentials = dict(email=self.email, password="mock-login-only", team_access_code="test-gate")
        self.recovery = dict(email=self.email, team_access_code="test-gate")
        with self.sessions() as db:
            for i, (name, role) in enumerate([("staff","pharmacy_admin"),("buyer","member"),("inactive","logistics")]):
                db.add(models.User(name=name, role=role, email=name+"@example.org",
                                   password=auth.hash_password(self.credentials["password"]), is_active=i!=2,
                                   phone="demo", city="Quito", address="Demo", reference="Demo",
                                   delivery_notes="Demo", cedula=str(i), id=i+1))
            db.commit()

    def post(self, path, **kwargs):
        return self.api.post("/mayu-team/"+path, json=kwargs)

    def start(self):
        r = self.api.post("/login", json=self.credentials)
        self.assertEqual(r.status_code, 202)
        self.assertNotIn("user",r.json())
        self.assertNotIn("access_token",r.json())
        self.assertEqual(self.mail.call_args.args[:2],(self.email,"login"))
        code = self.mail.call_args.args[2]
        self.assertRegex(code,r"^[0-9]{6}$")
        return dict(challenge_id=r.json()["challenge_id"],code=code)

    def age(self, purpose, seconds):
        with self.sessions() as db:
            row = db.get(models.TeamEmailChallenge,(1,purpose))
            row.issued_at -= timedelta(seconds=seconds)
            row.expires_at -= timedelta(seconds=seconds)
            db.commit()

    def signed_in(self, token):
        return self.api.get("/session-test",headers={"Authorization":"Bearer "+token}).status_code

    def test_every_team_role_needs_email_before_access(self):
        for role in team.STAFF | {"ambassador"}:
            with self.sessions() as db:
                db.get(models.User,1).role=role
                db.commit()
            challenge = self.start()
            r = self.post("verify-login",**challenge)
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.json()["user"]["role"],role)
            self.assertEqual(self.signed_in(r.json()["access_token"]),200)
            self.assertEqual(self.post("verify-login",**challenge).status_code,400)
            self.age("login",65)
            with self.sessions() as db:
                db.get(models.TeamEmailChallenge,(1,"login")).window_start -= timedelta(hours=1)
                db.commit()

    def test_wrong_credentials_do_not_send_or_issue_token(self):
        for change in [dict(password="wrong"),dict(email="inactive@example.org"),dict(team_access_code=None),
                       dict(team_access_code="wrong")]:
            r=self.api.post("/login",json={**self.credentials,**change})
            self.assertGreaterEqual(r.status_code,400)
            self.assertNotIn("access_token",r.json())
        self.mail.assert_not_called()
        self.assertEqual(self.signed_in(auth.create_access_token({"sub":"1"})),401)

    def test_customer_unaffected(self):
        p=dict(email="buyer@example.org",password=self.credentials["password"])
        r=self.api.post("/login",json=p)
        self.assertEqual(r.status_code,200)
        self.assertEqual(self.signed_in(r.json()["access_token"]),200)
        self.assertEqual(self.api.post("/forgot-password",json=p).status_code,200)
        users.send_reset_email.assert_called_once()
        self.mail.assert_not_called()

    def test_old_member_reset_cannot_change_team_password(self):
        for url in ("forgot-password","verify-recovery-code","reset-password-with-code"):
            r=self.api.post("/"+url,json=dict(email=self.email,code="1234",new_password="should-not-work"))
            self.assertEqual(r.status_code,400)
        users.send_reset_email.assert_not_called()

    def test_resend_expiry_and_non_plaintext(self):
        first=self.start()
        with self.sessions() as db:
            row=db.get(models.TeamEmailChallenge,(1,"login"))
            self.assertNotEqual(first['code'],row.digest)
        retry = self.api.post("/login",json=self.credentials)
        self.assertEqual(retry.status_code,202)
        self.assertEqual(retry.json()["challenge_id"],first["challenge_id"])
        self.assertTrue(1 <= retry.json()["retry_after"] <= 60)
        self.mail.assert_called_once()
        self.age("login",61)
        second=self.start()
        self.assertNotEqual(first["challenge_id"],second["challenge_id"])
        self.assertEqual(self.post("verify-login",**first).status_code,400)
        self.age("login",610)
        self.assertEqual(self.post("verify-login",**second).status_code,400)

    def test_lock_survives_resend(self):
        first=self.start()
        wrong="000001" if first['code']=="000000" else "000000"
        for i in range(4):
            self.assertEqual(self.post("verify-login",challenge_id=first['challenge_id'],code=wrong).status_code,400)
        self.age("login",62)
        second=self.start()
        wrong="000001" if second['code']=="000000" else "000000"
        self.assertEqual(self.post("verify-login",challenge_id=second['challenge_id'],code=wrong).status_code,429)
        self.assertEqual(self.post("verify-login",**second).status_code,429)
        self.assertEqual(self.api.post("/login",json=self.credentials).status_code,429)

    def test_recovery_does_not_reveal_accounts(self):
        for name in ["unknown","inactive","buyer","staff"]:
            r=self.post("recover",email=name+"@example.org",team_access_code="test-gate")
            self.assertEqual((r.status_code,r.json()),(202,{"message":team.GENERIC}))
        self.mail.assert_called_once()
        self.assertEqual(self.mail.call_args.args[:2],(self.email,"reset"))

    def test_reset_login_independent_and_session_revocation(self):
        with patch.object(secrets,"randbelow",side_effect=[11,22,33]):
            token=self.post("verify-login",**self.start()).json()['access_token']
            self.age("login",61)
            pending=self.start()
            self.post("recover",**self.recovery)
        code=self.mail.call_args.args[2]
        self.assertEqual(self.post("verify-login",challenge_id=pending["challenge_id"],code=code).status_code,400)
        data=dict(**self.recovery,new_password="new-test-password")
        self.assertEqual(self.post("reset-password",**data,code=pending["code"]).status_code,400)
        self.assertEqual(self.post("reset-password",**data,code=code).status_code,200)
        self.assertEqual(self.post("reset-password",**data,code=code).status_code,400)
        self.assertEqual(self.signed_in(token),401)
        self.assertEqual(self.post("verify-login",**pending).status_code,400)
        self.assertEqual(self.api.post("/login",json=self.credentials).status_code,401)
        self.credentials["password"]=data["new_password"]
        self.start()

    def test_reset_expired_and_weak_password(self):
        self.post("recover",**self.recovery)
        code=self.mail.call_args.args[2]
        self.assertEqual(self.post("reset-password",**self.recovery,code=code,new_password="short").status_code,422)
        self.age("reset",610)
        self.assertEqual(self.post("reset-password",**self.recovery,code=code,new_password="long-test-password").status_code,400)

    def test_email_unavailable_and_disabled_midway(self):
        first=self.start()
        self.age("login",61)
        from fastapi import HTTPException
        self.mail.side_effect=HTTPException(503,"mail failure")
        self.assertEqual(self.api.post("/login",json=self.credentials).status_code,503)
        with self.sessions() as db:
            db.get(models.User,1).is_active=False
            db.commit()
        self.assertEqual(self.post("verify-login",**first).status_code,400)

    def test_mail_targets_registered_address_and_separates_purposes(self):
        with (patch.dict(os.environ, {"RESEND_API_KEY":"mock-only","FROM_EMAIL":"test@example.org"}),
              patch.object(team.resend,"api_key",None),
              patch.object(team.resend.Emails,"send") as delivery):
            self.mail.side_effect = render_email
            self.start()
            self.post("recover",**self.recovery)
            self.assertEqual(delivery.call_count,2)
            for call, notification, action in zip(delivery.call_args_list,self.mail.call_args_list,
                                                   ["ingreso","contraseña"]):
                body=call.args[0]
                self.assertEqual(body["to"],[self.email])
                self.assertIn(action, body["subject"])
                self.assertIn(notification.args[2],body["html"])
                self.assertNotIn(self.credentials["password"],body["html"])
                self.assertNotIn(self.credentials["team_access_code"],body["html"])

    def test_recovery_resend_and_attempt_limit(self):
        with patch.object(secrets,"randbelow",side_effect=[31,42]):
            self.post("recover",**self.recovery)
            first=self.mail.call_args.args[2]
            self.post("recover",**self.recovery)
            self.mail.assert_called_once()
            self.age("reset",61)
            self.post("recover",**self.recovery)
        second=self.mail.call_args.args[2]
        data=dict(**self.recovery,new_password="new-test-password")
        for attempt in range(5):
            response = self.post("reset-password",**data,code=first)
            self.assertEqual(response.status_code,429 if attempt == 4 else 400)
        self.assertEqual(self.post("reset-password",**data,code=second).status_code,429)
        self.assertEqual(self.api.post("/login",json=self.credentials).status_code,202)

    def test_legacy_administrative_reset_removed(self):
        self.assertNotIn("/recovery/reset-admin", self.app.openapi()["paths"])

    def test_team_recovery_requires_access_gate(self):
        for path in ("recover", "reset-password"):
            result=self.post(path,email=self.email,team_access_code="wrong",
                             code="123456",new_password="new-test-password")
            self.assertEqual(result.status_code,403)
        self.mail.assert_not_called()
        self.start()

    def test_failed_delivery_does_not_destroy_previous_code(self):
        from fastapi import HTTPException
        first=self.start()
        self.age("login",61)
        self.mail.side_effect=HTTPException(503,"mail failure")
        self.assertEqual(self.api.post("/login",json=self.credentials).status_code,503)
        self.assertEqual(self.post("verify-login",**first).status_code,200)
