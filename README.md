# siscomex-due-tracker

Watches Brazilian **export declarations (DU-E)** on [Portal Único Siscomex](https://portalunico.siscomex.gov.br) until they are **cleared** (*averbada*), then records the clearance date: printed to the console, appended to a CSV, and/or sent to a webhook (Google Apps Script, n8n, Zapier…).

No more opening the portal every morning to check one DU-E at a time.

> 🇧🇷 *Robô que consulta as DU-Es pendentes no Portal Único com o seu certificado A1 e devolve a data de averbação para a sua planilha ou sistema.*

## How it works

1. Reads the DU-E numbers from a CSV (a local file or a URL, e.g. a Google Sheets "export as CSV" link). A row is **pending** when it has a DU-E number and an empty clearance column.
2. Authenticates on Portal Único with your **e-CNPJ / e-CPF A1 certificate** (mutual TLS) and handles the JWT + CSRF tokens the portal rotates on every response.
3. Queries each pending DU-E. If the status is *AVERBADA*, it reports the clearance date (`dataDaAverbacao`).
4. Retries and re-authenticates by itself when the connection drops.

## Setup

```bash
pip install -r requirements.txt
```

Convert your A1 certificate (`.pfx`) to PEM, with the certificate and the private key in one file:

```bash
openssl pkcs12 -in certificate.pfx -out certificate.pem -nodes
```

> ⚠️ The PEM holds your **unencrypted private key**. Keep it out of the repo (it's in `.gitignore`), and in CI use a secret.

## Usage

```bash
export DUE_SOURCE="https://docs.google.com/spreadsheets/d/<ID>/export?format=csv&gid=<GID>"
export CERT_PEM_PATH=./certificate.pem
export WEBHOOK_URL="https://script.google.com/macros/s/<ID>/exec"   # optional
python due_tracker.py
```

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `DUE_SOURCE` | ✅ | — | CSV file path or URL |
| `DUE_COLUMN` | | `DU-e` | Column with the DU-E number |
| `CLEARED_COLUMN` | | `Averbação` | Column that stays empty until the DU-E is cleared |
| `CERT_PEM_PATH` | one of the two | — | PEM file (certificate + private key) |
| `CERT_PEM_B64` | one of the two | — | Same PEM, base64-encoded (for CI secrets); written to a temp file with `0600` permissions and deleted at the end |
| `ROLE_TYPE` | | `IMPEXP` | Portal Único profile |
| `WEBHOOK_URL` | | — | Receives `POST {"due": "26BR…", "data_atualizacao": "dd/mm/yyyy"}` per cleared DU-E |
| `OUTPUT_CSV` | | — | Appends `due,cleared_on,status` |

## Run it on a schedule (GitHub Actions)

[`.github/workflows/check-dues.yml`](.github/workflows/check-dues.yml) runs it every weekday morning. Add the repository secrets `CERT_PEM_B64` (`base64 -w0 certificate.pem`), `DUE_SOURCE` and, optionally, `WEBHOOK_URL`.

> Run it in a **private** repository or fork: the run logs show the DU-E numbers.

## Receiving the date in Google Sheets

A minimal Apps Script web app (deploy as *Web app*, access: *Anyone*) that writes the date next to the DU-E:

```javascript
function doPost(e) {
  const { due, data_atualizacao } = JSON.parse(e.postData.contents);
  const sheet = SpreadsheetApp.getActive().getSheetByName('DU-Es');
  const values = sheet.getDataRange().getValues();
  const head = values[0];
  const dueCol = head.indexOf('DU-e'), dateCol = head.indexOf('Averbação');
  for (let r = 1; r < values.length; r++) {
    if (String(values[r][dueCol]).trim() === String(due).trim()) {
      sheet.getRange(r + 1, dateCol + 1).setValue(data_atualizacao);
      return ContentService.createTextOutput('ok');
    }
  }
  return ContentService.createTextOutput('not found');
}
```

Anyone with the web app URL can call it, so keep the URL secret (store it as a secret, never in code).

## License

[MIT](LICENSE)
