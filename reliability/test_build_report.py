import unittest
from collections import Counter
from html.parser import HTMLParser

from build_report import (CASES, MICROSOFT_CASE_URL, SEV_TARGET, case_cards, cause_panels, cause_rows,
                          severity_analysis, slugify)


class CardReader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.summaries = 0
        self.details = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            self.links.append(attrs)
        elif tag == "summary":
            self.summaries += 1
        elif tag == "details":
            self.details.append(attrs)


class CaseCardTests(unittest.TestCase):
    def test_more_details_opens_each_actual_case_communications_view(self):
        reader = CardReader()
        reader.feed(case_cards(CASES, {}, set()))
        self.assertEqual(len(reader.links), len(CASES))
        for link, (_, ticket, *_) in zip(reader.links, CASES):
            with self.subTest(ticket=ticket):
                self.assertEqual(
                    link["href"],
                    "https://engagecenter.microsoft.com/#view/Microsoft_AzureCXP_EngageHub_Support/"
                    f"CaseDetailsMenu.MenuView/~/communications/case/{ticket}")
                self.assertEqual(link["target"], "_blank")
                self.assertEqual(set(link["rel"].split()), {"noopener", "noreferrer"})

    def test_rca_notes_remain_expandable_without_fragment_navigation(self):
        html = case_cards(CASES, {}, set())
        reader = CardReader()
        reader.feed(html)
        self.assertEqual(reader.summaries, len(CASES))
        self.assertEqual(len(reader.details), len(CASES))
        self.assertTrue(all("class" not in attrs for attrs in reader.details))
        self.assertNotIn('href="#impact-', html)
        self.assertEqual(html.count("Microsoft RCA summary:"), len(CASES))


class SeverityAnalysisTests(unittest.TestCase):
    @staticmethod
    def ticket(ticket_id, opened, highest, culpable, cause="customer_os_or_application"):
        return {"request_id": ticket_id, "severity": opened, "max_severity": highest, "microsoft_culpable": culpable,
                "root_cause_category": cause, "created": "2026-05-01T10:00:00Z", "title": "VM restart",
                "culpability_evidence": "Evidence", "resolution_summary": ""}

    def test_counts_tickets_opened_at_or_escalated_to_sev_a_or_sev_1(self):
        tickets = [
            self.ticket("2605010050000001", "A - Critical business system degraded",
                        "A - Critical business system degraded", "no"),
            self.ticket("2605010050000002", "B - Moderate Business Impact",
                        "1 \u2013 Critical business system down", "yes", "azure_platform_defect_or_outage"),
            self.ticket("2605010050000003", "B - Moderate Business Impact",
                        "A - Critical business system degraded", "unknown", "unknown"),
            self.ticket("2605010050000004", "C - Minor Business Impact", "B - Moderate Business Impact", "yes"),
        ]
        result = severity_analysis(tickets, {}, {})
        self.assertEqual((result["sev_total"], result["sev_opened"], result["sev_escalated"]), (3, 1, 2))
        self.assertEqual((result["sev_highest_a"], result["sev_highest_one"]), (2, 1))
        self.assertIn(f'href="#{SEV_TARGET}"', result["sev_link"])
        panel = result["sev_details"]
        self.assertIn(f'id="{SEV_TARGET}"', panel)
        self.assertEqual(panel.count("<tr><th scope=\"row\">"), 3)
        self.assertNotIn("2605010050000004", panel)
        self.assertIn(MICROSOFT_CASE_URL.format(ticket="2605010050000002"), panel)


class CauseBreakdownTests(unittest.TestCase):
    def test_each_cause_with_tickets_links_to_its_ticket_list(self):
        ticket = SeverityAnalysisTests.ticket("2605010050000002", "B", "B", "yes", "azure_platform_defect_or_outage")
        ticket.update(problem_start="2026-05-01T10:00:00+00:00", month="2026-05")
        labels = ("Physical hardware failure", "Maintenance")
        mechanisms = {"2605010050000002": "Physical hardware failure"}
        split = Counter({("Physical hardware failure", "Yes"): 1})
        rows = cause_rows(split, labels)
        self.assertIn(f'href="#{slugify(labels[0])}"', rows)
        self.assertNotIn(f'href="#{slugify(labels[1])}"', rows)
        panel = cause_panels([ticket], labels, mechanisms, {})
        self.assertIn(f'id="{slugify(labels[0])}"', panel)
        self.assertIn(MICROSOFT_CASE_URL.format(ticket="2605010050000002"), panel)


if __name__ == "__main__":
    unittest.main()
