#!/usr/bin/env python3
"""GlobaleSIM Voice — customer accounts, minutes, safety limits and provisioning API.

One file, Python standard library only. Used two ways:
  * AGI from Asterisk:   gs-agi.py out|in|charge ...   (decides if a call may happen, charges minutes)
  * HTTPS API (behind Caddy): python3 gsvoice.py api   (the website/app create customers, buy numbers, add minutes)

Data: SQLite at /var/lib/gsvoice/gsvoice.db.  Config: /etc/gsvoice/gsvoice.json.
Customer SIP logins are written to /etc/asterisk/pjsip_customers.conf (suspended customers are left out).
"""
import datetime as dt, glob, hmac, json, math, os, random, re, secrets, socket, sqlite3, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONF_PATH = os.environ.get("GSVOICE_CONF", "/etc/gsvoice/gsvoice.json")
DEFAULTS = {
    "db": "/var/lib/gsvoice/gsvoice.db",
    "pjsip_customers": "/etc/asterisk/pjsip_customers.conf",
    "api_listen": "127.0.0.1", "api_port": 8090, "api_token": "",
    "sip_domain": "voice.globalesim.tel",
    "company_did": "", "test_user": "",
    "telnyx_api_key": "", "telnyx_connection_id": "", "telnyx_api_base": "https://api.telnyx.com/v2",
    # second carrier (Sinch Elastic SIP Trunk): numbers can also be bought there; sinch_host = the trunk address
    "sinch_project_id": "", "sinch_key_id": "", "sinch_key_secret": "", "sinch_host": "", "sinch_trunk_id": "",
    "backup_ep": "", "backup_did": "",
    # VoIP.ms numbers for customers (API: account email + API password; numbers route to the backup sub account)
    "voipms_api_user": "", "voipms_api_pass": "", "voipms_account": "", "voipms_server": "sanjose1.voip.ms",
    "voipms_sell": False,      # offer/buy VoIP.ms numbers for customers (voice only — texting stays on Telnyx numbers)   # registration backup carrier (installer: VoIP.ms) — endpoint name and its own test number
    "sinch_sell": False,       # offer/buy Sinch numbers for customers (off: Sinch trunk is trial-only — keep it as backup only)
    "plans": {"num300": {"name": "GlobaleSIM Number 300", "minutes": 300}, "num1000": {"name": "GlobaleSIM Number 1000", "minutes": 1000},
              "biz_ext": {"name": "GlobaleSIM Business extension", "minutes": 1000},
              "biz_num": {"name": "GlobaleSIM Business Number", "minutes": 300},
              # GlobaleSIM Mobile wireless plans (number + minutes; the data eSIM is handled by app.php)
              "wl3": {"name": "GlobaleSIM Mobile Basic", "minutes": 500}, "wl5": {"name": "GlobaleSIM Mobile Standard", "minutes": 1500},
              "wl15": {"name": "GlobaleSIM Mobile Plus", "minutes": 2000},
              # GlobaleSIM Free: app-to-app calls and chat only (no phone number, no carrier minutes)
              "free": {"name": "GlobaleSIM Free", "minutes": 0}},
    # GlobaleSIM Free limits (spam protection)
    "free_limits": {"msgs_per_day": 400, "media_mb": 8, "contacts_per_day": 40, "calls_per_hour": 30},
    # business lines: busier than personal lines, still capped (per extension)
    "limits_biz": {"new_calls_per_10min": 20, "calls_per_day": 300, "robocall_calls": 40, "robocall_short_calls": 30},
    # where voicemail / alerts are reported (app.php?api=voice_hook), with a shared secret
    "notify_url": "", "notify_token": "",
    "data_dir": "/var/lib/gsvoice", "tts_cmd": "espeak-ng",
    # natural voices (Piper, runs on this server); the installer downloads the models into piper_dir/voices
    "piper_dir": "/opt/piper",
    # premium voices (Google Cloud Text-to-Speech, Chirp 3 HD). Empty = only the free voices above
    "google_tts_key": "",
    # carrier watch: a test call to a spare Telnyx number (never answered = free). "loop": sent out through Telnyx itself
    # (one carrier is enough); false = through the backup carrier (VoIP.ms / Sinch) and back. Runs every "every_min" minutes;
    # after a failed test it re-tests every "retry_min" minutes. "fails_to_alert" misses in a row = outage alert.
    # Blank numbers = picked automatically. "from_did" = caller ID for the loop test (blank: another of our Telnyx numbers).
    "watch": {"enabled": True, "telnyx_did": "", "sinch_did": "", "fails_to_alert": 2, "every_min": 120, "retry_min": 5,
              "loop": True, "from_did": ""},
    # Master shutoff for outgoing calls (all lines together). Tripping it pauses outgoing calls only and emails you.
    # Telnyx list prices (USD), used for cost estimates in the admin panel
    "rates": {"in": 0.0032, "out": 0.005, "number": 1.0, "e911": 1.5, "channel_tiers": [[10, 12.0], [40, 11.0], [200, 9.0], [1000000, 8.0]]},
    # a number taken off a line goes to our pool (no new Telnyx charge) and rests this many days before a new customer gets it
    "pool_rest_days": 30,
    "guard": {"out_minutes_hour": 900, "out_minutes_day": 6000, "out_calls_10min": 150, "concurrent": 40, "new_lines_day": 25},
    "low_balance": 20,                 # email when the Telnyx balance drops below this (USD)
    "alert_kinds": ["auto_suspend", "guard_trip", "e911_failed", "release_failed", "low_balance", "line_flood", "backup_failed",
                    "carrier_unregistered", "carrier_registered"],
    "topup_minutes": 300,
    # second numbers in other countries (an add-on to a line): calls to that number ring the line; calls from the line to that
    # country are allowed (international calling stays off otherwise) up to max_minutes a month, and show that number
    "intl": {"MX": {"code": "52", "digits": 10, "max_minutes": 300}},
    "limits": {"new_calls_per_10min": 5, "calls_per_day": 100, "new_account_days": 7, "new_account_minutes": 100, "heavy_day_minutes": 300,
               "robocall_window_min": 30, "robocall_calls": 8, "robocall_short_sec": 15, "robocall_short_calls": 6},
    "reload_cmd": ["asterisk", "-rx", "module reload res_pjsip.so"],
    # receive-only texting: Telnyx → webhook /api/sms/in/<sms_hook_token> → Asterisk (AMI MessageSend) → the app
    "sms_hook_token": "", "messaging_profile_id": "",
    # two-way texting (business lines whose company has texting switched on — needs an approved 10DLC campaign at Telnyx)
    "sms_limits": {"per_day": 300, "per_min": 20}, "mms_max_bytes": 2000000,
    # texts included each month per company (sent texts; a picture message counts as sms_mms_weight); packs add more.
    # Complimentary / invoiced / free companies have no monthly cap (the per-number limits above still apply).
    "sms_included": 1000, "sms_mms_weight": 3,
    "ami_host": "127.0.0.1", "ami_port": 5038, "ami_user": "gsvoice", "ami_secret": "",
}

def conf():
    c = json.loads(json.dumps(DEFAULTS))
    try:
        with open(CONF_PATH) as f: user = json.load(f)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(c.get(k), dict): c[k].update(v)
            else: c[k] = v
    except FileNotFoundError: pass
    return c

C = conf()
_lock = threading.RLock()   # re-entrant: the admin "check for new numbers" runs inside an API request

def now(): return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
def iso(t): return t.strftime("%Y-%m-%d %H:%M:%S")
def digits(s): return re.sub(r"\D", "", s or "")

def db():
    os.makedirs(os.path.dirname(C["db"]), exist_ok=True)
    con = sqlite3.connect(C["db"], timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript("""
    CREATE TABLE IF NOT EXISTS customers (
        sip_user TEXT PRIMARY KEY, sip_pass TEXT NOT NULL, email TEXT NOT NULL, did TEXT, number_id TEXT,
        plan TEXT NOT NULL, period_anchor TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL, note TEXT);
    CREATE TABLE IF NOT EXISTS topups (id INTEGER PRIMARY KEY, sip_user TEXT, minutes INTEGER, period_start TEXT, created_at TEXT, ref TEXT);
    CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, sip_user TEXT, direction TEXT, peer TEXT,
        started_at TEXT, billsec INTEGER, minutes INTEGER DEFAULT 0, result TEXT);
    CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, sip_user TEXT, ts TEXT, kind TEXT, detail TEXT);
    CREATE INDEX IF NOT EXISTS calls_user_time ON calls(sip_user, started_at);
    CREATE TABLE IF NOT EXISTS call_insights (call_id INTEGER PRIMARY KEY, company_id INTEGER, started_at TEXT, caller TEXT, line TEXT,
        answered_by TEXT, dept TEXT, secs INTEGER, transcript TEXT, summary TEXT, topic TEXT, mood TEXT, follow_up INTEGER DEFAULT 0,
        follow_note TEXT, order_no TEXT, caller_name TEXT, caller_role TEXT, done_at TEXT);
    CREATE INDEX IF NOT EXISTS insights_co ON call_insights(company_id, started_at);
    CREATE TABLE IF NOT EXISTS texts (id INTEGER PRIMARY KEY, sip_user TEXT, did TEXT, peer TEXT, body TEXT, media INTEGER DEFAULT 0,
        received_at TEXT, delivered INTEGER DEFAULT 0, tries INTEGER DEFAULT 0, tx_id TEXT UNIQUE);
    CREATE INDEX IF NOT EXISTS texts_user ON texts(sip_user, id);
    CREATE TABLE IF NOT EXISTS companies (id INTEGER PRIMARY KEY, name TEXT, owner_email TEXT, main_user TEXT, period_anchor TEXT,
        status TEXT DEFAULT 'active', note TEXT, created_at TEXT, ivr_json TEXT, hours_json TEXT, greeting TEXT DEFAULT '', sub_ref TEXT, paused_at TEXT,
        comp INTEGER DEFAULT 0, voice TEXT DEFAULT '', rec_main INTEGER DEFAULT 0, rec_closed INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS voicemails (id INTEGER PRIMARY KEY, sip_user TEXT, company_id INTEGER, caller TEXT, file TEXT, secs INTEGER,
        created_at TEXT, heard INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS vm_user ON voicemails(sip_user, id);
    CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS faxes (id INTEGER PRIMARY KEY, company_id INTEGER, sip_user TEXT, to_num TEXT, from_num TEXT, fax_id TEXT, status TEXT,
        pages INTEGER, reason TEXT, file TEXT, name TEXT, created_at TEXT, updated_at TEXT);
    CREATE TABLE IF NOT EXISTS departments (id INTEGER PRIMARY KEY, company_id INTEGER, name TEXT, exts TEXT DEFAULT '[]', created_at TEXT);
    CREATE TABLE IF NOT EXISTS geo911 (sip_user TEXT PRIMARY KEY, lat REAL, lon REAL, acc REAL, address TEXT, at REAL);
    CREATE TABLE IF NOT EXISTS stock (number TEXT PRIMARY KEY, phone_id TEXT, bought_at TEXT, note TEXT, available_at TEXT, prev_email TEXT);
    CREATE UNIQUE INDEX IF NOT EXISTS customers_did ON customers(did) WHERE did IS NOT NULL AND did <> '';
    """)
    cols = {r[1] for r in con.execute("PRAGMA table_info(customers)")}
    for col, typ in (("phone_id", "TEXT"), ("e911", "INTEGER DEFAULT 0"), ("e911_address_id", "TEXT"), ("e911_json", "TEXT"),
                     ("paused_at", "TEXT"), ("sub_ref", "TEXT"), ("company_id", "INTEGER"), ("ext", "TEXT"), ("display_name", "TEXT"),
                     ("vm_on", "INTEGER DEFAULT 1"), ("web_pass", "TEXT"), ("web_exp", "TEXT"),
                     ("fwd_mode", "TEXT DEFAULT ''"), ("fwd_to", "TEXT"), ("dnd", "INTEGER DEFAULT 0"),
                     ("desk_pass", "TEXT"), ("desk_brand", "TEXT"), ("desk_mac", "TEXT"), ("billing", "TEXT DEFAULT 'paypal'"), ("admin_note", "TEXT"),
                     ("backup_to", "TEXT"), ("did2", "TEXT"), ("phone_id2", "TEXT"), ("did2_cc", "TEXT"), ("did2_pending", "TEXT")):
        if col not in cols: con.execute(f"ALTER TABLE customers ADD COLUMN {col} {typ}")
    kc = {r[1] for r in con.execute("PRAGMA table_info(calls)")}
    for col, typ in (("q_jitter", "REAL"), ("q_loss", "REAL"), ("q_rtt", "REAL"), ("q_mos", "REAL"), ("q_pkts", "INTEGER"), ("q_ip", "TEXT"), ("q_dev", "TEXT"),
                     ("answered_by", "TEXT"), ("dept", "TEXT"), ("cid_used", "TEXT"), ("push", "TEXT")):
        if col not in kc: con.execute(f"ALTER TABLE calls ADD COLUMN {col} {typ}")
    cc = {r[1] for r in con.execute("PRAGMA table_info(companies)")}
    for col, typ in (("comp", "INTEGER DEFAULT 0"), ("voice", "TEXT DEFAULT ''"), ("rec_main", "INTEGER DEFAULT 0"), ("rec_closed", "INTEGER DEFAULT 0"), ("prov_token", "TEXT"), ("billing", "TEXT DEFAULT 'paypal'"), ("admin_note", "TEXT")):
        if col not in cc: con.execute(f"ALTER TABLE companies ADD COLUMN {col} {typ}")
    cc = {r[1] for r in con.execute("PRAGMA table_info(customers)")}
    for col in ("push_token", "push_platform", "push_at"):
        if col not in cc: con.execute(f"ALTER TABLE customers ADD COLUMN {col} TEXT")
    dc = {r[1] for r in con.execute("PRAGMA table_info(departments)")}
    for col in ("did", "phone_id"):
        if col not in dc: con.execute(f"ALTER TABLE departments ADD COLUMN {col} TEXT")
    sc = {r[1] for r in con.execute("PRAGMA table_info(stock)")}
    for col in ("available_at", "prev_email"):
        if col not in sc: con.execute(f"ALTER TABLE stock ADD COLUMN {col} TEXT")
    tc = {r[1] for r in con.execute("PRAGMA table_info(texts)")}
    for col, typ in (("direction", "TEXT DEFAULT 'in'"), ("status", "TEXT DEFAULT ''"), ("media_json", "TEXT"), ("seen", "INTEGER DEFAULT 0"),
                     ("by_user", "TEXT"), ("err", "TEXT")):
        if col not in tc: con.execute(f"ALTER TABLE texts ADD COLUMN {col} {typ}")
    con.execute("CREATE INDEX IF NOT EXISTS texts_thread ON texts(sip_user, did, peer, id)")
    con.execute("CREATE TABLE IF NOT EXISTS sms_optout (did TEXT, peer TEXT, at TEXT, PRIMARY KEY (did, peer))")
    # hold line: callers waiting for a busy person / department (first in, first out)
    con.execute("CREATE TABLE IF NOT EXISTS hold_wait (id INTEGER PRIMARY KEY, co INTEGER, tgt TEXT, users TEXT, caller TEXT, callid INTEGER, "
                "since REAL, state TEXT DEFAULT 'wait', ann_at REAL DEFAULT 0, ann_i INTEGER DEFAULT 0, offer_at REAL DEFAULT 0)")
    if "holdq_json" not in {r[1] for r in con.execute("PRAGMA table_info(companies)")}: con.execute("ALTER TABLE companies ADD COLUMN holdq_json TEXT")
    hw = {r[1] for r in con.execute("PRAGMA table_info(hold_wait)")}      # order # the caller entered while waiting (Ace Doran: Bennett TMS)
    if "ord_card" not in hw: con.execute("ALTER TABLE hold_wait ADD COLUMN ord_card TEXT")
    if "ord_ok" not in hw: con.execute("ALTER TABLE hold_wait ADD COLUMN ord_ok INTEGER DEFAULT 0")
    if "cell" not in {r[1] for r in con.execute("PRAGMA table_info(customers)")}: con.execute("ALTER TABLE customers ADD COLUMN cell TEXT")
    # GlobaleSIM Free: a GlobaleSIM ID per account, contacts and app-to-app chat
    if "gsid" not in {r[1] for r in con.execute("PRAGMA table_info(customers)")}: con.execute("ALTER TABLE customers ADD COLUMN gsid TEXT")
    if "uname" not in {r[1] for r in con.execute("PRAGMA table_info(customers)")}: con.execute("ALTER TABLE customers ADD COLUMN uname TEXT")
    ic = {r[1] for r in con.execute("PRAGMA table_info(call_insights)")}
    if "direction" not in ic: con.execute("ALTER TABLE call_insights ADD COLUMN direction TEXT DEFAULT 'in'")
    if "audio" not in ic: con.execute("ALTER TABLE call_insights ADD COLUMN audio TEXT")   # kept recordings (mp3 names), deleted after a few days
    fc = {r[1] for r in con.execute("PRAGMA table_info(faxes)")}
    if "direction" not in fc: con.execute("ALTER TABLE faxes ADD COLUMN direction TEXT DEFAULT 'out'")   # 'in' = a fax we received
    if "highlights" not in ic: con.execute("ALTER TABLE call_insights ADD COLUMN highlights TEXT")   # JSON list: the key points of the call (My calls)
    for col in ("fu_done_at", "fu_done_by"):                 # Quarterback notes: a follow-up marked done
        if col not in ic: con.execute(f"ALTER TABLE call_insights ADD COLUMN {col} TEXT")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS customers_uname ON customers(uname) WHERE uname IS NOT NULL")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS customers_gsid ON customers(gsid) WHERE gsid IS NOT NULL")
    con.execute("CREATE TABLE IF NOT EXISTS free_contacts (owner TEXT, peer TEXT, name TEXT, added TEXT, blocked INTEGER DEFAULT 0, PRIMARY KEY (owner, peer))")
    con.execute("CREATE TABLE IF NOT EXISTS free_reports (reporter TEXT, target TEXT, at TEXT, PRIMARY KEY (reporter, target))")
    con.execute("CREATE TABLE IF NOT EXISTS chat (id INTEGER PRIMARY KEY, frm TEXT, too TEXT, body TEXT, media TEXT, mtype TEXT, at TEXT, seen INTEGER DEFAULT 0)")
    con.execute("CREATE INDEX IF NOT EXISTS chat_pair ON chat(frm, too, id)")
    con.execute("CREATE INDEX IF NOT EXISTS chat_too ON chat(too, seen)")
    cc = {r[1] for r in con.execute("PRAGMA table_info(companies)")}
    for col, typ in (("sms_on", "INTEGER DEFAULT 0"), ("sms_status", "TEXT DEFAULT ''"), ("sms_info", "TEXT"), ("sms_ref", "TEXT")):
        if col not in cc: con.execute(f"ALTER TABLE companies ADD COLUMN {col} {typ}")
    con.execute("CREATE TABLE IF NOT EXISTS sms_packs (id INTEGER PRIMARY KEY, company_id INTEGER, texts INTEGER, period_start TEXT, created_at TEXT, ref TEXT UNIQUE)")
    con.execute("UPDATE companies SET billing='free' WHERE comp=1 AND (billing IS NULL OR billing='paypal')")
    if "company_id" not in {r[1] for r in con.execute("PRAGMA table_info(topups)")}:
        con.execute("ALTER TABLE topups ADD COLUMN company_id INTEGER")
    return con

# ---------------------------------------------------------------- minutes & limits
def period_start(anchor_iso, t=None):
    """Monthly period that started on the anchor's day-of-month (clamped to month length)."""
    t = t or now()
    a = dt.date.fromisoformat(anchor_iso[:10])
    y, m = t.year, t.month
    def mk(y, m):
        import calendar
        return dt.date(y, m, min(a.day, calendar.monthrange(y, m)[1]))
    s = mk(y, m)
    if s > t.date():
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        s = mk(y, m)
    return max(s, a)

def company(con, cid):
    return con.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone() if cid else None

def co_of(con, cust):
    return company(con, cust["company_id"]) if cust is not None and "company_id" in cust.keys() and cust["company_id"] else None

def co_members(con, cid, active_only=False):
    return con.execute("SELECT * FROM customers WHERE company_id=? AND status " + ("='active'" if active_only else "<>'canceled'") + " ORDER BY ext", (cid,)).fetchall()

def co_main_did(con, co):
    r = con.execute("SELECT did FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone() if co else None
    return r["did"] if r and r["did"] else ""

FWD_ON = {"always": "", "busy": "BUSY|CHANUNAVAIL|CONGESTION", "noanswer": "NOANSWER", "busy_noanswer": "BUSY|CHANUNAVAIL|CONGESTION|NOANSWER"}

def set_forward_vars(a, cust):
    """Do-not-disturb / call-forwarding settings of the line being called → dialplan variables."""
    a.set("GS_DND", "1" if cust["dnd"] else "0")
    mode = cust["fwd_mode"] or ""
    a.set("GS_FWD", "always" if mode == "always" and cust["fwd_to"] else "")
    a.set("GS_FWDON", FWD_ON.get(mode, "^NEVER$") if mode != "always" and cust["fwd_to"] else "^NEVER$")
    a.set("GS_FWDUSER", cust["sip_user"])

def parse_nanp(x):
    d = digits(x)
    if len(d) == 10: d = "1" + d
    return d if re.fullmatch(r"1[2-9]\d{2}[2-9]\d{6}", d) and not re.match(r"1(900|976)", d) else ""

# ---- desk phone automatic setup: the phone downloads its settings from /prov/<company token>/<file> ----
def mac_norm(m): return re.sub(r"[^0-9a-f]", "", (m or "").lower())

def prov_config(brand, c, name):
    host = C["sip_domain"]; user = c["sip_user"] + "-desk"; pw = c["desk_pass"]; label = (name or f"Ext {c['ext'] or ''}")[:20]
    if brand == "yealink":
        return "\n".join(["#!version:1.0.0.1", "account.1.enable = 1", f"account.1.label = {label}", f"account.1.display_name = {label}",
            f"account.1.auth_name = {user}", f"account.1.user_name = {user}", f"account.1.password = {pw}",
            f"account.1.sip_server.1.address = {host}", "account.1.sip_server.1.port = 5061", "account.1.sip_server.1.transport_type = 2",
            "account.1.sip_server.1.expires = 300", "account.1.srtp_encryption = 1", "account.1.nat.udp_update_enable = 1",
            "account.1.dtmf.type = 1", "security.trust_certificates = 0",
            # Park soft key during a call (blind transfer to *8 -> the server picks a slot and texts it to the phone);
            # Retrieve soft key on the dialing screen dials *80 (one parked call: picks it up; several: asks for the slot)
            "features.call_park.enable = 1", "features.call_park.park_mode = 2", "features.call_park.park_code = *8",
            "features.call_park.park_retrieve_code = *80", "features.call_park.park_visual_notify_enable = 0",
            "features.text_message.enable = 1", "features.text_message_popup.enable = 1",
            "features.conference.with_previous_call.enable = 1", "local_time.time_zone = -6", "local_time.time_zone_name = United States-Central Time", ""]), "text/plain"
    if brand == "grandstream":
        x = {"P271": "1", "P270": label, "P47": f"{host}:5061", "P35": user, "P36": user, "P34": pw, "P3": label, "P130": "2", "P183": "1", "P52": "2", "P63": "1"}
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<gs_provision version="1">\n<config version="1">\n'
                + "".join(f"<{k}>{v}</{k}>\n" for k, v in x.items()) + "</config>\n</gs_provision>\n"), "application/xml"
    if brand == "mitel":
        return "\n".join([f"sip line1 auth name: {user}", f"sip line1 user name: {user}", f"sip line1 password: {pw}",
            f"sip line1 display name: {label}", f"sip line1 screen name: {label}", f"sip line1 proxy ip: {host}", "sip line1 proxy port: 5061",
            f"sip line1 registrar ip: {host}", "sip line1 registrar port: 5061", "sip line1 transport protocol: 4", "sip srtp mode: 1",
            "sip registration period: 300", "time zone name: US-Central", ""]), "text/plain"
    return "", "text/plain"

def prov_lookup(token, fname):
    """Which extension's phone is asking? Only phones whose MAC the owner entered get a configuration."""
    with db() as con:
        co = con.execute("SELECT * FROM companies WHERE prov_token=? AND status='active'", (token,)).fetchone()
        if not co: return None
        name = re.sub(r"\.(cfg|xml)$", "", fname.lower())
        if name.startswith("cfg") and len(name) == 15: name = name[3:]          # Grandstream asks for cfg<mac>.xml
        mac = mac_norm(name)
        if len(mac) != 12: return None
        c = con.execute("SELECT * FROM customers WHERE company_id=? AND desk_mac=? AND status='active' AND desk_pass IS NOT NULL", (co["id"], mac)).fetchone()
        if not c: return None
        event(con, c["sip_user"], "desk_prov", f"{c['desk_brand']} {mac}"); con.commit()
        return prov_config(c["desk_brand"] or "", c, c["display_name"])

def ast_rx(cmd):
    """Run one Asterisk console command (read-only status questions)."""
    try: return subprocess.run(list(C.get("asterisk_cmd") or ["asterisk"]) + ["-rx", cmd], capture_output=True, text=True, timeout=5).stdout
    except Exception: return ""

_ping = {"t": 0.0, "r": None}
def ping():
    """Public health check for the outside watchdog — no customer data, no secrets. Cached 15 s."""
    if time.time() - _ping["t"] > 15 or _ping["r"] is None:
        up = "System uptime" in ast_rx("core show uptime seconds")
        regs = ast_rx("pjsip show registrations") if up else ""
        trunk = None if "carrier-reg" not in regs else bool(re.search(r"carrier-reg\S*\s+\S+\s+Registered", regs))
        try:
            with db() as con: con.execute("SELECT 1").fetchone(); dbok = True
        except Exception: dbok = False
        _ping.update(t=time.time(), r={"ok": up and dbok and trunk is not False, "asterisk": up, "trunk": trunk, "db": dbok, "at": iso(now())})
    return _ping["r"]

_pres = {"t": 0.0, "on": set(), "busy": set()}
def presence(fresh=False):
    """Who is signed in (app, computer or desk phone) and who is on a call — cached a few seconds."""
    if fresh or time.time() - _pres["t"] > 4:
        on = set(base_user(a) for a in re.findall(r"Contact:\s+([A-Za-z0-9_-]+)/sip:", ast_rx("pjsip show contacts")))
        busy = set(base_user(c) for c in re.findall(r"^PJSIP/([A-Za-z0-9_-]+)-[0-9a-f]{8}!", ast_rx("core show channels concise"), re.M))
        _pres.update(t=time.time(), on=on, busy=busy)
    return _pres

def team_json(con, co, me=None):
    pr = presence(); out = []
    for m in con.execute("SELECT * FROM customers WHERE company_id=? AND status='active' ORDER BY ext", (co["id"],)):
        u = m["sip_user"]
        st = "busy" if u in pr["busy"] else ("dnd" if m["dnd"] else ("available" if u in pr["on"] else "offline"))
        wt = con.execute("SELECT COUNT(*) FROM hold_wait WHERE co=? AND state='wait' AND tgt LIKE 'u:%' AND (','||users||',') LIKE ?", (co["id"], f"%,{u},%")).fetchone()[0]
        out.append({"ext": m["ext"], "name": m["display_name"] or "", "state": st, "me": u == me, "desk": bool(m["desk_pass"]), "waiting": wt})
    return out

def qos_parse(rtcp):
    """Asterisk CHANNEL(rtcp,all) string -> (jitter ms, loss %, round-trip ms, packets, MOS 1-4.5) or None if no audio flowed.
    The leg measured is the customer's device <-> our server, so it shows their internet, not the carrier's."""
    kv = dict(x.split("=", 1) for x in (rtcp or "").split(";") if "=" in x)
    f = lambda k: float(kv.get(k) or 0)
    rx, tx, lp, rlp = f("rxcount"), f("txcount"), max(0.0, f("lp")), max(0.0, f("rlp"))
    if rx + tx < 50: return None                                  # under ~1 second of audio: nothing to judge
    loss = max(lp / (rx + lp) if rx + lp else 0, rlp / (tx + rlp) if tx + rlp else 0) * 100
    jit = max(f("rxjitter"), f("txjitter")) * 1000; rtt = f("rtt") * 1000
    eff = rtt / 2 + 2 * jit + 10                                  # simplified ITU E-model
    r = (93.2 - eff / 40 if eff < 160 else 93.2 - (eff - 120) / 10) - 95 * loss / (loss + 10)   # packet-loss impairment (G.711 with concealment)
    r = max(0, min(100, r)); mos = 1 + 0.035 * r + 7e-6 * r * (r - 60) * (100 - r)
    return round(jit, 1), round(loss, 2), round(rtt, 1), int(rx + tx), round(max(1.0, min(4.5, mos)), 2)

def qos_grade(mos):
    return "good" if mos >= 4.0 else "fair" if mos >= 3.6 else "poor"

def base_user(ep):
    for suf in ("-web", "-desk"):
        if ep and ep.endswith(suf): return ep[:-len(suf)]
    return ep

_DIALU = []     # the lines the last dial string rings (an AGI run passes them on as GS_DIALU for the iPhone wake-up)

def dials(con, users):
    """Dial string ringing each line's phone app and, if signed in, its computer browser too.
    Business lines (a company's extensions): the desk phone and the computer ring at once; the phone app joins
    C["app_delay"] seconds later through [gs-appdelay] (only if nobody has picked up), and not at all after hours."""
    global _DIALU
    _DIALU = list(users)
    out = []
    for u in users:
        r = con.execute("SELECT web_exp, desk_pass, company_id FROM customers WHERE sip_user=?", (u,)).fetchone()
        co = company(con, r["company_id"]) if r and r["company_id"] else None
        if co and int(C.get("app_delay", 10)) > 0:
            if not ext_closed(co): out.append(f"Local/{u}@gs-appdelay/n")
        else:
            out.append(f"PJSIP/{u}")
        if r and r["web_exp"] and r["web_exp"] > iso(now()): out.append(f"PJSIP/{u}-web")
        if r and r["desk_pass"]: out.append(f"PJSIP/{u}-desk")
    return "&".join(out) or "PJSIP/gs-nobody"          # nothing may ring (after hours, app only): Dial just moves on

def company_usage(con, co, t=None):
    """One shared pool: every extension's included minutes + the company's packs, used by everyone."""
    t = t or now()
    ps = period_start(co["period_anchor"], t).isoformat()
    members = co_members(con, co["id"])
    users = [m["sip_user"] for m in members]
    used = con.execute(f"SELECT COALESCE(SUM(minutes),0) FROM calls WHERE started_at>=? AND sip_user IN ({','.join('?' * len(users))})",
                       (ps, *users)).fetchone()[0] if users else 0
    extra = con.execute("SELECT COALESCE(SUM(minutes),0) FROM topups WHERE company_id=? AND period_start=?", (co["id"], ps)).fetchone()[0]
    included = sum(C["plans"].get(m["plan"], {"minutes": 0})["minutes"] for m in members)
    L = C["limits"]
    created = dt.datetime.fromisoformat(co["created_at"]).replace(tzinfo=dt.timezone.utc)
    new_account = (t - created).days < L["new_account_days"] and not co["comp"]     # complimentary (own/partner) accounts: no new-account cap
    if new_account: included = min(included, L["new_account_minutes"] * max(1, len(members)))
    return {"period_start": ps, "included": included, "extra": extra, "used": used, "remaining": max(0, included + extra - used),
            "new_account_limit": new_account, "pool": True, "extensions": len(members)}

def usage(con, cust, t=None):
    co = co_of(con, cust)
    if co: return company_usage(con, co, t)
    t = t or now()
    ps = period_start(cust["period_anchor"], t).isoformat()
    used = con.execute("SELECT COALESCE(SUM(minutes),0) FROM calls WHERE sip_user=? AND started_at>=?", (cust["sip_user"], ps)).fetchone()[0]
    extra = con.execute("SELECT COALESCE(SUM(minutes),0) FROM topups WHERE sip_user=? AND period_start=?", (cust["sip_user"], ps)).fetchone()[0]
    plan = C["plans"].get(cust["plan"], {"minutes": 0})
    included = plan["minutes"]
    L = C["limits"]
    created = dt.datetime.fromisoformat(cust["created_at"]).replace(tzinfo=dt.timezone.utc)
    # Personal lines get their full plan minutes from day one (customers see what they paid for).
    # New-line abuse is watched instead: heavy_use_check() alerts the owner, robocall_check() pauses robocalling.
    return {"period_start": ps, "included": included, "extra": extra, "used": used,
            "remaining": max(0, included + extra - used), "new_account_limit": False}

def heavy_use_check(con, cust):
    """Warn the owner (alert email, at most once a day per line and reason) when a line calls out a lot:
    a new line (first days) past new_account_minutes, or any line past heavy_day_minutes in 24 h. Never blocks a call."""
    L = C["limits"]; u = cust["sip_user"]; t = now(); day = iso(t - dt.timedelta(days=1))
    out = lambda since: con.execute("SELECT COALESCE(SUM(minutes),0), COUNT(*), COUNT(DISTINCT peer) FROM calls WHERE sip_user=? AND direction='out' AND started_at>=?", (u, since)).fetchone()
    created = dt.datetime.fromisoformat(cust["created_at"]).replace(tzinfo=dt.timezone.utc)
    checks = []
    if (t - created).days < L["new_account_days"]:
        m, n, p = out(cust["created_at"])
        if m >= L["new_account_minutes"]: checks.append(("new", f"NEW line ({(t - created).days + 1} days old): {m} min out in {n} calls to {p} numbers"))
    m, n, p = out(day)
    if m >= int(L.get("heavy_day_minutes", 300)): checks.append(("day", f"{m} min out in 24 h ({n} calls to {p} numbers)"))
    for why, txt in checks:
        if con.execute("SELECT 1 FROM events WHERE sip_user=? AND kind='heavy_use' AND detail LIKE ? AND ts>=?", (u, f"[{why}]%", day)).fetchone(): continue
        event(con, u, "heavy_use", f"[{why}] {fmt_num(cust['did']) if cust['did'] else u} {cust['email']}: {txt}")

def event(con, user, kind, detail=""):
    con.execute("INSERT INTO events (sip_user, ts, kind, detail) VALUES (?,?,?,?)", (user, iso(now()), kind, detail))

def setting(con, k, default=""):
    r = con.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default

def set_setting(con, k, v):
    con.execute("INSERT INTO settings (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

def guard_metrics(con, t=None):
    t = t or now()
    one = lambda q, *a: con.execute(q, a).fetchone()[0] or 0
    return {"out_minutes_hour": one("SELECT SUM(minutes) FROM calls WHERE direction='out' AND started_at>=?", iso(t - dt.timedelta(hours=1))),
            "out_minutes_day": one("SELECT SUM(minutes) FROM calls WHERE direction='out' AND started_at>=?", iso(t - dt.timedelta(days=1))),
            "out_calls_10min": one("SELECT COUNT(*) FROM calls WHERE direction='out' AND started_at>=?", iso(t - dt.timedelta(minutes=10))),
            "new_lines_day": one("SELECT COUNT(*) FROM customers WHERE created_at>=?", iso(t - dt.timedelta(days=1)))}

def guard_check(con):
    """Master shutoff: True if outgoing calls may proceed. Trips (and stays tripped) when any limit is passed."""
    if setting(con, "out_paused") == "1": return False
    m, G = guard_metrics(con), C["guard"]
    over = [f"{k} {m[k]} > {G[k]}" for k in ("out_minutes_hour", "out_minutes_day", "out_calls_10min") if m[k] > G[k]]
    if over:
        set_setting(con, "out_paused", "1"); set_setting(con, "out_paused_reason", "; ".join(over)); set_setting(con, "out_paused_at", iso(now()))
        event(con, "", "guard_trip", "Outgoing calls paused: " + "; ".join(over))
        con.commit()
        return False
    return True

def intl_of(dest):
    """Country code (MX…) of an international destination we can call, or ''."""
    for cc, x in (C.get("intl") or {}).items():
        if dest.startswith(x["code"]) and len(dest) == len(x["code"]) + int(x["digits"]): return cc
    return ""

def intl_minutes(con, cust, cc):
    x = C["intl"][cc]; ps = period_start(cust["period_anchor"])
    r = con.execute("SELECT COALESCE(SUM(minutes),0) FROM calls WHERE sip_user=? AND direction='out' AND peer LIKE ? AND started_at>=?",
                    (cust["sip_user"], x["code"] + "%", iso(ps))).fetchone()
    return int(r[0] or 0)

class IntlPending(Exception):
    """The number order went through but waits for Telnyx's regulatory approval (minutes to a day or two)."""
    def __init__(self, num): super().__init__(num); self.num = num

def telnyx_buy_intl(cc, want="", ndc="", taken=()):
    """Buy a number in another country (MX…) from Telnyx: the picked one, else one with the same area code. (num, phone_id).
    A number that is already ours at Telnyx and on nobody's line is used as is. IntlPending = ordered, waiting for approval."""
    x = C["intl"][cc]; cands = [want] if want else []
    if want and want not in taken:
        pid = telnyx_phone_id(want)
        if pid: return want, pid
    try:
        params = {"filter[country_code]": cc, "filter[features][]": "voice", "filter[limit]": "5"}
        if digits(ndc): params["filter[national_destination_code]"] = digits(ndc)[:3]
        cands += [digits(n.get("phone_number")) for n in telnyx_available(params).get("data", []) if n.get("phone_number")]
    except ApiError: pass
    err = ""
    for n in dict.fromkeys(cands):
        if not n or not n.startswith(x["code"]): continue
        try:
            r = telnyx("POST", "/number_orders", {"phone_numbers": [{"phone_number": "+" + n}], "connection_id": C["telnyx_connection_id"]})
        except ApiError as e:
            err = e.msg; continue
        st = ((r.get("data") or {}).get("status") or "")
        if st in ("failure", "failed"): err = "order " + st; continue
        pid = telnyx_phone_id(n, tries=6)
        if pid: return n, pid
        raise IntlPending(n)
    raise ApiError(409, "no number available there — try another city" + (f" ({err[:160]})" if err else ""))

def drop_did2(con, c, why):
    """Remove a line's second (international) number and give it back to Telnyx."""
    if not c["did2"]:
        if c["did2_pending"]:
            con.execute("UPDATE customers SET did2_pending=NULL, did2_cc=NULL WHERE sip_user=?", (c["sip_user"],))
            event(con, c["sip_user"], "did2_off", f"{c['did2_pending']} (still pending at Telnyx — cancel that order in the portal) {why}")
        return True
    ok = True
    if c["phone_id2"] and C["telnyx_api_key"]:
        try: telnyx("DELETE", f"/phone_numbers/{c['phone_id2']}")
        except ApiError as e:
            ok = False; event(con, c["sip_user"], "release_failed", "could not release " + c["did2"] + ": " + e.msg[:150])
    con.execute("UPDATE customers SET did2=NULL, phone_id2=NULL, did2_cc=NULL WHERE sip_user=?", (c["sip_user"],))
    event(con, c["sip_user"], "did2_off", f"{c['did2']} {why}")
    return ok

def check_outbound(con, cust, dest):
    """Returns (ok, reason, max_seconds)."""
    if cust is None: return False, "unknown", 0
    if not guard_check(con): return False, "paused_all", 0
    if cust["status"] != "active": return False, "suspended", 0
    co = co_of(con, cust)
    if not cust["did"] and not (co and co_main_did(con, co)): return False, "no_number", 0
    if co and co["status"] != "active": return False, "suspended", 0
    u = usage(con, cust)
    if u["remaining"] <= 0: return False, "no_minutes", 0
    cc = intl_of(dest)
    if not (dest.startswith("1") and len(dest) == 11):
        if not cc or (cust["did2_cc"] or "") != cc: return False, "intl_off", 0
        left = int(C["intl"][cc].get("max_minutes", 0)) - intl_minutes(con, cust, cc)
        if left <= 0: return False, "intl_minutes", 0
        u = dict(u, remaining=min(u["remaining"], left))
    L = dict(C["limits"], **(C["limits_biz"] if co else {})); t = now()
    n10 = con.execute("SELECT COUNT(*) FROM calls WHERE sip_user=? AND direction='out' AND started_at>=?", (cust["sip_user"], iso(t - dt.timedelta(minutes=10)))).fetchone()[0]
    if n10 >= L["new_calls_per_10min"]: return False, "rate_10min", 0
    nday = con.execute("SELECT COUNT(*) FROM calls WHERE sip_user=? AND direction='out' AND started_at>=?", (cust["sip_user"], iso(t - dt.timedelta(days=1)))).fetchone()[0]
    if nday >= L["calls_per_day"]: return False, "rate_day", 0
    return True, "ok", u["remaining"] * 60

def robocall_check(con, cust):
    L = dict(C["limits"])
    if co_of(con, cust):   # business lines (brokers, dispatch) make many short calls on purpose: far higher bar before an auto-pause
        LB = C.get("limits_biz") or {}
        L.update(robocall_calls=LB.get("robocall_calls", 40), robocall_short_calls=LB.get("robocall_short_calls", 30))
    since = iso(now() - dt.timedelta(minutes=L["robocall_window_min"]))
    rows = con.execute("SELECT peer, billsec FROM calls WHERE sip_user=? AND direction='out' AND started_at>=?", (cust["sip_user"], since)).fetchall()
    short = [r for r in rows if (r["billsec"] or 0) < L["robocall_short_sec"]]
    if len(rows) >= L["robocall_calls"] and len(short) >= L["robocall_short_calls"] and len({r["peer"] for r in rows}) >= L["robocall_short_calls"]:
        con.execute("UPDATE customers SET status='suspended', note=? WHERE sip_user=?", ("auto: robocall pattern " + iso(now()), cust["sip_user"]))
        event(con, cust["sip_user"], "auto_suspend", f"{len(rows)} calls / {len(short)} short in {L['robocall_window_min']} min")
        return True
    return False

# ---------------------------------------------------------------- hold music (per company)
def moh_dir(cid): return os.path.join(C["data_dir"], "moh", f"co{int(cid)}")
def moh_files(cid):
    d = moh_dir(cid)
    try: return sorted(f for f in os.listdir(d) if f.endswith(".wav"))
    except OSError: return []
def moh_class(con, c):
    """Music the other person hears when this line puts a call on hold: the company's own songs, else the default."""
    cid = c["company_id"] if "company_id" in c.keys() else None
    return f"co{int(cid)}" if cid and moh_files(cid) else "default"
def write_moh(con):
    """/var/lib/gsvoice/moh.conf (included by musiconhold.conf): one class per company that uploaded songs."""
    out = ["; generated by gsvoice.py"]
    for co in con.execute("SELECT id FROM companies"):
        if moh_files(co["id"]):
            # radio style: one live stream per company, so callers join mid-song instead of starting at song 1
            if os.path.exists("/usr/local/bin/gs-moh-stream"):
                out.append(f"[co{co['id']}]\nmode=custom\napplication=/usr/local/bin/gs-moh-stream {moh_dir(co['id'])}\nformat=slin\n")
            else:
                out.append(f"[co{co['id']}]\nmode=files\ndirectory={moh_dir(co['id'])}\nsort=alpha\n")
    path = os.path.join(C["data_dir"], "moh.conf")
    tmp = path + ".tmp"; open(tmp, "w").write("\n".join(out) + "\n"); os.replace(tmp, path)
    ast_rx("moh reload")
    try: write_parking(con)
    except Exception as e: print(f"parking: {e}", flush=True)

# ---------------------------------------------------------------- call parking
# Each company has its own lot "co<id>" with slots 801-899. Park = transfer the caller to *8; pick up = dial *8xx.
PARK_SLOTS = range(801, 900)
def write_parking(con):
    out = ["; generated by gsvoice.py — one parking lot per company (slots 801-899, ring back the parker after 3 minutes)"]
    for co in con.execute("SELECT id FROM companies WHERE status != 'canceled' ORDER BY id"):
        cid = co["id"]
        out.append(f"[co{cid}]\nparkpos={PARK_SLOTS[0]}-{PARK_SLOTS[-1]}\ncontext=gs-parked-co{cid}\nparkingtime=120\ncomebacktoorigin=no\n"
                   f"comebackdialtime=30\ncomebackcontext=gs-park-timeout\nfindslot=next\nparkedmusicclass={('co%d' % cid) if moh_files(cid) else 'default'}\n")
    path = os.path.join(C["data_dir"], "parking.conf"); new = "\n".join(out) + "\n"
    try: old = open(path).read()
    except OSError: old = ""
    if new != old:
        tmp = path + ".tmp"; open(tmp, "w").write(new); os.replace(tmp, path)
        ast_rx("module reload res_parking.so")

def ami_events(action, done_event, timeout=4):
    """Run one AMI action and return the events it lists (until done_event)."""
    if not C["ami_secret"]: return []
    evs = []
    try:
        with socket.create_connection((C["ami_host"], int(C["ami_port"])), timeout=timeout) as sk:
            f = sk.makefile("rwb"); f.readline()
            def send(lines): f.write(("".join(f"{k}: {v}\r\n" for k, v in lines) + "\r\n").encode()); f.flush()
            def block():
                d = {}
                while True:
                    ln = f.readline().decode(errors="replace")
                    if not ln: return None
                    ln = ln.strip()
                    if not ln: return d
                    k, _, v = ln.partition(":"); d[k.strip()] = v.strip()
            send([("Action", "Login"), ("Username", C["ami_user"]), ("Secret", C["ami_secret"]), ("Events", "off")])
            if (block() or {}).get("Response") != "Success": return []
            send(action + [("ActionID", "gs1")])
            for _ in range(500):
                d = block()
                if d is None: break
                if d.get("Event") == done_event or d.get("Response") == "Error": break
                if d.get("Event"): evs.append(d)
            send([("Action", "Logoff")])
    except OSError:
        pass
    return evs

def parked_calls(con, cid):
    """Calls parked in a company's lot right now: slot, caller, who parked it, seconds parked."""
    out = []
    for e in ami_events([("Action", "ParkedCalls"), ("ParkingLot", f"co{cid}")], "ParkedCallsComplete"):
        if e.get("Event") != "ParkedCall": continue
        by = base_user(re.sub(r"^PJSIP/", "", e.get("ParkerDialString", "")))
        r = con.execute("SELECT display_name, ext FROM customers WHERE sip_user=?", (by,)).fetchone() if by else None
        out.append({"slot": e.get("ParkingSpace", ""), "caller": e.get("ParkeeCallerIDNum", ""), "caller_name": "" if e.get("ParkeeCallerIDName", "") in ("<unknown>", "") else e.get("ParkeeCallerIDName"),
                    "seconds": int(e.get("ParkingDuration", "0") or 0), "parked_by": (r["display_name"] if r else "") or "", "parked_by_ext": (r["ext"] if r else "") or ""})
    return sorted(out, key=lambda x: x["slot"])

def holdq_list(con, cid):
    """Callers waiting on the hold line right now (oldest first): who they're waiting for, how long, their place in that line."""
    out, pos = [], {}
    for w in con.execute("SELECT * FROM hold_wait WHERE co=? AND state='wait' ORDER BY id", (cid,)):
        pos[w["tgt"]] = pos.get(w["tgt"], 0) + 1
        if w["tgt"].startswith("d:"):
            d = con.execute("SELECT name FROM departments WHERE id=?", (int(w["tgt"][2:]),)).fetchone()
            label, ext = (d["name"] if d else "Department"), "D" + w["tgt"][2:]
        else:
            us = [u for u in w["tgt"][2:].split(",") if u]
            m = con.execute("SELECT display_name, ext FROM customers WHERE sip_user=?", (us[0],)).fetchone() if us else None
            label = ((m["display_name"] or "") or ("Ext " + (m["ext"] or ""))) if m else "Someone"
            ext = (m["ext"] or "") if m else ""
        oc = None
        if "ord_ok" in w.keys() and w["ord_ok"] and w["ord_card"]:
            try: oc = json.loads(w["ord_card"])
            except ValueError: oc = None
        out.append({"id": w["id"], "caller": w["caller"] or "", "for": label, "for_ext": ext, "place": pos[w["tgt"]],
                    "seconds": int(time.time() - (w["since"] or time.time())), "order": oc})
    return out

# ---------------------------------------------------------------- departments
def dept_list(con, cid):
    return [{"id": d["id"], "name": d["name"], "exts": json.loads(d["exts"] or "[]"), "did": d["did"] or ""} for d in
            con.execute("SELECT * FROM departments WHERE company_id=? ORDER BY name", (cid,))]
def dept_tag(name):
    """Department name as sent to the phones (X-GS-Dept header): plain characters only."""
    return re.sub(r"[^A-Za-z0-9 &'-]", "", name or "")[:40]

def dept_members(con, co, dept_id, free_first=True):
    """Active lines in a department. Members already on a call are skipped (they can't take another), unless everyone is busy."""
    d = con.execute("SELECT * FROM departments WHERE id=? AND company_id=?", (int(dept_id), co["id"])).fetchone()
    if not d: return None, []
    ms = [con.execute("SELECT * FROM customers WHERE company_id=? AND ext=? AND status='active'", (co["id"], str(e))).fetchone() for e in json.loads(d["exts"] or "[]")]
    ms = [m for m in ms if m and not m["dnd"]]         # Do not disturb: not rung for the department either
    if free_first:
        busy = presence()["busy"]; free = [m for m in ms if m["sip_user"] not in busy]
        if free: ms = free
    return d, ms

def dept_number(con, co, dept_id, number):
    """Give a department its own direct number from the pool (calls to it ring the department straight away), or
    take it off again (number="") — the number goes back to the pool, ready at once (nobody else ever had it)."""
    d = con.execute("SELECT * FROM departments WHERE id=? AND company_id=?", (int(dept_id), co["id"])).fetchone()
    if not d: raise ApiError(404, "no such department")
    want = digits(number or "")
    if want and len(want) == 10: want = "1" + want
    if want == (d["did"] or ""): return
    st = None
    if want:
        if want in watch_reserved(): raise ApiError(409, "that number is kept for the carrier test call")
        st = con.execute("SELECT * FROM stock WHERE number=? AND COALESCE(available_at,'')<=?", (want, iso(now()))).fetchone()
        if not st: raise ApiError(409, "that number is not ready in the pool")
    if d["did"]:
        con.execute("INSERT OR REPLACE INTO stock (number, phone_id, bought_at, note, available_at, prev_email) VALUES (?,?,?,?,?,?)",
                    (d["did"], d["phone_id"] or "", iso(now()), ("was " + d["name"] + " direct number")[:80], iso(now()), ""))
    if st: con.execute("DELETE FROM stock WHERE number=?", (want,))
    con.execute("UPDATE departments SET did=?, phone_id=? WHERE id=?", (want or None, (st["phone_id"] if st else None), d["id"]))
    event(con, co["main_user"] or "", "dept_number", f"{d['name']} {want or 'removed'}")

# ---------------------------------------------------------------- iPhone call notifications (Apple push, APNs)
# gsvoice.json "apns": {"key_file": "/etc/gsvoice/apns.p8", "key_id": "...", "team_id": "...", "topic": "tel.globalesim.app",
#                       "host": "api.push.apple.com"}.  No extra Python packages: openssl signs, curl speaks HTTP/2.
# Two iPhone apps share the same Apple key: GlobaleSIM (tel.globalesim.app) and GlobaleSIM Mobile (tel.globalesim.mobile).
# Each phone's push address is saved with the app it came from (push_platform "ios" / "ios-mobile").
APNS_TOPICS = {"ios": "tel.globalesim.app", "ios-mobile": "tel.globalesim.mobile"}

def apns_topic(platform):
    ap = C.get("apns") or {}
    if platform == "ios-mobile": return (ap.get("topics") or {}).get(platform) or APNS_TOPICS[platform]
    return (ap.get("topics") or {}).get("ios") or ap.get("topic") or APNS_TOPICS["ios"]
_APNS_JWT = [0, ""]

def _b64u(b): return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

def apns_jwt():
    ap = C.get("apns") or {}
    if _APNS_JWT[1] and time.time() - _APNS_JWT[0] < 40 * 60: return _APNS_JWT[1]
    head = _b64u(json.dumps({"alg": "ES256", "kid": ap["key_id"]}).encode())
    body = _b64u(json.dumps({"iss": ap["team_id"], "iat": int(time.time())}).encode())
    der = subprocess.run(["openssl", "dgst", "-sha256", "-sign", ap["key_file"]], input=f"{head}.{body}".encode(),
                         capture_output=True, timeout=10, check=True).stdout
    # DER ECDSA signature → raw r||s (64 bytes) for JWT
    i = 2 + (1 if der[1] & 0x80 else 0)
    def intpart(j):
        n = der[j + 1]; v = der[j + 2:j + 2 + n]; return v[-32:].rjust(32, b"\0"), j + 2 + n
    r, i = intpart(i); s_, _ = intpart(i)
    tok = f"{head}.{body}.{_b64u(r + s_)}"
    _APNS_JWT[0] = time.time(); _APNS_JWT[1] = tok
    return tok

def apns_ready():
    ap = C.get("apns") or {}
    return bool(ap.get("key_file") and ap.get("key_id") and ap.get("team_id") and os.path.exists(ap["key_file"]))

def apns_send_many(items):
    """items: [(token, payload dict, collapse id[, platform])] — sent in parallel, waits at most ~5 s. Returns {token: http status}."""
    if not items or not apns_ready(): return {}
    ap = C["apns"]; jwt = apns_jwt(); host = ap.get("host", "api.push.apple.com"); procs = []
    for it in items:
        tok, payload, coll = it[:3]; topic = apns_topic(it[3] if len(it) > 3 else "ios")
        cmd = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--http2", "-m", "5",
               "-H", f"authorization: bearer {jwt}", "-H", f"apns-topic: {topic}",
               "-H", "apns-push-type: alert", "-H", "apns-priority: 10", "-H", f"apns-expiration: {int(time.time()) + 40}",
               "-H", f"apns-collapse-id: {coll}", "-d", json.dumps(payload), f"{ap.get('base', 'https://' + host)}/3/device/{tok}"]
        procs.append((tok, subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)))
    out = {}
    for tok, pr in procs:
        try: out[tok] = int((pr.communicate(timeout=7)[0] or b"0").decode() or 0)
        except Exception: pr.kill(); out[tok] = 0
    return out

def call_push_payload(caller, callid, title="Incoming call", tail="tap to answer"):
    who = fmt_num(caller) if caller else "Unknown caller"
    return {"aps": {"alert": {"title": title, "body": f"{who} · {tail}" if tail else who}, "sound": "ring.wav",
                    "interruption-level": "time-sensitive", "thread-id": "calls"},
            "url": "globalesim://phone", "call": str(callid)}

def appwake_main(a, args):
    u = args[1] if len(args) > 1 else ""
    a.set("GS_APPDIAL", "")
    with db() as con:
        c = con.execute("SELECT * FROM customers WHERE sip_user=? AND status='active'", (u,)).fetchone()
        if not c or c["dnd"]: return
        co = company(con, c["company_id"]) if c["company_id"] else None
        if co and ext_closed(co): return                 # after hours: the app doesn't ring (calls out still work)
        tok, plat = (c["push_token"] or ""), (c["push_platform"] or "ios")
    legs = [f"PJSIP/{u}"]                               # the Android app (always connected)
    if tok and apns_ready():                            # an iPhone: wake it now, ring it once it has signed in
        t0 = time.time()
        callid = a.cmd("GET VARIABLE GS_CALLID").partition("(")[2].rstrip(")") or "0"
        caller = a.cmd("GET VARIABLE CALLERID(num)").partition("(")[2].rstrip(")")
        res = apns_send_many([(tok, call_push_payload(caller, callid), f"call-{u}-{int(t0)}", plat)])
        if res.get(tok) == 200:
            while time.time() - t0 < 10:
                cl = a.cmd(f"GET FULL VARIABLE ${{PJSIP_AOR({u}-web,contact)}}").partition("(")[2].rstrip(")")
                fresh = []
                for x in [y for y in cl.split(",") if y]:
                    ex = a.cmd(f"GET FULL VARIABLE ${{PJSIP_CONTACT({x},expiration_time)}}").partition("(")[2].rstrip(")")
                    if ex.isdigit() and int(ex) - 300 >= t0 - 3:
                        uri = a.cmd(f"GET FULL VARIABLE ${{PJSIP_CONTACT({x},uri)}}").partition("(")[2].rstrip(")")
                        if uri: fresh.append(f"PJSIP/{u}-web/{uri}")      # only the iPhone, not the computer again
                if fresh: legs += fresh; break
                time.sleep(0.5)
        elif res.get(tok) in (400, 410):
            with db() as con: con.execute("UPDATE customers SET push_token=NULL WHERE sip_user=?", (u,)); con.commit()
    a.set("GS_APPDIAL", "&".join(legs))

def pushwait_main(a, args):
    """Before a ring: wake the iPhone apps of the lines about to ring, wait (≤ 14 s) until one of them has signed in again,
    then set the dial string again so it includes them.  Lines without an iPhone: nothing happens, no delay."""
    var = args[1] if len(args) > 1 and re.fullmatch(r"GS_[A-Z]+", args[1] or "") else "GS_DIALS"
    users = [u for u in a.cmd("GET VARIABLE GS_DIALU").partition("(")[2].rstrip(")").split(",") if u]
    caller = a.cmd("GET VARIABLE CALLERID(num)").partition("(")[2].rstrip(")")
    callid = a.cmd("GET VARIABLE GS_CALLID").partition("(")[2].rstrip(")") or "0"
    if not users or not apns_ready(): return
    with db() as con:
        rows = con.execute(f"SELECT sip_user, push_token, push_platform FROM customers WHERE status='active' AND push_token IS NOT NULL AND push_token<>'' AND sip_user IN ({','.join('?' * len(users))})", users).fetchall()
        if int(C.get("app_delay", 10)) > 0: rows = [r for r in rows if not con.execute("SELECT company_id FROM customers WHERE sip_user=?", (r["sip_user"],)).fetchone()["company_id"]]
    if not rows: return
    a.cmd("EXEC Ringing")
    t0 = time.time()
    res = apns_send_many([(r["push_token"], call_push_payload(caller, callid), f"call-{callid}", r["push_platform"] or "ios") for r in rows])
    gone = [t for t, st in res.items() if st in (400, 410)]
    if gone:
        with db() as con: con.executemany("UPDATE customers SET push_token=NULL WHERE push_token=?", [(t,) for t in gone]); con.commit()
    woke = [r["sip_user"] for r in rows if res.get(r["push_token"]) == 200]
    if woke:
        while time.time() - t0 < 14:
            fresh = False
            for u in woke:
                cl = a.cmd(f"GET FULL VARIABLE ${{PJSIP_AOR({u}-web,contact)}}").partition("(")[2].rstrip(")")
                for c in [x for x in cl.split(",") if x]:
                    ex = a.cmd(f"GET FULL VARIABLE ${{PJSIP_CONTACT({c},expiration_time)}}").partition("(")[2].rstrip(")")
                    if ex.isdigit() and int(ex) - 300 >= t0 - 3: fresh = True      # registered after the push (expires 300 s)
            if fresh: break
            time.sleep(0.5)
    with db() as con: a.set(var, dials(con, users))
    with db() as con: con.execute("UPDATE calls SET push=? WHERE id=?", (",".join(woke), int(callid) if callid.isdigit() else 0)); con.commit()

# ---------------------------------------------------------------- Asterisk config
def write_pjsip(con):
    out = ["; generated by gsvoice.py — do not edit by hand"]
    for c in con.execute("SELECT * FROM customers WHERE status='active' ORDER BY sip_user"):
        u = c["sip_user"]; moh = moh_class(con, c)
        cid_num = c["did"] or co_main_did(con, co_of(con, c)) or "0"
        out.append(f"""
[{u}]
type=endpoint
context=from-customer
message_context=gs-messages
allow_transfer=yes
moh_suggest={moh}
disallow=all
allow=ulaw,alaw,g722
auth={u}-auth
aors={u}
direct_media=no
rtp_symmetric=yes
force_rport=yes
rewrite_contact=yes
dtmf_mode=rfc4733
device_state_busy_at=1
media_encryption=sdes
media_encryption_optimistic=no
callerid=<{cid_num}>

[{u}-auth]
type=auth
auth_type=userpass
username={u}
password={c['sip_pass']}

[{u}]
type=aor
max_contacts=2
remove_existing=yes
qualify_frequency=60""")
    # desk phones (Yealink, Grandstream, Mitel, Poly…): "<user>-desk", own strong password, works over UDP/TCP/TLS,
    # encrypted audio when the phone offers it, one phone per extension
    for c in con.execute("SELECT * FROM customers WHERE status='active' AND desk_pass IS NOT NULL AND desk_pass<>''"):
        moh = moh_class(con, c)
        u = c["sip_user"]; w = u + "-desk"
        cid_num = c["did"] or co_main_did(con, co_of(con, c)) or "0"
        out.append(f"""
[{w}]
type=endpoint
context=from-customer
message_context=gs-messages
allow_transfer=yes
moh_suggest={moh}
disallow=all
allow=g722,ulaw,alaw
auth={w}-auth
aors={w}
direct_media=no
rtp_symmetric=yes
force_rport=yes
rewrite_contact=yes
dtmf_mode=rfc4733
device_state_busy_at=1
media_encryption=sdes
media_encryption_optimistic=yes
callerid=<{cid_num}>

[{w}-auth]
type=auth
auth_type=userpass
username={w}
password={c['desk_pass']}

[{w}]
type=aor
max_contacts=1
remove_existing=yes
qualify_frequency=60""")
    # computer browser logins (WebRTC): "<user>-web", a separate password that expires (24 h, renewed while used)
    for c in con.execute("SELECT * FROM customers WHERE status='active' AND web_pass IS NOT NULL AND web_exp > ?", (iso(now()),)):
        moh = moh_class(con, c)
        u = c["sip_user"]; w = u + "-web"
        cid_num = c["did"] or co_main_did(con, co_of(con, c)) or "0"
        out.append(f"""
[{w}]
type=endpoint
context=from-customer
message_context=gs-messages
allow_transfer=yes
moh_suggest={moh}
disallow=all
allow=ulaw,alaw
webrtc=yes
auth={w}-auth
aors={w}
direct_media=no
force_rport=yes
rewrite_contact=yes
device_state_busy_at=1
callerid=<{cid_num}>

[{w}-auth]
type=auth
auth_type=userpass
username={w}
password={c['web_pass']}

[{w}]
type=aor
max_contacts=3
remove_existing=no
qualify_frequency=30""")
    path = C["pjsip_customers"]
    tmp = path + ".tmp"
    with open(tmp, "w") as f: f.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)
    try: subprocess.run(C["reload_cmd"], timeout=15, capture_output=True)
    except Exception: pass
    try: write_parking(con)            # a parking lot for every company
    except Exception as e: print(f"parking: {e}", flush=True)

# ---------------------------------------------------------------- Telnyx
def telnyx(method, path, body=None):
    if not C["telnyx_api_key"]: raise ApiError(503, "telnyx_api_key not configured")
    req = urllib.request.Request(C["telnyx_api_base"].rstrip("/") + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + C["telnyx_api_key"], "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r: return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise ApiError(502, "telnyx: " + e.read().decode(errors="replace")[:400])

# ---------------------------------------------------------------- Sinch (second carrier: number search / buy / 911)
# Our id for a Sinch number is "sinch:+1NXXNXXXXXX" (Telnyx ids are plain numbers), so every Telnyx-only call skips it.
def is_sinch(phone_id): return str(phone_id or "").startswith("sinch:")
def is_voipms(phone_id): return str(phone_id or "").startswith("voipms:")
def is_alt(phone_id): return is_sinch(phone_id) or is_voipms(phone_id)       # not a Telnyx number
def carrier_of(phone_id): return "sinch" if is_sinch(phone_id) else ("voipms" if is_voipms(phone_id) else "telnyx")
def sellable(phone_id):
    """May a customer get this pool number? Telnyx always; Sinch / VoIP.ms only when selling them is switched on."""
    return {"sinch": bool(C.get("sinch_sell")), "voipms": bool(C.get("voipms_sell"))}.get(carrier_of(phone_id), True)
def watch_reserved():
    """Pool numbers kept for the carrier-watch test call: never handed to a customer or a department."""
    W = C.get("watch") or {}
    out = set()
    for k in ("telnyx_did", "sinch_did"):
        d = digits(W.get(k) or "")
        if len(d) == 10: d = "1" + d
        if d: out.add(d)
    return out

def sell_sql():
    """SQL filter (stock.phone_id) matching sellable(), minus the carrier-watch test numbers."""
    res = "".join(f" AND number<>'{d}'" for d in sorted(watch_reserved()) if d.isdigit())
    return ("" if C.get("sinch_sell") else " AND COALESCE(phone_id,'') NOT LIKE 'sinch:%'") + \
           ("" if C.get("voipms_sell") else " AND COALESCE(phone_id,'') NOT LIKE 'voipms:%'") + res

# ---- VoIP.ms (REST API: https://voip.ms/api/v1/rest.php; this server's IP must be allowed in the portal) ----
_VOIPMS_SEEN = {}
_VOIPMS_REGION = {}      # number -> "Ratecenter, ST" from the last search (shown next to the number)
_voipms_pop = {}
def voipms_on(): return bool(C.get("voipms_api_user") and C.get("voipms_api_pass") and C.get("voipms_account"))

def voipms(method, _timeout=25, **params):
    if not voipms_on(): raise ApiError(503, "voip.ms not configured")
    q = urllib.parse.urlencode({"api_username": C["voipms_api_user"], "api_password": C["voipms_api_pass"], "method": method,
                                **{k: v for k, v in params.items() if v is not None}})
    try:
        with urllib.request.urlopen(urllib.request.Request((C.get("voipms_url") or "https://voip.ms/api/v1/rest.php") + "?" + q, headers={"User-Agent": "gsvoice"}), timeout=_timeout) as r:
            d = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e: raise ApiError(502, f"voip.ms {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e: raise ApiError(502, f"voip.ms: {getattr(e, 'reason', e)}")
    if d.get("status") != "success":
        raise ApiError(409 if d.get("status") in ("no_did", "no_dids", "did_unavailable", "missing_did") else 502, f"voip.ms: {d.get('status') or 'no answer'}")
    return d

def voipms_pop():
    """POP id of our VoIP.ms server (e.g. sanjose1.voip.ms) — numbers must ring the server the sub account signs in to."""
    if "id" not in _voipms_pop:
        host = (C.get("voipms_server") or "sanjose1.voip.ms").lower()
        for sv in voipms("getServersInfo").get("servers") or []:
            if str(sv.get("server_hostname", "")).lower() == host: _voipms_pop["id"] = str(sv.get("server_pop")); break
        else: raise ApiError(502, f"voip.ms: server {host} not found")
    return _voipms_pop["id"]

def voipms_search(area_code="", limit=10, contains=""):
    """US numbers VoIP.ms can sell us, 11 digits each ([] when none / not set up)."""
    if not voipms_on(): return []
    ac, has = digits(area_code)[:3], digits(contains)
    if not (ac or has): return []
    try: r = voipms("searchDIDsUSA", type="contains" if has else "starts", query=has or ac)
    except ApiError as e:
        if e.code != 409: sys.stderr.write(f"voipms search: {e.msg}\n")
        return []
    out = []
    for x in r.get("dids") or []:
        d = digits(str(x.get("did") or "")); d = ("1" + d) if len(d) == 10 else d
        if len(d) == 11 and (not ac or d[1:4] == ac) and d not in out:
            out.append(d); _VOIPMS_REGION[d] = ", ".join(v for v in (str(x.get("ratecenter") or "").title(), str(x.get("state") or "")) if v)
        if len(out) >= limit: break
    return out

def voipms_buy(num):
    """Order num (11 digits) at VoIP.ms, routed to our sub account on our server. Returns (11 digits, 'voipms:+1…')."""
    d = digits(num); d = d[1:] if len(d) == 11 else d
    try: voipms("orderDID", _timeout=75, did=d, routing="account:" + C["voipms_account"], pop=voipms_pop(), dialtime="60", cnam="0", billing_type="1")
    except ApiError as e:
        if "timed out" not in e.msg and "timeout" not in e.msg.lower(): raise
        time.sleep(5)              # VoIP.ms is slow to answer orders: did the order go through anyway?
        try: mine = any(digits(str(x.get("did") or ""))[-10:] == d for x in voipms("getDIDsInfo", _timeout=40, did=d).get("dids") or [])
        except ApiError: mine = False
        if not mine: raise ApiError(504, "VoIP.ms did not answer in time — check the VoIP.ms portal before trying again")
    return "1" + d, "voipms:+1" + d

def voipms_release(phone_id):
    voipms("cancelDID", did=digits(phone_id)[-10:], cancelcomment="released by GlobaleSIM")

def voipms_e911(phone_id, a):
    m = re.match(r"\s*(\d+)\s+(.*)", a.get("street", "") or "")
    if not m: raise ApiError(400, "the street address must start with the house number")
    voipms("e911Provision", did=digits(phone_id)[-10:], full_name=(a.get("name") or "Customer")[:40], street_number=m.group(1), street_name=m.group(2),
           address_type="Unit" if a.get("unit") else None, address_number=digits(a.get("unit") or "") or None, city=a.get("city", ""),
           state=a.get("state", ""), country="US", zip=a.get("zip", ""), language="en")
    return "voipms"

def voipms_e911_off(phone_id):
    voipms("e911Cancel", did=digits(phone_id)[-10:])

def voipms_adopt(say=print):
    """Numbers bought in the VoIP.ms portal and routed to our sub account join the pool (not the backup test number)."""
    if not voipms_on(): return 0
    acct = "account:" + C["voipms_account"]; added = 0
    skip = {digits(C.get("backup_did") or "")} | set((C.get("did_alias") or {}).keys()) | {digits(v) for v in (C.get("did_alias") or {}).values()}
    for x in voipms("getDIDsInfo").get("dids") or []:
        d = digits(str(x.get("did") or "")); d = ("1" + d) if len(d) == 10 else d
        if len(d) != 11 or d in skip or str(x.get("routing") or "") != acct: continue
        with _lock, db() as con:
            if con.execute("SELECT 1 FROM customers WHERE did=? UNION SELECT 1 FROM stock WHERE number=? UNION SELECT 1 FROM departments WHERE did=? UNION SELECT 1 FROM settings WHERE k=?", (d, d, d, "fax_did_" + d)).fetchone(): continue
            con.execute("INSERT INTO stock (number, phone_id, bought_at, note, available_at) VALUES (?,?,?,?,?)", (d, "voipms:+" + d, iso(now()), "VoIP.ms portal", iso(now())))
            event(con, "admin", "stock_adopt", d + " (VoIP.ms, automatic)"); con.commit(); added += 1; say(f"  {d}: added to the pool (VoIP.ms)")
    return added
def sinch_on(): return bool(C.get("sinch_project_id") and C.get("sinch_key_id") and C.get("sinch_key_secret"))

def sinch(method, url, body=None):
    if not sinch_on(): raise ApiError(503, "sinch not configured")
    import base64
    auth = base64.b64encode(f"{C['sinch_key_id']}:{C['sinch_key_secret']}".encode()).decode()
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Basic " + auth, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r: return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise ApiError(502, f"sinch {e.code}: " + e.read().decode(errors="replace")[:400])
    except urllib.error.URLError as e:
        raise ApiError(502, f"sinch: {e.reason}")

def sinch_num(path, body=None, method="GET"):
    return sinch(method, f"https://numbers.api.sinch.com/v1/projects/{C['sinch_project_id']}{path}", body)

_sinch_trunk = {}
def sinch_trunk_id():
    """Our trunk's id: from the settings, else looked up once by its address (e.g. globalesim-sfo.pstn.sinch.com)."""
    if C.get("sinch_trunk_id"): return C["sinch_trunk_id"]
    if "id" in _sinch_trunk: return _sinch_trunk["id"]
    r = sinch("GET", f"https://elastic-trunking.api.sinch.com/v1/projects/{C['sinch_project_id']}/trunks?pageSize=100")
    trunks = r.get("trunks") or r.get("sipTrunks") or r.get("data") or (r if isinstance(r, list) else [])
    host = (C.get("sinch_host") or "").lower(); want = host.split(".")[0]
    for t in trunks:
        if host and (str(t.get("domain", "")).lower() == host or str(t.get("hostName", "")).lower() == want):
            _sinch_trunk["id"] = str(t.get("id")); return _sinch_trunk["id"]
    if len(trunks) == 1: _sinch_trunk["id"] = str(trunks[0].get("id")); return _sinch_trunk["id"]
    raise ApiError(502, "sinch: trunk not found — set sinch_trunk_id")

def sinch_search(area_code="", limit=10):
    """US local voice numbers Sinch can rent us in an area code (11 digits each). Errors: an empty list (Telnyx still answers)."""
    if not sinch_on(): return []
    ac = digits(area_code)[:3]; out = []
    for pat, how in (((ac, "START"), ("1" + ac, "CONTAINS")) if ac else (("", ""),)):
        q = {"regionCode": "US", "type": "LOCAL", "capabilities": "VOICE", "size": str(max(limit, 10))}
        if pat: q.update({"numberPattern.pattern": pat, "numberPattern.searchPattern": how})
        try: r = sinch_num("/availableNumbers?" + urllib.parse.urlencode(q))
        except ApiError as e:
            sys.stderr.write(f"sinch search: {e.msg}\n"); return out
        for n in r.get("availableNumbers") or []:
            d = digits(n.get("phoneNumber"))
            if len(d) == 11 and (not ac or d[1:4] == ac) and d not in out: out.append(d)
        if out: break
    return out[:limit]

def sinch_rent(num="", area_code=""):
    """Rent a number (or any in the area code) and point it at our trunk. Returns (11 digits, 'sinch:+1…')."""
    vc = {"type": "EST", "trunkId": sinch_trunk_id()}
    if num: r = sinch_num(f"/availableNumbers/+{digits(num)}:rent", {"voiceConfiguration": vc}, "POST")
    else:
        r = sinch_num("/availableNumbers:rentAny", {"regionCode": "US", "type": "LOCAL", "capabilities": ["VOICE"], "voiceConfiguration": vc,
                       "numberPattern": {"pattern": digits(area_code)[:3], "searchPattern": "START"}}, "POST")
    d = digits(r.get("phoneNumber") or num)
    if len(d) != 11: raise ApiError(502, "sinch: no number in the answer")
    return d, "sinch:+" + d

def sinch_release(phone_id):
    sinch_num(f"/activeNumbers/{phone_id.split(':', 1)[1]}:release", {}, "POST")

def sinch_e911(phone_id, a):
    """Register the 911 address for a Sinch number (validated first). Returns an id to keep with the line."""
    street = (a.get("street") or "").strip(); m = re.match(r"^(\d+[A-Za-z0-9-]*)\s+(.+)$", street)
    addr = {"streetNumber": m.group(1) if m else "", "streetInfo": m.group(2) if m else street, "location": a.get("unit", ""),
            "city": a.get("city", ""), "state": a.get("state", ""), "postalCode": digits(a.get("zip", ""))[:5]}
    body = {"displayName": (a.get("name") or "GlobaleSIM customer")[:40], "address": addr}
    n = phone_id.split(":", 1)[1]
    v = sinch_num(f"/activeNumbers/{n}/emergencyAddress:validate", body, "POST")
    res = v.get("validationResult") or ""
    if res == "NO_MATCH": raise ApiError(400, "911 address not found — check the street, city and ZIP")
    if v.get("validatedAddress"): body["address"] = {**addr, **{k: x for k, x in v["validatedAddress"].items() if x}}
    sinch_num(f"/activeNumbers/{n}/emergencyAddress:provision", body, "POST")
    return phone_id

def sinch_e911_off(phone_id):
    sinch_num(f"/activeNumbers/{phone_id.split(':', 1)[1]}/emergencyAddress:deprovision", {}, "POST")

_SINCH_SEEN = {}     # numbers we showed from Sinch's list (number -> when): buying one goes straight to Sinch

def sinch_adopt(say=print):
    """Numbers bought by hand in the Sinch dashboard: connect them to our trunk and add them to the pool (ready now)."""
    tid = sinch_trunk_id(); found, tok = [], ""
    while True:
        r = sinch_num("/activeNumbers?" + urllib.parse.urlencode({"regionCode": "US", "type": "LOCAL", "pageSize": "100", **({"pageToken": tok} if tok else {})}))
        found += r.get("activeNumbers") or []; tok = r.get("nextPageToken") or ""
        if not tok: break
    added = 0
    with _lock, db() as con:
        for n in found:
            d = digits(n.get("phoneNumber"))
            if len(d) != 11 or (C.get("did_alias") or {}).get(d): continue          # the backup alias number stays as it is
            vc = n.get("voiceConfiguration") or {}
            if vc.get("type") != "EST" or str(vc.get("trunkId") or "") != tid:
                try: sinch_num(f"/activeNumbers/+{d}", {"voiceConfiguration": {"type": "EST", "trunkId": tid}}, "PATCH"); say(f"  {d}: connected to our trunk")
                except ApiError as e: say(f"  {d}: could not connect it to the trunk — {e.msg}"); continue
            used = con.execute("SELECT 1 FROM customers WHERE did=? UNION SELECT 1 FROM departments WHERE did=? UNION SELECT 1 FROM stock WHERE number=?", (d, d, d)).fetchone()
            if used: say(f"  {d}: already in use or in the pool"); continue
            con.execute("INSERT INTO stock (number, phone_id, bought_at, note, available_at) VALUES (?,?,?,?,?)", (d, "sinch:+" + d, iso(now()), "Sinch", iso(now())))
            event(con, "admin", "stock_adopt", d + " (Sinch)"); added += 1; say(f"  {d}: added to the pool")
        con.commit()
    say(f"Sinch: {len(found)} number(s) found, {added} added to the pool.")
    return added

def telnyx_adopt_new(say=print):
    """Numbers bought in the Telnyx portal AFTER automatic adding was turned on: connect them to this server and add
    them to the pool. Numbers that were already in the account before stay 'Not linked' until you move them yourself."""
    if not C["telnyx_api_key"]: return 0
    mark = os.path.join(C["data_dir"], "auto_adopt_since")
    if not os.path.exists(mark):
        with open(mark, "w") as f: f.write(iso(now()))
    since = open(mark).read().strip()[:19].replace("T", " ")
    skip = {digits(C.get("company_did") or "")} | {digits(v) for v in (C.get("did_alias") or {}).values()} | set((C.get("did_alias") or {}).keys())
    added = 0
    for n in telnyx_all("/phone_numbers"):
        d = digits(n.get("phone_number")); bought = str(n.get("purchased_at") or n.get("created_at") or "")[:19].replace("T", " ")
        if len(d) != 11 or d in skip or not bought or bought < since or not n.get("id"): continue
        # numbers being ported in (or just ported) belong to a customer already — never put those in the pool
        if str(n.get("status") or "active") != "active" or "port" in str(n.get("source_type") or n.get("number_type_source") or "").lower(): continue
        with _lock, db() as con:
            if con.execute("SELECT 1 FROM customers WHERE did=? UNION SELECT 1 FROM stock WHERE number=? UNION SELECT 1 FROM departments WHERE did=? UNION SELECT 1 FROM settings WHERE k=?", (d, d, d, "fax_did_" + d)).fetchone(): continue
            pid = str(n["id"])
            try:
                if C["telnyx_connection_id"] and str(n.get("connection_id") or "") != str(C["telnyx_connection_id"]):
                    telnyx("PATCH", f"/phone_numbers/{pid}", {"connection_id": C["telnyx_connection_id"]})
            except ApiError as e: say(f"  {d}: could not connect it to this server — {e.msg[:120]}"); continue
            try: sms_attach(pid)
            except Exception: pass
            con.execute("INSERT INTO stock (number, phone_id, bought_at, note, available_at) VALUES (?,?,?,?,?)", (d, pid, iso(now()), "Telnyx portal", iso(now())))
            event(con, "admin", "stock_adopt", d + " (Telnyx, automatic)"); con.commit(); added += 1; say(f"  {d}: added to the pool (Telnyx)")
    return added

def intl_pending_check(say=print):
    """Second numbers that were waiting for Telnyx approval: once active, connect them to their line. Returns how many."""
    if not C["telnyx_api_key"]: return 0
    n = 0
    with _lock, db() as con:
        for c in con.execute("SELECT * FROM customers WHERE did2_pending IS NOT NULL AND did2 IS NULL").fetchall():
            try: pid = telnyx_phone_id(c["did2_pending"])
            except ApiError: continue
            if not pid: continue
            con.execute("UPDATE customers SET did2=?, phone_id2=?, did2_pending=NULL WHERE sip_user=?", (c["did2_pending"], pid, c["sip_user"]))
            event(con, c["sip_user"], "did2", f"{c['did2_cc']} {c['did2_pending']} approved by Telnyx — connected"); con.commit(); n += 1
            say(f"  {c['did2_pending']}: approved, connected to {c['email']}")
            notify_site("did2_ready", {"email": c["email"], "country": c["did2_cc"], "did2": c["did2_pending"]})
    return n

def auto_adopt(say=print):
    """Both carriers: new numbers bought in their portals join the pool by themselves (cron every 5 min + admin button)."""
    out = {"telnyx": 0, "sinch": 0, "voipms": 0, "errors": []}
    try: intl_pending_check(say)
    except Exception as e: out["errors"].append("pending numbers: " + str(e)[:150])
    try: out["telnyx"] = telnyx_adopt_new(say)
    except ApiError as e: out["errors"].append("Telnyx: " + e.msg[:150])
    if sinch_on():
        try: out["sinch"] = sinch_adopt(say)
        except ApiError as e: out["errors"].append("Sinch: " + e.msg[:150])
    if voipms_on():
        try: out["voipms"] = voipms_adopt(say)
        except ApiError as e: out["errors"].append("VoIP.ms: " + e.msg[:150])
    return out

# ---------------------------------------------------------------- carrier watch (outage alarm)
def watch_targets(con):
    """(telnyx number, sinch number) to test, 11 digits each ('' when there is none)."""
    W = C["watch"]
    # Only spare pool numbers (best: one set in watch.telnyx_did, which is then never sold). Never a customer's or a
    # department's number: the test call ended as a missed call on real phones every 5 minutes. No spare number = no test.
    t = digits(W.get("telnyx_did") or "")
    if len(t) == 10: t = "1" + t
    if not t:
        r = next((r for r in con.execute("SELECT number d, phone_id p FROM stock ORDER BY number")
                  if r["p"] and not is_alt(r["p"]) and len(digits(r["d"])) == 11), None)
        if r: t = digits(r["d"])
    s_ = digits(W.get("sinch_did") or "")
    if not s_:
        r = next((r for r in con.execute("SELECT number d, phone_id p FROM stock ORDER BY number") if is_sinch(r["p"])), None)
        if r: s_ = digits(r["d"])
    if C.get("backup_ep") and C.get("backup_did"): s_ = digits(C["backup_did"])
    return t, s_

def backup_name():
    """Name of the backup carrier the watch tests: 'voipms' when it is set up, else 'sinch'."""
    return C.get("backup_ep") or "sinch"

def watch_send(name, via, to, frm):
    """Start a test call to `to` through trunk `via` with caller ID `frm` (Asterisk call file, rings 25 s, never answered)."""
    body = f"Channel: PJSIP/{'' if via == 'voipms' else '+'}{to}@{via}\nCallerID: <{frm}>\nMaxRetries: 0\nWaitTime: 25\nApplication: Wait\nData: 1\nArchive: no\n"
    tmp = f"/var/spool/asterisk/tmp-gswatch-{name}"; out = f"/var/spool/asterisk/outgoing/gswatch-{name}.call"
    with open(tmp, "w") as f: f.write(body)
    os.rename(tmp, out)

def carrier_status(con):
    return json.loads(setting(con, "carrier_status") or "{}")

def watch_from(con, t):
    """Caller ID for the Telnyx loop test: watch.from_did, else another of our Telnyx numbers (pool first, then a department, then a line)."""
    f = digits((C["watch"].get("from_did") or ""))
    if len(f) == 10: f = "1" + f
    if f: return f
    for q in ("SELECT number d, phone_id p FROM stock ORDER BY number",
              "SELECT did d, phone_id p FROM departments WHERE did<>'' ORDER BY id",
              "SELECT did d, phone_id p FROM customers WHERE did<>'' AND status='active' ORDER BY id"):
        try:
            for r in con.execute(q):
                d = digits(r["d"]); d = ("1" + d) if len(d) == 10 else d
                if len(d) == 11 and d != t and not is_alt(r["p"]): return d
        except sqlite3.Error: continue
    return ""

def watch_due(con, force=False):
    """Time for a test round? Every watch.every_min minutes; every watch.retry_min minutes while a test is failing."""
    if force: return True
    W = C["watch"]
    if not W.get("enabled"): return False
    last = float(setting(con, "watch_last") or 0); gap = time.time() - last
    cs = carrier_status(con)
    failing = any((cs.get(k) or {}).get("fails", 0) > 0 for k in (("telnyx",) if W.get("loop", True) else cs.keys()))
    return gap >= max(5, int(W.get("every_min", 120))) * 60 - 30 or (failing and gap >= max(1, int(W.get("retry_min", 5))) * 60 - 30)

def watch_run(force=False):
    """One round (cron every 5 min decides if it is due; "Test now" in the admin forces one): test incoming calls; alert on outage / recovery."""
    import fcntl
    W = C["watch"]
    lockf = open(os.path.join(os.path.dirname(C["db"]), "watch.lock"), "w")
    try: fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError: return {"busy": True}                       # a round is already running
    with _lock, db() as con:
        if not watch_due(con, force): return {}
        t, sn = watch_targets(con)
        frm = watch_from(con, t) if W.get("loop", True) else ""
    plan = []
    bk = backup_name()
    if W.get("loop", True):
        if t and frm: plan = [("telnyx", "carrier", t, frm)]       # a Telnyx number called out through Telnyx: comes back in like any call
    elif t and sn and (C.get("backup_ep") or C.get("sinch_host")):
        plan = [("telnyx", bk, t, sn), (bk, "carrier", sn, t)]      # Telnyx number called via the backup carrier, and the other way
    if not plan: return {}
    with _lock, db() as con:
        set_setting(con, "watch_last", str(time.time()))
        for name, via, to, frm in plan:
            set_setting(con, "watch_probe_" + name, json.dumps({"to": to, "from": frm, "at": time.time()}))
        con.commit()
    for name, via, to, frm in plan:
        try: watch_send(name, via, to, frm)
        except OSError as e: sys.stderr.write(f"watch {name}: {e}\n")
    time.sleep(35)
    res = {}
    with _lock, db() as con:
        st = carrier_status(con); changed = []
        for name, via, to, frm in plan:
            sent = json.loads(setting(con, "watch_probe_" + name) or "{}").get("at", 0)
            ok = float(setting(con, "watch_hit_" + name) or 0) >= float(sent)
            cur = st.get(name) or {"state": "unknown", "fails": 0, "since": iso(now())}
            cur["fails"] = 0 if ok else cur.get("fails", 0) + 1; cur["checked"] = iso(now()); cur["number"] = to
            if ok: cur["ever_ok"] = True
            # no alarm until the test has worked once (e.g. a carrier still on trial can't place the test call yet)
            new = "ok" if ok else ("down" if cur.get("ever_ok") and cur["fails"] >= int(W.get("fails_to_alert", 2)) else cur.get("state", "unknown"))
            if new != cur.get("state"):
                if not (cur.get("state") == "unknown" and new == "ok"): changed.append((name, new))
                cur["state"] = new; cur["since"] = iso(now())
                event(con, "admin", "carrier_" + new, f"{name}: incoming test call to {to} " + ("works again" if new == "ok" else "failed twice"))
            st[name] = cur; res[name] = ok
        set_setting(con, "carrier_status", json.dumps(st)); con.commit()
    for name, new in changed:
        label = {"telnyx": "Telnyx", "voipms": "VoIP.ms"}.get(name, "Sinch")
        if new == "down":
            subj = f"OUTAGE: incoming calls on {label} numbers are failing"
            text = (f"The test call to a {label} number ({st[name]['number']}) did not reach the voice server twice in a row "
                    f"(checked {st[name]['checked']} UTC).\n\nCustomers whose number is on {label} may not receive calls. "
                    "Outgoing calls fail over to the other carrier automatically.\n\nWhat to do: check the carrier's status page, "
                    "open a ticket with them, and send the outage notice to affected customers from /phone-admin (Numbers).")
        else:
            subj = f"Restored: incoming calls on {label} numbers work again"
            text = f"The test call to {st[name]['number']} reached the voice server again at {st[name]['checked']} UTC."
        notify_site("alert", {"subject": subj, "text": text})
    return res

def outage_customers(con, carrier):
    """Active lines whose number is on `carrier` ('telnyx'/'sinch'/'voipms'): email + number, one per account."""
    out, seen = [], set()
    for r in con.execute("SELECT email, did, phone_id FROM customers WHERE status='active' AND did<>'' AND email<>''"):
        if carrier_of(r["phone_id"]) == carrier and r["email"].lower() not in seen:
            seen.add(r["email"].lower()); out.append({"email": r["email"], "number": r["did"]})
    return out

def via_of(con, cid):
    """'sinch' / 'voipms' when the caller ID is one of our numbers there: those calls go out through that carrier first (911 too)."""
    d = digits(cid)
    if not d: return ""
    for t in ("customers", "departments", "stock"):
        col = "number" if t == "stock" else "did"
        try:
            r = con.execute(f"SELECT phone_id FROM {t} WHERE {col}=? LIMIT 1", (d,)).fetchone()
        except sqlite3.Error: continue
        if r and is_alt(r["phone_id"]): return carrier_of(r["phone_id"])
    return ""

def telnyx_available(params):
    """Numbers Telnyx can sell us. No exact match (error 10031): ask again for the closest ones (best_effort);
    still nothing: an empty list, not an error."""
    try: return telnyx("GET", "/available_phone_numbers?" + urllib.parse.urlencode(params))
    except ApiError as e:
        if "10031" not in e.msg: raise
    try: return telnyx("GET", "/available_phone_numbers?" + urllib.parse.urlencode({**params, "filter[best_effort]": "true"}))
    except ApiError as e:
        if "10031" in e.msg: return {"data": []}
        raise

def telnyx_search(area_code="", contains="", limit=10):
    params = {"filter[country_code]": "US", "filter[features][]": "voice", "filter[limit]": str(limit)}
    if area_code: params["filter[national_destination_code]"] = digits(area_code)[:3]
    if contains: params["filter[phone_number][contains]"] = digits(contains)
    out = []
    if C["telnyx_api_key"]:
        try:
            r = telnyx_available(params)
            out = [n.get("phone_number") for n in r.get("data", []) if n.get("phone_number")]
        except ApiError as e:
            if not (sinch_on() or voipms_on()): raise
            sys.stderr.write(f"telnyx search: {e.msg}\n")
    if sinch_on() and C.get("sinch_sell") and not contains and len(out) < limit:          # Sinch numbers fill the rest of the list
        have = {digits(x) for x in out}
        extra = [d for d in sinch_search(area_code, limit) if d not in have][:limit - len(out)]
        _SINCH_SEEN.update({d: time.time() for d in extra}); out += ["+" + d for d in extra]
    if voipms_on() and C.get("voipms_sell") and len(out) < limit:          # VoIP.ms numbers fill the rest too
        have = {digits(x) for x in out}
        extra = [d for d in voipms_search(area_code, limit, contains) if d not in have][:limit - len(out)]
        _VOIPMS_SEEN.update({d: time.time() for d in extra}); out += ["+" + d for d in extra]
    return out

def telnyx_phone_id(did, tries=1):
    """Telnyx id of one of our numbers, looked up by the number itself ('' if not in the account).
    tries>1 right after buying: number orders take a few seconds to finish."""
    for i in range(tries):
        r = telnyx("GET", "/phone_numbers?filter[phone_number]=" + urllib.parse.quote("+" + digits(did)) + "&page[size]=1")
        for n in r.get("data") or []:
            if digits(n.get("phone_number")) == digits(did) and n.get("id"): return str(n.get("id"))
        if i < tries - 1: time.sleep(2)
    return ""

def telnyx_backup(phone_id, to):
    """Backup number: Telnyx sends calls there by itself when our voice server can't be reached (on-failure).
    to = 11 digits, or '' to turn it off."""
    if is_alt(phone_id):
        if not to: return
        raise ApiError(400, "the backup cell number isn't available on this number yet")
    cf = {"call_forwarding_enabled": True, "forwards_to": "+" + to, "forwarding_type": "on-failure"} if to else {"call_forwarding_enabled": False}
    telnyx("PATCH", f"/phone_numbers/{phone_id}/voice", {"call_forwarding": cf})

def telnyx_buy(num, area_code="", taken=()):
    """Buy num (11 digits) from Telnyx, or from Sinch when Telnyx doesn't have it (a number shown from Sinch's list,
    or nothing left in that area code at Telnyx). Returns (num, phone_id)."""
    vsell = voipms_on() and C.get("voipms_sell")
    if num and voipms_on() and time.time() - _VOIPMS_SEEN.get(num, 0) < 3600 and num not in taken:    # a number shown from VoIP.ms's list (customer or admin)
        try: return voipms_buy(num)
        except ApiError as e: sys.stderr.write(f"voipms buy {num}: {e.msg}\n")
    if num and sinch_on() and C.get("sinch_sell") and time.time() - _SINCH_SEEN.get(num, 0) < 3600 and num not in taken:
        try: return sinch_rent(num)
        except ApiError as e: sys.stderr.write(f"sinch rent {num}: {e.msg}\n")
    try:
        if not C["telnyx_api_key"]: raise ApiError(409, "no telnyx")
        return _telnyx_buy(num, area_code, taken)
    except ApiError:
        if not ((sinch_on() and C.get("sinch_sell")) or vsell): raise
    if vsell:                                   # Telnyx has none: same area code at VoIP.ms
        for d in voipms_search(digits(area_code)[:3] or (num[1:4] if num else ""), 5):
            if d in taken: continue
            try: return voipms_buy(d)
            except ApiError as e: sys.stderr.write(f"voipms buy {d}: {e.msg}\n")
    if not (sinch_on() and C.get("sinch_sell")): raise ApiError(409, "no number available in that area code — try another")
    if num and num not in taken:
        try: return sinch_rent(num)
        except ApiError as e: sys.stderr.write(f"sinch rent {num}: {e.msg}\n")
    ac = digits(area_code)[:3] or (num[1:4] if num else "")
    if ac:
        try: return sinch_rent("", ac)
        except ApiError as e: sys.stderr.write(f"sinch rentAny {ac}: {e.msg}\n")
    raise ApiError(409, "no number available in that area code — try another")

def _telnyx_buy(num, area_code="", taken=()):
    tried, candidates = set(), [num] if num else []
    if not candidates or area_code:
        try: candidates += [digits(n.get("phone_number")) for n in telnyx_available({"filter[country_code]": "US", "filter[features][]": "voice",
                            "filter[limit]": "5", "filter[national_destination_code]": digits(area_code or num[1:4])[:3]}).get("data", []) if n.get("phone_number")]
        except ApiError: pass
    for n in candidates:
        if not n or n in tried or n in taken: continue
        tried.add(n)
        try:
            r = telnyx("POST", "/number_orders", {"phone_numbers": [{"phone_number": "+" + n}], "connection_id": C["telnyx_connection_id"]})
        except ApiError:
            continue
        if ((r.get("data") or {}).get("status") or "") in ("failure", "failed"): continue
        pid = telnyx_phone_id(n, tries=12)
        if pid: return n, pid
    raise ApiError(409, "no number available in that area code — try another")

def get_number(con, want, area, taken):
    """A number for a new line: the picked one or one from the same area code — from our pool first (ready now, already paid).
    Pool numbers still resting after a previous owner are only used when picked by number."""
    ac = digits(area)[:3] or (want[1:4] if want else "")
    ready = "SELECT * FROM stock WHERE number LIKE ? AND COALESCE(available_at,'')<=?" + sell_sql() + " ORDER BY bought_at LIMIT 1"
    st = con.execute("SELECT * FROM stock WHERE number=?", (want,)).fetchone() if want else None
    if st and (not sellable(st["phone_id"]) or st["number"] in watch_reserved()): raise ApiError(409, "that number is not available — pick another")
    if not st and not want and ac:
        st = con.execute(ready, ("1" + ac + "%", iso(now()))).fetchone()
    if not st:
        try: return telnyx_buy(want, area, taken)
        except ApiError:                              # picked number gone and none to buy: a pool number in the same area code
            st = con.execute(ready, ("1" + ac + "%", iso(now()))).fetchone() if ac else None
            if not st: raise
    con.execute("DELETE FROM stock WHERE number=?", (st["number"],))
    return st["number"], st["phone_id"]

def channel_cost(n):
    left, cost = int(n or 0), 0.0
    for size, price in C["rates"]["channel_tiers"]:
        k = min(left, size); cost += k * price; left -= k
        if left <= 0: break
    return round(cost, 2)

def telnyx_all(path):
    out, page = [], 1
    while page <= 20:
        r = telnyx("GET", path + ("&" if "?" in path else "?") + f"page[number]={page}&page[size]=250")
        out += r.get("data") or []
        tp = ((r.get("meta") or {}).get("total_pages")) or 1
        if page >= tp: break
        page += 1
    return out

def telnyx_channels(n=None):
    """Incoming channels (unlimited incoming minutes, shared by every number on channel billing). n=None reads, else sets."""
    for path in ("/inbound_channels", "/phone_numbers/inbound_channels"):
        try:
            r = telnyx("GET", path) if n is None else telnyx("PATCH", path, {"channels": int(n)})
            d = r.get("data") or {}
            if isinstance(d, list): d = d[0] if d else {}
            return int(d.get("channels") or 0)
        except ApiError as e:
            if "404" not in e.msg and "not found" not in e.msg.lower() and path == "/inbound_channels": raise
            last = e
    raise last

def peak_incoming(con, days=30):
    """Most incoming calls at the same time in the last N days (ringing counted as ~15 s) — what channels must cover."""
    since = iso(now() - dt.timedelta(days=days)); ev = []
    for r in con.execute("SELECT started_at, billsec FROM calls WHERE direction='in' AND started_at>=?", (since,)):
        try: t = dt.datetime.fromisoformat(str(r["started_at"]).replace("Z", "").replace("T", " ")).timestamp()
        except ValueError: continue
        ev += [(t, 1), (t + 15 + max(0, int(r["billsec"] or 0)), -1)]
    cur = peak = 0
    for _, d in sorted(ev, key=lambda x: (x[0], x[1])):
        cur += d; peak = max(peak, cur)
    return peak

def line_costs(con):
    """This period's Telnyx cost per line and per company (list prices): minutes in/out + number + 911."""
    R = C["rates"]; lines = []
    for c in con.execute("SELECT * FROM customers WHERE status<>'canceled' OR did IS NOT NULL"):
        co = co_of(con, c)
        ps = period_start((co["period_anchor"] if co else c["period_anchor"]) or c["created_at"]).isoformat()
        mi = {r["direction"]: r["m"] for r in con.execute("SELECT direction, COALESCE(SUM(minutes),0) m FROM calls WHERE sip_user=? AND started_at>=? GROUP BY direction", (c["sip_user"], ps))}
        cost = mi.get("in", 0) * R["in"] + mi.get("out", 0) * R["out"] + (R["number"] if c["did"] else 0) + (R["e911"] if c["e911"] else 0)
        lines.append({"sip_user": c["sip_user"], "email": c["email"], "did": c["did"] or "", "plan": c["plan"], "status": c["status"], "company_id": c["company_id"],
                      "ext": c["ext"] or "", "since": ps, "billing": c["billing"] or "paypal", "min_in": mi.get("in", 0), "min_out": mi.get("out", 0), "cost": round(cost, 2)})
    cos = {}
    for l in lines:
        if l["company_id"]:
            k = cos.setdefault(l["company_id"], {"company_id": l["company_id"], "min_in": 0, "min_out": 0, "cost": 0.0, "lines": 0})
            k["min_in"] += l["min_in"]; k["min_out"] += l["min_out"]; k["cost"] = round(k["cost"] + l["cost"], 2); k["lines"] += 1
    return lines, list(cos.values())

def telnyx_e911(phone_id, a):
    """a = {name, street, unit, city, state, zip}. Returns address id (911 enabled) or raises ApiError."""
    if is_sinch(phone_id): return sinch_e911(phone_id, a)
    if is_voipms(phone_id): return voipms_e911(phone_id, a)
    first, _, last = (a.get("name") or "").strip().partition(" ")
    r = telnyx("POST", "/addresses", {"first_name": first or "Customer", "last_name": last or first or "Customer",
                                       "business_name": a.get("name") or "GlobaleSIM customer", "street_address": a.get("street", ""),
                                       "extended_address": a.get("unit", ""), "locality": a.get("city", ""), "administrative_area": a.get("state", ""),
                                       "postal_code": a.get("zip", ""), "country_code": "US"})
    aid = (r.get("data") or {}).get("id")
    if not aid: raise ApiError(502, "telnyx: address not created")
    telnyx("POST", f"/phone_numbers/{phone_id}/actions/enable_emergency", {"emergency_enabled": True, "emergency_address_id": str(aid)})
    return str(aid)

def e911_off(phone_id, address_id=""):
    """Turn 911 off on a number (it must never send help to the previous owner's address)."""
    if is_sinch(phone_id): sinch_e911_off(phone_id); return True
    if is_voipms(phone_id): voipms_e911_off(phone_id); return True
    try: telnyx("PATCH", f"/phone_numbers/{phone_id}/voice", {"emergency": {"emergency_enabled": False}}); return True
    except ApiError:
        if not address_id: raise
    telnyx("POST", f"/phone_numbers/{phone_id}/actions/enable_emergency", {"emergency_enabled": False, "emergency_address_id": str(address_id)})
    return True

def to_pool(con, c, why):
    """Take the number off a line and keep it in our pool: Telnyx bills by the month, so returning it saves nothing.
    911 is switched off; the number rests pool_rest_days before a new customer is offered it."""
    if not c["did"]: return True
    if c["phone_id"] and c["e911"]:
        try: e911_off(c["phone_id"], c["e911_address_id"] or "")
        except ApiError as e: event(con, c["sip_user"], "e911_failed", "could not turn 911 off on " + c["did"] + ": " + e.msg[:150])
    if c["phone_id"] and C["telnyx_api_key"] and c["backup_to"]:     # the next owner's calls must never ring this person's cell
        try: telnyx_backup(c["phone_id"], "")
        except ApiError as e: event(con, c["sip_user"], "backup_failed", "could not turn the backup number off on " + c["did"] + ": " + e.msg[:150])
    rest = now() + dt.timedelta(days=int(C.get("pool_rest_days", 30)))
    con.execute("INSERT OR REPLACE INTO stock (number, phone_id, bought_at, note, available_at, prev_email) VALUES (?,?,?,?,?,?)",
                (c["did"], c["phone_id"] or "", iso(now()), why[:80], iso(rest), c["email"]))
    con.execute("UPDATE customers SET did=NULL, phone_id=NULL, number_id=NULL, e911=0, e911_address_id=NULL, backup_to=NULL WHERE sip_user=? AND did=?", (c["sip_user"], c["did"]))
    event(con, c["sip_user"], "pooled", f"{c['did']} {why}")
    return True

def release_number(con, c, why):
    """Line closes: its number goes to our pool (see to_pool), the line is canceled. A second (international) number is released."""
    to_pool(con, c, why)
    if c["did2"] or c["did2_pending"]: drop_did2(con, c, why)
    con.execute("UPDATE customers SET status='canceled', note=? WHERE sip_user=?", (why, c["sip_user"]))
    event(con, c["sip_user"], "released", f"{c['did']} {why}")
    return True

def daily_main():
    """Cron: release numbers of lines unpaid for more than 30 days."""
    with _lock, db() as con:
        cutoff = iso(now() - dt.timedelta(days=30))
        for c in con.execute("SELECT * FROM customers WHERE status='suspended' AND note LIKE 'unpaid%' AND paused_at IS NOT NULL AND paused_at < ?", (cutoff,)).fetchall():
            release_number(con, c, "released after 30 days unpaid")
        for co in con.execute("SELECT * FROM companies WHERE status='suspended' AND note LIKE 'unpaid%' AND paused_at IS NOT NULL AND paused_at < ?", (cutoff,)).fetchall():
            for m in co_members(con, co["id"]):
                if m["did"]: release_number(con, m, "company released after 30 days unpaid")
                con.execute("UPDATE customers SET status='canceled' WHERE sip_user=?", (m["sip_user"],))
            con.execute("UPDATE companies SET status='canceled' WHERE id=?", (co["id"],))
        for v in con.execute("SELECT * FROM voicemails WHERE created_at < ?", (iso(now() - dt.timedelta(days=60)),)).fetchall():
            try: os.remove(v["file"])
            except OSError: pass
            con.execute("DELETE FROM voicemails WHERE id=?", (v["id"],))
        con.execute("UPDATE customers SET web_pass=NULL, web_exp=NULL WHERE web_exp IS NOT NULL AND web_exp < ?", (iso(now()),))
        con.commit(); write_pjsip(con)

# ---------------------------------------------------------------- business phone system
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

def biz_closed(co, t=None):
    """hours_json = {"tz":"America/Chicago","days":{"mon":["09:00","17:00"],...}} — a day missing = closed all day."""
    h = json.loads(co["hours_json"] or "{}")
    if not h.get("enabled"): return False
    try:
        from zoneinfo import ZoneInfo
        lt = (t or now()).astimezone(ZoneInfo(h.get("tz") or "America/Chicago"))
    except Exception:
        lt = (t or now())
    span = (h.get("days") or {}).get(DAYS[lt.weekday()])
    if not span or len(span) != 2: return True
    hm = lt.strftime("%H:%M")
    return not (span[0] <= hm < span[1])

EXT_CLOSED_TEXT = "The person you are calling is not available right now. Please leave a voicemail after the tone, and they will call you back."

def ext_closed(co, t=None):
    """After hours for the extensions' own direct numbers (not the main number / departments):
    hours_json["ext"] = {"enabled": true, "from": "06:00", "to": "19:00"} in the company's time zone, every day.
    Outside that window a call to someone's direct number goes straight to their voicemail (emailed to them)."""
    e = (json.loads(co["hours_json"] or "{}").get("ext")) or {}
    if not e.get("enabled"): return False
    try:
        from zoneinfo import ZoneInfo
        lt = (t or now()).astimezone(ZoneInfo(json.loads(co["hours_json"] or "{}").get("tz") or "America/Chicago"))
    except Exception:
        lt = (t or now())
    f, to, hm = str(e.get("from") or "06:00"), str(e.get("to") or "19:00"), lt.strftime("%H:%M")
    return not (f <= hm < to) if f < to else (to <= hm < f)

def greet_file(co_id, kind):
    return os.path.join(C["data_dir"], "greet", f"co{co_id}-{kind}")

VOICES = [  # id, label, language — only those whose model is installed are offered
    ("en_US-lessac-medium", "Lessac — female, US English", "en"), ("en_US-amy-medium", "Amy — female, US English", "en"),
    ("en_US-ryan-high", "Ryan — male, US English", "en"), ("en_US-joe-medium", "Joe — male, US English", "en"),
    ("es_MX-claude-high", "Claude — Spanish (Mexico)", "es"), ("es_ES-davefx-medium", "Dave — male, Spanish (Spain)", "es"),
    ("pt_BR-faber-medium", "Faber — male, Portuguese (Brazil)", "pt"), ("fr_FR-siwis-medium", "Siwis — female, French", "fr"),
]

# Premium voices: Google Chirp 3 HD — id "g:<language>-Chirp3-HD-<name>"
GOOGLE_LANGS = [("en-US", "en", "US English"), ("en-GB", "en", "British English"), ("es-US", "es", "Spanish (US)"),
                ("pt-BR", "pt", "Portuguese (Brazil)"), ("fr-FR", "fr", "French")]
GOOGLE_NAMES = [("Aoede", "female"), ("Kore", "female"), ("Leda", "female"), ("Zephyr", "female"),
                ("Charon", "male"), ("Puck", "male"), ("Orus", "male"), ("Fenrir", "male")]

def voices():
    out = []
    if C.get("google_tts_key"):
        for lc, lg, lname in GOOGLE_LANGS:
            for n, sex in GOOGLE_NAMES:
                out.append({"id": f"g:{lc}-Chirp3-HD-{n}", "label": f"{n} — {sex}, {lname}", "lang": lg, "group": "Premium voices"})
    out += [{"id": v, "label": lab, "lang": lg, "group": "Standard voices (free)"} for v, lab, lg in VOICES
            if os.path.exists(os.path.join(C["piper_dir"], "voices", v + ".onnx")) and os.path.exists(os.path.join(C["piper_dir"], "piper"))]
    return out

def google_tts(text, voice, out_wav):
    """Google Cloud Text-to-Speech → WAV file. voice = 'g:en-US-Chirp3-HD-Aoede'."""
    import base64
    name = voice[2:]; lc = "-".join(name.split("-")[:2])
    body = {"input": {"text": text[:1500]}, "voice": {"languageCode": lc, "name": name},
            "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": 24000}}
    req = urllib.request.Request("https://texttospeech.googleapis.com/v1/text:synthesize?key=" + urllib.parse.quote(C["google_tts_key"]),
                                 data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r: audio = json.loads(r.read()).get("audioContent")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"google tts {e.code}: " + e.read().decode(errors="replace")[:300])
    if not audio: raise RuntimeError("google tts: no audio")
    with open(out_wav, "wb") as f: f.write(base64.b64decode(audio))

def default_voice(lang):
    for v in voices():
        if v["lang"] == lang: return v["id"]
    return ""

def to_8k(src, path_noext, max_secs=120):
    """Any audio (wav/mp3/webm/ogg/m4a) → 8 kHz mono 16-bit WAV for Asterisk, loudness evened out."""
    out = path_noext + ".wav"
    if subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-ac", "1", "-ar", "8000", "-sample_fmt", "s16", "-af", "loudnorm=I=-18:TP=-2", "-t", str(int(max_secs)), out],
                      timeout=60, capture_output=True).returncode == 0: return True
    return subprocess.run(["sox", src, "-r", "8000", "-c", "1", "-b", "16", out], timeout=60, capture_output=True).returncode == 0

def tts(text, path_noext, lang="en", voice=""):
    """Text → 8 kHz mono WAV that Asterisk plays: a natural Piper voice when installed, espeak-ng otherwise."""
    voice = voice if any(v["id"] == voice for v in voices()) else default_voice(lang)
    if voice.startswith("g:"):                       # premium (Google); on any problem fall back to the free voices
        os.makedirs(os.path.dirname(path_noext), exist_ok=True)
        raw = path_noext + ".g.wav"
        try:
            google_tts(text, voice, raw)
            if to_8k(raw, path_noext): return True
        except Exception as e:
            sys.stderr.write("google tts %r\n" % e)
        finally:
            try: os.remove(raw)
            except OSError: pass
        voice = next((v["id"] for v in voices() if v["lang"] == lang and not v["id"].startswith("g:")), "")
    if voice:
        os.makedirs(os.path.dirname(path_noext), exist_ok=True)
        raw = path_noext + ".piper.wav"
        try:
            subprocess.run([os.path.join(C["piper_dir"], "piper"), "-m", os.path.join(C["piper_dir"], "voices", voice + ".onnx"), "-f", raw],
                           input=text[:1500].encode(), check=True, timeout=60, capture_output=True)
            if to_8k(raw, path_noext): return True
        except Exception as e:
            sys.stderr.write("piper %r\n" % e)
        finally:
            try: os.remove(raw)
            except OSError: pass
    voice = {"en": "en-us+f3", "pt": "pt-br+f3", "es": "es-419+f3", "fr": "fr-fr+f3"}.get(lang, "en-us+f3")
    os.makedirs(os.path.dirname(path_noext), exist_ok=True)
    raw = path_noext + ".tts.wav"
    try:
        subprocess.run([C["tts_cmd"], "-v", voice, "-s", "150", "-w", raw, text[:1500]], check=True, timeout=30, capture_output=True)
        subprocess.run(["sox", raw, "-r", "8000", "-c", "1", "-b", "16", path_noext + ".wav"], check=True, timeout=30, capture_output=True)
        return True
    except Exception as e:
        sys.stderr.write("tts %r\n" % e); return False
    finally:
        try: os.remove(raw)
        except OSError: pass

def default_greeting(co, ivr):
    parts = [f"Thank you for calling {co['name']}."]
    for d in sorted((ivr.get("options") or {}).keys()):
        lab = (ivr["options"][d].get("label") or "").strip()
        if lab: parts.append(f"For {lab}, press {d}.")
    parts.append("If you know your party's extension, you may dial it at any time.")
    return " ".join(parts)

def notify_site(kind, data):
    if not C["notify_url"]: return
    try:
        req = urllib.request.Request(C["notify_url"], data=json.dumps(dict(data, kind=kind)).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-GS-Token": C["notify_token"] or C["api_token"]})
        urllib.request.urlopen(req, timeout=6).read()
    except Exception as e:
        sys.stderr.write("notify %s %r\n" % (kind, e))

def geo_fresh(con, u, max_age=180):
    """The phone's own location sent by the app for an emergency call (last few minutes), or None."""
    r = con.execute("SELECT * FROM geo911 WHERE sip_user=?", (u,)).fetchone()
    return r if r and time.time() - float(r["at"] or 0) <= max_age else None

def geo_text(g):
    """'near 1601 W University Dr, McKinney TX (33.19876, -96.63912, ±12 m) https://maps.google.com/?q=…'"""
    if not g: return ""
    pt = f"{g['lat']:.6f}, {g['lon']:.6f}"
    return ((g["address"] + " — ") if g["address"] else "") + f"GPS {pt}" + (f" (±{int(g['acc'])} m)" if g["acc"] else "") + \
           f"  https://maps.google.com/?q={g['lat']:.6f},{g['lon']:.6f}"

def notify_detached(kind, data):
    """Send a site notification from a child process so the caller (an AGI on an emergency call) never waits for it."""
    try:
        if os.fork() != 0: return
    except OSError:
        return notify_site(kind, data)
    try:
        fd = os.open(os.devnull, os.O_RDWR)
        for n in (0, 1, 2): os.dup2(fd, n)                 # let Asterisk see the AGI finish right away
        os.setsid(); notify_site(kind, data)
    finally:
        os._exit(0)

def member_json(con, m):
    d = {k: m[k] for k in ("sip_user", "email", "did", "ext", "display_name", "status", "note", "created_at", "plan")}
    d["desk_on"] = bool(m["desk_pass"]); d["desk_brand"] = m["desk_brand"] or ""
    d["cell"] = (m["cell"] if "cell" in m.keys() else "") or ""
    d["vm_new"] = con.execute("SELECT COUNT(*) FROM voicemails WHERE sip_user=? AND heard=0", (m["sip_user"],)).fetchone()[0]
    ps = period_start(company(con, m["company_id"])["period_anchor"]).isoformat()
    d["used"] = con.execute("SELECT COALESCE(SUM(minutes),0) FROM calls WHERE sip_user=? AND started_at>=?", (m["sip_user"], ps)).fetchone()[0]
    return d

def company_json(con, co):
    d = {k: co[k] for k in co.keys()}
    d["ivr"] = json.loads(co["ivr_json"] or "{}"); d["hours"] = json.loads(co["hours_json"] or "{}")
    d.pop("ivr_json", None); d.pop("hours_json", None)
    d["main_did"] = co_main_did(con, co)
    d["members"] = [member_json(con, m) for m in co_members(con, co["id"])]
    d["usage"] = company_usage(con, co)
    d["closed_now"] = biz_closed(co)
    d["voices"] = voices()
    d["greeting_main"] = os.path.exists(greet_file(co["id"], "main") + ".wav")
    d["departments"] = dept_list(con, co["id"])
    d["sms_usage"] = sms_usage(con, co); d["sms_info"] = json.loads(co["sms_info"] or "null") if "sms_info" in co.keys() else None
    d["moh"] = [f[:-4] for f in moh_files(co["id"])]
    d["greeting_closed"] = os.path.exists(greet_file(co["id"], "closed") + ".wav")
    d["holdq"] = holdq_cfg(co); d.pop("holdq_json", None)
    return d

def next_ext(con, cid):
    used = {m["ext"] for m in con.execute("SELECT ext FROM customers WHERE company_id=?", (cid,))}
    for n in range(101, 900):
        if str(n) not in used: return str(n)
    raise ApiError(409, "no free extension numbers")

def new_member(con, cid, email, name, ext, plan="biz_ext"):
    user = "c" + secrets.token_hex(5)
    con.execute("INSERT INTO customers (sip_user, sip_pass, email, plan, period_anchor, created_at, company_id, ext, display_name) VALUES (?,?,?,?,?,?,?,?,?)",
                (user, secrets.token_urlsafe(18), email.strip().lower(), plan, now().date().isoformat(), iso(now()), cid, ext, (name or "").strip()[:60]))
    event(con, user, "created", f"company {cid} ext {ext}")
    return user

def buy_for(con, user, want, area, e911):
    """Buy a number for a line (fallback in the same area code), receive texts, 911 address."""
    want = digits(want); want = ("1" + want) if len(want) == 10 else want
    taken = {r[0] for r in con.execute("SELECT did FROM customers WHERE did IS NOT NULL")}
    num, pid = get_number(con, want, digits(area), taken)
    con.execute("UPDATE customers SET did=?, phone_id=?, number_id=? WHERE sip_user=?", (num, pid, pid, user))
    event(con, user, "number", num + (" (picked)" if num == want else f" (wanted {want or 'any'})"))
    sms_attach(pid)
    if e911 and e911.get("street") and e911.get("zip"):
        con.execute("UPDATE customers SET e911_json=? WHERE sip_user=?", (json.dumps(e911), user))
        try:
            aid = telnyx_e911(pid, e911)
            con.execute("UPDATE customers SET e911=1, e911_address_id=? WHERE sip_user=?", (aid, user))
        except ApiError as e:
            event(con, user, "e911_failed", e.msg[:200])
    return num

def save_greeting(con, co, kind, text, lang, voice=""):
    if co["rec_" + kind]: return            # the owner's own recording stays until they switch back to a voice
    ok = tts(text, greet_file(co["id"], kind), lang, voice or co["voice"])
    if not ok: raise ApiError(500, "could not create the greeting audio")

# ---------------------------------------------------------------- texts (receive; send from business lines whose company has texting on)
import base64, socket

def ami_message(sip_user, peer, body):
    """Hand a text to the customer's app through Asterisk (SIP MESSAGE). True if Asterisk accepted it."""
    if not C["ami_secret"]: return False
    try:
        with socket.create_connection((C["ami_host"], int(C["ami_port"])), timeout=5) as sk:
            f = sk.makefile("rwb")
            f.readline()                                           # banner
            def act(lines):
                f.write(("".join(f"{k}: {v}\r\n" for k, v in lines) + "\r\n").encode()); f.flush()
                resp = {}
                while True:
                    ln = f.readline().decode(errors="replace").strip()
                    if not ln: break
                    k, _, v = ln.partition(":"); resp[k.strip()] = v.strip()
                return resp
            if act([("Action", "Login"), ("Username", C["ami_user"]), ("Secret", C["ami_secret"]), ("Events", "off")]).get("Response") != "Success": return False
            frm = f'"{fmt_num(peer)}" <sip:+{peer}@{C["sip_domain"]}>' if peer else f'<sip:unknown@{C["sip_domain"]}>'
            r = act([("Action", "MessageSend"), ("To", f"pjsip:{sip_user}"), ("From", frm),
                     ("Base64Body", base64.b64encode(body.encode()).decode())])
            act([("Action", "Logoff")])
            return r.get("Response") == "Success"
    except OSError:
        return False

def fmt_num(d):
    d = digits(d)
    if len(d) == 11 and d[0] == "1": d = d[1:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else d

SMS_STOP = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}
SMS_START = {"START", "UNSTOP", "YES", "SUBSCRIBE"}
MMS_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp", "image/heic": "heic",
           "application/pdf": "pdf", "video/mp4": "mp4", "video/3gpp": "3gp", "audio/amr": "amr", "audio/mpeg": "mp3",
           "text/vcard": "vcf", "text/x-vcard": "vcf", "text/plain": "txt"}
MMS_NAME = re.compile(r"[io]_[A-Za-z0-9_-]{20,64}\.[a-z0-9]{2,4}")

def mms_dir():
    d = os.path.join(C["data_dir"], "mms"); os.makedirs(d, exist_ok=True); return d

def mms_save(raw, ctype, kind):
    """Keep a picture/file of a text on this server. kind 'i' = received (private), 'o' = sent (Telnyx fetches it by its secret name)."""
    ct = (ctype or "application/octet-stream").split(";")[0].strip().lower()
    name = f"{kind}_{secrets.token_urlsafe(24)}.{MMS_EXT.get(ct, 'bin')}"
    with open(os.path.join(mms_dir(), name), "wb") as f: f.write(raw)
    return {"f": name, "type": ct, "size": len(raw)}

def mms_fetch(tid, items):
    """Download the pictures of a received text right away (Telnyx's links expire) and attach them to the text."""
    out = []
    for m in (items or [])[:10]:
        url = str(m.get("url") or "")
        if not url.startswith("https://"): continue
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "gsvoice"}), timeout=30) as r:
                raw = r.read(10_000_001); ct = r.headers.get("Content-Type") or m.get("content_type") or ""
            if len(raw) <= 10_000_000: out.append(mms_save(raw, ct, "i"))
        except Exception as e: sys.stderr.write("mms fetch %r\n" % e)
    if out:
        with _lock, db() as con: con.execute("UPDATE texts SET media_json=? WHERE id=?", (json.dumps(out), tid)); con.commit()

def sms_owner(con, num):
    """Who gets texts sent to one of our numbers → (sip_user of the inbox, company row or None).
    A line's own number → that line; a department's direct number or the company number → the company number's inbox."""
    cust = con.execute("SELECT * FROM customers WHERE did=? AND status<>'canceled'", (num,)).fetchone()
    if cust: return cust["sip_user"], co_of(con, cust)
    d = con.execute("SELECT * FROM departments WHERE did=?", (num,)).fetchone()
    if d:
        co = company(con, d["company_id"])
        if co and co["main_user"]: return co["main_user"], co
    if C["company_did"] and num == digits(C["company_did"]) and C["test_user"]: return C["test_user"], None
    return "", None

def sms_in(payload):
    """Telnyx 'message.received' → store (pictures saved), STOP/START remembered, then push to the app if it's online."""
    to = digits(((payload.get("to") or [{}])[0] or {}).get("phone_number", ""))
    frm = digits((payload.get("from") or {}).get("phone_number", ""))
    text = (payload.get("text") or "").strip()[:1600]
    items = payload.get("media") or []
    kw = re.sub(r"[^A-Z]", "", text.upper()) if len(text) <= 20 else ""
    with _lock, db() as con:
        user, co = sms_owner(con, to)
        if not user:
            if not con.execute("SELECT 1 FROM stock WHERE number=?", (to,)).fetchone():   # pool numbers: texts for the old owner, dropped quietly
                event(con, "", "text_unknown", f"to={to} from={frm}"); con.commit()
            return
        if con.execute("SELECT COUNT(*) FROM texts WHERE sip_user=? AND COALESCE(direction,'in')='in' AND received_at > ?", (user, iso(now() - dt.timedelta(days=1)))).fetchone()[0] >= 300:
            return                                                # flood guard
        try:
            cur = con.execute("INSERT INTO texts (sip_user, did, peer, body, media, received_at, tx_id, direction, status) VALUES (?,?,?,?,?,?,?,'in','received')",
                              (user, to, frm, text, len(items), iso(now()), str(payload.get("id") or secrets.token_hex(8))))
        except sqlite3.IntegrityError:
            return                                                # Telnyx retry of a text we already have
        tid = cur.lastrowid
        if kw in SMS_STOP: con.execute("INSERT OR REPLACE INTO sms_optout (did, peer, at) VALUES (?,?,?)", (to, frm, iso(now())))
        elif kw in SMS_START: con.execute("DELETE FROM sms_optout WHERE did=? AND peer=?", (to, frm))
        con.commit()
        cust = con.execute("SELECT status FROM customers WHERE sip_user=?", (user,)).fetchone()
        active = (cust is None) or cust["status"] == "active"
    if items: threading.Thread(target=mms_fetch, args=(tid, items), daemon=True).start()
    shown = text + ("\n" if text else "") + ("[picture — open Texts to see it]" if items else "")
    if active and ami_message(user, frm, shown or "(empty text)"):
        with _lock, db() as con: con.execute("UPDATE texts SET delivered=1 WHERE id=?", (tid,)); con.commit()

def sms_status(payload):
    """Telnyx 'message.sent' / 'message.finalized' → the sent text's status (sent / delivered / failed)."""
    mid = str(payload.get("id") or "")
    st = str(((payload.get("to") or [{}])[0] or {}).get("status") or "")
    errs = payload.get("errors") or []
    err = "; ".join(str(e.get("title") or e.get("detail") or e.get("code") or "") for e in errs if isinstance(e, dict))[:300]
    new = {"delivered": "delivered", "sent": "sent", "delivery_unconfirmed": "sent", "queued": "sending", "sending": "sending",
           "delivery_failed": "failed", "sending_failed": "failed"}.get(st)
    if not mid or not new: return
    with _lock, db() as con:
        r = con.execute("SELECT * FROM texts WHERE tx_id=? AND direction='out'", (mid,)).fetchone()
        if not r or (r["status"] == "delivered" and new != "failed"): return
        con.execute("UPDATE texts SET status=?, err=? WHERE id=?", (new, err or r["err"], r["id"]))
        if new == "failed" and any(str(e.get("code")) == "40300" for e in errs if isinstance(e, dict)):    # carrier: this person opted out
            con.execute("INSERT OR REPLACE INTO sms_optout (did, peer, at) VALUES (?,?,?)", (r["did"], r["peer"], iso(now())))
        con.commit()

def sms_boxes(con, c, view=False):
    """Inboxes this line may read and send from: [(number, inbox sip_user, label)]. Everyone: their own number.
    The company owner also: the company number and the departments' direct numbers.
    view=True (reading only): the owner also sees each team member's own number ('team:Name') — never sends from it."""
    out = []
    if c["did"]: out.append((c["did"], c["sip_user"], "mine"))
    co = co_of(con, c)
    if co and co["owner_email"] == c["email"] and co["main_user"]:
        m = con.execute("SELECT * FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone()
        if m and m["did"] and m["sip_user"] != c["sip_user"]: out.append((m["did"], m["sip_user"], "company"))
        for d in con.execute("SELECT * FROM departments WHERE company_id=? AND did IS NOT NULL AND did<>''", (co["id"],)):
            out.append((d["did"], co["main_user"], "dept:" + (d["name"] or "")))
        if view:
            seen = {x[0] for x in out}
            for m in con.execute("SELECT * FROM customers WHERE company_id=? AND did IS NOT NULL AND did<>'' AND status<>'canceled' ORDER BY ext", (co["id"],)):
                if m["did"] in seen or m["sip_user"] == c["sip_user"]: continue
                out.append((m["did"], m["sip_user"], "team:" + (m["display_name"] or ("Ext " + (m["ext"] or "")) or m["email"])))
    return out

def sms_usage(con, co):
    """This month's sent texts of a company (a picture message counts sms_mms_weight) against included + packs."""
    ps = period_start(co["period_anchor"]).isoformat()
    w = int(C.get("sms_mms_weight", 3))
    used = con.execute("SELECT COALESCE(SUM(CASE WHEN COALESCE(t.media,0)>0 THEN ? ELSE 1 END),0) FROM texts t JOIN customers c ON c.sip_user=t.sip_user "
                       "WHERE c.company_id=? AND t.direction='out' AND t.status<>'failed' AND t.received_at>=?", (w, co["id"], ps)).fetchone()[0]
    extra = con.execute("SELECT COALESCE(SUM(texts),0) FROM sms_packs WHERE company_id=? AND period_start=?", (co["id"], ps)).fetchone()[0]
    unlimited = bool(co["comp"]) or (co["billing"] or "paypal") in ("free", "invoice")
    inc = 0 if unlimited else int(C.get("sms_included", 1000))
    return {"used": used, "included": inc, "extra": extra, "unlimited": unlimited, "left": None if unlimited else max(0, inc + extra - used), "period_start": ps}

def sms_why_not(con, c):
    """'' if this line may send texts, else the reason (shown to the person)."""
    co = co_of(con, c)
    if not co: return "Sending texts is available on business lines."
    if not co["sms_on"]:
        if (co["sms_status"] or "") == "pending": return "Texting is waiting for carrier approval (usually a few days, up to 2 weeks)."
        return "Sending texts isn't switched on for your company. The owner can add texting in Business settings."
    if c["status"] != "active" or co["status"] != "active": return "This line is paused."
    return ""

def sms_json(con, c):
    why = sms_why_not(con, c); co = co_of(con, c)
    return {"can_send": not why, "why": why, "from": [{"did": d, "box": b} for d, _, b in sms_boxes(con, c) if not why],
            "usage": sms_usage(con, co) if co else None}

def sms_send(con, c, frm, to, body, media, by):
    """Send a text (with pictures) from one of this line's numbers. Raises ApiError with a plain reason."""
    why = sms_why_not(con, c)
    if why: raise ApiError(403, why)
    boxes = {d: u for d, u, _ in sms_boxes(con, c)}
    frm = digits(frm) or (c["did"] or "")
    if frm not in boxes: raise ApiError(403, "You can't send texts from that number.")
    own = con.execute("SELECT phone_id FROM customers WHERE did=?", (frm,)).fetchone()
    if own and is_alt(own["phone_id"]): raise ApiError(400, "This number can't send texts (it isn't a Telnyx number).")
    to = parse_nanp(to)
    if not to: raise ApiError(400, "Enter a 10-digit US mobile number.")
    if con.execute("SELECT 1 FROM sms_optout WHERE did=? AND peer=?", (frm, to)).fetchone():
        raise ApiError(409, "This person replied STOP. They need to text START to this number before you can text them again.")
    L = C.get("sms_limits") or {}
    if con.execute("SELECT COUNT(*) FROM texts WHERE did=? AND direction='out' AND received_at > ?", (frm, iso(now() - dt.timedelta(days=1)))).fetchone()[0] >= int(L.get("per_day", 300)):
        raise ApiError(429, "Daily texting limit reached for this number. Try again tomorrow.")
    if con.execute("SELECT COUNT(*) FROM texts WHERE did=? AND direction='out' AND received_at > ?", (frm, iso(now() - dt.timedelta(minutes=1)))).fetchone()[0] >= int(L.get("per_min", 20)):
        raise ApiError(429, "Too many texts in a minute. Wait a moment and send again.")
    body = (body or "").strip()[:1600]
    files = []
    for m in (media or [])[:5]:
        ct = str(m.get("type") or "").lower()
        if not (ct.startswith("image/") or ct == "application/pdf") or ct not in MMS_EXT: raise ApiError(400, "Pictures (JPG, PNG, GIF) or PDF only.")
        try: raw = base64.b64decode(str(m.get("data") or ""), validate=True)
        except Exception: raise ApiError(400, "That picture couldn't be read.")
        if not raw or len(raw) > int(C.get("mms_max_bytes", 2000000)): raise ApiError(400, "That picture is too big (2 MB at most).")
        files.append(mms_save(raw, ct, "o"))
    if not body and not files: raise ApiError(400, "Type a message or add a picture.")
    co = co_of(con, c); u_ = sms_usage(con, co)
    if not u_["unlimited"] and u_["left"] < (int(C.get("sms_mms_weight", 3)) if files else 1):
        raise ApiError(429, "Your company's texts for this month are used up. The account owner can add more texts in Business settings.")
    msg = {"from": "+" + frm, "to": "+" + to, "text": body}
    if C["messaging_profile_id"]: msg["messaging_profile_id"] = C["messaging_profile_id"]
    if files: msg["media_urls"] = [f"https://{C['sip_domain']}/api/mms/{f['f']}" for f in files]
    cur = con.execute("INSERT INTO texts (sip_user, did, peer, body, media, media_json, received_at, delivered, tx_id, direction, status, seen, by_user) "
                      "VALUES (?,?,?,?,?,?,?,1,?,'out','sending',1,?)",
                      (boxes[frm], frm, to, body, len(files), json.dumps(files) if files else None, iso(now()), "pending-" + secrets.token_hex(8), by or c["sip_user"]))
    tid = cur.lastrowid; con.commit()
    try:
        r = telnyx("POST", "/messages", msg)
    except (ApiError, OSError) as e:
        if not isinstance(e, ApiError): sys.stderr.write("sms send %r\n" % e); e = ApiError(502, "the texting service could not be reached — try again in a minute")
        detail = e.msg
        try: detail = json.loads(e.msg.split("telnyx: ", 1)[1])["errors"][0].get("detail") or detail
        except Exception: pass
        con.execute("UPDATE texts SET status='failed', err=? WHERE id=?", (str(detail)[:300], tid))
        if "40300" in e.msg: con.execute("INSERT OR REPLACE INTO sms_optout (did, peer, at) VALUES (?,?,?)", (frm, to, iso(now())))   # carrier: opted out
        con.commit()
        raise ApiError(502, "The text was not sent: " + str(detail)[:200])
    mid = str((r.get("data") or {}).get("id") or "")
    try: con.execute("UPDATE texts SET status='sent', tx_id=? WHERE id=?", (mid or ("sent-" + secrets.token_hex(8)), tid))
    except sqlite3.IntegrityError: con.execute("UPDATE texts SET status='sent' WHERE id=?", (tid,))
    con.commit()
    return text_json(con.execute("SELECT * FROM texts WHERE id=?", (tid,)).fetchone())

def text_json(r):
    return {"id": r["id"], "dir": r["direction"] or "in", "did": r["did"] or "", "peer": r["peer"] or "", "body": r["body"] or "",
            "at": r["received_at"], "status": r["status"] or "", "err": r["err"] or "", "by": r["by_user"] or "",
            "media": json.loads(r["media_json"] or "[]"), "media_waiting": max(0, (r["media"] or 0) - len(json.loads(r["media_json"] or "[]")))}

def sms_threads(con, c):
    boxes = sms_boxes(con, c, view=True)
    if not boxes: return []
    label = {d: b for d, _, b in boxes}; users = sorted({u for _, u, _ in boxes}); dids = list(label)
    rows = con.execute(f"SELECT did, peer, MAX(id) last_id, SUM(CASE WHEN COALESCE(direction,'in')='in' AND COALESCE(seen,0)=0 THEN 1 ELSE 0 END) unread "
                       f"FROM texts WHERE sip_user IN ({','.join('?' * len(users))}) AND did IN ({','.join('?' * len(dids))}) "
                       f"GROUP BY did, peer ORDER BY last_id DESC LIMIT 300", (*users, *dids)).fetchall()
    out = []
    for r in rows:
        last = con.execute("SELECT * FROM texts WHERE id=?", (r["last_id"],)).fetchone()
        bx = label.get(r["did"], "")
        out.append({"did": r["did"], "peer": r["peer"], "box": bx, "unread": 0 if bx.startswith("team:") else (r["unread"] or 0), "last": text_json(last),
                    "stopped": bool(con.execute("SELECT 1 FROM sms_optout WHERE did=? AND peer=?", (r["did"], r["peer"])).fetchone())})
    return out

def sms_thread(con, c, did, peer, before=0):
    boxes = {d: u for d, u, _ in sms_boxes(con, c, view=True)}
    did, peer = digits(did), digits(peer)
    if did not in boxes: raise ApiError(403, "not your number")
    q = "SELECT * FROM texts WHERE sip_user=? AND did=? AND peer=?" + (" AND id<?" if before else "") + " ORDER BY id DESC LIMIT 100"
    rows = con.execute(q, (boxes[did], did, peer, *( [int(before)] if before else [] ))).fetchall()
    return {"did": did, "peer": peer, "messages": [text_json(r) for r in reversed(rows)],
            "stopped": bool(con.execute("SELECT 1 FROM sms_optout WHERE did=? AND peer=?", (did, peer)).fetchone())}

# ---------------------------------------------------------------- alerts + daily security report
_reg = {"bad": 0, "state": ""}
def reg_watch():
    """Every minute: is the server signed in to Telnyx? 3 bad minutes in a row → alert; back → 'restored'."""
    out = ast_rx("pjsip show registrations")
    if not out: return                                   # Asterisk not answering — the ping watchdog covers that
    line = next((l for l in out.splitlines() if "carrier-reg" in l), "")
    with _lock, db() as con:
        expected = setting(con, "reg_expected") == "1" or bool(line)
        if line and "Registered" in line: set_setting(con, "reg_expected", "1")
        ok = bool(line) and "Registered" in line and "Unregistered" not in line
        if not expected: con.commit(); return
        _reg["bad"] = 0 if ok else _reg["bad"] + 1
        prev = _reg["state"] or setting(con, "reg_state") or "ok"
        new = "ok" if ok else ("down" if _reg["bad"] >= 3 else prev)
        if not ok and _reg["bad"] >= 2:                  # heal it ourselves: sign in again every 2 minutes, reload the module every 10
            if _reg["bad"] % 10 == 6: ast_rx("module reload res_pjsip_outbound_registration.so")
            elif _reg["bad"] % 2 == 0: ast_rx("pjsip send register carrier-reg")
        if new != prev:
            threading.Thread(target=owner_page, args=(new,), daemon=True).start()
            event(con, "admin", "carrier_registered" if new == "ok" else "carrier_unregistered",
                  "signed in to Telnyx" if new == "ok" else ("registration: " + (line.strip()[:150] or "missing from the configuration")))
            set_setting(con, "reg_state", new)
        _reg["state"] = new; con.commit()

def owner_page(state):
    """Incoming calls down / back: call and text the owner's cell (outgoing calls still work while the Telnyx sign-in is lost)."""
    try:
        with db() as con:
            cell = parse_nanp(digits(setting(con, "alert_cell") or C.get("alert_cell") or ""))
            co = con.execute("SELECT * FROM companies WHERE status='active' ORDER BY id LIMIT 1").fetchone()
            frm = co_main_did(con, co) if co else ""
        if not cell or not frm: return
        text = ("GlobaleSIM WARNING: incoming calls are OFFLINE (the phone server lost its Telnyx sign-in). It is retrying by itself. "
                "Backup forwarding sends calls to your cell meanwhile.") if state == "down" else "GlobaleSIM: incoming calls are working again."
        try:
            msg = {"from": "+" + frm, "to": "+" + cell, "text": text}
            if C["messaging_profile_id"]: msg["messaging_profile_id"] = C["messaging_profile_id"]
            telnyx("POST", "/messages", msg)
        except Exception as e: sys.stderr.write("owner text %r\n" % e)
        if state != "down": return
        snd = os.path.join(C["data_dir"], "alerts", "trunk-down")
        if not os.path.isfile(snd + ".wav"):
            tts("Warning. This is the Global e SIM phone server. Incoming calls are offline. The server is trying to reconnect by itself. "
                "Please check the phone admin. Again: incoming calls are offline.", snd)
        body = (f"Channel: PJSIP/+{cell}@carrier\nCallerID: <+{frm}>\nMaxRetries: 2\nRetryTime: 90\nWaitTime: 40\n"
                f"Application: Playback\nData: {snd}&{snd}\nArchive: no\n")
        tmp = "/var/spool/asterisk/tmp-gs-ownerpage"; out = "/var/spool/asterisk/outgoing/gs-ownerpage.call"
        with open(tmp, "w") as f: f.write(body)
        os.rename(tmp, out)
    except Exception as e: sys.stderr.write("owner_page %r\n" % e)

def alert_loop():
    """Every minute: email new alert events to the owner (via the website), at most one per kind per 30 min; check the Telnyx balance."""
    last_bal = 0
    try:
        with _lock, db() as con:     # very first start: begin after the existing history (don't email old events)
            if not setting(con, "alert_last_id"):
                set_setting(con, "alert_last_id", con.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]); con.commit()
    except Exception: pass
    while True:
        time.sleep(60)
        try:
            with _lock, db() as con:
                last = int(setting(con, "alert_last_id", "0") or 0)
                kinds = list(dict.fromkeys(list(C["alert_kinds"]) + ["heavy_use"]))
                rows = con.execute(f"SELECT * FROM events WHERE id>? AND kind IN ({','.join('?' * len(kinds))}) ORDER BY id LIMIT 100", (last, *kinds)).fetchall()
                top = con.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
                set_setting(con, "alert_last_id", top); con.commit()
                send = {}
                for r in rows:
                    if setting(con, "alert_ts_" + r["kind"]) > iso(now() - dt.timedelta(minutes=30)): continue
                    send.setdefault(r["kind"], []).append(r)
                for k, rs in send.items():
                    set_setting(con, "alert_ts_" + k, iso(now()))
                con.commit()
            for k, rs in send.items():
                lines = [f"{r['ts']} UTC  {r['sip_user'] or '-'}  {r['detail']}" for r in rs[:20]]
                notify_site("alert", {"subject": ALERT_TITLES.get(k, k), "text": "\n".join(lines) + "\n\n" + ALERT_HELP.get(k, "")})
            reg_watch()
            if time.time() - last_bal > 1800 and C["telnyx_api_key"]:
                last_bal = time.time()
                try:
                    b = (telnyx("GET", "/balance").get("data") or {})
                    bal = float(b.get("available_credit") or b.get("balance") or 0)
                    if bal < float(C["low_balance"]):
                        with _lock, db() as con:
                            if setting(con, "alert_ts_low_balance") < iso(now() - dt.timedelta(hours=12)):
                                event(con, "", "low_balance", f"Telnyx balance ${bal:.2f}"); con.commit()
                except ApiError: pass
        except Exception as e:
            sys.stderr.write("alert loop %r\n" % e)

ALERT_TITLES = {"auto_suspend": "ALERT: a line was paused for robocall-like calling", "guard_trip": "ALERT: all outgoing calls paused (master shutoff)",
                "e911_failed": "ALERT: a 911 address was not accepted", "release_failed": "ALERT: a number could not be released",
                "low_balance": "ALERT: Telnyx balance is low", "line_flood": "ALERT: unusual number of new lines",
                "heavy_use": "WARNING: a line is calling out a lot (check for robocalling)",
                "backup_failed": "ALERT: a backup number could not be changed at Telnyx",
                "carrier_down": "OUTAGE: incoming test call failed", "carrier_ok": "Restored: incoming test call works again",
                "carrier_unregistered": "OUTAGE: the voice server is NOT signed in to Telnyx — calls are failing",
                "carrier_registered": "Restored: the voice server is signed in to Telnyx again"}
ALERT_HELP = {"carrier_unregistered": "Calls in and out through Telnyx fail until the server signs in again. Check: asterisk -rx \"pjsip show registrations\". "
                                      "If the SIP username/password changed, run the installer and enter them again — or roll back with: gs-restore",
              "carrier_registered": "Calls through Telnyx work again.",
"auto_suspend": "The line can't call out until you activate it in /shop-admin → Phone lines. Check its recent calls first.",
              "guard_trip": "Incoming calls still work. If this was real traffic, raise the limits; if not, find the line in /shop-admin and pause it. Turn outgoing calls back on in /shop-admin → Phone lines.",
              "e911_failed": "Fix the customer's 911 address (contact them), then retry.",
              "low_balance": "Add funds at Telnyx, or calls and number purchases will stop.",
              "line_flood": "Many new lines in 24 hours. Check that they are real customers.",
              "heavy_use": "Nothing was blocked. Open the line in /phone-admin and look at its recent calls: many short calls to many different numbers = robocalling → pause the line. Long calls to a few numbers = a real heavy user.",
              "backup_failed": "Open the number in the Telnyx portal → Voice → Call forwarding and set it by hand. A pooled number must have forwarding OFF."}

def site_mail(to, subject, text):
    """Email through the website (office.php ?vhook=mail → Postmark)."""
    url = C.get("order_hook_url") or (re.sub(r"app\.php.*$", "office.php?vhook=order", C["notify_url"]) if C.get("notify_url") else "")
    if not url or not to: return False
    try:
        req = urllib.request.Request(url.replace("vhook=order", "vhook=mail"), method="POST",
                                     data=json.dumps({"to": to, "subject": subject, "text": text}).encode(),
                                     headers={"Content-Type": "application/json", "X-GS-Token": C["notify_token"] or C["api_token"]})
        return bool(json.loads(urllib.request.urlopen(req, timeout=20).read() or b"{}").get("ok"))
    except Exception as e:
        sys.stderr.write("site_mail %r\n" % e); return False
def eod_report(only=None, dry=False):
    """End-of-day email to each company owner who records calls (AI insights): calls, missed & not called back, follow-ups, upset callers."""
    fp = lambda n: (lambda d: f"({d[0:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else (n or "unknown"))(digits(n or "")[-10:] if len(digits(n or "")) >= 10 else "")
    hm = lambda t: (dt.datetime.strptime(t[:19], "%Y-%m-%d %H:%M:%S") - dt.timedelta(hours=6)).strftime("%-I:%M %p")
    with db() as con:
        cos = [c for c in con.execute("SELECT * FROM companies").fetchall() if (only is None or c["id"] == only) and holdq_cfg(c).get("rec")]
        for co in cos:
            if not co["main_user"]: continue
            owner = con.execute("SELECT email FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone()
            if not owner or not owner["email"]: continue
            r = insights_json(con, co, 1)
            per = {}
            for it in r["items"]:
                if it["follow_up"]:
                    q = con.execute("SELECT fu_done_at FROM call_insights WHERE call_id=?", (it["call_id"],)).fetchone()
                    if not (q and q["fu_done_at"]): per.setdefault(it["answered_name"] or it["line_name"] or "?", []).append(it)
            pct = round(100 * r["answered"] / r["calls_in"]) if r["calls_in"] else 0
            busiest = max(r["hours"], key=lambda h: h["calls"]) if r["hours"] else None
            L = [f"{co['name']} — end of day report ({(now() - dt.timedelta(hours=6)).strftime('%A, %b %-d')})", "",
                 f"Calls in: {r['calls_in']}   answered: {r['answered']} ({pct}%)   missed: {r['missed']}",
                 f"Calls out: {r['calls_out']}"]
            if busiest and busiest["calls"]: L.append(f"Busiest hour: {busiest['hour'] % 12 or 12}{'am' if busiest['hour'] < 12 else 'pm'} ({busiest['calls']} calls)")
            L += ["", "WHO ANSWERED"] + [f"  {p['name']}: {p['answered']}" for p in r["by_person"]] or ["  nobody"]
            L += ["", f"MISSED AND NOT CALLED BACK ({len(r['unreturned'])})"] + ([f"  {fp(u['caller'])} → {u['line']} at {hm(u['at'])}" for u in r["unreturned"]] or ["  none 👍"])
            n_fu = sum(len(v) for v in per.values())
            L += ["", f"OPEN FOLLOW-UPS ({n_fu})"]
            for who, its in per.items():
                L.append(f"  {who}:")
                L += [f"    • {it['follow_note'] or it['summary']} ({it['caller_name'] or fp(it['caller'])}{', order ' + it['order_no'] if it['order_no'] else ''})" for it in its]
            if not per: L.append("  none 👍")
            up = [it for it in r["items"] if it["mood"] == "upset"]
            L += ["", f"UPSET CALLERS ({len(up)})"] + ([f"  • {it['caller_name'] or fp(it['caller'])} with {it['answered_name'] or it['line_name']} at {hm(it['started_at'])}: {it['summary']}" for it in up] or ["  none"])
            L += ["", "Open the Office → Insights to read every call summary and play the recordings (kept 3 days)."]
            subj = f"{co['name']}: {r['calls_in']} calls in, {len(r['unreturned'])} not called back, {n_fu} follow-ups"
            if dry: print(subj); print("\n".join(L)); continue
            print(co["name"], "→", owner["email"], "sent" if site_mail([owner["email"]], subj, "\n".join(L)) else "NOT sent")
def report_main():
    """Daily security report → emailed to the owner by the website."""
    with _lock, db() as con:
        t = now(); day = iso(t - dt.timedelta(days=1)); one = lambda q, *a: con.execute(q, a).fetchone()[0] or 0
        outc, outm = one("SELECT COUNT(*) FROM calls WHERE direction='out' AND started_at>=?", day), one("SELECT SUM(minutes) FROM calls WHERE direction='out' AND started_at>=?", day)
        inc, inm = one("SELECT COUNT(*) FROM calls WHERE direction='in' AND started_at>=?", day), one("SELECT SUM(minutes) FROM calls WHERE direction='in' AND started_at>=?", day)
        top = con.execute("SELECT c.sip_user, c.email, c.did, SUM(k.minutes) m, COUNT(*) n FROM calls k JOIN customers c ON c.sip_user=k.sip_user WHERE k.started_at>=? GROUP BY c.sip_user ORDER BY m DESC LIMIT 5", (day,)).fetchall()
        newl = one("SELECT COUNT(*) FROM customers WHERE created_at>=?", day)
        alerts = con.execute(f"SELECT kind, COUNT(*) n FROM events WHERE ts>=? AND kind IN ({','.join('?' * len(C['alert_kinds']))}) GROUP BY kind", (day, *C["alert_kinds"])).fetchall()
        blocked = one("SELECT COUNT(*) FROM events WHERE ts>=? AND kind IN ('blocked_out','blocked_in')", day)
        lines = one("SELECT COUNT(*) FROM customers WHERE status='active' AND did IS NOT NULL")
        paused = setting(con, "out_paused") == "1"; reason = setting(con, "out_paused_reason")
    f2b = {}
    try: f2b = json.load(open(os.path.join(C["data_dir"], "f2b.json")))
    except Exception: pass
    bal = "?"
    try:
        b = (telnyx("GET", "/balance").get("data") or {}); bal = f"${float(b.get('available_credit') or b.get('balance') or 0):.2f}"
    except Exception: pass
    flags = []
    if paused: flags.append("OUTGOING CALLS ARE PAUSED (master shutoff): " + reason)
    for a in alerts: flags.append(f"{a['n']} × {ALERT_TITLES.get(a['kind'], a['kind'])}")
    if f2b.get("failed_24h", 0) > 2000: flags.append(f"Heavy login attacks: {f2b['failed_24h']} failed attempts in 24 h (all blocked)")
    status = "ALL NORMAL" if not flags else "NEEDS A LOOK"
    txt = [f"GlobaleSIM Phone — daily security report ({t.strftime('%Y-%m-%d')})", f"Status: {status}", ""]
    if flags: txt += ["Attention:"] + [" • " + x for x in flags] + [""]
    txt += [f"Attackers blocked (permanent): {f2b.get('banned', '?')} total, {f2b.get('new_24h', '?')} new in 24 h; failed login attempts 24 h: {f2b.get('failed_24h', '?')}",
            f"Calls 24 h: {outc} out ({outm} min), {inc} in ({inm} min); calls refused by limits: {blocked}",
            f"Active lines: {lines}; new lines 24 h: {newl}",
            f"Telnyx balance: {bal}", "", "Top lines (24 h):"]
    txt += [f"  {r['did'] or r['sip_user']}  {r['email']}  {r['m']} min / {r['n']} calls" for r in top] or ["  (no calls)"]
    if newl > C["guard"]["new_lines_day"]:
        with _lock, db() as con: event(con, "", "line_flood", f"{newl} new lines in 24 h"); con.commit()
    notify_site("report", {"subject": f"GlobaleSIM security report — {status}", "text": "\n".join(txt)})
    print("\n".join(txt))

def sms_retry_loop():
    """Every minute: re-send texts the app missed while offline (last 24 h, up to 30 tries)."""
    while True:
        time.sleep(60)
        try:
            with _lock, db() as con:
                rows = con.execute("SELECT t.* FROM texts t JOIN customers c ON c.sip_user=t.sip_user WHERE t.delivered=0 AND t.tries<30 AND c.status='active' AND t.received_at > ? ORDER BY t.id LIMIT 50",
                                   (iso(now() - dt.timedelta(days=1)),)).fetchall()
                if C["test_user"]:
                    rows += con.execute("SELECT * FROM texts WHERE sip_user=? AND delivered=0 AND tries<30 AND received_at > ? LIMIT 20", (C["test_user"], iso(now() - dt.timedelta(days=1)))).fetchall()
            for t in rows:
                ok = ami_message(t["sip_user"], t["peer"], t["body"])
                with _lock, db() as con: con.execute("UPDATE texts SET delivered=?, tries=tries+1 WHERE id=?", (1 if ok else 0, t["id"])); con.commit()
        except Exception as e:
            sys.stderr.write("sms retry %r\n" % e)

def sms_attach(phone_id):
    if C["messaging_profile_id"] and phone_id and not is_alt(phone_id):
        try: telnyx("PATCH", f"/phone_numbers/{phone_id}/messaging", {"messaging_profile_id": C["messaging_profile_id"]}); return True
        except ApiError as e: sys.stderr.write("sms attach %s: %s\n" % (phone_id, e.msg))
    return False

def sms_setup(conf_path):
    """Installer step: create/refresh the Telnyx messaging profile (receive only) and attach every number."""
    c = json.load(open(conf_path))
    if not c.get("sms_hook_token"): c["sms_hook_token"] = secrets.token_urlsafe(24)
    hook = f"https://{C['sip_domain']}/api/sms/in/{c['sms_hook_token']}"
    C["sms_hook_token"] = c["sms_hook_token"]
    body = {"webhook_url": hook, "webhook_api_version": "2", "enabled": True}
    pid = c.get("messaging_profile_id", "")
    try:
        if pid: telnyx("PATCH", f"/messaging_profiles/{pid}", body)
        else:
            r = telnyx("POST", "/messaging_profiles", dict(body, name="GlobaleSIM Phone (receive only)", whitelisted_destinations=["US"]))
            pid = (r.get("data") or {}).get("id", "")
    except ApiError as e:
        print("  texting: Telnyx messaging profile failed:", e.msg); json.dump(c, open(conf_path, "w"), indent=2); return
    c["messaging_profile_id"] = pid; C["messaging_profile_id"] = pid
    json.dump(c, open(conf_path, "w"), indent=2)
    n = 0
    with db() as con:
        nums = [(r["phone_id"], r["did"]) for r in con.execute("SELECT phone_id, did FROM customers WHERE did IS NOT NULL AND did<>''")]
    if C["company_did"]: nums.append(("", digits(C["company_did"])))
    for pidn, did in nums:
        if not pidn:
            try: pidn = ((telnyx("GET", "/phone_numbers?" + urllib.parse.urlencode({"filter[phone_number]": "+" + did})).get("data") or [{}])[0] or {}).get("id", "")
            except ApiError: pidn = ""
        n += sms_attach(pidn)
    print(f"  texting: receive-only profile {pid}, {n} number(s) attached")

# ---------------------------------------------------------------- AGI
class Agi:
    def __init__(self):
        self.env = {}
        for line in sys.stdin:
            line = line.rstrip("\n")
            if not line: break
            k, _, v = line.partition(":"); self.env[k.strip()] = v.strip()
    def cmd(self, c):
        sys.stdout.write(c + "\n"); sys.stdout.flush()
        return sys.stdin.readline().strip()
    def set(self, k, v):
        if k == "GS_CID": self.cid = v
        self.cmd(f'SET VARIABLE {k} "{v}"')

# ---------------------------------------------------------------- hold line: a busy person/department → the caller waits with music, then rings through
HQ_DEFAULT = {"on": False, "every": 45, "offer": 120, "max": 900, "lang": "en", "ann": [], "mvol": -2, "ord": False, "rec": False}   # rec: record answered calls → AI call insights   # ord: "enter your order number" (Bennett TMS)   # mvol: music volume (0 normal, -2 a little lower … -4)
def holdq_cfg(co):
    try: h = json.loads((co["holdq_json"] if "holdq_json" in co.keys() else None) or "{}")
    except ValueError: h = {}
    return dict(HQ_DEFAULT, **{k: v for k, v in h.items() if k in HQ_DEFAULT})

HQ_TXT = {"en": ("Thank you for holding. The person you are calling is on another call. Please stay on the line and your call will be answered in the order it was received.",
                 "To have us call you back, press 1. Or stay on the line.", "Thank you. We will call you back as soon as possible. Goodbye."),
          "es": ("Gracias por esperar. La persona que llama está en otra llamada. Por favor no cuelgue; su llamada será atendida en el orden en que se recibió.",
                 "Para que le devolvamos la llamada, oprima 1. O permanezca en la línea.", "Gracias. Le devolveremos la llamada lo antes posible. Adiós."),
          "pt": ("Obrigado por aguardar. A pessoa que você está ligando está em outra chamada. Por favor, aguarde; sua chamada será atendida por ordem de chegada.",
                 "Para que retornemos a sua ligação, tecle 1. Ou continue na linha.", "Obrigado. Retornaremos a sua ligação o mais rápido possível. Até logo.")}
DEPT_ORD_TXT = {"en": "You've reached {dept}. If you know the order number you are calling about, please enter it now, followed by the pound sign. Or stay on the line.",
                "es": "Se ha comunicado con {dept}. Si sabe el número de orden por el que llama, márquelo ahora seguido de la tecla de número. O permanezca en la línea.",
                "pt": "Você ligou para {dept}. Se você sabe o número da ordem sobre a qual está ligando, digite agora seguido da tecla jogo da velha. Ou continue na linha."}
def dept_is_dispatch(name): return "dispatch" in (name or "").lower()
def caller_lookup(con, co, phone):
    """Dispatch: who is calling (the Office's caller card) and the order their truck is on. {} if unknown or no answer within 5 s."""
    url = C.get("order_hook_url") or (re.sub(r"app\.php.*$", "office.php?vhook=order", C["notify_url"]) if C.get("notify_url") else "")
    if not url or len(digits(phone)) < 10: return {}
    try:
        req = urllib.request.Request(url.replace("vhook=order", "vhook=caller"), method="POST",
                                     data=json.dumps({"company_id": co["id"], "main_did": co_main_did(con, co), "phone": digits(phone)}).encode(),
                                     headers={"Content-Type": "application/json", "X-GS-Token": C["notify_token"] or C["api_token"]})
        j = json.loads(urllib.request.urlopen(req, timeout=5).read() or b"{}")
        return j if isinstance(j, dict) and j.get("found") else {}
    except Exception as e:
        sys.stderr.write("caller_lookup %r\n" % e); return {}
def caller_greeting(who, lang="en", target="Dispatch"):
    """'Good afternoon, Ronald. I see you're on order … press 1 …' (Central time)."""
    try:
        import zoneinfo; hr = dt.datetime.now(zoneinfo.ZoneInfo("America/Chicago")).hour
    except Exception: hr = (dt.datetime.utcnow().hour - 6) % 24
    first = ((who.get("name") or "").split() or [""])[0].title()
    o = who.get("order") or {}
    def pl(x):
        p_ = [q.strip() for q in (x or "").split(",")]
        return place_say(p_[0].title() + (", " + p_[1].upper() if len(p_) > 1 and p_[1] else ""))
    if lang == "es":
        hi = "Buenos días" if hr < 12 else ("Buenas tardes" if hr < 19 else "Buenas noches")
        t = [f"{hi}, {first}."]
        if o.get("order"): t.append(f"Veo que tiene la orden {' '.join(o['order'])}, de {pl(o.get('orig'))} a {pl(o.get('dest'))}. Para escuchar los datos de esta orden, oprima 1.")
        t.append((f"Si llama por otra orden, marque el número seguido de la tecla de número." if o.get("order") else "Si llama por una carga, marque el número de orden ahora, seguido de la tecla de número.") + f" O permanezca en la línea para hablar con {target}.")
    elif lang == "pt":
        hi = "Bom dia" if hr < 12 else ("Boa tarde" if hr < 19 else "Boa noite")
        t = [f"{hi}, {first}."]
        if o.get("order"): t.append(f"Vejo que você está na ordem {' '.join(o['order'])}, de {pl(o.get('orig'))} para {pl(o.get('dest'))}. Para ouvir os dados desta ordem, tecle 1.")
        t.append(("Se estiver ligando sobre outra ordem, digite o número seguido da tecla jogo da velha." if o.get("order") else "Se estiver ligando sobre uma carga, digite o número da ordem agora, seguido da tecla jogo da velha.") + f" Ou continue na linha para falar com {target}.")
    else:
        hi = "Good morning" if hr < 12 else ("Good afternoon" if hr < 18 else "Good evening")
        t = [f"{hi}, {first}." if first else f"{hi}."]
        if o.get("order"): t.append(f"I see you're on order {' '.join(o['order'])}, from {pl(o.get('orig'))}, to {pl(o.get('dest'))}. To hear the details of your order, press 1.")
        t.append(("If you're calling about a different order, enter the order number followed by the pound sign." if o.get("order") else "If you're calling about a load, please enter the order number now, followed by the pound sign.") + f" Or stay on the line to be connected to {target}.")
    return " ".join(t)
def dept_ord_vars(a, co, d, con=None):
    """Calls to the Dispatch department (its own number, or chosen in the menu): ask for the order number first (Ace Doran).
    Brokerage and every other department: never."""
    a.set("GS_DEPTORD", "")
    if not d or not dept_is_dispatch(d["name"]): return
    target_ord_vars(a, co, d["name"], con)
def roll_vars(a, con, co, cust):
    """Someone doesn't answer (or is on Do not disturb): before their voicemail, try Dispatch — everyone in it but them.
    Nobody there either → their own voicemail (GS_VMUSER stays theirs). Ace Doran (order lookup on) only."""
    a.set("GS_ROLL", "")
    if not cust or not holdq_cfg(co).get("ord"): return
    dl = [d for d in dept_list(con, co["id"]) if dept_is_dispatch(d.get("name"))]
    if not dl: return
    d, ms = dept_members(con, co, dl[0]["id"])
    ms = [m for m in ms if m["sip_user"] != cust["sip_user"]]
    if not d or not ms: return
    import hashlib
    h = holdq_cfg(co); lang = h.get("lang") if h.get("lang") in ("en", "es", "pt") else "en"
    first = ((cust["display_name"] or "").split() or [""])[0].title() or "That person"
    text = {"en": f"{first} is not available. Let me connect you with {d['name']}.",
            "es": f"{first} no está disponible. Le comunico con {d['name']}.",
            "pt": f"{first} não está disponível. Vou transferir você para {d['name']}."}[lang]
    f = greet_file(co["id"], "roll-" + hashlib.md5((text + "|" + (co["voice"] or "")).encode()).hexdigest()[:10])
    if not os.path.exists(f + ".wav"): tts(text, f, lang, co["voice"])
    global _DIALU
    keep_ = list(_DIALU)                                  # dials() remembers who rings for the iPhone wake-up (GS_DIALU):
    roll_ = dials(con, [m["sip_user"] for m in ms])        # the backup Dispatch list must NOT replace the person's own list
    _DIALU = keep_                                        # (Dec 16 bug: direct calls rang Dispatch instead of the person)
    a.set("GS_ROLL", roll_); a.set("GS_ROLLDEPT", str(d["id"]))
    a.set("GS_ROLLTAG", dept_tag(d["name"]) + (f" for {first}" if first else "")); a.set("GS_ROLLMSG", f if os.path.exists(f + ".wav") else "")
def person_ord_vars(a, con, co, cust):
    """Someone's own direct number (Charles, Doug, Ronald, Erica, Nelson): the same order question, then it rings them."""
    a.set("GS_DEPTORD", "")
    if not holdq_cfg(co).get("ord"): return
    target_ord_vars(a, co, ((cust["display_name"] or "").split() or [""])[0].title() or f"extension {cust['ext']}", con)
def target_ord_vars(a, co, target, con=None):
    h = holdq_cfg(co)
    if not h.get("ord"): return
    import hashlib
    a.set("GS_ORDCO", str(co["id"])); a.set("GS_ORDWHO", target)
    lang = h.get("lang") if h.get("lang") in DEPT_ORD_TXT else "en"
    text = DEPT_ORD_TXT[lang].format(dept=target)
    f = greet_file(co["id"], "dept-ord-" + hashlib.md5((text + "|" + (co["voice"] or "") + lang).encode()).hexdigest()[:10])
    if not os.path.exists(f + ".wav") and not tts(text, f, lang, co["voice"]): return
    if not os.path.exists(greet_file(co["id"], "hq-ordnf") + ".wav"): holdq_audio(co, h)
    a.set("GS_DEPTORD", "1"); a.set("GS_DORDF", f); a.set("GS_IVRORDW", greet_file(co["id"], "hq-ordw"))
    hello_ = a.cmd("GET VARIABLE GS_HELLO").partition("(")[2].rstrip(")") == "1"
    if con is not None and not hello_:                    # a driver we know (caller card): "Good afternoon, Ronald. I see you're on order …"
        try:
            phone = digits(a.cmd("GET FULL VARIABLE ${CALLERID(num)}").partition("(")[2].rstrip(")"))
            callid = a.cmd("GET VARIABLE GS_CALLID").partition("(")[2].rstrip(")") or "0"
            who = caller_lookup(con, co, phone)
            if who:
                gf = hq_ord_file("g" + secrets.token_hex(4), "hi")
                if tts(caller_greeting(who, lang, target), gf, lang, co["voice"]):
                    a.set("GS_DORDF", gf)
                    if (who.get("order") or {}).get("order") and callid.isdigit() and callid != "0":
                        os.makedirs(os.path.join(C["data_dir"], "hqord"), exist_ok=True)
                        with open(os.path.join(C["data_dir"], "hqord", f"c{callid}-mine.txt"), "w") as f_: f_.write(who["order"]["order"])
                event(con, co["main_user"] or "", "dispatch_hello", f"{who.get('name', '')} truck {who.get('truck', '')}"[:200])
        except Exception as e: sys.stderr.write("caller greeting %r\n" % e)
    if con is not None: order_warm(con, co)
IVR_ORD_TXT = {"en": "If you know the order number you are calling about, enter it now, followed by the pound key.",
               "es": "Si sabe el número de orden por el que llama, márquelo ahora y luego oprima la tecla de número.",
               "pt": "Se você sabe o número da ordem sobre a qual está ligando, digite agora e depois tecle jogo da velha."}
HQ_ORD_TXT = {"en": ("If you know the order number you are calling about, enter it now, then press pound. Or just stay on the line.",
                     "Sorry, I could not find that order number.", "One moment."),
              "es": ("Si sabe el número de orden por el que llama, márquelo ahora y luego oprima la tecla de número. O permanezca en la línea.",
                     "Lo siento, no encontré ese número de orden.", "Un momento."),
              "pt": ("Se você sabe o número da ordem sobre a qual está ligando, digite agora e depois tecle jogo da velha. Ou continue na linha.",
                     "Desculpe, não encontrei esse número de ordem.", "Um momento.")}
def holdq_audio(co, h, force=False):
    """Make the hold-line prompts (intro, callback offer, goodbye, order-number prompts) and the owner's announcements as audio files."""
    lang = h.get("lang") if h.get("lang") in HQ_TXT else "en"
    for kind, text in list(zip(("hq-intro", "hq-offer", "hq-cb"), HQ_TXT[lang])) + (list(zip(("hq-ord", "hq-ordnf", "hq-ordw", "ivr-ord"), HQ_ORD_TXT[lang] + (IVR_ORD_TXT[lang],))) if h.get("ord") else []):
        f = greet_file(co["id"], kind)
        if force or not os.path.exists(f + ".wav"): tts(text, f, lang, co["voice"])
    for i in range(5):
        f = greet_file(co["id"], f"hq-ann{i}")
        if i < len(h.get("ann") or []):
            if force or not os.path.exists(f + ".wav"): tts(h["ann"][i], f, lang, co["voice"])
        else:
            try: os.remove(f + ".wav")
            except OSError: pass

def sys_text(con, co, to, body):
    """A text from the company number (callback notices). Quietly skipped when texting isn't on for the company."""
    try:
        frm = co_main_did(con, co); to = parse_nanp(digits(to or ""))
        if not (frm and to and co["sms_on"]) or con.execute("SELECT 1 FROM sms_optout WHERE did=? AND peer=?", (frm, to)).fetchone(): return False
        msg = {"from": "+" + frm, "to": "+" + to, "text": body[:600]}
        if C["messaging_profile_id"]: msg["messaging_profile_id"] = C["messaging_profile_id"]
        r = telnyx("POST", "/messages", msg)
        con.execute("INSERT INTO texts (sip_user, did, peer, body, media, received_at, delivered, tx_id, direction, status, seen, by_user) VALUES (?,?,?,?,0,?,1,?,'out','sent',1,'system')",
                    (co["main_user"], frm, to, body[:600], iso(now()), str((r.get("data") or {}).get("id") or ("sys-" + secrets.token_hex(8)))))
        return True
    except Exception as e:
        sys.stderr.write("sys_text %r\n" % e); return False

def site_json(kind, data):
    """Ask the website something (caller card) — {} when it can't answer within a few seconds."""
    if not C["notify_url"]: return {}
    try:
        req = urllib.request.Request(C["notify_url"], data=json.dumps(dict(data, kind=kind)).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-GS-Token": C["notify_token"] or C["api_token"]})
        j = json.loads(urllib.request.urlopen(req, timeout=5).read() or b"{}")
        return j if isinstance(j, dict) else {}
    except Exception as e:
        sys.stderr.write("site_json %s %r\n" % (kind, e)); return {}

def fmt_us_(n):
    d = digits(n or "")
    if len(d) == 11 and d[0] == "1": d = d[1:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else d

# ---------------------------------------------------------------- hold line: "enter your order number" (Ace Doran: Bennett TMS)
US_STATES = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "DC": "D.C.", "ON": "Ontario", "QC": "Quebec", "BC": "British Columbia", "AB": "Alberta",
    "MB": "Manitoba", "SK": "Saskatchewan", "NS": "Nova Scotia", "NB": "New Brunswick", "NL": "Mexico", "CH": "Chihuahua", "CU": "Coahuila"}
EQ_NAMES = [(r"^(SD|STEP ?DECK|SDK|D\b|DROP ?DECK)", "step deck"), (r"^(DD|DOUBLE ?DROP|LOWBOY|LB)", "double drop"), (r"^RGN", "R G N"), (r"^(CN|CONESTOGA|CONS)", "Conestoga"),
            (r"^(HS|HOT ?SHOT)", "hotshot"), (r"^(R|RF|RFR|REEFER)\b", "reefer"), (r"^(V|VN|VAN|DV)\b", "dry van"), (r"^(F|FT|FB|FLAT|FLATBED|FD)", "flatbed"),
            (r"^(PO|POWER ?ONLY)", "power only"), (r"^(TA|TANK)", "tanker")]
def eq_say(eq):
    e = (eq or "").strip().upper()
    for pat, name in EQ_NAMES:
        if re.match(pat, e): return name
    return " ".join(e) if 0 < len(e) <= 4 else e.lower()
def place_say(p):
    m = re.match(r"^(.*?),\s*([A-Z]{2})$", (p or "").strip())
    return f"{m.group(1)}, {US_STATES.get(m.group(2), m.group(2))}" if m else (p or "")
def order_lookup(con, co, number):
    """The website's Office (office.php ?vhook=order) asks Bennett TMS for one of the company's orders. {} when not found / not answering."""
    url = C.get("order_hook_url") or (re.sub(r"app\.php.*$", "office.php?vhook=order", C["notify_url"]) if C.get("notify_url") else "")
    if not url: return {}
    try:
        req = urllib.request.Request(url, data=json.dumps({"company_id": co["id"], "main_did": co_main_did(con, co), "order": number}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-GS-Token": C["notify_token"] or C["api_token"]})
        j = json.loads(urllib.request.urlopen(req, timeout=12).read() or b"{}")
        return j if isinstance(j, dict) else {}
    except Exception as e:
        sys.stderr.write("order_lookup %r\n" % e); return {"error": str(e)}
def order_warm(con, co):
    """A caller just reached Dispatch: ask the Office to have Bennett's order list ready (runs on its own, never delays the call)."""
    url = C.get("order_hook_url") or (re.sub(r"app\.php.*$", "office.php?vhook=order", C["notify_url"]) if C.get("notify_url") else "")
    if not url: return
    url = url.replace("vhook=order", "vhook=warm")
    try:
        subprocess.Popen(["curl", "-s", "-m", "40", "-o", "/dev/null", "-X", "POST", "-H", "Content-Type: application/json", "-H", "X-GS-Token: " + (C["notify_token"] or C["api_token"]),
                          "--data", json.dumps({"company_id": co["id"], "main_did": co_main_did(con, co)}), url],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as e: sys.stderr.write("order_warm %r\n" % e)
def hq_for_name(con, w):
    """Who the caller is waiting for, the way the phone says it: a person's first name, or the department."""
    if w["tgt"].startswith("d:"):
        d = con.execute("SELECT name FROM departments WHERE id=?", (int(w["tgt"][2:]),)).fetchone()
        return (d["name"] if d else "") or ""
    us = [u for u in (w["users"] or "").split(",") if u]
    m = con.execute("SELECT display_name FROM customers WHERE sip_user=?", (us[0],)).fetchone() if us else None
    return ((m["display_name"] or "").split() or [""])[0] if m else ""
def num_words(n, lang="en"):
    """3700 → 'three thousand seven hundred' (the voice read '3,700' as 'three … seven hundred'). Other languages: plain digits."""
    n = int(round(n))
    if lang != "en" or n < 0 or n >= 10**9: return str(n)
    ones = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    tens = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
    def u100(x):
        w = []
        if x >= 100: w += [ones[x // 100], "hundred"]; x %= 100
        if x >= 20: w.append(tens[x // 10] + ("-" + ones[x % 10] if x % 10 else ""))
        elif x or not w: w.append(ones[x])
        return " ".join(w)
    if n == 0: return "zero"
    out = []
    for size, name in ((10**6, "million"), (1000, "thousand"), (1, "")):
        if n >= size:
            out.append(u100(n // size) + (" " + name if name else "")); n %= size
    return " ".join(out)
def order_speech(card, who, lang="en", connect=False, own=False):
    """What the phone reads out about an order: trailer first, then pickup date and lanes, length, total weight, rate —
    ending with 'press 1 / press 2' (hold line) or, from the main menu (connect=True), 'connecting you to <who>'."""
    num = " ".join(card.get("order") or "")
    try: when = dt.date.fromisoformat(card.get("load") or "")
    except ValueError: when = None
    covered = (card.get("status") or "U")[:1] not in ("U", "") and not own     # a driver's own order (press 1): the details, no rate
    MES = {"es": "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split(),
           "pt": "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro".split()}
    w_ = (lambda d: f"{d:%A}, {d:%B} {d.day}") if lang == "en" else (lambda d: f"{d.day} de {MES[lang][d.month - 1]}")
    eq, o, d = eq_say(card.get("eq")), place_say(card.get("orig")), place_say(card.get("dest"))
    lbs = num_words(card["weight"], lang) if card.get("weight") else ""
    try: ft = int(float(re.sub(r"[^0-9.]", "", str(card.get("length") or "")) or 0))
    except ValueError: ft = 0
    winchester = any("winchester" in (card.get(k) or "").lower() for k in ("orig", "dest"))     # Winchester (IWT) loads: never a rate
    rate = num_words(card["rate"], lang) if isinstance(card.get("rate"), (int, float)) and card["rate"] > 0 and not covered and not winchester and not own else ""
    com = (card.get("commodity") or "").lower()
    truck = " ".join(card.get("truck") or "")
    if lang == "es":
        t = [f"Orden {num}."]
        if covered:                                                              # covered: no details, no rate — just transfer
            t.append("Esta carga ya está cubierta" + (f" por el camión {truck}." if truck else "."))
            t.append(f"Le comunico con {who or 'una persona'}. Por favor no cuelgue." if connect else f"Para avisarle a {who or 'la persona que le atenderá'} que llama por esta carga, oprima 1. Para marcar otro número de orden, oprima 2.")
            return " ".join(t)
        if eq: t.append(f"Esta carga es para {eq}.")
        t.append((f"Se recoge el {w_(when)}, en {o}, con destino a {d}." if when else f"Se recoge en {o}, con destino a {d}."))
        if ft: t.append(f"{ft} pies.")
        if lbs: t.append(f"Peso total {lbs} libras" + (f", {com}." if com else "."))
        if rate: t.append(f"La tarifa es de {rate} dólares.")
        t.append(f"Le comunico con {who or 'una persona'}. Por favor no cuelgue." if connect else f"Para avisarle a {who or 'la persona que le atenderá'} que llama por esta carga, oprima 1. Para marcar otro número de orden, oprima 2.")
    elif lang == "pt":
        t = [f"Ordem {num}."]
        if covered:
            t.append("Esta carga já está coberta" + (f" pelo caminhão {truck}." if truck else "."))
            t.append(f"Vou transferir você para {who or 'um atendente'}. Por favor, aguarde." if connect else f"Para avisar {who or 'quem vai atender'} que você está ligando sobre esta carga, tecle 1. Para digitar outro número de ordem, tecle 2.")
            return " ".join(t)
        if eq: t.append(f"Esta carga é para {eq}.")
        t.append((f"Coleta no dia {w_(when)}, em {o}, com destino a {d}." if when else f"Coleta em {o}, com destino a {d}."))
        if ft: t.append(f"{ft} pés.")
        if lbs: t.append(f"Peso total {lbs} libras" + (f", {com}." if com else "."))
        if rate: t.append(f"O valor é {rate} dólares.")
        t.append(f"Vou transferir você para {who or 'um atendente'}. Por favor, aguarde." if connect else f"Para avisar {who or 'quem vai atender'} que você está ligando sobre esta carga, tecle 1. Para digitar outro número de ordem, tecle 2.")
    else:
        t = [f"Order {num}."]
        if covered:
            t.append("This load is already covered" + (f" by truck {truck}." if truck else "."))
            t.append(f"Please hold while I connect you to {who or 'someone who can help'}." if connect else f"To let {who or 'the person who answers'} know you are calling about this load, press 1. To enter a different order number, press 2.")
            return " ".join(t)
        if eq: t.append(f"This is for a {eq}.")
        t.append((f"It picks up {w_(when)}, in {o}, going to {d}." if when else f"It picks up in {o}, going to {d}."))
        if ft: t.append(f"{ft} feet.")
        if lbs: t.append(f"Total weight {lbs} pounds" + (f", {com}." if com else "."))
        if rate: t.append(f"The rate on this is {rate} dollars.")
        t.append(f"Please hold while I connect you to {who or 'someone who can help'}." if connect else f"To let {who or 'the person who answers'} know you are calling about this load, press 1. To enter a different order number, press 2.")
    return " ".join(t)
def order_thanks(who, lang="en"):
    if lang == "es": return f"Gracias. {who or 'La persona que le atienda'} tendrá los datos de su carga al contestar. Por favor permanezca en la línea."
    if lang == "pt": return f"Obrigado. {who or 'Quem atender'} vai ter os dados da sua carga ao atender. Por favor, continue na linha."
    return f"Thank you. {who or 'The person who answers'} will have your load details when they pick up. Please stay on the line."
IVR_ORD_FIRST = {"en": ("Thank you for calling {name}. ", "If you know the order number you are calling about, please enter it now, followed by the pound sign. Or wait for our menu."),
                 "es": ("Gracias por llamar a {name}. ", "Si sabe el número de orden por el que llama, márquelo ahora seguido de la tecla de número. O espere nuestro menú."),
                 "pt": ("Obrigado por ligar para {name}. ", "Se você sabe o número da ordem sobre a qual está ligando, digite agora seguido da tecla jogo da velha. Ou aguarde o nosso menu.")}
def menu_free_key(ivj):
    """A menu key nobody uses, for "press N to hear your order" (9, then 6, then 0)."""
    used = set((ivj.get("options") or {}).keys())
    return next((k for k in ("9", "6", "0") if k not in used), "")
def menu_hello(a, con, co, ivj, h, caller):
    """Main menu, caller card found: 'Good afternoon, Nelson. Thank you for calling … ' + (drivers) the order question, then the menu."""
    who = caller_lookup(con, co, caller)
    if not who: return
    import hashlib
    lang = h.get("lang") if h.get("lang") in IVR_ORD_FIRST else "en"
    try:
        import zoneinfo; hr = dt.datetime.now(zoneinfo.ZoneInfo("America/Chicago")).hour
    except Exception: hr = (dt.datetime.utcnow().hour - 6) % 24
    first = ((who.get("name") or "").split() or [""])[0].title()
    rest = (co["greeting"] or "").strip() or default_greeting(co, ivj)
    m_ = re.match(r"^\s*((?:thank you|thanks|gracias|obrigad[oa]|welcome)\b[^.!?]*[.!?])\s*", rest, flags=re.I)
    thanks = m_.group(1) if m_ else IVR_ORD_FIRST[lang][0].format(name=co["name"]).strip()
    if m_: rest = rest[m_.end():].strip()
    hi = {"en": ("Good morning", "Good afternoon", "Good evening"), "es": ("Buenos días", "Buenas tardes", "Buenas noches"),
          "pt": ("Bom dia", "Boa tarde", "Boa noite")}[lang][0 if hr < 12 else (1 if hr < 18 else 2)]
    t = [f"{hi}, {first}." if first else f"{hi}.", thanks]
    o = who.get("order") or {}; key = menu_free_key(ivj)
    def pl(x):
        p_ = [q.strip() for q in (x or "").split(",")]
        return place_say(p_[0].title() + (", " + p_[1].upper() if len(p_) > 1 and p_[1] else ""))
    if who.get("truck"):                                  # a driver: the order question before the menu
        if lang == "en":
            if o.get("order") and key: t.append(f"I see you're on order {' '.join(o['order'])}, from {pl(o.get('orig'))}, to {pl(o.get('dest'))}. To hear the details of your order, press {key}.")
            t.append("If you have an order number, please enter it now, followed by the pound sign. Or choose from the menu.")
        elif lang == "es":
            if o.get("order") and key: t.append(f"Veo que tiene la orden {' '.join(o['order'])}, de {pl(o.get('orig'))} a {pl(o.get('dest'))}. Para escuchar los datos de su orden, oprima {key}.")
            t.append("Si tiene un número de orden, márquelo ahora seguido de la tecla de número. O elija una opción del menú.")
        else:
            if o.get("order") and key: t.append(f"Vejo que você está na ordem {' '.join(o['order'])}, de {pl(o.get('orig'))} para {pl(o.get('dest'))}. Para ouvir os dados da sua ordem, tecle {key}.")
            t.append("Se você tem um número de ordem, digite agora seguido da tecla jogo da velha. Ou escolha uma opção do menu.")
    f1 = hq_ord_file("g" + secrets.token_hex(4), "menu")
    if not tts(" ".join(t), f1, lang, co["voice"]): return
    rest_f = greet_file(co["id"], "main-ord-" + hashlib.md5((rest + "|" + (co["voice"] or "") + lang).encode()).hexdigest()[:10]) if rest else ""
    if rest_f and not os.path.exists(rest_f + ".wav") and not tts(rest, rest_f, lang, co["voice"]): rest_f = ""
    a.set("GS_GREET", f1); a.set("GS_IVRORD", rest_f); a.set("__GS_HELLO", "1")
    if who.get("truck"):
        a.set("GS_IVRORDW", greet_file(co["id"], "hq-ordw")); order_warm(con, co)
        if not os.path.exists(greet_file(co["id"], "hq-ordw") + ".wav"): holdq_audio(co, h)
        callid = a.cmd("GET VARIABLE GS_CALLID").partition("(")[2].rstrip(")") or "0"
        if o.get("order") and key and callid.isdigit() and callid != "0":
            os.makedirs(os.path.join(C["data_dir"], "hqord"), exist_ok=True)
            with open(os.path.join(C["data_dir"], "hqord", f"c{callid}-mine.txt"), "w") as f_: f_.write(o["order"])
            a.set("GS_MINEKEY", key)
    event(con, co["main_user"] or "", "menu_hello", f"{who.get('name', '')} truck {who.get('truck', '')}"[:200])
def ivr_ord_greeting(co, ivj, h):
    """Main menu with order lookup on: (1) "Thank you for calling X. If you know the order number … or wait for our menu."
    (2) the company's greeting without its own "thank you for calling" opening. Audio made once per wording (file name = hash)."""
    import hashlib
    lang = h.get("lang") if h.get("lang") in IVR_ORD_FIRST else "en"
    thanks, ask = IVR_ORD_FIRST[lang]
    rec = bool(co["rec_main"]) if "rec_main" in co.keys() else False
    first = (ask if rec else thanks.format(name=co["name"]) + ask)       # their own recording keeps its own welcome
    if rec: rest_f = greet_file(co["id"], "main")
    else:
        rest = (co["greeting"] or "").strip() or default_greeting(co, ivj)
        m_ = re.match(r"^\s*((?:thank you|thanks|gracias|obrigad[oa]|welcome)\b[^.!?]*[.!?])\s*", rest, flags=re.I)
        if m_: first = m_.group(1) + " " + ask; rest = rest[m_.end():].strip()   # keep their own "thank you for calling …" words
        rest_f = greet_file(co["id"], "main-ord-" + hashlib.md5((rest + "|" + (co["voice"] or "") + lang).encode()).hexdigest()[:10]) if rest else ""
        if rest_f and not os.path.exists(rest_f + ".wav") and not tts(rest, rest_f, lang, co["voice"]): rest_f = greet_file(co["id"], "main")
    f1 = greet_file(co["id"], "ivr-ord-" + hashlib.md5((first + "|" + (co["voice"] or "") + lang).encode()).hexdigest()[:10])
    if not os.path.exists(f1 + ".wav") and not tts(first, f1, lang, co["voice"]): return "", ""
    return f1, (rest_f if rest_f and os.path.exists(rest_f + ".wav") else "")
# ---------------------------------------------------------------- AI call insights (record → Telnyx speech-to-text → summary)
REC_DIR = lambda: os.path.join(C["data_dir"], "rec")
KEEP_DIR = lambda: os.path.join(C["data_dir"], "rec", "keep")
REC_KEEP_DAYS = 3                                            # call audio is kept this long (for checking a call), transcripts 90 days
def rec_keep(f, cid):
    """Save a compressed copy of a recording to listen back to; returns its file name or ''."""
    try:
        os.makedirs(KEEP_DIR(), exist_ok=True)
        name = f"c{cid}-{int(os.path.getmtime(f))}.mp3"
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", f, "-ac", "1", "-b:a", "32k", os.path.join(KEEP_DIR(), name)], timeout=120)
        return name if r.returncode == 0 else ""
    except Exception as e:
        sys.stderr.write(f"rec keep {f}: {e}\n"); return ""
# Area codes of the states where everyone on a call must agree to recording: outgoing calls to these are never recorded
# (CA, CT, DE, FL, IL, MD, MA, MI, MT, NV, NH, PA, WA)
ALL_PARTY_AREAS = set("""209 213 279 310 323 341 350 357 369 408 415 424 442 510 530 559 562 619 626 628 650 657 661 669 707 714 738 747 760 805 818 820 831 837 840 858 909 916 925 949 951
203 475 860 959  302  239 305 321 324 352 386 407 448 561 645 656 689 727 728 754 772 786 813 850 863 904 941 954
217 224 309 312 331 447 464 618 630 708 730 773 779 815 847 861 872  227 240 301 410 443 667  339 351 413 508 617 774 781 857 978
231 248 269 313 517 586 616 679 734 810 906 947 989  406  702 725 775  603  215 223 267 272 412 445 484 570 582 610 717 724 814 835 878
206 253 360 425 509 564""".split())
def all_party_area(dest):
    d = digits(dest)
    if len(d) == 11 and d[0] == "1": d = d[1:]
    return len(d) != 10 or d[:3] in ALL_PARTY_AREAS        # not a normal US/Canada number → don't record either
REC_TXT = {"en": "This call may be recorded for quality and training.", "es": "Esta llamada puede ser grabada para fines de calidad y capacitación.",
           "pt": "Esta chamada pode ser gravada para fins de qualidade e treinamento."}
def rec_notice(co):
    h = holdq_cfg(co); lang = h.get("lang") if h.get("lang") in REC_TXT else "en"
    f = greet_file(co["id"], "rec-" + lang)
    if not os.path.exists(f + ".wav") and not tts(REC_TXT[lang], f, lang, co["voice"]): return ""
    os.makedirs(REC_DIR(), exist_ok=True)
    return f
INSIGHT_TOPICS = ["load status / ETA", "new load / booking", "pickup or delivery problem", "paperwork / BOL", "pay / settlement",
                  "rate question", "carrier setup", "breakdown / emergency", "sales / customer", "other"]
def ai_transcribe(path):
    """Telnyx speech-to-text (OpenAI-compatible) → text."""
    b = "gs" + secrets.token_hex(8)
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{C.get('stt_model', 'openai/whisper-large-v3-turbo')}\r\n"
            f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"call.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + open(path, "rb").read() + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request("https://api.telnyx.com/v2/ai/audio/transcriptions", data=body, method="POST",
                                 headers={"Authorization": "Bearer " + C["telnyx_api_key"], "Content-Type": f"multipart/form-data; boundary={b}"})
    return (json.loads(urllib.request.urlopen(req, timeout=180).read() or b"{}").get("text") or "").strip()
def ai_chat(system, user):
    """Telnyx chat completions (OpenAI-compatible); tries the configured model, then a couple of fallbacks."""
    models = [m for m in [C.get("ai_model"), "zai-org/GLM-5.2", "meta-llama/Meta-Llama-3.1-70B-Instruct", "meta-llama/Meta-Llama-3.1-8B-Instruct"] if m]
    last = None
    for m in models:
        try:
            req = urllib.request.Request("https://api.telnyx.com/v2/ai/chat/completions", method="POST",
                data=json.dumps({"model": m, "temperature": 0, "max_tokens": 700, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}).encode(),
                headers={"Authorization": "Bearer " + C["telnyx_api_key"], "Content-Type": "application/json"})
            j = json.loads(urllib.request.urlopen(req, timeout=120).read())
            return (j["choices"][0]["message"].get("content") or "").strip()
        except Exception as e: last = e
    raise RuntimeError(f"AI not answering: {last}")
def insight_of(transcript, ctx):
    sysmsg = ("You review phone calls for a trucking company's dispatch and brokerage office (Ace Doran). "
              "Answer ONLY with a JSON object, no other text, with these keys: "
              '"summary" (1-2 short sentences: who called, what they needed, how it ended), '
              f'"topic" (one of: {", ".join(INSIGHT_TOPICS)}), "mood" ("happy", "neutral" or "upset"), '
              '"follow_up" (true only if someone at the office still has to do something or call someone back; false when the call only reached voicemail, an automated phone menu or a robocall and nobody was spoken to), '
              '"follow_note" (what exactly to do, with names, phone numbers, load/order details and day, or ""), '
              '"order_no" (an order / load number mentioned, digits only, or ""), "caller_name" (or ""), '
              '"caller_role" ("driver", "carrier", "broker", "shipper", "customer" or "other"), '
              '"highlights" (a list of 2-6 very short points to remember from the call: names, phone numbers, load/order numbers, rates and amounts, '
              'pickup/delivery places and times, truck/trailer details, and anything our employee promised to do; [] if nothing worth noting). '
              'Never invent facts that are not in the call.')
    out = ai_chat(sysmsg, f"Call details: {ctx}\n\nTranscript:\n{transcript[:12000]}")
    m = re.search(r"\{.*\}", out, re.S)
    j = json.loads(m.group(0)) if m else {}
    t = str(j.get("topic") or "other").lower()
    return {"summary": str(j.get("summary") or "")[:600], "topic": t if t in INSIGHT_TOPICS else "other",
            "mood": str(j.get("mood") or "neutral").lower() if str(j.get("mood") or "").lower() in ("happy", "neutral", "upset") else "neutral",
            "follow_up": 1 if j.get("follow_up") in (True, "true", "yes", 1) else 0, "follow_note": str(j.get("follow_note") or "")[:300],
            "order_no": digits(str(j.get("order_no") or ""))[:12], "caller_name": str(j.get("caller_name") or "")[:80],
            "caller_role": str(j.get("caller_role") or "other").lower()[:20],
            "highlights": [str(x)[:200] for x in (j.get("highlights") if isinstance(j.get("highlights"), list) else [])][:6]}
def insights_run(limit=20, quiet=False):
    """Cron (every 5 min): each finished recording → transcript + summary row in call_insights, then the audio is deleted."""
    d = REC_DIR()
    if not os.path.isdir(d) or not C.get("telnyx_api_key"): return 0
    n = 0
    for f in sorted(glob.glob(os.path.join(d, "c*.wav")), key=os.path.getmtime)[:limit]:
        if time.time() - os.path.getmtime(f) < 90: continue            # still being written (call in progress)
        m = re.match(r"c(\d+)-", os.path.basename(f))
        cid = int(m.group(1)) if m else 0
        secs = max(0, (os.path.getsize(f) - 44) // 16000)
        try:
            with db() as con:
                call = con.execute("SELECT * FROM calls WHERE id=?", (cid,)).fetchone()
                cu = con.execute("SELECT * FROM customers WHERE sip_user=?", (call["sip_user"],)).fetchone() if call else None
                if not call or not cu or not cu["company_id"] or secs < 12:
                    os.remove(f); continue                                   # too short to say anything / unknown call
                names = {r["sip_user"]: r["display_name"] for r in con.execute("SELECT sip_user, display_name FROM customers WHERE company_id=?", (cu["company_id"],))}
            kept = rec_keep(f, cid)
            text = ai_transcribe(f)
            if call["direction"] == "out":
                ctx = f"OUTGOING call made by our employee {names.get(call['sip_user'], '')} to {call['peer']}, {secs} seconds. The 'caller' fields mean the person our employee called."
            else: ctx = f"caller {call['peer']}, called {names.get(call['sip_user'], '')}{' / ' + call['dept'] if 'dept' in call.keys() and call['dept'] else ''}, answered by {names.get(call['answered_by'] if 'answered_by' in call.keys() else '', '')}, {secs} seconds"
            ins = insight_of(text, ctx) if len(text) > 30 else {"summary": "(too little talk to summarize)", "topic": "other", "mood": "neutral", "follow_up": 0, "follow_note": "", "order_no": "", "caller_name": "", "caller_role": "other"}
            with db() as con:
                prev = con.execute("SELECT transcript, secs, audio FROM call_insights WHERE call_id=?", (cid,)).fetchone()
                audio = [kept] if kept else []
                if prev:                                                     # a transferred call: two recordings — keep them together
                    text = (prev["transcript"] or "") + "\n--- (transferred) ---\n" + text; secs += prev["secs"] or 0
                    audio = [a for a in (prev["audio"] or "").split(",") if a] + audio
                con.execute("""INSERT OR REPLACE INTO call_insights (call_id, company_id, started_at, caller, line, answered_by, dept, secs, transcript, summary, topic, mood,
                               follow_up, follow_note, order_no, caller_name, caller_role, done_at, direction) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (cid, cu["company_id"], call["started_at"], call["peer"], call["sip_user"], call["answered_by"] if "answered_by" in call.keys() else "",
                             call["dept"] if "dept" in call.keys() else "", secs, text, ins["summary"], ins["topic"], ins["mood"], ins["follow_up"], ins["follow_note"],
                             ins["order_no"], ins["caller_name"], ins["caller_role"], iso(now()), call["direction"]))
                con.execute("UPDATE call_insights SET audio=?, highlights=? WHERE call_id=?", (",".join(audio), json.dumps(ins.get("highlights") or []), cid))
                con.commit()
            os.remove(f); n += 1
        except Exception as e:
            sys.stderr.write(f"insights {f}: {e}\n")
            if time.time() - os.path.getmtime(f) > 3 * 86400:
                try: os.remove(f)                                          # give up on a recording after 3 days
                except OSError: pass
    for k in glob.glob(os.path.join(KEEP_DIR(), "*.mp3")):              # call audio kept 3 days
        try:
            if time.time() - os.path.getmtime(k) > REC_KEEP_DAYS * 86400: os.remove(k)
        except OSError: pass
    with db() as con:                                                    # transcripts kept 90 days
        con.execute("DELETE FROM call_insights WHERE started_at < ?", (iso(now() - dt.timedelta(days=90)),)); con.commit()
    if not quiet: print(f"insights: {n} calls summarized")
    return n
def insights_json(con, co, days=7):
    since = iso(now() - dt.timedelta(days=max(1, min(90, int(days)))))
    ms = {r["sip_user"]: r for r in con.execute("SELECT * FROM customers WHERE company_id=?", (co["id"],))}
    calls = [r for r in con.execute(f"SELECT * FROM calls WHERE started_at>=? AND sip_user IN ({','.join('?' * len(ms))}) ORDER BY id", (since, *ms)).fetchall()] if ms else []
    inc = [c for c in calls if c["direction"] == "in"]
    ans = [c for c in inc if (c["answered_by"] if "answered_by" in c.keys() else "") or c["result"] == "answered"]
    outs = [c for c in calls if c["direction"] == "out"]
    missed = [c for c in inc if c not in ans]
    callback = lambda c: any(o["peer"] == c["peer"] and o["started_at"] >= c["started_at"] for o in outs) or any(x["peer"] == c["peer"] and x["started_at"] > c["started_at"] and x in ans for x in inc)
    unret = [c for c in missed if c["peer"] and not callback(c)]
    hours = {}
    for c in inc:
        try: hr = (dt.datetime.strptime(c["started_at"][:19], "%Y-%m-%d %H:%M:%S") - dt.timedelta(hours=6)).hour
        except ValueError: continue
        hours[hr] = hours.get(hr, 0) + 1
    rep_ = {}
    for c in inc: rep_[c["peer"]] = rep_.get(c["peer"], 0) + 1
    per = {}
    for c in ans:
        w = (c["answered_by"] if "answered_by" in c.keys() else "") or c["sip_user"]
        per[w] = per.get(w, 0) + 1
    nm = lambda u: (ms[u]["display_name"] if u in ms else u) or u
    items = [dict(r) for r in con.execute("SELECT call_id, started_at, caller, line, answered_by, dept, secs, summary, topic, mood, follow_up, follow_note, order_no, caller_name, caller_role, direction, audio FROM call_insights WHERE company_id=? AND started_at>=? ORDER BY started_at DESC LIMIT 300", (co["id"], since))]
    for it in items:
        it["line_name"] = nm(it["line"]); it["answered_name"] = nm(it["answered_by"]) if it["answered_by"] else ""
        it["audio"] = [i for i, a in enumerate((it.get("audio") or "").split(",")) if a and os.path.exists(os.path.join(KEEP_DIR(), a))]
    topics = {}
    for it in items: topics[it["topic"]] = topics.get(it["topic"], 0) + 1
    return {"days": int(days), "on": bool(holdq_cfg(co).get("rec")),
            "calls_in": len(inc), "answered": len(ans), "missed": len(missed), "calls_out": len(outs),
            "unreturned": [{"caller": c["peer"], "at": c["started_at"], "line": nm(c["sip_user"])} for c in unret[-50:]][::-1],
            "by_person": sorted([{"name": nm(u), "answered": n} for u, n in per.items()], key=lambda x: -x["answered"]),
            "hours": [{"hour": h, "calls": hours.get(h, 0)} for h in range(5, 21)],
            "repeat": sorted([{"caller": p, "calls": n} for p, n in rep_.items() if p and n >= 3], key=lambda x: -x["calls"])[:15],
            "topics": sorted([{"topic": t, "calls": n} for t, n in topics.items()], key=lambda x: -x["calls"]),
            "upset": sum(1 for it in items if it["mood"] == "upset"), "follow_ups": sum(1 for it in items if it["follow_up"]),
            "summarized": len(items), "items": items}
# ---------------------------------------------------------------- Fax (Telnyx Programmable Fax: send a PDF from the company number)
FAX_NAME = re.compile(r"f_[0-9a-f]{32}\.pdf")
FAX_FINAL = ("delivered", "failed", "canceled", "received")
FAX_KEEP_DAYS = 30                                            # sent and received fax PDFs are kept this long (viewable in the Office)
def fax_dir():
    d = os.path.join(C["data_dir"], "fax"); os.makedirs(d, exist_ok=True); return d
def voice_profile_id():
    """The Outbound Voice Profile our phone calls already use (so faxes may dial out the same way)."""
    cid = C.get("telnyx_connection_id")
    if cid:
        for kind in ("credential_connections", "ip_connections", "fqdn_connections"):
            try:
                o = ((telnyx("GET", f"/{kind}/{cid}").get("data") or {}).get("outbound") or {})
                if o.get("outbound_voice_profile_id"): return str(o["outbound_voice_profile_id"])
            except Exception: pass
    ps = telnyx("GET", "/outbound_voice_profiles?page[size]=20").get("data") or []
    ps = [p for p in ps if p.get("enabled", True)] or ps
    return str(ps[0]["id"]) if ps else ""
def fax_app_id(con):
    """The Telnyx Fax Application faxes are sent with — made automatically the first time, with our outbound voice profile."""
    a = setting(con, "fax_app_id")
    hook = f"https://{C['sip_domain']}/api/fax/in/{C.get('sms_hook_token') or 'x'}"
    if not a:
        j = telnyx("POST", "/fax_applications", {"application_name": "GlobaleSIM Fax", "webhook_event_url": hook, "active": True})
        a = str((j.get("data") or {}).get("id") or "")
        if not a: raise ApiError(502, "Could not set up faxing at Telnyx.")
        set_setting(con, "fax_app_id", a); con.commit()
    if not setting(con, "fax_app_ovp"):
        ovp = voice_profile_id()
        if not ovp: raise ApiError(502, "Faxing needs an outbound voice profile at Telnyx — none was found.")
        telnyx("PATCH", f"/fax_applications/{a}", {"application_name": "GlobaleSIM Fax", "webhook_event_url": hook, "active": True,
                                                   "outbound": {"outbound_voice_profile_id": ovp}})
        set_setting(con, "fax_app_ovp", ovp); con.commit()
    return a
def fax_merge(cover, pdf):
    """Cover sheet first, then the document (poppler's pdfunite)."""
    import shutil, tempfile
    if not shutil.which("pdfunite"): raise ApiError(500, "Cover sheets need poppler-utils on the phone server (apt install poppler-utils).")
    with tempfile.TemporaryDirectory() as t:
        a, b, o = (os.path.join(t, x) for x in ("c.pdf", "d.pdf", "o.pdf"))
        open(a, "wb").write(cover); open(b, "wb").write(pdf)
        r = subprocess.run(["pdfunite", a, b, o], capture_output=True, timeout=60)
        if r.returncode or not os.path.isfile(o): raise ApiError(400, "The cover sheet could not be added to this PDF.")
        return open(o, "rb").read()
def fax_send(con, cu, to, pdf, name="", cover=b""):
    d = digits(to)
    if len(d) == 10: d = "1" + d
    if len(d) < 11 or d.startswith("1911") or d[:4] in ("1900", "1976"): raise ApiError(400, "Enter a full 10-digit fax number.")
    if not pdf.startswith(b"%PDF"): raise ApiError(400, "The file must be a PDF.")
    if len(pdf) > 20 * 1024 * 1024: raise ApiError(400, "The PDF is too big (20 MB max).")
    if cover:
        if not cover.startswith(b"%PDF"): raise ApiError(400, "The cover sheet could not be read.")
        pdf = fax_merge(cover, pdf)
    co = co_of(con, cu)
    main = con.execute("SELECT did FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone() if co and co["main_user"] else None
    frm = digits((main["did"] if main and main["did"] else "") or cu["did"] or "")
    if not frm: raise ApiError(400, "Your line has no phone number to send a fax from.")
    if len(frm) == 10: frm = "1" + frm
    fname = "f_" + secrets.token_hex(16) + ".pdf"
    with open(os.path.join(fax_dir(), fname), "wb") as f: f.write(pdf)
    j = telnyx("POST", "/faxes", {"connection_id": fax_app_id(con), "media_url": f"https://{C['sip_domain']}/api/fax/m/{fname}",
                                  "to": "+" + d, "from": "+" + frm, "quality": "high", "store_media": False})
    fd = j.get("data") or {}
    cur = con.execute("INSERT INTO faxes (company_id, sip_user, to_num, from_num, fax_id, status, pages, reason, file, name, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (co["id"] if co else 0, cu["sip_user"], d, frm, str(fd.get("id") or ""), str(fd.get("status") or "queued"), 0, "", fname, str(name or "")[:120], iso(now()), iso(now())))
    con.commit()
    return {"ok": True, "id": cur.lastrowid, "status": fd.get("status") or "queued"}
def fax_update(con, fax_id, data):
    st = str(data.get("status") or "")
    if not st: return
    con.execute("UPDATE faxes SET status=?, pages=COALESCE(?, pages), reason=?, updated_at=? WHERE fax_id=?",
                (st, data.get("page_count"), str(data.get("failure_reason") or "")[:200], iso(now()), fax_id))
    con.commit()
def fax_numbers(con):
    """{fax number (11 digits): company id} — numbers moved to the fax application, so they receive faxes."""
    return {r["k"][8:]: int(r["v"]) for r in con.execute("SELECT k, v FROM settings WHERE k LIKE 'fax_did_%'").fetchall() if str(r["v"]).isdigit()}
def fax_pagecount(fp):
    try:
        m = re.search(r"Pages:\s+(\d+)", subprocess.run(["pdfinfo", fp], capture_output=True, text=True, timeout=20).stdout)
        return int(m.group(1)) if m else 0
    except Exception: return 0
def fax_list(con, cu):
    co = co_of(con, cu)
    where, arg = ("company_id=?", co["id"]) if co else ("sip_user=?", cu["sip_user"])
    rows = con.execute(f"SELECT * FROM faxes WHERE {where} ORDER BY id DESC LIMIT 40", (arg,)).fetchall()
    for r in [r for r in rows if r["status"] not in FAX_FINAL and (r["direction"] or "out") == "out"][:5]:   # still going: ask Telnyx how it is doing
        try: fax_update(con, r["fax_id"], telnyx("GET", f"/faxes/{r['fax_id']}").get("data") or {})
        except Exception as e: sys.stderr.write(f"fax status: {e}\n")
    for f in glob.glob(os.path.join(fax_dir(), "*.pdf")) + glob.glob(os.path.join(fax_dir(), "pages", "*.png")):   # kept FAX_KEEP_DAYS, then gone
        try:
            if time.time() - os.path.getmtime(f) > FAX_KEEP_DAYS * 86400: os.remove(f)
        except OSError: pass
    names = {m["sip_user"]: m["display_name"] for m in (co_members(con, co["id"]) if co else [])}
    rows = con.execute(f"SELECT * FROM faxes WHERE {where} ORDER BY id DESC LIMIT 40", (arg,)).fetchall()
    out = []
    for r in rows:
        fp = os.path.join(fax_dir(), r["file"] or "-")
        has = bool(r["file"]) and os.path.isfile(fp)
        pg = r["pages"] or 0
        if has and not pg:
            pg = fax_pagecount(fp)
            if pg: con.execute("UPDATE faxes SET pages=? WHERE id=?", (pg, r["id"])); con.commit()
        out.append({"id": r["id"], "dir": r["direction"] or "out", "to": r["to_num"], "from": r["from_num"], "status": r["status"], "pages": pg,
                    "reason": r["reason"] or "", "name": r["name"] or "", "by": names.get(r["sip_user"], ""), "at": r["created_at"], "file": has})
    return out
def fax_row(con, cu, fid):
    """A fax this person's company sent or received, and its PDF on disk."""
    if not str(fid).isdigit(): raise ApiError(404, "Fax not found.")
    co = co_of(con, cu)
    r = con.execute("SELECT * FROM faxes WHERE id=?", (int(fid),)).fetchone()
    if not r or (r["company_id"] != co["id"] if co else r["sip_user"] != cu["sip_user"]): raise ApiError(404, "Fax not found.")
    fp = os.path.join(fax_dir(), r["file"] or "-")
    if not r["file"] or not os.path.isfile(fp): raise ApiError(404, f"This fax is no longer kept (faxes are kept {FAX_KEEP_DAYS} days).")
    return r, fp
def fax_page_png(fp, n):
    """Page n of a fax as a PNG picture (made once with poppler's pdftoppm, then cached)."""
    d = os.path.join(fax_dir(), "pages"); os.makedirs(d, exist_ok=True)
    base = os.path.join(d, os.path.basename(fp)[:-4] + f"-{int(n)}")
    if not os.path.isfile(base + ".png"):
        try: subprocess.run(["pdftoppm", "-png", "-r", "110", "-f", str(n), "-l", str(n), "-singlefile", fp, base], capture_output=True, timeout=60)
        except FileNotFoundError: raise ApiError(500, "Fax pictures need poppler-utils on the phone server.")
    if not os.path.isfile(base + ".png"): raise ApiError(404, "No such page.")
    with open(base + ".png", "rb") as f: return f.read()
_fax_busy = set()
def fax_receive(p):
    """A fax came in on a company's fax number (webhook fax.received): keep the PDF and email the owner."""
    fid = str(p.get("fax_id") or "")
    if not fid or fid in _fax_busy: return
    _fax_busy.add(fid)
    try:
        to = digits(p.get("to")); frm = digits(p.get("from"))
        if len(to) == 10: to = "1" + to
        with db() as con:
            cid = fax_numbers(con).get(to)
            if not cid or con.execute("SELECT 1 FROM faxes WHERE fax_id=?", (fid,)).fetchone(): return
        url = str(p.get("media_url") or "")
        if not url.startswith("https://"): url = str((telnyx("GET", f"/faxes/{fid}").get("data") or {}).get("media_url") or "")
        if not url.startswith("https://"): raise Exception("no media url")
        pdf = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "gsvoice"}), timeout=90).read()
        if not pdf.startswith(b"%PDF"): raise Exception("not a PDF")
        fname = "r_" + secrets.token_hex(16) + ".pdf"; fp = os.path.join(fax_dir(), fname)
        with open(fp, "wb") as f: f.write(pdf)
        pages = int(p.get("page_count") or 0) or fax_pagecount(fp)
        with db() as con:
            con.execute("INSERT INTO faxes (company_id, sip_user, to_num, from_num, fax_id, status, pages, reason, file, name, created_at, updated_at, direction) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, "", to, frm, fid, "received", pages, "partly received" if p.get("partial_content") else "", fname, "", iso(now()), iso(now()), "in"))
            con.commit()
            co = con.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
            owner = con.execute("SELECT email FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone() if co and co["main_user"] else None
        fmt = lambda d: (lambda x: f"({x[0:3]}) {x[3:6]}-{x[6:]}" if len(x) == 10 else (d or "unknown"))(d[-10:])
        office = re.sub(r"app\.php.*$", "office.php", C.get("notify_url") or "") or "the Office"
        if owner and owner["email"]:
            site_mail(owner["email"], f"New fax from {fmt(frm)} ({pages} page{'s' if pages != 1 else ''})",
                      f"A fax just came in.\n\nFrom: {fmt(frm)}\nTo: {fmt(to)} (your fax number)\nPages: {pages}\n\n"
                      f"Open it in the Office, Fax tab: {office}\nFaxes are kept {FAX_KEEP_DAYS} days.\n")
    except Exception as e: sys.stderr.write(f"fax receive {fid}: {e!r}\n")
    finally: _fax_busy.discard(fid)
def fax_number_cli(a):
    """fax-number <company id> [number]: list spare pool numbers, or make one the company's fax number."""
    if not a or not a[0].isdigit(): print("usage: gsvoice.py fax-number <company id> [10-digit number]"); return
    cid = int(a[0])
    with db() as con:
        co = con.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
        if not co: print("No such company."); return
        cur = [k for k, v in fax_numbers(con).items() if v == cid]
        print("Fax number now: " + (", ".join(k[1:] for k in cur) if cur else "none"))
        watch = watch_targets(con)[0]
        spare = [r["number"] for r in con.execute("SELECT number, phone_id FROM stock ORDER BY number").fetchall()
                 if r["phone_id"] and not is_alt(r["phone_id"]) and len(r["number"]) == 11 and r["number"] != watch]
        if len(a) < 2:
            print("Spare numbers you can pick:" if spare else "No spare Telnyx numbers in the pool.")
            for n in spare[:40]: print("   " + n[1:])
            return
        d = digits(a[1]); d = "1" + d if len(d) == 10 else d
        if d not in spare: print("That number is not a spare Telnyx number in the pool (or it is the outage-test number)."); return
        pid = con.execute("SELECT phone_id FROM stock WHERE number=?", (d,)).fetchone()["phone_id"]
        telnyx("PATCH", f"/phone_numbers/{pid}", {"connection_id": fax_app_id(con)})
        con.execute("DELETE FROM stock WHERE number=?", (d,))
        set_setting(con, "fax_did_" + d, str(cid)); event(con, "admin", "fax_number", f"{d} -> company {cid}"); con.commit()
        print(f"Done: {d[1:]} now receives faxes for company {cid}. Send a test fax to it.")
def is_winchester(card): return any("winchester" in (card.get(k) or "").lower() for k in ("orig", "dest"))
def hq_ord_file(hid, kind): return os.path.join(C["data_dir"], "hqord", (f"h{int(hid)}" if str(hid).isdigit() else str(hid)) + f"-{kind}")
def hq_ord_clean(hid):
    for f in glob.glob(os.path.join(C["data_dir"], "hqord", f"h{int(hid)}-*")):
        try: os.remove(f)
        except OSError: pass

def hq_users(con, co, tgt):
    """The people a waiting call is for: 'd:<dept id>' → the department's members; 'u:a,b' → those lines."""
    if tgt.startswith("d:"):
        _, ms = dept_members(con, co, tgt[2:], free_first=False)
        return [m["sip_user"] for m in ms]
    return [u for u in tgt[2:].split(",") if u]

# ---------------------------------------------------------------- GlobaleSIM Free: app-to-app calls + chat, no phone number
FREE_DIAL = "77"          # the apps dial 77 + the 7-digit GlobaleSIM ID
def gsid_new(con):
    while True:
        g = str(1000000 + secrets.randbelow(9000000))
        if not con.execute("SELECT 1 FROM customers WHERE gsid=?", (g,)).fetchone(): return g

def gsid_of(con, c):
    """The account's GlobaleSIM ID (made the first time it is asked for)."""
    if c["gsid"]: return c["gsid"]
    g = gsid_new(con); con.execute("UPDATE customers SET gsid=? WHERE sip_user=?", (g, c["sip_user"])); return g

# free usernames: 5-20 letters/numbers/dot/underscore, starting with a letter (short 3-4 letter names are kept for later, as premium)
UNAME = re.compile(r"[a-z][a-z0-9._]{4,19}")
UNAME_RESERVED = {"globalesim", "support", "soporte", "admin", "administrator", "official", "oficial", "help", "ayuda", "billing", "security",
                  "nelson", "acedoran", "telnyx", "paypal", "whatsapp", "facebook", "instagram", "apple", "google", "police", "policia"}
def uname_norm(x): return str(x or "").strip().lower().lstrip("@")

def free_who(con, gsid):
    """Someone by GlobaleSIM ID (7 digits) or @username."""
    raw = str(gsid or "").strip()
    if raw.startswith("@") or re.search(r"[a-zA-Z]", raw):
        u = uname_norm(raw)
        return con.execute("SELECT * FROM customers WHERE uname=? AND status='active'", (u,)).fetchone() if UNAME.fullmatch(u) else None
    g = digits(raw)
    return con.execute("SELECT * FROM customers WHERE gsid=? AND status='active'", (g,)).fetchone() if len(g) == 7 else None

def free_json(con, c, secret=False):
    d = {"sip_user": c["sip_user"], "gsid": gsid_of(con, c), "username": c["uname"] or "", "name": c["display_name"] or "", "email": c["email"], "plan": c["plan"],
         "status": c["status"], "sip_server": C["sip_domain"], "dial_prefix": "", "banned": free_banned(con, c["gsid"])}
    if secret: d["sip_pass"] = c["sip_pass"]
    return d

FREE_SPAM_REPORTS = 3   # this many different people report someone → no more free calls or messages for them

def free_banned(con, gsid):
    return bool(gsid) and con.execute("SELECT COUNT(*) FROM free_reports WHERE target=?", (gsid,)).fetchone()[0] >= FREE_SPAM_REPORTS

def free_count(con, sql, args):
    return con.execute(sql, args).fetchone()[0]

def free_push(con, to_user, title, body, url="globalesim://chat"):
    """iPhone alert for a new chat message (Android shows it when the app checks)."""
    r = con.execute("SELECT push_token, push_platform FROM customers WHERE sip_user=? AND push_token IS NOT NULL AND push_token<>''", (to_user,)).fetchone()
    if not r or not apns_ready(): return
    try:
        apns_send_many([(r["push_token"], {"aps": {"alert": {"title": title, "body": body[:140]}, "sound": "default", "thread-id": "chat"}, "url": url},
                         "chat-" + secrets.token_hex(4), r["push_platform"] or "ios")])
    except Exception as e:
        sys.stderr.write("free_push %r\n" % e)

def free_api(con, method, p, q, body):
    """/free/... — called only by the website (same token as the rest of the API)."""
    L = C.get("free_limits") or {}
    if p == ["free", "signup"] and method == "POST":           # email (already confirmed by the website) → the free account, made once
        email = (body.get("email") or "").strip().lower(); name = str(body.get("name") or "").strip()[:40]
        if "@" not in email: raise ApiError(400, "email required")
        c = con.execute("SELECT * FROM customers WHERE email=? AND status<>'canceled' ORDER BY created_at LIMIT 1", (email,)).fetchone()
        if not c:
            user = "f" + secrets.token_hex(5)
            con.execute("INSERT INTO customers (sip_user, sip_pass, email, plan, period_anchor, created_at, display_name, gsid) VALUES (?,?,?,?,?,?,?,?)",
                        (user, secrets.token_urlsafe(18), email, "free", now().date().isoformat(), iso(now()), name or re.sub(r"[._\d-]+", " ", email.split("@")[0]).strip().title()[:40] or "GlobaleSIM", gsid_new(con)))
            event(con, user, "created", "free"); con.commit(); write_pjsip(con)
            c = con.execute("SELECT * FROM customers WHERE sip_user=?", (user,)).fetchone()
        elif name and not c["display_name"]:
            con.execute("UPDATE customers SET display_name=? WHERE sip_user=?", (name, c["sip_user"]))
        d = free_json(con, c, secret=True); con.commit(); return d
    if p == ["free", "find"] and method == "GET":              # look someone up by GlobaleSIM ID or email
        c = free_who(con, q.get("gsid")) if q.get("gsid") else con.execute("SELECT * FROM customers WHERE email=? AND status<>'canceled' ORDER BY created_at LIMIT 1", ((q.get("email") or "").strip().lower(),)).fetchone()
        if not c: raise ApiError(404, "not found")
        d = free_json(con, c, secret=bool(q.get("email"))); con.commit()
        if not q.get("email"): d.pop("email", None); d.pop("sip_user", None)
        return d
    if len(p) >= 3 and p[0] == "free":
        me = con.execute("SELECT * FROM customers WHERE sip_user=? AND status<>'canceled'", (p[1],)).fetchone()
        if not me: raise ApiError(404, "no such account")
        mid = gsid_of(con, me); sub = p[2]
        if sub == "username" and method == "POST":              # pick / change the free username (or clear it with "")
            u = uname_norm(body.get("username"))
            if not u:
                con.execute("UPDATE customers SET uname=NULL WHERE sip_user=?", (me["sip_user"],)); con.commit(); return {"ok": True, "username": ""}
            if not UNAME.fullmatch(u): raise ApiError(400, "Use 5 to 20 letters, numbers, dots or _ , starting with a letter.")
            if u in UNAME_RESERVED or any(w in u for w in ("globalesim", "admin", "support", "soporte")): raise ApiError(409, "That username isn't available.")
            if con.execute("SELECT 1 FROM customers WHERE uname=? AND sip_user<>?", (u, me["sip_user"])).fetchone(): raise ApiError(409, "That username is taken. Try another.")
            con.execute("UPDATE customers SET uname=? WHERE sip_user=?", (u, me["sip_user"])); event(con, me["sip_user"], "free_uname", u); con.commit()
            return {"ok": True, "username": u}
        if sub == "name" and method == "POST":
            nm = str(body.get("name") or "").strip()[:40]
            if not nm: raise ApiError(400, "name required")
            con.execute("UPDATE customers SET display_name=? WHERE sip_user=?", (nm, me["sip_user"])); con.commit(); return {"ok": True}
        if sub == "contacts" and method == "GET":
            out = []
            for r in con.execute("SELECT fc.peer, fc.name, fc.blocked, c.display_name, c.status, c.uname FROM free_contacts fc LEFT JOIN customers c ON c.gsid=fc.peer WHERE fc.owner=? ORDER BY fc.added DESC", (mid,)):
                last = con.execute("SELECT * FROM chat WHERE (frm=? AND too=?) OR (frm=? AND too=?) ORDER BY id DESC LIMIT 1", (mid, r["peer"], r["peer"], mid)).fetchone()
                unread = free_count(con, "SELECT COUNT(*) FROM chat WHERE frm=? AND too=? AND seen=0", (r["peer"], mid))
                out.append({"gsid": r["peer"], "username": r["uname"] or "", "name": r["name"] or r["display_name"] or r["peer"], "their_name": r["display_name"] or "", "blocked": bool(r["blocked"]),
                            "active": r["status"] == "active", "unread": unread,
                            "last": ({"id": last["id"], "mine": last["frm"] == mid, "body": last["body"] or "", "media": bool(last["media"]), "at": last["at"]} if last else None)})
            out.sort(key=lambda x: (x["last"] or {}).get("id", 0), reverse=True)
            con.commit()
            return {"me": free_json(con, me), "contacts": out, "unread": sum(x["unread"] for x in out)}
        if sub == "contacts" and len(p) == 3 and method == "POST":  # add someone (from an invite link or their ID) — both see each other
            if free_banned(con, mid): raise ApiError(403, "Free service is off for this account because of spam reports.")
            other = free_who(con, body.get("gsid"))
            if not other or other["gsid"] == mid: raise ApiError(404, "No one has that GlobaleSIM ID or username.")
            if free_count(con, "SELECT COUNT(*) FROM free_contacts WHERE owner=? AND added>=?", (mid, iso(now() - dt.timedelta(days=1)))) >= L.get("contacts_per_day", 40):
                raise ApiError(429, "Too many new contacts today. Try again tomorrow.")
            if con.execute("SELECT 1 FROM free_contacts WHERE owner=? AND peer=? AND blocked=1", (other["gsid"], mid)).fetchone():
                raise ApiError(403, "This person can't be added.")
            nm = str(body.get("name") or "").strip()[:40] or None
            con.execute("INSERT OR IGNORE INTO free_contacts (owner, peer, name, added) VALUES (?,?,?,?)", (mid, other["gsid"], nm, iso(now())))
            if nm: con.execute("UPDATE free_contacts SET name=? WHERE owner=? AND peer=?", (nm, mid, other["gsid"]))
            con.execute("INSERT OR IGNORE INTO free_contacts (owner, peer, name, added) VALUES (?,?,?,?)", (other["gsid"], mid, None, iso(now())))
            event(con, me["sip_user"], "free_contact", other["gsid"]); con.commit()
            return {"ok": True, "gsid": other["gsid"], "name": nm or other["display_name"] or other["gsid"]}
        if sub == "contacts" and len(p) == 5 and method == "POST":   # /free/<u>/contacts/<gsid>/(rename|delete|block|unblock)
            peer, act = digits(p[3]), p[4]
            if act == "rename": con.execute("UPDATE free_contacts SET name=? WHERE owner=? AND peer=?", (str(body.get("name") or "").strip()[:40] or None, mid, peer))
            elif act == "delete": con.execute("DELETE FROM free_contacts WHERE owner=? AND peer=?", (mid, peer))
            elif act in ("block", "unblock"): con.execute("UPDATE free_contacts SET blocked=? WHERE owner=? AND peer=?", (1 if act == "block" else 0, mid, peer))
            elif act == "report":                                  # spam: block them for me, and count the report (one per person)
                if peer == mid: raise ApiError(400, "bad request")
                con.execute("INSERT OR IGNORE INTO free_contacts (owner, peer, name, added) VALUES (?,?,?,?)", (mid, peer, None, iso(now())))
                con.execute("UPDATE free_contacts SET blocked=1 WHERE owner=? AND peer=?", (mid, peer))
                con.execute("INSERT OR IGNORE INTO free_reports (reporter, target, at) VALUES (?,?,?)", (mid, peer, iso(now())))
                event(con, me["sip_user"], "free_report", peer)
                if free_banned(con, peer):
                    t = con.execute("SELECT sip_user FROM customers WHERE gsid=?", (peer,)).fetchone()
                    if t: event(con, t["sip_user"], "free_banned", f"{FREE_SPAM_REPORTS}+ spam reports")
            else: raise ApiError(404, "unknown action")
            con.commit(); return {"ok": True}
        if sub == "chat" and len(p) == 4 and method == "GET":       # one conversation (newest 60, or after/before an id)
            peer = digits(p[3]); args = [mid, peer, peer, mid]; extra = ""
            if (q.get("after") or "").isdigit(): extra = " AND id>?"; args.append(int(q["after"]))
            elif (q.get("before") or "").isdigit(): extra = " AND id<?"; args.append(int(q["before"]))
            rows = con.execute("SELECT * FROM chat WHERE ((frm=? AND too=?) OR (frm=? AND too=?))" + extra + " ORDER BY id DESC LIMIT 60", args).fetchall()
            con.execute("UPDATE chat SET seen=1 WHERE frm=? AND too=? AND seen=0", (peer, mid)); con.commit()
            return {"messages": [{"id": r["id"], "mine": r["frm"] == mid, "body": r["body"] or "", "media": r["media"] or "", "mtype": r["mtype"] or "",
                                  "at": r["at"], "seen": bool(r["seen"])} for r in reversed(rows)]}
        if sub == "chat" and len(p) == 4 and method == "POST":      # send: text and/or one picture (base64)
            peer = digits(p[3]); other = free_who(con, peer)
            if free_banned(con, mid): raise ApiError(403, "Free service is off for this account because of spam reports.")
            if not other or not con.execute("SELECT 1 FROM free_contacts WHERE owner=? AND peer=?", (mid, peer)).fetchone(): raise ApiError(404, "Add this person first.")
            if con.execute("SELECT 1 FROM free_contacts WHERE owner=? AND peer=? AND blocked=1", (peer, mid)).fetchone(): raise ApiError(403, "This person isn't taking messages.")
            if free_count(con, "SELECT COUNT(*) FROM chat WHERE frm=? AND at>=?", (mid, iso(now() - dt.timedelta(days=1)))) >= L.get("msgs_per_day", 400):
                raise ApiError(429, "Daily message limit reached. Try again tomorrow.")
            txt = str(body.get("body") or "").strip()[:2000]; media = ""; mt = ""
            if body.get("media"):
                mt = str(body.get("type") or "")
                if mt not in ("image/jpeg", "image/png", "image/gif", "image/webp", "application/pdf"): raise ApiError(400, "Pictures (JPG, PNG) or PDF only.")
                raw = base64.b64decode(str(body["media"]).split(",")[-1], validate=False)
                if len(raw) > L.get("media_mb", 8) * 1048576: raise ApiError(400, "That file is too big.")
                d = os.path.join(C["data_dir"], "chat"); os.makedirs(d, exist_ok=True)
                media = "c_" + secrets.token_urlsafe(18) + {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp", "application/pdf": ".pdf"}[mt]
                with open(os.path.join(d, media), "wb") as f: f.write(raw)
            if not txt and not media: raise ApiError(400, "Type a message.")
            cur = con.execute("INSERT INTO chat (frm, too, body, media, mtype, at) VALUES (?,?,?,?,?,?)", (mid, peer, txt, media, mt, iso(now())))
            con.commit()
            free_push(con, other["sip_user"], me["display_name"] or ("GlobaleSIM " + mid), txt or ("📷 Picture" if mt.startswith("image/") else "📄 File"))
            return {"ok": True, "id": cur.lastrowid}
        if sub == "media" and len(p) == 4 and method == "GET":      # a chat file — only for the two people in that chat
            f = p[3]
            if not re.fullmatch(r"c_[A-Za-z0-9_-]{20,40}\.(jpg|png|gif|webp|pdf)", f or ""): raise ApiError(404, "no such file")
            if not con.execute("SELECT 1 FROM chat WHERE media=? AND (frm=? OR too=?)", (f, mid, mid)).fetchone(): raise ApiError(404, "no such file")
            path = os.path.join(C["data_dir"], "chat", f)
            if not os.path.exists(path): raise ApiError(404, "no such file")
            with open(path, "rb") as fh: raw = fh.read()
            return ("raw", raw, {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp", "pdf": "application/pdf"}[f.rsplit(".", 1)[1]])
        if sub == "unread" and method == "GET":
            n = free_count(con, "SELECT COUNT(*) FROM chat WHERE too=? AND seen=0", (mid,)); con.commit(); return {"unread": n}
    raise ApiError(404, "not found")

def agi_main(args):
    a = Agi()
    mode = args[0] if args else ""
    if mode == "appwake":                 # appwake <line> — [gs-appdelay], after the delay: what to ring for the phone app
        try: appwake_main(a, args)
        except Exception as e: sys.stderr.write(f"appwake: {e}\n"); a.set("GS_APPDIAL", "")
        return
    if mode == "pushwait":
        try: pushwait_main(a, args)
        except Exception as e: sys.stderr.write(f"pushwait: {e}\n")
        return
    try:
        _agi_modes(a, mode, args)
        if getattr(a, "cid", "") and sinch_on():         # our Sinch numbers call out through Sinch first
            with db() as con: a.set("GS_VIA", via_of(con, a.cid))
    finally:
        if _DIALU and mode not in ("ans", "qos", "charge", "vmsave"): a.set("GS_DIALU", ",".join(_DIALU))

def _agi_modes(a, mode, args):
    with _lock, db() as con:
        if mode == "out":                 # out <endpoint> <dest> [chosen caller ID]
            user, dest = base_user(args[1]), digits(args[2]); want_cid = digits(args[3]) if len(args) > 3 else ""
            a.set("GS_BASE", user)
            cust = con.execute("SELECT * FROM customers WHERE sip_user=?", (user,)).fetchone()
            ok, reason, maxsec = check_outbound(con, cust, dest)
            a.set("GS_OK", "1" if ok else "0"); a.set("GS_REASON", reason)
            if ok:
                co = co_of(con, cust)
                cur = con.execute("INSERT INTO calls (sip_user, direction, peer, started_at, billsec, result) VALUES (?,?,?,?,0,'dialing')", (user, "out", dest, iso(now())))
                cid_num = cust["did"] or co_main_did(con, co)
                if cust["did2"] and intl_of(dest) and intl_of(dest) == (cust["did2_cc"] or ""): cid_num = cust["did2"]   # calls to Mexico show the Mexican number
                if want_cid and want_cid in (cust["did"] or "", cust["did2"] or "", co_main_did(con, co) if co else ""): cid_num = want_cid   # only numbers this line may use
                con.execute("UPDATE calls SET cid_used=? WHERE id=?", (cid_num, cur.lastrowid))
                a.set("GS_CALLID", str(cur.lastrowid)); a.set("GS_CID", "+" + cid_num); a.set("GS_MAXMS", str(int(maxsec * 1000)))
                a.set("GS_CO", f"co{co['id']}" if co else ""); a.set("GS_COMAX", str(max(2, len(co_members(con, co["id"], True)))) if co else "0")
                a.set("GS_GMAX", str(C["guard"]["concurrent"])); a.set("GS_MAXSEC", str(max(60, int(maxsec))))
                if co and holdq_cfg(co).get("rec") and holdq_cfg(co).get("recout", True) and not all_party_area(dest):
                    a.set("__GS_RECOUT", "1")             # AI call insights on outgoing calls (no notice; never to all-party-consent states)
            else:
                event(con, user, "blocked_out", f"{reason} {dest}")
        elif mode in ("e911", "e933"):    # e911|e933 <endpoint>  — 911 call, or the 933 address read-back test
            orig = con.execute("SELECT * FROM customers WHERE sip_user=?", (base_user(args[1]),)).fetchone()
            cust, co = orig, co_of(con, orig)
            if cust and not cust["did"] and co:          # extension without its own number: the company's number and address
                cust = con.execute("SELECT * FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone()
            ok = bool(cust and cust["e911"] and cust["did"])
            a.set("GS_OK", "1" if ok else "0")
            if ok: a.set("GS_CID", "+" + cust["did"])
            test = mode == "e933"
            # the phone's live location (the app sends it the moment 911 is dialed). Phones that have sent one before get a short
            # wait (max 1.5 s) so it can ride along with the call; it goes to Telnyx, which passes it to the 911 center (PIDF-LO)
            g = geo_fresh(con, orig["sip_user"]) if orig is not None else None
            if g is None and orig is not None and con.execute("SELECT 1 FROM geo911 WHERE sip_user=?", (orig["sip_user"],)).fetchone():
                con.commit()
                for _ in range(6):
                    time.sleep(0.25); g = geo_fresh(con, orig["sip_user"], 20)
                    if g: break
            if g:
                a.set("__GS_LAT", f"{g['lat']:.6f}"); a.set("__GS_LON", f"{g['lon']:.6f}")
            event(con, orig["sip_user"] if orig is not None else args[1], "e933_test" if test else "e911_call",
                  ("routed" if ok else "no 911 address") + (" · " + geo_text(g) if g else ""))
            if not test and orig is not None:            # Kari's Law: tell the company (and us) at once — never delays the call
                addr = {}
                try: addr = json.loads((cust["e911_json"] if cust else None) or "{}")
                except Exception: pass
                info = {"sip_user": orig["sip_user"], "email": orig["email"], "ext": orig["ext"] or "", "name": orig["display_name"] or "",
                        "did": (cust["did"] if cust else "") or "", "routed": ok, "at": dt.datetime.now().isoformat(timespec="seconds"),
                        "address": ", ".join(x for x in (addr.get("street"), addr.get("unit"), addr.get("city"), addr.get("state"), addr.get("zip")) if x),
                        "company": co["name"] if co else "", "owner_email": co["owner_email"] if co else "", "gps": geo_text(g)}
                notify_detached("e911_call", info)
        elif mode == "in":                # in <exten> <to-header> <caller>
            # "_." in the dial plan also matches the hangup extension "h": when the caller hangs up while it rings,
            # Asterisk runs it again — that is not a second call (it showed twice in the app's recent calls)
            if len(args) > 1 and args[1] in ("h", "i", "t"): a.set("GS_PROBE", "1"); return
            # the dialed number = user part of the To URI (never the host/port digits), else the extension
            def num(x):
                m = re.search(r"sip:\+?(\d{7,15})@", x or ""); d = m.group(1) if m else (digits(x) if len(digits(x or "")) <= 15 else "")
                return ("1" + d) if len(d) == 10 else d
            to_raw = args[2] if len(args) > 2 else ""; caller = digits(args[3]) if len(args) > 3 else ""
            did = num(to_raw) or num(args[1]) or num("sip:" + args[1] + "@")
            for pn in ("telnyx", "sinch", "voipms"):        # our own carrier test call: note it arrived and reject it unanswered (free)
                # Matched by the number dialed + the moment it was sent (one test call each round). Not by caller ID:
                # carriers may replace it with the account's default number, and then the test rang a real line.
                pr = json.loads(setting(con, "watch_probe_" + pn) or "{}")
                sent = float(pr.get("at", 0)) if pr else 0
                # A repeat attempt of the same test call (the carrier retries after our "busy") must not ring the line either:
                # within the window, the first arrival counts, and any later one from the test's own caller ID too.
                if pr and pr.get("to") in (did, num(to_raw)) and time.time() - sent < 45 and \
                        (float(setting(con, "watch_hit_" + pn) or 0) < sent or (caller and caller[-10:] == digits(pr.get("from", ""))[-10:])):
                    set_setting(con, "watch_hit_" + pn, str(time.time())); con.commit(); a.set("GS_PROBE", "1"); return
            did = (C.get("did_alias") or {}).get(did, did)   # a backup-carrier (Sinch) number that rings like one of our numbers
            cust = con.execute("SELECT * FROM customers WHERE did=? AND status='active'", (did,)).fetchone()
            via2 = False
            if not cust and did:
                cust = con.execute("SELECT * FROM customers WHERE did2=? AND status='active'", (did,)).fetchone()   # second (Mexican…) number
                via2 = bool(cust)      # the owner's own second number rings them directly, not the company menu
            dnum = None
            if not cust and did:                  # a department's own direct number: billed to the company's main line
                dnum = con.execute("SELECT * FROM departments WHERE did=?", (did,)).fetchone()
                dco = company(con, dnum["company_id"]) if dnum else None
                if dco and dco["status"] == "active":
                    cust = con.execute("SELECT * FROM customers WHERE sip_user=? AND status='active'", (dco["main_user"],)).fetchone()
                if not cust: dnum = None
            if not cust and did:
                other = con.execute("SELECT * FROM customers WHERE did=?", (did,)).fetchone()
                if other: event(con, other["sip_user"], "blocked_in", f"line {other['status']} " + caller)
            if cust:
                u = usage(con, cust)
                if u["remaining"] <= 0:
                    a.set("GS_OK", "0"); a.set("GS_REASON", "no_minutes"); event(con, cust["sip_user"], "blocked_in", "no_minutes " + caller)
                else:
                    cur = con.execute("INSERT INTO calls (sip_user, direction, peer, started_at, billsec, result) VALUES (?,?,?,?,0,'ringing')", (cust["sip_user"], "in", caller, iso(now())))
                    a.set("GS_OK", "1"); a.set("GS_USER", cust["sip_user"]); a.set("GS_CALLID", str(cur.lastrowid)); a.set("GS_MAXMS", str(u["remaining"] * 60000))
                    a.set("GS_DIALS", dials(con, [cust["sip_user"]])); a.set("GS_START", str(int(time.time())))
                    set_forward_vars(a, cust)
                    a.set("GS_VMUSER", cust["sip_user"] if (cust["vm_on"] if "vm_on" in cust.keys() else 1) else "")
                    co = co_of(con, cust); mode = ""
                    a.set("GS_DEPT", ""); a.set("GS_DEPTNAME", "")
                    if dnum and co:
                        a.set("GS_CO", str(co["id"]))
                        if biz_closed(co):
                            mode = "closed"
                            g = greet_file(co["id"], "closed"); a.set("GS_GREET", g if os.path.exists(g + ".wav") else "")
                        else:
                            mode = "dept"
                            d, ms = dept_members(con, co, dnum["id"])
                            if d and ms:
                                a.set("GS_DEPT", str(d["id"])); a.set("GS_DEPTNAME", dept_tag(d["name"])); a.set("GS_DIAL", dials(con, [m["sip_user"] for m in ms]))
                                try: dept_ord_vars(a, co, d, con)
                                except Exception as e_: sys.stderr.write("dept_ord_vars %r\n" % e_)
                            else: a.set("GS_DIAL", dials(con, [cust["sip_user"]]))   # nobody in the department: the main line
                            con.execute("UPDATE calls SET dept=? WHERE id=?", (dept_tag(dnum["name"]), cur.lastrowid))
                    elif co and co["main_user"] == cust["sip_user"] and co["status"] == "active" and not via2:
                        if biz_closed(co):
                            mode = "closed"
                            g = greet_file(co["id"], "closed"); a.set("GS_GREET", g if os.path.exists(g + ".wav") else "")
                        elif (ivj_ := json.loads(co["ivr_json"] or "{}")).get("enabled"):
                            mode = "ivr"
                            g = greet_file(co["id"], "main"); a.set("GS_GREET", g if os.path.exists(g + ".wav") else "beep")
                            a.set("GS_IVRNOW", "" if ivj_.get("options") else "1")      # greeting only (Business Number): no waiting for a key, go straight on
                            hq_ = holdq_cfg(co)
                            if hq_.get("ord") and ivj_.get("options"):                  # a caller we know: greeted by name (unknown callers: the regular menu)
                                try: menu_hello(a, con, co, ivj_, hq_, caller)
                                except Exception as e_: sys.stderr.write("menu_hello %r\n" % e_)
                            if False:
                                try:
                                    f1_, f2_ = ivr_ord_greeting(co, ivj_, hq_)
                                    if f1_:
                                        a.set("GS_GREET", f1_); a.set("GS_IVRORD", f2_ or ""); a.set("GS_IVRORDW", greet_file(co["id"], "hq-ordw"))
                                        if not os.path.exists(greet_file(co["id"], "hq-ordw") + ".wav"): holdq_audio(co, hq_)
                                except Exception as e_: sys.stderr.write("ivr_ord_greeting %r\n" % e_)
                        a.set("GS_CO", str(co["id"]))
                    elif co and co["status"] == "active" and ext_closed(co):      # someone's direct number after hours: straight to their voicemail
                        mode = "closed"
                        g = greet_file(co["id"], "extclosed")
                        if not os.path.exists(g + ".wav"):
                            try: tts(EXT_CLOSED_TEXT, g, "en", co["voice"] if "voice" in co.keys() else "")
                            except Exception as e_: sys.stderr.write("ext closed greeting %r\n" % e_)
                        a.set("GS_GREET", g if os.path.exists(g + ".wav") else "vm-nobodyavail")
                        a.set("GS_VMUSER", cust["sip_user"]); a.set("GS_CO", str(co["id"]))
                        event(con, cust["sip_user"], "after_hours", caller)
                    if C.get("direct_extras") and mode == "" and co and co["status"] == "active" and (co["main_user"] != cust["sip_user"] or via2):   # someone's direct number (off: Dec 16)
                        try: person_ord_vars(a, con, co, cust)
                        except Exception as e_: sys.stderr.write("person_ord_vars %r\n" % e_)
                        try: roll_vars(a, con, co, cust)                 # no answer → Dispatch → then their voicemail
                        except Exception as e_: sys.stderr.write("roll_vars %r\n" % e_)
                    a.set("GS_MODE", mode)
                    if co and mode != "closed" and holdq_cfg(co).get("rec"):      # AI call insights: tell the caller, record once answered
                        try:
                            a.set("__GS_REC", "1")
                            said = mode == "ivr" and re.search(r"record|grabad|gravad", (co["greeting"] or ""), re.I)   # the menu greeting already says it
                            rm = "" if said else rec_notice(co)
                            if rm: a.set("GS_RECMSG", rm)
                        except Exception as e_: sys.stderr.write("rec %r\n" % e_)
            elif C["test_user"] and (not C["company_did"] or did == digits(C["company_did"]) or not did):
                a.set("GS_OK", "1"); a.set("GS_USER", C["test_user"]); a.set("GS_DIALS", f"PJSIP/{C['test_user']}"); a.set("GS_CALLID", "0"); a.set("GS_MAXMS", str(4 * 3600 * 1000))
            else:
                a.set("GS_OK", "0"); a.set("GS_REASON", "unknown_number")
                # numbers resting in our pool (incl. the carrier-test number) get calls meant for their old owner: refuse quietly
                if not con.execute("SELECT 1 FROM customers WHERE did=? UNION SELECT 1 FROM stock WHERE number=?", (did, did)).fetchone():
                    event(con, "", "unknown_in", f"to={to_raw[:120]} exten={args[1]} caller={caller}")
        elif mode == "ext" and len(args) > 2 and re.fullmatch(r"D\d+", args[2] or ""):   # ext <endpoint> D<id> — call a department
            me = con.execute("SELECT * FROM customers WHERE sip_user=?", (base_user(args[1]),)).fetchone()
            co = co_of(con, me); d, ms = dept_members(con, co, args[2][1:]) if co else (None, [])
            ms = [m for m in ms if m["sip_user"] != (me["sip_user"] if me else "")]
            ok = bool(me and me["status"] == "active" and ms)
            a.set("GS_OK", "1" if ok else "0"); a.set("GS_DND", ""); a.set("GS_FWD", "")
            if ok:
                a.set("GS_USER", ms[0]["sip_user"]); a.set("GS_DIALS", dials(con, [m["sip_user"] for m in ms])); a.set("GS_VMUSER", "")
                a.set("GS_CNAME", ((me["display_name"] or f"Ext {me['ext']}") + " (" + d["name"] + ")").replace('"', "")); a.set("GS_CNUM", me["ext"] or "")
        elif mode == "ext":               # ext <endpoint> <3-digit extension> — free calls inside a company
            me = con.execute("SELECT * FROM customers WHERE sip_user=?", (base_user(args[1]),)).fetchone()
            co = co_of(con, me)
            tgt = con.execute("SELECT * FROM customers WHERE company_id=? AND ext=? AND status='active'", (co["id"], args[2])).fetchone() if co else None
            ok = bool(tgt and me["status"] == "active" and tgt["sip_user"] != me["sip_user"])
            a.set("GS_OK", "1" if ok else "0")
            if ok:
                a.set("GS_USER", tgt["sip_user"]); a.set("GS_DIALS", dials(con, [tgt["sip_user"]])); a.set("GS_VMUSER", tgt["sip_user"] if tgt["vm_on"] else "")
                set_forward_vars(a, tgt)
                a.set("GS_CNAME", (me["display_name"] or f"Ext {me['ext']}").replace('"', "")); a.set("GS_CNUM", me["ext"] or "")
        elif mode == "ivr":               # ivr <company id> <digit | 3-digit ext | t>
            co = company(con, int(args[1] or 0)); key = args[2] if len(args) > 2 else ""
            ivr = json.loads(co["ivr_json"] or "{}") if co else {}
            a.set("GS_DEPT", ""); a.set("GS_DEPTNAME", "")
            def resolve(opt):
                typ = (opt or {}).get("type"); tg = (opt or {}).get("target")
                if typ == "number":                       # "press 2 for brokerage" → another phone number (ours or outside)
                    num = parse_nanp(digits(str(tg[0] if isinstance(tg, list) else tg or "")))
                    if not num: return "invalid", "", ""
                    try: dd = con.execute("SELECT id FROM departments WHERE company_id=? AND did=?", (co["id"], num)).fetchone()
                    except sqlite3.Error: dd = None
                    if dd: return resolve({"type": "dept", "target": dd["id"]})            # one of our department numbers: ring it here
                    own = con.execute("SELECT * FROM customers WHERE did=? AND status='active'", (num,)).fetchone()
                    if own: return "dial", dials(con, [own["sip_user"]]), own["sip_user"]   # one of our lines: ring it directly
                    main = con.execute("SELECT * FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone()
                    ok, reason, maxsec = check_outbound(con, main, num) if main else (False, "no main line", 0)
                    if not ok:
                        if main: event(con, main["sip_user"], "blocked_out", f"menu {num} {reason}")
                        return "invalid", "", ""
                    cur = con.execute("INSERT INTO calls (sip_user, direction, peer, started_at, billsec, result) VALUES (?,?,?,?,0,?)", (main["sip_user"], "out", num, iso(now()), "menu"))
                    a.set("GS_NUM", num); a.set("GS_XCALL", str(cur.lastrowid)); a.set("GS_XMAX", str(max(60, int(maxsec))))
                    a.set("GS_CID", "+" + (co_main_did(con, co) or main["did"] or ""))     # the carrier only accepts our own numbers as caller ID
                    return "out", "", main["sip_user"]
                if typ == "dept":                         # a department: everyone free in it rings at once
                    d, ms = dept_members(con, co, tg or 0)
                    if d and ms:
                        a.set("GS_DEPT", str(d["id"])); a.set("GS_DEPTNAME", dept_tag(d["name"]))
                        try: dept_ord_vars(a, co, d, con)             # Dispatch: "if you know the order number…" first
                        except Exception as e_: sys.stderr.write("dept_ord_vars %r\n" % e_)
                        return "dial", dials(con, [m["sip_user"] for m in ms]), ms[0]["sip_user"]
                    typ, tg = "ext", None                 # empty department: the main line
                exts = tg if isinstance(tg, list) else ([tg] if tg else [])
                ms = [con.execute("SELECT * FROM customers WHERE company_id=? AND ext=? AND status='active'", (co["id"], str(e))).fetchone() for e in exts]
                if C.get("direct_extras") and len(exts) == 1 and ms and ms[0] and ms[0]["sip_user"] != co["main_user"]:   # (off: Dec 16) no answer → Dispatch
                    try: roll_vars(a, con, co, ms[0])
                    except Exception as e_: sys.stderr.write("roll_vars %r\n" % e_)
                ms = [m for m in ms if m]
                if typ == "repeat": return "repeat", "", ""
                if not ms:
                    main = con.execute("SELECT * FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone()
                    ms = [main] if main else []
                if not ms: return "invalid", "", ""
                if typ == "vm": return "vm", "", ms[0]["sip_user"]
                return "dial", dials(con, [m["sip_user"] for m in ms]), ms[0]["sip_user"]
            a.set("GS_ORDOK", "0"); a.set("GS_ORDSAY", ""); a.set("GS_DEPTORD", ""); a.set("GS_ROLL", "")
            okey = digits(key)
            mkey_ = a.cmd("GET VARIABLE GS_MINEKEY").partition("(")[2].rstrip(")")
            callid_ = a.cmd("GET VARIABLE GS_CALLID").partition("(")[2].rstrip(")") or "0"
            mine_ = os.path.join(C["data_dir"], "hqord", f"c{callid_}-mine.txt")
            own_ = bool(co) and mkey_ != "" and key == mkey_ and os.path.exists(mine_)
            if own_: okey = open(mine_).read().strip()
            if not co: act = ("invalid", "", "")
            elif (len(okey) >= 6 or own_) and holdq_cfg(co).get("ord"):   # an order # typed at the menu (Ace Doran) or "press 9 for your order": read it, ring Dispatch
                h = holdq_cfg(co); lang = h.get("lang") if h.get("lang") in HQ_TXT else "en"
                r = order_lookup(con, co, okey[:12]); card = r.get("order") if r.get("found") else None
                if not card:
                    event(con, co["main_user"] or "", "menu_order", f"{okey} not found {r.get('error', '')}"[:200])
                    a.set("GS_ORDSAY", greet_file(co["id"], "hq-ordnf")); act = ("repeat", "", "")
                else:
                    dl = [d for d in dept_list(con, co["id"]) if "dispatch" in (d.get("name") or "").lower()]
                    act = resolve({"type": "dept", "target": dl[0]["id"]}) if dl else resolve(ivr.get("timeout") or {"type": "ext", "target": None})
                    who = dl[0]["name"] if dl else ""; a.set("GS_DEPTORD", "")   # already gave the order: don't ask again
                    os.makedirs(os.path.join(C["data_dir"], "hqord"), exist_ok=True)
                    callid = a.cmd("GET VARIABLE GS_CALLID").partition("(")[2].rstrip(")") or "0"
                    if callid.isdigit() and callid != "0":                 # if Dispatch is busy, the hold line already knows the order
                        with open(os.path.join(C["data_dir"], "hqord", f"c{callid}.json"), "w") as f_: json.dump(card, f_)
                    f = hq_ord_file("m" + secrets.token_hex(4), "say")
                    if is_winchester(card):                          # Winchester loads: nothing read out, just connected
                        a.set("GS_ORDOK", "1"); a.set("GS_ORDSAY", "silence/1"); a.set("GS_ORDNUM", card.get("order") or okey)
                    elif tts(order_speech(card, who, lang, connect=True, own=own_), f, lang, co["voice"]):
                        a.set("GS_ORDOK", "1"); a.set("GS_ORDSAY", f); a.set("GS_ORDNUM", card.get("order") or okey)
                    event(con, co["main_user"] or "", "menu_order", f"{okey} read to caller, to {who or 'menu default'}")
            elif key == "t": act = resolve(ivr.get("timeout") or {"type": "ext", "target": None})
            elif len(key) == 3 and key.isdigit():
                act = resolve({"type": "ext", "target": key}) if con.execute("SELECT 1 FROM customers WHERE company_id=? AND ext=? AND status='active'", (co["id"], key)).fetchone() else ("invalid", "", "")
            elif key in (ivr.get("options") or {}): act = resolve(ivr["options"][key])
            else: act = ("invalid", "", "")
            a.set("GS_ACT", act[0]); a.set("GS_DIAL", act[1]); a.set("GS_VMUSER", act[2])
        elif mode in ("fwd", "xfer"):
            # fwd <line being forwarded> <caller>  — call forwarding (always / busy / no answer)
            # xfer <BLINDTRANSFER channel> <target>  — "transfer now" from the app / computer / desk phone
            a.set("GS_OK", "0"); a.set("GS_XEXT", ""); a.set("GS_FWDEXT", "")
            if mode == "fwd":
                cust = con.execute("SELECT * FROM customers WHERE sip_user=?", (args[1],)).fetchone(); target = cust["fwd_to"] if cust else ""
            else:
                m = re.match(r"^PJSIP/(.+)-[0-9a-f]{8}$", args[1] or "")
                cust = con.execute("SELECT * FROM customers WHERE sip_user=?", (base_user(m.group(1)),)).fetchone() if m else None
                target = args[2] if len(args) > 2 else ""
            co = co_of(con, cust) if cust else None
            t = digits(target)
            if cust and co and re.fullmatch(r"D\d+", target or ""):              # to a department: everyone free rings
                d, ms = dept_members(con, co, target[1:])
                if ms:
                    a.set("GS_OK", "1"); a.set("GS_DIALS", dials(con, [m["sip_user"] for m in ms])); a.set("GS_VMUSER", ms[0]["sip_user"] if ms[0]["vm_on"] else "")
                    a.set("GS_XEXT" if mode == "xfer" else "GS_FWDEXT", "1"); a.set("GS_DEPT", str(d["id"])); a.set("GS_DEPTNAME", dept_tag(d["name"]))
            elif cust and co and re.fullmatch(r"[1-8]\d\d", t):          # to an extension of the same company: free
                tgt = con.execute("SELECT * FROM customers WHERE company_id=? AND ext=? AND status='active'", (co["id"], t)).fetchone()
                if tgt:
                    a.set("GS_OK", "1"); a.set("GS_DIALS", dials(con, [tgt["sip_user"]])); a.set("GS_VMUSER", tgt["sip_user"] if tgt["vm_on"] else "")
                    a.set("GS_XEXT" if mode == "xfer" else "GS_FWDEXT", "1")
            elif cust and parse_nanp(t) and con.execute("SELECT 1 FROM customers WHERE did=?", (parse_nanp(t),)).fetchone() and mode == "fwd":
                event(con, cust["sip_user"], "blocked_out", f"fwd loop to own number {t}")   # never loop through our own numbers
            elif cust and parse_nanp(t):                                   # to an outside number: same checks + billing as any call
                num = parse_nanp(t)
                ok, reason, maxsec = check_outbound(con, cust, num)
                if ok:
                    cur = con.execute("INSERT INTO calls (sip_user, direction, peer, started_at, billsec, result) VALUES (?,?,?,?,0,?)", (cust["sip_user"], "out", num, iso(now()), mode))
                    a.set("GS_OK", "1"); a.set("GS_NUM", num); a.set("GS_XCALL", str(cur.lastrowid)); a.set("GS_XMAX", str(max(60, int(maxsec))))
                    if co and holdq_cfg(co).get("rec") and (mode == "fwd" or not all_party_area(num)):
                        a.set("__GS_RECOUT", "1")         # insights: a forwarded / transferred call keeps being recorded on the outside leg
                    # the carrier only accepts our own numbers as caller ID (the original caller's number is refused)
                    a.set("GS_CID", "+" + ((co_main_did(con, co) if co else "") or cust["did"] or ""))
                else:
                    event(con, cust["sip_user"], "blocked_out", f"{mode} {num} {reason}")
            if cust: event(con, cust["sip_user"], mode, f"to {t or '?'}")
        elif mode == "park":              # park <BLINDTRANSFER channel> — the caller was transferred to *8: pick a free slot in the company's lot
            ch = re.sub(r"^PJSIP/", "", (args[1] if len(args) > 1 else "") or "")
            who = base_user(ch.rsplit("-", 1)[0]) if "-" in ch else ""
            cust = con.execute("SELECT * FROM customers WHERE sip_user=? AND status='active'", (who,)).fetchone() if who else None
            co = co_of(con, cust) if cust else None
            if co:
                busy = {int(p["slot"]) for p in parked_calls(con, co["id"]) if str(p["slot"]).isdigit()}
                free = [n for n in PARK_SLOTS if n not in busy]
                if free:
                    slot = random.choice(free)
                    a.set("GS_OK", "1"); a.set("GS_LOT", f"co{co['id']}"); a.set("GS_SLOT", str(slot))
                    event(con, cust["sip_user"], "park", f"slot {slot}")
                    if ch.rsplit("-", 1)[0].endswith("-desk"): a.set("GS_DESKEP", ch.rsplit("-", 1)[0])   # desk phone: text it the slot
        elif mode == "unpark":            # unpark <endpoint> <slot> — *8xx from a phone of the same company
            cust = con.execute("SELECT * FROM customers WHERE sip_user=? AND status='active'", (base_user(args[1]),)).fetchone() if len(args) > 1 else None
            co = co_of(con, cust) if cust else None
            slot = args[2] if len(args) > 2 else ""
            if co and slot in ("", "0"):        # *80 (desk phone Retrieve key): the only parked call, else ask for the slot
                p = [x for x in parked_calls(con, co["id"]) if str(x["slot"]).isdigit()]
                if len(p) == 1: slot = str(p[0]["slot"]); a.set("GS_SLOT", slot)
                a.set("GS_COUNT", str(len(p)))
            if co and slot.isdigit() and int(slot) in PARK_SLOTS:
                a.set("GS_SLOT", slot)
                a.set("GS_OK", "1"); a.set("GS_LOT", f"co{co['id']}")
                event(con, cust["sip_user"], "unpark", f"slot {slot}")
        elif mode == "hq":                # hold line — hq start <dept id|""> <dial string> <callid> <caller> | hq poll <id> | hq callback <id> | hq gone <id>
            sub_ = args[1] if len(args) > 1 else ""
            a.set("GS_HQ", "0"); a.set("GS_HQGO", ""); a.set("GS_HQANN", ""); a.set("GS_HQOFFERNOW", ""); a.set("GS_HQVM", "")
            con.execute("DELETE FROM hold_wait WHERE since < ?", (time.time() - 7200,))
            for f_ in glob.glob(os.path.join(C["data_dir"], "hqord", "*")):        # order read-outs / menu orders from calls that are over
                try:
                    if os.path.getmtime(f_) < time.time() - 7200: os.remove(f_)
                except OSError: pass
            if sub_ == "start":
                dept, dstr = (args[2] if len(args) > 2 else "").lstrip("x"), (args[3] if len(args) > 3 else "")   # dept is passed as "x<id>" (never an empty argument)
                callid = int(args[4]) if len(args) > 4 and (args[4] or "").isdigit() else 0
                users = sorted({base_user(x.split("/", 1)[1]) for x in dstr.split("&") if x.startswith("PJSIP/") and "@" not in x and x != "PJSIP/gs-nobody"}
                               | {m.group(1) for m in re.finditer(r"Local/([A-Za-z0-9_]+)@gs-appdelay", dstr)})   # the app's delayed leg counts too
                if not users: return
                first = con.execute("SELECT * FROM customers WHERE sip_user=?", (users[0],)).fetchone()
                co = co_of(con, first) if first else None
                if not co: return
                h = holdq_cfg(co)
                if not h["on"]: return
                tgt = f"d:{int(dept)}" if (dept or "").isdigit() else "u:" + ",".join(users)
                people = hq_users(con, co, tgt) or users
                if tgt.startswith("u:") and len(people) == 1:                 # forwarding on busy is set → that wins
                    pm = con.execute("SELECT fwd_mode FROM customers WHERE sip_user=?", (people[0],)).fetchone()
                    if pm and (pm["fwd_mode"] or "") in ("busy", "busy_noanswer", "always"): return
                busy = presence(fresh=True)["busy"]
                waiting = con.execute("SELECT COUNT(*) FROM hold_wait WHERE co=? AND tgt=? AND state='wait'", (co["id"], tgt)).fetchone()[0]
                if not (all(u in busy for u in people) or waiting): return       # someone is free and nobody is queued: ring as usual
                cur_ = con.execute("INSERT INTO hold_wait (co, tgt, users, caller, callid, since, ann_at) VALUES (?,?,?,?,?,?,?)",
                                   (co["id"], tgt, ",".join(people), digits(args[5]) if len(args) > 5 else "", callid, time.time(), time.time()))
                mf_ = os.path.join(C["data_dir"], "hqord", f"c{callid}.json")
                if callid and os.path.exists(mf_):                        # the caller already entered an order # at the menu
                    try: con.execute("UPDATE hold_wait SET ord_card=?, ord_ok=1 WHERE id=?", (open(mf_).read(), cur_.lastrowid))
                    except OSError: pass
                holdq_audio(co, h)
                intro = greet_file(co["id"], "hq-intro")
                a.set("GS_HQ", "1"); a.set("GS_HQID", str(cur_.lastrowid)); a.set("GS_HQMSG", intro if os.path.exists(intro + ".wav") else "beep")
                a.set("GS_MOH", f"co{co['id']}" if moh_files(co["id"]) else "default"); a.set("GS_HQMV", str(int(h.get("mvol", -2))))
                a.set("GS_HQOFFERF", greet_file(co["id"], "hq-offer")); a.set("GS_HQCBF", greet_file(co["id"], "hq-cb"))
                dq_ = con.execute("SELECT name FROM departments WHERE id=?", (int(tgt[2:]),)).fetchone() if tgt.startswith("d:") else None
                asked_ = a.cmd("GET VARIABLE GS_ORDASKED").partition("(")[2].rstrip(")") == "1"
                if (h.get("ord") and dq_ and dept_is_dispatch(dq_["name"]) and not asked_ and os.path.exists(greet_file(co["id"], "hq-ord") + ".wav")
                        and not (callid and os.path.exists(mf_))):   # Dispatch only, and never asked twice: "if you know the order number…"
                    a.set("GS_HQORD", "1"); a.set("GS_HQORDF", greet_file(co["id"], "hq-ord"))
                    a.set("GS_HQORDNF", greet_file(co["id"], "hq-ordnf")); a.set("GS_HQORDW", greet_file(co["id"], "hq-ordw"))
                event(con, co["main_user"] or "", "hold", f"{tgt} waiting")
            elif sub_ == "dorder":                   # hq dorder <dept id> <order #> → read the load (Dispatch line), then it rings Dispatch
                a.set("GS_ORDOK", "0"); a.set("GS_ORDSAY", "")
                dep = con.execute("SELECT * FROM departments WHERE id=?", (int(args[2]) if len(args) > 2 and (args[2] or "").isdigit() else 0,)).fetchone()
                oco_ = a.cmd("GET VARIABLE GS_ORDCO").partition("(")[2].rstrip(")")
                owho_ = a.cmd("GET VARIABLE GS_ORDWHO").partition("(")[2].rstrip(")")
                co = company(con, dep["company_id"]) if dep else (company(con, int(oco_)) if oco_.isdigit() else None)
                if not co: return
                h = holdq_cfg(co); lang = h.get("lang") if h.get("lang") in HQ_TXT else "en"
                num = digits(args[3] if len(args) > 3 else "")[:12]
                callid = a.cmd("GET VARIABLE GS_CALLID").partition("(")[2].rstrip(")") or "0"
                mine_ = os.path.join(C["data_dir"], "hqord", f"c{callid}-mine.txt")
                own_ = num == "1" and os.path.exists(mine_)
                if own_: num = open(mine_).read().strip()      # "press 1 to hear your order"
                r = order_lookup(con, co, num) if num else {}; card = r.get("order") if r.get("found") else None
                a.set("GS_ORDSAY", greet_file(co["id"], "hq-ordnf"))
                if not card: event(con, co["main_user"] or "", "dispatch_order", f"{num} not found {r.get('error', '')}"[:200]); return
                os.makedirs(os.path.join(C["data_dir"], "hqord"), exist_ok=True)
                if callid.isdigit() and callid != "0":             # if Dispatch is busy, the hold line already knows the order
                    with open(os.path.join(C["data_dir"], "hqord", f"c{callid}.json"), "w") as f_: json.dump(card, f_)
                f = hq_ord_file("d" + secrets.token_hex(4), "say")
                if is_winchester(card):                             # Winchester loads: nothing read out, just connected
                    a.set("GS_ORDOK", "1"); a.set("GS_ORDSAY", "silence/1"); a.set("GS_ORDNUM", card.get("order") or num)
                elif tts(order_speech(card, owho_ or (dep["name"] if dep else ""), lang, connect=True, own=own_), f, lang, co["voice"]):
                    a.set("GS_ORDOK", "1"); a.set("GS_ORDSAY", f); a.set("GS_ORDNUM", card.get("order") or num)
                event(con, co["main_user"] or "", "dispatch_order", f"{num} read to caller")
            elif sub_ in ("order", "orderok"):     # hq order <id> <order #> → read it out | hq orderok <id> → the caller pressed 1: tag the call
                hid = int(args[2]) if len(args) > 2 and (args[2] or "").isdigit() else 0
                a.set("GS_ORDOK", "0"); a.set("GS_ORDSAY", ""); a.set("GS_ORDTHX", "")
                w = con.execute("SELECT * FROM hold_wait WHERE id=?", (hid,)).fetchone()
                co = company(con, w["co"]) if w else None
                if not co: return
                h = holdq_cfg(co); lang = h.get("lang") if h.get("lang") in HQ_TXT else "en"; who = hq_for_name(con, w)
                if sub_ == "order":
                    num = digits(args[3] if len(args) > 3 else "")[:12]
                    r = order_lookup(con, co, num) if num else {}
                    card = r.get("order") if r.get("found") else None
                    a.set("GS_ORDSAY", greet_file(co["id"], "hq-ordnf"))
                    if not card: event(con, co["main_user"] or "", "hold_order", f"{num} not found {r.get('error', '')}"[:200]); return
                    con.execute("UPDATE hold_wait SET ord_card=?, ord_ok=0 WHERE id=?", (json.dumps(card), hid)); con.commit()
                    f = hq_ord_file(hid, "say" + secrets.token_hex(3))
                    if is_winchester(card):                          # Winchester: nothing read out — tag it for the person answering, back to the music
                        con.execute("UPDATE hold_wait SET ord_ok=1 WHERE id=?", (hid,)); con.commit()
                        if tts(order_thanks(who, lang), f, lang, co["voice"]): a.set("GS_ORDOK", "1"); a.set("GS_ORDSAY", f); a.set("GS_ORDNUM", card.get("order") or num)
                    elif tts(order_speech(card, who, lang), f, lang, co["voice"]):
                        a.set("GS_ORDOK", "1"); a.set("GS_ORDSAY", f); a.set("GS_ORDNUM", card.get("order") or num)
                    event(con, co["main_user"] or "", "hold_order", f"{num} read to {w['caller'] or ''}")
                else:
                    if not w["ord_card"]: return
                    con.execute("UPDATE hold_wait SET ord_ok=1 WHERE id=?", (hid,)); con.commit()
                    f = hq_ord_file(hid, "thx")
                    if tts(order_thanks(who, lang), f, lang, co["voice"]): a.set("GS_ORDTHX", f)
                    a.set("GS_ORDOK", "1")
            elif sub_ in ("poll", "callback", "gone"):
                hid = int(args[2]) if len(args) > 2 and (args[2] or "").isdigit() else 0
                w = con.execute("SELECT * FROM hold_wait WHERE id=?", (hid,)).fetchone()
                if sub_ == "gone": hq_ord_clean(hid)
                if not w: return
                co = company(con, w["co"]); h = holdq_cfg(co) if co else HQ_DEFAULT
                if sub_ == "gone":
                    con.execute("DELETE FROM hold_wait WHERE id=?", (hid,)); return
                if sub_ == "callback":
                    con.execute("UPDATE hold_wait SET state='callback' WHERE id=?", (hid,))
                    if w["callid"]: con.execute("UPDATE calls SET result='callback' WHERE id=?", (w["callid"],))
                    con.commit()
                    caller = w["caller"]; people = [u for u in (w["users"] or "").split(",") if u]
                    card = site_json("caller_card", {"company_id": co["id"], "phone": caller}) if caller else {}
                    who = (card.get("name") or "").strip() or fmt_us_(caller) or "A caller"
                    extra = " · ".join(x for x in [("Truck " + card["truck"]) if card.get("truck") else "", card.get("carrier") or ""] if x)
                    if w["tgt"].startswith("d:"):
                        d_ = con.execute("SELECT name FROM departments WHERE id=?", (int(w["tgt"][2:]),)).fetchone(); for_ = (d_["name"] if d_ else "the department")
                    else:
                        m_ = con.execute("SELECT display_name, ext FROM customers WHERE sip_user=?", (people[0],)).fetchone() if people else None
                        for_ = (m_["display_name"] or ("Ext " + (m_["ext"] or ""))) if m_ else "you"
                    try:
                        from zoneinfo import ZoneInfo
                        when = now().astimezone(ZoneInfo((json.loads(co["hours_json"] or "{}").get("tz")) or "America/Chicago")).strftime("%-I:%M %p")
                    except Exception: when = ""
                    msg = f"Callback request for {for_}: {who}{(' (' + extra + ')') if extra else ''} called {(fmt_us_(caller) + ' ') if caller and who != fmt_us_(caller) else ''}at {when}, waited on hold and asked for a call back."
                    for u in people:
                        m_ = con.execute("SELECT cell FROM customers WHERE sip_user=?", (u,)).fetchone()
                        if m_ and m_["cell"]: sys_text(con, co, m_["cell"], msg)
                    if caller: sys_text(con, co, caller, f"{co['name']}: we got your callback request. We'll call you back as soon as possible.")
                    emails = [r_["email"] for r_ in (con.execute("SELECT email FROM customers WHERE sip_user=?", (u,)).fetchone() for u in people) if r_ and r_["email"]]
                    notify_site("callback", {"company_id": co["id"], "company": co["name"], "for": for_, "caller": caller, "who": who, "extra": extra, "emails": emails, "text": msg})
                    event(con, co["main_user"] or "", "callback", f"{w['tgt']} {caller}")
                    return
                # poll
                el = time.time() - (w["since"] or time.time())
                if el >= h["max"]:                                            # waited too long: voicemail
                    con.execute("DELETE FROM hold_wait WHERE id=?", (hid,)); a.set("GS_HQVM", "1"); return
                people = hq_users(con, co, w["tgt"]) or [u for u in (w["users"] or "").split(",") if u]
                pr = presence(fresh=True)
                free = [u for u in people if u not in pr["busy"]]
                if w["tgt"].startswith("d:"):                                  # a department: only the people who are signed in and not on DND
                    free = [u for u in free if u in pr["on"] and not (con.execute("SELECT dnd FROM customers WHERE sip_user=?", (u,)).fetchone() or {"dnd": 0})["dnd"]] or ([] if any(u in pr["on"] for u in people) else free)
                first_ = con.execute("SELECT id FROM hold_wait WHERE co=? AND tgt=? AND state='wait' ORDER BY id LIMIT 1", (w["co"], w["tgt"])).fetchone()
                if free and first_ and first_["id"] == hid:
                    con.execute("DELETE FROM hold_wait WHERE id=?", (hid,)); hq_ord_clean(hid)
                    ds = dials(con, free); a.set("GS_DIAL", ds); a.set("GS_DIALS", ds); a.set("GS_HQGO", "1"); return
                t = time.time()
                if el >= h["offer"] and t - (w["offer_at"] or 0) >= h["offer"] and os.path.exists(greet_file(co["id"], "hq-offer") + ".wav"):
                    con.execute("UPDATE hold_wait SET offer_at=?, ann_at=? WHERE id=?", (t, t, hid)); a.set("GS_HQOFFERNOW", "1"); return
                anns = [greet_file(co["id"], f"hq-ann{i}") for i in range(5) if os.path.exists(greet_file(co["id"], f"hq-ann{i}") + ".wav")]
                if anns and t - (w["ann_at"] or 0) >= h["every"]:
                    a.set("GS_HQANN", anns[(w["ann_i"] or 0) % len(anns)])
                    con.execute("UPDATE hold_wait SET ann_at=?, ann_i=? WHERE id=?", (t, (w["ann_i"] or 0) + 1, hid))
        elif mode == "free":              # free <endpoint> <gsid> — app-to-app call by GlobaleSIM ID (77 + ID), no carrier, no minutes
            me = con.execute("SELECT * FROM customers WHERE sip_user=? AND status='active'", (base_user(args[1]),)).fetchone() if len(args) > 1 else None
            other = free_who(con, args[2] if len(args) > 2 else "")
            if me and other and other["sip_user"] != me["sip_user"]:
                mid = gsid_of(con, me); og = gsid_of(con, other)
                # anyone can call an ID from the keypad; people can block or report spam (3 reports = no more free calls)
                blocked = con.execute("SELECT 1 FROM free_contacts WHERE owner=? AND peer=? AND blocked=1", (og, mid)).fetchone()
                n = con.execute("SELECT COUNT(*) FROM events WHERE sip_user=? AND kind='free_call' AND ts>=?", (me["sip_user"], iso(now() - dt.timedelta(hours=1)))).fetchone()[0]
                lim = (C.get("free_limits") or {}).get("calls_per_hour", 30) if me["plan"] == "free" else 300
                if not blocked and not free_banned(con, mid) and n < lim:
                    a.set("GS_OK", "1"); a.set("GS_DIALS", dials(con, [other["sip_user"]]))
                    a.set("GS_CNAME", re.sub(r'[^\w .\'-]', "", me["display_name"] or "GlobaleSIM")[:30]); a.set("GS_CNUM", mid)
                    for o_, p_ in ((mid, og), (og, mid)):          # both show up in each other's Free contacts
                        con.execute("INSERT OR IGNORE INTO free_contacts (owner, peer, name, added) VALUES (?,?,?,?)", (o_, p_, None, iso(now())))
                    event(con, me["sip_user"], "free_call", og)
        elif mode == "spy":               # spy <endpoint> <ext> — *55 + ext: the company OWNER listens silently to a team member's call (listen only)
            cust = con.execute("SELECT * FROM customers WHERE sip_user=? AND status='active'", (base_user(args[1]),)).fetchone() if len(args) > 1 else None
            co = co_of(con, cust) if cust else None
            ext = digits(args[2]) if len(args) > 2 else ""
            if co and co["owner_email"] == cust["email"] and ext:
                t = con.execute("SELECT * FROM customers WHERE company_id=? AND ext=? AND status='active'", (co["id"], ext)).fetchone()
                if t and t["sip_user"] != cust["sip_user"]:
                    chans = ast_rx("core show channels concise")
                    if chans and not any(l.startswith("PJSIP/" + t["sip_user"] + "-") for l in chans.splitlines()):
                        a.set("GS_WHY", "idle")              # not on a call right now
                    else:
                        a.set("GS_OK", "1"); a.set("GS_SPY", t["sip_user"])
                        event(con, cust["sip_user"], "listen", "ext " + ext)
        elif mode == "conf":              # conf ch <BLINDTRANSFER channel> | conf ep <endpoint> — *9: the user's own 3-way room
            v = re.sub(r"^PJSIP/", "", (args[2] if len(args) > 2 else "") or "")
            ep = v.rsplit("-", 1)[0] if args[1:2] == ["ch"] and "-" in v else v
            cust = con.execute("SELECT * FROM customers WHERE sip_user=? AND status='active'", (base_user(ep),)).fetchone() if ep else None
            co = co_of(con, cust) if cust else None
            if co:
                a.set("GS_OK", "1"); a.set("GS_ROOM", f"co{co['id']}-{cust['sip_user']}")
                a.set("GS_MOH", f"co{co['id']}" if moh_files(co["id"]) else "default")
                event(con, cust["sip_user"], "conf", "")
        elif mode == "parkback":          # parkback <PARKER dial string> — nobody took a parked call back: the parker's voicemail (else the company's)
            who = base_user(re.sub(r"^PJSIP/", "", (args[1] if len(args) > 1 else "") or ""))
            cust = con.execute("SELECT * FROM customers WHERE sip_user=?", (who,)).fetchone() if who else None
            co = co_of(con, cust) if cust else None
            if cust and cust["status"] == "active": a.set("GS_DIALS", dials(con, [cust["sip_user"]]))   # ring all of the parker's phones first
            vm = cust["sip_user"] if cust and cust["vm_on"] else ""
            if not vm and co:
                m = con.execute("SELECT sip_user, vm_on FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone()
                vm = m["sip_user"] if m and m["vm_on"] else ""
            a.set("GS_VMUSER", vm)
        elif mode == "ans":               # ans <callid> <endpoint that answered> [dept id] — Dial U() on the answering leg
            cid = int(args[1]) if len(args) > 1 and (args[1] or "").isdigit() else 0
            who = base_user(args[2]) if len(args) > 2 else ""
            dname = ""
            if len(args) > 3 and (args[3] or "").isdigit():
                d = con.execute("SELECT name FROM departments WHERE id=?", (int(args[3]),)).fetchone(); dname = d["name"] if d else ""
            if cid and who:
                con.execute("UPDATE calls SET answered_by=?, dept=COALESCE(NULLIF(?,''), dept) WHERE id=?", (who, dname, cid))
        elif mode == "vmsave":            # vmsave <user> <file without .wav> <caller>
            user, f = args[1], args[2]; caller = digits(args[3]) if len(args) > 3 else ""
            path = f + ".wav"
            size = os.path.getsize(path) if os.path.exists(path) else 0
            secs = max(0, (size - 44) // 16000)
            if secs < 2:
                try: os.remove(path)
                except OSError: pass
            else:
                cust = con.execute("SELECT * FROM customers WHERE sip_user=?", (user,)).fetchone()
                cur = con.execute("INSERT INTO voicemails (sip_user, company_id, caller, file, secs, created_at) VALUES (?,?,?,?,?,?)",
                                  (user, cust["company_id"] if cust and "company_id" in cust.keys() else None, caller, path, secs, iso(now())))
                con.commit()
                if cust: notify_site("voicemail", {"id": cur.lastrowid, "email": cust["email"], "did": cust["did"] or "", "ext": cust["ext"] or "",
                                                   "caller": caller, "secs": secs, "created_at": iso(now())})
        elif mode == "qos":               # qos <callid> <CHANNEL(rtcp,all)> <remote addr> <endpoint>  (hangup handler on the customer's leg)
            cid = int(args[1] or 0) if len(args) > 1 and (args[1] or "").isdigit() else 0
            q = qos_parse(args[2] if len(args) > 2 else "")
            if cid and q:
                ip = re.sub(r":\d+$", "", (args[3] if len(args) > 3 else "").strip("[] ")).strip("[]")[:45]
                ep = args[4] if len(args) > 4 else ""
                dev = "computer" if ep.endswith("-web") else "desk phone" if ep.endswith("-desk") else "app"
                # several devices may ring: keep the leg that carried the most audio
                con.execute("UPDATE calls SET q_jitter=?, q_loss=?, q_rtt=?, q_pkts=?, q_mos=?, q_ip=?, q_dev=? WHERE id=? AND COALESCE(q_pkts,0) < ?",
                            (q[0], q[1], q[2], q[3], q[4], ip, dev, cid, q[3]))
        elif mode == "charge":            # charge <callid> <answered-seconds>
            cid = int(args[1] or 0); secs = int(float(args[2] or 0)) if len(args) > 2 and args[2] else 0
            if len(args) > 4 and args[3].isdigit() and args[4].isdigit():      # answered by the menu / voicemail (or the carrier leg)
                secs = max(secs, int(args[4]) - int(args[3]))
            if len(args) > 6 and secs > 0 and args[5].isdigit() and args[6].isdigit() and len(args) > 4 and args[4].isdigit():
                # incoming call that kept going after a transfer: whole call minus the ringing time
                ring = max(0, int(float(args[5])) - int(float(args[2] or 0)))
                secs = max(secs, int(args[4]) - int(args[6]) - ring)
            if cid:
                mins = math.ceil(secs / 60) if secs > 0 else 0
                # several legs may report (caller side + carrier side after a transfer): keep the longest
                con.execute("UPDATE calls SET billsec=MAX(billsec, ?), minutes=MAX(COALESCE(minutes,0), ?), result=CASE WHEN ? > 0 OR billsec > 0 THEN 'answered' ELSE 'no_answer' END WHERE id=?",
                            (secs, mins, secs, cid))
                row = con.execute("SELECT c.* FROM customers c JOIN calls k ON k.sip_user=c.sip_user WHERE k.id=? AND k.direction='out'", (cid,)).fetchone()
                if row and row["status"] == "active" and robocall_check(con, row):
                    con.commit(); write_pjsip(con)
                elif row and row["status"] == "active" and mins > 0:
                    try: heavy_use_check(con, row)
                    except Exception as e: sys.stderr.write("heavy_use %r\n" % e)
        con.commit()

# ---------------------------------------------------------------- API
class ApiError(Exception):
    def __init__(self, code, msg): super().__init__(msg); self.code = code; self.msg = msg

def cust_json(con, c):
    d = {k: c[k] for k in c.keys() if k not in ("sip_pass", "web_pass", "push_token")}
    d["push"] = bool(c["push_token"]) if "push_token" in c.keys() else False
    d["usage"] = usage(con, c); d["plan_name"] = C["plans"].get(c["plan"], {}).get("name", c["plan"])
    if "did2_cc" in c.keys() and c["did2_cc"] in (C.get("intl") or {}) and not c["did2"] and c["did2_pending"]:
        d["intl_pending"] = {"country": c["did2_cc"], "did": c["did2_pending"]}
    elif "did2_cc" in c.keys() and c["did2_cc"] in (C.get("intl") or {}):
        d["intl"] = {"country": c["did2_cc"], "did": c["did2"], "used": intl_minutes(con, c, c["did2_cc"]), "max": int(C["intl"][c["did2_cc"]].get("max_minutes", 0))}
    return d

def api_route(method, path, q, body):
    p = [x for x in path.split("/") if x]
    if p[:1] != ["api"]: raise ApiError(404, "not found")
    p = p[1:]
    with _lock, db() as con:
        if p and p[0] == "free": return free_api(con, method, p, q, body)
        if p == ["health"]:
            return {"ok": True, "customers": con.execute("SELECT COUNT(*) FROM customers").fetchone()[0]}
        if p == ["numbers", "search"] and method == "GET" and (q.get("country") or "US").upper() != "US":
            cc = q["country"].upper()
            if cc not in (C.get("intl") or {}): raise ApiError(400, "country not offered")
            params = {"filter[country_code]": cc, "filter[features][]": "voice", "filter[limit]": str(min(20, int(digits(q.get("limit", "10")) or 10)))}
            if q.get("ndc"): params["filter[national_destination_code]"] = digits(q["ndc"])[:3]
            r = telnyx_available(params)
            return {"numbers": [{"phone_number": n.get("phone_number"), "region": ", ".join(x.get("region_name", "") for x in n.get("region_information", []) if x.get("region_type") in ("rate_center", "location", "state")),
                                 "monthly": (n.get("cost_information") or {}).get("monthly_cost"), "upfront": (n.get("cost_information") or {}).get("upfront_cost"),
                                 "type": n.get("phone_number_type") or "", "carrier": "Telnyx"} for n in r.get("data", []) if n.get("phone_number")]}
        if p == ["numbers", "search"] and method == "GET":
            params = {"filter[country_code]": "US", "filter[features][]": "voice", "filter[limit]": q.get("limit", "10")}
            if q.get("area_code"): params["filter[national_destination_code]"] = digits(q["area_code"])[:3]
            if q.get("contains"): params["filter[phone_number][contains]"] = digits(q["contains"])
            if q.get("ends_with"): params["filter[phone_number][ends_with]"] = digits(q["ends_with"])
            # our own stock first: ready at once and already paid for
            ac, has = digits(q.get("area_code"))[:3], digits(q.get("contains"))
            mine = [r["number"] for r in con.execute("SELECT number, phone_id FROM stock WHERE COALESCE(available_at,'')<=? ORDER BY number", (iso(now()),))
                    if sellable(r["phone_id"]) and (not ac or r["number"][1:4] == ac) and (not has or has in r["number"][1:])]
            mine = [n for n in mine if n not in watch_reserved() and not con.execute("SELECT 1 FROM customers WHERE did=?", (n,)).fetchone()]
            try: r = telnyx_available(params)
            except ApiError:
                if not mine and not (sinch_on() or voipms_on()): raise
                r = {}
            out = [{"phone_number": "+" + n, "region": "In stock", "monthly": None, "stock": True, "carrier": "Pool"} for n in mine[:5]]
            out += [{"phone_number": n.get("phone_number"), "region": ", ".join(x.get("region_name", "") for x in n.get("region_information", []) if x.get("region_type") in ("rate_center", "state")),
                     "monthly": (n.get("cost_information") or {}).get("monthly_cost"), "carrier": "Telnyx"} for n in r.get("data", []) if digits(n.get("phone_number")) not in mine]
            lim = int(digits(q.get("limit", "10")) or 10)
            if q.get("mix") and voipms_on() and not q.get("ends_with"):      # admin: both carriers side by side, about half each
                have = {digits(x["phone_number"]) for x in out}
                vm = [d for d in voipms_search(ac, lim, has) if d not in have]
                _VOIPMS_SEEN.update({d: time.time() for d in vm})
                tx = [x for x in out if x["carrier"] == "Telnyx"]; pool = [x for x in out if x["carrier"] == "Pool"]
                nv = min(len(vm), max(lim // 2, lim - len(tx))); nt = min(len(tx), lim - nv)
                return {"numbers": pool + tx[:nt] + [{"phone_number": "+" + d, "region": _VOIPMS_REGION.get(d, ""), "monthly": None, "carrier": "VoIP.ms"} for d in vm[:nv]]}
            if sinch_on() and C.get("sinch_sell") and len(out) < lim and not has and not q.get("ends_with"):       # Sinch fills the list when Telnyx has few or none
                have = {digits(x["phone_number"]) for x in out}
                extra = [d for d in sinch_search(ac, lim) if d not in have][:lim - len(out)]
                _SINCH_SEEN.update({d: time.time() for d in extra})
                out += [{"phone_number": "+" + d, "region": "", "monthly": None, "carrier": "Sinch"} for d in extra]
            if voipms_on() and C.get("voipms_sell") and len(out) < lim and not q.get("ends_with"):        # VoIP.ms fills the list too
                have = {digits(x["phone_number"]) for x in out}
                extra = [d for d in voipms_search(ac, lim, has) if d not in have][:lim - len(out)]
                _VOIPMS_SEEN.update({d: time.time() for d in extra})
                out += [{"phone_number": "+" + d, "region": _VOIPMS_REGION.get(d, ""), "monthly": None, "carrier": "VoIP.ms"} for d in extra]
            if not out and r == {} : raise ApiError(502, "number search is not available right now")
            return {"numbers": out}
        # ---- Telnyx tools for the admin panel ----
        if p == ["telnyx", "overview"] and method == "GET":
            R = C["rates"]; out = {"rates": R, "errors": []}
            try: b = telnyx("GET", "/balance").get("data") or {}; out["balance"] = float(b.get("available_credit") or b.get("balance") or 0)
            except ApiError as e: out["balance"] = None; out["errors"].append(e.msg[:200])
            try: out["channels"] = telnyx_channels()
            except ApiError as e: out["channels"] = None; out["errors"].append(e.msg[:200])
            ps = now().replace(day=1).strftime("%Y-%m-%d")
            m = {r["direction"]: r["m"] for r in con.execute("SELECT direction, COALESCE(SUM(minutes),0) m FROM calls WHERE started_at>=? GROUP BY direction", (ps,))}
            nums = con.execute("SELECT COUNT(*) FROM customers WHERE did IS NOT NULL AND did<>''").fetchone()[0]
            stock = con.execute("SELECT COUNT(*) FROM stock").fetchone()[0]
            e911 = con.execute("SELECT COUNT(*) FROM customers WHERE e911=1 AND did IS NOT NULL").fetchone()[0]
            ch = out["channels"] or 0
            est = {"numbers": round((nums + stock) * R["number"], 2), "e911": round(e911 * R["e911"], 2), "channels": channel_cost(ch),
                   "calls_in": round(m.get("in", 0) * R["in"], 2), "calls_out": round(m.get("out", 0) * R["out"], 2)}
            est["total"] = round(sum(est.values()), 2)
            out.update({"numbers_assigned": nums, "numbers_stock": stock, "e911_numbers": e911, "minutes_in": m.get("in", 0), "minutes_out": m.get("out", 0),
                        "month_start": ps, "estimate": est, "peak_incoming_30d": peak_incoming(con, 30)})
            return out
        if p == ["telnyx", "numbers"] and method == "GET":
            nums = telnyx_all("/phone_numbers")
            try: billing = {v.get("id"): v.get("usage_payment_method") for v in telnyx_all("/phone_numbers/voice")}
            except ApiError: billing = {}
            stockrows = {r["number"]: r for r in con.execute("SELECT * FROM stock")}; stock = set(stockrows)
            deptrows = {r["did"]: r for r in con.execute("SELECT d.did, d.name, c.name AS co FROM departments d LEFT JOIN companies c ON c.id=d.company_id WHERE d.did IS NOT NULL")}
            out = []
            for n in nums:
                d = digits(n.get("phone_number")); c = con.execute("SELECT * FROM customers WHERE did=?", (d,)).fetchone()
                c2 = None if c else con.execute("SELECT * FROM customers WHERE did2=? OR did2_pending=?", (d, d)).fetchone()   # a line's second (Mexican…) number
                if c2:
                    out.append({"id": n.get("id"), "number": d, "status": n.get("status"), "connection": n.get("connection_name") or "",
                                "billing": billing.get(n.get("id")) or "pay-per-minute", "e911": False, "purchased_at": (n.get("purchased_at") or n.get("created_at") or "")[:10],
                                "use": "second", "country": c2["did2_cc"] or "", "pending": not c2["did2"], "dept": "", "email": c2["email"], "sip_user": c2["sip_user"],
                                "line_status": c2["status"], "company": "", "ext": "", "available_at": "", "prev_email": "", "pool_note": "", "carrier": "Telnyx"})
                    continue
                co = co_of(con, c) if c else None
                out.append({"id": n.get("id"), "number": d, "status": n.get("status"), "connection": n.get("connection_name") or "",
                            "billing": billing.get(n.get("id")) or "pay-per-minute", "e911": bool(n.get("emergency_enabled")),
                            "purchased_at": (n.get("purchased_at") or n.get("created_at") or "")[:10],
                            "use": "customer" if c else ("stock" if d in stock else ("department" if d in deptrows else "other")),
                            "dept": deptrows[d]["name"] if d in deptrows else "",
                            "email": c["email"] if c else "", "sip_user": c["sip_user"] if c else "", "line_status": c["status"] if c else "",
                            "company": co["name"] if co else ((deptrows[d]["co"] or "") if d in deptrows else ""), "ext": (c["ext"] or "") if c else "",
                            "available_at": (stockrows[d]["available_at"] or "") if d in stockrows else "", "prev_email": (stockrows[d]["prev_email"] or "") if d in stockrows else "",
                            "pool_note": (stockrows[d]["note"] or "") if d in stockrows else "", "carrier": "Telnyx"})
            seen = {x["number"] for x in out}                         # Sinch numbers: from our own records (no Telnyx entry)
            for d, pid, bought in [(r["number"], r["phone_id"], r["bought_at"]) for r in stockrows.values() if is_alt(r["phone_id"])] + \
                    [(r["did"], r["phone_id"], r["created_at"]) for r in con.execute("SELECT did, phone_id, created_at FROM customers WHERE (phone_id LIKE 'sinch:%' OR phone_id LIKE 'voipms:%') AND did IS NOT NULL")] + \
                    [(r["did"], r["phone_id"], "") for r in con.execute("SELECT did, phone_id FROM departments WHERE (phone_id LIKE 'sinch:%' OR phone_id LIKE 'voipms:%') AND did IS NOT NULL")]:
                if d in seen: continue
                seen.add(d); c = con.execute("SELECT * FROM customers WHERE did=?", (d,)).fetchone(); co = co_of(con, c) if c else None
                out.append({"id": pid, "number": d, "status": "active", "connection": ("VoIP.ms " + (C.get("voipms_server") or "")) if is_voipms(pid) else (C.get("sinch_host") or "Sinch"), "billing": "", "e911": bool(c and c["e911"]),
                            "purchased_at": (bought or "")[:10], "use": "customer" if c else ("stock" if d in stock else ("department" if d in deptrows else "other")),
                            "dept": deptrows[d]["name"] if d in deptrows else "", "email": c["email"] if c else "", "sip_user": c["sip_user"] if c else "",
                            "line_status": c["status"] if c else "", "company": co["name"] if co else ((deptrows[d]["co"] or "") if d in deptrows else ""),
                            "ext": (c["ext"] or "") if c else "", "available_at": (stockrows[d]["available_at"] or "") if d in stockrows else "",
                            "prev_email": (stockrows[d]["prev_email"] or "") if d in stockrows else "", "pool_note": (stockrows[d]["note"] or "") if d in stockrows else "",
                            "carrier": "VoIP.ms" if is_voipms(pid) else "Sinch"})
            return {"numbers": out}
        if len(p) == 4 and p[:2] == ["telnyx", "numbers"] and p[3] == "billing" and method == "POST":
            m = str(body.get("method") or "")
            if m not in ("pay-per-minute", "channel"): raise ApiError(400, "method must be pay-per-minute or channel")
            if m == "channel" and telnyx_channels() < 1: raise ApiError(400, "buy at least 1 channel first — otherwise every call to this number gets a busy signal")
            telnyx("PATCH", f"/phone_numbers/{p[2]}/voice", {"usage_payment_method": m})
            event(con, "admin", "billing_set", f"{p[2]} {m}"); con.commit()
            return {"ok": True, "id": p[2], "billing": m}
        if p == ["telnyx", "channels"]:
            if method == "POST":
                n = int(body.get("channels", -1))
                if not 0 <= n <= 500: raise ApiError(400, "channels must be 0-500")
                got = telnyx_channels(n); event(con, "admin", "channels_set", str(got)); con.commit()
                return {"channels": got, "monthly": channel_cost(got)}
            got = telnyx_channels(); return {"channels": got, "monthly": channel_cost(got)}
        if p == ["telnyx", "stock"] and method == "POST":           # buy one number into stock
            want = digits(body.get("phone_number")); want = ("1" + want) if len(want) == 10 else want
            if not re.fullmatch(r"1\d{10}", want): raise ApiError(400, "phone_number required")
            if con.execute("SELECT 1 FROM customers WHERE did=? UNION SELECT 1 FROM stock WHERE number=? UNION SELECT 1 FROM departments WHERE did=?", (want, want, want)).fetchone(): raise ApiError(409, "we already own that number")
            if body.get("carrier") == "voipms": num, pid = voipms_buy(want)       # admin picked a VoIP.ms number
            else: num, pid = telnyx_buy(want, "", ())
            if num != want: raise ApiError(409, "that number was just taken")
            con.execute("INSERT INTO stock (number, phone_id, bought_at, note) VALUES (?,?,?,?)", (num, pid, iso(now()), (body.get("note") or "")[:80]))
            event(con, "admin", "stock_buy", num); con.commit()
            return {"ok": True, "number": num}
        if p == ["stock"] and method == "GET":                       # the pool, quick (no Telnyx call): ready numbers first
            return {"stock": [dict(r) for r in con.execute("SELECT number, available_at, note FROM stock ORDER BY COALESCE(available_at,'') > ?, number", (iso(now()),))],
                    "now": iso(now())}
        if p == ["carriers", "status"] and method == "GET":
            t, sn = watch_targets(con)
            W = C["watch"]; loop = bool(W.get("loop", True))
            return {"status": carrier_status(con), "targets": {"telnyx": t} if loop else {"telnyx": t, backup_name(): sn}, "backup": "" if loop else backup_name(),
                    "enabled": bool(W.get("enabled")), "every_min": int(W.get("every_min", 120)), "loop": loop,
                    "last": iso(dt.datetime.fromtimestamp(float(setting(con, "watch_last") or 0), dt.timezone.utc)) if setting(con, "watch_last") else ""}
        if p == ["carriers", "test"] and method == "POST":           # admin "Test now": one forced round in the background (~40 s)
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "carrier-watch", "--force"], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            event(con, "admin", "carrier_test", "test call started"); con.commit()
            return {"ok": True, "started": True}
        if p == ["carriers", "notify"] and method == "POST":         # admin: email the outage / restored notice to affected customers
            carrier = body.get("carrier") if body.get("carrier") in ("sinch", "voipms") else "telnyx"; kind = "restored" if body.get("kind") == "restored" else "outage"
            ppl = outage_customers(con, carrier)
            for x in ppl:
                notify_detached("outage_notice", {"email": x["email"], "number": x["number"], "notice": kind, "message": str(body.get("message") or "")[:1000]})
            event(con, "admin", "outage_notice", f"{kind} notice to {len(ppl)} {carrier} customers"); con.commit()
            return {"ok": True, "sent": len(ppl)}
        if p == ["numbers", "adopt-new"] and method == "POST":       # admin "Check for new numbers now"
            con.commit(); r = auto_adopt(lambda *a: None)
            return {"ok": not r["errors"], **r}
        if len(p) == 4 and p[:2] == ["telnyx", "stock"] and p[3] == "adopt" and method == "POST":   # a number bought in the Telnyx portal -> our pool
            num = digits(p[2]); num = ("1" + num) if len(num) == 10 else num
            if not re.fullmatch(r"1\d{10}", num): raise ApiError(400, "bad number")
            if con.execute("SELECT 1 FROM customers WHERE did=? UNION SELECT 1 FROM stock WHERE number=? UNION SELECT 1 FROM departments WHERE did=?", (num, num, num)).fetchone(): raise ApiError(409, "that number is already in use or in the pool")
            pid = telnyx_phone_id(num)
            if not pid: raise ApiError(404, f"{num} was not found in your Telnyx account")
            if C["telnyx_connection_id"]:                    # make sure its calls come to this server
                telnyx("PATCH", f"/phone_numbers/{pid}", {"connection_id": C["telnyx_connection_id"]})
            try: sms_attach(pid)
            except Exception: pass
            con.execute("INSERT INTO stock (number, phone_id, bought_at, note, available_at) VALUES (?,?,?,?,?)", (num, pid, iso(now()), "added from Telnyx portal", iso(now())))
            event(con, "admin", "stock_adopt", num); con.commit()
            return {"ok": True, "number": num}
        if len(p) == 4 and p[:2] == ["telnyx", "stock"] and p[3] == "ready" and method == "POST":
            con.execute("UPDATE stock SET available_at=? WHERE number=?", (iso(now()), digits(p[2]))); event(con, "admin", "stock_ready", digits(p[2])); con.commit()
            return {"ok": True}
        if len(p) == 4 and p[:2] == ["telnyx", "stock"] and p[3] == "release" and method == "POST":
            st = con.execute("SELECT * FROM stock WHERE number=?", (digits(p[2]),)).fetchone()
            if not st: raise ApiError(404, "not in stock")
            if st["number"] in watch_reserved(): raise ApiError(409, "this number is kept for the carrier test call — change watch.telnyx_did first")
            if is_sinch(st["phone_id"]): sinch_release(st["phone_id"])
            elif is_voipms(st["phone_id"]): voipms_release(st["phone_id"])
            elif st["phone_id"]: telnyx("DELETE", f"/phone_numbers/{st['phone_id']}")
            con.execute("DELETE FROM stock WHERE number=?", (st["number"],)); event(con, "admin", "stock_release", st["number"]); con.commit()
            return {"ok": True}
        if p == ["quality"] and method == "GET":                    # admin: call quality of the last N days
            days = max(1, min(90, int(q.get("days") or 7))); since = (dt.datetime.now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
            rows = con.execute("""SELECT k.id, k.sip_user, k.direction, k.peer, k.started_at, k.billsec, k.q_jitter, k.q_loss, k.q_rtt, k.q_mos, k.q_ip, k.q_dev,
                                  c.email, c.ext, c.display_name, c.company_id FROM calls k LEFT JOIN customers c ON c.sip_user=k.sip_user
                                  WHERE k.started_at>=? AND k.q_mos IS NOT NULL ORDER BY k.id DESC""", (since,)).fetchall()
            calls = [dict(r, grade=qos_grade(r["q_mos"])) for r in rows]
            def summ(lst):
                n = len(lst)
                if not n: return {"calls": 0}
                return {"calls": n, "mos": round(sum(x["q_mos"] for x in lst) / n, 2), "jitter": round(sum(x["q_jitter"] for x in lst) / n, 1),
                        "loss": round(sum(x["q_loss"] for x in lst) / n, 2), "rtt": round(sum(x["q_rtt"] for x in lst) / n, 1),
                        "good": sum(1 for x in lst if x["grade"] == "good"), "fair": sum(1 for x in lst if x["grade"] == "fair"), "poor": sum(1 for x in lst if x["grade"] == "poor")}
            by_line, by_dev = {}, {}
            for x in calls:
                by_line.setdefault(x["sip_user"], []).append(x); by_dev.setdefault(x["q_dev"] or "app", []).append(x)
            lines = []
            for u, lst in by_line.items():
                d = summ(lst); d.update({"sip_user": u, "email": lst[0]["email"], "ext": lst[0]["ext"], "name": lst[0]["display_name"], "last_ip": lst[0]["q_ip"]}); lines.append(d)
            lines.sort(key=lambda d: d["mos"])
            measured = con.execute("SELECT COUNT(*) FROM calls WHERE started_at>=? AND billsec>0", (since,)).fetchone()[0]
            return {"days": days, "overall": summ(calls), "answered_calls": measured, "lines": lines,
                    "devices": {k: summ(v) for k, v in by_dev.items()}, "worst": sorted(calls, key=lambda x: x["q_mos"])[:25]}
        if p == ["telnyx", "costs"] and method == "GET":
            lines, cos = line_costs(con)
            return {"lines": lines, "companies": cos, "rates": C["rates"]}
        if p == ["customers"] and method == "GET":
            where, args = [], []
            if q.get("status"): where.append("status=?"); args.append(q["status"])
            if q.get("email"): where.append("email=?"); args.append(q["email"].strip().lower())
            rows = con.execute("SELECT * FROM customers" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY created_at DESC LIMIT 500", args).fetchall()
            return {"customers": [cust_json(con, c) for c in rows]}
        if p == ["customers"] and method == "POST":
            email = (body.get("email") or "").strip().lower(); plan = body.get("plan", "num300")
            if "@" not in email: raise ApiError(400, "email required")
            if plan not in C["plans"]: raise ApiError(400, "unknown plan")
            user = "c" + secrets.token_hex(5); pw = secrets.token_urlsafe(18)
            con.execute("INSERT INTO customers (sip_user, sip_pass, email, plan, period_anchor, created_at) VALUES (?,?,?,?,?,?)",
                        (user, pw, email, plan, now().date().isoformat(), iso(now())))
            event(con, user, "created", plan); con.commit(); write_pjsip(con)
            c = con.execute("SELECT * FROM customers WHERE sip_user=?", (user,)).fetchone()
            return dict(cust_json(con, c), sip_pass=pw, sip_server=C["sip_domain"])
        if p == ["provision"] and method == "POST":
            # one step after payment: customer (by email) + number (chosen, or same area code) + plan + 911 address
            email = (body.get("email") or "").strip().lower(); plan = body.get("plan", "num300"); ref = str(body.get("ref", ""))[:80]
            if "@" not in email or plan not in C["plans"]: raise ApiError(400, "email and plan required")
            if ref:
                done = con.execute("SELECT * FROM customers WHERE sub_ref=?", (ref,)).fetchone()
                if done and done["did"]: return dict(cust_json(con, done), already=True)
            c = con.execute("SELECT * FROM customers WHERE email=? AND status<>'canceled' ORDER BY created_at DESC LIMIT 1", (email,)).fetchone()
            if c and c["did"]:
                if not (c["status"] == "suspended" and (c["note"] or "").startswith("unpaid")): raise ApiError(409, "this account already has a line")
                # restarted subscription on a paused line: same number, fresh month
                con.execute("UPDATE customers SET plan=?, period_anchor=?, sub_ref=?, status='active', note=NULL, paused_at=NULL WHERE sip_user=?",
                            (plan, now().date().isoformat(), ref or None, c["sip_user"]))
                event(con, c["sip_user"], "restarted", plan); con.commit(); write_pjsip(con)
                c = con.execute("SELECT * FROM customers WHERE sip_user=?", (c["sip_user"],)).fetchone()
                return dict(cust_json(con, c), picked=True)
            if not c:
                user = "c" + secrets.token_hex(5)
                con.execute("INSERT INTO customers (sip_user, sip_pass, email, plan, period_anchor, created_at) VALUES (?,?,?,?,?,?)",
                            (user, secrets.token_urlsafe(18), email, plan, now().date().isoformat(), iso(now())))
                event(con, user, "created", plan)
                c = con.execute("SELECT * FROM customers WHERE sip_user=?", (user,)).fetchone()
            u = c["sip_user"]
            con.execute("UPDATE customers SET plan=?, period_anchor=?, sub_ref=?, status='active', note=NULL, paused_at=NULL WHERE sip_user=?",
                        (plan, now().date().isoformat(), ref or None, u))
            if body.get("billing") in ("paypal", "invoice", "free"): con.execute("UPDATE customers SET billing=? WHERE sip_user=?", (body["billing"], u))
            con.commit()
            want = digits(body.get("phone_number")); want = ("1" + want) if len(want) == 10 else want
            taken = {r[0] for r in con.execute("SELECT did FROM customers WHERE did IS NOT NULL")}
            num, pid = get_number(con, want, digits(body.get("area_code")), taken)
            con.execute("UPDATE customers SET did=?, phone_id=?, number_id=? WHERE sip_user=?", (num, pid, pid, u))
            sms_attach(pid)                                   # receive texts on the new number
            event(con, u, "number", num + (" (picked)" if num == want else f" (wanted {want or 'any'})"))
            a911 = body.get("e911") or {}
            if a911.get("street") and a911.get("zip"):
                con.execute("UPDATE customers SET e911_json=? WHERE sip_user=?", (json.dumps(a911), u))
                try:
                    aid = telnyx_e911(pid, a911)
                    con.execute("UPDATE customers SET e911=1, e911_address_id=? WHERE sip_user=?", (aid, u))
                except ApiError as e:
                    event(con, u, "e911_failed", e.msg[:200])
            con.commit(); write_pjsip(con)
            c = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
            return dict(cust_json(con, c), picked=(num == want))
        # ---------------- business accounts ----------------
        if p == ["companies"] and method == "GET":
            rows = con.execute("SELECT * FROM companies WHERE owner_email=? ORDER BY id DESC" if q.get("owner_email") else "SELECT * FROM companies ORDER BY id DESC LIMIT 500",
                               (q["owner_email"].strip().lower(),) if q.get("owner_email") else ()).fetchall()
            return {"companies": [company_json(con, c) for c in rows]}
        if p == ["guard"]:
            if method == "POST" and "paused" in body:
                set_setting(con, "out_paused", "1" if body["paused"] else "0")
                if not body["paused"]: set_setting(con, "out_paused_reason", "")
                event(con, "", "guard_set", "paused by admin" if body["paused"] else "resumed by admin"); con.commit()
            return {"paused": setting(con, "out_paused") == "1", "reason": setting(con, "out_paused_reason"), "since": setting(con, "out_paused_at"),
                    "metrics": guard_metrics(con), "limits": C["guard"]}
        if p == ["voices"] and method == "GET": return {"voices": voices()}
        if p == ["tts", "preview"] and method == "POST":
            tmp = os.path.join(C["data_dir"], "greet", "preview-" + secrets.token_hex(6))
            if not tts(str(body.get("text") or "Thank you for calling. For sales, press 1.")[:400], tmp, body.get("lang", "en"), str(body.get("voice") or "")):
                raise ApiError(500, "could not create audio")
            try: return ("raw", open(tmp + ".wav", "rb").read(), "audio/wav")
            finally:
                try: os.remove(tmp + ".wav")
                except OSError: pass
        if p == ["companies", "adopt"] and method == "POST":
            # admin: turn an existing line (with its number) into a complimentary business line — owner = extension 101
            c = con.execute("SELECT * FROM customers WHERE sip_user=?", (str(body.get("sip_user", "")),)).fetchone()
            name = (body.get("name") or "").strip()[:80]
            if not c or not c["did"] or c["status"] == "canceled": raise ApiError(404, "no active line with a number")
            if c["company_id"]: raise ApiError(409, "this line is already part of a company")
            if not name: raise ApiError(400, "company name required")
            cur = con.execute("INSERT INTO companies (name, owner_email, main_user, period_anchor, created_at, sub_ref, ivr_json, hours_json, comp) VALUES (?,?,?,?,?,?,?,?,1)",
                              (name, c["email"], c["sip_user"], c["period_anchor"], iso(now()), None, "{}", "{}"))
            cid = cur.lastrowid
            con.execute("UPDATE customers SET company_id=?, ext='101', display_name=COALESCE(NULLIF(display_name,''), 'Main') WHERE sip_user=?", (cid, c["sip_user"]))
            event(con, c["sip_user"], "company", f"made business line {cid} ({name})")
            con.commit(); write_pjsip(con)
            return company_json(con, company(con, cid))
        if p == ["companies", "provision"] and method == "POST":
            # after payment: company + owner as extension 101 + main number (chosen, or same area code) + 911 address
            email = (body.get("owner_email") or "").strip().lower(); name = (body.get("name") or "").strip()[:80]; ref = str(body.get("ref", ""))[:80]
            if "@" not in email or not name: raise ApiError(400, "owner_email and name required")
            if ref:
                done = con.execute("SELECT * FROM companies WHERE sub_ref=?", (ref,)).fetchone()
                if done and co_main_did(con, done): return dict(company_json(con, done), already=True)
            co = con.execute("SELECT * FROM companies WHERE sub_ref=?", (ref,)).fetchone() if ref else None
            if not co:
                bm = body.get("billing") if body.get("billing") in ("paypal", "invoice", "free") else "paypal"
                cur = con.execute("INSERT INTO companies (name, owner_email, period_anchor, created_at, sub_ref, ivr_json, hours_json, billing, comp) VALUES (?,?,?,?,?,?,?,?,?)",
                                  (name, email, now().date().isoformat(), iso(now()), ref or None, "{}", "{}", bm, 1 if bm == "free" else 0))
                cid = cur.lastrowid
                owner = new_member(con, cid, email, body.get("owner_name") or "Main", "101", body.get("owner_plan") if body.get("owner_plan") in C["plans"] else "biz_ext")
                con.execute("UPDATE companies SET main_user=? WHERE id=?", (owner, cid))
                for x in (body.get("extensions") or [])[:50]:
                    if "@" in (x.get("email") or ""): new_member(con, cid, x["email"], x.get("name"), next_ext(con, cid))
                con.commit()
                co = company(con, cid)
            buy_for(con, co["main_user"], body.get("phone_number"), body.get("area_code"), body.get("e911") or {})
            con.commit(); write_pjsip(con)
            return company_json(con, company(con, co["id"]))
        if p and p[0] == "companies" and len(p) >= 2 and p[1].isdigit():
            co = company(con, int(p[1]))
            if not co: raise ApiError(404, "no such company")
            cid = co["id"]; sub = p[2] if len(p) > 2 else ""
            if sub == "" and method == "GET": return company_json(con, co)
            if sub == "sms" and method == "POST":          # admin: two-way texting on/off (turn on once the company's 10DLC campaign is approved)
                on = 1 if body.get("on") else 0
                con.execute("UPDATE companies SET sms_on=?, sms_status=? WHERE id=?", (on, "on" if on else "off", cid)); event(con, "admin", "sms_on" if on else "sms_off", f"company {cid}"); con.commit()
                return company_json(con, company(con, cid))
            if sub == "sms_request" and method == "POST":  # website: the owner paid for texting and sent the 10DLC details → waiting for approval
                info = body.get("info") if isinstance(body.get("info"), dict) else {}
                st = "on" if co["sms_on"] else "pending"
                con.execute("UPDATE companies SET sms_status=?, sms_info=?, sms_ref=? WHERE id=?", (st, json.dumps(info)[:20000], str(body.get("ref") or "")[:80], cid))
                event(con, "admin", "sms_request", f"company {cid} {co['name']}"); con.commit()
                return company_json(con, company(con, cid))
            if sub == "sms_pack" and method == "POST":     # website: a paid pack of extra texts for this month
                n = int(body.get("texts") or 0); ref = str(body.get("ref") or "")[:80]
                if not 0 < n <= 100000: raise ApiError(400, "bad texts")
                if not ref or not con.execute("SELECT 1 FROM sms_packs WHERE ref=?", (ref,)).fetchone():
                    con.execute("INSERT INTO sms_packs (company_id, texts, period_start, created_at, ref) VALUES (?,?,?,?,?)",
                                (cid, n, period_start(co["period_anchor"]).isoformat(), iso(now()), ref or None))
                    event(con, "admin", "sms_pack", f"company {cid} +{n}"); con.commit()
                return company_json(con, company(con, cid))
            if sub == "sms_cancel" and method == "POST":   # website: texting subscription ended → receive only
                con.execute("UPDATE companies SET sms_on=0, sms_status='canceled' WHERE id=?", (cid,))
                event(con, "admin", "sms_cancel", f"company {cid} {str(body.get('why') or '')[:100]}"); con.commit()
                return company_json(con, company(con, cid))
            if sub == "departments" and len(p) == 5 and p[4] == "number" and p[3].isdigit() and method == "POST":   # admin: a department's direct number
                dept_number(con, co, int(p[3]), str(body.get("number") or "")); con.commit()
                return company_json(con, company(con, cid))
            if sub == "extensions" and method == "POST" and len(p) == 3:
                email = (body.get("email") or "").strip().lower()
                if "@" not in email: raise ApiError(400, "email required")
                if con.execute("SELECT 1 FROM customers WHERE company_id=? AND email=? AND status<>'canceled'", (cid, email)).fetchone(): raise ApiError(409, "that email already has an extension")
                ext = str(body.get("ext") or "") or next_ext(con, cid)
                if not re.fullmatch(r"[1-8]\d\d", ext) or con.execute("SELECT 1 FROM customers WHERE company_id=? AND ext=? AND status<>'canceled'", (cid, ext)).fetchone():
                    raise ApiError(409, "extension number taken or invalid (101-899)")
                user = new_member(con, cid, email, body.get("name"), ext)
                con.commit()
                if body.get("buy_number"):
                    main = con.execute("SELECT * FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone()
                    buy_for(con, user, body.get("phone_number"), body.get("area_code") or (main["did"] or "")[1:4], json.loads(main["e911_json"] or "{}") if main else {})
                con.commit(); write_pjsip(con)
                return company_json(con, company(con, cid))
            if sub == "extensions" and len(p) == 5 and method == "POST":
                m = con.execute("SELECT * FROM customers WHERE company_id=? AND sip_user=?", (cid, p[3])).fetchone()
                if not m: raise ApiError(404, "no such extension")
                if p[4] == "remove":
                    if m["sip_user"] == co["main_user"]: raise ApiError(409, "the main line can't be removed")
                    if m["did"]: release_number(con, m, "extension removed")
                    con.execute("UPDATE customers SET status='canceled', note='extension removed' WHERE sip_user=?", (m["sip_user"],))
                elif p[4] == "number":                      # give an extension its own direct number
                    if m["did"]: raise ApiError(409, "this extension already has a number")
                    main = con.execute("SELECT * FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone()
                    con.commit()
                    buy_for(con, m["sip_user"], body.get("phone_number"), body.get("area_code") or ((main["did"] or "")[1:4] if main else ""), json.loads((main["e911_json"] if main else None) or "{}"))
                elif p[4] == "update":
                    if "name" in body: con.execute("UPDATE customers SET display_name=? WHERE sip_user=?", (str(body["name"])[:60], m["sip_user"]))
                    if "vm_on" in body: con.execute("UPDATE customers SET vm_on=? WHERE sip_user=?", (1 if body["vm_on"] else 0, m["sip_user"]))
                    if "cell" in body:                     # personal cell for callback texts (hold line)
                        cl = parse_nanp(digits(str(body["cell"] or ""))) if str(body["cell"] or "").strip() else ""
                        if str(body["cell"] or "").strip() and not cl: raise ApiError(400, "Enter a 10-digit US cell number.")
                        con.execute("UPDATE customers SET cell=? WHERE sip_user=?", (cl, m["sip_user"]))
                    if body.get("ext") and body["ext"] != m["ext"]:
                        if not re.fullmatch(r"[1-8]\d\d", str(body["ext"])) or con.execute("SELECT 1 FROM customers WHERE company_id=? AND ext=? AND status<>'canceled'", (cid, str(body["ext"]))).fetchone():
                            raise ApiError(409, "extension number taken or invalid (101-899)")
                        con.execute("UPDATE customers SET ext=? WHERE sip_user=?", (str(body["ext"]), m["sip_user"]))
                else: raise ApiError(404, "not found")
                con.commit(); write_pjsip(con)
                return company_json(con, company(con, cid))
            if sub == "ivr" and method == "POST":
                tmo_ = body.get("timeout") or None
                if isinstance(tmo_, dict) and tmo_.get("type") == "number":
                    n_ = parse_nanp(digits(str(tmo_.get("target") or "")))
                    if not n_: raise ApiError(400, "Enter a 10-digit US phone number to forward to.")
                    tmo_ = {"type": "number", "target": n_}
                ivr = {"enabled": bool(body.get("enabled")), "options": {}, "timeout": tmo_}
                for k, v in (body.get("options") or {}).items():
                    if re.fullmatch(r"[0-9]", str(k)) and isinstance(v, dict) and v.get("type") in ("ext", "group", "vm", "repeat", "dept", "number"):
                        tg_ = v.get("target")
                        if v["type"] == "number":
                            tg_ = parse_nanp(digits(str(tg_[0] if isinstance(tg_, list) else tg_ or "")))
                            if not tg_: raise ApiError(400, f"Option {k}: enter a 10-digit US phone number.")
                        ivr["options"][str(k)] = {"label": str(v.get("label", ""))[:40], "type": v["type"], "target": tg_}
                con.execute("UPDATE companies SET ivr_json=? WHERE id=?", (json.dumps(ivr), cid))
                custom = (body.get("greeting_text") or "").strip()
                if body.get("voice") is not None: con.execute("UPDATE companies SET voice=? WHERE id=?", (str(body["voice"])[:60], cid)); co = company(con, cid)
                if ivr["enabled"]: save_greeting(con, co, "main", custom or default_greeting(co, ivr), body.get("lang", "en"))
                con.execute("UPDATE companies SET greeting=? WHERE id=?", (custom[:1500], cid))   # empty = built from the menu each time
                con.commit()
                return company_json(con, company(con, cid))
            if sub == "holdq" and method == "POST":        # hold line when busy: on/off, announcements, callback offer
                old = holdq_cfg(co)
                h = {"on": bool(body.get("on")), "every": max(20, min(300, int(body.get("every") or 45))), "offer": max(30, min(900, int(body.get("offer") or 120))),
                     "max": max(120, min(3600, int(body.get("max") or 900))), "lang": str(body.get("lang") or old.get("lang") or "en")[:5],
                     "ann": [str(x).strip()[:400] for x in (body.get("ann") or []) if str(x).strip()][:5],
                     "mvol": int(body["mvol"]) if str(body.get("mvol", "")).lstrip("-").isdigit() and int(body["mvol"]) in (0, -2, -3, -4) else old.get("mvol", -2),
                     "ord": bool(body["ord"]) if "ord" in body else bool(old.get("ord")),
                     "rec": bool(body["rec"]) if "rec" in body else bool(old.get("rec"))}
                con.execute("UPDATE companies SET holdq_json=? WHERE id=?", (json.dumps(h), cid)); con.commit()
                holdq_audio(co, h, force=h["ann"] != old.get("ann") or h["lang"] != old.get("lang") or (h["ord"] and not old.get("ord")))
                return company_json(con, company(con, cid))
            if sub == "hours" and method == "POST":
                h = {"enabled": bool(body.get("enabled")), "tz": str(body.get("tz") or "America/Chicago")[:40], "days": {}}
                for d in DAYS:
                    v = (body.get("days") or {}).get(d)
                    if isinstance(v, list) and len(v) == 2 and all(re.fullmatch(r"\d\d:\d\d", str(x)) for x in v): h["days"][d] = [str(v[0]), str(v[1])]
                con.execute("UPDATE companies SET hours_json=? WHERE id=?", (json.dumps(h), cid))
                if h["enabled"]:
                    txt = (body.get("closed_text") or "").strip() or f"Thank you for calling {co['name']}. We are closed right now. Please leave a message after the tone and we will call you back."
                    if body.get("voice") is not None: con.execute("UPDATE companies SET voice=? WHERE id=?", (str(body["voice"])[:60], cid)); co = company(con, cid)
                    save_greeting(con, co, "closed", txt, body.get("lang", "en"))
                con.commit()
                return company_json(con, company(con, cid))
            if sub == "topup" and method == "POST":
                mins = int(body.get("minutes", 0)); tref = str(body.get("ref", ""))[:80]
                if not 0 < mins <= 100000: raise ApiError(400, "bad minutes")
                if not (tref and con.execute("SELECT 1 FROM topups WHERE ref=?", (tref,)).fetchone()):
                    con.execute("INSERT INTO topups (sip_user, company_id, minutes, period_start, created_at, ref) VALUES (?,?,?,?,?,?)",
                                (co["main_user"], cid, mins, company_usage(con, co)["period_start"], iso(now()), tref))
                    event(con, co["main_user"], "topup", f"company {cid}: {mins}")
                con.commit()
                return company_json(con, company(con, cid))
            if sub == "billing" and method == "POST":      # admin: paypal | invoice | free (free = complimentary)
                bm = str(body.get("billing") or "")
                if bm not in ("paypal", "invoice", "free"): raise ApiError(400, "billing must be paypal, invoice or free")
                con.execute("UPDATE companies SET billing=?, comp=? WHERE id=?", (bm, 1 if bm == "free" else 0, cid))
                event(con, co["main_user"] or "", "billing", f"company {cid} {bm}"); con.commit()
                return company_json(con, company(con, cid))
            if sub == "note" and method == "POST":
                con.execute("UPDATE companies SET admin_note=? WHERE id=?", (str(body.get("note") or "")[:1000], cid)); con.commit()
                return company_json(con, company(con, cid))
            if sub == "status" and method == "POST":       # pause / unpause the whole company (e.g. unpaid)
                st = body.get("status"); note = str(body.get("note", ""))[:200]
                if st not in ("active", "suspended", "canceled"): raise ApiError(400, "bad status")
                con.execute("UPDATE companies SET status=?, note=?, paused_at=? WHERE id=?", (st, note, iso(now()) if st == "suspended" else None, cid))
                for m in co_members(con, cid):
                    if st == "active" and m["status"] == "suspended" and not (m["note"] or "").startswith(("unpaid", "company")): continue   # keep robocall/admin pauses
                    con.execute("UPDATE customers SET status=?, note=? WHERE sip_user=?", (st, ("company " + note) if st != "active" else None, m["sip_user"]))
                con.commit(); write_pjsip(con)
                return company_json(con, company(con, cid))
            if sub == "greeting" and len(p) == 4 and p[3] in ("main", "closed"):
                kind = p[3]
                if method == "GET":
                    try: return ("raw", open(greet_file(cid, kind) + ".wav", "rb").read(), "audio/wav")
                    except OSError: raise ApiError(404, "no greeting yet")
                if method == "POST" and body.get("audio_b64"):          # the owner's own recording / file
                    import base64 as b64
                    data = b64.b64decode(body["audio_b64"])[:8_000_000]
                    if len(data) < 2000: raise ApiError(400, "recording too short")
                    src = greet_file(cid, kind) + ".upload"
                    os.makedirs(os.path.dirname(src), exist_ok=True)
                    open(src, "wb").write(data)
                    try:
                        if not to_8k(src, greet_file(cid, kind)): raise ApiError(400, "could not read that audio file")
                    finally:
                        try: os.remove(src)
                        except OSError: pass
                    con.execute(f"UPDATE companies SET rec_{kind}=1 WHERE id=?", (cid,)); con.commit()
                    return company_json(con, company(con, cid))
                if method == "POST" and body.get("use_voice"):          # back to a spoken (Piper) greeting
                    con.execute(f"UPDATE companies SET rec_{kind}=0 WHERE id=?", (cid,)); co = company(con, cid)
                    if kind == "main":
                        ivr = json.loads(co["ivr_json"] or "{}"); save_greeting(con, co, "main", co["greeting"] or default_greeting(co, ivr), body.get("lang", "en"))
                    else:
                        save_greeting(con, co, "closed", f"Thank you for calling {co['name']}. We are closed right now. Please leave a message after the tone and we will call you back.", body.get("lang", "en"))
                    con.commit()
                    return company_json(con, company(con, cid))
                raise ApiError(400, "bad request")
            if sub == "parked" and method == "GET": return {"parked": parked_calls(con, cid)}
            if sub == "holdq" and method == "GET": return {"holdq": holdq_list(con, cid)}
            if sub == "recording" and method == "GET":     # owner: listen to a kept call recording (?id=call id &n=part)
                r = con.execute("SELECT audio FROM call_insights WHERE call_id=? AND company_id=?", (int(q.get("id") or 0), cid)).fetchone()
                parts = [a for a in ((r["audio"] if r else "") or "").split(",") if a]
                n = int(q.get("n") or 0) if str(q.get("n") or "0").isdigit() else 0
                if n >= len(parts) or not os.path.exists(os.path.join(KEEP_DIR(), parts[n])): raise ApiError(404, "recording deleted")
                return ("raw", open(os.path.join(KEEP_DIR(), parts[n]), "rb").read(), "audio/mpeg")
            if sub == "insights" and method == "GET":      # owner's Insights page: call numbers + AI summaries of recorded calls
                return insights_json(con, company(con, cid), int(q.get("days") or 7) if str(q.get("days") or "7").isdigit() else 7)
            if sub == "holdq_move" and method == "POST":   # owner moves a waiting caller to another person or department (rings them as soon as they're free)
                hid = int(body.get("id") or 0); to = str(body.get("to") or "").strip().upper()
                w = con.execute("SELECT * FROM hold_wait WHERE id=? AND co=? AND state='wait'", (hid, cid)).fetchone()
                if not w: raise ApiError(404, "that caller is no longer waiting")
                if re.fullmatch(r"D\d{1,6}", to):
                    if not con.execute("SELECT 1 FROM departments WHERE id=? AND company_id=?", (int(to[1:]), cid)).fetchone(): raise ApiError(404, "no such department")
                    tgt = f"d:{int(to[1:])}"
                    people = hq_users(con, co, tgt)
                elif re.fullmatch(r"[1-8]\d\d", to):
                    m = con.execute("SELECT sip_user FROM customers WHERE company_id=? AND ext=? AND status='active'", (cid, to)).fetchone()
                    if not m: raise ApiError(404, "no such extension")
                    tgt = "u:" + m["sip_user"]; people = [m["sip_user"]]
                else: raise ApiError(400, "pick a person or department")
                if not people: raise ApiError(400, "nobody is in that department")
                con.execute("UPDATE hold_wait SET tgt=?, users=? WHERE id=?", (tgt, ",".join(people), hid))
                event(con, co["main_user"] or "", "hold_move", f"{w['tgt']} -> {tgt} {w['caller'] or ''} by {str(body.get('by') or '')[:80]}"); con.commit()
                return {"ok": True, "holdq": holdq_list(con, cid)}
            if sub == "departments" and method == "GET": return {"departments": dept_list(con, cid)}
            if sub == "departments" and method == "POST":  # create / rename / set members / delete a department
                did_ = int(body.get("id") or 0)
                if body.get("delete") and did_:
                    if con.execute("SELECT 1 FROM departments WHERE id=? AND company_id=? AND did IS NOT NULL", (did_, cid)).fetchone():
                        dept_number(con, co, did_, "")              # its direct number goes back to the pool
                    con.execute("DELETE FROM departments WHERE id=? AND company_id=?", (did_, cid))
                else:
                    name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip()[:40]
                    if not name: raise ApiError(400, "department name required")
                    valid = {m["ext"] for m in co_members(con, cid)}
                    exts = [str(e) for e in (body.get("exts") or []) if str(e) in valid]
                    if con.execute("SELECT 1 FROM departments WHERE company_id=? AND lower(name)=lower(?) AND id<>?", (cid, name, did_)).fetchone():
                        raise ApiError(409, "there is already a department with that name")
                    if did_:
                        if not con.execute("SELECT 1 FROM departments WHERE id=? AND company_id=?", (did_, cid)).fetchone(): raise ApiError(404, "no such department")
                        con.execute("UPDATE departments SET name=?, exts=? WHERE id=?", (name, json.dumps(exts), did_))
                    else:
                        con.execute("INSERT INTO departments (company_id, name, exts, created_at) VALUES (?,?,?,?)", (cid, name, json.dumps(exts), iso(now())))
                event(con, co["main_user"] or "", "dept_set", str(body.get("name") or did_)[:60]); con.commit()
                return {"departments": dept_list(con, cid)}
            if sub == "board" and method == "GET":         # the office app's live board: everyone's state + departments
                _cs = carrier_status(con)
                team = team_json(con, co)
                for d in (dl := dept_list(con, cid)):
                    st = {t["ext"]: t["state"] for t in team}
                    d["free"] = sum(1 for e in d["exts"] if st.get(e) == "available"); d["busy"] = sum(1 for e in d["exts"] if st.get(e) == "busy")
                    d["waiting"] = con.execute("SELECT COUNT(*) FROM hold_wait WHERE co=? AND state='wait' AND tgt=?", (cid, f"d:{d['id']}")).fetchone()[0]
                outage = []
                for cn, cs in _cs.items():                  # a carrier outage that touches this company's numbers → banner in Office
                    if (cs or {}).get("state") != "down": continue
                    nums = [r["phone_id"] for r in con.execute("SELECT c.phone_id FROM customers c WHERE c.company_id=? AND c.did<>'' "
                                                                "UNION SELECT d.phone_id FROM departments d WHERE d.company_id=? AND d.did<>''", (cid, cid))]
                    if any(x and carrier_of(x) == cn for x in nums): outage.append({"carrier": cn, "since": cs.get("since", "")})
                return {"team": team, "departments": dl, "at": iso(now()), "outage": outage, "holdq": holdq_list(con, cid)}
            if sub == "calls" and method == "GET":         # company call history (who answered, for which department)
                ms = co_members(con, cid); names = {m["sip_user"]: {"name": m["display_name"] or "", "ext": m["ext"] or ""} for m in ms}
                users = list(names) or [""]
                lim = max(1, min(500, int(q.get("limit") or 100)))
                where = "(sip_user IN (%s) OR answered_by IN (%s))" % (",".join("?" * len(users)), ",".join("?" * len(users)))
                args_ = users + users
                if q.get("user"): where += " AND (sip_user=? OR answered_by=?)"; args_ += [q["user"], q["user"]]
                if q.get("before"): where += " AND id<?"; args_.append(int(q["before"]))
                rows = con.execute(f"SELECT id, sip_user, direction, peer, started_at, billsec, result, answered_by, dept, cid_used FROM calls WHERE {where} ORDER BY id DESC LIMIT {lim}", args_).fetchall()
                out = []
                for r in rows:
                    d = dict(r); d["line"] = names.get(r["sip_user"], {}); d["answered"] = names.get(r["answered_by"] or "", {}) if r["answered_by"] else None
                    d.pop("sip_user", None); d.pop("answered_by", None); out.append(d)
                return {"calls": out}
            if sub == "moh":                               # the company's own hold music
                if method == "GET": return {"moh": [f[:-4] for f in moh_files(cid)]}
                if method == "POST" and body.get("delete"):
                    nm = re.sub(r"[^A-Za-z0-9 _.-]", "", str(body["delete"]))[:60]
                    try: os.remove(os.path.join(moh_dir(cid), nm + ".wav"))
                    except OSError: pass
                    write_moh(con); write_pjsip(con)
                    return {"moh": [f[:-4] for f in moh_files(cid)]}
                if method == "POST" and body.get("audio_b64"):
                    import base64 as b64
                    if len(moh_files(cid)) >= 20: raise ApiError(400, "up to 20 songs — delete one first")
                    data = b64.b64decode(body["audio_b64"])[:25_000_000]
                    if len(data) < 5000: raise ApiError(400, "that file is too small to be a song")
                    nm = re.sub(r"[^A-Za-z0-9 _.-]", "", os.path.splitext(str(body.get("name") or "song"))[0]).strip()[:60] or "song"
                    os.makedirs(moh_dir(cid), exist_ok=True)
                    src = os.path.join(moh_dir(cid), ".upload"); open(src, "wb").write(data)
                    try:
                        if not to_8k(src, os.path.join(moh_dir(cid), nm), max_secs=900): raise ApiError(400, "could not read that audio file (use MP3, WAV or M4A)")
                    finally:
                        try: os.remove(src)
                        except OSError: pass
                    write_moh(con); write_pjsip(con)
                    return {"moh": [f[:-4] for f in moh_files(cid)]}
                raise ApiError(400, "bad request")
            if sub == "renew" and method == "POST":        # monthly payment received: fresh pool
                con.execute("UPDATE companies SET period_anchor=? WHERE id=?", (now().date().isoformat(), cid)); con.commit()
                return company_json(con, company(con, cid))
            raise ApiError(404, "not found")
        # ---------------- voicemail ----------------
        if p and p[0] == "voicemails" and len(p) >= 2 and p[1].isdigit():
            v = con.execute("SELECT * FROM voicemails WHERE id=?", (int(p[1]),)).fetchone()
            if not v: raise ApiError(404, "no such voicemail")
            if len(p) == 3 and p[2] == "audio" and method == "GET":
                try: return ("raw", open(v["file"], "rb").read(), "audio/wav")
                except OSError: raise ApiError(404, "audio gone")
            if len(p) == 3 and p[2] == "heard" and method == "POST":
                con.execute("UPDATE voicemails SET heard=1 WHERE id=?", (v["id"],)); con.commit(); return {"ok": True}
            if len(p) == 3 and p[2] == "delete" and method == "POST":
                try: os.remove(v["file"])
                except OSError: pass
                con.execute("DELETE FROM voicemails WHERE id=?", (v["id"],)); con.commit(); return {"ok": True}
            return {k: v[k] for k in v.keys() if k != "file"}
        if len(p) == 2 and p[0] == "media" and method == "GET":    # a text's picture, for the website (signed-in person checked there)
            if not MMS_NAME.fullmatch(p[1]) or not os.path.isfile(os.path.join(mms_dir(), p[1])): raise ApiError(404, "not found")
            with open(os.path.join(mms_dir(), p[1]), "rb") as f: b = f.read()
            ext = p[1].rsplit(".", 1)[-1]
            return ("raw", b, next((k for k, v in MMS_EXT.items() if v == ext), "application/octet-stream"))
        if p == ["alerts"]:
            return {"events": [dict(r) for r in con.execute("SELECT * FROM events WHERE kind IN ('auto_suspend','blocked_out','blocked_in','unknown_in','text_unknown','e911_failed','release_failed','released','guard_trip','guard_set','low_balance','line_flood','heavy_use') ORDER BY id DESC LIMIT 200")]}
        if len(p) >= 2 and p[0] == "customers":
            c = con.execute("SELECT * FROM customers WHERE sip_user=?", (p[1],)).fetchone()
            if not c: raise ApiError(404, "no such customer")
            u = c["sip_user"]; sub = p[2] if len(p) > 2 else ""
            if sub == "" and method == "GET":
                d = cust_json(con, c)
                d["recent_calls"] = [dict(r) for r in con.execute("SELECT direction, peer, started_at, billsec, minutes, result, q_mos, q_jitter, q_loss, q_rtt, q_dev FROM calls WHERE sip_user=? ORDER BY id DESC LIMIT 50", (u,))]
                d["texts"] = [dict(r) for r in con.execute("SELECT id, peer, body, received_at FROM texts WHERE sip_user=? AND COALESCE(direction,'in')='in' ORDER BY id DESC LIMIT 50", (u,))]
                d["sms"] = sms_json(con, c)
                d["voicemails"] = [dict(r) for r in con.execute("SELECT id, caller, secs, created_at, heard FROM voicemails WHERE sip_user=? ORDER BY id DESC LIMIT 50", (u,))]
                co = co_of(con, c)
                if co: d["company"] = {"id": co["id"], "name": co["name"], "owner": co["owner_email"] == c["email"], "ext": c["ext"], "main_did": co_main_did(con, co)}
                return d
            if sub == "sms" and method == "GET": return sms_json(con, c)
            if sub == "threads" and method == "GET": return dict(sms_json(con, c), threads=sms_threads(con, c))
            if sub == "thread" and method == "GET": return sms_thread(con, c, q.get("did", ""), q.get("peer", ""), int(digits(q.get("before", "")) or 0))
            if sub == "thread" and len(p) == 4 and p[3] == "read" and method == "POST":
                boxes = {d: x for d, x, _ in sms_boxes(con, c)}; did = digits(str(body.get("did") or ""))
                if did in boxes:
                    con.execute("UPDATE texts SET seen=1 WHERE sip_user=? AND did=? AND peer=? AND COALESCE(seen,0)=0", (boxes[did], did, digits(str(body.get("peer") or ""))))
                    con.commit()
                return {"ok": True}
            if sub == "texts" and method == "POST":
                return sms_send(con, c, str(body.get("from") or ""), str(body.get("to") or ""), str(body.get("body") or ""), body.get("media") or [], str(body.get("by") or ""))
            if sub == "did2" and method == "POST":             # add a second number in another country (paid add-on, checked by the website)
                cc = str(body.get("country") or "").upper()
                if cc not in (C.get("intl") or {}): raise ApiError(400, "country not offered")
                if c["did2"]:
                    if (c["did2_cc"] or "") == cc: return dict(cust_json(con, c), already=True)
                    raise ApiError(409, "this line already has a second number")
                want = digits(body.get("phone_number"))
                taken = {r[0] for r in con.execute("SELECT did2 FROM customers WHERE did2 IS NOT NULL UNION SELECT did2_pending FROM customers WHERE did2_pending IS NOT NULL AND sip_user<>?", (u,))}
                try: num, pid = telnyx_buy_intl(cc, want, digits(body.get("ndc")), taken)
                except IntlPending as ip:
                    con.execute("UPDATE customers SET did2_pending=?, did2_cc=? WHERE sip_user=?", (ip.num, cc, u))
                    event(con, u, "did2_pending", f"{cc} {ip.num} waiting for Telnyx approval"); con.commit()
                    c = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
                    return dict(cust_json(con, c), pending=True, did2_pending=ip.num)
                con.execute("UPDATE customers SET did2=?, phone_id2=?, did2_cc=?, did2_pending=NULL WHERE sip_user=?", (num, pid, cc, u))
                event(con, u, "did2", f"{cc} {num}" + (" (picked)" if num == want else f" (wanted {want or 'any'})")); con.commit()
                c = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
                return dict(cust_json(con, c), picked=(num == want))
            if sub == "did2" and method == "DELETE":
                ok = drop_did2(con, c, str(body.get("why") or "removed")[:60] if body else "removed"); con.commit()
                return {"ok": ok}
            if sub == "location" and method == "POST":         # the app's live location during a 911 / 933 call
                try: lat, lon = float(body.get("lat")), float(body.get("lon"))
                except (TypeError, ValueError): raise ApiError(400, "lat and lon required")
                if not (-90 <= lat <= 90 and -180 <= lon <= 180): raise ApiError(400, "bad coordinates")
                try: acc = max(0.0, min(100000.0, float(body.get("acc") or 0)))
                except (TypeError, ValueError): acc = 0.0
                addr = str(body.get("address") or "")[:200]
                con.execute("INSERT OR REPLACE INTO geo911 (sip_user, lat, lon, acc, address, at) VALUES (?,?,?,?,?,?)", (u, lat, lon, acc, addr, time.time()))
                g = con.execute("SELECT * FROM geo911 WHERE sip_user=?", (u,)).fetchone()
                ev = con.execute("SELECT ts FROM events WHERE sip_user=? AND kind='e911_call' ORDER BY id DESC LIMIT 1", (u,)).fetchone()
                late = bool(ev and ev["ts"] and ev["ts"] >= iso(now() - dt.timedelta(minutes=10)))
                if late and body.get("final"):            # the location came in after the call started: send it to the company and us as well
                    co = co_of(con, c)
                    notify_detached("e911_loc", {"sip_user": u, "email": c["email"], "ext": c["ext"] or "", "name": c["display_name"] or "",
                                                 "company": co["name"] if co else "", "owner_email": co["owner_email"] if co else "", "gps": geo_text(g)})
                event(con, u, "e911_location", geo_text(g)[:300]); con.commit()
                reg = c
                if not c["did"]:
                    co = co_of(con, c)
                    if co: reg = con.execute("SELECT * FROM customers WHERE sip_user=?", (co["main_user"],)).fetchone() or c
                ra = {}
                try: ra = json.loads(reg["e911_json"] or "{}")
                except Exception: pass
                return {"ok": True, "registered": ", ".join(x for x in (ra.get("street"), ra.get("unit"), ra.get("city"), ra.get("state"), ra.get("zip")) if x)}
            if sub == "desk":                                    # desk phone login + automatic setup
                if method == "POST":
                    on = bool(body.get("on", True))
                    brand = str(body.get("brand") or c["desk_brand"] or "")
                    if brand not in ("", "yealink", "grandstream", "mitel", "other"): raise ApiError(400, "unknown brand")
                    mac = mac_norm(body.get("mac")) if "mac" in body else (c["desk_mac"] or "")
                    if mac and len(mac) != 12: raise ApiError(400, "the MAC address has 12 letters/digits, e.g. 80:5E:C0:12:34:56")
                    if mac and con.execute("SELECT 1 FROM customers WHERE desk_mac=? AND sip_user<>?", (mac, u)).fetchone(): raise ApiError(409, "that phone is already set up on another extension")
                    pw = (c["desk_pass"] if c["desk_pass"] and not body.get("new_password") else secrets.token_urlsafe(15).replace("-", "x").replace("_", "y")) if on else None
                    con.execute("UPDATE customers SET desk_pass=?, desk_brand=?, desk_mac=? WHERE sip_user=?", (pw, brand if on else None, mac if on else None, u))
                    co = co_of(con, c)
                    if co and not co["prov_token"]: con.execute("UPDATE companies SET prov_token=? WHERE id=?", (secrets.token_urlsafe(12), co["id"]))
                    event(con, u, "desk", "on" if on else "off"); con.commit(); write_pjsip(con)
                    c = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
                co = co_of(con, c)
                ext_file = {"yealink": "{mac}.cfg", "grandstream": "cfg{mac}.xml", "mitel": "{mac}.cfg"}.get(c["desk_brand"] or "", "")
                return {"on": bool(c["desk_pass"]), "server": C["sip_domain"], "username": u + "-desk", "password": c["desk_pass"] or "",
                        "ports": {"udp": 5060, "tcp": 5060, "tls": 5061}, "brand": c["desk_brand"] or "", "mac": c["desk_mac"] or "",
                        "prov_url": f"https://{C['sip_domain']}/prov/{co['prov_token']}/" if co and co["prov_token"] else "", "prov_file": ext_file,
                        "registered": bool(ast_rx(f"pjsip show aor {u}-desk").count("Contact:  " + u + "-desk/")) if c["desk_pass"] else False}
            if sub == "fax" and method == "POST":              # send a PDF as a fax from the company number
                import base64 as _b64
                try: pdf = _b64.b64decode(str(body.get("pdf_b64") or ""), validate=False)
                except Exception: raise ApiError(400, "The file could not be read.")
                try: cover = _b64.b64decode(str(body.get("cover_b64") or ""), validate=False)
                except Exception: cover = b""
                return fax_send(con, c, str(body.get("to") or ""), pdf, str(body.get("name") or ""), cover)
            if sub == "faxes" and method == "GET":
                co = co_of(con, c)
                nums = [k for k, v in fax_numbers(con).items() if co and v == co["id"]]
                return {"faxes": fax_list(con, c), "fax_number": nums[0] if nums else ""}
            if sub == "fax_pdf" and method == "GET":           # a sent or received fax, as the PDF
                r, fp = fax_row(con, c, q.get("id") or "")
                with open(fp, "rb") as f: return ("raw", f.read(), "application/pdf")
            if sub == "fax_page" and method == "GET":          # one page of a fax, as a picture (for viewing in the Office)
                r, fp = fax_row(con, c, q.get("id") or "")
                n = int(q.get("p")) if str(q.get("p") or "").isdigit() else 1
                return ("raw", fax_page_png(fp, max(1, min(n, 300))), "image/png")
            if sub == "qb" and method == "GET":                # Quarterback notes: this person's open follow-ups from AI call summaries (?all=1: the whole team, for the owner)
                co = co_of(con, c)
                if not co: return {"notes": []}
                names = {r["sip_user"]: r["display_name"] or r["sip_user"] for r in con.execute("SELECT sip_user, display_name FROM customers WHERE company_id=?", (co["id"],))}
                since = iso(now() - dt.timedelta(days=int(q.get("days") or 14) if str(q.get("days") or "14").isdigit() else 14))
                rows = con.execute("""SELECT call_id, started_at, direction, caller, caller_name, line, answered_by, order_no, summary, follow_note FROM call_insights
                                      WHERE company_id=? AND follow_up=1 AND (fu_done_at IS NULL OR fu_done_at='') AND started_at>=? ORDER BY started_at""", (co["id"], since)).fetchall()
                out = []
                for r in rows:
                    who = r["answered_by"] or r["line"]
                    if q.get("all") != "1" and who != u: continue
                    out.append({"id": r["call_id"], "at": r["started_at"], "dir": r["direction"] or "in", "phone": r["caller"], "name": r["caller_name"] or "",
                                "who": names.get(who, ""), "order": r["order_no"] or "", "summary": r["summary"] or "", "todo": r["follow_note"] or ""})
                return {"notes": out}
            if sub == "mycalls" and method == "GET":            # My calls: this person's own calls with summary, key points and transcript (desk phone, Office and the cell app)
                co = co_of(con, c)
                if not co: return {"calls": []}
                days = int(q.get("days")) if str(q.get("days") or "").isdigit() else 1
                since = iso(now() - dt.timedelta(days=max(1, min(days, 14))))
                rows = con.execute("""SELECT call_id, started_at, direction, caller, caller_name, secs, summary, highlights, follow_up, follow_note, fu_done_at, order_no, mood, transcript
                                      FROM call_insights WHERE company_id=? AND started_at>=? AND (answered_by=? OR ((answered_by IS NULL OR answered_by='') AND line=?))
                                      ORDER BY started_at DESC LIMIT 150""", (co["id"], since, u, u)).fetchall()
                out = []
                for r in rows:
                    try: hl = json.loads(r["highlights"] or "[]")
                    except ValueError: hl = []
                    out.append({"id": r["call_id"], "at": r["started_at"], "dir": r["direction"] or "in", "phone": r["caller"], "name": r["caller_name"] or "",
                                "secs": r["secs"] or 0, "summary": r["summary"] or "", "points": hl if isinstance(hl, list) else [], "order": r["order_no"] or "",
                                "mood": r["mood"] or "neutral", "todo": (r["follow_note"] or "") if r["follow_up"] and not r["fu_done_at"] else "",
                                "transcript": (r["transcript"] or "")[:20000]})
                return {"calls": out}
            if sub == "qb_done" and method == "POST":           # mark a follow-up done (or undo)
                co = co_of(con, c)
                r = con.execute("SELECT * FROM call_insights WHERE call_id=? AND company_id=?", (int(body.get("id") or 0), co["id"] if co else -1)).fetchone()
                if not r: raise ApiError(404, "not found")
                if not body.get("all") and (r["answered_by"] or r["line"]) != u: raise ApiError(403, "not your follow-up")
                undo = bool(body.get("undo"))
                con.execute("UPDATE call_insights SET fu_done_at=?, fu_done_by=? WHERE call_id=?", (None if undo else iso(now()), None if undo else str(body.get("by") or u)[:80], r["call_id"]))
                con.commit(); return {"ok": True}
            if sub == "team" and method == "GET":              # the company's extensions and who is free right now
                co = co_of(con, c)
                return {"team": team_json(con, co, u) if co else []}
            if sub == "forward" and method == "POST":         # call forwarding + do not disturb
                if body.get("dnd_only"):                        # just do not disturb on/off — forwarding stays exactly as it is
                    con.execute("UPDATE customers SET dnd=? WHERE sip_user=?", (1 if body.get("dnd") else 0, u))
                    event(con, u, "dnd_set", ("on" if body.get("dnd") else "off") + (f" by {str(body.get('by'))[:80]}" if body.get("by") else "")); con.commit()
                    c = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
                    return cust_json(con, c)
                mode = str(body.get("mode") or ""); to = digits(str(body.get("to") or ""))
                rawto = str(body.get("to") or "").strip().upper()
                if mode not in ("", "always", "busy", "noanswer", "busy_noanswer"): raise ApiError(400, "bad mode")
                co = co_of(con, c)
                if mode and co and re.fullmatch(r"D\d{1,6}", rawto):   # forward to a department of the same company
                    if not con.execute("SELECT 1 FROM departments WHERE id=? AND company_id=?", (int(rawto[1:]), co["id"])).fetchone(): raise ApiError(400, "no such department")
                    to = rawto
                elif mode:
                    if co and re.fullmatch(r"[1-8]\d\d", to):
                        if to == (c["ext"] or ""): raise ApiError(400, "can't forward to yourself")
                        if not con.execute("SELECT 1 FROM customers WHERE company_id=? AND ext=? AND status='active'", (co["id"], to)).fetchone(): raise ApiError(400, "no such extension")
                    else:
                        to = parse_nanp(to)
                        if not to: raise ApiError(400, "enter a US or Canada number")
                        if to == (c["did"] or ""): raise ApiError(400, "can't forward to the same number")
                        if con.execute("SELECT 1 FROM customers WHERE did=?", (to,)).fetchone() or to == digits(C["company_did"] or ""):
                            raise ApiError(400, "that's a GlobaleSIM number — forward to its extension instead")
                con.execute("UPDATE customers SET fwd_mode=?, fwd_to=?, dnd=? WHERE sip_user=?", (mode, to if mode else (c["fwd_to"] or ""), 1 if body.get("dnd") else 0, u))
                event(con, u, "forward_set", f"{mode or 'off'} {to} dnd={1 if body.get('dnd') else 0}"); con.commit()
                c = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
                return cust_json(con, c)
            if sub == "push" and method == "POST":             # iPhone app: where to send "incoming call" notifications
                tk = str(body.get("token") or "").lower()
                if not re.fullmatch(r"[0-9a-f]{64,200}", tk): raise ApiError(400, "bad token")
                con.execute("UPDATE customers SET push_token=NULL WHERE push_token=? AND sip_user<>?", (tk, u))   # phone moved to another line
                con.execute("UPDATE customers SET push_token=?, push_platform=?, push_at=? WHERE sip_user=?",
                            (tk, str(body.get("platform") or "ios")[:10], iso(now()), u))
                con.commit(); return {"ok": True}
            if sub == "signout" and method == "POST":        # admin: sign this line out on every phone and computer (new SIP password)
                con.execute("UPDATE customers SET sip_pass=?, web_pass=NULL, web_exp=NULL, push_token=NULL WHERE sip_user=?",
                            (secrets.token_urlsafe(18), u))
                event(con, u, "signout_all", "new SIP password; app, desk phone and browser must sign in again"); con.commit(); write_pjsip(con)
                return {"ok": True}
            if sub == "push" and method == "DELETE":
                con.execute("UPDATE customers SET push_token=NULL WHERE sip_user=?", (u,)); con.commit(); return {"ok": True}
            if sub == "webcreds" and method == "GET":         # computer browser login (website checked the owner)
                if c["status"] != "active": raise ApiError(403, "line not active")
                if not c["web_pass"] or not c["web_exp"] or c["web_exp"] < iso(now() + dt.timedelta(hours=2)):
                    con.execute("UPDATE customers SET web_pass=?, web_exp=? WHERE sip_user=?", (secrets.token_urlsafe(18), iso(now() + dt.timedelta(hours=24)), u))
                    con.commit(); write_pjsip(con)
                    c = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
                return {"sip_user": u + "-web", "sip_pass": c["web_pass"], "domain": C["sip_domain"], "wss": f"wss://{C['sip_domain']}/ws", "expires": c["web_exp"]}
            if sub == "credentials" and method == "GET":     # for the app, after the website verified the signed-in owner
                return {"sip_user": u, "sip_pass": c["sip_pass"], "sip_server": C["sip_domain"], "did": c["did"]}
            if sub == "number" and method == "POST":           # admin: give this line a number (pool first, else buy) + 911; change=true swaps it
                old = dict(c) if c["did"] else None
                if old and not body.get("change"): raise ApiError(409, "this line already has a number")
                a911 = body.get("e911") or {}
                if not a911.get("street") and c["e911_json"]: a911 = json.loads(c["e911_json"])     # keep the address on file
                if not a911.get("street") and c["company_id"]:          # an extension's direct number: the company's 911 address
                    cm = con.execute("SELECT e911_json FROM customers WHERE sip_user=(SELECT main_user FROM companies WHERE id=?)", (c["company_id"],)).fetchone()
                    if cm and cm["e911_json"]: a911 = json.loads(cm["e911_json"])
                if old:
                    want = digits(body.get("phone_number")); want = ("1" + want) if len(want) == 10 else want
                    if want and want == old["did"]: raise ApiError(400, "that is already this line's number")
                    con.execute("UPDATE customers SET did=NULL, e911=0, e911_address_id=NULL WHERE sip_user=?", (u,))
                try:
                    buy_for(con, u, body.get("phone_number"), body.get("area_code"), a911)
                except ApiError:
                    if old: con.execute("UPDATE customers SET did=?, e911=?, e911_address_id=? WHERE sip_user=?", (old["did"], old["e911"], old["e911_address_id"], u))
                    raise
                if old: to_pool(con, old, "number changed")        # old number (and its 911) off the line, into the pool
                if old and old.get("backup_to"):                    # the backup number follows the line to its new number
                    n = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
                    try:
                        if n["phone_id"]: telnyx_backup(n["phone_id"], old["backup_to"]); con.execute("UPDATE customers SET backup_to=? WHERE sip_user=?", (old["backup_to"], u))
                    except ApiError as e: event(con, u, "backup_failed", e.msg[:150])
                con.commit(); write_pjsip(con)
            elif sub == "plan" and method == "POST":           # new/renewed paid month
                plan = body.get("plan", c["plan"])
                if plan not in C["plans"]: raise ApiError(400, "unknown plan")
                # renewal paid: fresh minutes; a line paused for non-payment comes back on (admin/robocall pauses stay)
                con.execute("UPDATE customers SET plan=?, period_anchor=?, status=CASE WHEN status='suspended' AND note LIKE 'unpaid%' THEN 'active' ELSE status END, "
                            "paused_at=CASE WHEN status='suspended' AND note LIKE 'unpaid%' THEN NULL ELSE paused_at END, "
                            "note=CASE WHEN status='suspended' AND note LIKE 'unpaid%' THEN NULL ELSE note END WHERE sip_user=?", (plan, now().date().isoformat(), u))
                event(con, u, "plan", plan); con.commit(); write_pjsip(con)
            elif sub == "topup" and method == "POST":
                mins = int(body.get("minutes", C["topup_minutes"])); tref = str(body.get("ref", ""))[:80]
                if tref and con.execute("SELECT 1 FROM topups WHERE ref=?", (tref,)).fetchone(): return cust_json(con, c)
                if not 0 < mins <= 5000: raise ApiError(400, "bad minutes")
                con.execute("INSERT INTO topups (sip_user, minutes, period_start, created_at, ref) VALUES (?,?,?,?,?)",
                            (u, mins, usage(con, c)["period_start"], iso(now()), str(body.get("ref", ""))[:80]))
                event(con, u, "topup", str(mins))
            elif sub == "billing" and method == "POST":        # admin: how this line pays — paypal | invoice | free
                bm = str(body.get("billing") or "")
                if bm not in ("paypal", "invoice", "free"): raise ApiError(400, "billing must be paypal, invoice or free")
                con.execute("UPDATE customers SET billing=? WHERE sip_user=?", (bm, u)); event(con, u, "billing", bm)
            elif sub == "backup" and method == "POST":         # backup number: where calls go if our voice server is down
                to = digits(str(body.get("to") or ""))
                if to:
                    to = parse_nanp(to)
                    if not to: raise ApiError(400, "enter a US or Canada number")
                    if to == (c["did"] or ""): raise ApiError(400, "the backup number must be a different phone")
                    if con.execute("SELECT 1 FROM customers WHERE did=? AND status<>'canceled'", (to,)).fetchone() or to == digits(C["company_did"] or ""):
                        raise ApiError(400, "use a phone outside GlobaleSIM, like a cell phone (a GlobaleSIM number would be down too)")
                if not c["did"]: raise ApiError(400, "this line has no phone number yet")
                if not c["phone_id"]:
                    pid = telnyx_phone_id(c["did"])
                    if not pid: raise ApiError(404, f"number {c['did']} was not found in your Telnyx account")
                    con.execute("UPDATE customers SET phone_id=?, number_id=COALESCE(number_id, ?) WHERE sip_user=?", (pid, pid, u))
                    c = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
                telnyx_backup(c["phone_id"], to)
                con.execute("UPDATE customers SET backup_to=? WHERE sip_user=?", (to or None, u)); event(con, u, "backup_set", to or "off")
            elif sub == "e911" and method == "POST":           # admin / customer: (re)register the 911 address of this line's number
                a = body.get("e911") or {}
                if not a.get("street") or not a.get("zip") or not a.get("city"): raise ApiError(400, "needs a full address (street, city, state, ZIP)")
                if not c["did"]: raise ApiError(400, "this line has no phone number yet")
                if not c["phone_id"]:                          # number added by hand / adopted: find its Telnyx id from the number
                    pid = telnyx_phone_id(c["did"])
                    if not pid: raise ApiError(404, f"number {c['did']} was not found in your Telnyx account")
                    con.execute("UPDATE customers SET phone_id=?, number_id=COALESCE(number_id, ?) WHERE sip_user=?", (pid, pid, u))
                    c = con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone()
                aid = telnyx_e911(c["phone_id"], a)
                con.execute("UPDATE customers SET e911=1, e911_address_id=?, e911_json=? WHERE sip_user=?", (aid, json.dumps(a), u)); event(con, u, "e911", "address set by admin")
            elif sub == "email" and method == "POST":          # admin: change the sign-in email of a line (owner email too, if it runs a company)
                em = str(body.get("email") or "").strip().lower()
                if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", em): raise ApiError(400, "enter a valid email")
                if em != c["email"] and con.execute("SELECT 1 FROM customers WHERE email=? AND status<>'canceled' AND sip_user<>?", (em, u)).fetchone():
                    raise ApiError(409, "another active line already uses that email")
                con.execute("UPDATE customers SET email=? WHERE sip_user=?", (em, u))
                con.execute("UPDATE companies SET owner_email=? WHERE main_user=?", (em, u))
                event(con, u, "email", f"{c['email']} -> {em}")
            elif sub == "note" and method == "POST":
                con.execute("UPDATE customers SET admin_note=? WHERE sip_user=?", (str(body.get("note") or "")[:1000], u))
            elif sub == "release" and method == "POST":
                release_number(con, c, str(body.get("note", "released by admin"))[:200]); con.commit(); write_pjsip(con)
            elif sub == "status" and method == "POST":
                st = body.get("status")
                if st not in ("active", "suspended", "canceled"): raise ApiError(400, "bad status")
                con.execute("UPDATE customers SET status=?, note=?, paused_at=? WHERE sip_user=?",
                            (st, str(body.get("note", ""))[:200], iso(now()) if st == "suspended" else None, u))
                event(con, u, "status", st); con.commit(); write_pjsip(con)
            else:
                raise ApiError(404, "not found")
            con.commit()
            return cust_json(con, con.execute("SELECT * FROM customers WHERE sip_user=?", (u,)).fetchone())
    raise ApiError(404, "not found")

class Handler(BaseHTTPRequestHandler):
    server_version = "gsvoice"
    def log_message(self, fmt, *a): sys.stderr.write("api %s %s\n" % (self.address_string(), fmt % a))
    def _go(self, method):
        try:
            if method == "GET" and self.path.startswith("/prov/"):
                parts = self.path.split("?")[0].split("/")
                res = prov_lookup(parts[2], parts[3]) if len(parts) == 4 else None
                body_b = (res[0] if res and res[0] else "not found\n").encode()
                self.send_response(200 if res and res[0] else 404); self.send_header("Content-Type", res[1] if res else "text/plain")
                self.send_header("Content-Length", str(len(body_b))); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body_b)
                return
            if method == "POST" and self.path.startswith("/api/sms/in/"):   # Telnyx webhook (secret in the URL)
                n = int(self.headers.get("Content-Length") or 0); raw = self.rfile.read(min(n, 200000)) if n else b"{}"
                tokp = self.path.rsplit("/", 1)[-1].split("?")[0]
                if C["sms_hook_token"] and hmac.compare_digest(tokp, C["sms_hook_token"]):
                    try:
                        d = (json.loads(raw or b"{}").get("data") or {})
                        if d.get("event_type") == "message.received": sms_in(d.get("payload") or {})
                        elif d.get("event_type") in ("message.sent", "message.finalized"): sms_status(d.get("payload") or {})
                    except Exception as e: sys.stderr.write("sms in %r\n" % e)
                    res, code = {"ok": True}, 200
                else: res, code = {"error": "not found"}, 404
                b = json.dumps(res).encode()
                self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
                return
            if method == "GET" and self.path.startswith("/api/mms/"):        # pictures we send: Telnyx downloads them by their secret name
                name = self.path.split("?")[0].rsplit("/", 1)[-1]; fp = os.path.join(mms_dir(), name)
                if name.startswith("o_") and MMS_NAME.fullmatch(name) and os.path.isfile(fp):
                    with open(fp, "rb") as f: b = f.read()
                    ext = name.rsplit(".", 1)[-1]; ct = next((k for k, v in MMS_EXT.items() if v == ext), "application/octet-stream")
                    self.send_response(200); self.send_header("Content-Type", ct)
                else: b = b"not found"; self.send_response(404); self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(b))); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b)
                return
            if method == "GET" and self.path.startswith("/api/fax/m/"):      # fax PDFs: Telnyx downloads them by their secret name
                name = self.path.split("?")[0].rsplit("/", 1)[-1]; fp = os.path.join(fax_dir(), name)
                if FAX_NAME.fullmatch(name) and os.path.isfile(fp) and time.time() - os.path.getmtime(fp) < 2 * 86400:
                    with open(fp, "rb") as f: b = f.read()
                    self.send_response(200); self.send_header("Content-Type", "application/pdf")
                else: b = b"not found"; self.send_response(404); self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(b))); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b)
                return
            if method == "POST" and self.path.startswith("/api/fax/in/"):    # Telnyx fax status webhook (secret in the URL)
                n = int(self.headers.get("Content-Length") or 0); raw = self.rfile.read(min(n, 200000)) if n else b"{}"
                tokp = self.path.rsplit("/", 1)[-1].split("?")[0]
                ok = bool(C.get("sms_hook_token")) and hmac.compare_digest(tokp, C["sms_hook_token"])
                if ok:
                    try:
                        dd = (json.loads(raw or b"{}").get("data") or {}); p = dd.get("payload") or {}
                        if p.get("fax_id") and str(p.get("direction") or "") == "inbound":
                            if dd.get("event_type") == "fax.received" or str(p.get("status") or "") == "received":
                                threading.Thread(target=fax_receive, args=(p,), daemon=True).start()
                        elif p.get("fax_id"):
                            with db() as con: fax_update(con, p["fax_id"], p)
                    except Exception as e: sys.stderr.write("fax hook %r\n" % e)
                b = json.dumps({"ok": ok}).encode()
                self.send_response(200 if ok else 404); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
                return
            if method == "GET" and self.path.split("?")[0] == "/api/ping":   # outside watchdog (no secret needed)
                res = ping(); code = 200 if res["ok"] else 503
                b = json.dumps(res).encode()
                self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
                return
            tok = self.headers.get("Authorization", "")
            if not C["api_token"] or not hmac.compare_digest(tok, "Bearer " + C["api_token"]): raise ApiError(401, "unauthorized")
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            res, code = api_route(method, u.path, q, body), 200
            if isinstance(res, tuple) and res and res[0] == "raw":
                self.send_response(200); self.send_header("Content-Type", res[2]); self.send_header("Content-Length", str(len(res[1]))); self.end_headers(); self.wfile.write(res[1])
                return
        except ApiError as e: res, code = {"error": e.msg}, e.code
        except (ValueError, KeyError) as e: res, code = {"error": "bad request: " + str(e)}, 400
        except Exception as e: res, code = {"error": "server error"}, 500; sys.stderr.write("api error %r\n" % e)
        b = json.dumps(res, default=str).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self): self._go("GET")
    def do_POST(self): self._go("POST")

def api_main():
    with db() as con:
        write_pjsip(con)
        try: write_moh(con)            # picks up the radio-style hold music after an update
        except Exception as e: print(f"moh: {e}", flush=True)
    threading.Thread(target=sms_retry_loop, daemon=True).start()
    threading.Thread(target=alert_loop, daemon=True).start()
    ThreadingHTTPServer((C["api_listen"], int(C["api_port"])), Handler).serve_forever()

if __name__ == "__main__":
    if sys.argv[1:2] == ["api"]: api_main()
    elif sys.argv[1:2] == ["agi"]: agi_main(sys.argv[2:])
    elif sys.argv[1:2] == ["daily"]: daily_main()
    elif sys.argv[1:2] == ["report"]: report_main()
    elif sys.argv[1:2] == ["eod"]:            # eod [company id] [--dry] — end-of-day email to the owner (cron 6:05 pm Central)
        eod_report(int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else None, "--dry" in sys.argv)
    elif sys.argv[1:2] == ["alert-cell"]:      # alert-cell <10-digit cell> [--test] — who gets a call + text when incoming calls go offline
        with db() as con:
            if len(sys.argv) > 2 and sys.argv[2] != "--test": set_setting(con, "alert_cell", parse_nanp(digits(sys.argv[2])) or ""); con.commit()
            print("Alert cell:", setting(con, "alert_cell") or "(none)")
        if "--test" in sys.argv: owner_page("down"); print("Test call and text sent.")
    elif sys.argv[1:2] == ["fax-number"]:      # fax-number <company id> [number] — list spare numbers / make one the company's fax number
        fax_number_cli(sys.argv[2:])
    elif sys.argv[1:2] == ["sms-setup"]: sms_setup(os.environ.get("GSVOICE_CONF", "/etc/gsvoice/gsvoice.json"))
    elif sys.argv[1:2] == ["sinch-check"]:     # sinch-check [area code] — key works? trunk found? numbers for sale? (buys nothing)
        if not sinch_on(): print("Sinch API is not set up (run the installer and fill in the Sinch questions)"); sys.exit(1)
        try: print("Sinch key OK — trunk id:", sinch_trunk_id())
        except ApiError as e: print("Problem:", e.msg); sys.exit(1)
        ac = sys.argv[2] if len(sys.argv) > 2 else "214"
        try: r = sinch_num("/availableNumbers?" + urllib.parse.urlencode({"regionCode": "US", "type": "LOCAL", "capabilities": "VOICE", "size": "5",
                                                                            "numberPattern.pattern": ac, "numberPattern.searchPattern": "START"}))
        except ApiError as e: print("Number search problem:", e.msg); sys.exit(1)
        ns = [n.get("phoneNumber") for n in r.get("availableNumbers") or []]
        print(f"Numbers for sale in {ac}:", ", ".join(ns) or "none right now")
        print("Prices:", "; ".join(f"{n.get('phoneNumber')} setup {((n.get('setupPrice') or {}).get('amount'))} monthly {((n.get('monthlyPrice') or {}).get('amount'))}" for n in (r.get("availableNumbers") or [])[:2]))
    elif sys.argv[1:2] == ["insights"]:        # insights [--quiet] — recorded calls → transcript + AI summary (cron every 5 min)
        insights_run(quiet="--quiet" in sys.argv)
    elif sys.argv[1:2] == ["carrier-watch"]:   # carrier-watch [--force] — the outage test (cron every 5 min; runs when due, or now with --force)
        print(json.dumps(watch_run(force="--force" in sys.argv)))
    elif sys.argv[1:2] == ["auto-adopt"]:      # auto-adopt [--quiet] — new numbers from the Telnyx portal and the Sinch dashboard -> pool (cron)
        q = "--quiet" in sys.argv
        r = auto_adopt((lambda *a: None) if q else print)
        if not q: print(f"Added: {r['telnyx']} Telnyx, {r['sinch']} Sinch." + ("  Problems: " + "; ".join(r["errors"]) if r["errors"] else ""))
    elif sys.argv[1:2] == ["sinch-adopt"]:     # sinch-adopt [--quiet] — Sinch numbers bought in the dashboard -> our trunk + the pool (cron every 30 min)
        q = "--quiet" in sys.argv
        if not sinch_on():
            if not q: print("Sinch API is not set up (run the installer and fill in the Sinch questions)")
            sys.exit(0 if q else 1)
        try: sinch_adopt(print if not q else (lambda *a: None))
        except ApiError as e:
            if not q: print("Problem:", e.msg); sys.exit(1)
    elif sys.argv[1:2] == ["pushtest"]:        # pushtest [line] — check the Apple push key; with a line: send it a test alert
        if not apns_ready(): print("Apple push is not set up yet (run apns-setup.sh)"); sys.exit(1)
        apns_jwt(); print("Apple push key OK")
        if len(sys.argv) > 2:
            with db() as con: r = con.execute("SELECT push_token, push_platform FROM customers WHERE sip_user=? OR did=? OR email=?", (sys.argv[2],) * 3).fetchone()
            if not r or not r["push_token"]: print("that line has no iPhone signed in yet (open the Phone tab in the iPhone app)"); sys.exit(1)
            st = apns_send_many([(r["push_token"], call_push_payload("", "test", "GlobaleSIM test", "call alerts work ✓"), "test", r["push_platform"] or "ios")])
            print("Apple answered:", list(st.values())[0], "(200 = delivered)")
    elif sys.argv[1:2] == ["regen"]:
        with db() as con: write_pjsip(con)
    else: print(__doc__)
