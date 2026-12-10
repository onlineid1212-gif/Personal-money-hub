"""Personal Money Hub — single-user personal finance app.

Flask + SQLite. All money logic lives here so balances/dues have ONE source
of truth:
  * Bank balance = opening + money_in + adjustments - expenses
                   - construction payments - transfers out + transfers in
  * Credit-card "balance" = amount DUE = opening + expenses - transfers in
    (paying the card bill is a transfer bank -> card).
  * Vendor due = sum(purchases) - sum(payments)
Because balances are computed from entries, editing/deleting an entry
automatically restores the balance. Nothing stores a mutable balance.
"""
import csv
import io
import json
import os
import sqlite3
import uuid
from functools import wraps

from flask import (Flask, g, jsonify, redirect, render_template, request,
                   send_from_directory, session)

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE, "data"))
DB_PATH = os.path.join(DATA_DIR, "money.db")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me-in-env")
APP_PIN = os.environ.get("APP_PIN", "1234")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY, name TEXT, bank TEXT, type TEXT, last4 TEXT,
  opening_balance REAL DEFAULT 0, interest_rate REAL, maturity_date TEXT,
  maturity_value REAL, created TEXT DEFAULT (date('now')));
CREATE TABLE IF NOT EXISTS entries(
  id INTEGER PRIMARY KEY, kind TEXT, date TEXT, description TEXT,
  category TEXT, amount REAL, account_id INTEGER, to_account_id INTEGER,
  mode TEXT, notes TEXT, photo TEXT, vendor TEXT, credit INTEGER DEFAULT 0,
  created TEXT DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS vendors(
  id INTEGER PRIMARY KEY, name TEXT, type TEXT, phone TEXT);
CREATE TABLE IF NOT EXISTS purchases(
  id INTEGER PRIMARY KEY, vendor_id INTEGER, date TEXT, item TEXT,
  qty REAL, unit TEXT, rate REAL, amount REAL, bill_no TEXT, stage TEXT,
  notes TEXT, photo TEXT, material TEXT);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY, vendor_id INTEGER, date TEXT, amount REAL,
  account_id INTEGER, mode TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS investments(
  id INTEGER PRIMARY KEY, type TEXT, name TEXT, invested REAL,
  current_value REAL, updated_at TEXT DEFAULT (date('now')));
CREATE TABLE IF NOT EXISTS investment_snapshots(
  id INTEGER PRIMARY KEY, month TEXT, total_value REAL);
CREATE TABLE IF NOT EXISTS assets(
  id INTEGER PRIMARY KEY, type TEXT, name TEXT, purchase_date TEXT,
  purchase_cost REAL, current_value REAL, notes TEXT);
CREATE TABLE IF NOT EXISTS loans(
  id INTEGER PRIMARY KEY, name TEXT, outstanding REAL, emi REAL,
  emi_day INTEGER, end_date TEXT);
CREATE TABLE IF NOT EXISTS udhaar(
  id INTEGER PRIMARY KEY, person TEXT, date TEXT, direction TEXT,
  amount REAL, notes TEXT);
CREATE TABLE IF NOT EXISTS recurring(
  id INTEGER PRIMARY KEY, description TEXT, amount REAL, day INTEGER,
  account_id INTEGER, kind TEXT, category TEXT, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS budgets(
  id INTEGER PRIMARY KEY, scope TEXT, category TEXT, amount REAL,
  UNIQUE(scope, category));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


def db():
    if "db" not in g:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.executescript(SCHEMA)
        for table, col, typ in (("purchases", "material", "TEXT"),
                                ("entries", "vendor", "TEXT"),
                                ("entries", "credit", "INTEGER DEFAULT 0")):
            cols = [r[1] for r in g.db.execute(f"PRAGMA table_info({table})")]
            if col not in cols:
                g.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        g.db.commit()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn:
        conn.close()


def rows(sql, args=()):
    return [dict(r) for r in db().execute(sql, args).fetchall()]


def one(sql, args=()):
    r = db().execute(sql, args).fetchone()
    return dict(r) if r else None


# ---------------------------------------------------------------- money logic
SPENDABLE = ("Savings", "Current", "Cash")


def account_balance(acc):
    """Ledger balance for one account (see module docstring)."""
    aid = acc["id"]
    q = lambda sql, a=(): db().execute(sql, a).fetchone()[0] or 0  # noqa: E731
    money_in = q("SELECT SUM(amount) FROM entries WHERE kind='money_in' AND account_id=?", (aid,))
    adj = q("SELECT SUM(amount) FROM entries WHERE kind='adjustment' AND account_id=?", (aid,))
    spent = q("SELECT SUM(amount) FROM entries WHERE kind='expense' AND account_id=?", (aid,))
    settled = q("SELECT SUM(amount) FROM entries WHERE kind='settle' AND account_id=?", (aid,))
    paid = q("SELECT SUM(amount) FROM payments WHERE account_id=?", (aid,))
    t_out = q("SELECT SUM(amount) FROM entries WHERE kind='transfer' AND account_id=?", (aid,))
    t_in = q("SELECT SUM(amount) FROM entries WHERE kind='transfer' AND to_account_id=?", (aid,))
    opening = acc["opening_balance"] or 0
    if acc["type"] == "Credit Card":  # balance = due
        return opening + spent + settled - t_in
    return opening + money_in + adj - spent - settled - paid - t_out + t_in


def vendor_totals(vid):
    q = lambda sql: db().execute(sql, (vid,)).fetchone()[0] or 0  # noqa: E731
    purchased = q("SELECT SUM(amount) FROM purchases WHERE vendor_id=?")
    paid = q("SELECT SUM(amount) FROM payments WHERE vendor_id=?")
    return {"purchased": purchased, "paid": paid, "due": purchased - paid}


def udhaar_balance(person):
    tot = {"given": 0, "returned": 0, "taken": 0, "repaid": 0}
    for r in rows("SELECT direction, SUM(amount) s FROM udhaar WHERE person=? GROUP BY direction", (person,)):
        tot[r["direction"]] = r["s"] or 0
    return (tot["given"] - tot["returned"]) - (tot["taken"] - tot["repaid"])


# ---------------------------------------------------------------- auth
def login_required(fn):
    @wraps(fn)
    def wrap(*a, **kw):
        if not session.get("ok"):
            return jsonify({"error": "login required"}), 401
        return fn(*a, **kw)
    return wrap


@app.get("/health")
def health():
    return jsonify({"ok": True})


@app.post("/api/login")
def login():
    if (request.json or {}).get("pin") == APP_PIN:
        session["ok"] = True
        return jsonify({"ok": True})
    return jsonify({"error": "wrong PIN"}), 403


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- generic CRUD
TABLES = {
    "accounts": ["name", "bank", "type", "last4", "opening_balance",
                 "interest_rate", "maturity_date", "maturity_value"],
    "vendors": ["name", "type", "phone"],
    "investments": ["type", "name", "invested", "current_value"],
    "assets": ["type", "name", "purchase_date", "purchase_cost",
               "current_value", "notes"],
    "loans": ["name", "outstanding", "emi", "emi_day", "end_date"],
    "recurring": ["description", "amount", "day", "account_id", "kind",
                  "category", "active"],
}


def crud(table):
    cols = TABLES[table]

    def list_():
        return jsonify(rows(f"SELECT * FROM {table} ORDER BY id"))

    def create():
        d = request.json or {}
        vals = [d.get(c) for c in cols]
        cur = db().execute(
            f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' * len(cols))})", vals)
        db().commit()
        if table == "investments":
            snapshot()
        return jsonify(one(f"SELECT * FROM {table} WHERE id=?", (cur.lastrowid,))), 201

    def update(rid):
        d = request.json or {}
        sets = ", ".join(f"{c}=?" for c in cols if c in d)
        if sets:
            db().execute(f"UPDATE {table} SET {sets} WHERE id=?",
                         [d[c] for c in cols if c in d] + [rid])
            db().commit()
        if table == "investments":
            snapshot()
        return jsonify(one(f"SELECT * FROM {table} WHERE id=?", (rid,)))

    def delete(rid):
        db().execute(f"DELETE FROM {table} WHERE id=?", (rid,))
        db().commit()
        return jsonify({"ok": True})

    return list_, create, update, delete


for _t in TABLES:
    _l, _c, _u, _d = crud(_t)
    app.add_url_rule(f"/api/{_t}", endpoint=f"{_t}_list", view_func=login_required(_l), methods=["GET"])
    app.add_url_rule(f"/api/{_t}", endpoint=f"{_t}_create", view_func=login_required(_c), methods=["POST"])
    app.add_url_rule(f"/api/{_t}/<int:rid>", endpoint=f"{_t}_upd", view_func=login_required(_u), methods=["PUT"])
    app.add_url_rule(f"/api/{_t}/<int:rid>", endpoint=f"{_t}_del", view_func=login_required(_d), methods=["DELETE"])


def snapshot():
    """Record this month's total investment value (for the trend graph)."""
    total = db().execute("SELECT SUM(current_value) FROM investments").fetchone()[0] or 0
    month = db().execute("SELECT strftime('%Y-%m','now')").fetchone()[0]
    # keep one row per month: replace this month's snapshot
    db().execute("DELETE FROM investment_snapshots WHERE month=?", (month,))
    db().execute("INSERT INTO investment_snapshots(month,total_value) VALUES(?,?)", (month, total))
    db().commit()


# ---------------------------------------------------------------- entries
@app.get("/api/entries")
@login_required
def entries_list():
    return jsonify(rows("SELECT * FROM entries ORDER BY date DESC, id DESC"))


@app.post("/api/entries")
@login_required
def entries_create():
    d = request.json or {}
    cur = db().execute(
        "INSERT INTO entries(kind,date,description,category,amount,account_id,"
        "to_account_id,mode,notes,photo,vendor,credit) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (d.get("kind", "expense"), d.get("date"), d.get("description"),
         d.get("category"), d.get("amount"), d.get("account_id"),
         d.get("to_account_id"), d.get("mode"), d.get("notes"), d.get("photo"),
         (d.get("vendor") or "").strip() or None, 1 if d.get("credit") else 0))
    db().commit()
    return jsonify(one("SELECT * FROM entries WHERE id=?", (cur.lastrowid,))), 201


@app.put("/api/entries/<int:rid>")
@login_required
def entries_update(rid):
    d = request.json or {}
    cols = ["kind", "date", "description", "category", "amount", "account_id",
            "to_account_id", "mode", "notes", "photo", "vendor", "credit"]
    sets = ", ".join(f"{c}=?" for c in cols if c in d)
    if sets:
        db().execute(f"UPDATE entries SET {sets} WHERE id=?",
                     [d[c] for c in cols if c in d] + [rid])
        db().commit()
    return jsonify(one("SELECT * FROM entries WHERE id=?", (rid,)))


@app.delete("/api/entries/<int:rid>")
@login_required
def entries_delete(rid):
    db().execute("DELETE FROM entries WHERE id=?", (rid,))
    db().commit()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- construction
@app.get("/api/vendors-full")
@login_required
def vendors_full():
    out = []
    for v in rows("SELECT * FROM vendors ORDER BY name"):
        v.update(vendor_totals(v["id"]))
        out.append(v)
    return jsonify(out)


@app.post("/api/purchases")
@login_required
def purchase_create():
    d = request.json or {}
    amount = (d.get("qty") or 0) * (d.get("rate") or 0)
    cur = db().execute(
        "INSERT INTO purchases(vendor_id,date,item,qty,unit,rate,amount,bill_no,stage,notes,photo,material)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (d.get("vendor_id"), d.get("date"), d.get("item"), d.get("qty"),
         d.get("unit"), d.get("rate"), amount, d.get("bill_no"),
         d.get("stage"), d.get("notes"), d.get("photo"), d.get("material")))
    db().commit()
    return jsonify(one("SELECT * FROM purchases WHERE id=?", (cur.lastrowid,))), 201


@app.get("/api/purchases")
@login_required
def purchase_list():
    return jsonify(rows("SELECT * FROM purchases ORDER BY date DESC, id DESC"))


@app.put("/api/purchases/<int:rid>")
@login_required
def purchase_update(rid):
    d = request.json or {}
    cur = one("SELECT * FROM purchases WHERE id=?", (rid,))
    if not cur:
        return jsonify({"error": "not found"}), 404
    merged = {**cur, **{k: d[k] for k in d if k in cur and k != "id"}}
    merged["amount"] = (merged.get("qty") or 0) * (merged.get("rate") or 0)
    cols = ["vendor_id", "date", "item", "qty", "unit", "rate", "amount",
            "bill_no", "stage", "notes", "photo", "material"]
    db().execute(f"UPDATE purchases SET {', '.join(c + '=?' for c in cols)} WHERE id=?",
                 [merged.get(c) for c in cols] + [rid])
    db().commit()
    return jsonify(one("SELECT * FROM purchases WHERE id=?", (rid,)))


@app.delete("/api/purchases/<int:rid>")
@login_required
def purchase_delete(rid):
    db().execute("DELETE FROM purchases WHERE id=?", (rid,))
    db().commit()
    return jsonify({"ok": True})


@app.post("/api/payments")
@login_required
def payment_create():
    d = request.json or {}
    cur = db().execute(
        "INSERT INTO payments(vendor_id,date,amount,account_id,mode,notes) VALUES(?,?,?,?,?,?)",
        (d.get("vendor_id"), d.get("date"), d.get("amount"), d.get("account_id"),
         d.get("mode"), d.get("notes")))
    db().commit()
    return jsonify(one("SELECT * FROM payments WHERE id=?", (cur.lastrowid,))), 201


@app.get("/api/payments")
@login_required
def payment_list():
    return jsonify(rows("SELECT * FROM payments ORDER BY date DESC, id DESC"))


@app.put("/api/payments/<int:rid>")
@login_required
def payment_update(rid):
    d = request.json or {}
    cols = ["vendor_id", "date", "amount", "account_id", "mode", "notes"]
    sets = ", ".join(f"{c}=?" for c in cols if c in d)
    if sets:
        db().execute(f"UPDATE payments SET {sets} WHERE id=?",
                     [d[c] for c in cols if c in d] + [rid])
        db().commit()
    return jsonify(one("SELECT * FROM payments WHERE id=?", (rid,)))


@app.delete("/api/payments/<int:rid>")
@login_required
def payment_delete(rid):
    db().execute("DELETE FROM payments WHERE id=?", (rid,))
    db().commit()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- udhaar / budgets / settings
@app.get("/api/udhaar")
@login_required
def udhaar_list():
    return jsonify(rows("SELECT * FROM udhaar ORDER BY date DESC, id DESC"))


@app.post("/api/udhaar")
@login_required
def udhaar_create():
    d = request.json or {}
    cur = db().execute("INSERT INTO udhaar(person,date,direction,amount,notes) VALUES(?,?,?,?,?)",
                       (d.get("person"), d.get("date"), d.get("direction"),
                        d.get("amount"), d.get("notes")))
    db().commit()
    return jsonify(one("SELECT * FROM udhaar WHERE id=?", (cur.lastrowid,))), 201


@app.delete("/api/udhaar/<int:rid>")
@login_required
def udhaar_delete(rid):
    db().execute("DELETE FROM udhaar WHERE id=?", (rid,))
    db().commit()
    return jsonify({"ok": True})


@app.route("/api/budgets", methods=["GET", "POST"])
@login_required
def budgets():
    if request.method == "POST":
        d = request.json or {}
        db().execute("INSERT INTO budgets(scope,category,amount) VALUES(?,?,?) "
                     "ON CONFLICT(scope,category) DO UPDATE SET amount=excluded.amount",
                     (d.get("scope"), d.get("category"), d.get("amount")))
        db().commit()
    return jsonify(rows("SELECT * FROM budgets ORDER BY scope, category"))


# ---------------------------------------------------------------- categories
CAT_DEFAULTS = {
    "daily": ["Food", "Fuel", "Transport", "Shopping", "Bills", "Bills/EMI",
              "Health", "Small Hardware", "Tools", "Site Misc", "Other"],
    "construction": ["Cement", "Steel", "Sand & Bricks", "Hardware", "Labour",
                     "Electrical", "Plumbing", "Tiles & Flooring", "Paint",
                     "Woodwork", "Contractor Fees", "Other"],
    "income": ["Salary", "Business", "Interest", "Rent", "Refund", "Other"],
    "material": ["Steel", "Cement", "Bricks", "Sand", "Aggregate", "Concrete",
                 "Wood", "Electrical", "Plumbing", "Paint", "Flooring",
                 "Hardware", "Services", "Other"],
    "unit": ["bags", "kg", "ton", "cft", "sq ft", "pcs", "brass", "litre",
             "days", "lot", "other"],
}
CAT_KEYS = {"daily": "cats_daily", "construction": "cats_construction",
            "income": "cats_income", "material": "cats_material",
            "unit": "cats_unit"}


def get_categories(scope):
    row = one("SELECT value FROM settings WHERE key=?", (CAT_KEYS[scope],))
    if row:
        try:
            cats = json.loads(row["value"])
            if isinstance(cats, list) and cats:
                return [str(c) for c in cats]
        except (ValueError, TypeError):
            pass
    cats = list(CAT_DEFAULTS[scope])
    # first run: keep any category already used in data so nothing vanishes
    if scope == "daily":
        used = rows("SELECT DISTINCT category FROM entries WHERE kind='expense'")
    elif scope == "income":
        used = rows("SELECT DISTINCT category FROM entries WHERE kind='money_in'")
    elif scope == "material":
        used = rows("SELECT DISTINCT material AS category FROM purchases "
                    "WHERE material IS NOT NULL AND material != ''")
    elif scope == "unit":
        used = rows("SELECT DISTINCT unit AS category FROM purchases "
                    "WHERE unit IS NOT NULL AND unit != ''")
    else:
        used = rows("SELECT DISTINCT type AS category FROM vendors")
    for r in used:
        if r["category"] and r["category"] not in cats:
            cats.append(r["category"])
    return cats


def save_categories(scope, cats):
    clean, seen = [], set()
    for c in cats or []:
        c = str(c).strip()
        if c and c.lower() not in seen:
            seen.add(c.lower())
            clean.append(c)
    if not clean:
        return None
    db().execute("INSERT INTO settings(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (CAT_KEYS[scope], json.dumps(clean)))
    db().commit()
    return clean


@app.route("/api/categories", methods=["GET", "POST"])
@login_required
def categories():
    if request.method == "POST":
        d = request.json or {}
        scope = d.get("scope")
        if scope not in CAT_KEYS:
            return jsonify({"error": "bad scope"}), 400
        saved = save_categories(scope, d.get("categories"))
        if saved is None:
            return jsonify({"error": "empty list"}), 400
        return jsonify({"scope": scope, "categories": saved})
    return jsonify({s: get_categories(s) for s in CAT_KEYS})


@app.post("/api/categories/rename")
@login_required
def categories_rename():
    d = request.json or {}
    scope, old, new = d.get("scope"), (d.get("old") or "").strip(), (d.get("new") or "").strip()
    if scope not in CAT_KEYS or not old or not new:
        return jsonify({"error": "scope, old and new required"}), 400
    cats = get_categories(scope)
    if old not in cats:
        return jsonify({"error": "category not found"}), 404
    if new != old and new.lower() in [c.lower() for c in cats]:
        return jsonify({"error": "a category with that name already exists"}), 400
    cats = [new if c == old else c for c in cats]
    save_categories(scope, cats)
    if scope == "daily":
        db().execute("UPDATE entries SET category=? WHERE category=? AND kind='expense'", (new, old))
        db().execute("UPDATE recurring SET category=? WHERE category=?", (new, old))
        db().execute("UPDATE budgets SET category=? WHERE category=? AND scope='daily'", (new, old))
    elif scope == "income":
        db().execute("UPDATE entries SET category=? WHERE category=? AND kind='money_in'", (new, old))
    elif scope == "material":
        db().execute("UPDATE purchases SET material=? WHERE material=?", (new, old))
    elif scope == "unit":
        db().execute("UPDATE purchases SET unit=? WHERE unit=?", (new, old))
    else:
        db().execute("UPDATE vendors SET type=? WHERE type=?", (new, old))
        db().execute("UPDATE budgets SET category=? WHERE category=? AND scope='construction'", (new, old))
    db().commit()
    return jsonify({"scope": scope, "categories": cats})


@app.route("/api/settings", methods=["GET", "POST"])
@login_required
def settings():
    if request.method == "POST":
        for k, v in (request.json or {}).items():
            db().execute("INSERT INTO settings(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))
        db().commit()
    return jsonify({r["key"]: r["value"] for r in rows("SELECT * FROM settings")})


# ---------------------------------------------------------------- uploads
@app.post("/api/upload")
@login_required
def upload():
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "no file"}), 400
    name = uuid.uuid4().hex + os.path.splitext(f.filename or "")[1]
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    f.save(os.path.join(UPLOAD_DIR, name))
    return jsonify({"photo": name})


@app.get("/uploads/<path:name>")
@login_required
def uploaded(name):
    return send_from_directory(UPLOAD_DIR, name)


# ---------------------------------------------------------------- dashboard
@app.get("/api/dashboard")
@login_required
def dashboard():
    accs = rows("SELECT * FROM accounts")
    for a in accs:
        a["balance"] = account_balance(a)
    bank_total = sum(a["balance"] for a in accs if a["type"] in SPENDABLE)
    fd_total = sum((a["opening_balance"] or 0) for a in accs if a["type"] in ("FD", "RD"))
    card_due = sum(a["balance"] for a in accs if a["type"] == "Credit Card")
    inv = rows("SELECT * FROM investments")
    inv_value = sum(i["current_value"] or 0 for i in inv)
    inv_invested = sum(i["invested"] or 0 for i in inv)
    assets_total = sum(a["current_value"] or 0 for a in rows("SELECT * FROM assets"))
    loans_total = sum(l["outstanding"] or 0 for l in rows("SELECT * FROM loans"))
    vends = []
    for v in rows("SELECT * FROM vendors"):
        v.update(vendor_totals(v["id"]))
        vends.append(v)
    vendor_due = sum(v["due"] for v in vends)
    household = {}
    for r in rows("SELECT vendor, kind, SUM(amount) s, MIN(date) oldest FROM entries "
                  "WHERE vendor IS NOT NULL AND vendor != '' "
                  "AND ((kind='expense' AND credit=1) OR kind='settle') "
                  "GROUP BY vendor, kind"):
        h = household.setdefault(r["vendor"], {"vendor": r["vendor"],
                                               "credit_total": 0, "settled": 0,
                                               "oldest": None})
        if r["kind"] == "expense":
            h["credit_total"] = r["s"] or 0
            h["oldest"] = r["oldest"]
        else:
            h["settled"] = r["s"] or 0
    household_vendors = sorted(
        ({**h, "due": h["credit_total"] - h["settled"]} for h in household.values()),
        key=lambda h: -h["due"])
    household_due = sum(h["due"] for h in household_vendors)
    people = {}
    for r in rows("SELECT DISTINCT person FROM udhaar"):
        people[r["person"]] = udhaar_balance(r["person"])
    to_receive = sum(v for v in people.values() if v > 0)

    st = {r["key"]: r["value"] for r in rows("SELECT * FROM settings")}
    c_budget = float(st.get("construction_budget") or 0)
    c_area = float(st.get("builtup_area") or 0)
    c_spent = sum(p["amount"] or 0 for p in rows("SELECT amount FROM purchases"))
    stages = rows("SELECT stage, SUM(amount) s FROM purchases GROUP BY stage ORDER BY s DESC")

    m = lambda sql: db().execute(sql).fetchone()[0] or 0  # noqa: E731
    month_out = m("SELECT SUM(amount) FROM entries WHERE kind='expense' "
                  "AND strftime('%Y-%m',date)=strftime('%Y-%m','now')")
    month_paid = m("SELECT SUM(amount) FROM payments "
                   "WHERE strftime('%Y-%m',date)=strftime('%Y-%m','now')")
    month_in = m("SELECT SUM(amount) FROM entries WHERE kind='money_in' "
                 "AND strftime('%Y-%m',date)=strftime('%Y-%m','now')")
    liquid = bank_total + inv_value - vendor_due - household_due - loans_total - card_due
    net_worth = liquid + assets_total + fd_total + to_receive
    return jsonify({
        "accounts": accs, "bank_total": bank_total, "fd_total": fd_total,
        "card_due": card_due, "investments": inv, "inv_value": inv_value,
        "inv_invested": inv_invested, "inv_gain": inv_value - inv_invested,
        "assets_total": assets_total, "loans_total": loans_total,
        "vendors": vends, "vendor_due": vendor_due, "udhaar": people,
        "household_vendors": household_vendors, "household_due": household_due,
        "to_receive": to_receive, "liquid": liquid, "net_worth": net_worth,
        "construction": {"budget": c_budget, "area": c_area, "spent": c_spent,
                         "per_sqft": (c_spent / c_area) if c_area else 0,
                         "stages": stages},
        "month": {"in": month_in, "daily_out": month_out,
                  "construction_paid": month_paid,
                  "out": month_out + month_paid},
        "snapshots": rows("SELECT * FROM investment_snapshots ORDER BY month"),
    })


# ---------------------------------------------------------------- export / backup
EXPORTS = {"entries": "entries", "purchases": "purchases", "payments": "payments",
           "accounts": "accounts", "investments": "investments", "vendors": "vendors",
           "assets": "assets", "loans": "loans", "udhaar": "udhaar"}


@app.get("/api/export.csv")
@login_required
def export_csv():
    table = EXPORTS.get(request.args.get("module", "entries"), "entries")
    data = rows(f"SELECT * FROM {table}")
    buf = io.StringIO()
    if data:
        w = csv.DictWriter(buf, fieldnames=list(data[0].keys()))
        w.writeheader()
        w.writerows(data)
    from flask import Response
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={table}.csv"})


@app.get("/api/backup.json")
@login_required
def backup():
    data = {t: rows(f"SELECT * FROM {t}") for t in
            list(EXPORTS.values()) + ["vendors", "recurring", "budgets", "settings"]}
    from flask import Response
    return Response(json.dumps(data, indent=1), mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=money-hub-backup.json"})


@app.post("/api/import.json")
@login_required
def import_json():
    data = request.json or {}
    for table, items in data.items():
        if table not in list(EXPORTS.values()) + ["vendors", "recurring", "budgets", "settings"]:
            continue
        for item in items:
            cols = list(item.keys())
            db().execute(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) "
                         f"VALUES({','.join('?' * len(cols))})", [item[c] for c in cols])
    db().commit()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- pages
@app.get("/")
def index():
    return render_template("index.html")


@app.get("/manifest.json")
def manifest():
    return send_from_directory(os.path.join(BASE, "static"), "manifest.json")


@app.get("/sw.js")
def sw():
    return send_from_directory(os.path.join(BASE, "static"), "sw.js")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
