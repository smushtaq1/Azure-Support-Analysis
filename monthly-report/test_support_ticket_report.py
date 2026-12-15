import datetime as dt
import unittest

import support_ticket_report as s

UTC = dt.timezone.utc


def msg(text, sender="supportmail@techsupport.microsoft.com", when="2026-11-03T10:00:00Z"):
    return {"created": s.parse_time(when), "sender": sender, "direction": "Outbound", "text": text}


def ticket(status="Closed", messages=(), **extra):
    base = {"id": "1", "status": status, "is_quota": False, "created": s.parse_time("2026-11-02T10:00:00Z"),
            "messages": list(messages)}
    base.update(extra)
    return base


class TimeTests(unittest.TestCase):
    def test_parse_time_formats(self):
        self.assertEqual(s.parse_time("2026-11-02T10:00:00Z"), dt.datetime(2026, 11, 2, 10, tzinfo=UTC))
        self.assertEqual(s.parse_time("2026-11-02T10:00:00.1234567+02:00"),
                         dt.datetime(2026, 11, 2, 8, 0, 0, 123456, tzinfo=UTC))
        self.assertIsNone(s.parse_time("not a date"))

    def test_period_uses_chicago_midnight_across_dst(self):
        label, _, start, end = s.reporting_period("2026-11")
        self.assertEqual(label, "2026-11")
        self.assertEqual(start, dt.datetime(2026, 11, 1, 5, tzinfo=UTC))  # CDT
        self.assertEqual(end, dt.datetime(2026, 12, 1, 6, tzinfo=UTC))    # CST

    def test_default_period_is_previous_chicago_month(self):
        # 03:00 UTC on 1 Dec is still 30 Nov in Chicago, so the previous month is October.
        self.assertEqual(s.reporting_period(now=dt.datetime(2026, 12, 1, 3, tzinfo=UTC))[0], "2026-10")
        self.assertEqual(s.reporting_period(now=dt.datetime(2027, 1, 5, 15, tzinfo=UTC))[0], "2026-12")


class AnalyseTests(unittest.TestCase):
    def test_open_ticket(self):
        self.assertEqual(s.analyse(ticket("Open", [msg("We are investigating.")]))["resolution"], s.OPEN)

    def test_platform_root_cause(self):
        t = s.analyse(ticket(messages=[msg("The root cause was a hardware failure on the underlying host node. "
                                           "The VM was moved to a healthy node.")]))
        self.assertEqual(t["resolution"], s.RCA_PLATFORM)
        self.assertTrue(t["rca_stated"])
        self.assertIn("hardware failure", t["evidence"])

    def test_negated_platform_cause_is_customer_side(self):
        t = s.analyse(ticket(messages=[msg("After review the issue was due to the NSG rule blocking traffic and "
                                           "there was no platform issue.")]))
        self.assertEqual(t["resolution"], s.RCA_CUSTOMER)

    def test_no_customer_response(self):
        t = s.analyse(ticket(messages=[msg("We have not heard back from you so we are closing this case now.")]))
        self.assertEqual(t["resolution"], s.NO_RESPONSE)

    def test_duplicate(self):
        t = s.analyse(ticket(messages=[msg("This is a duplicate case, we will continue working on case 123.")]))
        self.assertEqual(t["resolution"], s.DUPLICATE)

    def test_customer_confirms_resolved(self):
        t = s.analyse(ticket(messages=[msg("Please let us know how it goes with the test."),
                                       msg("The problem is resolved now, ok to close.", sender="ops@navitaire.com")]))
        self.assertEqual(t["resolution"], s.RESOLVED)
        self.assertEqual(t["customer_messages"], 1)

    def test_auto_closed_quota_request(self):
        t = s.analyse(ticket(is_quota=True, messages=[msg(
            "View your request online Support Your quota increase request was successfully submitted.")]))
        self.assertEqual(t["resolution"], s.QUOTA_OK)

    def test_change_support_engagement(self):
        t = s.analyse(ticket(title="Support required during CHG0263834 PAN-OS upgrade", messages=[
            msg("Hi Team, The planned change CHG0263834 has been successfully completed.")]))
        self.assertEqual(t["resolution"], s.CHANGE)

    def test_outlook_banner_removed(self):
        self.assertEqual(s.clean("You don't often get email from a@microsoft.com. Learn why this is important "
                                 "The VM is healthy."), "The VM is healthy.")

    def test_microsoft_detected_by_sender_not_direction(self):
        self.assertFalse(s.is_microsoft({"sender": "someone@accenture.com", "direction": "Outbound"}))
        self.assertTrue(s.is_microsoft({"sender": "engineer@microsoft.com", "direction": "Inbound"}))


class PatternTests(unittest.TestCase):
    def make(self, tid, title, rid, created="2026-11-05T00:00:00Z"):
        t = {"id": tid, "title": title, "created": s.parse_time(created), "subscription": "Ops",
             "subscription_id": "sub", "service": "Virtual Machine running Windows", "problem": "Cannot connect"}
        t.update(s.parse_resource(rid))
        return t

    def test_repeat_groups_and_similar_titles(self):
        rid = "/subscriptions/sub/resourceGroups/RG1/providers/Microsoft.Compute/virtualMachines/vm01"
        history = [self.make("a", "VM vm01 unexpected reboot overnight", rid, "2026-08-01T00:00:00Z"),
                   self.make("b", "Unexpected reboot overnight on vm01", rid),
                   self.make("c", "Storage account throttling", "/subscriptions/sub/resourceGroups/rg2")]
        patterns = s.build_patterns([history[1], history[2]], history)
        self.assertEqual([len(items) for _, items, _ in patterns["resource"]], [2])
        self.assertEqual(patterns["resource"][0][1][0]["resource_name"], "vm01")
        self.assertEqual(patterns["resource_group"][0][0], ("sub", "rg1"))
        self.assertEqual([t["id"] for t in patterns["similar"][0]], ["a", "b"])
        self.assertEqual(len(patterns["subscription"][0][1]), 3)


if __name__ == "__main__":
    unittest.main()
