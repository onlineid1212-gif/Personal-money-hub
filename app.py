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
import base64
import csv
import io
import json
import os
import sqlite3
import uuid
from functools import wraps

from flask import (Flask, Response, g, jsonify, redirect,
                   render_template, request, send_from_directory, session)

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
  notes TEXT, photo TEXT, material TEXT, batch TEXT);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY, vendor_id INTEGER, date TEXT, amount REAL,
  account_id INTEGER, mode TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS returns(
  id INTEGER PRIMARY KEY, vendor_id INTEGER, date TEXT, item TEXT,
  qty REAL, unit TEXT, rate REAL, amount REAL, bill_no TEXT,
  material TEXT, refund_account_id INTEGER, refund_mode TEXT,
  payment_id INTEGER, notes TEXT);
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
CREATE TABLE IF NOT EXISTS household_vendors(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE, phone TEXT);
"""


def db():
    if "db" not in g:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.executescript(SCHEMA)
        for table, col, typ in (("purchases", "material", "TEXT"),
                                ("purchases", "batch", "TEXT"),
                                ("entries", "vendor", "TEXT"),
                                ("entries", "credit", "INTEGER DEFAULT 0")):
            cols = [r[1] for r in g.db.execute(f"PRAGMA table_info({table})")]
            if col not in cols:
                g.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        # one-time backfill of managed household vendors from existing
        # entry vendor names (flagged, so a deleted vendor stays deleted)
        if not g.db.execute("SELECT 1 FROM settings WHERE key='hvendors_backfilled'").fetchone():
            g.db.execute(
                "INSERT OR IGNORE INTO household_vendors(name) "
                "SELECT DISTINCT TRIM(vendor) FROM entries "
                "WHERE vendor IS NOT NULL AND TRIM(vendor) != ''")
            g.db.execute("INSERT INTO settings(key, value) "
                         "VALUES('hvendors_backfilled', '1')")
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
    refunded = q("SELECT SUM(amount) FROM entries WHERE kind='refund' AND account_id=?", (aid,))
    paid = q("SELECT SUM(amount) FROM payments WHERE account_id=?", (aid,))
    t_out = q("SELECT SUM(amount) FROM entries WHERE kind='transfer' AND account_id=?", (aid,))
    t_in = q("SELECT SUM(amount) FROM entries WHERE kind='transfer' AND to_account_id=?", (aid,))
    opening = acc["opening_balance"] or 0
    if acc["type"] == "Credit Card":  # balance = due
        return opening + spent + settled - refunded - t_in
    return opening + money_in + adj - spent - settled + refunded - paid - t_out + t_in


def vendor_totals(vid):
    q = lambda sql: db().execute(sql, (vid,)).fetchone()[0] or 0  # noqa: E731
    purchased = (q("SELECT SUM(amount) FROM purchases WHERE vendor_id=?")
                 - q("SELECT SUM(amount) FROM returns WHERE vendor_id=?"))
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


# ---------------------------------------------------------------- household vendors
@app.get("/api/hvendors")
@login_required
def hvendors_list():
    return jsonify(rows("SELECT * FROM household_vendors ORDER BY name"))


@app.post("/api/hvendors")
@login_required
def hvendors_create():
    d = request.json or {}
    name = (d.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Vendor name is required."}), 400
    existing = one("SELECT * FROM household_vendors WHERE name=?", (name,))
    if existing:
        return jsonify(existing)
    cur = db().execute("INSERT INTO household_vendors(name, phone) VALUES(?,?)",
                       (name, (d.get("phone") or "").strip() or None))
    db().commit()
    return jsonify(one("SELECT * FROM household_vendors WHERE id=?",
                       (cur.lastrowid,))), 201


@app.put("/api/hvendors/<int:rid>")
@login_required
def hvendors_update(rid):
    d = request.json or {}
    old = one("SELECT * FROM household_vendors WHERE id=?", (rid,))
    if not old:
        return jsonify({"error": "Vendor not found."}), 404
    name = (d.get("name") or "").strip() or old["name"]
    clash = one("SELECT * FROM household_vendors WHERE name=? AND id!=?",
                (name, rid))
    if clash:
        return jsonify({"error": f'Vendor "{name}" already exists.'}), 400
    phone = (d.get("phone") or "").strip() or None if "phone" in d else old["phone"]
    db().execute("UPDATE household_vendors SET name=?, phone=? WHERE id=?",
                 (name, phone, rid))
    if name != old["name"]:
        db().execute("UPDATE entries SET vendor=? WHERE vendor=?",
                     (name, old["name"]))
    db().commit()
    return jsonify(one("SELECT * FROM household_vendors WHERE id=?", (rid,)))


@app.delete("/api/hvendors/<int:rid>")
@login_required
def hvendors_delete(rid):
    # list only: past entries and credit dues stay untouched
    db().execute("DELETE FROM household_vendors WHERE id=?", (rid,))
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
        "INSERT INTO purchases(vendor_id,date,item,qty,unit,rate,amount,bill_no,stage,notes,photo,material,batch)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (d.get("vendor_id"), d.get("date"), d.get("item"), d.get("qty"),
         d.get("unit"), d.get("rate"), amount, d.get("bill_no"),
         d.get("stage"), d.get("notes"), d.get("photo"), d.get("material"),
         d.get("batch")))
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
            "bill_no", "stage", "notes", "photo", "material", "batch"]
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

def _batch_group(d):
    """Rows of one bill: by batch id, or legacy vendor+date+bill_no."""
    if d.get("batch"):
        return rows("SELECT * FROM purchases WHERE batch=? ORDER BY id",
                    (d["batch"],))
    return rows("SELECT * FROM purchases WHERE vendor_id=? AND date=?"
                " AND bill_no IS ? ORDER BY id",
                (d.get("old_vendor_id"), d.get("old_date"),
                 d.get("old_bill_no")))


@app.put("/api/purchases/batch")
@login_required
def purchase_batch_update():
    d = request.json or {}
    lines = d.get("lines") or []
    if not lines:
        return jsonify({"error": "at least one line required"}), 400
    group = _batch_group(d)
    batch = d.get("batch") or uuid.uuid4().hex
    keep = {l["id"] for l in lines if l.get("id")}
    for r in group:
        if r["id"] not in keep:
            db().execute("DELETE FROM purchases WHERE id=?", (r["id"],))
    group_ids = {r["id"] for r in group}
    for l in lines:
        amount = (l.get("qty") or 0) * (l.get("rate") or 0)
        photo = d["photo"] if "photo" in d else l.get("photo")
        if l.get("id") and l["id"] in group_ids:
            db().execute(
                "UPDATE purchases SET vendor_id=?,date=?,item=?,qty=?,unit=?,"
                "rate=?,amount=?,bill_no=?,photo=?,material=?,batch=?"
                " WHERE id=?",
                (d.get("vendor_id"), d.get("date"), l.get("item"),
                 l.get("qty"), l.get("unit"), l.get("rate"), amount,
                 d.get("bill_no"), photo, l.get("material"), batch,
                 l["id"]))
        else:
            db().execute(
                "INSERT INTO purchases(vendor_id,date,item,qty,unit,rate,"
                "amount,bill_no,photo,material,batch)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (d.get("vendor_id"), d.get("date"), l.get("item"),
                 l.get("qty"), l.get("unit"), l.get("rate"), amount,
                 d.get("bill_no"), photo, l.get("material"), batch))
    db().commit()
    return jsonify(rows("SELECT * FROM purchases WHERE batch=? ORDER BY id",
                        (batch,)))


@app.delete("/api/purchases/batch")
@login_required
def purchase_batch_delete():
    d = request.json or {}
    group = _batch_group(d)
    for r in group:
        db().execute("DELETE FROM purchases WHERE id=?", (r["id"],))
    db().commit()
    return jsonify({"ok": True, "deleted": len(group)})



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


# ---------------------------------------------------------------- returns
# A return reduces net purchased (vendor due). If the vendor refunds money,
# a linked NEGATIVE payment is created: due maths stay correct and the
# refund account balance increases through the normal payment ledger.
RETURN_COLS = ["vendor_id", "date", "item", "qty", "unit", "rate", "amount",
               "bill_no", "material", "refund_account_id", "refund_mode",
               "payment_id", "notes"]


def _sync_return_payment(ret):
    """Create/update/delete the linked negative payment for a return row."""
    pid = ret.get("payment_id")
    if ret.get("refund_account_id"):
        vals = (ret["vendor_id"], ret["date"], -(ret["amount"] or 0),
                ret["refund_account_id"], ret.get("refund_mode"),
                "Refund · " + (ret.get("item") or "returned item"))
        if pid:
            db().execute(
                "UPDATE payments SET vendor_id=?,date=?,amount=?,account_id=?,"
                "mode=?,notes=? WHERE id=?", vals + (pid,))
        else:
            cur = db().execute(
                "INSERT INTO payments(vendor_id,date,amount,account_id,mode,notes)"
                " VALUES(?,?,?,?,?,?)", vals)
            ret["payment_id"] = cur.lastrowid
    elif pid:
        db().execute("DELETE FROM payments WHERE id=?", (pid,))
        ret["payment_id"] = None
    return ret


@app.get("/api/returns")
@login_required
def return_list():
    return jsonify(rows("SELECT * FROM returns ORDER BY date DESC, id DESC"))


@app.post("/api/returns")
@login_required
def return_create():
    d = request.json or {}
    ret = {c: d.get(c) for c in RETURN_COLS}
    ret["amount"] = (ret.get("qty") or 0) * (ret.get("rate") or 0)
    ret["payment_id"] = None
    ret = _sync_return_payment(ret)
    cur = db().execute(
        f"INSERT INTO returns({','.join(RETURN_COLS)})"
        f" VALUES({','.join('?' * len(RETURN_COLS))})",
        [ret.get(c) for c in RETURN_COLS])
    db().commit()
    return jsonify(one("SELECT * FROM returns WHERE id=?", (cur.lastrowid,))), 201


@app.put("/api/returns/<int:rid>")
@login_required
def return_update(rid):
    d = request.json or {}
    cur = one("SELECT * FROM returns WHERE id=?", (rid,))
    if not cur:
        return jsonify({"error": "not found"}), 404
    merged = {**cur, **{k: d[k] for k in d if k in cur and k not in ("id", "payment_id")}}
    merged["amount"] = (merged.get("qty") or 0) * (merged.get("rate") or 0)
    merged = _sync_return_payment(merged)
    db().execute(f"UPDATE returns SET {', '.join(c + '=?' for c in RETURN_COLS)} WHERE id=?",
                 [merged.get(c) for c in RETURN_COLS] + [rid])
    db().commit()
    return jsonify(one("SELECT * FROM returns WHERE id=?", (rid,)))


@app.delete("/api/returns/<int:rid>")
@login_required
def return_delete(rid):
    cur = one("SELECT * FROM returns WHERE id=?", (rid,))
    if cur and cur.get("payment_id"):
        db().execute("DELETE FROM payments WHERE id=?", (cur["payment_id"],))
    db().execute("DELETE FROM returns WHERE id=?", (rid,))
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
        db().execute("UPDATE entries SET category=? WHERE category=? AND kind IN ('expense','refund')", (new, old))
        db().execute("UPDATE recurring SET category=? WHERE category=?", (new, old))
        db().execute("UPDATE budgets SET category=? WHERE category=? AND scope='daily'", (new, old))
    elif scope == "income":
        db().execute("UPDATE entries SET category=? WHERE category=? AND kind='money_in'", (new, old))
    elif scope == "material":
        db().execute("UPDATE purchases SET material=? WHERE material=?", (new, old))
        db().execute("UPDATE returns SET material=? WHERE material=?", (new, old))
    elif scope == "unit":
        db().execute("UPDATE purchases SET unit=? WHERE unit=?", (new, old))
        db().execute("UPDATE returns SET unit=? WHERE unit=?", (new, old))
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
                  "AND ((kind='expense' AND credit=1) OR kind='settle' "
                  "OR (kind='refund' AND credit=1)) "
                  "GROUP BY vendor, kind"):
        h = household.setdefault(r["vendor"], {"vendor": r["vendor"],
                                               "credit_total": 0, "settled": 0,
                                               "oldest": None})
        if r["kind"] == "expense":
            h["credit_total"] = r["s"] or 0
            h["oldest"] = r["oldest"]
        else:  # settle + credit refund both reduce the due
            h["settled"] += r["s"] or 0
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
    c_spent = (sum(p["amount"] or 0 for p in rows("SELECT amount FROM purchases"))
               - sum(r["amount"] or 0 for r in rows("SELECT amount FROM returns")))
    stages = rows("SELECT stage, SUM(amount) s FROM purchases GROUP BY stage ORDER BY s DESC")

    m = lambda sql: db().execute(sql).fetchone()[0] or 0  # noqa: E731
    month_out = (m("SELECT SUM(amount) FROM entries WHERE kind='expense' "
                   "AND strftime('%Y-%m',date)=strftime('%Y-%m','now')")
                 - m("SELECT SUM(amount) FROM entries WHERE kind='refund' "
                     "AND strftime('%Y-%m',date)=strftime('%Y-%m','now')"))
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
        "hvendor_list": rows("SELECT * FROM household_vendors ORDER BY name"),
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
           "returns": "returns",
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
            list(EXPORTS.values()) + ["vendors", "recurring", "budgets", "settings",
                                      "household_vendors"]}
    from flask import Response
    return Response(json.dumps(data, indent=1), mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=money-hub-backup.json"})


@app.post("/api/import.json")
@login_required
def import_json():
    data = request.json or {}
    for table, items in data.items():
        if table not in list(EXPORTS.values()) + ["vendors", "recurring", "budgets", "settings", "household_vendors"]:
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


# PWA icons embedded as base64 text so they travel with the code
# (the GitHub connector pushes text verbatim; binary files would corrupt).
ICON_B64 = {
    "icon-192.png": (
        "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"
    ),
    "icon-512.png": (
        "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"
    ),
    "icon-maskable-512.png": (
        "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"
    ),
    "apple-touch-icon.png": (
        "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"
    ),
}


@app.get("/icons/<name>")
def icon(name):
    b64 = ICON_B64.get(name)
    if not b64:
        return jsonify({"error": "not found"}), 404
    return Response(base64.b64decode(b64), mimetype="image/png",
                    headers={"Cache-Control": "public, max-age=604800"})


@app.get("/sw.js")
def sw():
    return send_from_directory(os.path.join(BASE, "static"), "sw.js")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
