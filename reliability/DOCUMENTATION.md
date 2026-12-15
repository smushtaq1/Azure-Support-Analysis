# Azure Reliability Evidence Brief — Technical Documentation

> **Classification:** Internal. This documentation and the code it describes reference Microsoft support case numbers, reviewed RCA summaries and internal incident identifiers. Keep the repository private.

## 1. What the report is

The **Azure Reliability Evidence Brief** is a single, self-contained HTML page prepared for an internal management audience ahead of Microsoft account reviews. It answers one question with evidence:

> *How many of our Azure support tickets were actually caused by Microsoft, what kind of failure was it, and what did it cost the business?*

It is published to an authenticated Azure App Service at <https://navitaire-azure-reliability-brief.azurewebsites.net/> (single-tenant Amadeus Entra sign-in). The page has no scripts or external dependencies; everything is rendered at build time.

### 1.1 Report sections

| Section | What it shows |
|---|---|
| **Executive readout** | Total tickets and how many the ticket history attributes to Microsoft (`Yes` / `Likely`), with the combined share. Explicitly states these are ticket counts, not outages or an availability rate. |
| **Key figures** | Ticket counts for physical hardware failures, Azure software/firmware failures, billing/management/reporting defects, and the number of tickets corroborated by monitoring. |
| **Failure evidence** | Two tables: the workbook's broad cause groups, and a *reviewed* breakdown of the platform-defect group into mechanisms (hardware, software/firmware, management-plane defects, etc.). Each cause links to a drill-down list of its tickets. |
| **Sev A / Sev 1 analysis** | Every ticket opened at, or escalated to, Sev A or Sev 1; attribution split by how it got there; Microsoft-attributed critical tickets by cause; auto-generated findings; full drill-down list. |
| **Monitoring correlation** | How many tickets can be matched to an alert in the Azure VM Stability Report export, by link status and attribution, and the matching rules used. |
| **Documented business impact** | Customer disruption from the *Major Incidents Azure Report* emails, cross-checked against the workbook, plus six featured case cards with reviewed RCA summaries and links to the Microsoft case in Engage Center. |
| **Monthly ticket trend** | Tickets per opening month split by attribution. |
| **Asks for Microsoft** | Static list of requests for the account team. |

Ticket numbers throughout open the Microsoft case communications view in Engage Center (Microsoft sign-in and case access required).

## 2. How it was built — end-to-end pipeline

The report is the last stage of a longer pipeline. Only the final stage (`reliability/`) is in this repository; the upstream scripts live in the local `SupportTicketAnalysis` workspace because they read raw ticket data that must not be published.

```text
 Support Insights export (.xlsx)
        │
        ▼
 [1] fetch_tickets.py ── Azure Support REST API ──► cache/tickets/<id>.json        (raw ticket + messages)
        │
        ▼
 [2] build_dataset.py ─────────────────────────────► output/tickets_structured.csv
        │                                            output/digests/batch_NN.json   (40 condensed tickets each)
        ▼
 [3] Classification against RUBRIC.md ─────────────► output/classifications/batch_NN.json
        │    + manual review                          output/resolution_history_review.json
        ▼
 [4] analyze.py ───────────────────────────────────► output/SupportTicket-Analysis-With-Resolutions.xlsx
        │
        │   Azure VM Stability Report CSV exports ──┐   Major Incidents emails (reviewed) ──┐
        ▼                                           ▼                                       ▼
 [5] reliability/build_report.py  ◄──────── Incidents / Alerts / RemediationEvents   major_incidents.json
        │
        ├──► Azure-Reliability-Evidence-Brief.html       (published as index.html)
        └──► Azure-Reliability-Evidence-Internal-Ledger.csv  (optional, internal only — never published)
```

### Stage 1 — Fetch tickets (`fetch_tickets.py`, not in repo)
Reads the ticket list from a Support Insights spreadsheet and downloads each ticket's details and full communication history from the Azure Support REST API (`Microsoft.Support/supportTickets`, API version `2020-04-01`) using the current `az login` identity. Requests run in parallel with retry and token refresh, and each ticket is cached as `cache/tickets/<RequestID>.json` so reruns are incremental.

### Stage 2 — Structure and condense (`build_dataset.py`, not in repo)
Merges spreadsheet fields (severity, max severity, product family, etc.) with the API data (resource ID, problem start time, quota details), derives resource group, resource type and region, and writes `tickets_structured.csv`. It also strips HTML from the messages and writes condensed **digests** — title, description, the key Microsoft messages, the final Microsoft message and the last customer message — in batches of 40.

### Stage 3 — Classify (rubric-driven, not in repo)
Each digest batch is classified against `output/RUBRIC.md`, producing for every ticket: `issue_category`, `issue_signature`, `root_cause_category`, `microsoft_culpable` (`yes` / `likely` / `no` / `unknown`), a short `culpability_evidence` quote, `resolution_type`, `resolution_summary`, and Microsoft-handling and follow-up flags. The rubric requires conclusions to be based only on the ticket evidence and to fall back to `unknown` when evidence is thin. Dated findings from a manual review of the original support messages (`resolution_history_review.json`) override digest-based resolution summaries.

### Stage 4 — Analyse (`analyze.py`, not in repo)
Joins structured data with classifications, derives the ticket opening `month`, normalises regions, and writes the **resolution-enriched workbook** `SupportTicket-Analysis-With-Resolutions.xlsx`. The report reads two sheets from it:

- **`Tickets`** — one row per ticket. Columns used: `request_id`, `title`, `month`, `created`, `severity`, `max_severity`, `problem_start`, `resource_id`, `microsoft_culpable`, `root_cause_category`, `culpability_evidence`, `resolution_summary`.
- **`MS failure summary`** — label/value totals used to reconcile the report's counts.

### Stage 5 — Build the brief (`reliability/build_report.py`, this repo)
Combines the workbook, the VM Stability monitoring exports and the reviewed Major Incidents records, applies the manual review decisions encoded in the script, validates everything, and renders the HTML. Detailed below.

### Human review layered on top
Several judgements are deliberately **manual** and are encoded as constants in `build_report.py` rather than inferred: which failure mechanism each platform-defect ticket represents, which monitoring links are genuinely corroborated, the six featured case narratives, and the Major Incidents cross-checks. The build fails loudly if new data no longer matches those decisions, forcing a re-review rather than silently publishing stale conclusions.

## 3. Repository contents

| File | Purpose |
|---|---|
| [`build_report.py`](./build_report.py) | The generator: loads inputs, validates, classifies, correlates, renders HTML and the optional ledger. |
| [`report.html`](./report.html) | HTML/CSS template with `$placeholder` fields filled by `build_report.py` (Python `string.Template`). |
| [`major_incidents.json`](./major_incidents.json) | Reviewed, paraphrased records from the Major Incidents Azure Report emails. |
| [`test_build_report.py`](./test_build_report.py) | Unit tests for case cards, the Sev A / Sev 1 analysis and cause drill-downs. |
| [`README.md`](./README.md) | Operator runbook: build command, hosting and publishing rules. |
| `DOCUMENTATION.md` | This document. |

## 4. `build_report.py` component reference

### 4.1 Configuration and review constants

| Constant | Role |
|---|---|
| `ATTRIBUTION` | Maps workbook `microsoft_culpable` values to display labels; blanks become `Unknown`. |
| `PLATFORM`, `CAUSES` | The four Microsoft-side workbook root-cause categories and their display names. Anything else attributed to Microsoft is grouped as `Other`. |
| `REVIEW` | **Manual** mechanism assignment for platform-defect tickets: physical hardware failure, Azure software/firmware failure, billing/management/reporting defect, Microsoft guest software regression, and predictive hardware degradation. Unlisted platform-defect tickets fall into `UNSPECIFIED` ("Hardware vs. software not established"). |
| `CORROBORATED` | **Manual** list of ticket → monitoring alert ID links confirmed by reviewing both records, with a rationale. |
| `REVIEW_NOTES` | Reviewer notes explaining why a nearby alert does *not* corroborate a ticket, or flagging duplicates/follow-ups. Written to the ledger. |
| `CASES` | The six featured impact cards: slug, ticket, title, impact description and reviewed RCA summary. |
| `SENSITIVE`, `ARM_ID`, `UNSAFE` | Regexes for redaction (billing profile codes, multi-part resource names), full Azure resource ID matching, and the final leak check. |
| `WINDOW` | ±2 hours — the time window for ticket-to-alert matching. |
| `MICROSOFT_CASE_URL` | Engage Center case communications URL template. |
| `WORKBOOK_CAUSES`, `SEV_TARGET` | Display names for non-Microsoft causes, and the anchor ID for the Sev list. |

### 4.2 Input helpers

- **`utc(value)`** — parses ISO timestamps and *rejects* anything not explicitly UTC, so a local-time value can never silently shift a correlation.
- **`arm_id(value)`** — normalises a full Azure resource ID (lower-case, no trailing slash) and returns `None` unless it is a complete `/subscriptions/.../providers/...` path.
- **`export_rows(directory, name)`** — reads one of the VM Stability CSV exports (BOM-tolerant) into dictionaries.

### 4.3 Classification

- **`classify(ticket, mechanisms)`** — the core decision for Microsoft-attributed tickets. Tickets not in the `Yes`/`Likely` cohort are excluded. Platform-defect tickets take their reviewed mechanism from `REVIEW` (or `UNSPECIFIED`); other Microsoft categories map through `CAUSES`.
- **`cause_label(ticket, mechanisms)`** — extends `classify` to non-Microsoft tickets using `WORKBOOK_CAUSES`, for the Sev analysis.
- **`severity_level(value)`** — reduces workbook severity text (e.g. `"A - Critical business system degraded"`) to `Sev 1`, `Sev A`, `Sev B`, `Sev C` or `Unknown`.

### 4.4 Monitoring correlation — `correlate(ticket, by_resource, start, end)`

Matches a ticket to VM Stability alerts on the **same full resource ID** whose alert start is within **±2 hours** of the ticket's reported `problem_start`. Ticket creation time is not used as a substitute. Results:

| Status | Meaning |
|---|---|
| `Corroborated` | In `CORROBORATED` **and** the expected alert is the sole candidate. If the candidate set has changed, the build stops with *"Re-review monitored link"*. |
| `Time/resource candidate only` | Exactly one candidate, not yet reviewed. |
| `Ambiguous candidates` | More than one candidate alert. |
| `Outside observed date range` | Problem start falls outside the export's alert span. |
| `Missing full resource ID or UTC start` | The ticket cannot be matched. |
| `No candidate in window` | Matchable, but nothing found. |

A corroborated link confirms the operational event, not its cause or business impact.

### 4.5 HTML fragment builders

| Function | Output |
|---|---|
| `table_rows(rows)` | Generic `<tr>` rows with the first column as a row header; all values HTML-escaped. |
| `case_link(ticket_id)` | Ticket number linking to Engage Center in a new tab (`noopener noreferrer`). |
| `redact(text)` | Collapses whitespace and replaces billing IDs and resource names with `[billing ID]` / `[resource]`. |
| `evidence_cell(ticket, case_rca)` | Evidence column: the reviewed RCA for featured cases, otherwise workbook evidence, plus the outcome — redacted. |
| `drill_panel(...)` | A hidden ticket-list panel shown via CSS `:target` when its anchor is clicked, with a back link. |
| `cause_rows` / `cause_panels` | The reviewed cause table (Yes / Likely / Total) with links, and one drill-down panel per non-empty cause. `slugify` builds the anchor IDs. |
| `case_cards(cases, corroborated, reported_tickets)` | The featured impact cards. Each shows an evidence-source tag (Major Incidents report, VM export corroboration, or ticket history only), a **More details** Engage Center link and an expandable **RCA summary**. |
| `severity_analysis(tickets, mechanisms, case_rca)` | Everything in the Sev A / Sev 1 section: totals opened vs escalated, highest severity, attribution table, Microsoft cause table, generated findings (including comparison with the overall Microsoft share), and the drill-down list. Fails if no critical tickets exist. |
| `major_incident_table(rows, tickets_by_id, label)` | Collapsible table of incidents: opened date, reported minutes, disruption, and an expandable RCA / support case / cross-check. Each cited case is labelled as in or not in the workbook. |
| `major_incident_evidence(tickets_by_id)` | Loads and validates `major_incidents.json`, splits records into the review year and earlier years, counts workbook matches, and returns the section HTML and the set of tickets cited by the incident reports (used to tag case cards). |

### 4.6 Orchestration — `build(workbook_path, telemetry, output, audit_path)`

1. **Load the workbook** (`Tickets`, `MS failure summary`) read-only; reject duplicate ticket IDs.
2. **Reconcile** attribution counts, the total, the Microsoft-attributable total and each broad cause group against `MS failure summary`. Any mismatch stops the build.
3. **Validate `REVIEW`** — every listed ticket must exist, be `Yes`/`Likely`, be a platform defect, and appear only once.
4. **Load monitoring exports** (`Incidents.csv`, `Alerts.csv`, `RemediationEvents.csv`) and check for unique incident IDs, remediation updates pointing to known incidents, alert starts consistent with their incident, and valid resource identities. It also stops if a 9-digit number matching a monitoring alert ID appears in a ticket's title, evidence or resolution, so a possible direct link is verified before publishing.
5. **Correlate** every ticket and confirm every `CORROBORATED` ticket exists.
6. **Aggregate** attribution, reviewed-cause and monthly counts, plus the correlation cross-tab.
7. **Render** `report.html` with `string.Template.substitute` — a missing placeholder raises an error.
8. **Leak check** — after removing the two allowed URL forms (the VM Stability Report link and Engage Center case links), the HTML is scanned with `UNSAFE` for subscription paths, other URLs, email addresses, GUIDs, IPv4 addresses and long numeric IDs other than 16-digit case numbers. Any hit aborts the build.
9. **Write** the HTML and, if `--audit` is given, the internal ledger CSV (ticket, attribution, reviewed cause, UTC start, link status, candidate alert IDs and starts, review note).

### 4.7 Command-line interface

```text
--workbook   Path to SupportTicket-Analysis-With-Resolutions.xlsx         (required)
--telemetry  Folder containing Incidents.csv, Alerts.csv, RemediationEvents.csv  (required)
--output     Output HTML path                                              (required)
--audit      Optional internal ledger CSV; must differ from --output
```

## 5. `report.html` template

A semantic, accessible single page with inline CSS: responsive grid KPI cards, horizontally scrollable tables, a print stylesheet, and `<details>` for expandable content. Drill-down panels use the CSS `:target` selector (`.case-details:not(:target) { display: none }`), so the page needs no JavaScript. Placeholders include `$total`, `$yes`, `$likely`, `$no`, `$unknown`, `$attributed`, `$share`, `$period`, `$span`, `$incidents`, `$alerts`, `$updates`, `$hardware`, `$software`, `$management`, `$linked`, `$broad`, `$mechanisms`, `$cause_details`, `$sev_*`, `$coverage`, `$trend`, `$major_incidents` and `$cases`. The narrative bullets under *Documented business and workload impact* and *Asks for Microsoft* are static text and must be updated by hand when the evidence changes.

## 6. `major_incidents.json`

```json
{
  "reviewed_through": "YYYY-MM-DD",
  "emails_reviewed": 13,
  "incidents": [
    {"incident": "INC…", "opened": "YYYY-MM-DD", "minutes": 0,
     "tickets": ["<16-digit Microsoft case>"],
     "disruption": "…", "rca": "…", "comparison": "…"}
  ]
}
```

Validation enforces: incident IDs match `INC\d+` and are unique; opened date is not after `reviewed_through`; `minutes` is a positive integer; ticket references are 16-digit case numbers starting with `2`. Records in the `reviewed_through` year form the headline table; earlier ones are shown separately and excluded from the count. Reported minutes are business-impact windows from the emails — never add them up or treat them as infrastructure downtime.

## 7. Tests

`test_build_report.py` (standard library `unittest`) covers:

- Each featured card's **More details** link opens the correct Engage Center case in a new tab with `noopener noreferrer`.
- RCA summaries stay expandable via `<details>` without fragment navigation.
- The Sev A / Sev 1 analysis counts opened vs escalated tickets and highest severity correctly, and excludes non-critical tickets.
- Each cause with tickets links to a drill-down panel; causes without tickets do not.

Run from the `reliability` folder:

```powershell
python -m unittest test_build_report -v
```

## 8. Building and publishing

Requirements: Python 3 with `openpyxl`.

```powershell
python .\SupportTicketAnalysis\reliability\build_report.py `
  --workbook .\SupportTicketAnalysis\output\SupportTicket-Analysis-With-Resolutions.xlsx `
  --telemetry 'C:\path\to\synced\Azure Monitoring Alerts\output' `
  --output .\SupportTicketAnalysis\output\Azure-Reliability-Evidence-Brief.html `
  --audit .\SupportTicketAnalysis\output\Azure-Reliability-Evidence-Internal-Ledger.csv
```

Deploy **only** the generated HTML, renamed to `index.html`, to the App Service in `nv-wus-navitaire-azresourcemonitor-rg`. Updates are manual. Renew the Entra sign-in credential before it expires.

### Refresh checklist
1. Re-run the upstream pipeline (stages 1–4) to refresh the workbook.
2. Refresh the VM Stability CSV exports.
3. Review new Major Incidents emails and update `major_incidents.json`.
4. Re-check `REVIEW`, `CORROBORATED`, `REVIEW_NOTES` and `CASES` against the new snapshot; resolve any build failures by re-reviewing, not by loosening checks.
5. Update the static narrative text in `report.html` if the headline examples change.
6. Run the tests, build, inspect the HTML, then deploy.

## 9. Data handling rules

- **Never commit or publish:** the ticket cache, digests, classifications, workbooks, CSV exports, the internal ledger, source emails or telemetry. `.gitignore` blocks `cache/`, `output/`, `*.xlsx` and `*.csv`.
- The published HTML is for the approved internal audience behind Entra sign-in only.
- Counts are **tickets**, not distinct outages. Do not infer outages, recovery durations or an availability rate from ticket counts, alert counts or timestamps.
