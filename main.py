import os, json, sqlite3, asyncio, secrets, base64
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager, contextmanager
from typing import Optional
import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

DB=os.getenv('DATABASE_PATH','/data/ozon_monitor.db')
ADMIN_USER=os.getenv('ADMIN_USER','admin')
ADMIN_PASSWORD=os.getenv('ADMIN_PASSWORD','change-this-password')
FERNET_KEY=os.getenv('FERNET_KEY')
if not FERNET_KEY:
    # Persist an automatically generated key on the mounted data volume.
    key_path=os.path.join(os.path.dirname(DB) or '.', 'fernet.key')
    os.makedirs(os.path.dirname(key_path) or '.', exist_ok=True)
    if os.path.exists(key_path):
        with open(key_path, 'r', encoding='utf-8') as key_file: FERNET_KEY=key_file.read().strip()
    else:
        FERNET_KEY=Fernet.generate_key().decode()
        fd=os.open(key_path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as key_file: key_file.write(FERNET_KEY)
fernet=Fernet(FERNET_KEY.encode())
API='https://api-seller.ozon.ru'
security=HTTPBasic()

os.makedirs(os.path.dirname(DB) or '.',exist_ok=True)
def conn():
    c=sqlite3.connect(DB); c.row_factory=sqlite3.Row; return c
@contextmanager
def db():
    c=conn()
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()
def init_db():
    with db() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS stores(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,client_id TEXT NOT NULL,api_key_enc TEXT NOT NULL,active INTEGER DEFAULT 1,last_sync TEXT,last_error TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS postings(store_id INTEGER NOT NULL,posting_number TEXT NOT NULL,scheme TEXT NOT NULL,status TEXT,created_at TEXT,updated_at TEXT,amount REAL DEFAULT 0,currency TEXT DEFAULT 'RUB',products_json TEXT,raw_json TEXT,PRIMARY KEY(store_id,posting_number,scheme))''')
        c.execute('''CREATE TABLE IF NOT EXISTS sync_log(id INTEGER PRIMARY KEY AUTOINCREMENT,store_id INTEGER,at TEXT,ok INTEGER,message TEXT)''')

def auth(creds:HTTPBasicCredentials=Depends(security)):
    ok=secrets.compare_digest(creds.username,ADMIN_USER) and secrets.compare_digest(creds.password,ADMIN_PASSWORD)
    if not ok: raise HTTPException(status_code=401,detail='Authentication required',headers={'WWW-Authenticate':'Basic'})
    return creds.username

class StoreIn(BaseModel):
    name:str=Field(min_length=1,max_length=100)
    client_id:str=Field(min_length=1,max_length=100)
    api_key:str=Field(min_length=1,max_length=500)

async def ozon_post(client,store,path,payload):
    headers={'Client-Id':store['client_id'],'Api-Key':fernet.decrypt(store['api_key_enc'].encode()).decode(),'Content-Type':'application/json'}
    r=await client.post(API+path,headers=headers,json=payload,timeout=35)
    if r.status_code>=400: raise RuntimeError(f'Ozon API {r.status_code}: {r.text[:500]}')
    data=r.json()
    if isinstance(data,dict) and data.get('error'): raise RuntimeError(str(data['error'])[:500])
    return data

def posting_amount(p):
    total=0.0
    for x in (p.get('products') or []):
        try: total+=float(x.get('price') or 0)*int(x.get('quantity') or 1)
        except (ValueError,TypeError): pass
    return total

async def fetch_pages(client,store,path,base_payload):
    all_items=[]; offset=0
    for _ in range(20):
        payload=dict(base_payload); payload['limit']=100; payload['offset']=offset
        data=await ozon_post(client,store,path,payload)
        result=data.get('result') or {}
        items=result.get('postings') or result.get('items') or []
        all_items.extend(items)
        if len(items)<100: break
        offset+=len(items)
    return all_items

async def sync_store(store):
    now=datetime.now(timezone.utc); since=(now-timedelta(days=30)).isoformat(timespec='seconds').replace('+00:00','Z'); to=now.isoformat(timespec='seconds').replace('+00:00','Z')
    async with httpx.AsyncClient() as client:
        fbo=await fetch_pages(client,store,'/v3/posting/fbo/list',{'dir':'DESC','filter':{'since':since,'to':to},'with':{'analytics_data':True,'financial_data':True}})
        fbs=await fetch_pages(client,store,'/v4/posting/fbs/list',{'dir':'DESC','filter':{'since':since,'to':to},'with':{'analytics_data':True,'financial_data':True}})
        # Separate unfulfilled query to catch shipments needing action; merge by posting_number.
        try:
            unfulfilled=await fetch_pages(client,store,'/v4/posting/fbs/unfulfilled/list',{'dir':'DESC','filter':{'since':since,'to':to},'with':{'analytics_data':True,'financial_data':True}})
            seen={x.get('posting_number') for x in fbs}
            fbs.extend(x for x in unfulfilled if x.get('posting_number') not in seen)
        except Exception:
            # FBS main list remains useful even if the optional queue endpoint fails.
            pass
    with db() as c:
        for scheme,items in [('FBO',fbo),('FBS',fbs)]:
            for p in items:
                num=str(p.get('posting_number') or p.get('order_id') or '')
                if not num: continue
                products=p.get('products') or []
                created=p.get('in_process_at') or p.get('created_at') or ''
                updated=p.get('shipment_date') or p.get('delivering_date') or ''
                c.execute('''INSERT INTO postings(store_id,posting_number,scheme,status,created_at,updated_at,amount,currency,products_json,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(store_id,posting_number,scheme) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at,amount=excluded.amount,products_json=excluded.products_json,raw_json=excluded.raw_json''',
                  (store['id'],num,scheme,p.get('status','unknown'),created,updated,posting_amount(p),p.get('currency','RUB'),json.dumps(products,ensure_ascii=False),json.dumps(p,ensure_ascii=False)))
        stamp=datetime.now(timezone.utc).isoformat()
        c.execute('UPDATE stores SET last_sync=?,last_error=NULL WHERE id=?',(stamp,store['id']))
        c.execute('INSERT INTO sync_log(store_id,at,ok,message) VALUES(?,?,1,?)',(store['id'],stamp,f'FBO {len(fbo)}, FBS {len(fbs)}'))

async def sync_loop():
    while True:
        try:
            with db() as c: stores=[dict(r) for r in c.execute('SELECT * FROM stores WHERE active=1')]
            for s in stores:
                try: await sync_store(s)
                except Exception as e:
                    msg=str(e)[:700]; stamp=datetime.now(timezone.utc).isoformat()
                    with db() as c:
                        c.execute('UPDATE stores SET last_error=? WHERE id=?',(msg,s['id']))
                        c.execute('INSERT INTO sync_log(store_id,at,ok,message) VALUES(?,?,0,?)',(s['id'],stamp,msg))
        except Exception: pass
        await asyncio.sleep(60)

@asynccontextmanager
async def lifespan(app):
    init_db(); task=asyncio.create_task(sync_loop()); yield; task.cancel()
app=FastAPI(title='Ozon Seller Monitor',version='2.0.0',lifespan=lifespan)

@app.get('/',response_class=HTMLResponse)
def home(user=Depends(auth)):
    with open('templates/index.html',encoding='utf-8') as f:return f.read()

@app.get('/api/health')
def health(user=Depends(auth)):
    return {'ok':True,'service':'Ozon Seller Monitor','sync_interval_seconds':60}

@app.get('/api/stores')
def stores(user=Depends(auth)):
    with db() as c: rows=c.execute('SELECT id,name,active,last_sync,last_error FROM stores ORDER BY id').fetchall()
    return [dict(x) for x in rows]

@app.post('/api/stores')
def add_store(item:StoreIn,user=Depends(auth)):
    with db() as c:
        cur=c.execute('INSERT INTO stores(name,client_id,api_key_enc) VALUES(?,?,?)',(item.name,item.client_id,fernet.encrypt(item.api_key.encode()).decode()))
        return {'id':cur.lastrowid,'name':item.name,'message':'Store saved. Initial sync will run shortly.'}

@app.delete('/api/stores/{store_id}')
def delete_store(store_id:int,user=Depends(auth)):
    with db() as c:
        c.execute('DELETE FROM postings WHERE store_id=?',(store_id,)); cur=c.execute('DELETE FROM stores WHERE id=?',(store_id,))
        if cur.rowcount==0: raise HTTPException(404,'Store not found')
    return {'ok':True}

@app.post('/api/stores/{store_id}/sync')
async def manual_sync(store_id:int,user=Depends(auth)):
    with db() as c: row=c.execute('SELECT * FROM stores WHERE id=?',(store_id,)).fetchone()
    if not row: raise HTTPException(404,'Store not found')
    try: await sync_store(dict(row)); return {'ok':True}
    except Exception as e: raise HTTPException(502,str(e)[:700])

@app.get('/api/dashboard')
def dashboard(store_id:Optional[int]=None,days:int=1,user=Depends(auth)):
    days=max(1,min(days,90)); cutoff=(datetime.now(timezone.utc)-timedelta(days=days)).isoformat()
    with db() as c:
        where='created_at>=?'; args=[cutoff]
        if store_id: where+=' AND store_id=?';args.append(store_id)
        rows=[dict(r) for r in c.execute(f'SELECT * FROM postings WHERE {where}',args)]
        store_rows=[dict(r) for r in c.execute('SELECT id,name,active,last_sync,last_error FROM stores')]
    total=len(rows); sales=sum(x['amount'] or 0 for x in rows if x['status'] not in ('cancelled','canceled'))
    pending=sum(1 for x in rows if x['status'] in ('awaiting_packaging','awaiting_approve','awaiting_verification','awaiting_deliver','awaiting_packaging'))
    cancelled=sum(1 for x in rows if 'cancel' in (x['status'] or '').lower())
    by_scheme={s:{'orders':sum(1 for x in rows if x['scheme']==s),'sales':sum(x['amount'] or 0 for x in rows if x['scheme']==s and 'cancel' not in (x['status'] or '').lower())} for s in ['FBO','FBS']}
    ranking={}
    for x in rows:
        if 'cancel' in (x['status'] or '').lower():continue
        for p in json.loads(x['products_json'] or '[]'):
            key=p.get('offer_id') or p.get('sku') or p.get('name') or 'unknown'
            z=ranking.setdefault(str(key),{'sku':str(key),'name':p.get('name') or str(key),'quantity':0,'sales':0})
            z['quantity']+=int(p.get('quantity') or 1); z['sales']+=float(p.get('price') or 0)*int(p.get('quantity') or 1)
    exceptions=[]
    for x in rows:
        status=x['status'] or ''
        if 'cancel' in status.lower(): exceptions.append({'posting':x['posting_number'],'scheme':x['scheme'],'status':status,'reason':'订单已取消'})
        elif status in ('awaiting_packaging','awaiting_approve','awaiting_verification'):
            exceptions.append({'posting':x['posting_number'],'scheme':x['scheme'],'status':status,'reason':'需要关注待处理状态'})
    return {'period_days':days,'orders':total,'sales':round(sales,2),'pending':pending,'cancelled':cancelled,'by_scheme':by_scheme,'ranking':sorted(ranking.values(),key=lambda z:z['quantity'],reverse=True)[:10],'exceptions':exceptions[:50],'stores':store_rows,'last_sync':max([s['last_sync'] for s in store_rows if s['last_sync']] or [''])}

@app.get('/api/orders')
def order_list(store_id:Optional[int]=None,scheme:str='ALL',status:str='ALL',q:str='',limit:int=200,user=Depends(auth)):
    sql='SELECT p.*,s.name AS store_name FROM postings p JOIN stores s ON s.id=p.store_id WHERE 1=1';args=[]
    if store_id:sql+=' AND p.store_id=?';args.append(store_id)
    if scheme in ('FBO','FBS'):sql+=' AND p.scheme=?';args.append(scheme)
    if status!='ALL':sql+=' AND p.status=?';args.append(status)
    if q:sql+=' AND (p.posting_number LIKE ? OR p.products_json LIKE ?)';args.extend([f'%{q}%',f'%{q}%'])
    sql+=' ORDER BY p.created_at DESC LIMIT ?';args.append(max(1,min(limit,1000)))
    with db() as c: rows=[dict(r) for r in c.execute(sql,args)]
    for r in rows:r['products']=json.loads(r.pop('products_json') or '[]');r.pop('raw_json',None)
    return rows

@app.get('/api/statuses')
def statuses(user=Depends(auth)):
    with db() as c: return [r[0] for r in c.execute('SELECT DISTINCT status FROM postings ORDER BY status') if r[0]]

@app.get('/api/logs')
def logs(user=Depends(auth)):
    with db() as c:return [dict(r) for r in c.execute('SELECT l.*,s.name store_name FROM sync_log l LEFT JOIN stores s ON s.id=l.store_id ORDER BY l.id DESC LIMIT 50')]
