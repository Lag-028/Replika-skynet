"""Проверки сценариев, в которых особенно важно сохранить решения и границы доступа."""

from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from analyze import parse_draft, validate_draft
from app import create_app
from settings import Settings
from store import iso
from transcripts import GIGAAM_MODEL


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.temp = stack.enter_context(TemporaryDirectory())
        self.app = create_app(Settings(Path(self.temp), seed_demo=True))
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

    def test_saved_report_fields_hide_reply_numbers_and_keep_evidence(self):
        offer = next(r for r in self.call()["remarks"] if r["criterion_id"] == "offer")
        clean = {
            "finding": "Клиент спросил о цене после акции.",
            "action": "Назвать цену 575 ₽ после акции.",
            "when": "Сразу после вопроса клиента.",
            "success": "Оператор назвал ежемесячную цену.",
        }
        store = self.app.state.store
        with store.connect(write=True) as db:
            db.execute("UPDATE remarks SET finding=?, action=?, context=?, success=? WHERE id=?", (
                "Клиент спросил о цене после акции (реплика 31).",
                "Назвать цену 575 ₽ после акции (реплики №31 и №32).",
                "Сразу после вопроса клиента (реплика 31).",
                "Оператор назвал ежемесячную цену [см. реплики 31–32].",
                offer["id"],
            ))
        shown = next(r for r in self.call()["remarks"] if r["id"] == offer["id"])
        self.assertEqual({key: shown[key] for key in clean}, clean)
        self.assertEqual(shown["reply_ids"], offer["reply_ids"])
        self.decision(offer, "confirmed")
        result = self.api.post("/api/calls/demo-renewal/publish", json={"track_ids": [offer["id"]]})
        self.assertEqual(result.json(), {"published": 1, "tracking": 1})
        rec = self.api.get("/api/recommendations").json()[0]
        for key in ("action", "when", "success"):
            self.assertEqual(rec[key], clean[key])
        self.switch("op_01")
        sent = self.call()["remarks"][0]
        self.assertEqual(sent["finding"], clean["finding"])
        self.assertEqual(sent["reply_ids"], offer["reply_ids"])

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


class EmptyDemoTest(unittest.TestCase):
    def test_default_recognizer_is_gigaam_without_dotenv(self):
        with TemporaryDirectory() as directory, patch("settings.ROOT", Path(directory)), patch.dict(
            "os.environ", {}, clear=True
        ):
            self.assertEqual(Settings.from_env().asr_model, GIGAAM_MODEL)
            with patch.dict("os.environ", {"SKYNET_ASR_MODEL": "small"}):
                self.assertEqual(Settings.from_env().asr_model, "small")

    def test_empty_workspace_has_both_operators_and_no_demo_calls(self):
        with TemporaryDirectory() as directory:
            settings = Settings(Path(directory))
            with TestClient(create_app(settings)) as api:
                session = api.get("/api/session").json()
                self.assertEqual(session["role"], "manager")
                self.assertEqual([operator["id"] for operator in session["operators"]], ["op_01", "op_02"])
                for account in ("op_01", "op_02", "manager"):
                    response = api.post("/api/session", json={"account": account})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["account"], account)
                    self.assertEqual(api.get("/api/calls").json(), [])
                    self.assertEqual(api.get("/api/recommendations").json(), [])
                self.assertEqual(api.get("/api/calls/demo-renewal").status_code, 404)


class DraftTest(unittest.TestCase):
    def test_model_report_uses_only_structured_references(self):
        draft = validate_draft({
            "criteria": [{"criterion_id": "offer", "status": "missed", "reply_ids": [31],
                          "reason": "Клиент спросил о цене (реплика 31)."}],
            "comments": [{"criterion_id": "offer", "reply_ids": [31],
                          "finding": "В реплике №31 клиент спросил о цене.",
                          "action": "Назвать цену после акции.",
                          "when": "При вопросе о цене (реплика 31).",
                          "success": "Клиент услышал цену 575 ₽."}],
            "recommendation_checks": [{"recommendation_id": "r1", "status": "missed", "reply_ids": [31],
                                       "reason": "Цена на 1:46 не прозвучала (реплики: 31, 32)."}],
        }, [{"id": 31}], [{"id": "r1"}])
        self.assertEqual(draft["criteria"][4]["reason"], "Клиент спросил о цене.")
        self.assertEqual(draft["comments"][0]["finding"], "В реплике клиент спросил о цене.")
        self.assertEqual(draft["comments"][0]["when"], "При вопросе о цене.")
        self.assertEqual(draft["comments"][0]["success"], "Клиент услышал цену 575 ₽.")
        self.assertEqual(draft["recommendation_checks"][0]["reason"], "Цена на 1:46 не прозвучала.")
        for item in (draft["criteria"][4], draft["comments"][0], draft["recommendation_checks"][0]):
            self.assertEqual(item["reply_ids"], [31])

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
