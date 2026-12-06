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
  CSV_DELIMITER      optional: force the CSV separator ("," or ";"); detected by default

Exit code: 1 when the portal answered none of the pending DU-Es (outage), so a scheduled
run shows up as failed; a single DU-E that fails is skipped and checked again next run.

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


def check_pem(data, where):
    """Exits with a clear message unless the PEM holds both a certificate and a private key."""
    text = data.decode("ascii", "replace")
    if "-----BEGIN CERTIFICATE-----" not in text:
        sys.exit(f"[error] {where}: no certificate found (expected a PEM with -----BEGIN CERTIFICATE-----)")
    if "PRIVATE KEY-----" not in text:
        sys.exit(f"[error] {where}: no private key found (the PEM needs the certificate AND its key)")
    if "ENCRYPTED PRIVATE KEY" in text or "Proc-Type: 4,ENCRYPTED" in text:
        sys.exit(f"[error] {where}: the private key is password-protected; export it without a password (see README)")


def load_certificate():
    """Return (pem_path, is_temporary). Exits if no certificate is configured.
    requests can only load a client key from a file, so a base64 secret is written to a
    private temp file (mode 600) that main() deletes on every exit path except a hard kill."""
    path = os.environ.get("CERT_PEM_PATH")
    if path:
        if not os.path.exists(path):
            sys.exit(f"[error] CERT_PEM_PATH not found: {path}")
        with open(path, "rb") as f:
            check_pem(f.read(), "CERT_PEM_PATH")
        return path, False
    b64 = os.environ.get("CERT_PEM_B64")
    if not b64:
        sys.exit("[error] set CERT_PEM_PATH or CERT_PEM_B64")
    try:
        data = base64.b64decode(b64.strip(), validate=True)
    except Exception as e:
        sys.exit(f"[error] CERT_PEM_B64 is not valid base64: {e}")
    check_pem(data, "CERT_PEM_B64")
    fd, tmp = tempfile.mkstemp(suffix=".pem")  # created with mode 600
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
    # r.headers is case-insensitive, so one lookup covers Set-Token / set-token
    jwt = r.headers.get("set-token")
    if not jwt:
        raise RuntimeError("authentication answered 200 but sent no token (set-token header)")
    csrf = r.headers.get("x-csrf-token") or jwt  # the portal accepts the JWT when it sends no CSRF token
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
            raw = r.read()
    else:
        with open(src, "rb") as f:
            raw = f.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")  # Excel "CSV" on Windows in Portuguese
    delim = os.environ.get("CSV_DELIMITER")
    if not delim:
        header = text.splitlines()[0] if text else ""
        delim = ";" if header.count(";") > header.count(",") else ","
    rows = list(csv.DictReader(io.StringIO(text), delimiter=delim))
    rows = [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in rows]
    if rows and due_col not in rows[0]:
        sys.exit(f"[error] column '{due_col}' not found (separator '{delim}'). Columns: {list(rows[0])}")
    pending, seen = [], set()
    for row in rows:
        due = "".join(row.get(due_col, "").split()).upper()  # "26br 000000001-0" -> "26BR000000001-0"
        if due and not row.get(cleared_col, "") and due not in seen:
            seen.add(due)
            pending.append(due)
    return pending


def query_due(session, cert_path, due, attempts=3):
    """Returns (data, reason, session). data is the DU-E JSON, or None with the reason it failed.
    Network errors, 401/403 (expired token), 429/5xx and non-JSON pages (maintenance) retry with
    a fresh session; 404 does not retry."""
    url = f"{PORTAL}/due/api/ext/due/numero-da-due/{due}"
    reason = ""
    for i in range(attempts):
        try:
            resp = session.get(url, timeout=30)
            # the portal rotates tokens on responses (headers are case-insensitive in requests)
            if resp.headers.get("x-csrf-token"):
                session.headers["x-csrf-token"] = resp.headers["x-csrf-token"]
            if resp.headers.get("set-token"):
                session.headers["Authorization"] = resp.headers["set-token"]
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return data, "", session
                reason = "unexpected JSON"
            else:
                reason = f"HTTP {resp.status_code}"
                if resp.status_code == 404:
                    return None, "HTTP 404 (DU-E not found)", session
        except ValueError:
            reason = "answer is not JSON (portal under maintenance?)"
        except requests.exceptions.RequestException as e:
            reason = f"connection: {type(e).__name__}"
        if i == attempts - 1:
            break
        print(f"   attempt {i + 1}/{attempts} failed ({reason}), retrying")
        time.sleep(5 * (i + 1))
        try:
            session = authenticate(cert_path)
        except RuntimeError as e:
            reason = f"re-authentication failed: {e}"
    return None, reason, session


def status_of(data):
    raw = data.get("situacaoDUE") or data.get("situacao") or data.get("situacaoAtual") or ""
    return str(raw.get("descricao", raw) if isinstance(raw, dict) else raw).upper()


def cleared_date(data):
    """Clearance date as dd/mm/yyyy, or None when the API doesn't send a readable one
    (never guessed: a wrong date would be written to your sheet)."""
    raw = str(data.get("dataDaAverbacao") or "").strip()
    for fmt, size in (("%Y-%m-%d", 10), ("%d/%m/%Y", 10)):
        try:
            return datetime.strptime(raw[:size], fmt).strftime("%d/%m/%Y")
        except ValueError:
            pass
    return None


def report(due, date, status):
    webhook = os.environ.get("WEBHOOK_URL")
    out = os.environ.get("OUTPUT_CSV")
    note = ""
    if webhook:
        # the URL often carries a token (Apps Script, n8n): it is never printed
        for attempt in range(2):
            try:
                r = requests.post(webhook, json={"due": due, "data_atualizacao": date}, timeout=30)
                note = f" | webhook: HTTP {r.status_code}"
                if r.status_code < 500:
                    break
            except requests.exceptions.RequestException as e:
                note = f" | webhook failed: {type(e).__name__}"
            time.sleep(3)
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
        answered = 0
        for due in pending:
            print(f"- {due}")
            data, reason, session = query_due(session, cert_path, due)
            if data is None:
                print(f"   skipped ({reason}); checked again next run")
                continue
            answered += 1
            status = status_of(data)
            if "AVERBADA" in status:
                date = cleared_date(data)
                if date:
                    report(due, date, status)
                else:
                    print(f"   {status}, but the portal sent no clearance date; checked again next run")
            else:
                print(f"   {status or 'checked'}: not cleared yet")
            time.sleep(1.5)
        if pending and answered == 0:
            raise RuntimeError(f"the portal answered none of the {len(pending)} DU-E(s); nothing was lost, the next run checks them again")
        print(f"Done: {answered} of {len(pending)} DU-E(s) checked.")
    except RuntimeError as e:
        sys.exit(f"[error] {e}")
    finally:
        if temporary:
            os.remove(cert_path)


if __name__ == "__main__":
    main()
