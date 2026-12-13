"""Two renditions of the same immutable, read-only pharmacy report snapshot."""
from io import BytesIO
from xml.sax.saxutils import escape
from datetime import datetime
from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter as col
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak, KeepTogether
from reportlab.graphics.shapes import Drawing, Rect, String

TEAL="015850"; INK="16352F"; MINT="E8F4F1"; GOLD="FFAC28"
USD='"$"#,##0.00'; PCT='0.0%'; DT='dd/mm/yyyy hh:mm'
FIELDS={
 'Canales':(['Canal','Pedidos','Ventas USD','% pedidos','% ventas','Ticket medio USD','Pedidos anteriores','Ventas anteriores USD','Crec. pedidos','Crec. ventas'],{2:USD,3:PCT,4:PCT,5:USD,7:USD,8:PCT,9:PCT}),
 'Evolución':(['Período','Pedidos WhatsApp','WhatsApp USD','Pedidos PayPhone','PayPhone USD','Pedidos totales','Total USD','Pedidos PayPal','PayPal USD'],{2:USD,4:USD,6:USD,8:USD}),
 'Productos':(['Producto','Presentaciones vendidas','Ventas USD','Cant. WhatsApp','WhatsApp USD','Cant. PayPhone','PayPhone USD','Cant. PayPal','PayPal USD'],{2:USD,4:USD,6:USD,8:USD}),
 'Pedidos':(['Confirmación (Ecuador)','Pedido','Canal','Subtotal USD','Descuento USD','Total USD','Envío USD'],{0:DT,3:USD,4:USD,5:USD,6:USD}),
 'Ventas':(['Confirmación (Ecuador)','Pedido','Canal','Producto al vender','Presentación','Cantidad','Precio unitario USD','Antes de descuento USD','Venta con descuento USD','Cantidad base','Unidad'],{0:DT,6:USD,7:USD,8:USD}),
 'Inventario':(['Producto','Categoría','Presentaciones','Unidad','Presentaciones vendidas','Cantidad base vendida','Saldo disponible al corte'],{}),
 'Devoluciones':(['Fecha del movimiento','Pedido','Canal','Movimiento','Importe de la orden USD'],{0:DT,4:USD})}
DATA=['channels','trend','products','orders','detail','stock','events']
def money(v):return f'${v:,.2f}'
def pct(v):return 'Sin base' if v is None else f'{v*100:.1f}%'
def day(d):return d.strftime('%d/%m/%Y')
def period(r):return f"{day(r['start'])} al {day(r['end'])}"
def description(r):
    from datetime import timedelta
    return f"Comparación con {day(r['previous'])} al {day(r['start']-timedelta(days=1))}. Sin base de comparación si el período previo es anterior a la apertura o su valor es cero."
def export_xlsx(r):
    w=Workbook(); cover=w.active; cover.title="Resumen"
    def band(ws,row,vals):
        for i,v in enumerate(vals,1):
            c=ws.cell(row,i,v); c.fill=PatternFill('solid',fgColor=TEAL);c.font=Font(name='Calibri',color='FFFFFF',size=11,bold=True);c.alignment=Alignment(vertical='center',wrap_text=True)
        ws.row_dimensions[row].height=34
    def title(ws,txt,span):
        ws.merge_cells(start_row=1,start_column=1,end_row=1,end_column=span); c=ws.cell(1,1,txt); c.font=Font(size=18,color=TEAL,bold=True);ws.row_dimensions[1].height=40;ws.sheet_view.showGridLines=False
    title(cover,'MAYU  /  Ventas e inventario',8)
    for i,t in enumerate([period(r),f"Inventario disponible al {r['at']:%d/%m/%Y %H:%M} · Ecuador continental",description(r),
         'Ventas confirmadas después del descuento. Las devoluciones, cancelaciones y los reembolsos se detallan por separado.',
         'Una orden cuenta una vez. En Ventas, el descuento se distribuye entre los productos.'],2):
        cover.merge_cells(start_row=i,start_column=1,end_row=i,end_column=8);cover.cell(i,1,t)
    band(cover,8,['Pedidos confirmados','Ventas USD','Variación USD (%)']);cover.append([r['count'],r['amount'],r['growth'] if r['growth'] is not None else 'Sin base de comparación'])
    cover['B9'].number_format=USD;cover['C9'].number_format=PCT
    for i in range(1,9):cover.column_dimensions[col(i)].width=25
    for (name,(headers,formats)),key in zip(FIELDS.items(),DATA):
        ws=w.create_sheet(name);title(ws,name,len(headers));ws.cell(2,1,period(r));band(ws,4,headers);rows=r[key]
        widths=[max(13,len(h)+4) for h in headers]
        for ri,row in enumerate(rows,5):
            for j,v in enumerate(row):
                c=ws.cell(ri,j+1)
                if v is not None:
                    c.value=v
                    if isinstance(v,str):c.data_type='s' # catalog text is always literal, including =, +, - or @
                if formats.get(j):c.number_format=formats[j]
                if ri%2:c.fill=PatternFill('solid',fgColor='F2F7F6')
                if isinstance(v,str):widths[j]=min(62,max(widths[j],len(v)+2))
                if isinstance(v,datetime):widths[j]=max(widths[j],23)
        ws.freeze_panes='B5';ws.auto_filter.ref=f'A4:{col(len(headers))}{max(4,4+len(rows))}'
        for j,width in enumerate(widths,1):ws.column_dimensions[col(j)].width=width
    revenue=w.copy_worksheet(w['Productos']);revenue.title='Productos por importe'
    revenue['A1']='Productos por importe de ventas'
    for ri,row in enumerate(sorted(r['products'],key=lambda a:(-a[2],-a[1],a[0])),5):
        for ci,value in enumerate(row,1):
            c=revenue.cell(ri,ci);c.value=value
            if isinstance(value,str):c.data_type='s'
    revenue.auto_filter.ref=w['Productos'].auto_filter.ref;revenue.freeze_panes='B5'
    def chart(source,y,x,title_,anchor,kind,limit=None):
        ws=w[source]; last=min(ws.max_row,4+limit) if limit else ws.max_row
        if last<5:return
        c=kind();c.title=title_;c.legend=None;c.height=7.5;c.width=15
        c.add_data(Reference(ws,min_col=y,min_row=4,max_row=last),titles_from_data=True)
        c.set_categories(Reference(ws,min_col=x,min_row=5,max_row=last));c.series[0].graphicalProperties.solidFill=TEAL
        c.series[0].graphicalProperties.line.solidFill=TEAL
        cover.add_chart(c,anchor)
    chart('Canales',2,1,'Pedidos por canal','A12',BarChart)
    chart('Canales',3,1,'Ventas por canal · USD','E12',BarChart)
    chart('Evolución',7,1,'Ventas confirmadas en el tiempo · USD','A28',LineChart)
    chart('Productos',2,1,'Productos con más presentaciones vendidas','E28',BarChart,5)
    f=BytesIO();w.save(f);return f.getvalue()

def export_pdf(r):
    f=BytesIO();page=landscape(A4); width=page[0]-84
    doc=SimpleDocTemplate(f,pagesize=page,leftMargin=42,rightMargin=42,topMargin=54,bottomMargin=39,title="Mayu · Reporte de ventas e inventario")
    C=colors.HexColor
    def para(s,size=10,color=INK,bold=False,right=False):
        return Paragraph(escape(str(s)),ParagraphStyle('p',fontName='Helvetica-Bold' if bold else 'Helvetica',fontSize=size,leading=size*1.25,textColor=C('#'+color),alignment=TA_RIGHT if right else 0))
    flow=[]
    def heading(s,sub=None):
        flow.extend([para(s,19,TEAL,True),Spacer(1,5)])
        if sub:flow.extend([para(sub,9),Spacer(1,9)])
    def table(headers,rows,widths):
        widths=[width*x/sum(widths) for x in widths]; data=[[para(h,8,'FFFFFF',True) for h in headers]]
        for row in rows:
            data.append([para('—' if v is None else v,8) for v in row])
        if not rows:data.append([para('Sin registros en el período.',8)]+['']*(len(headers)-1))
        tb=Table(data,colWidths=widths,repeatRows=1,hAlign='LEFT')
        tb.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),C('#'+TEAL)),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,C('#F1F6F5')]),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('LEFTPADDING',(0,0),(-1,-1),6),('RIGHTPADDING',(0,0),(-1,-1),5),('TOPPADDING',(0,0),(-1,-1),5),('BOTTOMPADDING',(0,0),(-1,-1),5)]));flow.append(tb)
    def graph(labels,values,fmt,colour=TEAL):
        d=Drawing(width,14+23*len(labels)); maxv=max(values,default=0) or 1
        for i,(name,value) in enumerate(zip(labels,values)):
            y=d.height-20-23*i
            d.add(String(0,y,name[:43],fontName='Helvetica',fontSize=9,fillColor=C('#'+INK)))
            d.add(Rect(232,y-1,width-322,11,fillColor=C('#'+MINT),strokeColor=None))
            if value:d.add(Rect(232,y-1,(width-322)*value/maxv,11,fillColor=C('#'+colour),strokeColor=None))
            d.add(String(width-2,y,fmt(value),textAnchor='end',fontName='Helvetica-Bold',fontSize=9,fillColor=C('#'+INK)))
        return d
    def decorate(canvas,document):
        canvas.setFillColor(C('#'+TEAL));canvas.setFont('Helvetica-Bold',11);canvas.drawString(42,page[1]-30,'MAYU   /   MARKETPLACE')
        canvas.setFont('Helvetica',9);canvas.drawRightString(page[0]-42,page[1]-30,period(r))
        canvas.setStrokeColor(C('#BAD2CA'));canvas.line(42,30,page[0]-42,30)
        canvas.setFont('Helvetica',8);canvas.drawString(42,17,f"Administración Farmacia   ·   Ecuador continental   ·   Corte {r['at']:%d/%m/%Y %H:%M}");canvas.drawRightString(page[0]-42,17,str(document.page))
    heading('Ventas e inventario',description(r))
    table(['Pedidos confirmados','Ventas después de descuento','Variación de ventas'],[[r['count'],money(r['amount']),pct(r['growth']) if r['growth'] is not None else 'Sin base de comparación']],[1,1,1])
    flow.append(Spacer(1,16));heading('WhatsApp, PayPhone y PayPal','Los pedidos se cuentan una sola vez. Cada porcentaje usa el total del período.')
    table(['Canal','Pedidos','Ventas USD','% pedidos','% ventas','Ticket medio','Crec. pedidos','Crec. ventas'],[[x[0],x[1],money(x[2]),pct(x[3]),pct(x[4]),money(x[5]) if x[5] is not None else '—',pct(x[8]),pct(x[9])] for x in r['channels']],[1.3,.8,1,1,1,1,1,1])
    flow.append(Spacer(1,12));flow.append(para('Ingresos por canal · USD',11,TEAL,True));flow.append(graph([x[0] for x in r['channels']],[x[2] for x in r['channels']],money))
    flow.append(para('Las ventas se asignan a la fecha de confirmación manual. Los movimientos posteriores se informan por separado. Los pedidos de prueba anteriores a la apertura están excluidos.',9))
    flow.append(PageBreak());heading('Evolución de las ventas','Ventas confirmadas por fecha. Las barras muestran la evolución del importe en dólares.')
    from reportlab.graphics.shapes import Line
    trend=r['trend']; d=Drawing(width,91); vals=[x[6] for x in trend]; maximum=max(vals,default=0) or 1
    bw=(width-94)/max(1,len(vals));d.add(Line(64,19,width-20,19,strokeColor=C('#9FBAB5')))
    d.add(String(0,70,money(maximum) if any(vals) else '$0.00',fontSize=8))
    for i,v in enumerate(vals):
        if v:d.add(Rect(64+i*bw,20,max(.5,bw*.72),56*v/maximum,fillColor=C('#'+TEAL),strokeColor=None))
    d.add(String(64,4,trend[0][0],fontSize=8));d.add(String(width-20,4,trend[-1][0],fontSize=8,textAnchor='end'));flow.append(d)
    table(FIELDS['Evolución'][0],[[x[0],x[1],money(x[2]),x[3],money(x[4]),x[5],money(x[6]),x[7],money(x[8])] for x in trend],[1.3]+[1]*8)
    flow.append(PageBreak());heading('Productos más vendidos','La cantidad corresponde a presentaciones. El importe incluye la parte del descuento que corresponde a cada producto.')
    for title_,ix,fmt in [('Por presentaciones vendidas',1,str),('Por importe de ventas',2,money)]:
        top=sorted(r['products'],key=lambda x:-x[ix])[:5]
        flow.append(KeepTogether([para(title_,11,TEAL,True),graph([x[0] for x in top],[x[ix] for x in top],fmt) if top else para('Sin ventas confirmadas.',9),Spacer(1,10)]))
    table(FIELDS['Productos'][0],[[x[0],x[1],money(x[2]),x[3],money(x[4]),x[5],money(x[6]),x[7],money(x[8])] for x in r['products']],[2.4]+[1]*8)
    flow.append(PageBreak());heading('Detalle de ventas','Importe por línea después de descuentos. El Excel incluye además el subtotal y descuento de cada pedido.')
    table(['Confirmación','Pedido','Canal','Producto / presentación','Cantidad','Importe','Cantidad base'],[[x[0].strftime('%d/%m/%y %H:%M'),x[1],x[2],x[3],x[5],money(x[8]),f'{x[9]} {x[10]}' if x[9] is not None else 'Sin dato'] for x in r['detail']],[1.15,1.7,.9,2.8,.6,.9,1])
    flow.append(Spacer(1,14));heading('Devoluciones y cancelaciones','Movimientos por su fecha. Un reembolso puede corresponder a una devolución ya listada. Los importes de esta tabla no se suman a las ventas.')
    table(FIELDS['Devoluciones'][0],[[x[0].strftime('%d/%m/%Y %H:%M'),*x[1:4],money(x[4])] for x in r['events']],[1,1.5,1,1,1])
    flow.append(PageBreak());heading('Inventario disponible',f"Saldo tomado al descargar el reporte, el {r['at']:%d/%m/%Y a las %H:%M}. Las ventas corresponden al período seleccionado.")
    table(['Producto','Categoría','Presentaciones','Unidad','Presentaciones vendidas','Cantidad base vendida','Saldo disponible'],r['stock'],[2.4,1.8,1.4,.8,1,1,1])
    doc.build(flow,onFirstPage=decorate,onLaterPages=decorate);return f.getvalue()
