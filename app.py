"""
Emergency Blood Donor Matcher
Run:  pip install flask  &&  python app.py   ->  http://127.0.0.1:5000
"""
import math
import sqlite3
from datetime import date, datetime, timedelta

from flask import Flask, g, jsonify, render_template_string, request

app = Flask(__name__)
DB = "blood.db"

# Red cell compatibility: recipient -> blood types they can RECEIVE from
CAN_RECEIVE_FROM = {
    "O-":  ["O-"],
    "O+":  ["O-", "O+"],
    "A-":  ["O-", "A-"],
    "A+":  ["O-", "O+", "A-", "A+"],
    "B-":  ["O-", "B-"],
    "B+":  ["O-", "O+", "B-", "B+"],
    "AB-": ["O-", "A-", "B-", "AB-"],
    "AB+": ["O-", "O+", "A-", "A+", "B-", "B+", "AB-", "AB+"],
}
BLOOD_TYPES = list(CAN_RECEIVE_FROM)
DONATION_GAP_DAYS = 90  # minimum days between whole-blood donations


# ---------------- Database ----------------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db:
        db.close()


def init_db():
    db = sqlite3.connect(DB)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS donors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            blood_type TEXT NOT NULL,
            city TEXT NOT NULL,
            lat REAL, lon REAL,
            last_donation TEXT,
            available INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_name TEXT NOT NULL,
            contact_phone TEXT NOT NULL,
            blood_type TEXT NOT NULL,
            units INTEGER NOT NULL DEFAULT 1,
            hospital TEXT,
            city TEXT NOT NULL,
            lat REAL, lon REAL,
            urgency TEXT NOT NULL DEFAULT 'critical',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_donors_type ON donors(blood_type, city);
        """
    )
    db.commit()
    db.close()


# ---------------- Matching logic ----------------
def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def is_eligible(last_donation):
    if not last_donation:
        return True
    try:
        last = datetime.strptime(last_donation, "%Y-%m-%d").date()
    except ValueError:
        return True
    return date.today() - last >= timedelta(days=DONATION_GAP_DAYS)


def find_matches(blood_type, city, lat=None, lon=None, limit=50):
    """Rank compatible, eligible, available donors.
    Score: exact blood-type match (+50), same city (+30),
    distance bonus (up to +20) when coordinates exist."""
    compatible = CAN_RECEIVE_FROM[blood_type]
    marks = ",".join("?" * len(compatible))
    rows = get_db().execute(
        f"SELECT * FROM donors WHERE available=1 AND blood_type IN ({marks})",
        compatible,
    ).fetchall()

    results = []
    for d in rows:
        if not is_eligible(d["last_donation"]):
            continue
        score = 0
        exact = d["blood_type"] == blood_type
        score += 50 if exact else 0
        same_city = d["city"].strip().lower() == city.strip().lower()
        score += 30 if same_city else 0
        dist = None
        if None not in (lat, lon, d["lat"], d["lon"]):
            dist = round(haversine_km(lat, lon, d["lat"], d["lon"]), 1)
            score += max(0, 20 - dist / 5)  # lose 1 point per 5 km
        results.append(
            {
                "id": d["id"],
                "name": d["name"],
                "phone": d["phone"],
                "blood_type": d["blood_type"],
                "city": d["city"],
                "distance_km": dist,
                "exact_match": exact,
                "score": round(score, 1),
            }
        )
    results.sort(key=lambda x: (-x["score"], x["distance_km"] if x["distance_km"] is not None else 1e9))
    return results[:limit]


# ---------------- API ----------------
def _float(v):
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


@app.post("/api/donors")
def add_donor():
    d = request.get_json(force=True)
    for f in ("name", "phone", "blood_type", "city"):
        if not str(d.get(f, "")).strip():
            return jsonify(error=f"{f} is required"), 400
    if d["blood_type"] not in BLOOD_TYPES:
        return jsonify(error="Invalid blood type"), 400
    db = get_db()
    db.execute(
        "INSERT INTO donors (name, phone, blood_type, city, lat, lon, last_donation, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            d["name"].strip(), d["phone"].strip(), d["blood_type"], d["city"].strip(),
            _float(d.get("lat")), _float(d.get("lon")),
            d.get("last_donation") or None, datetime.utcnow().isoformat(),
        ),
    )
    db.commit()
    return jsonify(message="Thank you! You are registered as a donor."), 201


@app.post("/api/requests")
def add_request():
    d = request.get_json(force=True)
    for f in ("patient_name", "contact_phone", "blood_type", "city"):
        if not str(d.get(f, "")).strip():
            return jsonify(error=f"{f} is required"), 400
    if d["blood_type"] not in BLOOD_TYPES:
        return jsonify(error="Invalid blood type"), 400
    lat, lon = _float(d.get("lat")), _float(d.get("lon"))
    db = get_db()
    db.execute(
        "INSERT INTO requests (patient_name, contact_phone, blood_type, units, hospital, city, lat, lon, urgency, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            d["patient_name"].strip(), d["contact_phone"].strip(), d["blood_type"],
            int(d.get("units") or 1), d.get("hospital", "").strip(), d["city"].strip(),
            lat, lon, d.get("urgency", "critical"), datetime.utcnow().isoformat(),
        ),
    )
    db.commit()
    matches = find_matches(d["blood_type"], d["city"], lat, lon)
    return jsonify(matches=matches, count=len(matches)), 201


@app.get("/api/stats")
def stats():
    db = get_db()
    rows = db.execute("SELECT blood_type, COUNT(*) c FROM donors WHERE available=1 GROUP BY blood_type").fetchall()
    return jsonify({r["blood_type"]: r["c"] for r in rows})


# ---------------- Frontend ----------------
PAGE = """
<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>BloodLink – Emergency Donor Match</title>
<style>
 :root{--red:#c62828;--bg:#fafafa;--card:#fff;--text:#222;--muted:#666;--line:#ddd}
 @media (prefers-color-scheme:dark){:root{--bg:#161616;--card:#222;--text:#eee;--muted:#aaa;--line:#444}}
 *{box-sizing:border-box} body{font-family:system-ui,sans-serif;margin:0;background:var(--bg);color:var(--text)}
 header{background:var(--red);color:#fff;padding:16px;text-align:center}
 header h1{margin:0;font-size:1.4rem} header p{margin:4px 0 0;opacity:.9;font-size:.9rem}
 main{max-width:640px;margin:auto;padding:12px}
 .tabs{display:flex;gap:8px;margin:12px 0}
 .tabs button{flex:1;padding:12px;border:1px solid var(--line);background:var(--card);color:var(--text);border-radius:8px;font-weight:600;cursor:pointer}
 .tabs button.on{background:var(--red);color:#fff;border-color:var(--red)}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:12px}
 label{display:block;font-size:.85rem;color:var(--muted);margin:10px 0 4px}
 input,select{width:100%;padding:10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--text);font-size:1rem}
 .row{display:flex;gap:8px}.row>*{flex:1}
 .go{width:100%;margin-top:16px;padding:14px;background:var(--red);color:#fff;border:0;border-radius:8px;font-size:1rem;font-weight:700;cursor:pointer}
 .ghost{background:none;border:1px solid var(--line);color:var(--text);padding:8px;border-radius:6px;margin-top:8px;cursor:pointer;width:100%}
 .match{display:flex;justify-content:space-between;align-items:center;gap:8px}
 .badge{background:var(--red);color:#fff;border-radius:6px;padding:4px 10px;font-weight:700}
 .tag{font-size:.75rem;color:#2e7d32;font-weight:600}
 .call{background:#2e7d32;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none;font-weight:600}
 .msg{padding:10px;border-radius:6px;margin-top:12px;background:#e8f5e9;color:#1b5e20}
 .err{background:#ffebee;color:#b71c1c} .hide{display:none} small{color:var(--muted)}
</style></head><body>
<header><h1>🩸 BloodLink</h1><p>Find compatible blood donors fast</p></header>
<main>
 <div class="tabs">
  <button id="t1" class="on" onclick="tab(1)">I need blood</button>
  <button id="t2" onclick="tab(2)">I want to donate</button>
 </div>

 <section id="p1" class="card">
  <label>Patient name</label><input id="r_name">
  <label>Contact phone</label><input id="r_phone" type="tel">
  <div class="row">
   <div><label>Blood type needed</label><select id="r_bt">{% for b in types %}<option>{{b}}</option>{% endfor %}</select></div>
   <div><label>Units</label><input id="r_units" type="number" min="1" value="1"></div>
  </div>
  <label>Hospital</label><input id="r_hosp">
  <label>City</label><input id="r_city">
  <button class="ghost" onclick="geo('r')">📍 Use my location (better ranking)</button>
  <small id="r_geo"></small>
  <button class="go" onclick="request_blood()">Find donors now</button>
  <div id="r_msg"></div>
 </section>

 <section id="p2" class="card hide">
  <label>Full name</label><input id="d_name">
  <label>Phone</label><input id="d_phone" type="tel">
  <div class="row">
   <div><label>Blood type</label><select id="d_bt">{% for b in types %}<option>{{b}}</option>{% endfor %}</select></div>
   <div><label>City</label><input id="d_city"></div>
  </div>
  <label>Last donation date (optional)</label><input id="d_last" type="date">
  <button class="ghost" onclick="geo('d')">📍 Add my location</button>
  <small id="d_geo"></small>
  <button class="go" onclick="register()">Register as donor</button>
  <div id="d_msg"></div>
 </section>

 <div id="results"></div>
</main>
<script>
const loc={r:{},d:{}};
function tab(n){p1.classList.toggle('hide',n!=1);p2.classList.toggle('hide',n!=2);
 t1.classList.toggle('on',n==1);t2.classList.toggle('on',n==2);results.innerHTML=''}
function geo(k){navigator.geolocation?.getCurrentPosition(p=>{loc[k]={lat:p.coords.latitude,lon:p.coords.longitude};
 document.getElementById(k+'_geo').textContent='Location captured ✓'},()=>{document.getElementById(k+'_geo').textContent='Location unavailable'})}
function show(id,text,bad){document.getElementById(id).innerHTML=`<div class="msg ${bad?'err':''}"></div>`;
 document.querySelector('#'+id+' .msg').textContent=text}
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 return {ok:r.ok,data:await r.json()}}
async function register(){
 const {ok,data}=await post('/api/donors',{name:d_name.value,phone:d_phone.value,blood_type:d_bt.value,
  city:d_city.value,last_donation:d_last.value,...loc.d});
 show('d_msg',ok?data.message:data.error,!ok)}
async function request_blood(){
 const {ok,data}=await post('/api/requests',{patient_name:r_name.value,contact_phone:r_phone.value,
  blood_type:r_bt.value,units:r_units.value,hospital:r_hosp.value,city:r_city.value,...loc.r});
 if(!ok){show('r_msg',data.error,true);return}
 r_msg.innerHTML='';
 const box=document.getElementById('results');
 if(!data.count){box.innerHTML='<div class="card">No matching donors yet. Please contact your nearest blood bank.</div>';return}
 box.innerHTML=`<h3>${data.count} potential donor(s)</h3>`;
 data.matches.forEach(m=>{const c=document.createElement('div');c.className='card match';
  const info=document.createElement('div');
  const n=document.createElement('strong');n.textContent=m.name;
  const s=document.createElement('div');s.innerHTML='<small></small>';
  s.firstChild.textContent=m.city+(m.distance_km!=null?` · ${m.distance_km} km`:'');
  const t=document.createElement('div');t.className='tag';t.textContent=m.exact_match?'Exact type match':'Compatible type';
  info.append(n,s,t);
  const b=document.createElement('span');b.className='badge';b.textContent=m.blood_type;
  const a=document.createElement('a');a.className='call';a.href='tel:'+m.phone.replace(/[^+\\d]/g,'');a.textContent='Call';
  c.append(info,b,a);box.append(c)})}
</script></body></html>
"""


@app.get("/")
def index():
    return render_template_string(PAGE, types=BLOOD_TYPES)


init_db()  # runs on import so gunicorn also creates the tables

if __name__ == "__main__":
    app.run(debug=True)
