"""Marketing reporting and the single, bounded cutover from the test history."""
from datetime import date, datetime, timedelta
from hashlib import sha256
import json

from sqlalchemy import and_, case, func, inspect, not_, text

from models import MarketingCampaign as Campaign, MarketingCampaignRecipient as Recipient, MarketingEvent as Event


BATCH = 'marketing_demo_20261221_166_v1'
LAST_DAY = date(2026, 12, 21)
BIRTHDAY = 'Cumpleaños automático '
AUTOMATIC = ('Bienvenida Embajador Mayu user:', 'Bienvenida Mayu user:',
             'Admin aviso ', 'Resumen admin pagos embajadores ')


def _marker(title):
    return sha256(title.encode('utf-8')).hexdigest()


def previous_automation(db, title):
    # Only a fingerprint remains. Deleting history must never retrigger welcomes.
    if not hasattr(db, 'info'):
        return False
    if BATCH not in db.info:
        if db.get_bind().dialect.name == 'sqlite' and not inspect(db.connection()).has_table('app_cleanup_log'):
            return False
        raw = db.execute(text("SELECT details FROM app_cleanup_log WHERE cleanup_key=:key"),
                         dict(key=BATCH)).scalar()
        db.info[BATCH] = set(json.loads(raw or '{}').get('suppress', []))
    return _marker(title) in db.info[BATCH]


def retire_demo(db):
    """One transaction. Check the exact count AND the four newest rows shown by the owner."""
    if db.get_bind().dialect.name == 'postgresql':
        db.execute(text("SELECT pg_advisory_xact_lock(20261221166)"))
    previous = db.execute(text("SELECT details FROM app_cleanup_log WHERE cleanup_key=:key"),
                          dict(key=BATCH)).scalar()
    if previous is not None:
        return json.loads(previous).get('deleted') == 166

    expected = [BIRTHDAY + (LAST_DAY - timedelta(days=i)).isoformat() for i in range(4)]
    anchor = db.query(Campaign.created_at).filter_by(
        title=expected[0], status='sent', created_by=None, target_group='members', channel='email'
    ).all()
    rows = []
    if len(anchor) == 1 and anchor[0][0] and anchor[0][0].date() == LAST_DAY:
        rows = (db.query(Campaign.id, Campaign.title, Campaign.created_by, Campaign.sent_at)
                .filter(Campaign.status == 'sent', Campaign.created_at <= anchor[0][0])
                .order_by(Campaign.created_at.desc(), Campaign.id.desc())
                .limit(167).with_for_update().all())
    matches = (len(rows) == 166 and [r.title for r in rows[:4]] == expected
               and all(r.created_by is None for r in rows[:4])
               and all(not r.sent_at or r.sent_at.date() <= LAST_DAY for r in rows))
    details = {'deleted': 0}
    if matches:
        ids = [row.id for row in rows]
        # History only. No contacts, memberships, order records or future campaigns.
        db.query(Event).filter(Event.campaign_id.in_(ids)).delete(synchronize_session=False)
        db.query(Recipient).filter(Recipient.campaign_id.in_(ids)).delete(synchronize_session=False)
        count = db.query(Campaign).filter(Campaign.id.in_(ids), Campaign.status == 'sent').delete(
            synchronize_session=False)
        if count != 166:
            raise RuntimeError('Cambio simultáneo en el historial de pruebas')
        details = {'deleted': count, 'suppress': [
            _marker(r.title) for r in rows if r.created_by is None and r.title.startswith(AUTOMATIC)
        ]}
    # A mismatch is final too. Never wait for unrelated data to reach a target number.
    db.execute(text("INSERT INTO app_cleanup_log(cleanup_key,details) VALUES (:key,:data)"),
               dict(key=BATCH, data=json.dumps(details)))
    db.info.pop(BATCH, None)
    return matches


def area_for(group, tag=None):
    if group in ('pharmacy_marketplace', 'doctor_contacts'):
        return 'pharmacy'
    if group in ('members', 'active_members', 'inactive_members', 'ambassadors', 'admin'):
        return 'club'
    if group == 'education_marketplace':
        return 'education'
    if group == 'mayu_contacts' and (tag or '').strip().casefold() == 'pacientes':
        return 'pharmacy'
    return 'crm'


def visible_campaigns(db):
    empty_birthday = and_(Campaign.status == 'sent', Campaign.created_by.is_(None),
                          Campaign.title.startswith(BIRTHDAY), ~Campaign.recipients.any())
    return db.query(Campaign).filter(not_(empty_birthday))


def _count(predicate):
    return func.sum(case((predicate, 1), else_=0))


def metrics(db, campaign_id=None):
    # Count a recipient once, including when a sent record later becomes "clicked".
    # WhatsApp links are prepared, not a provider-confirmed send.
    ok = and_(Recipient.delivery_status.in_(('sent', 'opened', 'clicked', 'read')),
              Recipient.sent_at.isnot(None), Campaign.channel != 'whatsapp')
    counts = (db.query(Recipient.campaign_id,
                       func.count(Recipient.id).label('recipients'),
                       _count(ok).label('success'),
                       _count(Recipient.delivery_status.in_(('error', 'partial_error', 'failed'))).label('errors'),
                       _count(Recipient.delivery_status == 'partial_error').label('partial'),
                       _count(and_(Campaign.channel == 'whatsapp',
                                   Recipient.delivery_status.in_(('ready','opened','clicked','read')))).label('ready'),
                       _count(Recipient.opened_at.isnot(None)).label('opens'),
                       _count(Recipient.clicked_at.isnot(None)).label('clicks'),
                       _count(Recipient.read_at.isnot(None)).label('reads'))
              .join(Campaign, Campaign.id == Recipient.campaign_id))
    if campaign_id is not None:
        counts = counts.filter(Recipient.campaign_id == campaign_id)
    return {r.campaign_id: {k: int(v or 0) for k, v in r._mapping.items() if k != 'campaign_id'}
            for r in counts.group_by(Recipient.campaign_id)}


def overview(db):
    by_campaign = metrics(db)
    rows = visible_campaigns(db).with_entities(
        Campaign.id, Campaign.title, Campaign.channel, Campaign.target_group,
        Campaign.audience_tag, Campaign.status, Campaign.created_at, Campaign.scheduled_at,
        Campaign.sent_at, Campaign.created_by).order_by(Campaign.created_at.desc(), Campaign.id.desc())
    items = []
    for row in rows:
        data = dict(row._mapping)
        data['area'] = area_for(row.target_group, row.audience_tag)
        data['automatic'] = data.pop('created_by') is None
        data['stats'] = by_campaign.get(row.id, {})
        items.append(data)
    return {'items': items}
