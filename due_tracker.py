"""siscomex-due-tracker: watch Brazilian export declarations (DU-E) until they are cleared ("averbada").

Reads pending DU-E numbers from a CSV (local file or URL, e.g. a Google Sheets CSV export),
queries each one on Portal Único Siscomex with your e-CNPJ/e-CPF A1 certificate (mTLS),
and, when a DU-E is cleared, reports the clearance date: printed, written to a CSV, and/or
POSTed to a webhook (Apps Script, n8n, Zapier...).

Configuration (environment variables):
  DUE_SOURCE         CSV path or URL with the DU-Es (required)
  DUE_COLUMN         column with the DU-E number (default: "DU-e")
  CLEARED_COLUMN     column that is empty while not cleared (default: "Averbação");
                     rows with a DU-E and an empty value here are checked
  CERT_PEM_PATH      path to the certificate + private key in PEM format, or
  CERT_PEM_B64       the same PEM, base64-encoded (handy for CI secrets)
  ROLE_TYPE          Siscomex profile (default: IMPEXP)
  WEBHOOK_URL        optional: POST {"due": ..., "data_atualizacao": "dd/mm/yyyy"} for each cleared DU-E
  OUTPUT_CSV         optional: append "due,cleared_on,status" lines to this file

Usage:  python due_tracker.py
"""
import base64
import csv
import io
import json
import os
import sys
import tempfile
import time
import urllib.request
from datetime import datetime

import requests

PORTAL = "https://portalunico.siscomex.gov.br"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
ROLE_TYPE = os.environ.get("ROLE_TYPE", "IMPEXP")


def load_certificate():
    """Return (pem_path, is_temporary). Exits if no certificate is configured."""
    path = os.environ.get("CERT_PEM_PATH")
    if path:
        if not os.path.exists(path):
            sys.exit(f"[error] CERT_PEM_PATH not found: {path}")
        return path, False
    b64 = os.environ.get("CERT_PEM_B64")
    if not b64:
        sys.exit("[error] set CERT_PEM_PATH or CERT_PEM_B64")
    try:
        data = base64.b64decode(b64.strip(), validate=True)
    except Exception as e:
        sys.exit(f"[error] CERT_PEM_B64 is not valid base64: {e}")
    fd, tmp = tempfile.mkstemp(suffix=".pem")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o600)
    return tmp, True


def authenticate(cert_path):
    """Opens an authenticated Portal Único session (mTLS -> JWT + CSRF token)."""
    session = requests.Session()
    session.cert = cert_path
    try:
        r = session.post(f"{PORTAL}/portal/api/autenticar", headers={"Role-Type": ROLE_TYPE, "User-Agent": UA}, timeout=30)
    except requests.exceptions.SSLError as e:
        raise RuntimeError(f"TLS/certificate error (is the PEM a valid certificate + private key?): {e}")
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"could not reach Portal Único: {e}")
    if r.status_code != 200:
        raise RuntimeError(f"authentication failed: HTTP {r.status_code} {r.text[:300]}")
    jwt = r.headers.get("set-token") or r.headers.get("Set-Token")
    csrf = r.headers.get("x-csrf-token") or r.headers.get("X-CSRF-Token") or jwt
    session.headers.update({
        "Authorization": jwt,
        "x-csrf-token": csrf,
        "Role-Type": ROLE_TYPE,
        "Accept": "application/json",
        "User-Agent": UA,
    })
    return session


def read_pending():
    """DU-E numbers that have no clearance date yet, from DUE_SOURCE."""
    src = os.environ.get("DUE_SOURCE")
    if not src:
        sys.exit("[error] set DUE_SOURCE to a CSV file or URL")
    due_col = os.environ.get("DUE_COLUMN", "DU-e")
    cleared_col = os.environ.get("CLEARED_COLUMN", "Averbação")
    if src.startswith(("http://", "https://")):
        with urllib.request.urlopen(src, timeout=60) as r:
            text = r.read().decode("utf-8-sig")
    else:
        with open(src, encoding="utf-8-sig") as f:
            text = f.read()
    rows = list(csv.DictReader(io.StringIO(text)))
    rows = [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in rows]
    if rows and due_col not in rows[0]:
        sys.exit(f"[error] column '{due_col}' not found. Columns: {list(rows[0])}")
    pending, seen = [], set()
    for row in rows:
        due = row.get(due_col, "")
        if due and not row.get(cleared_col, "") and due not in seen:
            seen.add(due)
            pending.append(due)
    return pending


def query_due(session, cert_path, due, attempts=3):
    """Returns (response, session); re-authenticates on network errors."""
    url = f"{PORTAL}/due/api/ext/due/numero-da-due/{due}"
    for i in range(attempts):
        try:
            return session.get(url, timeout=15), session
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            print(f"   unstable connection, attempt {i + 1}/{attempts}")
            time.sleep(3)
            try:
                session = authenticate(cert_path)
            except Exception:
                pass
    return None, session


def status_of(data):
    raw = data.get("situacaoDUE") or data.get("situacao") or data.get("situacaoAtual") or ""
    return str(raw.get("descricao", raw) if isinstance(raw, dict) else raw).upper()


def cleared_date(data):
    """Clearance date as dd/mm/yyyy (today if the API doesn't send it)."""
    raw = data.get("dataDaAverbacao")
    if raw:
        try:
            y, m, d = str(raw).split("T")[0].split("-")
            return f"{d}/{m}/{y}"
        except ValueError:
            pass
    return datetime.now().strftime("%d/%m/%Y")


def report(due, date, status):
    webhook = os.environ.get("WEBHOOK_URL")
    out = os.environ.get("OUTPUT_CSV")
    note = ""
    if webhook:
        r = requests.post(webhook, json={"due": due, "data_atualizacao": date}, timeout=30)
        note = f" | webhook: HTTP {r.status_code}"
    if out:
        new = not os.path.exists(out)
        with open(out, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["due", "cleared_on", "status"])
            w.writerow([due, date, status])
    print(f"   CLEARED on {date}{note}")


def main():
    cert_path, temporary = load_certificate()
    try:
        session = authenticate(cert_path)
        print("Authenticated on Portal Único Siscomex.")
        pending = read_pending()
        print(f"{len(pending)} pending DU-E(s).")
        for due in pending:
            print(f"- {due}")
            resp, session = query_due(session, cert_path, due)
            if resp is None or resp.status_code != 200:
                print(f"   error: {resp.status_code if resp is not None else 'timeout'}")
                continue
            # the portal rotates tokens on every response
            if "x-csrf-token" in resp.headers:
                session.headers["x-csrf-token"] = resp.headers["x-csrf-token"]
            if "set-token" in resp.headers:
                session.headers["Authorization"] = resp.headers["set-token"]
            data = resp.json()
            status = status_of(data)
            if "AVERBADA" in status:
                report(due, cleared_date(data), status)
            else:
                print(f"   {status or 'checked'}: not cleared yet")
            time.sleep(1.5)
    except RuntimeError as e:
        sys.exit(f"[error] {e}")
    finally:
        if temporary:
            os.remove(cert_path)


if __name__ == "__main__":
    main()
