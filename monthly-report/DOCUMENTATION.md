# Monthly Azure Support Ticket Report: Technical Documentation

> **Classification:** Internal. The reports contain Microsoft support case numbers, resource names and excerpts from case messages. Keep the repository and the report storage private.

## Contents

1. [What the job does](#1-what-the-job-does)
2. [Architecture](#2-architecture)
3. [Schedule and reporting period](#3-schedule-and-reporting-period)
4. [Authentication and permissions](#4-authentication-and-permissions)
5. [Processing pipeline](#5-processing-pipeline)
6. [Resolution analysis](#6-resolution-analysis)
7. [Pattern detection](#7-pattern-detection)
8. [Report contents](#8-report-contents)
9. [Output files and schema](#9-output-files-and-schema)
10. [Code reference](#10-code-reference)
11. [Configuration](#11-configuration)
12. [Deployment (`deploy.ps1`)](#12-deployment-deployps1)
13. [Operations](#13-operations)
14. [Testing and validation](#14-testing-and-validation)
15. [Security](#15-security)
16. [Cost](#16-cost)
17. [Limitations](#17-limitations)
18. [Maintaining and extending](#18-maintaining-and-extending)
19. [Hosting alternative: Azure Functions](#19-hosting-alternative-azure-functions)

## 1. What the job does

On the **first Tuesday of every month at 09:00 America/Chicago**, an Azure Automation runbook does the following:

1. Lists every Azure support ticket visible in the Navitaire tenants, across all subscriptions its identity can read.
2. Selects:
   - tickets **opened in the previous calendar month**;
   - **carry-over** tickets: opened earlier but still open, or updated during the month.
3. Reads the case messages for those tickets and **classifies how each one was resolved**. It records whether a root cause was stated and whether it points to the Azure platform, and quotes the deciding sentence as evidence.
4. Compares the month against a **12-month lookback** to find **repeat patterns**: the same resource, resource group, subscription or issue type, and similar titles.
5. Writes an **HTML report**, a **CSV** (one row per ticket) and a **JSON** file, and uploads them to a private storage account.

The job is one self-contained Python 3.10 file, [support_ticket_report.py](support_ticket_report.py). It uses only the standard library, so the runbook needs no extra packages.

## 2. Architecture

```text
                    Tenant e473… "Navitaire Azure Active Directory"                      Tenant df722068… "Navitaire"
  ┌───────────────────────────────────────────────────────────────────────────┐   ┌──────────────────────────────┐
  │ RG nv-wus-navitaire-azresourcemonitor-rg (sub Navitaire DevQA, westus)    │   │ 49 subscriptions             │
  │                                                                           │   │ (Operations, airlines, …)    │
  │  Schedule ──► Automation account nv-wus-supportreport-aa                  │   │                              │
  │  First-Tuesday   └─ Runbook Monthly-Support-Ticket-Report (Python 3.10)   │   │  Microsoft.Support tickets   │
  │  -0900-Central        │ runs as                                           │   │           ▲                  │
  │                       ▼                                                   │   │           │ Reader           │
  │              Managed identity nv-wus-supportreport-id ── federated ──►  App registration (multi-tenant) ─┘     │
  │                 │ Reader            │ Blob Data Contributor   credential │  "…cross-tenant reader"           │
  │                 ▼                   ▼                                    └──────────────────────────────┘
  │  7 home subscriptions      Storage nvwussupportreports                  │
  │  (Microsoft.Support)       └─ container support-ticket-reports          │
  └───────────────────────────────────────────────────────────────────────────┘
```

| Resource | Name | Notes |
|---|---|---|
| Automation account | `nv-wus-supportreport-aa` | Basic SKU. Local (key) authentication disabled. User-assigned identity attached. |
| Runtime environment | `Python310-SupportReport` | Python 3.10. Python 3.8 and 2.7 runbooks are deprecated. |
| Runbook | `Monthly-Support-Ticket-Report` | Contents of `support_ticket_report.py`, with the configuration injected at deploy time. |
| Schedule | `First-Tuesday-0900-Central` | Monthly, occurrence 1, Tuesday, 09:00, time zone `America/Chicago`. Linked to the runbook. |
| Managed identity | `nv-wus-supportreport-id` | Principal ID `e7357f0a-f874-4d53-9675-3e8b19d6ecd1`, client ID `bec45190-7dff-4e1a-b937-d8122f76fd9d`. |
| App registration | `Navitaire Support Ticket Report (cross-tenant reader)` | Client ID `eeb9101e-c8d1-41da-b415-398e6ee0381f`. Multi-tenant. No secrets and no API permissions. Federated credential that trusts the managed identity. |
| Storage account | `nvwussupportreports` | StorageV2, LRS. Public blob access and shared keys are disabled, so access is through Entra ID only. TLS 1.2 minimum. |

All resources carry the resource group's tags (BillingCode, Portfolio, EnvironmentCategory and others). Their `Description` tag is set to "Monthly Azure support ticket resolution report".

## 3. Schedule and reporting period

| Item | Rule |
|---|---|
| Run time | First Tuesday of each month, 09:00 America/Chicago. Azure Automation follows daylight saving time. The first run is 2027-01-05. |
| Reporting month | The **previous calendar month in Chicago time**. Example: the run on 2027-01-05 reports December 2026. |
| Month boundaries | Chicago local midnight, converted to UTC: 05:00 UTC during CDT and 06:00 UTC during CST. US DST rules are coded directly, because the Automation sandbox has no time zone database. |
| Period tickets | `createdDate` falls inside the month. |
| Carry-over tickets | Created before the month, and either still open now or with a `modifiedDate` inside the month. |
| Lookback (history) | Tickets created in the 12 months before the reporting month plus the month itself. Pattern detection uses metadata only, so messages are not fetched for these tickets. |

To report on a different month, run the script locally with `--period YYYY-MM` (see [13.2](#132-run-for-a-specific-month-or-locally)).

## 4. Authentication and permissions

### 4.1 Token flow

| Target | How the job gets a token |
|---|---|
| ARM and storage in the **home tenant** (e473…) | Automation managed identity endpoint: `POST $IDENTITY_ENDPOINT` with a form body of `resource=…&client_id=<UAMI client id>` and the header `X-IDENTITY-HEADER: $IDENTITY_HEADER`. |
| ARM in the **Navitaire tenant** (df722068…) | 1. Get a managed-identity token for audience `api://AzureADTokenExchange`.<br>2. Present it as `client_assertion` in a `client_credentials` request to `https://login.microsoftonline.com/df722068…/oauth2/v2.0/token` for the app registration.<br>3. Entra ID checks the app's federated credential (issuer `https://login.microsoftonline.com/e473…/v2.0`, subject = managed identity principal ID) and returns an app token for that tenant. |
| Local runs (`--auth cli`) | `az account get-access-token --tenant <id> --resource <resource>` |

Tokens are cached per (tenant, resource) and refreshed 5 minutes before they expire.

### 4.2 Role assignments

| Principal | Role | Scope | Status |
|---|---|---|---|
| Managed identity | Reader | 7 home-tenant subscriptions: Tech, DevQA, Pre-Production, NDS PoC Test, Internal Production, NDS Customer Development, All Internal Test | Granted |
| Managed identity | Reader | Navitaire Security subscription | **Pending:** needs the subscription owner |
| App (enterprise application in df722068) | — | Service principal in the Navitaire tenant | **Pending:** needs a tenant admin |
| App (enterprise application in df722068) | Reader | Root management group (or each subscription) | **Pending** |
| Managed identity | Storage Blob Data Contributor | `nvwussupportreports` | Granted |
| Report readers (e.g. Shahab Mushtaq) | Storage Blob Data Reader | `nvwussupportreports` | Granted to the deployer; add others as needed |

The request for the pending items, with justification, least-privilege custom role, grant commands and rollback, is in [PERMISSIONS_REQUEST.md](PERMISSIONS_REQUEST.md).

## 5. Processing pipeline

```text
run()
 ├─ reporting_period()        previous Chicago month → UTC start/end
 ├─ collect()                 per tenant: list subscriptions → list tickets (6 parallel) → normalize() → de-duplicate
 │                            → coverage record per subscription (Scanned / Error / Not accessible / No subscriptions)
 ├─ select period, carry-over and 12-month history
 ├─ fetch_communications()    period + carry-over only (8 parallel) → clean() HTML to text
 ├─ analyse()                 one resolution category + evidence per ticket
 ├─ build_patterns()          repeat groups and similar-title clusters
 ├─ render() / to_csv() / to_json()
 └─ upload()                  YYYY-MM/… and latest/… blobs
```

- **Support API.** `Microsoft.Support/supportTickets`, api-version `2024-04-01`. With no filter, a list call returns about 13 months of tickets, which covers the lookback. Paging follows `nextLink`. Only `management.azure.com` links are followed (they may include `:443`), and a repeated link stops paging.
- **Resilience.** `http()` retries 429 and 5xx responses (honouring `Retry-After`) and network resets, up to 8 attempts with backoff. A failed subscription or tenant does not stop the job. It is recorded in Coverage and the report shows a warning.
- **Failure condition.** The job fails only if **no** subscription could be scanned. That usually means an authentication problem.
- **Message cleaning.** `clean()` performs these steps:
  - strips script and style blocks and HTML tags;
  - unescapes entities;
  - cuts quoted email history at `From:/Sent:`, `Original Message` or `On … wrote:`;
  - removes Outlook banners ("You don't often get email from…", including the Portuguese variant, and "CAUTION: external email").
- **Sender classification.** Messages whose sender domain ends in `microsoft.com` count as Microsoft. This includes `supportmail@techsupport.microsoft.com`. The API's `communicationDirection` field is used only when there is no sender, because it proved unreliable: customer messages appeared as `Outbound`.

## 6. Resolution analysis

`analyse()` looks at Microsoft's messages, newest first. It splits them into sentences and drops greetings, signatures, survey text, phone numbers and auto-acknowledgements. Then it applies the rules below **in order**. The first match decides the category.

| # | Category | Rule (simplified) | Follow-up flag |
|---|---|---|---|
| 1 | **Open – not yet resolved** | Status is not `Closed` | Yes |
| 2 | Insufficient evidence | Closed, but there are no Microsoft messages | Yes |
| 3 | Duplicate or transferred | The latest 3 Microsoft messages mention a duplicate, merged or transferred case | |
| 4 | Quota or capacity denied or deferred | Quota ticket, and Microsoft mentions being unable to approve, a capacity constraint, a backlog or a region restriction | Yes |
| 5 | Quota or capacity request fulfilled | Quota ticket, and approved, increased or completed wording | |
| 5b | Quota or capacity request fulfilled | Quota ticket closed with no denial and no "no response" wording (typically auto-approved) | |
| 6 | **Root cause: Azure platform** | Root-cause sentences (*root cause, RCA, caused by, due to, triggered by, PIR…*) score higher for platform terms. Examples: *host node, hardware failure, underlying infrastructure, platform issue, live migration, outage, bug, hotfix, storage stamp, fabric, ToR, SDN, firmware, moved to a healthy node* | Yes |
| 7 | Root cause: customer side, configuration or by design | Root-cause sentences score higher for customer terms. Examples: *misconfiguration, NSG, firewall rule, UDR, expired certificate, application or guest OS, third-party, by design, not supported, quota, IOPS limit, sizing, high CPU or memory*. A negated platform phrase such as "no platform issue" or "host was healthy" counts toward the customer side. | |
| 8 | Root cause stated, attribution unclear | Root-cause sentences with equal platform and customer scores | Yes |
| 9 | Planned change or standby support | The title mentions a change number (`CHG1234…`), standby or proactive support, or a planned upgrade, migration or maintenance | |
| 10 | Closed – no customer response | The latest Microsoft message says it is closing because there was no response | |
| 11 | Workaround provided | Workaround, temporary fix or "in the meantime" wording in the latest 3 messages | |
| 12 | Fixed or mitigated by Microsoft, no RCA | "We / engineering / PG mitigated or fixed or deployed a fix", or hotfix wording | Yes |
| 13 | Resolved, cause not stated | Resolved, fixed or working-now wording, agreed to close, "following your confirmation", "no further assistance required". Also matches when the customer's last messages confirm resolution. | |
| 14 | Guidance or information provided | Documentation links, recommendations, how-to or best-practice wording | |
| 15 | Insufficient evidence in case messages | Nothing matched | Yes |

Each ticket also gets:

| Field | Meaning |
|---|---|
| `evidence` | Up to 2 deciding sentences, each shortened to 360 characters and separated by ` \| ` |
| `rca_stated` | At least one Microsoft sentence uses root-cause wording |
| `platform_signal` | A root-cause sentence contains platform terms that are not negated |
| `first_ms_hours` | Hours from ticket creation to the first Microsoft message. This can include automated acknowledgements. |
| `ms_messages`, `customer_messages` | Message counts by sender |
| `follow_up` | The category is in the follow-up set: platform RCA, Microsoft fix, unclear RCA, quota denied, insufficient evidence or open |

**Validation (November 2026, 66 tickets, both tenants):**

| Category | Tickets |
|---|---|
| Resolved without cause | 18 |
| Planned change or standby | 14 |
| Azure platform RCA | 9 |
| Quota fulfilled | 8 |
| Guidance | 6 |
| Open | 5 |
| No response | 2 |
| Insufficient evidence | 2 |
| Unclear RCA | 1 |
| Duplicate | 1 |

All 9 platform RCA evidence quotes were checked against the case text and matched an Azure-side root cause (host, networking component, storage interruption or platform maintenance).

## 7. Pattern detection

`build_patterns()` groups the **history** tickets: the 12-month lookback plus the current month. A group is reported only if it has **at least two tickets** and **at least one ticket opened this month**. Groups are sorted by tickets this month, then by total.

| Pattern | Grouping key |
|---|---|
| Same resource | Full ARM resource ID from `technicalTicketDetails.resourceId` (lower-cased) |
| Same resource group | (subscription ID, resource group) parsed from the resource ID |
| Same subscription | Subscription display name |
| Same issue type | (Azure service display name, problem classification display name) |
| Similar titles | Jaccard similarity ≥ 0.5 on title words. Stop-words and tokens containing 3 or more consecutive digits are removed, and a title needs at least 2 remaining words. Clusters are merged with union-find (transitive), and only pairs involving a current-month ticket are compared. |

Each group row shows:
- the ticket count this month and in the lookback;
- the ticket links, with current-month tickets in bold;
- the resolution mix for the tickets analysed this run.

## 8. Report contents

The HTML report is a single self-contained page: no scripts, inline CSS, printable. Its sections are:

| Section | Content |
|---|---|
| Header and key figures | Reporting month and generation time (CT). Tickets opened, still open, closed with a stated root cause, attributed to or fixed by Microsoft, median time to the first Microsoft message, and resources with repeat tickets. |
| Coverage warning | Shown when any tenant or subscription could not be scanned |
| Summary | Generated findings: volume against the monthly average, top repeated issue type and resource, share of closed tickets without a root cause, Microsoft-attributed count, coverage gaps |
| Resolution analysis | Category, count, share and ticket links, plus a by-service table (tickets, closed with RCA, resolution mix) |
| Repeat patterns | Five tables, as in section 7 |
| Open tickets | Period and carry-over tickets still open, with age in days and the latest Microsoft note |
| Earlier tickets updated this month | Carry-over tickets, with their resolution and evidence |
| Ticket details | Every period ticket: dates, severity, status, subscription, resource group, resource, service and problem, title, resolution and evidence. Errors reading messages are flagged. |
| Monthly ticket volume | Tickets per creation month over the lookback |
| Coverage | Every tenant and subscription with its status, ticket count and error detail |
| Method and caveats | How dates, classification and response times are derived |

Ticket numbers link to the case in Microsoft Engage Center. Opening a case there requires Microsoft sign-in and access to the case.

## 9. Output files and schema

All files are in container `support-ticket-reports` of `nvwussupportreports`:

| Blob | Content |
|---|---|
| `YYYY-MM/Azure-Support-Ticket-Report-YYYY-MM.html` | The report |
| `YYYY-MM/Azure-Support-Ticket-Report-YYYY-MM.csv` | UTF-8 with BOM, so Excel opens it correctly. One row per period or carry-over ticket. |
| `YYYY-MM/Azure-Support-Ticket-Report-YYYY-MM.json` | Machine-readable tickets, patterns and coverage |
| `latest/Azure-Support-Ticket-Report.html` | Overwritten each run with the newest report |

A re-run for the same month overwrites that month's files.

**CSV columns:**

| Column | Description |
|---|---|
| `id` | Support ticket number |
| `tenant`, `subscription`, `subscription_id` | Where the ticket was raised |
| `resource_group`, `resource_name`, `resource_type`, `resource_id` | Parsed from the ticket's technical resource ID. Empty when no resource was given. |
| `service`, `problem` | Azure service and problem classification |
| `severity` | Minimal, Moderate, Critical or HighestCriticalImpact |
| `status` | Open or Closed |
| `created`, `modified` | ISO 8601 UTC timestamps |
| `title` | Ticket title |
| `resolution`, `evidence`, `rca_stated`, `platform_signal`, `follow_up` | See section 6 |
| `first_ms_hours`, `ms_messages`, `customer_messages` | Response and engagement metrics |
| `engineer` | Microsoft support engineer email, when assigned |
| `comms_error` | Error text if the case messages could not be read |
| `scope` | `opened this month` or `earlier ticket updated` |

**JSON top-level keys:**

| Key | Content |
|---|---|
| `period` | Reporting month |
| `generated` | Generation time |
| `lookback_months` | Length of the lookback window |
| `visible_tickets` | Number of tickets the job could see |
| `coverage[]` | Tenant, subscription, status, tickets, detail |
| `tickets[]` | The CSV fields |
| `patterns` | `resource`, `resource_group`, `subscription` and `issue_type`. Each entry has `key`, `tickets[]` and `this_month[]`. |

## 10. Code reference

### 10.1 `support_ticket_report.py`

| Area | Symbols | Purpose |
|---|---|---|
| Configuration | `_RAW_CONFIG`, `DEFAULT_CONFIG`, `load_config()` | Defaults, overridden by the JSON that `deploy.ps1` injects into `_RAW_CONFIG` |
| Time | `parse_time()`, `chicago_offset()`, `to_chicago()`, `chicago_midnight_utc()`, `add_months()`, `reporting_period()` | Parse ARM timestamps (`Z` or offset, up to 7 fractional digits). Chicago DST and month windows. |
| HTTP | `ApiError`, `http()`, `arm_pages()` | `urllib` wrapper with retries; ARM paging with a next-link safety check |
| Auth | `Credentials` (`_managed_identity`, `_federated`, `_cli`) | Token acquisition and caching (section 4.1) |
| Collection | `collect()`, `normalize()`, `parse_resource()`, `fetch_communications()`, `clean()`, `OUTLOOK_BANNER` | Read subscriptions, tickets and messages; normalise to flat dictionaries |
| Analysis | `analyse()`, `RX`, `CHANGE_SUPPORT`, `BOILERPLATE`, `attribution_scores()`, `is_microsoft()`, `sentences()`, `shorten()`, category constants, `NEEDS_FOLLOW_UP` | Resolution classification (section 6) |
| Patterns | `build_patterns()`, `repeat_groups()`, `similar_title_clusters()`, `title_tokens()`, `STOP` | Section 7 |
| Rendering | `render()`, `TEMPLATE`, `table()`, `link()`, `ticket_list()`, `resolution_mix()`, `median()`, `fmt_hours()`, `day()`, `e()` | HTML report. All values are HTML-escaped. |
| Outputs | `to_csv()`, `CSV_FIELDS`, `to_json()`, `upload()` | Files and blob upload (Block Blob PUT, bearer token, `x-ms-version 2023-11-03`) |
| Entry point | `run()`, `main()` | CLI parsing (`parse_known_args`, so Automation's extra arguments are ignored), orchestration and logging |

**Command-line options:**

| Option | Default | Meaning |
|---|---|---|
| `--auth msi\|cli` | `msi` | Managed identity (Automation) or Azure CLI (local) |
| `--period YYYY-MM` | Previous Chicago month | Reporting month |
| `--out-dir PATH` | — | Also write the files to this folder |
| `--no-upload` | Upload on | Skip the blob upload |

### 10.2 `deploy.ps1`

Idempotent PowerShell 7 script that uses Azure CLI for tokens and REST calls. See section 12.

### 10.3 `test_support_ticket_report.py`

`unittest` suite with 14 tests:
- timestamp parsing;
- Chicago month windows across DST;
- default period at the month edge;
- each main resolution rule, including negated platform wording, auto-closed quota requests and change-support tickets;
- Outlook banner removal;
- sender classification;
- repeat-group and similar-title detection.

## 11. Configuration

`deploy.ps1` replaces the line `_RAW_CONFIG = r'''{}'''` in the uploaded runbook with:

```json
{
  "home_tenant": "e473d3aa-de23-4825-8c89-799a719cbe9b",
  "tenants": [{"id": "e473d3aa-…", "name": "Navitaire Azure Active Directory"},
              {"id": "df722068-…", "name": "Navitaire"}],
  "managed_identity_client_id": "bec45190-7dff-4e1a-b937-d8122f76fd9d",
  "cross_tenant_app_client_id": "eeb9101e-c8d1-41da-b415-398e6ee0381f",
  "storage_account": "nvwussupportreports",
  "container": "support-ticket-reports",
  "lookback_months": 12
}
```

The copy in the repository keeps `{}`, so local runs use `DEFAULT_CONFIG`: both tenants, no storage. No secrets are stored anywhere.

## 12. Deployment (`deploy.ps1`)

**Prerequisites:**
- PowerShell 7.
- Azure CLI signed in as Owner or User Access Administrator on the target subscription.
- Permission to create app registrations.

**Steps (each is safe to re-run):**

| Step | Action |
|---|---|
| 1 | Read the resource group and copy its tags |
| 2 | Create or update the user-assigned managed identity |
| 3 | Create or update the storage account (private, Entra-only, TLS 1.2) and container (`publicAccess: None`) |
| 4 | Role assignments: Blob Data Contributor for the identity, Blob Data Reader for the deployer, Reader for the identity on every enabled home-tenant subscription where the deployer can assign roles. A `RoleAssignmentExists` response counts as success; `PrincipalNotFound` (replication delay) is retried. |
| 5 | Create the multi-tenant app registration and its federated credential if they are missing. Try to create the service principal in each other tenant, and report the result. |
| 6 | Create or update the Automation account with the identity attached and local auth disabled |
| 7 | Create the Python 3.10 runtime environment |
| 8 | Create the runbook, upload the source with the configuration injected, and publish |
| 9 | Create the schedule. If the start time changed, the schedule is deleted and recreated, because start times are immutable. Link it to the runbook if not already linked. |
| 10 | With `-RunNow`: start a job, poll until it finishes, print the output and error streams, and exit non-zero on failure |
| 11 | Print the report URL and any remaining admin actions |

**Parameters** (defaults match the current deployment): `SubscriptionId`, `ResourceGroup`, `Location`, `HomeTenant`, `OtherTenants`, `IdentityName`, `StorageAccount`, `Container`, `AutomationAccount`, `RuntimeEnvironment`, `RunbookName`, `ScheduleName`, `ScheduleStart` (`2027-01-05T09:00:00-06:00`), `AppName`, `LookbackMonths`, `RunNow`.

ARM calls retry throttling, 5xx responses and connection resets. The corporate network proxy (Netskope) sometimes resets connections from workstations; if a run aborts on a reset, simply re-run.

## 13. Operations

### 13.1 Open a report

1. In the Azure portal, open storage account **nvwussupportreports** > **Containers** > **support-ticket-reports**.
2. If prompted, choose **Switch to Microsoft Entra user account**.
3. Open `latest/` or a month folder and download the `.html` file.

Readers need **Storage Blob Data Reader** on the storage account. To grant it:

```powershell
az role assignment create --assignee <user@amadeus.com> --role "Storage Blob Data Reader" `
  --scope /subscriptions/f29d2791-b1d7-4781-8f09-08903ccdd5b5/resourceGroups/nv-wus-navitaire-azresourcemonitor-rg/providers/Microsoft.Storage/storageAccounts/nvwussupportreports
```

### 13.2 Run for a specific month or locally

- **Run now in Azure** (previous month): open the Automation account, then **Runbooks** > `Monthly-Support-Ticket-Report` > **Start**. Alternatively, run `.\deploy.ps1 -RunNow`.
- **Run locally** for any month, using your own access, which may cover more subscriptions than the job identity:
  ```powershell
  python support_ticket_report.py --auth cli --period 2026-11 --out-dir .\out --no-upload
  ```

### 13.3 Monitoring

- **Job history:** open the Automation account and go to **Jobs**. Each job shows Output, Errors and All logs. The output lists the reporting month, ticket counts, every uploaded blob, the resolution mix and each coverage gap.
- **Failure alert (optional):** in Azure Monitor, create an alert on the Automation account metric **Total Jobs**, split by Status = Failed, with an action group that emails the team.

### 13.4 Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `AADSTS7000229 … missing service principal in the tenant df722068…` | The app has not been added to the Navitaire tenant yet. Complete Request A in [PERMISSIONS_REQUEST.md](PERMISSIONS_REQUEST.md). |
| Tenant shows *No subscriptions* | The service principal exists but has no Reader role. Assign Reader (Request A2). |
| A subscription shows *Error HTTP 403* | The identity lacks Reader on that subscription |
| A subscription is missing completely | The identity has no role on it, so the subscription is not listed at all. Grant Reader. |
| Job fails with "No subscription could be scanned" | Managed identity authentication failed. Check that the identity is still attached to the Automation account and that its client ID matches the deployed configuration. Re-running `deploy.ps1` restores both. |
| `HTTP 400 Request does not contain resource!` | The managed-identity token request was sent without a form body. Fixed in the current version; redeploy if seen. |
| Upload fails with HTTP 403 | The identity lacks Storage Blob Data Contributor, or the storage firewall was changed |
| Many tickets show "Insufficient evidence" with `comms_error` | Case messages could not be read (network or permission). Check the job's error stream. |
| `WinError 10054` locally | Corporate proxy reset. Re-run. This does not happen in Azure. |

### 13.5 Changing the schedule

Edit `ScheduleStart` in `deploy.ps1`, or the schedule directly in the portal, and re-run. To pause the job, disable schedule `First-Tuesday-0900-Central`.

## 14. Testing and validation

```powershell
cd monthly-report
python -m unittest -v test_support_ticket_report
```

Before deploying a rule change:
1. Run the suite.
2. Run locally for a recent month and review the "Insufficient evidence" and "Root cause: Azure platform" rows in the CSV against the cases.
3. Deploy with `-RunNow` and confirm the job completes and the blobs are updated.

## 15. Security

- **Read-only.** No role can change resources or tickets. Ticket creation would need `Microsoft.Support/supportTickets/write`, which is not granted.
- **No secrets.** The job uses a managed identity, and cross-tenant access uses a federated credential bound to that identity's object ID. There is nothing to rotate or leak.
- **Automation account.** Local (key) authentication is disabled and there are no webhooks.
- **Storage.** Private: public access off, shared keys off, Entra ID and RBAC only, HTTPS and TLS 1.2.
- **Data minimisation.** Reports contain ticket metadata and short evidence excerpts (up to 2 sentences per ticket), not full message bodies.
- **Output safety.** All HTML output is escaped, so ticket text cannot inject markup.
- **Audit.** Every call goes through ARM or Entra ID and is logged in the Activity Log and sign-in logs for the identity and the app.

## 16. Cost

| Item | Estimate |
|---|---|
| Automation job | About 2–5 minutes per month, within the 500 free job minutes per month on the Basic SKU, so effectively free |
| Storage | A few MB per year, LRS: under $0.10 per month |
| Managed identity, app registration, schedule | No charge |

## 17. Limitations

- The classification is **rule-based**. It is a triage aid; confirm a classification in the case before escalating it. Unusual wording or non-English messages may fall into "Insufficient evidence" or "Resolved, cause not stated".
- The Support API has **no closure date**. Status is only Open or Closed, and `modifiedDate` is the best proxy.
- Only **Azure portal and API support tickets** in readable subscriptions are included. Services Hub cases with no Azure subscription, and tickets in subscriptions the identity cannot read, are not included.
- A ticket list call returns about **13 months** of history, which sets the practical upper limit for `lookback_months`.
- Time to the first Microsoft message can include automated acknowledgements.
- Ticket counts are not outage counts. Repeats on one resource may be follow-ups for the same event.

## 18. Maintaining and extending

| Change | Where |
|---|---|
| Add or adjust classification wording | Patterns in `RX`, `CHANGE_SUPPORT` or `BOILERPLATE`. Rule order is in `analyse()`. Add a test for each new rule. |
| New resolution category | Add a constant, add it to `CATEGORIES` (controls the display order) and to `NEEDS_FOLLOW_UP` if relevant, and add a rule in `analyse()` |
| New pattern dimension | Add a `repeat_groups(...)` key in `build_patterns()`, a table in `render()`, and an entry in `to_json()` |
| Add a tenant | Add it to `-OtherTenants` in `deploy.ps1` (the tenant list in the injected configuration). An admin there must add the app and grant Reader. |
| Email the report | Add a Logic App triggered when a blob is created under `latest/`, or send from the runbook with Microsoft Graph `Mail.Send`. That would need a new, separately approved permission. |
| Rename or move resources | Change the `deploy.ps1` parameters and re-run. Remove the old resources by hand. |

## 19. Hosting alternative: Azure Functions

The same job **can** run in an Azure Function app with a timer trigger. Azure Automation was chosen because it has native "first Tuesday" scheduling with time zone and DST support, has no extra infrastructure, and is effectively free at this volume. The table compares the two options.

| Consideration | Azure Automation (current) | Azure Functions |
|---|---|---|
| "First Tuesday 09:00 Central" | Native: monthly occurrence, `America/Chicago`, DST handled | No "nth weekday" in NCRONTAB. Use a weekly Tuesday trigger and skip unless the day of the month is 7 or less. Python functions run on Linux, where the **Flex Consumption** plan does not support `WEBSITE_TIME_ZONE`. That means triggering at both 14:00 and 15:00 UTC and running only when Chicago local time is 09:00. |
| Plan and runtime | Runbook in a Python 3.10 sandbox | Linux Flex Consumption (Python 3.11 or 3.12). The existing `AzureMonitoringAlert-plan` is Windows F1 and cannot host Python. |
| Extra resources | None beyond those listed | Function app, Flex plan, a storage account for the host (identity-based), Application Insights |
| Run time limit | 3 hours per job (fair share) | Flex default is 30 minutes, configurable. Enough for this job. |
| Code changes | — | Add `function_app.py` with `@app.timer_trigger` calling `run()`. Switch the managed-identity token call to the App Service form (`GET $IDENTITY_ENDPOINT?resource=…&api-version=2019-08-01&client_id=…`), or use the `azure-identity` package. Configuration moves to app settings. |
| Monitoring | Job history and streams in the portal | Application Insights: logs, failures, alerts, dashboards |
| Deployment | `deploy.ps1` uploads the runbook | Zip deploy or GitHub Actions CI/CD from this repository |
| Extending (e.g. an HTTP endpoint to run on demand, a web view of reports) | Limited | Natural: add HTTP-triggered functions in the same app |
| Cost at this volume | About $0 | About $0–1 per month for execution, plus a few dollars for Application Insights and storage |
| Permissions | The same managed identity, app registration and roles | **No change.** The same identity can be attached to the function app. |

**Recommendation:** keep Azure Automation while the job only produces a monthly report. Move to Functions if you want GitHub Actions deployment, Application Insights monitoring, an on-demand HTTP trigger, or a web front end for the reports. The analysis code (sections 5–9) is unchanged in either host; only the trigger and the token call differ.
