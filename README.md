# App Store Connect report

A small command-line tool that reads your App Store Connect account through the official
[App Store Connect API](https://developer.apple.com/documentation/appstoreconnectapi) and
produces a read-only report for every app: App Store versions, builds, TestFlight groups and
activity, review submissions, customer ratings, downloads and sales, in-app purchase counts,
availability and price, age rating and content rights.

Output formats: a self-contained HTML dashboard (default), plain text, or JSON.

The tool never changes anything in App Store Connect: its HTTP client refuses every method
except GET.

## Requirements

- Python 3.9 or newer
- [`cryptography`](https://pypi.org/project/cryptography/) (ES256 signing of the API token) and
  [`certifi`](https://pypi.org/project/certifi/) (CA bundle); `run_report.sh` installs both into
  a local `.venv`
- An App Store Connect API key (issuer ID, key ID, `.p8` private key)

## Quick start

```sh
cp .env.example .env
chmod 600 .env
# edit .env: VENDOR_NUMBER, ASC_ISSUER_ID, ASC_KEY_ID, ASC_PRIVATE_KEY
./run_report.sh
open output/latest.html        # macOS; use xdg-open on Linux
```

`run_report.sh` creates `.venv` on first use, reinstalls `requirements.txt` only when it changes,
points `SSL_CERT_FILE` at certifi's CA bundle (unless already set) and runs `asc_report.py`.
Setup messages go to stderr, so `--json` output on stdout stays clean. Set
`PYTHON=/path/to/python3` to choose the interpreter.

```sh
./run_report.sh                              # HTML into output/ (also output/latest.html)
./run_report.sh --text                       # plain text in the terminal
./run_report.sh --json --out report.json     # JSON file
./run_report.sh --bundle-id com.example.app --no-reviews
```

The wrapper adds `--html` unless you pass `--html`, `--json`, `--out`, `--selftest`,
`--help`/`-h` or `--text`. `--text` is wrapper-only and is not passed to `asc_report.py`.
Inside an existing virtualenv you can also run `python asc_report.py [options]` directly; its
default output is plain text.

## Options

| Option | Description |
| --- | --- |
| `--text` | (`run_report.sh` only) plain text report on stdout instead of the default HTML |
| `--html [FILE]` | write the HTML dashboard to FILE; without FILE to `output/asc-report-YYYYMMDD-HHMMSS.html` and `output/latest.html`. Alone it prints nothing on stdout |
| `--json` | print the collected data as JSON |
| `--out FILE` | write the text or JSON output to FILE |
| `--bundle-id ID` | only this app (repeatable) |
| `--no-reviews` | skip customer reviews (the slowest section) |
| `--no-sales` | skip the Sales and Trends section |
| `--sales-days N` | daily sales reports to read, ending yesterday in US Pacific time (default 30, 1 to 90) |
| `--vendor-number N` | Sales and Trends vendor number (default: `VENDOR_NUMBER`) |
| `--selftest` | offline checks, no network |

Exit codes: `0` success (also when some sections are n/a), `1` unexpected error or unknown
bundle ID, `2` setup problem (missing, incomplete or invalid credentials, key rejected,
`cryptography` missing).

## Credentials

Create a key in App Store Connect under **Users and Access > Integrations > App Store Connect
API**. The issuer ID is shown above the key list, the key ID in the key's row, and the `.p8`
file can be downloaded only once. The vendor number is shown in **Sales and Trends** or
**Payments and Financial Reports**.

Credentials come from exactly two sources, in order of precedence:

1. Environment variables `ASC_ISSUER_ID`, `ASC_KEY_ID`, `ASC_PRIVATE_KEY`. The private key is
   the `.p8` PEM text, with real newlines or literal `\n` escapes.
2. The same keys in `.env` next to the script. A value from `.env` never overrides a variable
   that is already set in the environment. The loader supports `#` comments, blank lines,
   `export KEY=value`, single quotes (literal) and double quotes (`\n` expanded; a
   double-quoted value may span several lines).

If none of the three variables is set, the tool exits with code 2, lists all three names and
asks you to copy `.env.example` to `.env`. If only some are set, it exits 2 and names the
missing variables. Values are validated (key ID: 1 to 32 letters and digits; issuer ID: no whitespace;
private key: an EC P-256 PEM) and never appear in messages.

`.env` format (see `.env.example`):

```sh
VENDOR_NUMBER=12345678
ASC_ISSUER_ID=00000000-0000-0000-0000-000000000000
ASC_KEY_ID=ABCDE12345
ASC_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\nPASTE_KEY_BODY\n-----END PRIVATE KEY-----"
```

Vendor number precedence: `--vendor-number`, then `VENDOR_NUMBER` from the environment, then
from `.env`. Without one, the sales section shows n/a and the rest of the report is unaffected.

### Role of the API key

API keys cannot be limited to read-only access, so use a dedicated key with the smallest role
that covers what you need (verify in your account, Apple's role permissions change):

- Sales and downloads (Sales and Trends reports): Sales, Finance or Admin.
- Apps, versions, builds, TestFlight, reviews, availability, age rating: App Manager or a
  Developer-level role.

Sections that the key's role cannot read show as `n/a (forbidden, HTTP 403)`.

## Security

- GET only: the client raises on any other HTTP method and only talks to
  `api.appstoreconnect.apple.com`.
- The private key stays in memory. It is never written to disk, printed, logged, put in argv
  or passed to a child process, and `ASC_PRIVATE_KEY` is removed from the process environment
  once the API client is built. The token, issuer ID and key ID are not printed or included in
  any output.
- Errors are printed as one line without a traceback.
- Response bodies are capped at 20 MB, and decompressed sales reports at 20 MB.
- All values in the HTML report are escaped; the page loads no external resources.
- `.env`, `*.p8` and `*.pem` are in `.gitignore`. Never commit them. Keep `.env` at mode 0600.
- If a key ever leaks, revoke it in App Store Connect right away and create a new one.
- Reports contain business data (app names, downloads, proceeds), so `output/` is gitignored
  too. Review before sharing a report.

## Data notes

- Sales and Trends reports are vendor-wide daily reports (US Pacific calendar days). Rows are
  assigned to an app by Apple Identifier, else by SKU or Parent Identifier.
- Apple publishes the daily report for the Americas by about 5 am Pacific Time, so yesterday
  (and before 5 am also the day before) is often not available yet. Such days are shown as
  "not published", not as errors. Apple may also revise numbers later.
- "Downloads" means first-time downloads plus redownloads (updates excluded), based on Apple's
  [product type identifiers](https://developer.apple.com/help/app-store-connect/reference/product-type-identifiers).
  Proceeds are units multiplied by the per-unit developer proceeds, per currency.
- App Store analytics apply privacy thresholds, so small counts may be withheld. Treat small
  numbers as approximate.
- TestFlight tester metrics cover the last 30 days (`period=P30D`). Per-build metrics use a
  window chosen by Apple; the report shows its start and end. Nothing is estimated when Apple
  returns no data.

## Selftest

```sh
./run_report.sh --selftest
```

Runs offline with throwaway keys: JWT signing and verification, the GET-only guard, response
and gzip size limits, sales report parsing, `.env` parsing, credential precedence and partial
sets, missing credentials, redaction of credentials in errors and outputs, and HTML escaping.

## Troubleshooting

- **`CERTIFICATE_VERIFY_FAILED`**: Python cannot find a CA bundle (common with the python.org
  macOS installer). `run_report.sh` sets `SSL_CERT_FILE` from `certifi`; when running the script
  directly, set it yourself or run `Install Certificates.command`.
- **HTTP 401 / "rejected the key"**: the issuer ID or key ID does not match the private key, or
  the key was revoked.
- **HTTP 403 in some sections**: the key's role has no access to that data; see
  [Role of the API key](#role-of-the-api-key).
- **"no vendor number"**: set `VENDOR_NUMBER` in `.env` or pass `--vendor-number`.
- **"no App Store Connect credentials"**: copy `.env.example` to `.env` and fill in
  `ASC_ISSUER_ID`, `ASC_KEY_ID` and `ASC_PRIVATE_KEY`, or export them in the environment.
- **Incomplete credentials**: the message names the missing variables; set all three.

## Disclaimer

This project is not affiliated with, endorsed by or sponsored by Apple Inc. App Store Connect
is a trademark of Apple Inc.

## License

This project is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE)
(<https://polyformproject.org/licenses/noncommercial/1.0.0>).

- **Free** for any noncommercial purpose: personal use, research, study, hobby projects, and
  use by charities, educational institutions, public research and government organizations.
- **Not free for commercial use.** Using the software in or for a business needs a separate
  commercial license from the copyright holder.

This is a source-available license, not an OSI-approved open source license.
