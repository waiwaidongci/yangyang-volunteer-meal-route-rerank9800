"""Incremental route revisions: signed deltas, idempotent versions, whole-release switch."""
import json
import subprocess
import sys
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from service.application import Application
from service.domain import route_revisions
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY
from tests.test_domain_workflow import Workbench

NORTH_EDGES = [
    {"from": "depot", "to": "north-gate", "seconds": 20},
    {"from": "north-gate", "to": "kitchen", "seconds": 60},
    {"from": "kitchen", "to": "hall", "seconds": 40},
    {"from": "hall", "to": "tower", "seconds": 50},
    {"from": "kitchen", "to": "tower", "seconds": 160},
]
EAST_EDGES = [
    {"from": "depot", "to": "east-gate", "seconds": 15},
    {"from": "east-gate", "to": "kitchen", "seconds": 25},
    {"from": "kitchen", "to": "hall", "seconds": 40},
    {"from": "hall", "to": "tower", "seconds": 50},
    {"from": "kitchen", "to": "tower", "seconds": 160},
]
QUERY = {
    "known_at": 1796680000,
    "start_at": 1796680600,
    "end_at": 1796682400,
    "pickups": [{"code": "tray-01", "location": "kitchen",
                 "start_at": 1796680550, "end_at": 1796681800}],
    "deliveries": [
        {"code": "hall-3f", "location": "hall", "start_at": 1796680750, "end_at": 1796681100,
         "pickup": "tray-01", "priority": 4, "building": "hall"},
        {"code": "tower-6a", "location": "tower", "start_at": 1796680800, "end_at": 1796681400,
         "pickup": "tray-01", "priority": 5, "building": "tower"},
    ],
    "thermal_seconds": 420,
    "minimum_served": 2,
}


def shift(cid, edges):
    return {"id": cid, "base": "depot", "capacity": 2, "edges": edges,
            "from_at": 1796680500, "until_at": 1796683600}


def east_revision(rid="rev-survey-jia", record="rec-survey-east", crew="jia-team"):
    return {"revision_id": rid, "base_version": 1, "submitted_by": "disp-lin",
            "reason": "踏勘改走东门", "submitted_at": 1796680100,
            "items": [{"record_id": record, "crew": crew, "change": "reroute",
                       "route_label": "东门", "origin": "field-survey", "signed_by": "shift-zhao",
                       "signed_at": 1796680090, "route": {"edges": EAST_EDGES}}]}


def north_revision(rid="rev-desk-jia", record="rec-desk-north", crew="jia-team"):
    return {"revision_id": rid, "base_version": 1, "submitted_by": "disp-lin",
            "reason": "复核台回报仍走北门", "submitted_at": 1796680200,
            "items": [{"record_id": record, "crew": crew, "change": "reroute",
                       "route_label": "北门", "origin": "review-desk", "signed_by": "shift-qian",
                       "signed_at": 1796680190, "route": {"edges": NORTH_EDGES}}]}


def withdraw_revision(rid="rev-withdraw-bing", crew="bing-team", record="rec-withdraw-bing"):
    return {"revision_id": rid, "base_version": 1, "submitted_by": "disp-lin",
            "reason": "撤下班组", "items": [
                {"record_id": record, "crew": crew, "change": "withdraw", "signed_by": "shift-sun"}]}


class RouteRevisionTests(Workbench):
    def setup_gate(self, crews=("jia-team", "yi-team", "bing-team")):
        self.app.dispatch("stage-meal-shifts", {"feed": "gate-feed",
                                                "rows": [shift(cid, NORTH_EDGES) for cid in crews]})
        self.source = self.app.dispatch("publish-meal-route-network",
                                       {"feed": "gate-feed", "expected_version": 0,
                                        "reason": "北门基线"})[0]
        self.assertEqual(self.source["version"], 1)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def publish(self, rid, **changes):
        return self.call("publish-route-revision", {"revision_id": rid, "at": 1796680300, **changes})

    def jia_option(self, plan):
        return next(option for option in plan["options"] if option["id"] == "jia-team")

    def test_conflicting_signed_records_same_source_are_both_kept_but_one_adopted(self):
        self.setup_gate()
        survey = self.call("submit-route-revision", east_revision())
        desk = self.call("submit-route-revision", north_revision())
        self.assertEqual(survey["status"], "staged")
        self.assertEqual(desk["status"], "staged")
        self.assertEqual({item["signed_by"] for item in survey["items"] + desk["items"]},
                         {"shift-zhao", "shift-qian"})

        history = self.call("crew-route-records", {"crew": "jia-team"})
        self.assertEqual(history["active_release_version"], 0)
        self.assertEqual(history["current_record_id"], "source:1:jia-team")
        self.assertEqual([r["record_id"] for r in history["records"]],
                         ["rec-survey-east", "rec-desk-north"])
        self.assertTrue(all(not r["adopted"] for r in history["records"]))

        first = self.publish("rev-survey-jia")
        self.assertEqual(first["release_version"], 1)
        current = self.call("current-route-network", {"crew": "jia-team"})
        self.assertEqual(current["current_record_id"], "rec-survey-east")
        self.assertEqual(current["current"]["record"]["route_label"], "东门")
        self.assertIn(["depot", "east-gate", 15], current["current"]["route"]["edges"])
        self.assertNotIn(["depot", "north-gate", 20], current["current"]["route"]["edges"])

        second = self.publish("rev-desk-jia", expected_release=1, at=1796680400)
        self.assertEqual(second["release_version"], 2)
        adopted = self.call("crew-route-records", {"crew": "jia-team"})
        by_record = {r["record_id"]: r for r in adopted["records"]}
        self.assertFalse(by_record["rec-survey-east"]["adopted"])
        self.assertEqual(by_record["rec-survey-east"]["adopted_release"], 1)
        self.assertTrue(by_record["rec-desk-north"]["adopted"])
        self.assertEqual(by_record["rec-desk-north"]["adopted_release"], 2)
        self.assertEqual(adopted["current_record_id"], "rec-desk-north")
        current = self.call("current-route-network", {"crew": "jia-team"})
        self.assertEqual(current["current"]["record"]["origin"], "review-desk")
        self.assertIn(["depot", "north-gate", 20], current["current"]["route"]["edges"])

        inspected = self.call("inspect-route-revision", {"revision_id": "rev-survey-jia"})
        item = inspected["items"][0]
        self.assertFalse(item["adopted"])
        self.assertEqual(item["active_record_id"], "rec-desk-north")

    def test_retry_same_revision_is_idempotent_and_mints_no_new_version(self):
        self.setup_gate()
        packet = east_revision()
        first = self.call("submit-route-revision", packet)
        retry = self.call("submit-route-revision", packet)
        self.assertTrue(retry["idempotent"])
        self.assertEqual(retry["revision_id"], first["revision_id"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM route_revisions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM route_revision_items").fetchone()[0], 1)

        published = self.publish("rev-survey-jia")
        self.assertEqual(published["release_version"], 1)
        again = self.publish("rev-survey-jia")
        self.assertTrue(again["already_published"])
        self.assertEqual(again["release_version"], 1)
        third = self.call("publish-route-revision", {"revision_id": "rev-survey-jia"})
        self.assertEqual(third["release_version"], 1)
        self.assertTrue(third["already_published"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM route_releases").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM route_release_rows "
                                        "WHERE release_version=1").fetchone()[0], 3)
            self.assertEqual(route_revisions.pointer_version(db), 1)
            row = db.execute("SELECT status, release_version FROM route_revisions "
                             "WHERE revision_id='rev-survey-jia'").fetchone()
            self.assertEqual((row["status"], row["release_version"]), ("published", 1))

        with self.assertRaises(ServiceError) as failure:
            self.call("submit-route-revision", {**packet, "reason": "different payload"})
        self.assertEqual(failure.exception.code, "revision_conflict")

    def test_each_crew_keeps_one_current_route_and_releases_are_immutable_snapshots(self):
        self.setup_gate()
        bad = {
            "revision_id": "rev-dup", "base_version": 1, "submitted_by": "disp-lin",
            "reason": "重复班组", "items": [
                {"record_id": "r1", "crew": "jia-team", "change": "reroute",
                 "route": {"edges": EAST_EDGES}, "signed_by": "s1"},
                {"record_id": "r2", "crew": "jia-team", "change": "withdraw", "signed_by": "s2"}]}
        with self.assertRaises(ServiceError) as failure:
            self.call("submit-route-revision", bad)
        self.assertEqual(failure.exception.status, 422)

        self.call("submit-route-revision", east_revision())
        self.publish("rev-survey-jia")
        self.call("submit-route-revision", north_revision())
        self.publish("rev-desk-jia", expected_release=1)
        with self.app.storage.connection() as db:
            v1_jia = json.loads(db.execute(
                "SELECT row FROM route_release_rows WHERE release_version=1 AND crew='jia-team'").fetchone()["row"])
            v2_jia = json.loads(db.execute(
                "SELECT row FROM route_release_rows WHERE release_version=2 AND crew='jia-team'").fetchone()["row"])
            self.assertIn(["depot", "east-gate", 15], v1_jia["edges"])
            self.assertIn(["depot", "north-gate", 20], v2_jia["edges"])
            # The active catalog has exactly one row per crew.
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM route_release_rows WHERE release_version="
                "(SELECT version FROM route_release_pointer WHERE id=1)").fetchone()[0], 3)

    def test_withdrawn_route_is_terminal_and_cannot_be_restored(self):
        self.setup_gate()
        self.call("submit-route-revision", withdraw_revision())
        released = self.publish("rev-withdraw-bing")
        self.assertEqual(released["release_version"], 1)
        self.assertEqual(released["withdrawn_crews"], ["bing-team"])

        plan = self.call("rerank-meal-routes", {"plan_id": "after-withdraw", **QUERY})
        self.assertEqual(plan["omissions"]["bing-team"], "route_withdrawn")
        self.assertNotIn("bing-team", [option["id"] for option in plan["options"]])

        self.call("submit-route-revision", {
            "revision_id": "rev-restore-bing", "base_version": 1, "submitted_by": "disp-lin",
            "reason": "试图恢复", "items": [
                {"record_id": "rec-restore-bing", "crew": "bing-team", "change": "reroute",
                 "signed_by": "shift-sun", "route": {"edges": NORTH_EDGES}}]})
        with self.assertRaises(ServiceError) as failure:
            self.publish("rev-restore-bing", expected_release=1)
        self.assertEqual(failure.exception.code, "route_withdrawn_terminal")
        self.assertEqual(failure.exception.status, 409)

        # A second withdrawal of the same terminal crew is rejected too.
        self.call("submit-route-revision", withdraw_revision(
            rid="rev-again-bing", record="rec-withdraw-bing-2"))
        with self.assertRaises(ServiceError) as failure2:
            self.publish("rev-again-bing", expected_release=1)
        self.assertEqual(failure2.exception.code, "route_withdrawn_terminal")

        current = self.call("current-route-network", {})
        self.assertEqual(current["release_version"], 1)
        self.assertEqual(current["withdrawn_crews"], ["bing-team"])
        self.assertEqual(current["adopted"]["bing-team"]["record_id"], "rec-withdraw-bing")
        with self.app.storage.connection() as db:
            self.assertEqual(route_revisions.pointer_version(db), 1)
            row = db.execute("SELECT state, row FROM route_release_rows "
                             "WHERE release_version=1 AND crew='bing-team'").fetchone()
            self.assertEqual(row["state"], "withdrawn")
            self.assertIsNone(row["row"])
            # The rejected restore revision stays staged; no release was minted.
            self.assertEqual(db.execute("SELECT COUNT(*) FROM route_releases").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT status FROM route_revisions WHERE revision_id='rev-restore-bing'").fetchone()["status"],
                "staged")

    def test_recommendations_read_one_release_and_keep_adoption_provenance(self):
        self.setup_gate()
        self.call("submit-route-revision", east_revision())
        self.publish("rev-survey-jia")
        east_plan = self.call("rerank-meal-routes", {"plan_id": "plan-east", **QUERY})
        self.assertEqual(east_plan["version"], 1)
        self.assertEqual(east_plan["route_release_version"], 1)
        east_jia = self.jia_option(east_plan)
        self.assertEqual(east_jia["evidence"]["stop_times"][0]["at"], 1796680640)
        self.assertEqual(east_jia["evidence"]["route_record"]["record_id"], "rec-survey-east")
        self.assertEqual(east_jia["evidence"]["route_record"]["signed_by"], "shift-zhao")

        self.call("submit-route-revision", north_revision())
        self.publish("rev-desk-jia", expected_release=1)
        north_plan = self.call("rerank-meal-routes", {"plan_id": "plan-north", **QUERY})
        self.assertEqual(north_plan["route_release_version"], 2)
        north_jia = self.jia_option(north_plan)
        self.assertEqual(north_jia["evidence"]["stop_times"][0]["at"], 1796680680)
        self.assertEqual(north_jia["evidence"]["route_record"]["record_id"], "rec-desk-north")

        # The saved east plan is immutable evidence of the record it was built from.
        saved_east = self.call("inspect-proposal", {"plan_id": "plan-east"})
        saved_jia = next(o for o in saved_east["options"] if o["id"] == "jia-team")
        self.assertEqual(saved_jia["evidence"]["route_record"]["record_id"], "rec-survey-east")
        self.assertEqual(saved_jia["evidence"]["stop_times"][0]["at"], 1796680640)

        # Optimistic whole-version guard applies to a fresh publication, not retries.
        self.call("submit-route-revision", withdraw_revision(rid="rev-cas-yi", crew="yi-team",
                                                             record="rec-cas-yi"))
        with self.assertRaises(ServiceError) as failure:
            self.publish("rev-cas-yi", expected_release=99)
        self.assertEqual(failure.exception.code, "release_moved")
        with self.app.storage.connection() as db:
            self.assertEqual(route_revisions.pointer_version(db), 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM route_releases").fetchone()[0], 2)

    def test_new_release_marks_old_plan_stale_and_current_plan_can_be_approved(self):
        self.setup_gate()
        self.call("submit-route-revision", east_revision())
        self.publish("rev-survey-jia")
        self.call("rerank-meal-routes", {"plan_id": "plan-east", **QUERY})
        self.call("submit-route-revision", north_revision())
        self.publish("rev-desk-jia", expected_release=1)
        self.call("rerank-meal-routes", {"plan_id": "plan-north", **QUERY})
        self.call("submit-route-revision", withdraw_revision())
        self.publish("rev-withdraw-bing", expected_release=2)

        recheck = self.call("recheck-proposal",
                            {"plan_id": "plan-north", "option_id": "jia-team", "known_at": 1796680130})
        self.assertEqual(recheck["validity"], "route_release_changed")

        self.call("open-meal-handoff", {"handoff": "stale-review", "plan_id": "plan-north",
                                        "option_id": "jia-team", "actor": "op-lin", "at": 1796680120})
        with self.assertRaises(ServiceError) as failure:
            self.call("review-meal-handoff", {"handoff": "stale-review", "expected_sequence": 1,
                                               "action": "approve", "actor": "op-mira", "at": 1796680130,
                                               "note": "x"})
        self.assertEqual(failure.exception.code, "route_release_changed")

        final_plan = self.call("rerank-meal-routes", {"plan_id": "plan-final", **QUERY})
        self.assertEqual(final_plan["route_release_version"], 3)
        self.assertEqual(final_plan["omissions"]["bing-team"], "route_withdrawn")
        self.call("open-meal-handoff", {"handoff": "final-review", "plan_id": "plan-final",
                                         "option_id": "jia-team", "actor": "op-lin", "at": 1796680140})
        approved = self.call("review-meal-handoff", {
            "handoff": "final-review", "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": 1796680150, "note": "按当前整版修订网络复核"})
        self.assertEqual(approved["state"], "approved")
        self.assertEqual(approved["sequence"], 2)
        self.assertEqual(approved["option"]["evidence"]["route_record"]["record_id"], "rec-desk-north")

    def test_submission_validation_and_grounding(self):
        self.setup_gate()
        with self.assertRaises(ServiceError) as failure:
            self.call("submit-route-revision", {**east_revision(), "base_version": 99})
        self.assertEqual(failure.exception.code, "source_version_unknown")

        with self.assertRaises(ServiceError):
            self.call("submit-route-revision", {"revision_id": "r-no-items", "base_version": 1,
                                                "submitted_by": "disp-lin", "reason": "x", "items": []})
        with self.assertRaises(ServiceError):
            self.call("submit-route-revision", {**east_revision("r-bad-kind"),
                                                "items": [{**east_revision()["items"][0], "change": "teleport"}]})
        with self.assertRaises(ServiceError):
            self.call("submit-route-revision", {**east_revision("r-no-edges"),
                                                "items": [{"record_id": "x", "crew": "jia-team",
                                                           "change": "reroute", "route": {"base": "depot"}}]})
        with self.assertRaises(ServiceError) as unknown_crew:
            self.call("submit-route-revision", east_revision("r-ghost", record="g", crew="ghost-team"))
        self.assertEqual(unknown_crew.exception.code, "crew_unknown_in_source")

    def test_action_aliases_share_the_same_handlers(self):
        self.setup_gate()
        staged = self.app.dispatch("stage-route-revision", east_revision(rid="rev-alias"))[0]
        self.assertEqual(staged["status"], "staged")
        published = self.app.dispatch("publish-route-changes",
                                     {"revision_id": "rev-alias", "at": 1796680300})[0]
        self.assertEqual(published["release_version"], 1)
        state = self.app.dispatch("route-release-state", {})[0]
        self.assertEqual(state["release_version"], 1)
        records = self.app.dispatch("route-record-history", {"crew": "jia-team"})[0]
        self.assertEqual(records["current_record_id"], "rec-survey-east")
        self.assertIn("submit-route-revision", ACTIONS)
        self.assertIn("publish-route-revision", ACTIONS)

    def test_revision_demo_fixture_plays_end_to_end(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "rev-demo.sqlite3", configure, ACTIONS, REPLAY_ACTIONS)
        steps = load_steps(FIXTURE_DIRECTORY / "revision-demo.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        self.assertEqual(len(steps), 24)


class RouteRevisionHttpAndCliTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "http.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.api = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(self.api.server_close)
        worker = Thread(target=self.api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.api.shutdown)

    def request(self, method, path, body=None):
        conn = HTTPConnection(*self.api.server_address, timeout=3)
        self.addCleanup(conn.close)
        if body is None:
            conn.request(method, path)
        else:
            raw = json.dumps(body).encode()
            conn.request(method, path, raw, {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_http_surface_exposes_and_runs_revision_actions(self):
        status, actions = self.request("GET", "/v1/actions")
        self.assertEqual(status, 200)
        for name in ("submit-route-revision", "publish-route-revision", "current-route-network",
                     "crew-route-records", "route-revision-history"):
            self.assertIn(name, actions["actions"])
        self.app.dispatch("stage-meal-shifts", {"feed": "gate-feed",
                                                "rows": [shift("jia-team", NORTH_EDGES)]})
        self.app.dispatch("publish-meal-route-network",
                          {"feed": "gate-feed", "expected_version": 0, "reason": "base"})
        code, body = self.request("POST", "/v1/actions/submit-route-revision", east_revision())
        self.assertEqual(code, 200, body)
        self.assertEqual(body["result"]["status"], "staged")
        code, body = self.request("POST", "/v1/actions/publish-route-revision",
                                  {"revision_id": "rev-survey-jia"})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["result"]["release_version"], 1)
        code, body = self.request("POST", "/v1/actions/current-route-network", {})
        self.assertEqual(code, 200)
        self.assertEqual(body["result"]["adopted"]["jia-team"]["record_id"], "rec-survey-east")

    def test_cli_subcommand_dispatches_revision_action(self):
        db = Path(self.directory.name) / "cli.sqlite3"
        stage = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(db), "stage-meal-shifts", "--json",
             json.dumps({"feed": "gate-feed", "rows": [shift("jia-team", NORTH_EDGES)]})],
            check=True, capture_output=True, text=True, cwd="/workspace")
        self.assertIn('"accepted":1', stage.stdout)
        subprocess.run([sys.executable, "-m", "service", "--db", str(db),
                        "publish-meal-route-network", "--json",
                        json.dumps({"feed": "gate-feed", "expected_version": 0, "reason": "base"})],
                       check=True, capture_output=True, text=True, cwd="/workspace")
        completed = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(db), "submit-route-revision", "--json",
             json.dumps(east_revision())],
            check=True, capture_output=True, text=True, cwd="/workspace")
        parsed = json.loads(completed.stdout)
        self.assertEqual(parsed["result"]["status"], "staged")
        self.assertFalse(parsed["replayed"])


if __name__ == "__main__":
    unittest.main()
