# Personal Money Hub

A single-user, mobile-first personal finance app for an Indian household:
daily expenses, home-construction vendor tracking, bank accounts, investments,
assets, loans and udhaar — with one unified dashboard.

**Core idea — bank accounts are a ledger, not a typed-in number.**
Balance = opening balance + money in − expenses − construction payments
− transfers out + transfers in, computed live from entries. So an expense
paid from HDFC Savings deducts that account automatically, and editing or
deleting the entry restores the balance. Transfers between your own
accounts move money but are never counted as expenses.

## Features

- **Dashboard** — net worth (total & liquid), runway, this-month in/out,
  construction budget progress with stage bars and ₹/sq ft, vendor dues,
  bank totals, investment gain, alerts (FD maturity, dues)
- **Daily Expenses** — category, amount, Paid From account, mode, bill photo
- **Construction** — vendors with Purchased / Paid / **Due** statements;
  purchases with Qty × Rate = Amount, unit, bill no, stage tag
  (Foundation…Finishing), bill photo; payments linked to a paying account
- **Bank** — Savings/Current/Cash (spendable), FD/RD (not spendable,
  maturity tracked), Credit Card (balance shown = amount due)
- **Investments** — invested vs current value, gain, monthly value snapshots
- **Assets, Loans, Udhaar** (given/taken per person, balance pending),
  recurring entries, category budgets
- **Search, CSV export per module, full JSON backup / import**
- PIN login, PWA-ready (installable; can later be wrapped as an Android app)
- Starts **empty** — first-run setup is just: add your accounts with opening
  balances, set construction budget + built-up area in More → Settings

## Install on ZimaOS

```bash
# On the ZimaOS box (terminal / SSH), in your app-data area:
cd /ZimaOS-HD/AppData        # or /DATA/AppData, whichever your box uses
git clone https://github.com/onlineid1212-gif/personal-money-hub.git
cd personal-money-hub

cp .env.example .env
nano .env                    # set APP_PIN and a real SECRET_KEY

# docker-compose.yml already points at the published image
# (ghcr.io/onlineid1212-gif/personal-money-hub:latest), so just:
docker compose up -d
```

Open **http://\<zima-ip\>:8080** on your phone, log in with your PIN, and
"Add to Home Screen" for an app-like icon.

No published image yet? `docker compose up -d --build` builds locally from
the same source (the compose file has `build: .` as fallback).

## Updating

I make a change → push to GitHub → GitHub Actions builds a new image →
you run, in the app folder on ZimaOS:

```bash
./update.sh
# …which is just:
docker compose pull && docker compose up -d
```

Your data is never touched by updates — it lives in `./data`, outside the image.

## Rollback

Images are also tagged with the commit SHA. Pin the previous one in
`docker-compose.yml`:

```yaml
image: ghcr.io/onlineid1212-gif/personal-money-hub:<previous-sha>
```

then `docker compose up -d`.

## Backup

- **Your data is one folder:** `data/` (SQLite DB `money.db` + `uploads/`
  bill photos). Copy it anywhere to back up; copy it back to restore.
- In-app: More → **Full backup (JSON)** downloads everything; re-import via
  `POST /api/import.json` (or keep the JSON as an off-box copy).

## Security notes

- Keep the GitHub repo **private**; this is personal finance software.
- **Never commit `.env`** (it's git-ignored) — PIN and SECRET_KEY live only
  on the ZimaOS box.
- Use it on your **LAN or via Tailscale only**. Do not port-forward it to
  the public internet — the PIN login is for household use, not internet
  exposure.
- Only last-4 digits of account numbers are stored, never full numbers.

## Local development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
APP_PIN=1234 DATA_DIR=/tmp/pmh-data .venv/bin/python app.py
# http://localhost:8080 — health: /health
```
