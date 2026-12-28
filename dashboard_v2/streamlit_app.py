"""Kalachandji's campus sales dashboard, hosted on Streamlit.

The dashboard itself is dashboard.html (charts, prep plan, insights, chat). This app
serves it full screen, connects it to Supabase and controls who sees what:

  * Visitors (no login) see Overview, Sales trends and Menu (items only). Before the page
    is sent, the server removes add-on names and choices, discounts and money detail, and
    merges any uploaded weeks in, so that data never reaches a visitor's browser.
  * Admins log in with ADMIN_PASSWORD and see everything, including add-ons, Prep plan,
    Insights, Money, Data & uploads and Ask AI. Only admins can add weekly files.

Secrets (Streamlit Cloud > app > Settings > Secrets):
    SUPABASE_URL = "https://xxxx.supabase.co"
    SUPABASE_ANON_KEY = "sb_publishable_..."   # anon / publishable key, never the service_role key
    ADMIN_PASSWORD = "a long passphrase"

Run supabase_setup.sql once in Supabase before the first deploy.
This file does not touch the original app.py or its tables.
"""
import base64
import hashlib
import hmac
import json
import re
import time
import urllib.request
from collections import OrderedDict
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

st.set_page_config(page_title="Kalachandji's Campus Sales", page_icon="🍛", layout="wide", initial_sidebar_state="collapsed")

HERE = Path(__file__).parent
SESSION_HOURS = 12
MARKER = '<script type="application/json" id="kc-data">'
# Column order the dashboard uses for uploaded weeks (kc-site.js COLS)
UPLOAD_COLS = ["date", "outlet", "channel", "category", "product", "row_type", "mod_group", "mod_choice", "mod_class", "qty", "units", "unit_price", "gross", "discount", "net"]


# ---------------------------------------------------------------- secrets
def secret(*names):
    """First secret found under any of the given names (top level or in a [supabase] section)."""
    try:
        sec = st.secrets
    except Exception:
        return ""
    for n in names:
        # exact name, or any capitalisation (admin_password, Admin_Password...)
        try:
            for k in list(sec.keys()):
                v = sec[k]
                if k.lower() == n.lower() and isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip():
                    return str(v).strip()  # a number without quotes (ADMIN_PASSWORD = 12345) counts too
        except Exception:
            pass
        # inside a section, e.g. [supabase] url = ... or [admin] password = ...
        try:
            for sect, short in (("supabase", n.lower().replace("supabase_", "")), ("admin", n.lower().replace("admin_", ""))):
                sub = sec.get(sect, {})
                if short in sub and str(sub[short]).strip():
                    return str(sub[short]).strip()
        except Exception:
            pass
    return ""


def key_role(key):
    """'anon', 'service_role', 'publishable', 'secret' or '' for a Supabase API key."""
    if key.startswith("sb_publishable_"):
        return "publishable"
    if key.startswith("sb_secret_"):
        return "secret"
    try:
        payload = key.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("role", "")
    except Exception:
        return ""


def sb_get(url, key, path):
    req = urllib.request.Request(url.rstrip("/") + path, headers={"apikey": key, "Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


@st.cache_data(ttl=300, show_spinner=False)
def _table_check(url, key):
    sb_get(url, key, "/rest/v1/kc_dashboard_weeks?select=id&limit=1")  # raises on failure, and failures are not cached
    return True


def table_ready(url, key):
    """True if supabase_setup.sql has been run (the dashboard table answers), else an error text.
    Only a success is remembered, so one slow moment doesn't switch off shared uploads for 5 minutes."""
    try:
        return _table_check(url, key)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "Supabase can't find the kc_dashboard_weeks table. Run supabase_setup.sql in the SQL Editor."
        return "Supabase answered %s just now. Shared uploads may fail; refresh in a minute." % e.code
    except Exception as e:  # network, DNS, timeout
        return "Couldn't reach Supabase just now (%s). Refresh in a minute before uploading." % type(e).__name__


# ---------------------------------------------------------------- admin login
ADMIN_PASSWORD = secret("ADMIN_PASSWORD")
# The Supabase upload PIN, kept in Secrets and handed only to logged-in admins, so they are never asked for it.
UPLOAD_PIN = secret("UPLOAD_PIN")


def _sign(exp):
    k = ("kc-admin|" + ADMIN_PASSWORD).encode()
    return hmac.new(k, str(exp).encode(), hashlib.sha256).hexdigest()[:32]


def make_token():
    exp = int(time.time()) + SESSION_HOURS * 3600
    return "%d.%s" % (exp, _sign(exp))


def token_ok(tok):
    if not ADMIN_PASSWORD or not tok or "." not in tok:
        return False
    exp, sig = tok.split(".", 1)
    try:
        exp = int(exp)
    except ValueError:
        return False
    return exp > time.time() and hmac.compare_digest(sig, _sign(exp))


if "admin" not in st.session_state:
    st.session_state.admin = token_ok(st.query_params.get("s", ""))
is_admin = bool(st.session_state.admin) and bool(ADMIN_PASSWORD)


# ---------------------------------------------------------------- data for visitors
def page_version():
    """Changes whenever dashboard.html is replaced (e.g. after a git push), so caches refresh."""
    p = HERE / "dashboard.html"
    s = p.stat()
    return "%d-%d" % (s.st_mtime_ns, s.st_size)


@st.cache_data(show_spinner=False, max_entries=2)
def _page_html(version):
    return (HERE / "dashboard.html").read_text(encoding="utf-8")


def page_html():
    return _page_html(page_version())


def split_page(html):
    i = html.index(MARKER) + len(MARKER)
    j = html.index("</script>", i)
    return html[:i], json.loads(html[i:j]), html[j:]


def decode(d):
    cols, strc, dic = d["cols"], set(d["strCols"]), d["dict"]
    out = []
    for r in d["rows"]:
        o = {}
        for c, v in zip(cols, r):
            o[c] = (None if v is None or v < 0 else dic[c][v]) if c in strc else v
        out.append(o)
    return out


def encode(rows, like):
    cols, strc = like["cols"], like["strCols"]
    dic = {c: [] for c in strc}
    idx = {c: {} for c in strc}
    enc = []
    for o in rows:
        r = []
        for c in cols:
            v = o.get(c)
            if c in idx:
                if v is None or v == "":
                    r.append(-1)
                else:
                    if v not in idx[c]:
                        idx[c][v] = len(dic[c])
                        dic[c].append(v)
                    r.append(idx[c][v])
            else:
                r.append(v)
        enc.append(r)
    return {**like, "dict": dic, "rows": enc}


def merge_uploads(rows, uploads):
    """Same rule as the dashboard: an uploaded week replaces the days it covers."""
    for u in sorted(uploads, key=lambda u: u.get("uploaded_at") or ""):
        new = []
        for a in u.get("packed") or []:
            o = dict(zip(UPLOAD_COLS, a))
            o["src"] = "upload"
            new.append(o)
        days = {o["date"] for o in new}
        rows = [r for r in rows if r["date"] not in days] + new
    return sorted(rows, key=lambda r: r["date"])


def strip_for_viewer(rows):
    """Keep sales by item; drop add-on names and choices, discounts and gross detail.

    Option revenue (size upgrades, premium curries, add-ons) is folded into one unnamed
    line per item and day, so revenue totals match the admin view exactly.
    """
    out, opts = [], OrderedDict()
    for r in rows:
        if r.get("row_type") == "Modifier":
            k = (r["date"], r["outlet"], r.get("channel"), r.get("category"), r["product"])
            opts[k] = opts.get(k, 0.0) + float(r.get("net") or 0)
        else:
            net = float(r.get("net") or 0)
            out.append({**r, "gross": net, "discount": 0.0, "src": "raw"})
    for (date, outlet, channel, category, product), net in opts.items():
        if abs(net) < 0.005:
            continue
        out.append({"date": date, "outlet": outlet, "channel": channel, "category": category, "product": product,
                    "row_type": "Modifier", "mod_group": "Options", "mod_choice": None, "mod_class": "Option",
                    "src": "raw", "qty": 0, "units": 0, "unit_price": 0, "gross": round(net, 2), "discount": 0.0, "net": round(net, 2)})
    return sorted(out, key=lambda r: r["date"])


# ---------------------------------------------------------------- the old app's uploads
# The original Streamlit app (app.py) saves weekly files in its own tables, `uploads` and `sales`.
# Read those too, so a week uploaded in either app shows up here. They fill only days this
# dashboard doesn't already have; a file uploaded here still replaces those days.
def _num(v):
    try:
        return float(v) if v is not None and v != "" else 0.0
    except (TypeError, ValueError):
        return 0.0


def sb_get_all(url, key, path, page=1000):
    out, off = [], 0
    sep = "&" if "?" in path else "?"
    while True:
        part = sb_get(url, key, "%s%slimit=%d&offset=%d" % (path, sep, page, off))
        out += part
        if len(part) < page:
            return out
        off += page


@st.cache_data(ttl=300, show_spinner=False, max_entries=4)
def old_app_rows(url, keys):
    """Returns (rows in this dashboard's columns, info). Keys are tried in order; none is ever sent to a browser."""
    info = {"files": 0, "error": ""}
    ups, used, last = None, None, None
    for k in keys:
        if not k:
            continue
        try:
            ups = sb_get(url, k, "/rest/v1/uploads?select=id,filename,uploaded_at&is_active=eq.true&order=uploaded_at.asc")
            used = k
            break
        except urllib.error.HTTPError as e:
            last = e
        except Exception as e:
            last = e
    if ups is None:
        if isinstance(last, urllib.error.HTTPError) and last.code == 404:
            return [], info  # no old-app tables in this project
        info["error"] = "%s" % (getattr(last, "code", "") or type(last).__name__)
        return [], info
    cols = "sales_date,outlet,menu_category,product,row_type,raw_quantity,primary_units,unit_price,gross_sales,discount,net_sales"
    per_day = {}  # date -> rows from the newest old-app upload covering it
    for u in ups:
        try:
            raw = sb_get_all(url, used, "/rest/v1/sales?select=%s&upload_id=eq.%s&order=sales_date.asc" % (cols, u["id"]))
        except Exception as e:
            info["error"] = "%s" % (getattr(e, "code", "") or type(e).__name__)
            continue
        info["files"] += 1
        days = {}
        for r in raw:
            d = str(r.get("sales_date") or "")[:10]
            if len(d) == 10:
                days.setdefault(d, []).append(r)
        per_day.update(days)  # uploads come oldest first, so newer files win
    cat_of = {}
    for d, rs in per_day.items():
        for r in rs:
            if r.get("row_type") != "Modifier" and r.get("product"):
                cat_of.setdefault((r.get("product") or "").strip(), (r.get("menu_category") or "").strip())
    rows = []
    for d, rs in per_day.items():
        for r in rs:
            outlet = (r.get("outlet") or "").strip()
            prod = (r.get("product") or "").strip()
            chan = "Main Outlet" if re.match(r"(?i)kalachandji", outlet) else "Vending"
            base = {"date": d, "outlet": outlet, "channel": chan, "src": "export", "qty": _num(r.get("raw_quantity")),
                    "unit_price": _num(r.get("unit_price")), "gross": _num(r.get("gross_sales")),
                    "discount": _num(r.get("discount")), "net": _num(r.get("net_sales"))}
            if r.get("row_type") == "Modifier":
                m = re.match(r"^(.*) \(with (.*)\)$", prod)  # old app writes add-ons as "Naan (with Paneer Bowl)"
                choice, parent = (m.group(1).strip(), m.group(2).strip()) if m else (prod, prod)
                rows.append({**base, "category": cat_of.get(parent, "Extras"), "product": parent, "row_type": "Modifier",
                             "mod_group": "Extras", "mod_choice": choice, "mod_class": "Add-on", "units": 0})
            elif prod:
                rows.append({**base, "category": (r.get("menu_category") or "").strip() or "Other", "product": prod,
                             "row_type": "Primary", "mod_group": None, "mod_choice": None, "mod_class": None,
                             "units": _num(r.get("primary_units")) or base["qty"]})
    if per_day:
        ds = sorted(per_day)
        info["first"], info["last"] = ds[0], ds[-1]
    return rows, info


def with_old_rows(rows, old):
    """Add old-app rows for days the built-in data doesn't cover."""
    have = {r["date"] for r in rows}
    extra = [r for r in old if r["date"] not in have]
    return sorted(rows + extra, key=lambda r: r["date"]), sorted({r["date"] for r in extra})


@st.cache_data(ttl=300, show_spinner=False, max_entries=4)
def admin_html(version, url, keys):
    head, data, tail = split_page(_page_html(version))
    rows = decode(data)
    added = []
    if url:
        old, _ = old_app_rows(url, keys)
        rows, added = with_old_rows(rows, old)
    if added:
        data = encode(rows, data)
        data["asOf"] = max(r["date"] for r in rows)
        return head + json.dumps(data, separators=(",", ":")).replace("</", "<\\/") + tail, added
    return _page_html(version), added


@st.cache_data(ttl=300, show_spinner=False, max_entries=4)
def viewer_html(url, key, version, keys=()):
    head, data, tail = split_page(_page_html(version))
    rows = decode(data)
    note = ""
    if url and keys:
        old, _ = old_app_rows(url, keys)
        rows, _added = with_old_rows(rows, old)
    if url and key:
        try:
            ups = sb_get(url, key, "/rest/v1/kc_dashboard_weeks?select=id,uploaded_at,packed&order=uploaded_at.asc")
            rows = merge_uploads(rows, ups)
        except Exception as e:
            note = "Couldn't load the latest weeks (%s)." % type(e).__name__
    data = encode(strip_for_viewer(rows), data)
    data["asOf"] = max((r["date"] for r in rows), default=data.get("asOf", ""))
    body = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = head.replace(MARKER, '<script>window.KC_ROLE = "viewer";</script>\n' + MARKER) + body + tail
    return html, note


# ---------------------------------------------------------------- page
url = secret("SUPABASE_URL")
key = secret("SUPABASE_ANON_KEY", "SUPABASE_KEY")
role = key_role(key) if key else ""
notes = []
cfg = None
if not url or not key:
    notes.append(("info", "Supabase isn't connected yet. Add SUPABASE_URL and SUPABASE_ANON_KEY in this app's Secrets."))
elif role in ("service_role", "secret"):
    # This key would be visible to admins' browsers, so refuse to use it.
    notes.append(("error", "The Supabase key in Secrets is a service_role / secret key. Replace it with the anon (publishable) key from Supabase > Project Settings > API."))
    url = key = ""
else:
    ok = table_ready(url, key)
    # Keep the shared database switched on even if the check stumbled: the page then saves to it or says loudly that it couldn't.
    cfg = {"url": url.rstrip("/"), "anonKey": key}
    if ok is not True:
        notes.append(("warning", ok))
# Keys for reading the old app's tables on the server: the anon key, plus (optional) the old app's own
# SUPABASE_KEY copied in as OLD_APP_SUPABASE_KEY if its tables don't allow the anon key. Never sent to browsers.
# Off unless READ_OLD_APP = "true" is set in Secrets (the old app is retired; dashboard_v2 is the one to use).
OLD_KEYS = tuple(k for k in (key, secret("OLD_APP_SUPABASE_KEY")) if k) if secret("READ_OLD_APP").lower() in ("1", "true", "yes") else ()
if url and OLD_KEYS:
    _old, _old_info = old_app_rows(url, OLD_KEYS)
    _have = {r["date"] for r in decode(split_page(page_html())[1])}
    _new_days = sorted({r["date"] for r in _old if r["date"] not in _have})
    if _new_days:
        notes.append(("info", "Also showing %d day%s uploaded in the old app (%s to %s). Those files leave out size upgrades and premium curries; "
                      "add the same weekly file here (Data & uploads) for full detail." % (len(_new_days), "" if len(_new_days) == 1 else "s", _new_days[0], _new_days[-1])))
    if _old_info.get("error"):
        notes.append(("warning", "Couldn't read the old app's uploads (Supabase answered %s). Copy the old app's SUPABASE_KEY into this app's Secrets "
                      "as OLD_APP_SUPABASE_KEY; it stays on the server." % _old_info["error"]))
if cfg and not UPLOAD_PIN:
    notes.append(("info", "Tip: add UPLOAD_PIN to this app's Secrets (the PIN you set in supabase_setup.sql) and admins won't be asked for a PIN when uploading."))
notes = notes if is_admin else []  # visitors don't need setup messages

st.markdown(
    """
    <style>
      header[data-testid="stHeader"], [data-testid="stToolbar"], footer, #MainMenu { display: none !important; }
      .block-container, [data-testid="stMainBlockContainer"] { padding: 0 !important; max-width: 100% !important; }
      [data-testid="stAppViewContainer"] > .main, [data-testid="stMain"] { padding: 0 !important; }
      div[data-testid="stVerticalBlock"] { gap: 0 !important; }
      iframe { display: block; border: 0; width: 100%; height: calc(100vh - NOTESpx) !important; }
      .st-key-kc_admin { position: fixed; left: 26px; bottom: 26px; z-index: 1000; width: auto !important; }
      .st-key-kc_admin button { border-radius: 10px; font-size: .82rem; padding: 4px 12px; min-height: 0; }
      @media (max-width: 900px) { .st-key-kc_admin { left: 12px; bottom: 12px; } }
    </style>
    """.replace("NOTES", str(64 * len(notes))),
    unsafe_allow_html=True,
)
for kind, text in notes:
    getattr(st, kind)(text)

# ---------------------------------------------------------------- admin login page
if not is_admin and st.query_params.get("login") == "1":
    st.markdown(
        """<style>
          .block-container, [data-testid="stMainBlockContainer"] { padding: 9vh 16px 40px !important; }
          .st-key-kc_login { max-width: 400px; margin: 0 auto; background: var(--secondary-background-color, #f6f8fc);
            border-radius: 18px; padding: 28px 26px 22px; }
          .st-key-kc_login h2 { font-size: 1.35rem; margin: 0 0 4px; }
        </style>""",
        unsafe_allow_html=True,
    )
    with st.container(key="kc_login"):
        st.markdown("## 🔒 Admin login")
        st.caption("Kalachandji's campus sales dashboard")
        if not ADMIN_PASSWORD:
            st.warning(
                "Admin login isn't set up yet. In Streamlit, open this app's **Settings › Secrets**, "
                "add this line under your Supabase lines, then click **Save**:\n\n"
                '`ADMIN_PASSWORD = "your passphrase"`\n\n'
                "Keep the quote marks. The app restarts on its own; then come back to this page."
            )
        else:
            with st.form("login", clear_on_submit=True, border=False):
                pw = st.text_input("Password", type="password", placeholder="Enter the admin password")
                go = st.form_submit_button("Log in", type="primary", use_container_width=True)
            if go:
                if pw.strip() and hmac.compare_digest(pw.strip().encode(), ADMIN_PASSWORD.encode()):
                    st.session_state.admin = True
                    st.query_params.clear()
                    st.query_params["s"] = make_token()
                    st.rerun()
                else:
                    time.sleep(1.5)  # slow down guessing
                    st.error("That password didn't match. It's case-sensitive: check it against ADMIN_PASSWORD in the app's Secrets.")
        if st.button("← Back to the dashboard", key="back"):
            st.query_params.clear()
            st.rerun()
    st.stop()

# Admin login / logout button, pinned bottom-left over the dashboard's sidebar
with st.container(key="kc_admin"):
    if is_admin:
        if st.button("🔓 Admin · Log out", key="logout"):
            st.session_state.admin = False
            st.query_params.clear()
            st.rerun()
    else:
        if st.button("🔒 Admin login", key="login_btn"):
            st.query_params["login"] = "1"
            st.rerun()

if is_admin:
    html, _added = admin_html(page_version(), url, OLD_KEYS)
    inject = '<script>window.KC_ROLE = "admin"; window.KC_SHARED_ONLY = true;%s</script>\n' % (
        (" window.KC_UPLOAD_PIN = %s;" % json.dumps(UPLOAD_PIN).replace("</", "<\\/")) if UPLOAD_PIN else "")
    if cfg:
        inject += "<script>window.KC_SUPABASE = %s;</script>\n" % json.dumps(cfg)
    html = html.replace(MARKER, inject + MARKER, 1)
else:
    html, _note = viewer_html(url, key, page_version(), OLD_KEYS)
components.html(html, height=900, scrolling=True)
