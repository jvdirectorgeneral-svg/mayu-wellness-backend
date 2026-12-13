import os, unittest, json, base64
os.environ.setdefault('DATABASE_URL','sqlite://')
from datetime import date,datetime,timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile
from fastapi import HTTPException
from openpyxl import load_workbook
from sqlalchemy import create_engine,text
from sqlalchemy.orm import Session
from database import Base
import models as m
from pharmacy_stock_launch import KEY
from pharmacy_sales_report import build, allocate
from pharmacy_report_files import export_xlsx,export_pdf
from marketplace import admin_sales_reports

class Sales(unittest.TestCase):
    def setUp(self):
        e=create_engine('sqlite://'); self.addCleanup(e.dispose)
        Base.metadata.create_all(e,tables=[x.__table__ for x in (m.MarketplaceProduct,m.MarketplaceStockPool,m.MarketplaceStockPresentation,m.MarketplaceCategory,m.MarketplaceOrder,m.MarketplaceOrderItem,m.MarketplaceOrderTrackingHistory)])
        self.db=Session(e);self.addCleanup(self.db.close); d=self.db
        d.execute(text('CREATE TABLE app_cleanup_log(cleanup_key TEXT PRIMARY KEY, details TEXT, executed_at TIMESTAMP)'))
        d.execute(text("INSERT INTO app_cleanup_log VALUES (:k,:ids,'2026-11-28 06:00:00')"),{'k':KEY+'_tests','ids':json.dumps({'orders':[7],'payments':[123]})})
        d.add(m.MarketplaceCategory(id=3,name='Cápsulas'))
        d.add(m.MarketplaceStockPool(id=3,name='D3 Plus',unit='capsule',balance=39))
        for i,n in [(1,30),(2,60)]:
            d.add(m.MarketplaceProduct(id=i,category_id=3,name=f'D3 Plus — {n} cáp',presentation=f'{n} cáp',stock=10,price=5))
            d.add(m.MarketplaceStockPresentation(product_id=i,pool_id=3,amount=n))
        d.add(m.MarketplaceProduct(id=3,name='=texto literal',category_id=3,stock=18,price=2,presentation='1 unidad'))
        self.now=datetime(2026,12,10,20,tzinfo=timezone.utc)
        def add(i,ch,at,items=((1,1,5),),discount=0,rev=False,pay_id=None):
            gross=sum(qty*price for _,qty,price in items)
            o=m.MarketplaceOrder(id=i,order_code=f'MP-TEST-{i:03d}',customer_name='Ejemplo',customer_phone='000',payment_method=ch,
                subtotal=gross,total=gross-discount,discount_amount=discount,raw_payment_payload=json.dumps({'membership_payment_id':pay_id}),
                admin_verified_at=at,admin_verified=bool(at) and not rev,admin_verified_by=10 if at else None,payment_status='refund_pending' if rev else ('paid' if at else 'pending'))
            d.add(o);d.flush()
            for pid,q,price in items:
                p=d.get(m.MarketplaceProduct,pid)
                d.add(m.MarketplaceOrderItem(order_id=i,product_id=pid,product_name_snapshot=p.name,unit_price_snapshot=price,quantity=q,total_snapshot=q*price))
        dt=datetime
        add(1,'whatsapp',dt(2026,12,8,14))
        add(2,'payphone',dt(2026,12,9,4,59)) # Ecuador 8 dic
        add(3,'whatsapp',dt(2026,12,9,5),((2,2,5),(3,1,2)),1)
        add(4,'payphone',dt(2026,12,9,11),((3,1,2),),rev=True)
        add(5,'whatsapp',None);add(7,'whatsapp',dt(2026,12,9,12));add(8,'payphone',dt(2026,12,9,12),pay_id=123)
        d.add(m.MarketplaceOrderTrackingHistory(marketplace_order_id=4,status='returned',created_at=dt(2026,12,9,15)))
        d.commit()
    def report(self):
        return build(self.db,date(2026,12,9),date(2026,12,9),self.now)
    def test_totals(self):
        r=self.report();self.assertEqual((r['count'],r['amount']),(2,13));self.assertAlmostEqual(r['growth'],.3)
        self.assertEqual([x[1:3] for x in r['channels']],[[1,11],[1,2],[0,0]])
        self.assertAlmostEqual(r['channels'][1][-1],-.6)
        self.assertEqual(len(r['events']),1);self.assertEqual(sum(round(x[8]*100) for x in r['detail']),1300)
        line=next(x for x in r['detail'] if x[9]==120);self.assertEqual(line[8],9.17)
        self.assertEqual(next(x for x in r['stock'] if x[0]=='D3 Plus')[-3:],[2,120,39])
        self.assertEqual(self.db.get(m.MarketplaceStockPool,3).balance,39)
        self.assertEqual(len(r['stock']),2)
        self.assertEqual(r['products'][0][1],2)
    def test_paypal_separate_from_payphone(self):
        self.db.get(m.MarketplaceOrder,3).payment_method="paypal"
        self.db.commit()
        r=self.report()
        self.assertEqual(r["channels"][2][:3],["PayPal",1,11])
        self.assertEqual(r["trend"][0][-4:],[2,13,1,11])
        self.assertEqual(sum(x[8] for x in r["products"]),11)
        self.assertTrue(export_pdf(r).startswith(b"%PDF"))
        self.assertEqual(load_workbook(BytesIO(export_xlsx(r)))["Canales"]["C7"].value,11)

    def test_empty(self):
        r=build(self.db,date(2026,11,28),date(2026,11,28),self.now)
        self.assertEqual(r['count'],0);self.assertIsNone(r['growth']);self.assertFalse(r['base'])
        self.assertTrue(export_pdf(r).startswith(b'%PDF'));self.assertEqual(len(r['stock']),2)
    def test_auth_and_ranges(self):
        for role in ('customer','pharmacy_logistics','member'):
            with self.assertRaises(HTTPException) as ex:admin_sales_reports(None,None,self.db,SimpleNamespace(role=role,is_active=True))
            self.assertEqual(ex.exception.status_code,403)
        for a,b in [(date(2026,11,25),date(2026,12,9)),(date(2026,12,9),date(2026,12,8))]:
            with self.assertRaises(HTTPException):build(self.db,a,b,self.now)
        self.db.execute(text("DELETE FROM app_cleanup_log"));self.db.commit()
        with self.assertRaises(HTTPException):self.report()
    def test_files(self):
        r=self.report();b=export_xlsx(r);pdf=export_pdf(r)
        w=load_workbook(BytesIO(b));self.assertEqual(w['Resumen']['B9'].value,13)
        self.assertEqual(w['Canales']['C5'].value,11);self.assertEqual(len(w['Resumen']._charts),4)
        self.assertTrue(all(c.data_type!='f' for s in w for row in s for c in row))
        self.assertIsNone(ZipFile(BytesIO(b)).testzip());self.assertGreater(len(pdf),2700)
        if os.environ.get('MAYU_REPORT_PREVIEW'):
            a=Path(os.environ['MAYU_REPORT_PREVIEW']);a.mkdir(exist_ok=True,parents=True)
            (a/'ejemplo.pdf').write_bytes(pdf);(a/'ejemplo.xlsx').write_bytes(b)
            (a/'fixture.json').write_text(json.dumps(dict(desde='2026-12-09',hasta='2026-12-09',pedidos=2,corte=r['at'].isoformat(),pdf=base64.b64encode(pdf).decode(),xlsx=base64.b64encode(b).decode())))
