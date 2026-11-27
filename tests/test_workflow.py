"""Проверки сценариев, в которых особенно важно сохранить решения и границы доступа."""

from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from analyze import parse_draft, validate_draft
from app import create_app
from settings import Settings
from store import iso


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.temp = stack.enter_context(TemporaryDirectory())
        self.app = create_app(Settings(Path(self.temp)))
        self.api = stack.enter_context(TestClient(self.app))
        self.assertEqual(self.api.get("/api/session").json()["role"], "manager")

    def switch(self, account):
        self.assertEqual(self.api.post("/api/session", json={"account": account}).status_code, 200)

    def call(self, slug="demo-renewal"):
        response = self.api.get(f"/api/calls/{slug}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def decision(self, remark, decision, **fields):
        response = self.api.patch(
            f"/api/calls/{remark['call_id']}/remarks/{remark['id']}",
            json={"decision": decision, **fields},
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_independent_comment_and_role_access(self):
        initial = self.call("demo-good")
        self.assertEqual(initial["remarks"], [])
        self.assertEqual(initial["score"]["value"], 1)
        response = self.api.post("/api/calls/demo-good/notes", json={
            "finding": "Хорошо проговорили условия с клиентом.", "anchor": 1.5,
        })
        self.assertEqual(response.status_code, 201, response.text)
        self.switch("op_01")
        own = self.call("demo-good")
        self.assertEqual(own["remarks"], [])
        for private in ("score", "checklist", "reviewed_at", "error", "followups"):
            self.assertNotIn(private, own)
        self.assertEqual(self.api.get("/api/calls/demo-connection").status_code, 404)
        self.assertEqual(self.api.get("/api/calls/demo-connection/audio").status_code, 404)
        self.assertEqual(self.api.post("/api/calls/demo-good/notes", json={
            "finding": "Попытка изменения",
        }).status_code, 403)
        self.assertEqual(self.api.get("/api/calls/demo-good/audio",
                                      headers={"Range": "bytes=0-99"}).status_code, 206)
        self.switch("manager")
        response = self.api.post("/api/calls/demo-good/publish", json={"track_ids": []})
        self.assertEqual(response.json(), {"published": 1, "tracking": 0})
        self.assertEqual(self.api.post("/api/calls/demo-good/publish", json={}).json()["published"], 0)
        self.assertEqual(self.call("demo-good")["score"]["value"], 1)
        self.switch("op_01")
        self.assertEqual(self.call("demo-good")["remarks"][0]["anchor"], 1.5)

    def test_score_follows_manager_decisions(self):
        call = self.call()
        self.assertEqual(call["score"]["value"], .67)
        remarks = {r["criterion_id"]: r for r in call["remarks"]}
        self.decision(remarks["offer"], "rejected")
        self.assertEqual(self.call()["score"]["value"], .83)
        self.decision(remarks["objections"], "edited", finding="Существенный пропуск.", critical=True)
        self.assertEqual(self.call()["score"]["value"], .59)
        self.assertTrue(self.call()["score"]["critical"])
        self.assertEqual(self.api.post("/api/calls/demo-renewal/review").status_code, 200)

    def test_recommendation_trigger_progress_and_override(self):
        offer = next(r for r in self.call()["remarks"] if r["criterion_id"] == "offer")
        self.decision(offer, "confirmed")
        response = self.api.post("/api/calls/demo-renewal/publish", json={"track_ids": [offer["id"]]})
        self.assertEqual(response.json(), {"published": 1, "tracking": 1})
        rec = self.api.get("/api/recommendations").json()[0]
        rec_id = rec["id"]
        self.assertTrue(rec["demo_scenarios"])
        path = f"/api/recommendations/{rec_id}"
        self.assertEqual(self.api.post(path + "/demo-call", json={"scenario": "applied"}).status_code, 422)
        self.switch("op_02")
        self.assertEqual(self.api.get("/api/recommendations").json(), [])
        self.assertEqual(self.api.post(path + "/open").status_code, 404)
        self.switch("op_01")
        self.assertEqual(self.api.post(path + "/open").status_code, 200)
        first = self.api.get("/api/recommendations").json()[0]["opened_at"]
        self.assertEqual(self.api.post(path + "/open").status_code, 200)
        self.assertEqual(self.api.get("/api/recommendations").json()[0]["opened_at"], first)
        self.switch("manager")
        with self.app.state.store.connect() as db:
            base = {"id": "test-call", "operator_id": "op_01"}
            before = iso(datetime.fromisoformat(first) - timedelta(seconds=1))
            after = iso(datetime.fromisoformat(first) + timedelta(seconds=1))
            self.assertEqual(self.app.state.store._eligible(db, {**base, "started_at": before}), [])
            self.assertEqual(len(self.app.state.store._eligible(db, {**base, "started_at": after})), 1)
        ids = {}
        for status in ("applied", "missed", "not_applicable", "insufficient_data"):
            response = self.api.post(path + "/demo-call", json={"scenario": status})
            self.assertEqual(response.status_code, 201, response.text)
            ids[status] = response.json()["id"]
        rec = self.api.get("/api/recommendations").json()[0]
        self.assertEqual(rec["progress"], dict.fromkeys(ids, 1))
        response = self.api.patch(path + "/checks/" + ids["missed"], json={
            "status": "applied", "reason": "Руководитель засчитал ответ.", "reply_ids": [3],
        })
        self.assertEqual(response.status_code, 200, response.text)
        rec = self.api.get("/api/recommendations").json()[0]
        self.assertEqual(rec["progress"]["applied"], 2)
        self.assertEqual(rec["progress"]["missed"], 0)
        changed = next(check for check in rec["checks"] if check["call_id"] == ids["missed"])
        self.assertEqual(changed["model_result"]["status"], "missed")
        self.assertEqual(self.api.post(path + "/close", json={"reason": "Навык закреплён."}).status_code, 200)
        self.assertEqual(self.api.post(path + "/demo-call", json={"scenario": "applied"}).status_code, 422)
        self.assertEqual(len(self.api.get("/api/recommendations").json()[0]["checks"]), 4)

    def test_import_and_restart_preserve_transcript(self):
        response = self.api.post("/api/calls", data={
            "title": "Тестовый импорт", "operator_id": "op_02", "direction": "incoming",
            "goal": "connection", "started_at": "2026-11-27T15:00",
            "transcript": "Оператор: Здравствуйте!\nКлиент: Добрый день.",
        })
        self.assertEqual(response.status_code, 201, response.text)
        call_id = response.json()["id"]
        self.assertEqual(self.call(call_id)["started_at"], "2026-11-27T12:00:00.000000+00:00")
        store = self.app.state.store
        store.begin_job(call_id)
        store.recover_jobs()
        self.assertEqual(self.call(call_id)["status"], "error")
        self.assertEqual(len(self.call(call_id)["transcript"]), 2)

    def test_working_session_requires_password(self):
        with TemporaryDirectory() as directory:
            settings = Settings(Path(directory), demo=False, session_secret="X" * 32,
                                manager_password="manager-pass", operator_passwords={"op_01": "operator-pass"})
            with TestClient(create_app(settings)) as api:
                self.assertIsNone(api.get("/api/session").json()["role"])
                self.assertEqual(api.get("/api/calls").status_code, 401)
                self.assertEqual(api.post("/api/session", json={"account": "manager"}).status_code, 401)
                result = api.post("/api/session", json={"account": "op_01", "password": "operator-pass"})
                self.assertEqual(result.json()["role"], "operator")
                self.assertEqual(api.get("/api/calls").json(), [])


class DraftTest(unittest.TestCase):
    def test_fabricated_references_are_discarded(self):
        content = """```json
        {"criteria":[{"criterion_id":"offer","status":"missed","reply_ids":[500]}],
         "comments":[{"criterion_id":"offer","finding":"Тест","action":"Тест","reply_ids":[500]}],
         "recommendation_checks":[{"recommendation_id":"r1","status":"applied","reply_ids":[500],
                                   "reason":"Ссылка отсутствует"}]}
        ```"""
        draft = validate_draft(parse_draft(content), [{"id": 1}], [{"id": "r1"}])
        self.assertEqual(len(draft["criteria"]), 9)
        self.assertEqual(draft["criteria"][4]["status"], "insufficient_data")
        self.assertEqual(draft["comments"], [])
        self.assertEqual(draft["recommendation_checks"][0]["status"], "insufficient_data")
