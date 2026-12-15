# Azure Reliability Evidence Brief

This is a point-in-time management briefing. It uses the resolution-enriched ticket workbook and the three synchronized CSV exports from the Azure VM Stability Report publishing job. It does not update the existing dashboard or read the underlying email cache.

From the AI workspace, run this with Python and `openpyxl`:

```powershell
python .\SupportTicketAnalysis\reliability\build_report.py `
  --workbook .\SupportTicketAnalysis\output\SupportTicket-Analysis-With-Resolutions.xlsx `
  --telemetry 'C:\path\to\synced\Azure Monitoring Alerts\output' `
  --output .\SupportTicketAnalysis\output\Azure-Reliability-Evidence-Brief.html `
  --audit .\SupportTicketAnalysis\output\Azure-Reliability-Evidence-Internal-Ledger.csv
```

The reviewed cause breakdown links each cause to a list of its tickets. A Sev A / Sev 1 analysis covers every ticket opened at, or escalated to, Sev A or Sev 1, using the workbook's `severity` (opening) and `max_severity` (highest recorded) columns, and links to the full ticket list. Ticket numbers in these lists open the Microsoft case in Engage Center.

The HTML runs directly in a browser with no dependencies. Each featured impact card's **More details** link opens the actual Microsoft support case's communications view in Engage Center in a new tab; Microsoft sign-in and permission to view the case are required. The reviewed, paraphrased RCA remains available under **RCA summary** in the card. The workbook-based totals are unchanged when a case note clarifies an earlier finding. The report is for the approved internal audience; publish only the generated HTML to the authenticated site. The optional internal ledger records ticket IDs, candidate monitoring IDs, UTC times, and link review notes. Do not publish the ledger, workbook, raw ticket communications, or source telemetry exports with the report.

The [hosted brief](https://navitaire-azure-reliability-brief.azurewebsites.net/) uses a separate App Service in `nv-wus-navitaire-azresourcemonitor-rg`. It requires single-tenant Amadeus Entra sign-in and does not require individual app assignment. First-time sign-in may prompt for consent. Only the generated HTML is deployed as `index.html`; updates are manual and do not change the existing VM Stability publishing job. Renew the Entra sign-in credential before it expires.

Before refreshing, review the manual mechanism assignments, corroborated links, and case summaries against the new snapshot. The build reconciles workbook totals and fails if a previously reviewed link no longer has the expected sole candidate. New resource-and-time candidates remain unverified until their ticket and monitoring evidence is reviewed. Do not infer outages or recovery durations from alert counts or timestamps.

The business impact section also uses reviewed, paraphrased Major Incidents Azure Report records in [major_incidents.json](./major_incidents.json). Match the support case IDs to the workbook, keep separately reported incidents distinct, and flag differences between the operational report and support evidence. Reported business minutes are not infrastructure downtime or a basis for a fleet-wide outage total. The email review does not change the ticket or monitoring totals. Do not publish the source email, customer names, internal incident identifiers, or the review input file.
