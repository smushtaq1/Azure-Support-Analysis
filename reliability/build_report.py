import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from string import Template

from openpyxl import load_workbook


ATTRIBUTION = {"yes": "Yes", "likely": "Likely", "no": "No", "unknown": "Unknown", None: "Unknown"}
PLATFORM = "azure_platform_defect_or_outage"
CAUSES = {
    PLATFORM: "Platform defect or outage",
    "azure_planned_or_unplanned_maintenance": "Maintenance",
    "azure_product_limitation_or_gap": "Product limitation",
    "azure_capacity_or_quota_constraint": "Capacity or quota",
}

# Reviewed from the condensed ticket-history evidence, not inferred from alert labels.
REVIEW = {
    "Physical hardware failure": """
        2603300050001140 2602110050002196 2605210050003023 2601150030001532 2601280050000508
        2610260050001531 2607130050004255 2609100050001652 2604200050003239 2604200050004198
        2610230050000983 2606190050000034 2610300050004000 2606260050000608 2608040040001897
    """,
    "Azure software / firmware failure": """
        2606010050002538 2611080050000153 2609030050000811 2604290050004155 2604280050004301
        2606280050000011 2603220050000409 2610140050002256 2611020050000742
        2611110050004155 2607160050003500 2605130050000705 2604300030000298
        2607230030002088 2606170050004657 2608030050001887
    """,
    "Azure software defect: billing, management or reporting": """
        2610010030001695 2607310050003201 2604130040000636 2609030050003594 2609160030002430
        2604140030001637 2605110050001873 2607300030005669 2608060050003109 2606080030001028
        2605040040005137 2605060040002222
    """,
    "Microsoft guest software regression (not Azure platform)": """
        2609140050000221 2604220050002557 2512170050001183
    """,
    "Predictive hardware degradation (no outage documented)": "2602140050000358 2608110050000003",
}
UNSPECIFIED = "Hardware vs. software not established"

# Both records describe the same resource and operational event; these are not shared-ID confirmations.
CORROBORATED = {
    "2605290050002919": ("807921026", "Node fault and recovery on another host."),
    "2603220050000409": ("766571887", "Platform redeployment and recovery."),
    "2607230030006334": ("839615517", "Platform redeployment and recovery."),
    "2611020050000120": ("897084666", "Node fault and recovery on a healthy node."),
    "2608260050001245": ("857269614", "Unhealthy node and platform relocation."),
    "2607160050003500": ("835634118", "Unhealthy node and redeployment; firmware detail from the ticket only."),
    "2604200050003239": ("782999541", "Node fault and relocation; physical hardware detail from the ticket only."),
    "2611040050004677": ("899545165", "Node fault and relocation; disk-health detail from the ticket only."),
}
REVIEW_NOTES = {
    "2609030050003594": "Nearby alert describes placement and user operations; no firmware PIR link in the export.",
    "2607160050000112": "Nearby alert is predictive degradation; it does not corroborate the SDN offload failure.",
    "2611100050002098": "Nearby alert does not establish cause; revised RCA retracted initial host attribution.",
    "2607230030002088": "Nearby redeployment alert does not identify the MANA placement defect or Service Health incident.",
    "2607220050003750": "Service Health ID 8ZX7-QHZ is not present in the monitoring export.",
    "2609070050001719": "Service Health ID CRCT-01G is absent; the nearby node fault does not establish the same cause.",
    "2604280050004301": "Ticket history explicitly marks this as a duplicate of 2604290050004155.",
    "2611020050000742": "Ticket history describes this as a follow-up RCA; do not treat it as a new outage.",
}
CASES = (
    ("security-remediation", "2604090050000034", "Apr 9 | Production gateway restarts",
     "Four production network appliance VMs became unavailable, delaying airline check-in. "
     "The Major Incidents report records 35 minutes of service disruption; the Microsoft ticket does not give a business-outage duration.",
     "Microsoft's Product Group said Azure intentionally evacuated hosts for a one-time security remediation. "
     "The VMs restarted on healthy hosts through Azure's automated recovery. "
     "The final RCA says hardware failure, a software defect, or ongoing platform instability did not trigger the restarts."),
    ("airport-operations", "2606160050004423", "Jun 16 | Airport check-in and boarding disruption",
     "Passenger check-in and boarding were unavailable for about 40 minutes. "
     "Microsoft's follow-up attributed the failure to the customer-managed F5 appliance, not Azure host networking.",
     "A planned Azure host networking update preceded the outage. The active F5 appliance stopped answering "
     "load balancer health probes and did not fail over to the standby, leaving no healthy backend. "
     "Restarting the active appliance restored traffic. Microsoft's follow-up found the host networking stack remained healthy."),
    ("uk-south-maintenance", "2605080050003114", "May 2 | UK South gateway maintenance",
     "Gateway VMs were stopped from 04:33 to 10:40 UTC (6 h 7 min). "
     "This is VM unavailability, not a measured airline outage.",
     "A routine Azure host software update required four VMs on the host to be stopped and restarted. "
     "The VMs came back online automatically when maintenance completed. The RCA notes that BGP sessions "
     "and network paths had to re-establish during recovery."),
    ("host-hardware", "2604200050003239", "Apr 20 | Physical host hardware failure",
     "Customers could not search flight availability for four minutes; booking fell and check-in was unaffected. "
     "The ticket and monitoring evidence corroborate a host fault and recovery, not the duration of customer impact.",
     "Microsoft reported that a physical host hardware failure affected its VMs at around 13:20 UTC. "
     "Azure automatically moved the VM to a healthy node. The RCA did not identify the specific failed component."),
    ("host-firmware", "2607160050003500", "Jul 16 | Host OS / firmware interaction",
     "VM availability returned after about 17 minutes. Monitoring records an unhealthy node and successful redeployment.",
     "The host became unresponsive, triggering an Azure-initiated reboot and relocation to a healthy node. "
     "Microsoft's investigation pointed to a low-level interaction between the host OS and firmware, "
     "but the RCA did not identify a specific defect."),
    ("sql-shared-disk", "2611120050004600", "Nov 12 | Shared-disk interruption",
     "A clustered disk failure caused about 23 minutes of SQL Server service degradation. "
     "The Azure VM stayed running.",
     "Microsoft confirmed a brief Azure storage interruption with 15 to 30 seconds of elevated I/O latency "
     "and identified backend storage load balancing as the probable source. Windows logs showed that a clustered "
     "disk failure stopped SQL Server, which recovered automatically. Microsoft did not establish that the failed "
     "cluster disk mapped to the affected Azure storage volume."),
)
# Billing profile codes and multi-part Azure resource names are internal identifiers.
SENSITIVE = (
    (re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{3}\b"), "[billing ID]"),
    (re.compile(r"\b[a-z][a-z0-9]*(?:-[a-z0-9]+){3,}\b", re.I), "[resource]"),
)
ARM_ID = re.compile(r"/subscriptions/[^/]+/resourcegroups/[^/]+/providers/[^/]+(?:/[^/]+/[^/]+)+")
WINDOW = timedelta(hours=2)


def utc(value):
    if not value:
        return None
    result = datetime.fromisoformat(value)
    if result.utcoffset() != timedelta(0):
        raise ValueError(f"Expected an explicit UTC timestamp, got {value!r}")
    return result


def arm_id(value):
    normalized = (value or "").strip().rstrip("/").lower()
    return normalized if ARM_ID.fullmatch(normalized) else None


def export_rows(directory, name):
    with (directory / (name + ".csv")).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def classify(ticket, mechanisms):
    if ATTRIBUTION[ticket["microsoft_culpable"]] not in ("Yes", "Likely"):
        return "Not in Yes / Likely cohort"
    category = ticket["root_cause_category"]
    if category == PLATFORM:
        return mechanisms.get(ticket["request_id"], UNSPECIFIED)
    return CAUSES.get(category, "Other")


def correlate(ticket, by_resource, start, end):
    ticket_id = ticket["request_id"]
    resource = arm_id(ticket["resource_id"])
    reported_start = utc(ticket["problem_start"])
    candidates = {}
    if resource and reported_start:
        candidates = {
            incident_id: when for incident_id, when in by_resource[resource]
            if abs(when - reported_start) <= WINDOW
        }
    if ticket_id in CORROBORATED:
        expected, rationale = CORROBORATED[ticket_id]
        if set(candidates) != {expected}:
            raise ValueError(f"Re-review monitored link for {ticket_id}; candidate set changed.")
        return "Corroborated", candidates, rationale
    if len(candidates) > 1:
        status = "Ambiguous candidates"
    elif candidates:
        status = "Time/resource candidate only"
    elif reported_start and not start <= reported_start <= end:
        status = "Outside observed date range"
    elif not resource or not reported_start:
        status = "Missing full resource ID or UTC start"
    else:
        status = "No candidate in window"
    return status, candidates, REVIEW_NOTES.get(ticket_id, "")


def table_rows(rows):
    return "".join("<tr><th scope=\"row\">" + escape(str(row[0])) + "</th>"
                   + "".join(f"<td>{escape(str(value))}</td>" for value in row[1:]) + "</tr>" for row in rows)


MICROSOFT_CASE_URL = (
    "https://engagecenter.microsoft.com/#view/Microsoft_AzureCXP_EngageHub_Support/"
    "CaseDetailsMenu.MenuView/~/communications/case/{ticket}"
)


def case_cards(cases, corroborated, reported_tickets):
    cards = []
    for slug, ticket, title, description, rca in cases:
        target = f"impact-{escape(slug)}"
        title = escape(title)
        source = "VM export: corroborated" if ticket in corroborated else "Ticket history only for stated impact"
        if ticket in reported_tickets:
            source = "Major Incidents report for stated impact"
            if ticket in corroborated:
                source += "; VM export corroborates the event"
        cards.append(
            f'<article><h3>{title}</h3><p>{escape(description)}</p><p class="tag">{source}</p>'
            f'<a class="case-details-link" id="{target}-summary" '
            f'href="{escape(MICROSOFT_CASE_URL.format(ticket=ticket))}" target="_blank" rel="noopener noreferrer" '
            f'aria-label="More details: {title} (opens Microsoft case in a new tab)">More details</a>'
            f'<details id="{target}"><summary>RCA summary</summary>'
            f'<p><strong>Microsoft support ticket:</strong> {escape(ticket)}</p>'
            f'<p><strong>Microsoft RCA summary:</strong> {escape(rca)}</p>'
            '</details></article>'
        )
    return "".join(cards)


def redact(text):
    text = " ".join(str(text or "").split())
    for pattern, replacement in SENSITIVE:
        text = pattern.sub(replacement, text)
    return text


def slugify(label):
    return "cause-" + re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")


def cause_rows(split, labels):
    rows = []
    for label in labels:
        total = split[label, "Yes"] + split[label, "Likely"]
        name = (f'<a id="{slugify(label)}-summary" href="#{slugify(label)}">{escape(label)}</a>'
                if total else escape(label))
        rows.append(f'<tr><th scope="row">{name}</th><td>{split[label, "Yes"]}</td>'
                    f'<td>{split[label, "Likely"]}</td><td>{total}</td></tr>')
    return "".join(rows)


def case_link(ticket_id):
    ticket_id = escape(str(ticket_id))
    return (f'<a href="{escape(MICROSOFT_CASE_URL.format(ticket=ticket_id))}" target="_blank" '
            f'rel="noopener noreferrer" title="Open Microsoft case {ticket_id} in a new tab">{ticket_id}</a>')


def evidence_cell(ticket, case_rca):
    outcome = (f'<br><span class="muted">Outcome: {escape(redact(ticket["resolution_summary"]))}</span>'
               if ticket["resolution_summary"] else "")
    evidence = case_rca.get(ticket["request_id"], ticket["culpability_evidence"]) or "No evidence recorded."
    return f'<td>{escape(redact(evidence))}{outcome}</td>'


def drill_panel(target, heading, columns, body, back, css=""):
    head = "".join(f'<th scope="col">{escape(column)}</th>' for column in columns)
    return (f'<div class="case-details drill{css}" id="{target}" tabindex="-1"><h3>{escape(heading)}</h3>'
            '<p class="muted">Ticket numbers open the Microsoft case in a new tab (Microsoft sign-in required).</p>'
            f'<div class="table"><table aria-label="{escape(heading)}"><thead><tr>{head}</tr></thead>'
            f'<tbody>{body}</tbody></table></div><a href="#{target}-summary">{escape(back)}</a></div>')


def cause_panels(attributed, labels, mechanisms, case_rca):
    groups = defaultdict(list)
    for ticket in attributed:
        groups[classify(ticket, mechanisms)].append(ticket)
    panels = []
    for label in labels:
        rows = sorted(groups[label], key=lambda t: (t["problem_start"] or t["month"] or "", t["request_id"]))
        if not rows:
            continue
        body = "".join(
            f'<tr><th scope="row">{case_link(t["request_id"])}</th>'
            f'<td>{escape((t["problem_start"] or "")[:10] or str(t["month"] or ""))}</td>'
            f'<td>{ATTRIBUTION[t["microsoft_culpable"]]}</td><td>{escape(redact(t["title"]))}</td>'
            + evidence_cell(t, case_rca) + "</tr>"
            for t in rows)
        panels.append(drill_panel(slugify(label), f"{label}: {len(rows)} tickets",
                                  ("Ticket", "Problem start", "Attribution", "Ticket title", "Evidence and outcome"),
                                  body, "Back to cause breakdown"))
    return "".join(panels)


SEV_TARGET = "cause-sev-a-sev-1"
WORKBOOK_CAUSES = {
    "customer_os_or_application": "Customer OS or application",
    "customer_configuration_or_error": "Customer configuration or error",
    "third_party_software": "Third-party software",
    "request_fulfilled_admin_action": "Request fulfilled / admin action",
    "transient_not_reproducible": "Transient, not reproducible",
    "guidance_only": "Guidance only",
    "unknown": "Unknown",
    None: "Not classified",
}


def severity_level(value):
    # Workbook values look like "A - Critical business system degraded" or "1 - Critical business system down".
    code = str(value or "").strip()[:1].upper()
    return f"Sev {code}" if code in ("1", "A", "B", "C") else "Unknown"


def cause_label(ticket, mechanisms):
    if ATTRIBUTION[ticket["microsoft_culpable"]] in ("Yes", "Likely"):
        return classify(ticket, mechanisms)
    category = ticket["root_cause_category"]
    return WORKBOOK_CAUSES.get(category) or CAUSES.get(category) or str(category).replace("_", " ").capitalize()


def top(counter, limit=3):
    return ", ".join(f"{escape(label)} ({count})" for label, count in counter.most_common(limit))


def severity_analysis(tickets, mechanisms, case_rca):
    critical = ("Sev A", "Sev 1")
    rows = [t for t in tickets if severity_level(t["max_severity"]) in critical
            or severity_level(t["severity"]) in critical]
    if not rows:
        raise ValueError("No Sev A / Sev 1 tickets found; check the workbook severity columns.")
    opened = [t for t in rows if severity_level(t["severity"]) in critical]
    escalated = [t for t in rows if t not in opened]
    highest = Counter(severity_level(t["max_severity"]) for t in rows)
    attribution = {t["request_id"]: ATTRIBUTION[t["microsoft_culpable"]] for t in rows}
    microsoft = [t for t in rows if attribution[t["request_id"]] in ("Yes", "Likely")]
    other = [t for t in rows if attribution[t["request_id"]] in ("No", "Unknown")]
    sev_one = [t for t in rows if severity_level(t["max_severity"]) == "Sev 1"]
    all_ms = sum(ATTRIBUTION[t["microsoft_culpable"]] in ("Yes", "Likely") for t in tickets)
    opened_ids = {t["request_id"] for t in opened}

    attribution_rows = table_rows(
        (label, sum(attribution[k] == label for k in opened_ids),
         sum(attribution[t["request_id"]] == label for t in escalated),
         sum(value == label for value in attribution.values()))
        for label in ("Yes", "Likely", "No", "Unknown"))
    ms_split = Counter((classify(t, mechanisms), attribution[t["request_id"]]) for t in microsoft)
    ms_labels = sorted({label for label, _ in ms_split}, key=lambda l: (-ms_split[l, "Yes"] - ms_split[l, "Likely"], l))
    cause_table = table_rows((label, ms_split[label, "Yes"], ms_split[label, "Likely"],
                              ms_split[label, "Yes"] + ms_split[label, "Likely"]) for label in ms_labels)
    findings = (
        f"<li><strong>Escalation, not initial severity, drives the critical population.</strong> "
        f"Only {len(opened)} of {len(rows)} tickets were opened at Sev A or Sev 1; {len(escalated)} were raised "
        f"after opening ({sum(severity_level(t['max_severity']) == 'Sev A' for t in escalated)} to Sev A, "
        f"{sum(severity_level(t['max_severity']) == 'Sev 1' for t in escalated)} to Sev 1).</li>"
        f"<li><strong>Microsoft attribution is higher than average.</strong> {len(microsoft)} tickets "
        f"({len(microsoft) / len(rows):.1%}) are Yes or Likely Microsoft, against {all_ms / len(tickets):.1%} "
        f"across all tickets. Leading reviewed causes: {top(Counter(classify(t, mechanisms) for t in microsoft))}.</li>"
        f"<li><strong>Most critical tickets were not Microsoft failures.</strong> "
        f"{sum(attribution[t['request_id']] == 'No' for t in other)} are classified No and "
        f"{sum(attribution[t['request_id']] == 'Unknown' for t in other)} Unknown. Leading workbook causes: "
        f"{top(Counter(cause_label(t, mechanisms) for t in other))}.</li>"
        f"<li><strong>Sev 1 (critical system down):</strong> {len(sev_one)} tickets, "
        f"{sum(attribution[t['request_id']] in ('Yes', 'Likely') for t in sev_one)} attributed to Microsoft.</li>"
    )
    ordered = sorted(rows, key=lambda t: (str(t["created"] or ""), t["request_id"]))
    body = "".join(
        f'<tr><th scope="row">{case_link(t["request_id"])}</th><td>{escape(str(t["created"] or "")[:10])}</td>'
        f'<td>{severity_level(t["severity"])}</td><td>{severity_level(t["max_severity"])}</td>'
        f'<td>{attribution[t["request_id"]]}</td><td>{escape(cause_label(t, mechanisms))}</td>'
        f'<td>{escape(redact(t["title"]))}</td>' + evidence_cell(t, case_rca) + "</tr>"
        for t in ordered)
    panel = drill_panel(SEV_TARGET, f"Sev A / Sev 1 tickets (opened or escalated): {len(rows)} tickets",
                        ("Ticket", "Opened", "Opened at", "Highest", "Attribution", "Cause", "Ticket title",
                         "Evidence and outcome"),
                        body, "Back to Sev A / Sev 1 analysis", " sev-list")
    return dict(
        sev_total=len(rows), sev_opened=len(opened), sev_escalated=len(escalated),
        sev_highest_a=highest["Sev A"], sev_highest_one=highest["Sev 1"],
        sev_link=(f'<a class="case-details-link" id="{SEV_TARGET}-summary" href="#{SEV_TARGET}">'
                  f'List all {len(rows)} Sev A / Sev 1 tickets</a>'),
        sev_findings=findings, sev_attr=attribution_rows, sev_causes=cause_table, sev_details=panel,
    )


UNSAFE = re.compile(r"/subscriptions/|https?://|[\w.+-]+@[\w-]+\.\w|\b[0-9a-f]{8}-[0-9a-f]{4}-|"
                    r"\b\d{1,3}(?:\.\d{1,3}){3}\b|(?<!\d)(?!2\d{15}(?!\d))\d{9,}(?!\d)", re.I)


def major_incident_table(rows, tickets_by_id, label):
    body = []
    for row in rows:
        refs = row["tickets"]
        if refs:
            links = ", ".join(f"{escape(ref)} ({'in workbook' if ref in tickets_by_id else 'not in workbook'})"
                              for ref in refs)
        else:
            links = "No support case listed"
        body.append(
            f'<tr><th scope="row">{escape(row["opened"])}</th><td>{row["minutes"]}</td>'
            f'<td style="text-align:left">{escape(row["disruption"])}'
            '<details><summary>RCA and workbook comparison</summary>'
            f'<p><strong>Incident report RCA:</strong> {escape(row["rca"])}</p>'
            f'<p><strong>Microsoft support case:</strong> {links}</p>'
            f'<p><strong>Cross-check:</strong> {escape(row["comparison"])}</p>'
            '</details></td></tr>')
    return (
        f'<details><summary>{label} incident evidence ({len(rows)} records)</summary>'
        f'<div class="table"><table aria-label="{label} major incident business impact">'
        '<thead><tr><th scope="col">Incident opened</th><th scope="col">Reported minutes</th>'
        '<th scope="col" style="text-align:left">Disruption and evidence</th></tr></thead>'
        f'<tbody>{"".join(body)}</tbody></table></div></details>')


def major_incident_evidence(tickets_by_id):
    review = json.loads(Path(__file__).with_name("major_incidents.json").read_text(encoding="utf-8"))
    through = datetime.strptime(review["reviewed_through"], "%Y-%m-%d")
    current, earlier, seen = [], [], set()
    for row in sorted(review["incidents"], key=lambda r: (r["opened"], r["incident"])):
        opened = datetime.strptime(row["opened"], "%Y-%m-%d")
        if (not re.fullmatch(r"INC\d+", row["incident"]) or row["incident"] in seen
                or opened > through or type(row["minutes"]) is not int or row["minutes"] <= 0
                or any(not re.fullmatch(r"2\d{15}", ref) for ref in row["tickets"])):
            raise ValueError(f'Invalid or duplicate major incident record: {row["incident"]}')
        seen.add(row["incident"])
        (current if opened.year == through.year else earlier).append(row)
    if not current:
        raise ValueError(f"No reviewed major incidents opened in {through.year}.")

    def matched(rows):
        return sum(any(ref in tickets_by_id for ref in row["tickets"]) for row in rows)

    reported_tickets = {ref for row in current for ref in row["tickets"] if ref in tickets_by_id}
    period = " to ".join(datetime.strptime(current[i]["opened"], "%Y-%m-%d").strftime("%B %Y") for i in (0, -1))
    html = (
        f'<p>Reviewed <strong>{review["emails_reviewed"]} Major Incidents Azure Report emails</strong> in the Inbox, sent in '
        f'{through.year} through {through:%d %b %Y}. They describe <strong>{len(current)} incident records</strong> '
        f'opened from {period}; <strong>{matched(current)} of {len(current)}</strong> cite a Microsoft support case '
        'that is in the workbook. The July follow-up did not add any incidents. Coverage ends in October; '
        'this does not establish that there were no later incidents.</p>'
        '<p class="muted">An exact case-number match links the records, but does not make the reported duration '
        'or RCA independently confirmed. More than one incident can cite the same case. The listed minutes are '
        'from the operational emails; do not add them up or treat declines in volume as a complete outage.</p>'
        + major_incident_table(current, tickets_by_id, through.year)
    )
    if earlier:
        earlier_years = sorted({row["opened"][:4] for row in earlier})
        html += (
            f'<p>{len(earlier)} incident records from {" to ".join(earlier_years)} were reviewed separately; '
            f'{matched(earlier)} cite a case in the workbook. They are excluded from the {through.year} incident count.</p>'
            + major_incident_table(earlier, tickets_by_id, " to ".join(earlier_years))
        )
    return html, reported_tickets


def build(workbook_path, telemetry, output, audit_path):
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        values = iter(workbook["Tickets"].values)
        headers = next(values)
        tickets = [dict(zip(headers, row)) for row in values if row[0]]
        summary = {row[0]: row[1] for row in workbook["MS failure summary"].values if row[0]}
    finally:
        workbook.close()
    tickets_by_id = {ticket["request_id"]: ticket for ticket in tickets}
    if len(tickets_by_id) != len(tickets):
        raise ValueError("Duplicate ticket IDs in the workbook.")

    attribution = Counter(ATTRIBUTION[ticket["microsoft_culpable"]] for ticket in tickets)
    attributed = [t for t in tickets if ATTRIBUTION[t["microsoft_culpable"]] in ("Yes", "Likely")]
    expected = {"Yes": "Yes - clear Microsoft failure", "Likely": "Likely - probable Microsoft failure",
                "No": "No - customer, third party or guidance", "Unknown": "Unknown / not established"}
    if (any(attribution[key] != summary[label] for key, label in expected.items())
            or len(tickets) != summary["All tickets"] or len(attributed) != summary["Total attributable to Microsoft"]):
        raise ValueError("Ticket row counts do not reconcile to MS failure summary.")
    broad = Counter(CAUSES.get(t["root_cause_category"], "Other") for t in attributed)
    summary_categories = ("Platform defect or outage", "Planned/unplanned host maintenance", "Product limitation or gap",
                          "Capacity or quota constraint", "Other (transient, admin action, unclassified)")
    if any(broad[key] != summary[label] for key, label in zip((*CAUSES.values(), "Other"), summary_categories)):
        raise ValueError("Ticket cause totals do not reconcile to MS failure summary.")
    mechanisms = {}
    for label, ids in REVIEW.items():
        for ticket_id in ids.split():
            ticket = tickets_by_id[ticket_id]
            if (ticket_id in mechanisms or ATTRIBUTION[ticket["microsoft_culpable"]] not in ("Yes", "Likely")
                    or ticket["root_cause_category"] != PLATFORM):
                raise ValueError(f"Invalid reviewed mechanism assignment: {ticket_id}")
            mechanisms[ticket_id] = label

    incident_rows = export_rows(telemetry, "Incidents")
    alerts = export_rows(telemetry, "Alerts")
    updates = export_rows(telemetry, "RemediationEvents")
    incidents = {row["IncidentId"]: row for row in incident_rows}
    if len(incidents) != len(incident_rows) or "" in incidents:
        raise ValueError("Missing or duplicate VM Stability incident IDs.")
    for ticket in tickets:
        evidence = " ".join(str(ticket[field] or "") for field in ("title", "culpability_evidence", "resolution_summary"))
        if incidents.keys() & set(re.findall(r"(?<!\d)\d{9}(?!\d)", evidence)):
            raise ValueError(f"Possible shared alert ID in {ticket['request_id']}; verify it before publishing.")
    if any(row["IncidentId"] not in incidents for row in updates):
        raise ValueError("A remediation update refers to an unknown incident.")
    times = {key: utc(row["AlertStartUtc"]) for key, row in incidents.items()}
    start = min(t for t in times.values() if t)
    end = max(t for t in times.values() if t)
    by_resource = defaultdict(set)
    for row in alerts:
        incident_id = row["IncidentId"]
        when = utc(row["AlertStartUtc"])
        if when != times[incident_id]:
            raise ValueError(f"Inconsistent alert start for {incident_id}.")
        resource = arm_id("/subscriptions/{SubscriptionId}/resourceGroups/{ResourceGroup}"
                          "/providers/{ResourceType}/{ResourceName}".format_map(row))
        if not resource:
            raise ValueError(f"Invalid alert resource identity for {incident_id}.")
        if when:
            by_resource[resource].add((incident_id, when))

    results = {key: correlate(ticket, by_resource, start, end) for key, ticket in tickets_by_id.items()}
    if not CORROBORATED.keys() <= results.keys():
        raise ValueError("A reviewed monitoring link refers to a missing ticket.")
    good = {key: next(iter(candidates)) for key, (status, candidates, _) in results.items()
            if status == "Corroborated"}
    cross = Counter((status, ATTRIBUTION[tickets_by_id[key]["microsoft_culpable"]])
                    for key, (status, _, _) in results.items())
    split = Counter((classify(t, mechanisms), ATTRIBUTION[t["microsoft_culpable"]]) for t in attributed)
    trend = Counter((t["month"], ATTRIBUTION[t["microsoft_culpable"]]) for t in tickets)
    months = sorted({t["month"] for t in tickets})
    ticket_labels = tuple(expected)
    split_labels = (*REVIEW, UNSPECIFIED, *list(CAUSES.values())[1:], "Other")
    statuses = ("Corroborated", "Time/resource candidate only", "Ambiguous candidates", "Outside observed date range",
                "Missing full resource ID or UTC start", "No candidate in window")

    def breakdown(counts, labels, fields):
        return table_rows((label, *(counts[label, field] for field in fields),
                           sum(counts[label, field] for field in fields)) for label in labels)

    if not {ticket for _, ticket, *_ in CASES} <= tickets_by_id.keys():
        raise ValueError("A featured case refers to a missing ticket.")
    date_range = f"{start:%d %b %Y} to {end:%d %b %Y}"
    major_incidents, reported_tickets = major_incident_evidence(tickets_by_id)
    case_rca = {ticket: rca for _, ticket, _, _, rca in CASES}
    template = Template((Path(__file__).with_name("report.html")).read_text(encoding="utf-8"))
    html = template.substitute(
        total=len(tickets), yes=attribution["Yes"], likely=attribution["Likely"], no=attribution["No"],
        unknown=attribution["Unknown"], attributed=len(attributed), share=f"{len(attributed) / len(tickets):.1%}",
        period=escape(f"{months[0]} to {months[-1]}"), span=date_range,
        incidents=f"{len(incidents):,}", alerts=f"{len(alerts):,}", updates=f"{len(updates):,}",
        missing_starts=sum(when is None for when in times.values()),
        linked=len(good), linked_events=len(set(good.values())),
        hardware=sum(split["Physical hardware failure", label] for label in ticket_labels),
        software=sum(split["Azure software / firmware failure", label] for label in ticket_labels),
        management=sum(split["Azure software defect: billing, management or reporting", label] for label in ticket_labels),
        broad=table_rows((key, broad[key]) for key in (*CAUSES.values(), "Other")),
        mechanisms=cause_rows(split, split_labels),
        cause_details=cause_panels(attributed, split_labels, mechanisms, case_rca),
        coverage=breakdown(cross, statuses, ticket_labels), trend=breakdown(trend, months, ticket_labels),
        major_incidents=major_incidents,
        cases=case_cards(CASES, good, reported_tickets),
        **severity_analysis(tickets, mechanisms, case_rca),
    )
    checked_html = html.replace("https://azuremonitoringalert.azurewebsites.net/", "")
    checked_html = re.sub(re.escape(MICROSOFT_CASE_URL).replace(re.escape("{ticket}"), r"2\d{15}"), "", checked_html)
    leak = UNSAFE.search(checked_html)
    if leak:
        raise ValueError(f"Unsanitized content in report: {leak.group(0)!r}")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(html, encoding="utf-8")
    if audit_path:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("Ticket ID", "Attribution", "Reviewed cause", "Workbook UTC start", "Link status",
                             "Candidate alert IDs", "Candidate alert starts UTC", "Review note"))
            for key, ticket in tickets_by_id.items():
                status, candidates, note = results[key]
                ordered = sorted(candidates.items())
                writer.writerow((key, ATTRIBUTION[ticket["microsoft_culpable"]], classify(ticket, mechanisms),
                                 ticket["problem_start"], status, "; ".join(k for k, _ in ordered),
                                 "; ".join(when.isoformat() for _, when in ordered), note))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build Azure Reliability Evidence Brief from local exports.")
    parser.add_argument("--workbook", type=Path, required=True)
    parser.add_argument("--telemetry", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--audit", type=Path, help="Optional internal-only ticket and alert link ledger.")
    args = parser.parse_args()
    if args.audit and args.audit.resolve() == args.output.resolve():
        parser.error("--audit must be a different file from --output")
    build(args.workbook, args.telemetry, args.output, args.audit)
