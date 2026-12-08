import json
import resource
import subprocess
import sys
import time
import unittest
from threading import Thread

from app.access import Actor
from app.domain import calibration
from app.domain.contracts import POLICY, RECORDS
from app.domain.workflow import apply
from app.errors import BusinessError
from app.http_api import create_server
from tests.support import CatalogCase, PUBLISHER, VIEWER

STAFF = {"actor": "staff", "role": "editor"}

EXTRA_SCREENINGS = [
    {"id": "WT-late", "kind": "screening", "film": "sea-cards", "title": "潮线信片午夜加场",
     "genres": ["documentary", "coast"], "start": 600, "seats": 3, "accessible": 1},
    {"id": "WT-dawn", "kind": "screening", "film": "roof-chorus", "title": "屋脊合唱清晨场",
     "genres": ["music"], "start": 390, "seats": 2, "accessible": 0},
    {"id": "WT-midnight", "kind": "screening", "film": "roof-chorus", "title": "屋脊合唱午夜场",
     "genres": ["music"], "start": 660, "seats": 2, "accessible": 0},
]
SIX_SCREENINGS = ["WT-noon", "WT-evening", "WT-roof", "WT-late", "WT-dawn", "WT-midnight"]


def scenario_replay():
    """题目场景：六场回放。

    晚场：8 次 3–11 分钟认领，12 次 20–21 分钟才到，1 次 25 分钟才到，12 次没来。
    另一同段晚场：70 次认领，56 次 22 分钟前，其余 14 次 22–28 分钟。
    其余四场：十二分钟已够。
    """
    replay = [("WT-evening", minute) for minute in (3, 4, 5, 6, 7, 8, 9, 11)]
    replay += [("WT-evening", 20)] * 6 + [("WT-evening", 21)] * 6
    replay += [("WT-evening", 25)]
    replay += [("WT-evening", None)] * 12
    replay += [("WT-late", minute) for minute in (18, 19, 20, 21) * 14]
    replay += [("WT-late", minute) for minute in (22, 23, 24, 25, 26, 27, 28) * 2]
    for screening in ("WT-noon", "WT-roof", "WT-dawn", "WT-midnight"):
        replay += [(screening, minute) for minute in (3, 4, 5, 6, 7, 8, 9, 10)]
        replay += [(screening, None)] * 2
    return [{"screening": screening, "arrival": arrival} for screening, arrival in replay]


def scenario_plan():
    entries = calibration.parse({"replay": scenario_replay()})
    return calibration.plan(entries, set(SIX_SCREENINGS))


def seeded_replay():
    replay = [("WT-evening", minute) for minute in (3, 4, 5, 6, 7, 8, 9, 11)]
    replay += [("WT-evening", 20)] * 6 + [("WT-evening", 21)] * 6 + [("WT-evening", 25)]
    replay += [("WT-evening", None)] * 12
    replay += [("WT-noon", minute) for minute in (3, 4, 5, 6, 7, 8, 9, 10)] + [("WT-noon", None)] * 2
    replay += [("WT-roof", minute) for minute in (2, 3, 4, 5)]
    return [{"screening": screening, "arrival": arrival} for screening, arrival in replay]


class PlanTests(unittest.TestCase):
    def test_scenario_holds_meet_all_constraints(self):
        rows = {row["screening"]: row for row in scenario_plan()}
        self.assertEqual(rows["WT-evening"]["hold_minutes"], 22)
        self.assertEqual(rows["WT-late"]["hold_minutes"], 22)
        for screening in ("WT-noon", "WT-roof", "WT-dawn", "WT-midnight"):
            self.assertEqual(rows[screening]["hold_minutes"], 12)
        # 每场八成会来的人在到期前认领
        evening = rows["WT-evening"]
        self.assertEqual((evening["covered"], evening["comers"]), (20, 21))
        self.assertGreaterEqual(evening["covered"] / evening["comers"], 0.8)
        late = rows["WT-late"]
        self.assertEqual((late["covered"], late["comers"]), (56, 70))
        self.assertEqual(late["share"], 0.8)
        # 六场平均不超 16 分钟、单场均不超 25 分钟
        self.assertLessEqual(sum(row["hold_minutes"] for row in rows.values()), 16 * 6)
        self.assertLessEqual(max(row["hold_minutes"] for row in rows.values()), 25)

    def test_arrival_exactly_at_expiry_is_not_covered(self):
        replay = [{"screening": "WT-noon", "arrival": 11}] * 4 + [{"screening": "WT-noon", "arrival": 12}]
        entries = calibration.parse({"replay": replay})
        (row,) = calibration.plan(entries, {"WT-noon"})
        # 第 4 名到场者在 11 分钟，暂留 12 分钟恰好覆盖；12 分钟到场者被排除
        self.assertEqual((row["hold_minutes"], row["covered"], row["comers"]), (12, 4, 5))
        replay = [{"screening": "WT-noon", "arrival": 12}] * 5
        (row,) = calibration.plan(calibration.parse({"replay": replay}), {"WT-noon"})
        self.assertEqual(row["hold_minutes"], 13)

    def test_never_came_screening_keeps_baseline(self):
        replay = [{"screening": "WT-noon", "arrival": None}] * 7
        (row,) = calibration.plan(calibration.parse({"replay": replay}), {"WT-noon"})
        self.assertEqual((row["hold_minutes"], row["comers"], row["covered"], row["share"]),
                         (12, 0, 0, None))

    def test_single_screening_cap_is_enforced(self):
        replay = [{"screening": "WT-noon", "arrival": 30}] * 5
        with self.assertRaises(ValueError):
            calibration.plan(calibration.parse({"replay": replay}), {"WT-noon"})
        # 单场可到 25 分钟，但须有足够的场维持平均不超 16 分钟
        replay = [{"screening": "WT-noon", "arrival": 24}] * 5
        for screening in SIX_SCREENINGS[1:]:
            replay += [{"screening": screening, "arrival": 3}] * 5
        rows = {row["screening"]: row for row in calibration.plan(calibration.parse({"replay": replay}),
                                                                  set(SIX_SCREENINGS))}
        self.assertEqual(rows["WT-noon"]["hold_minutes"], 25)
        replay = [{"screening": "WT-noon", "arrival": 24}] * 5
        with self.assertRaises(ValueError):
            calibration.plan(calibration.parse({"replay": replay}), {"WT-noon"})

    def test_average_cap_is_enforced(self):
        replay = [{"screening": screening, "arrival": 21} for screening in SIX_SCREENINGS for _ in range(21)]
        with self.assertRaises(ValueError):
            calibration.plan(calibration.parse({"replay": replay}), set(SIX_SCREENINGS))

    def test_unknown_screening_is_rejected(self):
        replay = [{"screening": "WT-ghost", "arrival": 3}]
        with self.assertRaises(ValueError):
            calibration.plan(calibration.parse({"replay": replay}), {"WT-noon"})

    def test_plan_is_deterministic(self):
        first, second = scenario_plan(), scenario_plan()
        self.assertEqual(first, second)
        self.assertEqual([row["screening"] for row in first], sorted(SIX_SCREENINGS))


class ParseTests(unittest.TestCase):
    def test_replay_size_budget_is_enforced(self):
        with self.assertRaises(ValueError):
            calibration.parse({"replay": []})
        replay = [{"screening": "WT-noon", "arrival": 3}] * (calibration.MAX_REPLAY + 1)
        with self.assertRaises(ValueError):
            calibration.parse({"replay": replay})
        entries = calibration.parse({"replay": replay[:calibration.MAX_REPLAY]})
        self.assertEqual(len(entries), calibration.MAX_REPLAY)

    def test_malformed_entries_are_rejected(self):
        bad = [[{"screening": "WT-noon", "arrival": 3, "note": "x"}],
               [{"screening": "WT-noon", "arrival": True}],
               [{"screening": "WT-noon", "arrival": "3"}],
               [{"screening": "WT-noon", "arrival": -1}],
               [{"screening": "WT-noon", "arrival": 3.5}],
               [{"screening": "  ", "arrival": 3}],
               [{"arrival": 3}],
               ["WT-noon"]]
        for replay in bad:
            with self.assertRaises(ValueError, msg=replay):
                calibration.parse({"replay": replay})
        with self.assertRaises(ValueError):
            calibration.parse({"replay": [{"screening": "WT-noon"}], "extra": 1})


class WorkflowTests(unittest.TestCase):
    def test_calibrate_emits_one_document_and_rerun_is_stable(self):
        records = RECORDS + EXTRA_SCREENINGS
        result = apply("calibrate_holds", {"replay": scenario_replay()}, records, POLICY, STAFF)
        self.assertEqual(len(result["changes"]), 1)
        document = result["changes"][0]
        self.assertEqual((document["id"], document["kind"]), (calibration.DOCUMENT_ID, "calibration"))
        self.assertEqual(result["response"]["replay_records"], len(scenario_replay()))
        self.assertEqual(result["response"]["average_minutes"], round(92 / 6, 4))
        again = apply("calibrate_holds", {"replay": scenario_replay()}, records + [document], POLICY, STAFF)
        self.assertEqual(again["changes"], [])
        self.assertEqual(again["response"], result["response"])

    def test_calibrate_requires_staff_role(self):
        with self.assertRaises(ValueError):
            apply("calibrate_holds", {"replay": scenario_replay()}, RECORDS + EXTRA_SCREENINGS,
                  POLICY, {"actor": "guest", "role": "viewer"})

    def test_allocate_uses_calibrated_hold_and_never_double_books(self):
        document = calibration.document(calibration.outcome(scenario_plan(), len(scenario_replay())))
        screening = {"id": "WT-late", "kind": "screening", "film": "sea-cards", "title": "加场",
                     "genres": ["coast"], "start": 600, "seats": 5, "accessible": 0}
        waiting = [{"id": f"WT-Q{n}", "kind": "waiting", "member": f"member-{n}", "joined": 100,
                    "size": 1, "access": 0, "from": 0, "until": 999, "history": []} for n in (1, 2)]
        records = [screening, document] + waiting
        request = {"screening": "WT-late", "minute": 480, "reference": "box-1"}
        hold = apply("allocate_hold", request, records, POLICY, STAFF)["changes"][0]
        self.assertEqual(hold["expiry"], 480 + 22)
        retry = apply("allocate_hold", request, records + [hold], POLICY, STAFF)
        self.assertNotIn("changes", retry)
        self.assertEqual(retry["response"]["expiry"], 480 + 22)
        second = apply("allocate_hold", dict(request, reference="box-2"), records + [hold], POLICY, STAFF)
        self.assertNotEqual(second["changes"][0]["id"], hold["id"])
        self.assertEqual(second["changes"][0]["member"], "member-2")

    def test_issued_hold_keeps_original_expiry_after_recalibration(self):
        request = {"screening": "WT-evening", "minute": 480, "reference": "box-1"}
        hold = apply("allocate_hold", request, RECORDS, POLICY, STAFF)["changes"][0]
        self.assertEqual(hold["expiry"], 480 + 12)
        document = calibration.document(calibration.outcome(scenario_plan(), len(scenario_replay())))
        records = RECORDS + [hold, document]
        retry = apply("allocate_hold", request, records, POLICY, STAFF)
        self.assertEqual(retry["response"]["expiry"], 480 + 12)
        member = {"actor": "demo-viewer", "role": "viewer"}
        with self.assertRaises(ValueError):
            apply("claim_hold", {"id": hold["id"], "minute": 480 + 13}, records, POLICY, member)
        claim = apply("claim_hold", {"id": hold["id"], "minute": 480 + 11}, records, POLICY, member)
        self.assertEqual(claim["changes"][0]["status"], "claimed")


class ServiceTests(CatalogCase):
    def calibrate(self, replay, key, generation, actor=PUBLISHER):
        payload = {"command": "calibrate_holds",
                   "payload": {"replay": replay},
                   "expected_generation": generation}
        return self.edit("operate", payload, key, actor=actor)

    def test_operate_calibrate_readback_and_consistent_rerun(self):
        generation = self.seed()
        replay = seeded_replay()
        result = self.calibrate(replay, "calibrate-1", generation)
        holds = {row["screening"]: row["hold_minutes"] for row in result["response"]["plan"]}
        self.assertEqual(holds, {"WT-evening": 22, "WT-noon": 12, "WT-roof": 12})
        self.assertEqual(result["response"]["replay_records"], len(replay))
        self.assertEqual(result["changed"], [calibration.DOCUMENT_ID])
        self.assertNotEqual(result["generation"], generation)
        view = self.catalog.calibration(PUBLISHER)
        self.assertEqual({row["screening"]: row["hold_minutes"] for row in view["plan"]}, holds)
        self.assertEqual(view["default_hold_minutes"], 12)
        self.assertEqual(view["limits"]["max_hold"], 25)
        self.assertEqual(view["limits"]["max_replay"], 20000)
        self.assertEqual(view["generation"], result["generation"])
        retry = self.calibrate(replay, "calibrate-1", generation)
        self.assertEqual(retry, result)
        rerun = self.calibrate(replay, "calibrate-2", result["generation"])
        self.assertEqual(rerun["response"], result["response"])
        self.assertEqual(rerun["changed"], [])
        self.assertEqual(rerun["generation"], result["generation"])

    def test_recalibration_replaces_plan_and_never_touches_issued_holds(self):
        generation = self.seed()
        hold = self.edit("operate", {"command": "allocate_hold",
                                     "payload": {"screening": "WT-evening", "minute": 480,
                                                 "reference": "box-1"},
                                     "expected_generation": generation}, "alloc-1")
        self.assertEqual(hold["response"]["expiry"], 480 + 12)
        calibrated = self.calibrate(seeded_replay(), "calibrate-1", hold["generation"])
        retry = self.edit("operate", {"command": "allocate_hold",
                                      "payload": {"screening": "WT-evening", "minute": 480,
                                                  "reference": "box-1"},
                                      "expected_generation": calibrated["generation"]}, "alloc-2")
        self.assertEqual(retry["response"]["expiry"], 480 + 12)
        self.assertEqual(retry["changed"], [])
        with self.assertRaises(BusinessError):
            self.catalog.edit(VIEWER, "operate",
                              {"command": "claim_hold",
                               "payload": {"id": hold["response"]["id"], "minute": 480 + 13},
                               "expected_generation": calibrated["generation"]}, "claim-late")
        late = self.edit("operate", {"command": "calibrate_holds",
                                     "payload": {"replay": [{"screening": "WT-evening", "arrival": 3}]},
                                     "expected_generation": calibrated["generation"]}, "calibrate-3")
        self.assertEqual(late["response"]["plan"][0]["hold_minutes"], 12)
        self.assertEqual(self.catalog.calibration(PUBLISHER)["generation"], late["generation"])

    def test_viewer_cannot_calibrate(self):
        generation = self.seed()
        with self.assertRaises(BusinessError):
            self.catalog.edit(VIEWER, "operate",
                              {"command": "calibrate_holds",
                               "payload": {"replay": seeded_replay()},
                               "expected_generation": generation}, "viewer-calibrate")

    def test_unknown_screening_and_oversized_replay_are_rejected(self):
        generation = self.seed()
        with self.assertRaises(BusinessError):
            self.calibrate([{"screening": "WT-ghost", "arrival": 3}], "ghost", generation)
        oversized = [{"screening": "WT-noon", "arrival": 3}] * (calibration.MAX_REPLAY + 1)
        with self.assertRaises(BusinessError):
            self.calibrate(oversized, "oversized", generation)

    def test_twenty_thousand_record_replay_within_budget(self):
        generation = self.seed()
        screenings = ("WT-noon", "WT-evening", "WT-roof")
        replay = [{"screening": screenings[index % 3],
                   "arrival": None if index % 7 == 0 else index % 12}
                  for index in range(calibration.MAX_REPLAY)]
        start = time.monotonic()
        result = self.calibrate(replay, "perf", generation)
        elapsed = time.monotonic() - start
        self.assertEqual(result["response"]["replay_records"], calibration.MAX_REPLAY)
        self.assertLess(elapsed, 2.0)
        peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        self.assertLess(peak_kib, 128 * 1024)


class CliTests(CatalogCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "app", "--db", str(self.database), *args],
                              capture_output=True, text=True, timeout=10)

    def test_cli_calibration_readback(self):
        self.seed()
        self.edit("operate", {"command": "calibrate_holds",
                              "payload": {"replay": seeded_replay()},
                              "expected_generation": 1}, "calibrate-1")
        result = self.run_cli("calibration")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        holds = {row["screening"]: row["hold_minutes"] for row in report["plan"]}
        self.assertEqual(holds["WT-evening"], 22)
        denied = self.run_cli("--role", "viewer", "calibration")
        self.assertEqual(denied.returncode, 2)


class HttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {"fixture-calibration-viewer-001": VIEWER,
                  "fixture-calibration-editor-002": Actor("http-editor", "editor")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def test_calibration_endpoint_is_role_gated(self):
        import http.client
        self.seed()
        self.edit("operate", {"command": "calibrate_holds",
                              "payload": {"replay": seeded_replay()},
                              "expected_generation": 1}, "calibrate-1")
        for token, expected in (("fixture-calibration-viewer-001", 403),
                                ("fixture-calibration-editor-002", 200)):
            client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
            client.request("GET", "/v1/calibration", headers={"Authorization": f"Bearer {token}"})
            response = client.getresponse()
            body = json.loads(response.read())
            client.close()
            self.assertEqual(response.status, expected)
            if expected == 200:
                holds = {row["screening"]: row["hold_minutes"] for row in body["plan"]}
                self.assertEqual(holds["WT-evening"], 22)


if __name__ == "__main__":
    unittest.main()
