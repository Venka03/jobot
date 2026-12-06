# Zurich JobBot

A private Telegram bot that discovers job offers, matches configured preferences and verified CV facts, prepares a tailored CV and motivation letter, and submits applications through configured email or browser routes. Zurich is the initial search region. Personal details, sources, and credentials are placeholders.

**Nothing is sent in the default configuration.** The offline demo works without Telegram, an AI key, or a job-site account. This process must remain running to search on schedule.

## Quick start on Windows

From this project folder:

```powershell
.\scripts\setup.ps1
.\.venv\Scripts\python.exe -m jobbot demo
.\.venv\Scripts\python.exe -m jobbot doctor
```

Or install manually with Python 3.11+:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,browser]"
Copy-Item .env.example .env
Copy-Item personal/profile.example.json personal/profile.json
Copy-Item personal/documents.example.json personal/documents.json
Copy-Item personal/cv/base.example.tex personal/cv/base.tex
```

The demo writes fictional application documents and its own database under `output/demo-<timestamp>/`. It never changes your profile, contacts employers, or uses the AI API. Open its `packets/<job-id>/<version>/cv.pdf`, `motivation_letter.pdf`, and LaTeX sources to inspect the output.

## Fill in these placeholders later

| File/folder | Purpose |
| --- | --- |
| `personal/profile.json` | Contact details, exact CV facts, and form answers |
| `personal/cv/base.tex` | Your original LaTeX CV and its local assets |
| `personal/documents/` | Degree certificates, references, and other files |
| `personal/documents.json` | Explicit attachment catalog; enables each allowed file |
| `config.toml` | Regions, role titles, keywords, feeds, employer application routes |
| `.env` | Telegram, optional AI, and SMTP credentials |
| `data/` | SQLite discovery history, submission states, Telegram notification queue |
| `output/` | Versioned job snapshots, documents, hashes, and receipts |

Each fact needs a unique ID, a section/category, exact factual wording, optional matching tags, and `verified: true`. Set `is_placeholder` to `false` after filling the profile. Example syntax (replace with your own true details):

```json
{
  "id": "project_1",
  "category": "Projects",
  "text": "A complete, truthful statement with project context and dates.",
  "tags": ["a real skill"],
  "verified": true
}
```

No personal history is inferred from chat. Unverified facts and placeholder statements are excluded. The AI can select and order facts and draft a restrained paragraph of interest. Biographical claims are rendered verbatim from verified facts. With AI disabled, English letters use a deterministic template. Other letter languages require customizing the template in `documents.py`; `ai.letter_language` controls only the generated motivation paragraph.

The `%%JOBBOT_CONTENT%%` marker in the LaTeX CV is replaced with relevant facts grouped into sections. `%%JOBBOT_NAME%%` and `%%JOBBOT_CONTACT%%` are optional contact markers. Without the content marker, your existing CV is retained and a warning is recorded. Copy all referenced `.sty`, image, and other local assets beside your CV. For a CV with fixed experience/education, place the content marker only where an additional tailored section belongs; do not duplicate the same content in both places.

`pdf_engine = "auto"` uses installed `pdflatex` or `tectonic`, disabling shell execution. A compiler failure blocks preparation instead of silently changing the CV. If no compiler exists, the bot creates a plain PDF from selected facts and retains the `.tex` sources. `pdf_engine = "reportlab"` explicitly selects that plain layout. Install and test your LaTeX compiler/package cache separately; Tectonic may need to download packages on its first run. Use `pdflatex` or `tectonic` explicitly if preserving your supplied LaTeX layout is mandatory.

## Telegram setup and usage

1. Create a bot with Telegram's [BotFather](https://t.me/BotFather) and put its token in `.env`.
2. Start a private chat with it. To find your numeric chat ID locally, leave `TELEGRAM_CHAT_ID` blank initially, send the bot a message, and use the Telegram API `getUpdates` endpoint from a private local tool. Do not post the token or the response publicly. The bot will not run until you configure a positive private chat ID.
3. Set `TELEGRAM_CHAT_ID` in `.env`, then run:

```powershell
.\scripts\run.ps1
```

Only that private chat is accepted; groups and other users are ignored. Updates use Telegram long polling, so no inbound port or public web server is needed. Disable an existing webhook before using the bot. Commands:

| Command | Result |
| --- | --- |
| `/status` | Setup gaps, search region, operating mode, and totals |
| `/scan` | Search now |
| `/jobs`, `/show ID` | Job IDs, offer links, scores, and states |
| `/documents ID` | Download the exact prepared attachments |
| `/apply ID` | Submit a prepared packet when live mode is enabled |
| `/retry ID` | Rebuild documents after fixing missing facts/files |
| `/reject ID` | Exclude an offer |
| `/pause`, `/resume` | Pause or resume submissions |
| `/reconcile ID submitted` | Confirm an uncertain send after checking externally |
| `/reconcile ID retry` | Allow retry after confirming no application was sent |

After a confirmed submission, the bot reports the offer URL, employer, route result/receipt, and every attached filename. Email status means the SMTP server accepted the message for delivery; it does not prove receipt by the recruiter. In dry run the message says `DRY_RUN`, not `SUBMITTED`. Telegram notifications are persisted and retried independently of applications, so a Telegram outage does not resubmit an application. An interrupted notification may be delivered twice.

## Job discovery and matching

Enable sources in `config.toml`. Supported adapters:

- **Greenhouse:** public job-board JSON, configured with a company board token.
- **Lever:** public postings JSON, configured with a company site name and global/EU region; pagination is supported.
- **JSON-LD:** `JobPosting` structured data from a career page. Optionally follow job links selected by `link_selector`.
- **RSS/Atom:** configured feeds. Set `company` and, for a region-specific feed without location metadata, `location` on the source.

These sources require configuration; the project does not claim to search every job board. There is no universal public index of every Zurich vacancy. A site that requires JavaScript to expose offers needs its own discovery adapter or an accessible feed. Scraping checks `robots.txt`, waits between requests, validates redirects, and limits page sizes. Blocked or inaccessible sources produce an error notification. It does not bypass access controls.

Set `search.roles` to title phrases you want. Matching applies the region aliases, role phrases, excluded terms/employers, publication age when supplied, expiration, and verified skill tags. The score is an explainable keyword ranking, **not a guarantee of qualification**. Zurich matching is based on location text, not a geographic radius. Add nearby towns explicitly to `regions`. Remote inclusion is opt-in and does not establish eligibility to work remotely from Switzerland. Original publication dates are not invented from an ATS update timestamp. An offer without a publication date counts as new on first discovery. URLs are normalized and stored so the same offer is not submitted twice, including when its offer and application URLs appear in different sources.

## Automatic applications

Each employer needs an enabled route in `config.toml`, bound to its exact offer/application hostname:

- **Email:** configure a recruiting address taken from the employer's application instructions. Fill SMTP settings in `.env`. The bot sends all selected PDFs/documents and keeps the `.eml` and message ID.
- **Browser:** configure CSS selectors for the form, fields, uploads, explicit checkboxes/selects, submit button, and success evidence. Install Chromium first:

```powershell
.\.venv\Scripts\python.exe -m playwright install chromium
```

Browser routes support a single-page application form. Multi-step portals, embedded frames, existing login sessions, custom widgets, CAPTCHAs, or changed forms need additional adapter work or manual submission. Required unknown fields stop the application. Consent boxes are only checked when you explicitly configure them. Every selected attachment needs an upload mapping. A success marker must appear after submit or the configured success URL must be reached; otherwise the state is `delivery_uncertain`. Screenshots are saved locally for diagnosis.

Greenhouse and Lever public APIs are used for **discovery**. Their direct application POST APIs require credentials controlled by employers, so this bot does not pretend those are available to an applicant. Use an employer's hosted form through a configured browser route, or a recruiting email explicitly offered by the employer. Official references: [Greenhouse Job Board API](https://docs.greenhouse.io/job-board.html), [Lever Postings API](https://github.com/lever/postings-api), [Playwright input actions](https://playwright.dev/python/docs/input).

Operating modes:

- `dry_run`: generate documents and previews only (default).
- `review`: generate documents, then submit when you send `/apply ID`.
- `auto`: automatically submit matching, complete applications through configured routes.

For live operation, fill the placeholders, enable sources and routes, set the mode, then explicitly launch with the live environment gate:

```powershell
$env:JOBBOT_LIVE = '1'
.\scripts\run.ps1
```

The default cap is five submissions per Zurich calendar day, including uncertain attempts. The bot reserves quota and writes the submission intent before sending. A process crash during submission becomes `delivery_uncertain` after restart. It is never retried until you reconcile it. Rejected and submitted jobs remain excluded. `/pause` cannot cancel a message or form already being submitted.

Attachments are selected from the enabled manifest, never by uploading the whole directory. Use `always_attach` for a document you always want included; `required` makes that document mandatory for every application. Explicit document requests in the offer are detected using known phrases, manifest keywords, and the optional AI plan. Missing or disabled required files stop preparation. The keyword detector cannot understand every employer requirement; configure manifest keywords and use review mode until your sources and routes have been validated.

## Optional AI

Set `ai.enabled = true` and fill `OPENAI_API_KEY` and `OPENAI_MODEL`. The bot uses the [OpenAI Responses API with Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=responses). Verified fact text, candidate answer fields, document descriptions, and the job description are sent to the API; certificate contents, passwords, phone, and applicant email are not included in that request. Do not put secrets in candidate answer fields. Response storage is disabled, and calls per scan are capped. Model availability and API pricing depend on your account.

AI-selected fact IDs are validated locally, and AI receives no tools or authority to choose recipients or alter application routes. Job pages are treated as untrusted data. The motivational paragraph is generated prose and should be checked during initial review-mode use.

## Development

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check src tests
```

CLI commands also include `scan`, `jobs`, `prepare ID`, `apply ID`, and `reconcile ID submitted|not_submitted`. Use `--config PATH` before the command to select another workspace. One process owns a workspace at a time; while the bot runs, use Telegram commands. Personal files, credentials, generated documents, database, receipts, and screenshots stay local and should be backed up privately. No real application is sent by the test suite.

