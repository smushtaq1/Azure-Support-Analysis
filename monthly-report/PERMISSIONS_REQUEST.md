# Access request: monthly Azure support ticket report

| | |
|---|---|
| **Requested by** | Shahab Mushtaq (shahab.mushtaq@amadeus.com) |
| **Request type** | Read-only Azure RBAC role assignments, plus one Entra ID enterprise application |
| **Tenants affected** | Navitaire (`df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f`), Navitaire Azure Active Directory (`e473d3aa-de23-4825-8c89-799a719cbe9b`) |
| **Change risk** | Low. Read-only access, no secrets, no changes to any resource. |

## 1. Purpose

An Azure Automation job runs on the first Tuesday of each month at 09:00 Central time. It produces a report on the Azure support tickets opened in the previous month:

- how each ticket was resolved and whether Microsoft stated a root cause;
- tickets with an Azure platform root cause, so they can be raised with the Microsoft account team;
- repeated tickets for the same resource, resource group, subscription or issue type.

The report goes to a private storage account. Today the job can read tickets only in the Navitaire Azure Active Directory tenant: 21 tickets in the last 13 months. Most tickets, about 600, are in the **Navitaire** tenant, including Operations and the airline subscriptions. The job can't read them yet. This request gives the job read-only access to those tickets.

## 2. Identities involved

| Identity | Type | Where it lives | ID |
|---|---|---|---|
| `nv-wus-supportreport-id` | User-assigned managed identity | Tenant e473…, subscription Navitaire DevQA, RG `nv-wus-navitaire-azresourcemonitor-rg` | Object (principal) ID `e7357f0a-f874-4d53-9675-3e8b19d6ecd1`. Client ID `bec45190-7dff-4e1a-b937-d8122f76fd9d` |
| Navitaire Support Ticket Report (cross-tenant reader) | Multi-tenant app registration | Home tenant e473… | Application (client) ID `eeb9101e-c8d1-41da-b415-398e6ee0381f` |

The Automation job runs as the **managed identity**. A managed identity can't be granted roles in another tenant, so the job reaches the Navitaire tenant through the **app registration**:

- The app has **no client secret or certificate**.
- Its only credential is a federated identity credential. That credential accepts tokens issued to the managed identity, and to nothing else.
- So only this Automation job can sign in as the app, and there's no secret that could leak or expire.

## 3. Permissions requested

### Request A: Navitaire tenant (df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f)

| # | Action | Who can approve | Scope | Principal |
|---|---|---|---|---|
| A1 | Add the app to the tenant as an enterprise application (service principal) | Global Administrator, Application Administrator or Cloud Application Administrator | Tenant | App `eeb9101e-c8d1-41da-b415-398e6ee0381f` |
| A2 | Assign the **Reader** role (or the custom role in section 4) | Owner or User Access Administrator | Preferred: tenant root management group. Alternative: each of the 49 subscriptions | The enterprise application created in A1 |

**Why A1.** A tenant can only grant roles to a service principal it holds locally. The app requests **no Microsoft Graph or other API permissions**, so consent gives it no directory data access. It only makes the app available for role assignment. The job currently fails with `AADSTS7000229: missing service principal in the tenant`.

**Why A2.** Listing subscriptions, support tickets and ticket messages requires read permission on each subscription.
- Assigning at the root management group covers new subscriptions automatically.
- Assigning per subscription works too, but each new subscription would then need its own assignment.

### Request B: Navitaire Security subscription (tenant e473…)

| # | Action | Who can approve | Scope | Principal |
|---|---|---|---|---|
| B1 | Assign the **Reader** role (or the custom role in section 4) | Owner or User Access Administrator of Navitaire Security | Subscription Navitaire Security | Managed identity `nv-wus-supportreport-id` (`e7357f0a-f874-4d53-9675-3e8b19d6ecd1`) |

**Why B1.** This is the only subscription in the home tenant where the requester can't assign roles. Without this role, tickets raised in this subscription are left out of the report, and nothing in the report shows that they're missing.

### Already granted (for information, no action needed)

The requester granted these in subscriptions they own:

| Role | Scope | Principal | Reason |
|---|---|---|---|
| Reader | Navitaire Tech, DevQA, Pre-Production, NDS Proof of Concept Test, Internal Production, NDS Customer Development, All Internal Test | Managed identity | Read tickets in the home tenant |
| Storage Blob Data Contributor | Storage account `nvwussupportreports` only | Managed identity | Write the monthly report files |
| Storage Blob Data Reader | Storage account `nvwussupportreports` only | Shahab Mushtaq | Open the reports |

## 4. Least-privilege option: custom role instead of Reader

Reader is a built-in role, and it's the simplest to approve. It does allow reading the configuration of every resource in scope, which is more than this job needs. If Operations prefers, create this custom role and assign it instead of Reader in A2 and B1. The job works the same with either role.

```json
{
  "Name": "Support Ticket Reader",
  "Description": "Read support tickets and their communications. Used by the monthly support ticket report.",
  "Actions": [
    "Microsoft.Resources/subscriptions/read",
    "Microsoft.Support/*/read"
  ],
  "NotActions": [],
  "DataActions": [],
  "NotDataActions": [],
  "AssignableScopes": ["/providers/Microsoft.Management/managementGroups/df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f"]
}
```

For Request B, set `AssignableScopes` to the Navitaire Security subscription, or to a management group in tenant e473….

## 5. What the job will not be able to do

- **No write, delete or configuration rights** on any Azure resource. Every role requested is read-only.
- **No ability to create or modify support tickets.** Creating a ticket needs `Microsoft.Support/supportTickets/write`, which neither role includes.
- **No directory (Entra ID) access.** The app has no API permissions.
- **No access to data inside resources.** No storage data, key vault secrets or databases. The roles contain no `DataActions`.

## 6. Security controls

| Control | Detail |
|---|---|
| No stored credentials | Managed identity plus federated credential. There are no secrets, certificates or keys to rotate or leak. |
| Credential scope | The federated credential trusts only issuer `https://login.microsoftonline.com/e473d3aa-…/v2.0`, subject `e7357f0a-f874-4d53-9675-3e8b19d6ecd1` (this managed identity), and audience `api://AzureADTokenExchange`. |
| Automation account | `nv-wus-supportreport-aa`. Local (key) authentication is disabled, there are no webhooks, and only one runbook. |
| Report storage | `nvwussupportreports`. Public blob access is disabled, as are shared keys (Entra ID only). It requires TLS 1.2 and HTTPS only. |
| Data held | Ticket metadata (ID, title, dates, severity, service, resource ID), message excerpts used as evidence, and the resolution classification. Raw message bodies aren't stored. The report is labelled internal. |
| Audit | All access is through Azure Resource Manager and appears in the Activity Log and Entra ID sign-in logs for the managed identity and the app. |
| Ownership | Resources carry the resource group tags (BillingCode "Internal Ops", Portfolio "Internal Ops"). Owner: Shahab Mushtaq. |

## 7. How to grant

**A1: create the enterprise application** (Navitaire tenant admin). Use either option:

- Browser: open
  `https://login.microsoftonline.com/df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f/adminconsent?client_id=eeb9101e-c8d1-41da-b415-398e6ee0381f`
  and accept. There are no permissions listed to consent to.
- Azure CLI:
  ```powershell
  az login --tenant df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f
  az ad sp create --id eeb9101e-c8d1-41da-b415-398e6ee0381f
  ```

**A2: assign Reader at the root management group** (Navitaire tenant):

```powershell
$sp = az ad sp show --id eeb9101e-c8d1-41da-b415-398e6ee0381f --query id -o tsv
az role assignment create --assignee-object-id $sp --assignee-principal-type ServicePrincipal `
  --role Reader --scope /providers/Microsoft.Management/managementGroups/df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f
```

**B1: assign Reader on Navitaire Security** (tenant e473…):

```powershell
az login --tenant e473d3aa-de23-4825-8c89-799a719cbe9b
az role assignment create --assignee-object-id e7357f0a-f874-4d53-9675-3e8b19d6ecd1 `
  --assignee-principal-type ServicePrincipal --role Reader `
  --scope /subscriptions/<Navitaire Security subscription ID>
```

To use the custom role from section 4 instead, replace `Reader` with `"Support Ticket Reader"`.

## 8. Verification and rollback

- **Verify.** Start the runbook `Monthly-Support-Ticket-Report` in Automation account `nv-wus-supportreport-aa`. The **Coverage** section of the report should list the Navitaire tenant subscriptions as *Scanned*, with no *Not accessible* rows.
- **Roll back.** Removing access takes effect immediately and doesn't affect any other system. Any one of these works:
  - remove the role assignments;
  - delete the enterprise application in the Navitaire tenant;
  - disable schedule `First-Tuesday-0900-Central`.
