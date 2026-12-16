# Monthly Azure support ticket report

> Full technical documentation: [DOCUMENTATION.md](DOCUMENTATION.md). Permissions request for the Operations team: [PERMISSIONS_REQUEST.md](PERMISSIONS_REQUEST.md).

An Azure Automation job that runs on the **first Tuesday of every month at 09:00 America/Chicago**. It reports on the support tickets opened in the **previous calendar month** in the Navitaire Azure tenants:

- **How each ticket was resolved.** A category is assigned from Microsoft's case messages, with the deciding sentence quoted as evidence.
- **Repeat patterns** in the current month and a 12-month lookback. Tickets are grouped by:
  - the same resource
  - the same resource group
  - the same subscription
  - the same issue type (Azure service plus problem classification)
  - similar ticket titles
- **Open tickets and carry-over tickets.** Carry-over tickets were opened earlier and were still open or were updated during the month.
- **Monthly volume trend, and coverage.** Coverage shows which tenants and subscriptions were scanned or could not be read.

## Deployed resources

All resources are in resource group `nv-wus-navitaire-azresourcemonitor-rg`, subscription Navitaire DevQA:

| Resource | Name | Purpose |
|---|---|---|
| Automation account | `nv-wus-supportreport-aa` | Hosts the runbook and the schedule. Local auth is disabled. |
| Runtime environment | `Python310-SupportReport` | Python 3.10, standard library only. |
| Runbook | `Monthly-Support-Ticket-Report` | [support_ticket_report.py](support_ticket_report.py) with the configuration embedded. |
| Schedule | `First-Tuesday-0900-Central` | Monthly, first Tuesday, 09:00 America/Chicago. The first run is 2027-01-05. |
| Managed identity | `nv-wus-supportreport-id` | Job identity. Has Reader on the home-tenant subscriptions and Blob Data Contributor on the storage account. |
| Storage account | `nvwussupportreports` | Private. Public blob access and shared keys are disabled, so sign-in is through Entra ID only. |
| App registration | `Navitaire Support Ticket Report (cross-tenant reader)` | Multi-tenant app with a federated credential that trusts the managed identity. It is used to read tickets in the `Navitaire` tenant (`df722068-…`) without a secret. |

## Where the reports are

Reports are in container `support-ticket-reports`:

```
YYYY-MM/Azure-Support-Ticket-Report-YYYY-MM.html   report
YYYY-MM/Azure-Support-Ticket-Report-YYYY-MM.csv    one row per ticket (opened this month + carry-over)
YYYY-MM/Azure-Support-Ticket-Report-YYYY-MM.json   tickets, patterns and coverage for further processing
latest/Azure-Support-Ticket-Report.html            copy of the newest report
```

To open a report:

1. In the Azure portal, go to **Storage account `nvwussupportreports`** > **Containers** > `support-ticket-reports`.
2. Select **Switch to Microsoft Entra user account**.
3. Download the HTML file.

Readers need **Storage Blob Data Reader** on the storage account; the deploying user is granted it automatically.

## Admin actions needed for full coverage

The job reports only what its identity can read. Gaps appear in the report's Coverage section, apart from the subscription-level gap in step 2 below. The approval-ready request for the Operations team is in [PERMISSIONS_REQUEST.md](PERMISSIONS_REQUEST.md).

1. **`Navitaire` tenant (df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f).** This tenant holds most tickets, including Operations and the airline subscriptions.
   - A Global Administrator or Cloud Application Administrator of that tenant opens
     `https://login.microsoftonline.com/df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f/adminconsent?client_id=eeb9101e-c8d1-41da-b415-398e6ee0381f`.
     Alternatively, they run `az ad sp create --id eeb9101e-c8d1-41da-b415-398e6ee0381f` while signed in to that tenant.
   - A subscription owner then grants the resulting enterprise application **Reader** on the subscriptions to scan. The simplest option is the tenant root management group.

   Until this is done, the report shows the tenant as *Not accessible*.
2. **Navitaire Security subscription.** Its owner grants **Reader** to managed identity `nv-wus-supportreport-id` (object id `e7357f0a-f874-4d53-9675-3e8b19d6ecd1`).
   An identity cannot list subscriptions it has no role on, so this subscription is silently absent from Coverage until access is granted.

No change to the job is needed after access is granted. The next run picks it up.

## How the analysis works

[support_ticket_report.py](support_ticket_report.py) has the following pieces:

| Part | What it does |
|---|---|
| `Credentials` | Gets tokens for each tenant from the Automation managed identity. For the other tenant, it exchanges a managed-identity token (`api://AzureADTokenExchange`) for an app token. Locally it uses Azure CLI instead (`--auth cli`). |
| `collect` | Lists subscriptions in each tenant, then lists support tickets (`Microsoft.Support` 2024-04-01) in parallel. Records the coverage for each subscription. |
| `reporting_period` | Works out the previous month in Chicago time, with US daylight-saving rules built in (the sandbox has no tz database). |
| `fetch_communications` | Reads the messages for tickets in scope, converts the HTML to text, and removes quoted history and Outlook banners. |
| `analyse` | Applies ordered keyword rules to Microsoft's messages and assigns one category (see below). Also flags whether a root cause was stated, whether there was a platform signal, the time to the first Microsoft message, and whether a follow-up is needed. |
| `build_patterns` | Builds repeat groups by resource, resource group, subscription and issue type. Similar titles are clustered with Jaccard token similarity ≥ 0.5. Only groups that include a ticket from this month are shown. |
| `render`, `to_csv`, `to_json`, `upload` | Write the HTML, CSV and JSON reports and upload them to blob storage with the managed identity. |

The resolution categories are:
- Root cause: Azure platform
- Root cause: customer side, configuration or by design
- Root cause stated, attribution unclear
- Fixed or mitigated by Microsoft, no RCA
- Workaround provided
- Guidance or information provided
- Quota or capacity request fulfilled / denied
- Resolved, cause not stated
- Planned change or standby support
- Closed – no customer response
- Duplicate or transferred
- Insufficient evidence in case messages
- Open

The classification is rule-based, so treat it as triage and confirm in the case before escalating. Validation against November 2026 (66 tickets): 2 tickets fell into "insufficient evidence", and the platform root-cause evidence quotes matched the case RCAs.

Limitations:
- The Support API has no closure date.
- Cases raised only in Services Hub, with no Azure subscription, are not visible.

## Run, test, redeploy

```powershell
# unit tests
python -m unittest test_support_ticket_report

# local report with your az login (no upload), any month
python support_ticket_report.py --auth cli --period 2026-11 --out-dir .\out --no-upload

# deploy / update everything (idempotent); -RunNow also runs a job for the previous month and prints its output
.\deploy.ps1 -RunNow
```

To change the schedule, lookback or names, edit the parameters of [deploy.ps1](deploy.ps1) and re-run it. The runbook configuration (tenants, identity, storage) is injected into `_RAW_CONFIG` at deploy time.

To run the job on demand from the portal, go to **Automation account** > **Runbooks** > `Monthly-Support-Ticket-Report` > **Start**. It reports on the previous month.
