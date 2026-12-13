"""Read-only pharmacy reporting. Sales follow manual approval time in mainland Ecuador."""
import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from sqlalchemy import or_, select, text
from sqlalchemy.orm import selectinload
import models as m
from pharmacy_stock_launch import KEY
from pharmacy_stock_catalog import uses_legacy

EC = ZoneInfo("America/Guayaquil")
CHANNEL = {"whatsapp":"WhatsApp","payphone":"PayPhone","paypal":"PayPal"}
UNITS = {"capsule":"cápsulas","g":"g","ml":"ml","unit":"unidades"}
REVERSED = {"returned":"Devolución","cancelled":"Cancelación","refunded":"Reembolso"}

def cents(n):
    return int((Decimal(str(n or 0))*100).quantize(Decimal("1"),rounding=ROUND_HALF_UP))

def local(d):
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(EC).replace(tzinfo=None)

def utc_start(d):
    return datetime.combine(d,time(),tzinfo=EC).astimezone(timezone.utc).replace(tzinfo=None)

def change(a,b,comparable=True):
    return a/b-1 if comparable and b else None

def allocate(total, weights):
    """Distribute a discounted total in integer cents without rounding drift."""
    if not weights:return []
    denominator=sum(weights)
    if not denominator: return [total]+[0]*(len(weights)-1)
    parts=[divmod(total*w,denominator) for w in weights]
    amounts=[q for q,_ in parts]
    for i in sorted(range(len(parts)),key=lambda i:-parts[i][1])[:total-sum(amounts)]:
        amounts[i]+=1
    return amounts

def build(db, since=None, until=None, clock=None):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    meta=db.execute(text("SELECT details,executed_at FROM app_cleanup_log WHERE cleanup_key=:key"),
                    {"key":KEY+"_tests"}).first()
    if not meta:raise HTTPException(409,"No se ha registrado el inicio del inventario real.")
    old=json.loads(meta.details)
    testorders=set(old["orders"]); testpays=set(old["payments"])
    launched=local(datetime.fromisoformat(str(meta.executed_at))).date()
    at=local(clock or datetime.now(timezone.utc)); today=at.date()
    start=since or launched; end=until or today
    if not launched<=start<=end<=today:
        raise HTTPException(422,f"Selecciona fechas entre {launched.isoformat()} y {today.isoformat()}.")
    n=(end-start).days+1
    prev=start-timedelta(days=n); comparable=prev>=launched
    lo,hi=utc_start(max(prev,launched)),utc_start(end+timedelta(days=1))
    P,O,V,H=m.MarketplaceProduct,m.MarketplaceOrder,m.MarketplaceStockPresentation,m.MarketplaceOrderTrackingHistory
    products=db.scalars(select(P).options(selectinload(P.stock_presentation).selectinload(V.pool),selectinload(P.category_rel)).order_by(P.id)).all()
    inventory={}; productmeta={}
    for p in products:
        v=p.stock_presentation
        if v and not uses_legacy(v,v.pool):
            pool=v.pool;key=('saldo',pool.id)
            name,unit,size,balance=pool.name,UNITS.get(pool.unit,pool.unit),v.amount,pool.balance
        else:
            key=('producto',p.id);name=p.name;unit='unidades';size=1;balance=p.stock
        productmeta[p.id]=(key,size,p.presentation or '—')
        if p.archived_at is not None:
            continue
        if key not in inventory:inventory[key]=dict(name=name,category=p.category_rel.name if p.category_rel else '',unit=unit,balance=balance,formats=[],sold=0,base=0)
        if p.presentation and p.presentation not in inventory[key]['formats']:inventory[key]['formats'].append(p.presentation)
    reversals=select(H.marketplace_order_id).where(H.status.in_(list(REVERSED)),H.created_at>=utc_start(start),H.created_at<hi)
    orders=db.scalars(select(O).where(O.admin_verified_at!=None,O.payment_method.in_(tuple(CHANNEL)),or_(
        (O.admin_verified_at>=lo)&(O.admin_verified_at<hi),O.id.in_(reversals))).options(
        selectinload(O.items),selectinload(O.tracking_history)).order_by(O.admin_verified_at,O.id)).all()
    channels={c:[0,0,0,0] for c in CHANNEL.values()} # current count / cents, previous count / cents
    trend=defaultdict(lambda:[0,0] * len(CHANNEL))
    by_month=n>92
    fmt='%Y-%m' if by_month else '%Y-%m-%d'
    d=start
    while d<=end:
        trend[d.strftime(fmt)]
        d+=timedelta(days=1)
    summaries=[];detail=[];ranking=defaultdict(lambda:[0,0]); events=[]
    for o in orders:
        if o.id in testorders:continue
        raw=json.loads(o.raw_payment_payload or '{}')
        if raw.get('membership_payment_id') in testpays:continue
        chan=CHANNEL[o.payment_method]
        # A reversal clears admin_verified but preserves the original approval timestamp.
        when=local(o.admin_verified_at); od=when.date(); total=cents(o.total)
        for h in o.tracking_history:
            if h.status in REVERSED and start<=local(h.created_at).date()<=end:
                events.append([local(h.created_at),o.order_code,chan,REVERSED[h.status],total/100])
        if not start<=od<=end:
            if prev<=od<start:
                channels[chan][2]+=1;channels[chan][3]+=total
            continue
        channels[chan][0]+=1;channels[chan][1]+=total
        ti=2 * list(channels).index(chan); trend[od.strftime(fmt)][ti]+=1; trend[od.strftime(fmt)][ti+1]+=total
        shipping = (raw.get("marketplace") or {}).get("shipping_fee") or 0
        summaries.append([when,o.order_code,chan,cents(o.subtotal)/100,cents(o.discount_amount)/100,total/100,shipping])
        items=sorted(o.items,key=lambda x:x.id)
        locked_by_product = (raw.get("marketplace") or {}).get("offer_cents", {})
        locked = [locked_by_product.get(str(x.product_id), 0) for x in items]
        eligible = [cents(x.total_snapshot) - protected for x, protected in zip(items, locked)]
        regular_amounts = allocate(total - cents(shipping) - sum(locked), eligible)
        amounts = [regular + protected for regular, protected in zip(regular_amounts, locked)]
        for it,amount in zip(items,amounts):
            key,size,pres=productmeta.get(it.product_id,(('histórico',it.product_id),None,'—'))
            info=inventory.get(key); name=info['name'] if info else it.product_name_snapshot
            qty=it.quantity; base=size*qty if size is not None else None
            if info:
                info['sold']+=qty; info['base']+=base
            rr=ranking[(key,name,chan)];rr[0]+=qty;rr[1]+=amount
            detail.append([when,o.order_code,chan,it.product_name_snapshot,pres,qty,cents(it.unit_price_snapshot)/100,
                           cents(it.total_snapshot)/100,amount/100,base,info['unit'] if info else 'Sin dato'])
    gross=sum(x[1] for x in channels.values());cnt=sum(x[0] for x in channels.values())
    rows=[]
    for ch,(num,money,pnum,pmoney) in channels.items():
        rows.append([ch,num,money/100,num/cnt if cnt else None,money/gross if gross else None,
                     money/100/num if num else None,pnum if comparable else None,pmoney/100 if comparable else None,
                     change(num,pnum,comparable),change(money,pmoney,comparable)])
    rproducts=defaultdict(lambda:[0,0] * len(CHANNEL))
    for (key,name,ch),(qty,money) in ranking.items():
        i=2 * list(channels).index(ch)
        rproducts[(name,key)][i]+=qty;rproducts[(name,key)][i+1]+=money
    ranks=[[k[0],sum(v[::2]),sum(v[1::2])/100,v[0],v[1]/100,v[2],v[3]/100,v[4],v[5]/100] for k,v in rproducts.items()]
    return dict(start=start,end=end,previous=prev,base=comparable,at=at,launched=launched,count=cnt,amount=gross/100,
      growth=change(gross,sum(x[3] for x in channels.values()),comparable), channels=rows,
      trend=[[k,v[0],v[1]/100,v[2],v[3]/100,sum(v[::2]),sum(v[1::2])/100,v[4],v[5]/100] for k,v in sorted(trend.items())],
      products=sorted(ranks,key=lambda x:(-x[1],-x[2],x[0])),orders=summaries,detail=detail,
      events=sorted(events,key=lambda x:x[:2]),stock=[[s['name'],s['category'],', '.join(s['formats']),s['unit'],s['sold'],s['base'],s['balance']]
                   for s in sorted(inventory.values(),key=lambda x:(x['category'],x['name']))])
