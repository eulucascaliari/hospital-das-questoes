"""Testes dos fluxos principais, com banco temporário e sem acesso ao Telegram."""
import json
import os
import random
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

def add_questions(n):
    """Acrescenta casos (ids 4 em diante), todos com resposta correta na alternativa 0."""
    with db.connect() as c:
        for i in range(n):
            c.execute("""INSERT INTO questions(subject,difficulty,statement,options_json,correct_index,
                         explanation,distractor_json) VALUES ('Extra','Básico',?,?,0,'EXPLICACAO',?)""",
                      (f"Extra {i}", json.dumps(["a", "b", "c", "d"]), json.dumps(["ok", "não", "não", "não"])))
    for qid in range(4, 4 + n):
        RIGHT[qid] = 0

def place(qid, sector, user=ANA, due="2000-01-01", first_correct=None):
    """Coloca um caso já atendido em um setor, com data vencida."""
    with db.connect() as c:
        c.execute("""INSERT OR REPLACE INTO progress(telegram_id, question_id, attempts, wrong, sector,
                     next_review, first_correct_at) VALUES (?, ?, 1, 1, ?, ?, ?)""",
                  (user, qid, sector, due, first_correct))

class Transitions(Base):
    def state(self, qid=1, user=ANA):
        p = db.get_progress(user, qid)
        return p["sector"], p["sector_errors"]

    def test_full_escalation_and_independent_counts(self):
        self.fresh()
        expected = [("enfermaria", 0), ("enfermaria", 1), ("emergencia", 0), ("emergencia", 1), ("uti", 0), ("uti", 1)]
        for n, state in enumerate(expected):
            self.answer(1, False, day(n))
            self.assertEqual(self.state(), state, f"erro nº {n + 1}")
        p = db.get_progress(ANA, 1)
        self.assertEqual((p["wrong"], p["attempts"]), (6, 6))  # histórico geral preservado
        with db.connect() as c:
            self.assertEqual([r[0] for r in c.execute("SELECT sector FROM answer_log ORDER BY id")],
                             ["admissao", "enfermaria", "enfermaria", "emergencia", "emergencia", "uti"])

    def test_uti_exit_needs_two_dates(self):
        self.fresh()
        place(1, "uti")
        r = self.answer(1, True, day(0))
        self.assertEqual((r["kind"], r["sector"], r["next_review"]), ("recovery", "uti", "2027-01-12"))
        self.assertEqual(self.answer(1, True, day(0))["kind"], "not_due")
        r = self.answer(1, True, day(2))
        self.assertEqual((r["kind"], r["sector"], r["next_review"]), ("recovered", "enfermaria", "2027-01-13"))

    def test_uti_error_resets_recovery(self):
        self.fresh()
        place(1, "uti")
        self.answer(1, True, day(0))
        r = self.answer(1, False, day(2))
        self.assertEqual((r["sector"], r["uti_correct"]), ("uti", 0))
        self.assertEqual(self.answer(1, True, day(3))["kind"], "recovery")

    def test_emergency_success_returns_to_ward_with_zero_count(self):
        self.fresh()
        place(1, "emergencia")
        r = self.answer(1, True, day(0))
        self.assertEqual((r["kind"], *self.state()), ("first_correct", "enfermaria", 0))

    def test_schedule_and_discharge(self):
        self.fresh()
        self.assertEqual(self.answer(1, True, day(0))["next_review"], "2027-01-11")
        self.assertEqual(self.answer(1, True, day(1))["next_review"], "2027-01-13")
        self.assertEqual(self.answer(1, True, day(3))["next_review"], "2027-01-17")
        self.assertEqual(self.answer(1, True, day(7))["kind"], "discharge")
        history = db.get_review_history(ANA, 1)
        self.assertEqual([h["review_date"] for h in history], ["2027-01-11", "2027-01-13", "2027-01-17"])
        r = self.answer(1, True, day(8))
        self.assertEqual((r["kind"], r["xp"], db.get_stats(ANA)["xp"]), ("maintenance", 0, 40))
        r = self.answer(1, False, day(9))
        self.assertEqual((r["kind"], *self.state()), ("relapse", "enfermaria", 0))

    def test_review_errors_count_in_ward(self):
        self.fresh()
        self.answer(1, True, day(0))
        r = self.answer(1, False, day(1))
        self.assertEqual((r["sector"], r["sector_errors"], r["review_stage"]), ("enfermaria", 1, 0))
        self.answer(1, True, day(2))  # novo ciclo; a contagem do setor continua
        self.assertEqual(self.answer(1, False, day(3))["sector"], "emergencia")

    def test_immediate_repeats_do_nothing(self):
        self.fresh()
        self.answer(1, False, day(0))
        for correct in (True, False, True):
            self.assertEqual(self.answer(1, correct, day(0))["kind"], "not_due")
        self.assertEqual(db.get_stats(ANA)["xp"], 0)
        self.assertEqual(db.get_progress(ANA, 1)["attempts"], 1)

    def test_late_review_and_local_date(self):
        self.fresh()
        self.answer(1, True, day(0))
        self.assertEqual(self.answer(1, True, day(10))["next_review"], "2027-01-22")
        late = datetime(2027, 1, 11, 2, 30, tzinfo=timezone.utc)  # 10/01 23h30 em Brasília
        self.assertEqual(self.answer(2, True, late)["next_review"], "2027-01-11")

class Triage(Base):
    def setUp(self):
        super().setUp()
        self.fresh()
        add_questions(12)  # ids 4 a 15
        for qid in range(1, 5):
            place(qid, "uti")
        for qid in range(5, 8):
            place(qid, "emergencia")
        for qid in range(8, 10):
            place(qid, "enfermaria")

    def overview(self):
        return db.get_overview(ANA, day(0))

    def test_minimums_in_order(self):
        o = self.overview()
        self.assertEqual(o["pending"], {"uti": 4, "emergencia": 3, "enfermaria": 2, "admissao": 6})
        self.assertEqual(o["recommended"], "uti")
        for sector, blocker in (("emergencia", "uti"), ("enfermaria", "uti"), ("admissao", "uti")):
            self.assertEqual(db.get_blocker(ANA, sector, day(0)), blocker)
        for qid in (1, 2):
            self.answer(qid, False, day(0))
        self.assertEqual(self.overview()["recommended"], "uti")
        self.answer(3, True, day(0))
        self.assertEqual(self.overview()["recommended"], "emergencia")  # 1 caso da UTI segue pendente
        self.assertIsNone(db.get_blocker(ANA, "emergencia", day(0)))
        self.assertEqual(db.get_blocker(ANA, "admissao", day(0)), "emergencia")
        for qid in (5, 6):
            self.answer(qid, True, day(0))
        self.assertEqual(self.overview()["recommended"], "enfermaria")
        self.answer(8, True, day(0))
        self.assertEqual(db.get_blocker(ANA, "admissao", day(0)), "enfermaria")
        self.answer(9, True, day(0))
        self.assertEqual(self.overview()["recommended"], "admissao")
        self.assertIsNone(db.get_blocker(ANA, "admissao", day(0)))

    def test_cannot_bypass_with_old_button(self):
        for qid in (10, 5, 8):  # admissão, emergência e enfermaria
            r = self.answer(qid, True, day(0))
            self.assertEqual((r["kind"], r["blocker"]), ("blocked", "uti"))
        self.assertIsNone(db.get_progress(ANA, 10))
        self.assertEqual(db.get_stats(ANA)["xp"], 0)

    def test_fewer_cases_than_minimum(self):
        with db.connect() as c:
            c.execute("DELETE FROM progress WHERE question_id IN (2,3,4,5,6,7)")
            c.execute("DELETE FROM progress WHERE sector='enfermaria'")
        self.assertEqual(self.overview()["remaining"], {"uti": 1, "emergencia": 0, "enfermaria": 0})
        self.answer(1, True, day(0))
        self.assertEqual(self.overview()["recommended"], "admissao")

    def test_ward_reviews_are_capped_per_session(self):
        with db.connect() as c:
            c.execute("DELETE FROM progress")
        for qid in range(1, 9):
            place(qid, "enfermaria")
        for qid in range(1, 6):
            self.answer(qid, True, day(0))
        o = self.overview()
        self.assertEqual((o["pending"]["enfermaria"], o["recommended"]), (3, "admissao"))

    def test_session_ends_after_idle_or_new_day(self):
        for qid in (1, 2, 3):
            self.answer(qid, True, day(0))
        self.assertEqual(self.overview()["remaining"]["uti"], 0)
        soon = db.get_overview(ANA, day(0) + timedelta(hours=1))
        self.assertEqual(soon["remaining"]["uti"], 0)
        later = db.get_overview(ANA, day(0) + timedelta(hours=4))
        self.assertEqual(later["remaining"]["uti"], 1)

    def test_users_are_isolated(self):
        o = db.get_overview(BIA, day(0))
        self.assertEqual((o["pending"]["uti"], o["pending"]["admissao"], o["recommended"]), (0, 15, "admissao"))
        self.assertEqual(self.answer(10, True, day(0), user=BIA)["kind"], "first_correct")

    def test_shuffle_keeps_dates_and_avoids_repeat(self):
        place(1, "uti", due="1999-01-01")
        self.assertEqual({db.get_question_for_sector(ANA, "uti", now=day(0))["id"] for _ in range(20)}, {1})
        self.assertNotEqual(db.get_question_for_sector(ANA, "uti", exclude_id=1, now=day(0))["id"], 1)
        seen = {db.get_question_for_sector(ANA, "admissao", now=day(0))["id"] for _ in range(200)}
        self.assertEqual(seen, set(range(10, 16)))
        for _ in range(50):
            self.assertNotEqual(db.get_question_for_sector(ANA, "admissao", 12, day(0))["id"], 12)

    def test_survives_process_restart(self):
        self.answer(1, True, day(0))
        code = (
            "import json, database as db; from datetime import datetime; db.init_db();"
            f"o = db.get_overview({ANA}, datetime.fromisoformat('{day(0).isoformat()}'));"
            "print(json.dumps([o['attended']['uti'], o['pending']['uti']]))"
        )
        env = {**os.environ, "RAILWAY_VOLUME_MOUNT_PATH": str(self.dir)}
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout), [1, 3])

    def test_random_use_never_breaks_rules(self):
        rng = random.Random(7)
        with db.connect() as c:
            c.execute("DELETE FROM progress")
        now = T0
        for _ in range(600):
            now += timedelta(hours=rng.choice([0, 0, 1, 5, 24, 72]))
            sector = rng.choice(list(bot.SECTORS))
            q = db.get_question_for_sector(ANA, sector, now=now)
            if not q:
                continue
            blocker = db.get_blocker(ANA, sector, now)
            r = self.answer(q["id"], rng.random() < .7, now)
            self.assertEqual(r["kind"] == "blocked", blocker is not None)
            if r["kind"] == "discharge":
                last = db.get_review_history(ANA, q["id"])[-3:]
                self.assertEqual(len({h["review_date"] for h in last if h["is_correct"]}), 3)
        s = db.get_stats(ANA, now)
        with db.connect() as c:
            right, wrong = c.execute("SELECT SUM(is_correct), SUM(1-is_correct) FROM answer_log").fetchone()
        self.assertEqual((s["correct"], s["wrong"]), (right, wrong))

class ThreeQuestions(Base):
    """O banco atual de produção tem só 3 questões."""
    def setUp(self):
        super().setUp()
        self.fresh()

    def overview(self, when=T0):
        return db.get_overview(ANA, when)

    def test_empty_sectors_never_block(self):
        o = self.overview()
        self.assertEqual(o["remaining"], {"uti": 0, "emergencia": 0, "enfermaria": 0})
        self.assertEqual((o["pending"]["admissao"], o["recommended"]), (3, "admissao"))
        self.assertIsNone(db.get_blocker(ANA, "admissao", T0))
        for sector in ("uti", "emergencia", "enfermaria", "alta"):
            self.assertIsNone(db.get_question_for_sector(ANA, sector, now=T0))
        for qid in (1, 2, 3):  # as três inéditas em sequência, inclusive com erro
            self.assertNotIn(self.answer(qid, qid != 2, T0)["kind"], ("blocked", "not_due"))
        o = self.overview()
        self.assertEqual((o["recommended"], sum(o["pending"].values())), (None, 0))

    def test_single_case_meets_goal_in_each_sector(self):
        for sector in ("uti", "emergencia", "enfermaria"):
            for correct in (True, False):
                with db.connect() as c:
                    for table in ("progress", "answer_log", "study_session"):
                        c.execute(f"DELETE FROM {table}")
                place(1, sector)
                o = self.overview()
                self.assertEqual((o["remaining"][sector], o["recommended"]), (1, sector))
                self.assertEqual(db.get_blocker(ANA, "admissao", T0), sector)
                self.assertEqual(self.answer(2, True, T0)["kind"], "blocked")
                self.answer(1, correct, T0)
                self.assertIsNone(db.get_blocker(ANA, "admissao", T0), (sector, correct))
                self.assertEqual(self.overview()["recommended"], "admissao")

    def test_goal_follows_available_cases(self):
        for count in (1, 2, 3):
            place(count, "uti")
            self.assertEqual(self.overview()["remaining"]["uti"], count)
        for qid in (1, 2, 3):
            self.assertEqual(db.get_blocker(ANA, "admissao", T0), "uti")
            self.answer(qid, True, T0)
        self.assertIsNone(db.get_blocker(ANA, "admissao", T0))

    def test_unavailable_cases_do_not_count(self):
        place(1, "uti", due="2099-01-01")   # ainda não venceu
        place(2, "emergencia")
        with db.connect() as c:
            c.execute("UPDATE questions SET active=0 WHERE id=2")  # desativada
        self.assertEqual(self.overview()["remaining"], {"uti": 0, "emergencia": 0, "enfermaria": 0})
        self.assertIsNone(db.get_blocker(ANA, "admissao", T0))

    def in_new_process(self, correct, when, qid=1):
        """Responde em um processo novo, como depois de reiniciar o bot."""
        choice = RIGHT[qid] if correct else (RIGHT[qid] + 1) % 4
        code = (
            "import json, database as db; from datetime import datetime; db.init_db();"
            f"r = db.record_answer({ANA}, {qid}, {choice}, {correct}, now=datetime.fromisoformat('{when.isoformat()}'));"
            f"print(json.dumps([r['kind'], r['sector'], r['xp'], db.get_stats({ANA})['xp'], str(db.DB_PATH)]))"
        )
        env = {**os.environ, "RAILWAY_VOLUME_MOUNT_PATH": str(self.dir)}
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        *result, path = json.loads(out.stdout)
        self.assertEqual(path, str(self.dir / "hospital.db"))
        return tuple(result)

    def test_uti_to_ward_to_discharge_across_restarts(self):
        place(1, "uti")
        steps = [
            (0, ("recovery", "uti", 10, 10)),
            (0, ("not_due", "uti", 0, 10)),
            (2, ("recovered", "enfermaria", 10, 20)),
            (3, ("review", "enfermaria", 10, 30)),
            (5, ("review", "enfermaria", 10, 40)),
            (5, ("not_due", "enfermaria", 0, 40)),
            (9, ("discharge", "alta", 10, 50)),   # XP do acerto, sem bônus de alta
            (10, ("maintenance", "alta", 0, 50)),
        ]
        for n, expected in steps:
            self.assertEqual(self.in_new_process(True, day(n)), expected, f"dia {n}")
        self.assertEqual(len({h["review_date"] for h in db.get_review_history(ANA, 1)}), 3)

    def test_sector_changes_by_error_give_no_xp(self):
        for n in range(6):
            self.assertEqual(self.answer(1, False, day(n))["xp"], 0)
        self.assertEqual((db.get_progress(ANA, 1)["sector"], db.get_stats(ANA)["xp"]), ("uti", 0))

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
        after = snapshot(db.DB_PATH)
        self.assertEqual((after[0], [r[:6] for r in after[2]]), (before[0], before[2]))  # XP e respostas
        self.assertEqual([r[:5] for r in after[1]], [r[:5] for r in before[1]])  # contadores
        self.assertEqual(snapshot(self.dir / "hospital.db.pre-v1.bak"), before)
        self.assertEqual([db.get_progress(ANA, q)["sector"] for q in (1, 2, 3)], ["enfermaria", "alta", "enfermaria"])
        self.assertEqual(db.get_progress(ANA, 1)["next_review"], "2027-01-06")
        self.assertIn("pela regra anterior", bot.record_text(ANA))
        self.assertEqual(self.answer(1, True, day(0))["kind"], "review")

    def test_rows_written_by_old_version_after_rollback(self):
        self.fresh()
        with db.connect() as c:
            c.execute("""INSERT INTO progress(telegram_id, question_id, attempts, correct, last_result, sector)
                         VALUES (111, 1, 1, 1, 'correct', 'enfermaria')""")
        db.init_db()
        self.assertIsNotNone(db.get_progress(ANA, 1)["next_review"])
        self.assertEqual(db.get_question_for_sector(ANA, "enfermaria", now=day(30))["id"], 1)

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
        text, buttons = await self.send(command="/start")
        self.assertIn("CENTRAL DE TRIAGEM", text)
        self.assertEqual([b["text"] for b in buttons],
                         ["▶️ Atender: 🏥 Admissão", "📊 Meu Prontuário", "🏥 Consultar Setores", "📅 Minha Programação"])

        text, buttons = await self.send("next")
        self.assertIn("Admissão", text)
        first = int(buttons[0]["callback_data"].split(":")[1])
        explanation = db.get_question(first)["explanation"]
        text, buttons = await self.send(f"answer:{first}:{(RIGHT[first] + 1) % 4}")
        self.assertIn("CONDUTA INCORRETA", text)
        self.assertNotIn(explanation, text)
        self.assertNotIn("Resposta correta", text)
        self.assertEqual([b["callback_data"] for b in buttons], ["next", "home"])
        text, buttons = await self.send("next")  # segue para outro caso
        self.assertNotEqual(int(buttons[0]["callback_data"].split(":")[1]), first)

        # Simula a chegada da data alterando o que está salvo no banco.
        with db.connect() as c:
            c.execute("UPDATE progress SET next_review='2000-01-01'")
        text, _ = await self.send(command="/menu")
        self.assertIn("Prioridade agora: 🩺 Enfermaria", text)
        text, _ = await self.send("sector:admissao")
        self.assertIn("ainda não está liberado", text)
        text, _ = await self.send("sectors")
        self.assertIn("🔒 <b>🏥 Admissão", text)
        text, _ = await self.send("schedule")
        self.assertIn("0 de 1 atendido", text)
        text, _ = await self.send(command="/prontuario")
        for part in ("Revisões pendentes: 1", "Aproveitamento: 0%", "Últimos atendimentos", "Por disciplina"):
            self.assertIn(part, text)

    async def test_every_button_answers(self):
        """Percorre todos os botões alcançáveis, em um hospital com casos em todos os setores."""
        add_questions(3)
        for qid, sector in ((1, "uti"), (2, "emergencia"), (3, "enfermaria"), (4, "alta")):
            place(qid, sector)
        _, buttons = await self.send(command="/start")
        queue, seen = [b["callback_data"] for b in buttons], set()
        while queue:
            data = queue.pop(0)
            if data in seen:
                continue
            seen.add(data)
            before = len(self.api.sent)
            _, buttons = await self.send(data)
            self.assertEqual(len(self.api.sent), before + 1, f"botão sem resposta: {data}")
            queue += [b["callback_data"] for b in buttons]
        for data in ("home", "stats", "sectors", "schedule", "next", *(f"sector:{k}" for k in bot.SECTORS)):
            self.assertIn(data, seen)
        self.assertTrue(any(d.startswith("answer:") for d in seen))
        await self.send("next:emergencia:1")  # botão de mensagem da versão atual em produção

    async def test_discharge_screen(self):
        start = datetime.now(timezone.utc) - timedelta(days=7)
        for n in (0, 1, 3, 7):
            self.answer(1, True, start + timedelta(days=n))
        text, _ = await self.send("sector:alta")
        self.assertIn("Alta em", text)
        self.assertIn("Revisões corretas:", text)

if __name__ == "__main__":
    unittest.main()
