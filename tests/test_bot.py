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

def only(qid):
    """Deixa só este caso ativo, para não haver inéditas antes da Enfermaria."""
    with db.connect() as c:
        c.execute("UPDATE questions SET active=(id=?)", (qid,))

def place(qid, sector, user=ANA, due="2000-01-01", first_correct=None):
    """Coloca um caso já atendido em um setor, com data vencida."""
    with db.connect() as c:
        c.execute("""INSERT OR REPLACE INTO progress(telegram_id, question_id, attempts, wrong, sector,
                     next_review, first_correct_at) VALUES (?, ?, 1, 1, ?, ?, ?)""",
                  (user, qid, sector, due, first_correct))

class Progression(Base):
    def setUp(self):
        super().setUp()
        self.fresh()

    def state(self, qid=1, user=ANA):
        return db.get_progress(user, qid)["sector"]

    def log(self, qid=1):
        with db.connect() as c:
            return [(r["sector"], r["destination"], r["is_correct"]) for r in
                    c.execute("SELECT * FROM answer_log WHERE question_id=? ORDER BY id", (qid,))]

    def test_admission_first_try(self):
        r = self.answer(1, True, day(0))
        self.assertEqual((r["sector"], r["next_review"], r["xp"]), ("enfermaria", "2027-01-12", 10))
        self.assertEqual(db.get_schedule(ANA, day(0)), [{"next_review": "2027-01-12", "sector": "enfermaria", "total": 1}])

    def test_admission_wrong_then_right(self):
        r = self.answer(1, False, day(0))
        self.assertEqual((r["kind"], r["sector"], r["xp"]), ("retry", "admissao", 0))
        self.assertEqual(db.get_question_for_sector(ANA, "admissao", now=day(0))["id"], 1)  # pendente primeiro
        r = self.answer(1, True, day(0))
        self.assertEqual((r["sector"], r["next_review"], r["xp"]), ("enfermaria", "2027-01-11", 10))
        self.assertEqual(self.log(), [("admissao", "admissao", 0), ("admissao", "enfermaria", 1)])
        s = db.get_stats(ANA, day(0))
        self.assertEqual((s["answered"], s["correct"], s["wrong"], s["sectors"]["enfermaria"]), (1, 1, 1, 1))

    def test_admission_wrong_twice_waits_for_new_cases(self):
        self.answer(1, False, day(0))
        r = self.answer(1, False, day(0))
        self.assertEqual((r["sector"], r["waiting"]), ("emergencia", True))
        o = db.get_overview(ANA, day(0))
        self.assertEqual((o["pending"]["emergencia"], o["waiting"], o["recommended"]), (0, 1, "admissao"))
        self.assertIsNone(db.get_question_for_sector(ANA, "emergencia", now=day(0)))
        self.assertEqual(self.answer(1, True, day(0))["kind"], "blocked")
        self.answer(2, True, day(0))
        self.assertEqual(db.get_overview(ANA, day(0))["waiting"], 1)
        self.answer(3, True, day(0))  # última inédita libera a Emergência, no mesmo dia
        o = db.get_overview(ANA, day(0))
        self.assertEqual((o["pending"]["emergencia"], o["waiting"], o["recommended"]), (1, 0, "emergencia"))

    def test_pending_second_attempt_also_holds_emergency(self):
        self.answer(1, False, day(0))
        self.answer(1, False, day(0))
        self.answer(2, False, day(0))  # segunda tentativa em aberto
        self.answer(3, True, day(0))
        self.assertEqual(db.get_overview(ANA, day(0))["waiting"], 1)
        self.answer(2, True, day(0))
        self.assertEqual(db.get_overview(ANA, day(0))["waiting"], 0)

    def test_stale_attempt_is_ignored(self):
        db.record_answer(ANA, 1, 3, False, now=day(0), attempt=0)
        r = db.record_answer(ANA, 1, 3, False, now=day(0), attempt=0)  # toque duplo
        self.assertEqual((r["kind"], self.state(), db.get_progress(ANA, 1)["attempts"]), ("stale", "admissao", 1))

    def test_emergency_right(self):
        place(1, "emergencia")
        r = self.answer(1, True, day(0))
        self.assertEqual((r["sector"], r["next_review"]), ("enfermaria", "2027-01-11"))

    def test_emergency_wrong(self):
        place(1, "emergencia")
        r = self.answer(1, False, day(0))
        self.assertEqual((r["sector"], r["next_review"], r["xp"]), ("uti", "2027-01-11", 0))

    def test_uti_needs_two_dates(self):
        place(1, "uti")
        self.assertEqual(self.answer(1, True, day(0))["kind"], "recovery")
        self.assertEqual(self.answer(1, True, day(0))["kind"], "not_due")  # mesmo dia não libera
        self.assertEqual(self.state(), "uti")
        r = self.answer(1, True, day(2))
        self.assertEqual((r["kind"], r["sector"], r["next_review"]), ("recovered", "enfermaria", "2027-01-13"))

    def test_uti_wrong_stays_and_resets(self):
        place(1, "uti")
        self.answer(1, True, day(0))
        r = self.answer(1, False, day(2))
        self.assertEqual((r["sector"], r["uti_correct"], r["next_review"]), ("uti", 0, "2027-01-13"))

    def test_new_cases_come_before_ward_reviews(self):
        self.answer(1, True, day(0))
        r = self.answer(1, True, day(2))
        self.assertEqual((r["kind"], r["blocker"]), ("blocked", "admissao"))
        self.answer(2, True, day(2))
        self.answer(3, True, day(2))
        self.assertEqual(self.answer(1, True, day(2))["kind"], "review")

    def test_ward_single_error_goes_to_emergency(self):
        only(1)
        self.answer(1, True, day(0))
        r = self.answer(1, False, day(2))
        self.assertEqual((r["sector"], r["next_review"], r["waiting"]), ("emergencia", "2027-01-13", False))

    def test_three_reviews_lead_to_discharge(self):
        for first, dates in ((True, (2, 4, 8)), (False, (1, 3, 7))):
            qid = 1 if first else 2
            only(qid)
            if not first:
                self.answer(qid, False, day(0))
            self.answer(qid, True, day(0))
            for n, d in enumerate(dates):
                self.assertEqual(db.get_progress(ANA, qid)["next_review"], day(d).date().isoformat())
                self.assertEqual(self.answer(qid, True, day(d - 1))["kind"], "not_due")
                r = self.answer(qid, True, day(d))
                self.assertEqual(r["kind"], "discharge" if n == 2 else "review")
            self.assertEqual(self.state(qid), "alta")
            self.assertEqual(len({h["review_date"] for h in db.get_review_history(ANA, qid)}), 3)

    def test_late_reviews_keep_spacing(self):
        only(1)
        self.answer(1, True, day(0))
        self.assertEqual(self.answer(1, True, day(10))["next_review"], "2027-01-22")  # +2 (2º para 4º dia)
        self.assertEqual(self.answer(1, True, day(30))["next_review"], "2027-02-13")  # +4 (4º para 8º dia)

    def test_late_reviews_keep_spacing_on_other_paths(self):
        only(1)
        self.answer(1, False, day(0))
        self.answer(1, True, day(0))
        self.assertEqual(self.answer(1, True, day(10))["next_review"], "2027-01-22")  # +2 (1º para 3º dia)
        self.assertEqual(self.answer(1, True, day(30))["next_review"], "2027-02-13")  # +4 (3º para 7º dia)

    def test_discharged_case(self):
        only(1)
        place(1, "alta", due=None)
        r = self.answer(1, True, day(0))
        self.assertEqual((r["kind"], r["xp"]), ("maintenance", 0))
        self.assertEqual(self.answer(1, False, day(0))["sector"], "enfermaria")
        self.assertEqual(self.answer(1, False, day(1))["sector"], "emergencia")

    def test_errors_counted_by_sector(self):
        self.answer(1, False, day(0))
        self.answer(1, False, day(0))
        self.answer(2, True, day(0))
        self.answer(3, True, day(0))
        self.answer(1, False, day(0))  # Emergência
        self.answer(1, False, day(1))  # UTI
        self.assertEqual(db.get_stats(ANA)["errors_by_sector"], {"admissao": 2, "emergencia": 1, "uti": 1})
        self.assertEqual(db.get_progress(ANA, 1)["sector_errors"], 1)
        self.assertIn("Erros por setor de origem", bot.record_text(ANA))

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

    def overview(self, when=T0):
        return db.get_overview(ANA, when)

    def test_priority_order(self):
        o = self.overview()
        self.assertEqual(o["pending"], {"uti": 4, "emergencia": 3, "admissao": 6, "enfermaria": 2})
        for sector in ("emergencia", "admissao", "enfermaria"):
            self.assertEqual(db.get_blocker(ANA, sector, T0), "uti")
        for qid in (1, 2, 3):
            self.answer(qid, True, T0)
        self.assertEqual(self.overview()["recommended"], "emergencia")  # 1 da UTI segue na fila
        self.assertEqual(db.get_blocker(ANA, "admissao", T0), "emergencia")
        for qid in (5, 6):
            self.answer(qid, True, T0)
        self.assertEqual(self.overview()["recommended"], "admissao")
        self.assertEqual(db.get_blocker(ANA, "enfermaria", T0), "admissao")
        for qid in range(10, 16):
            self.assertEqual(self.answer(qid, True, T0)["kind"], "first_correct")
        self.assertEqual(self.overview()["recommended"], "enfermaria")
        self.assertIsNone(db.get_blocker(ANA, "enfermaria", T0))

    def test_old_buttons_cannot_skip(self):
        for qid, blocker in ((10, "uti"), (5, "uti"), (8, "uti")):
            r = self.answer(qid, True, T0)
            self.assertEqual((r["kind"], r["blocker"]), ("blocked", blocker))
        self.assertIsNone(db.get_progress(ANA, 10))

    def test_overdue_reviews_are_not_lost(self):
        for qid in range(1, 8):
            self.answer(qid, True, T0) if qid not in (4, 7) else None
        o = self.overview(day(40))
        self.assertGreaterEqual(o["pending"]["enfermaria"], 2)
        s = db.get_stats(ANA, day(40))
        self.assertTrue({8, 9} <= {p["id"] for p in s["pending"]})

    def test_users_are_isolated(self):
        o = db.get_overview(BIA, T0)
        self.assertEqual((o["pending"]["uti"], o["pending"]["admissao"], o["recommended"]), (0, 15, "admissao"))

    def test_shuffle_without_consecutive_repeat(self):
        for sector in ("uti", "emergencia", "admissao", "enfermaria"):
            last = None
            for _ in range(60):
                qid = db.get_question_for_sector(ANA, sector, last, T0)["id"]
                self.assertNotEqual(qid, last, sector)
                last = qid
        orders = {db.get_question_for_sector(ANA, "uti", now=T0)["id"] for _ in range(80)}
        self.assertEqual(orders, {1, 2, 3, 4})

    def test_random_use_never_breaks_rules(self):
        rng = random.Random(7)
        with db.connect() as c:
            c.execute("DELETE FROM progress")
        now = T0
        for _ in range(900):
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
            xp = c.execute("SELECT COUNT(*) FROM answer_log WHERE is_correct=1 AND sector!='alta'").fetchone()[0]
        self.assertEqual((s["correct"], s["wrong"], s["xp"]), (right, wrong, 10 * xp))

class ThreeQuestions(Base):
    """O banco atual de produção tem só 3 questões."""
    def setUp(self):
        super().setUp()
        self.fresh()

    def test_empty_sectors_never_block(self):
        o = db.get_overview(ANA, T0)
        self.assertEqual((o["pending"]["admissao"], o["recommended"]), (3, "admissao"))
        self.assertIsNone(db.get_blocker(ANA, "admissao", T0))
        for qid in (1, 2, 3):
            self.assertNotIn(self.answer(qid, True, T0)["kind"], ("blocked", "not_due"))
        o = db.get_overview(ANA, T0)
        self.assertEqual((o["recommended"], sum(o["pending"].values())), (None, 0))

    def test_single_case_meets_goal(self):
        for sector in ("uti", "emergencia"):
            with db.connect() as c:
                for table in ("progress", "answer_log", "study_session"):
                    c.execute(f"DELETE FROM {table}")
            place(1, sector)
            self.assertEqual(db.get_blocker(ANA, "admissao", T0), sector)
            self.answer(1, False, T0)
            self.assertIsNone(db.get_blocker(ANA, "admissao", T0))

    def in_new_process(self, correct, when, qid=1):
        """Responde em um processo novo, como depois de reiniciar o bot."""
        choice = RIGHT[qid] if correct else (RIGHT[qid] + 1) % 4
        code = (
            "import json, database as db; from datetime import datetime; db.init_db();"
            f"r = db.record_answer({ANA}, {qid}, {choice}, {correct}, now=datetime.fromisoformat('{when.isoformat()}'));"
            f"s = db.get_stats({ANA});"
            "print(json.dumps([r['kind'], r['sector'], s['xp'], len(s['history'])]))"
        )
        env = {**os.environ, "RAILWAY_VOLUME_MOUNT_PATH": str(self.dir)}
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        return tuple(json.loads(out.stdout))

    def test_whole_journey_across_restarts(self):
        steps = [
            (0, False, ("retry", "admissao", 0, 1)),
            (0, False, ("escalated", "emergencia", 0, 2)),
        ]
        for n, correct, expected in steps:
            self.assertEqual(self.in_new_process(correct, day(n)), expected)
        self.assertEqual(db.get_overview(ANA, day(0))["waiting"], 1)
        self.answer(2, True, day(0))
        self.answer(3, True, day(0))
        with db.connect() as c:  # tira os outros casos da fila para seguir só o caso 1
            c.execute("UPDATE progress SET sector='alta', next_review=NULL WHERE question_id!=1")
        steps = [
            (0, False, ("escalated", "uti", 20, 5)),
            (1, True, ("recovery", "uti", 30, 6)),
            (3, True, ("recovered", "enfermaria", 40, 7)),
            (4, True, ("review", "enfermaria", 50, 8)),
            (6, True, ("review", "enfermaria", 60, 9)),
            (10, True, ("discharge", "alta", 70, 10)),
        ]
        for n, correct, expected in steps:
            self.assertEqual(self.in_new_process(correct, day(n)), expected, f"dia {n}")

# Esquema original do bot (antes do #2).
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

# O que a versão hoje em produção (#2) acrescentou ao esquema original.
V1_UPGRADE = """
ALTER TABLE progress ADD COLUMN review_stage INTEGER NOT NULL DEFAULT 0;
ALTER TABLE progress ADD COLUMN first_correct_at TEXT;
ALTER TABLE progress ADD COLUMN discharged_at TEXT;
ALTER TABLE progress ADD COLUMN sector_errors INTEGER NOT NULL DEFAULT 0;
ALTER TABLE progress ADD COLUMN uti_correct INTEGER NOT NULL DEFAULT 0;
ALTER TABLE answer_log ADD COLUMN sector TEXT;
UPDATE progress SET next_review='2027-01-06' WHERE sector!='alta';
PRAGMA user_version=1;
"""

class Migration(Base):
    def snapshot(self, path):
        c = sqlite3.connect(path)
        rows = (
            c.execute("SELECT * FROM users").fetchall(),
            c.execute("""SELECT telegram_id,question_id,attempts,wrong,correct,sector,next_review
                         FROM progress""").fetchall(),
            c.execute("SELECT id,telegram_id,question_id,chosen_index,is_correct,answered_at FROM answer_log").fetchall(),
        )
        c.close()
        return rows

    def test_current_production_database_is_preserved(self):
        with sqlite3.connect(db.DB_PATH) as c:
            c.executescript(OLD_SCHEMA + V1_UPGRADE)
        before = self.snapshot(db.DB_PATH)
        db.init_db()
        db.init_db()
        self.assertEqual(self.snapshot(db.DB_PATH), before)
        self.assertEqual(self.snapshot(self.dir / "hospital.db.pre-v2.bak"), before)
        p = db.get_progress(ANA, 1)
        self.assertEqual((p["first_interval"], p["awaiting_admission"]), (1, 0))

    def test_cases_in_progress_keep_old_calendar(self):
        """Casos abertos em produção: um antes da 1ª revisão, outro antes da 2ª."""
        with sqlite3.connect(db.DB_PATH) as c:
            c.executescript(OLD_SCHEMA + V1_UPGRADE)
        db.init_db()
        seed_questions()
        with db.connect() as c:
            c.execute("DELETE FROM progress")
            for qid, stage, due in ((1, 0, day(1)), (2, 1, day(3))):
                c.execute("""INSERT INTO progress(telegram_id, question_id, attempts, correct, sector,
                             next_review, review_stage, first_correct_at) VALUES (?,?,1,1,'enfermaria',?,?,?)""",
                          (ANA, qid, due.date().isoformat(), stage, day(0).isoformat()))
            c.execute("UPDATE questions SET active=(id IN (1,2))")
        db.init_db()
        self.assertEqual([db.get_progress(ANA, q)["next_review"] for q in (1, 2)], ["2027-01-11", "2027-01-13"])
        self.assertEqual(self.answer(1, True, day(1))["next_review"], "2027-01-13")
        self.assertEqual(self.answer(1, True, day(3))["next_review"], "2027-01-17")
        self.assertEqual(self.answer(2, True, day(3))["next_review"], "2027-01-17")
        for qid in (1, 2):
            self.assertEqual(self.answer(qid, True, day(7))["kind"], "discharge")

    def test_original_database_is_preserved(self):
        with sqlite3.connect(db.DB_PATH) as c:
            c.executescript(OLD_SCHEMA)
        before = (sqlite3.connect(db.DB_PATH).execute("SELECT * FROM users").fetchall(),
                  sqlite3.connect(db.DB_PATH).execute("SELECT * FROM answer_log").fetchall())
        db.init_db()
        seed_questions()
        after = self.snapshot(db.DB_PATH)
        self.assertEqual((after[0], [r[1:] for r in after[2]]), (before[0], [r[1:] for r in before[1]]))
        self.assertEqual([db.get_progress(ANA, q)["sector"] for q in (1, 2, 3)], ["enfermaria", "alta", "enfermaria"])
        self.assertIn("pela regra anterior", bot.record_text(ANA))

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
        self.assertIn("Prioridade agora: 🏥 Admissão", text)
        self.assertEqual([b["text"] for b in buttons],
                         ["▶️ Atender: 🏥 Admissão", "📊 Meu Prontuário", "🏥 Consultar Setores", "📅 Minha Programação"])

        text, buttons = await self.send("next")
        first = int(buttons[0]["callback_data"].split(":")[1])
        explanation = db.get_question(first)["explanation"]
        wrong = f"answer:{first}:{(RIGHT[first] + 1) % 4}:0"
        text, buttons = await self.send(wrong)
        for part in ("CONDUTA INCORRETA", "Pista", "segunda tentativa"):
            self.assertIn(part, text)
        self.assertNotIn(explanation, text)
        self.assertNotIn("Resposta correta", text)
        self.assertEqual([b["callback_data"] for b in buttons][:4], [f"answer:{first}:{i}:1" for i in range(4)])
        text, _ = await self.send(wrong)  # toque repetido no botão antigo
        self.assertIn("mensagem é antiga", text)
        text, _ = await self.send(f"answer:{first}:{RIGHT[first]}")  # formato da versão atual em produção
        self.assertIn("mensagem é antiga", text)

        text, buttons = await self.send(f"answer:{first}:{(RIGHT[first] + 1) % 4}:1")
        self.assertIn("Emergência", text)
        self.assertIn("concluir os casos da Admissão", text)
        self.assertNotIn(explanation, text)
        self.assertEqual([b["callback_data"] for b in buttons], ["next", "home"])
        text, _ = await self.send("sector:emergencia")
        self.assertIn("aguardam a conclusão da Admissão", text)
        text, _ = await self.send("sector:enfermaria")
        self.assertIn("ainda não está liberado", text)
        text, _ = await self.send(command="/menu")
        self.assertIn("aguardando o fim da Admissão: 1", text)

        for _ in range(2):
            _, buttons = await self.send("next")
            qid = int(buttons[0]["callback_data"].split(":")[1])
            await self.send(f"answer:{qid}:{RIGHT[qid]}:0")
        text, _ = await self.send("home")
        self.assertIn("Prioridade agora: 🚨 Emergência", text)
        text, _ = await self.send("schedule")
        self.assertIn("Emergência: 0 de 1 atendido", text)
        text, _ = await self.send(command="/prontuario")
        for part in ("Aproveitamento: 50%", "Últimas tentativas", "Admissão para 🚨 Emergência", "Erros por setor"):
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
        only(1)
        start = datetime.now(timezone.utc) - timedelta(days=8)
        for n in (0, 2, 4, 8):
            self.answer(1, True, start + timedelta(days=n))
        text, _ = await self.send("sector:alta")
        self.assertIn("Alta em", text)
        self.assertIn("Revisões corretas:", text)

if __name__ == "__main__":
    unittest.main()
