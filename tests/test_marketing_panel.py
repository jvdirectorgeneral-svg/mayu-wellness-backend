import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('DATABASE_URL', 'sqlite://')
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import marketing as m
import marketing_panel as p
import models
from marketing_panel import Campaign, Recipient, Event

DAY = datetime(2026, 12, 21, 9)


class MarketingTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        models.Base.metadata.create_all(engine)
        self.db = db = self.enterContext(Session(engine))
        db.execute(text('CREATE TABLE app_cleanup_log(cleanup_key TEXT PRIMARY KEY, details TEXT)'))
        self.actor = SimpleNamespace(id=5, role="marketing", is_active=True)
        app = FastAPI()
        app.include_router(m.router)
        app.dependency_overrides[m.get_db] = lambda: self.db
        app.dependency_overrides[m.get_current_user] = lambda: self.actor
        self.client = self.enterContext(TestClient(app))

    def campaign(self, title, when=DAY, status='sent', group='members', channel='email', **kw):
        c = Campaign(title=title, created_at=when, sent_at=when if status=='sent' else None,
                     channel=channel, status=status, target_group=group, message='local', **kw)
        self.db.add(c)
        self.db.flush()
        return c

    def lot(self, count=166):
        for n in range(count):
            d = DAY - timedelta(days=n)
            c = self.campaign(p.BIRTHDAY+d.date().isoformat() if n != 6 else 'Bienvenida Mayu user:9 level:2',d)
            r = Recipient(campaign_id=c.id, delivery_status='sent', sent_at=d)
            self.db.add(r)
            self.db.flush()
            self.db.add(Event(campaign_id=c.id, recipient_id=r.id, channel='email', event_type='sent'))
        self.db.commit()

    def test_delete_exact_batch_and_never_repeat(self):
        self.lot()
        self.campaign('borrador', DAY-timedelta(days=3), 'draft')
        self.campaign('programada', DAY-timedelta(days=3), 'scheduled')
        self.campaign('real', DAY+timedelta(minutes=1), group='pharmacy_marketplace')
        self.db.commit()
        self.assertTrue(p.retire_demo(self.db))
        self.db.commit()
        self.assertEqual([r.title for r in self.db.query(Campaign).order_by(Campaign.id)],
                         ['borrador','programada','real'])
        self.assertEqual(self.db.query(Recipient).count(),0)
        self.assertEqual(self.db.query(Event).count(),0)
        self.assertTrue(p.retire_demo(self.db))
        self.assertTrue(p.previous_automation(self.db,'Bienvenida Mayu user:9 level:2'))
        self.assertFalse(p.previous_automation(self.db,'Bienvenida Mayu user:8 level:2'))
        with patch.object(m, "send_welcome_email") as sender:
            user=SimpleNamespace(id=9, role='member', membership_active=True, membership_level=2)
            self.assertFalse(m.send_welcome_member_notifications(self.db, user)['sent'])
            sender.assert_not_called()

    def test_cleanup_rolls_back_atomically(self):
        self.lot()
        self.assertTrue(p.retire_demo(self.db))
        self.db.rollback()
        for model in (Campaign,Recipient,Event):
            self.assertEqual(self.db.query(model).count(),166)

    def test_mismatched_fingerprint_is_not_a_cleanup(self):
        self.lot()
        self.db.get(Campaign, 3).title='real'
        self.db.commit()
        self.assertFalse(p.retire_demo(self.db))
        self.assertEqual(self.db.query(Campaign).count(),166)

    def test_extra_sent_rows_protected_and_no_late_cleanup(self):
        self.lot(167)
        self.assertFalse(p.retire_demo(self.db))
        self.db.commit()
        self.assertEqual(self.db.query(Campaign).count(),167)
        self.assertFalse(p.retire_demo(self.db))

    def test_empty_birthday_never_created_or_shown(self):
        self.assertEqual(m.process_birthday_notifications(self.db)['birthday_users'],0)
        self.assertEqual(self.db.query(Campaign).count(),0)
        self.campaign(p.BIRTHDAY+'2026-12-22')
        self.campaign('Manual', group='pharmacy_marketplace', created_by=5)
        self.assertEqual([x['title'] for x in p.overview(self.db)['items']],['Manual'])
        self.assertEqual(self.client.get('/marketing/dashboard').json()['total_campaigns'],1)
        self.assertEqual(len(self.client.get('/marketing/campaigns').json()['items']),1)

    def test_scopes_and_metrics(self):
        c = self.campaign('Farmacia',group='pharmacy_marketplace')
        self.campaign('Club',group='members')
        self.campaign('Cursos',group='education_marketplace')
        self.campaign('Directorio',group='mayu_contacts')
        w = self.campaign('Conversaciones',group='doctor_contacts', channel='whatsapp')
        for state in ('sent','opened','clicked','partial_error','error'):
            self.db.add(Recipient(campaign_id=c.id,delivery_status=state,sent_at=DAY,
                     opened_at=DAY if state in ('opened','clicked') else None, clicked_at=DAY if state=='clicked' else None))
        self.db.add(Recipient(campaign_id=w.id,delivery_status='ready',sent_at=DAY))
        self.db.commit()
        result=self.client.get('/marketing/overview')
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.headers['cache-control'],'no-store')
        rows={r['title']:r for r in result.json()['items']}
        self.assertEqual({r['area'] for r in rows.values()},{'pharmacy','club','education','crm'})
        self.assertEqual(p.area_for('mayu_contacts','Pacientes'),'pharmacy')
        self.assertEqual(rows['Conversaciones']['stats']['ready'],1)
        self.assertEqual(rows['Farmacia']['stats'],dict(recipients=5, success=3, errors=2, partial=1, ready=0, opens=2, clicks=1, reads=0))
        self.assertEqual(self.client.get('/marketing/dashboard').json()['total_sent'],3)
        self.assertEqual(self.client.get('/marketing/campaigns/'+str(c.id)).json()['stats']['errors'],2)
        self.assertEqual(self.client.post('/marketing/campaigns/send',json={'campaign_id':c.id}).status_code,409)

    def test_private(self):
        for role in ('member','pharmacy_admin','logistics','admin'):
            self.actor.role=role
            self.assertEqual(self.client.get('/marketing/overview').status_code,403)
        self.actor.role='marketing'
        self.actor.is_active=False
        self.assertEqual(self.client.get('/marketing/overview').status_code,403)

    def test_scheduled_by_area(self):
        past=datetime.utcnow()-timedelta(minutes=5)
        for group in ('pharmacy_marketplace','members','education_marketplace'):
            self.campaign(group,status='scheduled',group=group,scheduled_at=past)
        with patch.object(m,'send_campaign_now',return_value={}) as send:
            self.assertEqual(len(m.process_scheduled_campaigns(self.db,'pharmacy')),1)
            self.assertEqual(send.call_args.args[1].target_group,'pharmacy_marketplace')
            self.assertEqual(len(m.process_scheduled_campaigns(self.db)),3)

    def test_sources_and_tags_do_not_overlap(self):
        for src,tag in [('marketplace','Pacientes'),('education_marketplace','Pacientes 2')]:
            self.db.add(models.MarketingContact(name=tag,email=src+'@example.org',sources=src,tags=tag,marketing_consent=True))
        self.db.commit()
        rows=self.client.get('/marketing/contacts?source=marketplace').json()['items']
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['name'],'Pacientes')
        self.assertEqual(len(m.get_audience_users(self.db,'mayu_contacts','Pacientes')),1)
