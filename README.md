# Zurich JobBot

A private Telegram bot that discovers job offers, matches configured preferences and verified CV facts, prepares a tailored CV and motivation letter, and submits applications through configured email or browser routes. Zurich is the initial search region. Personal details, sources, and credentials are placeholders.

**Nothing is sent in the default configuration.** The offline demo works without Telegram, an AI key, or a job-site account. This process must remain running to search on schedule.

## Run locally on macOS or Windows

Each installation serves one Telegram owner and stores its own profile, files and SQLite history. Use Python 3.11 or newer. Keep the computer awake and the process running for scheduled discovery.

| Step | macOS Terminal | Windows PowerShell |
| --- | --- | --- |
| Install from this directory | `sh scripts/setup.sh` | `.\scripts\setup.ps1` |
| Install Chromium for browser applications | `.venv/bin/python -m playwright install chromium` | `.\.venv\Scripts\python.exe -m playwright install chromium` |
| Start the bot | `.venv/bin/python -m jobbot run` | `.\scripts\run.ps1` |
| Try a fictional offline application | `.venv/bin/python -m jobbot demo` | `.\.venv\Scripts\python.exe -m jobbot demo` |

Before starting, create a bot with [BotFather](https://t.me/BotFather) and put its token in `TELEGRAM_BOT_TOKEN` in the local `.env`. Leave `TELEGRAM_CHAT_ID` blank on first use. Open the pairing link printed in your terminal, using your own Telegram account, and press Start. The bot saves that private chat ID. If you already set the chat ID, send `/start` there. An existing webhook must be disabled for Telegram long phowolling.

For ChatGPT tailoring, JobBot looks for the native Codex CLI on PATH. On macOS it also checks the ChatGPT app in `/Applications` and `~/Applications` for its bundled CLI. JobBot reuses that CLI’s ChatGPT sign-in. If sign-in is needed, run the executable listed under `codex_cli` in `jobbot doctor` with the argument `login` and choose ChatGPT in the browser. `codex login status` should report ChatGPT. JobBot calls the CLI with a JSON schema in a temporary directory. API-key users can put `OPENAI_API_KEY` in the local `.env`. The offline option uses local rules and templates. [Codex authentication](https://developers.openai.com/codex/auth) · [Non-interactive mode](https://developers.openai.com/codex/noninteractive)

## Set up your search in Telegram

1. Upload your LaTeX CV, a PDF captioned `cv`, or both. Add supporting documents with a kind as the caption, such as `degree_certificate`, `transcript` or `references`. Finish with `/done`. Each file can be up to 15 MB.
2. If you supplied a CV PDF, choose whether the bot may use that exact PDF when all verified facts are selected in their original order. Other applications receive a generated CV. For your own LaTeX layout, add `%%JOBBOT_CONTENT%%` where tailored sections belong. An unmarked CV is kept as source material and uses the standard layout for generated versions. Place any custom LaTeX assets beside the active template listed in `personal/jobbot-setup.json`.
3. Optionally add your LinkedIn profile URL to your contact details. Paste selected activity or upload individual LinkedIn export files such as `Skills.csv`, `Shares.csv` and `Events.csv`. The bot uses the content you supply to suggest roles. A URL alone provides no access to private activity. [Download LinkedIn account data](https://www.linkedin.com/help/learning/answer/a1340649)
4. Select `chatgpt`, `api` or `offline`. With either online choice, the analysis sends extracted CV text and the selected activity to the provider. Review the proposed factual statements, accept them by number, or supply replacements. For a scanned PDF, the LaTeX source or manually entered facts supply the text. Enter your contact details when prompted.
5. Rank suggested titles and add your own. For example, a mathematics profile can explore quantitative finance, software engineering, research and insurance. Select employment types and rank work arrangements separately. A list containing `hybrid Munich` and `remote Worldwide` matches Munich hybrid roles and explicitly worldwide remote roles. Country-restricted remote listings need a matching regional preference. The default is `local Zurich`.
6. Choose employer boards alongside the regional search. The proposed boards are Qube Research & Technologies and Digital Asset. You can enter different Greenhouse or Lever boards. Regional discovery searches jobs.ch by city and role, reads Arbeitnow, and adds Himalayas for remote preferences. Each scan has bounded coverage and depends on what the sources publish.
7. Select `dry_run`, `review` or `auto`. Finishing setup starts scanning. For live applications, also set `JOBBOT_LIVE=1` in the launch environment or local `.env` and restart the process. Submission supports standard Greenhouse hosted forms and email or browser routes you configure. A listing on an aggregator can require a separate employer route. Unsupported forms, missing answers and access challenges appear in Telegram for follow-up.

Setup resumes after a restart. Use `/setup` to replace the active profile and preferences, or `/cancel` to discard an unfinished setup. Chat-generated settings are stored in `personal/jobbot-setup.json`; its paths point to the active profile, template and attachment manifest. The bot merges those settings with `config.toml` on startup. Configured employer sources and routes remain available.

When a job needs a missing certificate, the bot gives you an upload caption such as `/attach abc123def456 degree_certificate`. Send the document with that caption to add it to your catalog and retry the application. After a confirmed submission, the chat receives the offer link, receipt and copies of the files used. Send `/feedback JOB_ID your comments` to guide future AI drafts. Feedback is associated with that packet and never changes an application already sent.

## Manual configuration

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

**LinkedIn positions.** The included `config.toml` enables a LinkedIn source backed by TheirStack. To activate it, add `THEIRSTACK_API_KEY=your_key` to the local `.env` and restart JobBot. Existing profiles work immediately. In Telegram, `/status` shows whether the key is configured; `/scan` runs discovery. Your LinkedIn profile URL and activity exports are used separately during onboarding. [Get a TheirStack API key](https://app.theirstack.com/settings/api)

The source sends role phrases and location filters to TheirStack and searches remote and local preferences separately. Each scan requests up to **10 results total** across these searches. TheirStack charges API credits per result. JobBot resumes pagination after restarting and checks new discoveries after completing a search window. The feed covers LinkedIn postings in the provider’s index. Your employment filters, CV checks, application mode and daily submission cap apply as usual. Eligible postings with a supported employer route can proceed automatically. LinkedIn-only applications require manual submission through the posting link. [Provider API reference](https://api.theirstack.com/openapi)

Enable sources in `config.toml`. Supported adapters:

- **Greenhouse:** public job-board JSON, configured with a company board token.
- **Lever:** public postings JSON, configured with a company site name and global/EU region; pagination is supported.
- **JSON-LD:** `JobPosting` structured data from a career page. Optionally follow job links selected by `link_selector`.
- **RSS/Atom:** configured feeds. Set `company` and, for a region-specific feed without location metadata, `location` on the source.

These sources require configuration; the project does not claim to search every job board. There is no universal public index of every Zurich vacancy. A site that requires JavaScript to expose offers needs its own discovery adapter or an accessible feed. Scraping checks `robots.txt`, waits between requests, validates redirects, and limits page sizes. Blocked or inaccessible sources produce an error notification. It does not bypass access controls.

Set `search.roles` to title phrases you want. Matching applies the region aliases, role phrases, excluded terms/employers, publication age when supplied, expiration, and verified skill tags. The score is an explainable keyword ranking, **not a guarantee of qualification**. Zurich matching is based on location text, not a geographic radius. Add nearby towns explicitly to `regions`. Remote inclusion is opt-in and does not establish eligibility to work remotely from Switzerland. Original publication dates are not invented from an ATS update timestamp. An offer without a publication date counts as new on first discovery. A revision from the same feed refreshes an unsent job and invalidates its old packet. URLs are normalized and stored so the same offer is not submitted twice, including when its offer and application URLs appear in different sources.

## Automatic applications

Onboarding enables recognized Greenhouse hosted job forms. Other submission routes are configured in `config.toml` and bound to the exact offer/application hostname.

- **Email:** configure a recruiting address taken from the employer's application instructions. Fill SMTP settings in `.env`. The bot sends all selected PDFs/documents and keeps the `.eml` and message ID.
- **Browser:** configure CSS selectors for the form, fields, uploads, explicit checkboxes/selects, submit button, and success evidence. Install Chromium first:

```powershell
.\.venv\Scripts\python.exe -m playwright install chromium
```

Browser routes support a single-page application form. The built-in Greenhouse adapter matches additional file inputs by label and pauses for newly required uploads. Custom routes can opt in with `match_document_labels = true`. Multi-step portals, embedded frames, existing login sessions, custom widgets, CAPTCHAs, or changed forms need additional adapter work or manual submission. Required unknown fields stop the application. Consent boxes are only checked when you explicitly configure them. Every selected attachment needs an upload mapping. A success marker must appear after submit or the configured success URL must be reached; otherwise the state is `delivery_uncertain`. Screenshots are saved locally for diagnosis.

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

For manual API configuration, set `ai.enabled = true`, choose `ai.provider = "api"` and fill `OPENAI_API_KEY` and `OPENAI_MODEL`. The API provider uses the [OpenAI Responses API with Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=responses). Verified fact text, candidate answer fields, document descriptions, and the job description are sent to the API; certificate contents, passwords, phone, and applicant email are not included in that request. Do not put secrets in candidate answer fields. Response storage is disabled, and calls per scan are capped. Model availability and API pricing depend on your account.

AI-selected fact IDs are validated locally, and AI receives no tools or authority to choose recipients or alter application routes. Job pages are treated as untrusted data. The motivational paragraph is generated prose and should be checked during initial review-mode use.

## Development

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check src tests
```

CLI commands also include `scan`, `jobs`, `prepare ID`, `apply ID`, and `reconcile ID submitted|not_submitted`. Use `--config PATH` before the command to select another workspace. One process owns a workspace at a time; while the bot runs, use Telegram commands. Personal files, credentials, generated documents, database, receipts, and screenshots stay local and should be backed up privately. No real application is sent by the test suite.

