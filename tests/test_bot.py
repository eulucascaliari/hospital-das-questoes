"""Testes dos fluxos principais, com banco temporário e sem acesso ao Telegram."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

import bot
import database as db
from seed import seed_questions

ANA, BIA = 111, 222
RIGHT = {1: 0, 2: 1, 3: 1}  # respostas das questões de seed.py
T0 = datetime(2027, 1, 10, 15, 0, tzinfo=timezone.utc)

def day(n):
    return T0 + timedelta(days=n)

class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(db, "DB_PATH", self.dir / "hospital.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.dir)

    def fresh(self):
        db.init_db()
        seed_questions()
        db.get_or_create_user(ANA, "Ana")
        db.get_or_create_user(BIA, "Bia")

    def answer(self, qid, correct, when, user=ANA):
        choice = RIGHT[qid] if correct else (RIGHT[qid] + 1) % 4
        return db.record_answer(user, qid, choice, correct, now=when)

class ReviewCycle(Base):
    def test_schedule_and_discharge(self):
        self.fresh()
        r = self.answer(1, True, day(0))
        self.assertEqual((r["kind"], r["sector"], r["next_review"]), ("first_correct", "enfermaria", "2027-01-11"))
        r = self.answer(1, True, day(1))
        self.assertEqual((r["kind"], r["next_review"]), ("review", "2027-01-13"))
        r = self.answer(1, True, day(3))
        self.assertEqual((r["kind"], r["next_review"]), ("review", "2027-01-17"))
        r = self.answer(1, True, day(7))
        self.assertEqual((r["kind"], r["sector"]), ("discharge", "alta"))
        history = db.get_review_history(ANA, 1)
        self.assertEqual([h["review_date"] for h in history], ["2027-01-11", "2027-01-13", "2027-01-17"])
        self.assertEqual([h["discharged"] for h in history], [0, 0, 1])
        self.assertTrue(db.get_progress(ANA, 1)["discharged_at"].startswith("2027-01-17"))

    def test_immediate_repeats_do_nothing(self):
        self.fresh()
        self.answer(1, True, day(0))
        for _ in range(5):
            self.assertEqual(self.answer(1, True, day(0))["kind"], "not_due")
        self.assertEqual(self.answer(1, False, day(0))["kind"], "not_due")
        p = db.get_progress(ANA, 1)
        self.assertEqual((p["sector"], p["correct"], p["wrong"]), ("enfermaria", 1, 0))
        self.assertEqual(db.get_stats(ANA, day(0))["xp"], 10)

    def test_case_hidden_until_due(self):
        self.fresh()
        self.answer(1, True, day(0))
        self.assertIsNone(db.get_question_for_sector(ANA, "enfermaria", now=day(0)))
        self.assertEqual(db.get_question_for_sector(ANA, "enfermaria", now=day(1))["id"], 1)
        for qid in (2, 3):
            self.answer(qid, True, day(0))
        # Sem inéditos, a Emergência não sorteia casos agendados.
        self.assertIsNone(db.get_question_for_sector(ANA, "emergencia", now=day(0)))

    def test_local_calendar_day(self):
        self.fresh()
        late = datetime(2027, 1, 11, 2, 30, tzinfo=timezone.utc)  # 10/01 23h30 em Brasília
        self.assertEqual(self.answer(1, True, late)["next_review"], "2027-01-11")
        self.assertEqual(self.answer(1, True, late + timedelta(hours=1))["kind"], "review")

    def test_late_review_keeps_spacing(self):
        self.fresh()
        self.answer(1, True, day(0))
        self.assertEqual(self.answer(1, True, day(10))["next_review"], "2027-01-22")  # +2
        self.assertEqual(self.answer(1, True, day(30))["next_review"], "2027-02-13")  # +4

    def test_wrong_review_goes_to_uti_and_restarts(self):
        self.fresh()
        self.answer(1, True, day(0))
        self.answer(1, True, day(1))
        r = self.answer(1, False, day(3))
        self.assertEqual((r["kind"], r["sector"], r["next_review"]), ("relapse", "uti", None))
        self.assertEqual(self.answer(1, False, day(3))["sector"], "uti")  # continua na UTI
        r = self.answer(1, True, day(3))
        self.assertEqual((r["kind"], r["review_stage"], r["next_review"]), ("first_correct", 0, "2027-01-14"))

    def test_original_sector_rules_before_first_correct(self):
        self.fresh()
        self.assertEqual(self.answer(1, False, day(0))["sector"], "uti")
        self.assertEqual(self.answer(1, False, day(0))["sector"], "emergencia")

    def test_wrong_after_discharge(self):
        self.fresh()
        for n in (0, 1, 3, 7):
            self.answer(1, True, day(n))
        self.assertEqual(self.answer(1, True, day(8))["kind"], "maintenance")
        r = self.answer(1, False, day(9))
        self.assertEqual((r["kind"], r["sector"]), ("relapse", "uti"))
        self.assertEqual(sum(h["discharged"] for h in db.get_review_history(ANA, 1)), 1)  # histórico mantido

    def test_users_are_isolated_and_stats(self):
        self.fresh()
        self.answer(1, True, day(0))
        self.answer(2, False, day(0))
        s = db.get_stats(ANA, day(1))
        self.assertEqual((s["xp"], s["answered"], s["correct"], s["wrong"], s["new"]), (10, 2, 1, 1, 1))
        self.assertEqual(s["sectors"], {"emergencia": 0, "uti": 1, "enfermaria": 1, "alta": 0})
        self.assertEqual([p["id"] for p in s["pending"]], [1])
        self.assertEqual(len(s["subjects"]), 2)
        other = db.get_stats(BIA, day(1))
        self.assertEqual((other["xp"], other["answered"], other["pending"], other["new"]), (0, 0, [], 3))
        self.assertIsNone(db.get_question_for_sector(BIA, "enfermaria", now=day(1)))
        self.assertEqual(self.answer(1, True, day(0), user=BIA)["kind"], "first_correct")

    def test_schedule_survives_process_restart(self):
        self.fresh()
        self.answer(1, True, day(0))
        code = (
            "import json, database as db; from datetime import datetime; db.init_db();"
            f"print(json.dumps([db.get_question_for_sector({ANA}, 'enfermaria', now=datetime.fromisoformat(t)) is not None"
            f" for t in ('{day(0).isoformat()}', '{day(1).isoformat()}')]))"
        )
        env = {**os.environ, "RAILWAY_VOLUME_MOUNT_PATH": str(self.dir)}
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout), [False, True])

# Esquema da versão em produção antes desta mudança.
OLD_SCHEMA = """
CREATE TABLE users (telegram_id INTEGER PRIMARY KEY, name TEXT NOT NULL, xp INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE progress (telegram_id INTEGER NOT NULL, question_id INTEGER NOT NULL, attempts INTEGER DEFAULT 0,
    wrong INTEGER DEFAULT 0, correct INTEGER DEFAULT 0, consecutive_correct INTEGER DEFAULT 0, last_result TEXT,
    sector TEXT DEFAULT 'emergencia', next_review TEXT, PRIMARY KEY (telegram_id, question_id));
CREATE TABLE answer_log (id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER NOT NULL,
    question_id INTEGER NOT NULL, chosen_index INTEGER NOT NULL, is_correct INTEGER NOT NULL,
    answered_at TEXT DEFAULT CURRENT_TIMESTAMP);
INSERT INTO users(telegram_id, name, xp) VALUES (111, 'Ana', 50);
INSERT INTO progress VALUES (111, 1, 1, 0, 1, 1, 'correct', 'enfermaria', NULL);
INSERT INTO progress VALUES (111, 2, 3, 0, 3, 3, 'correct', 'alta', NULL);
INSERT INTO progress VALUES (111, 3, 2, 1, 1, 0, 'wrong', 'uti', NULL);
INSERT INTO answer_log(telegram_id, question_id, chosen_index, is_correct, answered_at)
    VALUES (111, 1, 0, 1, '2027-01-05 12:00:00');
"""

class Migration(Base):
    def test_existing_data_preserved(self):
        with sqlite3.connect(db.DB_PATH) as c:
            c.executescript(OLD_SCHEMA)

        def snapshot(path):
            c = sqlite3.connect(path)
            rows = (
                c.execute("SELECT * FROM users").fetchall(),
                c.execute("SELECT telegram_id,question_id,attempts,wrong,correct,sector FROM progress").fetchall(),
                c.execute("SELECT * FROM answer_log").fetchall(),
            )
            c.close()
            return rows

        before = snapshot(db.DB_PATH)
        db.init_db()
        seed_questions()
        db.init_db()  # reinicialização: não migra de novo
        self.assertEqual(snapshot(db.DB_PATH), before)
        self.assertEqual(snapshot(self.dir / "hospital.db.pre-v1.bak"), before)
        self.assertEqual(db.get_progress(ANA, 1)["next_review"], "2027-01-06")
        self.assertEqual(db.get_progress(ANA, 2)["sector"], "alta")
        self.assertIn("pela regra anterior", bot.record_text(ANA))
        self.assertEqual(self.answer(1, True, day(0))["kind"], "review")

class FakeTelegram(BaseRequest):
    """Responde à API do Telegram localmente e guarda o que o bot enviou."""
    def __init__(self):
        self.sent = []

    @property
    def read_timeout(self):
        return 1

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        name = url.rsplit("/", 1)[1]
        params = request_data.parameters if request_data else {}
        if name == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Bot", "username": "bot"}
        elif name == "answerCallbackQuery":
            result = True
        else:
            self.sent.append(params)
            result = {"message_id": 1, "date": 0, "chat": {"id": ANA, "type": "private"}}
        return 200, json.dumps({"ok": True, "result": result}).encode()

class Handlers(Base, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fresh()
        self.api = FakeTelegram()
        self.app = Application.builder().token("1:test").request(self.api).get_updates_request(FakeTelegram()).build()
        bot.register_handlers(self.app)
        await self.app.initialize()
        self.n = 0

    async def asyncTearDown(self):
        await self.app.shutdown()

    async def send(self, data=None, command=None):
        self.n += 1
        user = {"id": ANA, "is_bot": False, "first_name": "Ana"}
        message = {"message_id": 1, "date": 0, "chat": {"id": ANA, "type": "private"}, "from": user}
        if command:
            payload = {"message": {**message, "text": command,
                                   "entities": [{"type": "bot_command", "offset": 0, "length": len(command)}]}}
        else:
            payload = {"callback_query": {"id": str(self.n), "from": user, "chat_instance": "x",
                                          "data": data, "message": {**message, "text": "-"}}}
        await self.app.process_update(Update.de_json({"update_id": self.n, **payload}, self.app.bot))
        reply = self.api.sent[-1]
        markup = reply.get("reply_markup") or {}
        buttons = [b for row in markup.get("inline_keyboard", []) for b in row]
        return reply["text"], buttons

    async def test_full_journey(self):
        _, buttons = await self.send(command="/start")
        self.assertIn("📊 Meu Prontuário", [b["text"] for b in buttons])
        text, buttons = await self.send("sector:emergencia")
        self.assertEqual(len(buttons), 4)

        explanation = db.get_question(1)["explanation"]
        text, buttons = await self.send("answer:1:1")
        self.assertIn("CONDUTA INCORRETA", text)
        self.assertNotIn(explanation, text)
        self.assertNotIn("Resposta correta", text)
        self.assertEqual(len(buttons), 4)

        text, _ = await self.send("answer:1:0")
        self.assertIn("1ª revisão", text)
        text, _ = await self.send("answer:1:0")
        self.assertIn("não foi registrada", text)
        self.assertNotIn(explanation, text)
        text, _ = await self.send("sector:enfermaria")
        self.assertIn("Próxima revisão programada", text)

        # Simula a chegada da data alterando o que está salvo no banco.
        with db.connect() as c:
            c.execute("UPDATE progress SET next_review='2000-01-01'")
        text, _ = await self.send(command="/prontuario")
        self.assertIn("Revisões pendentes: 1", text)
        self.assertIn("Aproveitamento: 50%", text)
        text, buttons = await self.send("sector:enfermaria")
        self.assertIn("Revisão 1 de 3", text)
        self.assertNotIn(explanation, text)

        text, _ = await self.send("answer:1:2")
        self.assertIn("encaminhado à UTI", text)
        self.assertNotIn(explanation, text)
        text, _ = await self.send("sector:uti")
        self.assertIn("Caso nº 1", text)
        text, _ = await self.send("stats")
        self.assertIn("UTI: 1", text)

    async def test_discharge_screen(self):
        start = datetime.now(timezone.utc) - timedelta(days=7)
        for n in (0, 1, 3, 7):
            self.answer(1, True, start + timedelta(days=n))
        text, _ = await self.send("sector:alta")
        self.assertIn("Alta em", text)
        self.assertIn("Revisões corretas:", text)

if __name__ == "__main__":
    unittest.main()
