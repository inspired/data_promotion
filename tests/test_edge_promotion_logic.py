"""Tests for the Edge Promotion playbook's logic (its global code, without phantom)."""
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "..", "soar_playbooks", "Edge_Promotion_Historical_Threat_Match",
                    "edge_promotion_logic.py")
_spec = importlib.util.spec_from_file_location("edge_promotion_logic", PATH)
L = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(L)

HOUR = 3600
DAY = 86400
FIRST = 1790839684  # 2026-10-01 07:28:04 UTC, as in ATC's tests


class TestWindow(unittest.TestCase):
    def test_window_matches_atc(self):
        # ATC format_3: time_earliest_extended = first -7d, time_entities_latest = min(last+3600, first+30d)
        self.assertEqual(L.atc_window(FIRST, FIRST + 2 * DAY), (FIRST - 7 * DAY, FIRST + 2 * DAY + 3600))
        self.assertEqual(L.atc_window(FIRST, FIRST + 60 * DAY), (FIRST - 7 * DAY, FIRST + 30 * DAY))

    def test_summary_spl_offsets(self):
        spl = L.summary_spl("1.2.3.4", 100)
        for part in ('relative_time(ioc_first, "-7d")', 'relative_time(ioc_first, "+30d")', "ioc_last+3600",
                     "index=observable_summary earliest=100 latest=now", "BY original_sourcetype",
                     "BY host original_sourcetype original_index"):
            self.assertIn(part, spl)

    def test_escape_observable(self):
        self.assertEqual(L.escape_observable('a"b\\c{d}'), 'a\\"b\\\\c{d}')
        self.assertIn('observable="a\\"b\\\\c{d}"', L.summary_spl('a"b\\c{d}', 100))

    def test_window_rows_widen_to_hours(self):
        rows = [{"original_sourcetype": "pan:traffic", "forwarders": ["hf1", "hf2"], "indexes": "netfw",
                 "earliest": str(10 * HOUR + 5), "latest": "%d.0" % (20 * HOUR + 1)}]
        self.assertEqual(L.window_rows(rows), [{"sourcetype": "pan:traffic", "hosts": ["hf1", "hf2"],
                                                "indexes": ["netfw"], "earliest": 10 * HOUR,
                                                "latest": 21 * HOUR}])

    def test_window_rows_skip_incomplete(self):
        self.assertEqual(L.window_rows([{"original_sourcetype": "x", "forwarders": [], "indexes": ["i"],
                                         "earliest": 1, "latest": 2}, {"forwarders": ["h"]}]), [])


class TestForwarders(unittest.TestCase):
    def test_map_forwarders_unknown_and_ambiguous(self):
        fw = [{"guid": "G1", "hostname": "HF1"}, {"guid": "G2", "hostname": "hf2"}, {"guid": "G3", "hostname": "hf2"}]
        self.assertEqual(L.map_forwarders(["hf1", "hf2", "hf9"], fw), (
            {"hf1": "G1"},
            ["hf2: several forwarders (G2, G3)", "hf9: no forwarder with this hostname"]))

    def test_map_forwarders_case_and_blank(self):
        mapped, skipped = L.map_forwarders(["", "hf1"], [{"guid": "g1", "hostname": "hf1"}])
        self.assertEqual((mapped, skipped), ({"hf1": "G1"}, []))


class TestPresence(unittest.TestCase):
    def test_presence_spl(self):
        spl = L.presence_spl("pan:traffic", ["netfw", "main"], ["G1", "G2"], 0, 3 * HOUR)
        self.assertTrue(spl.startswith("| tstats count WHERE "))
        for part in ('index IN ("main", "netfw")', 'sourcetype="pan:traffic"', 'edge_forwarder IN ("G1", "G2")',
                     "earliest=0 latest=10800", "BY _time span=1h edge_forwarder index", "eval hour=floor(_time)"):
            self.assertIn(part, spl)

    def test_missing_select_all_missing_merges(self):
        self.assertEqual(L.missing_select(["G1"], ["main"], 0, 3 * HOUR, []),
                         [{"forwarder": "G1", "index": "main", "earliest": 0, "latest": 3 * HOUR}])

    def test_missing_select_all_present(self):
        rows = [{"hour": h * HOUR, "edge_forwarder": "G1", "index": "main"} for h in range(3)]
        self.assertEqual(L.missing_select(["G1"], ["main"], 0, 3 * HOUR, rows), [])

    def test_missing_select_gaps_two_forwarders_two_indexes(self):
        rows = [{"hour": HOUR, "edge_forwarder": "G1", "index": "a"},
                {"hour": 0, "edge_forwarder": "G2", "index": "b"},
                {"hour": 2 * HOUR, "edge_forwarder": "G2", "index": "b"}]
        self.assertEqual(L.missing_select(["G2", "G1"], ["b", "a"], 0, 3 * HOUR, rows), [
            {"forwarder": "G1", "index": "a", "earliest": 0, "latest": HOUR},
            {"forwarder": "G1", "index": "a", "earliest": 2 * HOUR, "latest": 3 * HOUR},
            {"forwarder": "G1", "index": "b", "earliest": 0, "latest": 3 * HOUR},
            {"forwarder": "G2", "index": "a", "earliest": 0, "latest": 3 * HOUR},
            {"forwarder": "G2", "index": "b", "earliest": HOUR, "latest": 2 * HOUR},
        ])

    def test_missing_select_normalizes_rows(self):
        rows = [{"hour": "3600.0", "edge_forwarder": "g1", "index": "main"},
                {"hour": None, "edge_forwarder": "G1", "index": "main"}]
        self.assertEqual(L.missing_select(["G1"], ["main"], 0, 3 * HOUR, rows), [
            {"forwarder": "G1", "index": "main", "earliest": 0, "latest": HOUR},
            {"forwarder": "G1", "index": "main", "earliest": 2 * HOUR, "latest": 3 * HOUR}])

    def test_chunk_select(self):
        self.assertEqual([len(c) for c in L.chunk(list(range(12001)))], [5000, 5000, 2001])
        self.assertEqual(L.chunk([]), [])


class TestNote(unittest.TestCase):
    def report(self, n=1):
        return {"sourcetypes": [{"sourcetype": "st%d" % i, "forwarders": ["hf1 (G1)"], "earliest": 0,
                                 "latest": 3 * HOUR, "hours_present": 1, "hours_promoted": 2,
                                 "jobs": [{"job_id": "J%d" % i, "status": "completed", "events": 120}],
                                 "warnings": ["hf2 would read too much"]} for i in range(n)],
                "skipped": ["hf9: no forwarder with this hostname"], "message": None}

    def test_note_text_lists_jobs_and_skipped(self):
        text = L.note_text(self.report())
        for part in ("**Edge Promotion**", "st0", "1970-01-01 00:00 → 1970-01-01 03:00 UTC", "J0", "completed",
                     "promote_job=J0", "hf2 would read too much", "hf9: no forwarder with this hostname",
                     "1 hour(s) already in Splunk", "2 hour(s) promoted"):
            self.assertIn(part, text)

    def test_note_text_message(self):
        text = L.note_text({"sourcetypes": [], "skipped": [], "message": "IOC not in observable_summary"})
        self.assertIn("IOC not in observable_summary", text)

    def test_note_text_fits(self):
        text = L.note_text(self.report(1000))
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 10000)
        self.assertIn("Showing", text)


if __name__ == "__main__":
    unittest.main()
