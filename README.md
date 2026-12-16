# Azure Support Analysis

Source for the **Azure Reliability Evidence Brief**, an internal management report on how many Azure support tickets were caused by Microsoft, which failure mechanisms were involved, and the documented business impact.

- [Technical documentation](./reliability/DOCUMENTATION.md): what the report shows, how the pipeline builds it, and a reference for every code component.
- [Runbook](./reliability/README.md): build command, hosting and publishing rules.
- [Monthly support ticket report](./monthly-report/README.md): Azure Automation job, first Tuesday of each month, that analyses how last month's tickets were resolved and finds repeat patterns. See its [technical documentation](./monthly-report/DOCUMENTATION.md) and [permissions request](./monthly-report/PERMISSIONS_REQUEST.md).

> Internal and confidential. Keep this repository private. Never commit ticket data, workbooks, CSV exports or the internal ledger.
