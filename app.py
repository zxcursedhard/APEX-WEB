import os, json, math, time, sqlite3, hashlib, logging, threading, secrets, urllib.request, urllib.parse
from pathlib import Path
from datetime import datetime, timezone
from flask import Flask, request, jsonify, redirect, session, render_template_string

logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(message)s")
log=logging.getLogger("apex-winline")
app=Flask(__name__); app.secret_key=os.getenv("SESSION_SECRET") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE="Lax")
DB=os.getenv("DB_PATH","/data/apex-winline.sqlite3")
FEED=os.getenv("ODDS_FEED_URL","").strip(); FEED_TOKEN=os.getenv("ODDS_API_TOKEN","")
ODDS_FILE=os.getenv("ODDS_FILE","/data/odds.json")
BOT=os.getenv("TELEGRAM_BOT_TOKEN",""); CHAT=os.getenv("TELEGRAM_CHAT_ID","").strip()
ALLOWED={x.strip() for x in os.getenv("TELEGRAM_ALLOWED_USER_IDS","").split(",") if x.strip()}
PASSWORD=os.getenv("PANEL_PASSWORD",""); MIN_EV=float(os.getenv("MIN_EV","0.03")); MIN_EDGE=float(os.getenv("MIN_EDGE","0.02"))
INTERVAL=max(30,int(os.getenv("SCAN_INTERVAL","90"))); TIMEOUT=max(3,int(os.getenv("REQUEST_TIMEOUT","15")))
lock=threading.RLock(); scan_lock=threading.Lock(); boot_lock=threading.Lock(); booted=False; tg_offset=0

PAGE=r"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#090c11"><title>APEX AI · WINLINE</title><style>
:root{color-scheme:dark;--bg:#090c11;--p:#121b25;--line:#253342;--muted:#8795a4;--txt:#edf4f8;--green:#00e89a}*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 12% -10%,#12332e,transparent 36%),var(--bg);color:var(--txt);font:14px Inter,system-ui,sans-serif}.wrap{max-width:1160px;margin:auto;padding:22px 16px}.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:30px}.brand{font-weight:850;letter-spacing:.14em}.brand small{display:block;color:var(--muted);font-size:10px;margin-top:4px}.badge{border:1px solid var(--line);border-radius:20px;padding:8px 11px;color:var(--muted);font-size:11px}h1{font-size:clamp(25px,5vw,36px);letter-spacing:-.04em;margin:0 0 8px}.sub{color:var(--muted);line-height:1.55;margin:0 0 22px}.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}.card{background:linear-gradient(145deg,#15202a,#0f151d);border:1px solid var(--line);border-radius:15px;padding:16px}.k{font-size:10px;color:var(--muted);letter-spacing:.12em;text-transform:uppercase}.v{font-size:27px;font-weight:800;margin-top:8px}.green{color:var(--green)}.toolbar{display:flex;align-items:center;gap:12px;margin:17px 0}.btn{background:#0d2b22;color:var(--green);border:1px solid #23664f;border-radius:10px;padding:11px 15px;font-weight:700}.tablebox{border:1px solid var(--line);border-radius:15px;overflow:hidden;background:#0e151d}.head{padding:15px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between}.scroll{overflow:auto}table{width:100%;border-collapse:collapse;min-width:720px}th,td{text-align:left;padding:13px;border-bottom:1px solid #1e2b37}th{font-size:10px;color:var(--muted);letter-spacing:.1em}td{font-size:12px}.pill{color:var(--green);border:1px solid #24654f;border-radius:6px;padding:4px 7px}.muted{color:var(--muted)}.empty{text-align:center;padding:32px;color:var(--muted)}.foot{font-size:11px;color:var(--muted);line-height:1.6;margin-top:18px}@media(max-width:700px){.wrap{padding:15px 11px}.stats{grid-template-columns:repeat(2,1fr);gap:8px}.card{padding:13px}.v{font-size:23px}}</style></head><body><main class="wrap"><header class="top"><div class="brand">APEX AI<small>WINLINE VALUE SCANNER</small></div><div class="badge" id="state">CONNECTING</div></header><h1>Аналитика коэффициентов</h1><p class="sub">Поиск value-возможностей по независимой оценке вероятностей. Сигналы не гарантируют выигрыш.</p><section class="stats"><div class="card"><div class="k">Сигналов</div><div class="v" id="total">—</div></div><div class="card"><div class="k">Доставлено</div><div class="v green" id="sent">—</div></div><div class="card"><div class="k">Средний EV</div><div class="v" id="avg">—</div></div><div class="card"><div class="k">Порог EV</div><div class="v" id="threshold">—</div></div></section><div class="toolbar"><button class="btn" id="scan">Проверить сейчас</button><span class="muted" id="updated">Ожидание…</span></div><section class="tablebox"><div class="head"><b>Последние сигналы</b><span class="muted" id="count">0</span></div><div class="scroll"><table><thead><tr><th>Матч</th><th>Рынок / исход</th><th>Коэф.</th><th>Модель</th><th>EV</th><th>Edge</th><th>Статус</th></tr></thead><tbody id="rows"><tr><td colspan="7" class="empty">Загрузка…</td></tr></tbody></table></div></section><p class="foot">EV = P(model) × odds − 1. Вероятности модели должны быть независимы от анализируемых коэффициентов. Проект не размещает ставки. Нужны калибровка, исторический backtest и проверка на отложенных данных.</p></main><script>
const $=x=>document.getElementById(x),pct=x=>(100*Number(x||0)).toFixed(1)+'%';function esc(x){return String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function refresh(){try{let r=await fetch('/api/dashboard');if(r.status===401){location.href='/login';return}let d=await r.json();$('state').textContent=d.feed?'MONITORING':'NO FEED';$('total').textContent=d.total;$('sent').textContent=d.sent;$('avg').textContent=pct(d.avg);$('threshold').textContent=pct(d.min_ev);$('updated').textContent='Последняя проверка: '+(d.last_scan||'нет');$('count').textContent=d.rows.length+' записей';$('rows').innerHTML=d.rows.length?d.rows.map(s=>'<tr><td><b>'+esc(s.event_name)+'</b><br><span class="muted">'+esc(s.league||s.sport)+'</span></td><td>'+esc(s.market)+'<br><span class="muted">'+esc(s.selection)+'</span></td><td>'+Number(s.odds).toFixed(2)+'</td><td>'+pct(s.prob)+'</td><td class="green">'+pct(s.ev)+'</td><td>'+pct(s.edge)+'</td><td><span class="pill">'+esc(s.status)+'</span></td></tr>').join(''):'<tr><td colspan="7" class="empty">Сигналов нет. Проверь источник и независимые вероятности.</td></tr>'}catch(e){$('state').textContent='CONNECTION ERROR'}}$('scan').onclick=async()=>{let b=$('scan');b.disabled=true;b.textContent='Сканирую…';try{await fetch('/api/scan',{method:'POST'});await refresh()}finally{b.disabled=false;b.textContent='Проверить сейчас'}};refresh();setInterval(refresh,15000)
</script></body></html>"""
LOGIN=r"""<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>APEX Login</title><style>body{background:#090c11;color:#edf4f8;font:14px system-ui;display:grid;place-items:center;min-height:100vh;margin:0}.box{width:min(360px,90%);padding:24px;border:1px solid #253342;border-radius:16px;background:#121b25}input,button{width:100%;padding:13px;margin-top:12px;border-radius:9px}input{background:#090c11;border:1px solid #253342;color:white}button{background:#0d2b22;border:1px solid #23664f;color:#00e89a;font-weight:700}.err{color:#ff6677}</style><div class="box"><h2>APEX AI · WINLINE</h2><p>Вход в панель</p><form method="post"><input name="password" type="password" placeholder="Пароль" required><button>ВОЙТИ</button></form>{% if error %}<p class="err">{{error}}</p>{% endif %}</div></html>"""

def connect():
    Path(DB).parent.mkdir(parents=True,exist_ok=True); c=sqlite3.connect(DB,timeout=20); c.row_factory=sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS signals(id INTEGER PRIMARY KEY,signal_key TEXT UNIQUE,event_id TEXT,event_name TEXT,sport TEXT,league TEXT,market TEXT,selection TEXT,odds REAL,prob REAL,market_prob REAL,ev REAL,edge REAL,model_source TEXT,model_version TEXT,status TEXT,created_at TEXT,sent_at TEXT,error TEXT)""")
    c.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT)"); c.commit(); return c

def get_setting(k,default=""):
    with lock:
        c=connect(); r=c.execute("SELECT value FROM settings WHERE key=?",(k,)).fetchone(); c.close(); return r["value"] if r else default

def set_setting(k,v):
    with lock:
        c=connect(); c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(k,str(v))); c.commit(); c.close()

def fetch_feed():
    if FEED:
        h={"Accept":"application/json","User-Agent":"APEX-WINLINE/1.0"}
        if FEED_TOKEN:h["Authorization"]="Bearer "+FEED_TOKEN
        req=urllib.request.Request(FEED,headers=h)
        with urllib.request.urlopen(req,timeout=TIMEOUT) as r: raw=r.read(12*1024*1024+1)
        if len(raw)>12*1024*1024: raise ValueError("JSON feed exceeds 12 MiB")
        return json.loads(raw.decode())
    p=Path(ODDS_FILE)
    if p.exists():return json.loads(p.read_text(encoding="utf-8"))
    raise RuntimeError("No odds source: set ODDS_FEED_URL or provide ODDS_FILE")

def analyse(payload):
    if not isinstance(payload,dict) or not isinstance(payload.get("events"),list):raise ValueError("Expected object with events[]")
    found=[]
    for e in payload["events"]:
        if not isinstance(e,dict):continue
        eid=str(e.get("event_id") or e.get("id") or "").strip()
        if not eid:continue
        name=str(e.get("event_name") or (str(e.get("home",""))+" — "+str(e.get("away",""))).strip(" —") or eid)
        for m in e.get("markets",[]):
            if not isinstance(m,dict):continue
            valid=[]
            for o in m.get("outcomes",[]):
                try:odds=float(o["odds"]);p=float(o["model_probability"])
                except (KeyError,TypeError,ValueError):continue
                if math.isfinite(odds) and math.isfinite(p) and odds>1 and 0<p<1:valid.append((o,odds,p))
            total=sum(1/x[1] for x in valid)
            if total<=0:continue
            for o,odds,p in valid:
                mp=(1/odds)/total;ev=p*odds-1;edge=p-mp
                source=str(o.get("model_source") or e.get("model_source") or payload.get("model_source") or "")
                version=str(o.get("model_version") or payload.get("model_version") or "")
                selection=str(o.get("selection") or o.get("name") or "").strip()
                if not source or not selection or ev<MIN_EV or edge<MIN_EDGE:continue
                market=str(m.get("market") or m.get("name") or "Market")
                key="|".join((eid,market,selection,f"{odds:.3f}",version))
                found.append(dict(key=hashlib.sha256(key.encode()).hexdigest(),event_id=eid,event_name=name,sport=str(e.get("sport","")),league=str(e.get("league","")),market=market,selection=selection,odds=odds,prob=p,market_prob=mp,ev=ev,edge=edge,source=source,version=version))
    return sorted(found,key=lambda x:(x["ev"],x["edge"]),reverse=True)

def tg(method,data):
    if not BOT:raise RuntimeError("TELEGRAM_BOT_TOKEN missing")
    req=urllib.request.Request("https://api.telegram.org/bot"+BOT+"/"+method,data=urllib.parse.urlencode(data).encode())
    with urllib.request.urlopen(req,timeout=TIMEOUT+10) as r:result=json.loads(r.read(1024*1024).decode())
    if not result.get("ok"):raise RuntimeError(result.get("description","Telegram API error"))
    return result.get("result")

def notify(s,sid):
    chat=get_setting("telegram_chat_id",CHAT)
    if not BOT or not chat:
        status="preview";err="Telegram is not configured"
    else:
        msg=("📊 APEX AI · VALUE SIGNAL\n\n"+s["event_name"]+"\n"+(s["league"] or s["sport"])+"\n"+s["market"]+" — "+s["selection"]+"\n\n"+
        "Коэффициент: %.2f\nМодель: %.1f%%\nРынок no-vig: %.1f%%\nEV: %+.2f%%\nEdge: %+.2f%%\nМодель: %s %s\n\n⚠️ Не гарантия исхода. Автоматические ставки отключены."
        %(s["odds"],s["prob"]*100,s["market_prob"]*100,s["ev"]*100,s["edge"]*100,s["source"],s["version"]))
        try:tg("sendMessage",{"chat_id":chat,"text":msg});status="sent";err=""
        except Exception as ex:log.exception("Telegram send failed");status="failed";err=str(ex)[:400]
    with lock:
        c=connect();c.execute("UPDATE signals SET status=?,sent_at=?,error=? WHERE id=?",(status,datetime.now(timezone.utc).isoformat() if status=="sent" else None,err,sid));c.commit();c.close()

def scan():
    if not scan_lock.acquire(False):return {"ok":False,"error":"scan already running"}
    try:
        signals=analyse(fetch_feed());n=0
        for s in signals:
            with lock:
                c=connect();c.execute("""INSERT OR IGNORE INTO signals(signal_key,event_id,event_name,sport,league,market,selection,odds,prob,market_prob,ev,edge,model_source,model_version,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (s["key"],s["event_id"],s["event_name"],s["sport"],s["league"],s["market"],s["selection"],s["odds"],s["prob"],s["market_prob"],s["ev"],s["edge"],s["source"],s["version"],"pending",datetime.now(timezone.utc).isoformat()))
                row=c.execute("SELECT id,status FROM signals WHERE signal_key=?",(s["key"],)).fetchone();c.commit();c.close()
            if row and row["status"] in ("pending","failed"):notify(s,row["id"]);n+=1
        set_setting("last_scan",datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"));set_setting("last_count",len(signals))
        return {"ok":True,"signals":len(signals),"processed":n}
    except Exception as ex:log.exception("Scan failed");set_setting("last_error",str(ex)[:400]);return {"ok":False,"error":str(ex)}
    finally:scan_lock.release()

def telegram_loop():
    global tg_offset
    while True:
        try:
            if not BOT:time.sleep(20);continue
            updates=tg("getUpdates",{"offset":tg_offset,"timeout":20,"allowed_updates":'["message"]'})
            for u in updates or []:
                tg_offset=max(tg_offset,int(u.get("update_id",0))+1);m=u.get("message") or {};chat=m.get("chat") or {};sender=m.get("from") or {}
                cid=str(chat.get("id",""));uid=str(sender.get("id",""))
                if chat.get("type")!="private" or (ALLOWED and uid not in ALLOWED):continue
                saved=get_setting("telegram_chat_id",CHAT)
                if not saved and ALLOWED and uid in ALLOWED:set_setting("telegram_chat_id",cid);saved=cid
                if not saved or saved!=cid:continue
                cmd=(m.get("text") or "").split()[0].lower() if m.get("text") else ""
                if cmd in ("/start","/help"):reply="APEX WINLINE подключён. Value-сигналы будут приходить сюда."
                elif cmd=="/status":reply="Порог EV %.1f%%, edge %.1f%%, интервал %s сек."%(MIN_EV*100,MIN_EDGE*100,INTERVAL)
                elif cmd=="/scan":
                    r=scan();reply=("Сканирование завершено: %s сигналов"%r.get("signals")) if r["ok"] else r["error"]
                else:continue
                tg("sendMessage",{"chat_id":cid,"text":reply})
        except Exception:log.exception("Telegram polling failed");time.sleep(5)

def scheduler():
    while True:scan();time.sleep(INTERVAL)

def boot():
    global booted
    with boot_lock:
        if booted:return
        booted=True;connect().close()
        if os.getenv("DISABLE_BACKGROUND","0")!="1":
            threading.Thread(target=scheduler,daemon=True,name="odds-scanner").start()
            if BOT:threading.Thread(target=telegram_loop,daemon=True,name="telegram-poller").start()

@app.before_request
def startup():boot()

def auth():return bool(session.get("auth"))
@app.get("/health")
def health():return jsonify(ok=True,service="apex-winline",feed=bool(FEED or Path(ODDS_FILE).exists()))
@app.route("/login",methods=["GET","POST"])
def login():
    if request.method=="POST":
        if PASSWORD and secrets.compare_digest(request.form.get("password",""),PASSWORD):session["auth"]=True;return redirect("/")
        return render_template_string(LOGIN,error="Неверный пароль")
    return redirect("/") if auth() else render_template_string(LOGIN,error="")
@app.get("/logout")
def logout():session.clear();return redirect("/login")
@app.get("/")
def home():return PAGE if auth() else redirect("/login")
@app.get("/api/dashboard")
def dashboard():
    if not auth():return jsonify(error="unauthorized"),401
    with lock:
        c=connect();rows=c.execute("SELECT event_name,sport,league,market,selection,odds,prob,ev,edge,status FROM signals ORDER BY id DESC LIMIT 100").fetchall()
        total=c.execute("SELECT COUNT(*) FROM signals").fetchone()[0];sent=c.execute("SELECT COUNT(*) FROM signals WHERE status='sent'").fetchone()[0];avg=c.execute("SELECT AVG(ev) FROM signals").fetchone()[0] or 0;c.close()
    return jsonify(total=total,sent=sent,avg=avg,min_ev=MIN_EV,feed=bool(FEED or Path(ODDS_FILE).exists()),last_scan=get_setting("last_scan"),rows=[dict(x) for x in rows])
@app.post("/api/scan")
def api_scan():
    if not auth():return jsonify(error="unauthorized"),401
    return jsonify(scan())
if __name__=="__main__":boot();app.run(host="0.0.0.0",port=int(os.getenv("PORT","5000")),threaded=True)
