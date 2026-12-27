import os
import sqlite3
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# No Railway, RAILWAY_VOLUME_MOUNT_PATH aponta para o volume persistente, se houver um.
DATA_DIR = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or Path(__file__).parent / "data")
DB_PATH = DATA_DIR / "hospital.db"

# Datas de revisão seguem o calendário de Brasília (sem horário de verão).
LOCAL_TZ = timezone(timedelta(hours=-3))
# Dias após o acerto inicial em que cada revisão é programada.
REVIEW_DAYS = (1, 3, 7)
SCHEMA_VERSION = 1

def utc_now():
    return datetime.now(timezone.utc)

def local_date(moment):
    return moment.astimezone(LOCAL_TZ).date()

def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            xp INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT NOT NULL,
            difficulty TEXT NOT NULL,
            weight INTEGER DEFAULT 1,
            statement TEXT NOT NULL,
            options_json TEXT NOT NULL,
            correct_index INTEGER NOT NULL,
            explanation TEXT NOT NULL,
            distractor_json TEXT NOT NULL,
            source TEXT DEFAULT 'autoral',
            active INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS progress (
            telegram_id INTEGER NOT NULL,
            question_id INTEGER NOT NULL,
            attempts INTEGER DEFAULT 0,
            wrong INTEGER DEFAULT 0,
            correct INTEGER DEFAULT 0,
            consecutive_correct INTEGER DEFAULT 0,
            last_result TEXT,
            sector TEXT DEFAULT 'emergencia',
            next_review TEXT,
            PRIMARY KEY (telegram_id, question_id),
            FOREIGN KEY (telegram_id) REFERENCES users(telegram_id),
            FOREIGN KEY (question_id) REFERENCES questions(id)
        );
        CREATE TABLE IF NOT EXISTS answer_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            question_id INTEGER NOT NULL,
            chosen_index INTEGER NOT NULL,
            is_correct INTEGER NOT NULL,
            answered_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)
    migrate()

def migrate(now=None):
    """Migração aditiva: só cria colunas/tabelas e agenda o que já existia."""
    c = connect()
    c.isolation_level = None
    try:
        if c.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
            return
        # Cópia de segurança antes de alterar um banco que já tem histórico.
        if c.execute("SELECT 1 FROM progress LIMIT 1").fetchone():
            backup_path = DB_PATH.with_name(DB_PATH.name + ".pre-v1.bak")
            if not backup_path.exists():
                backup = sqlite3.connect(backup_path)
                c.backup(backup)
                backup.close()

        c.execute("BEGIN IMMEDIATE")
        try:
            columns = {r["name"] for r in c.execute("PRAGMA table_info(progress)")}
            for name, definition in (
                ("review_stage", "INTEGER NOT NULL DEFAULT 0"),
                ("first_correct_at", "TEXT"),
                ("discharged_at", "TEXT"),
                ("relapsed", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    c.execute(f"ALTER TABLE progress ADD COLUMN {name} {definition}")
            c.execute("""
                CREATE TABLE IF NOT EXISTS review_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL,
                    question_id INTEGER NOT NULL,
                    stage INTEGER NOT NULL,
                    is_correct INTEGER NOT NULL,
                    discharged INTEGER NOT NULL DEFAULT 0,
                    review_date TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL
                )""")
            # Casos que já estavam na Enfermaria entram no ciclo: 1ª revisão um dia
            # após o último acerto conhecido (ou hoje + 1, se não houver registro).
            rows = c.execute("""
                SELECT p.telegram_id, p.question_id,
                    (SELECT MAX(a.answered_at) FROM answer_log a WHERE a.telegram_id=p.telegram_id
                        AND a.question_id=p.question_id AND a.is_correct=1) AS last_correct
                FROM progress p WHERE p.sector='enfermaria'
            """).fetchall()
            for r in rows:
                if r["last_correct"]:
                    moment = datetime.fromisoformat(r["last_correct"]).replace(tzinfo=timezone.utc)
                else:
                    moment = now or utc_now()
                c.execute("""UPDATE progress SET first_correct_at=?, next_review=?, review_stage=0
                             WHERE telegram_id=? AND question_id=?""",
                          (moment.isoformat(), (local_date(moment) + timedelta(days=REVIEW_DAYS[0])).isoformat(),
                           r["telegram_id"], r["question_id"]))
            c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    finally:
        c.close()

def get_or_create_user(telegram_id, name):
    with connect() as c:
        c.execute("INSERT OR IGNORE INTO users(telegram_id, name) VALUES (?, ?)", (telegram_id, name))

def get_question(question_id):
    with connect() as c:
        row = c.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["options"] = json.loads(d.pop("options_json"))
    d["distractor_explanations"] = json.loads(d.pop("distractor_json"))
    return d

def get_question_for_sector(telegram_id, sector, exclude_id=None, now=None):
    # ids começam em 1: 0 significa "não excluir nenhum".
    skip = exclude_id or 0
    with connect() as c:
        if sector == "emergencia":
            row = c.execute("""
                SELECT q.id FROM questions q
                LEFT JOIN progress p ON p.question_id=q.id AND p.telegram_id=?
                WHERE q.active=1 AND q.id!=? AND (p.question_id IS NULL OR p.last_result='wrong')
                ORDER BY COALESCE(p.wrong,0) DESC, q.id LIMIT 1
            """, (telegram_id, skip)).fetchone()
        elif sector == "uti":
            row = c.execute("""
                SELECT q.id FROM questions q JOIN progress p ON p.question_id=q.id
                WHERE p.telegram_id=? AND p.sector='uti' AND q.id!=? ORDER BY p.wrong DESC, q.weight DESC LIMIT 1
            """, (telegram_id, skip)).fetchone()
        elif sector == "enfermaria":
            row = c.execute("""
                SELECT q.id FROM questions q JOIN progress p ON p.question_id=q.id
                WHERE p.telegram_id=? AND p.sector='enfermaria' AND q.id!=?
                    AND q.active=1 AND p.next_review<=?
                ORDER BY p.next_review,
                    (SELECT MAX(a.id) FROM answer_log a WHERE a.telegram_id=p.telegram_id AND a.question_id=q.id)
                LIMIT 1
            """, (telegram_id, skip, local_date(now or utc_now()).isoformat())).fetchone()
        else:
            row = c.execute("""
                SELECT q.id FROM questions q JOIN progress p ON p.question_id=q.id
                WHERE p.telegram_id=? AND p.sector='alta' AND q.id!=?
                ORDER BY (SELECT MAX(a.id) FROM answer_log a WHERE a.telegram_id=p.telegram_id AND a.question_id=q.id)
                LIMIT 1
            """, (telegram_id, skip)).fetchone()
    return get_question(row["id"]) if row else None

def get_progress(telegram_id, question_id):
    with connect() as c:
        row = c.execute("SELECT * FROM progress WHERE telegram_id=? AND question_id=?",
                        (telegram_id, question_id)).fetchone()
    return dict(row) if row else None

def record_answer(telegram_id, question_id, chosen_index, correct, now=None):
    """Registra uma resposta e aplica o ciclo de revisão.

    "kind" do retorno: not_due (nada é gravado), learning (ainda sem acerto),
    first_correct, review, discharge, maintenance (caso já em alta) ou relapse.
    """
    now = now or utc_now()
    today = local_date(now)
    with connect() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""INSERT OR IGNORE INTO progress(telegram_id, question_id) VALUES (?, ?)""",
                  (telegram_id, question_id))
        p = dict(c.execute("SELECT * FROM progress WHERE telegram_id=? AND question_id=?",
                           (telegram_id, question_id)).fetchone())
        in_review = p["sector"] == "enfermaria" and p["next_review"] is not None
        # Antes da data (ex.: botão de uma mensagem antiga) nada conta: nem XP, nem revisão.
        if in_review and p["next_review"] > today.isoformat():
            return {"kind": "not_due", "sector": p["sector"], "xp": 0, "next_review": p["next_review"],
                    "review_stage": p["review_stage"]}
        discharged_case = p["sector"] == "alta"

        c.execute("""INSERT INTO answer_log(telegram_id, question_id, chosen_index, is_correct, answered_at)
                     VALUES (?, ?, ?, ?, ?)""",
                  (telegram_id, question_id, chosen_index, int(correct), now.strftime("%Y-%m-%d %H:%M:%S")))
        p["attempts"] += 1
        p["wrong"] += 0 if correct else 1
        p["correct"] += 1 if correct else 0
        p["consecutive_correct"] = p["consecutive_correct"] + 1 if correct else 0
        p["last_result"] = "correct" if correct else "wrong"

        def log_review(stage, discharged=False):
            c.execute("""INSERT INTO review_log(telegram_id, question_id, stage, is_correct, discharged,
                         review_date, reviewed_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                      (telegram_id, question_id, stage, int(correct), int(discharged),
                       today.isoformat(), now.isoformat()))

        if not correct:
            if in_review or discharged_case:
                kind = "relapse"
                # Erro em caso já em alta é registrado com etapa 0 (fora do ciclo).
                log_review(p["review_stage"] + 1 if in_review else 0)
                p.update(sector="uti", relapsed=1, review_stage=0, first_correct_at=None,
                         next_review=None, discharged_at=None)
            else:
                kind = "learning"
                # Recaída fica na UTI; antes do 1º acerto vale a regra original.
                p["sector"] = "uti" if p["relapsed"] or p["wrong"] < 2 else "emergencia"
        elif discharged_case:
            kind = "maintenance"
        elif in_review:
            stage = p["review_stage"] + 1
            p["review_stage"] = stage
            if stage >= len(REVIEW_DAYS):
                kind = "discharge"
                p.update(sector="alta", next_review=None, discharged_at=now.isoformat())
            else:
                kind = "review"
                first = local_date(datetime.fromisoformat(p["first_correct_at"]))
                # Revisão atrasada mantém o intervalo até a próxima etapa.
                p["next_review"] = max(
                    first + timedelta(days=REVIEW_DAYS[stage]),
                    today + timedelta(days=REVIEW_DAYS[stage] - REVIEW_DAYS[stage - 1]),
                ).isoformat()
            log_review(stage, discharged=kind == "discharge")
        else:
            kind = "first_correct"
            p.update(sector="enfermaria", relapsed=0, review_stage=0, first_correct_at=now.isoformat(),
                     next_review=(today + timedelta(days=REVIEW_DAYS[0])).isoformat())

        xp = 10 if correct else 0
        c.execute("""UPDATE progress SET attempts=:attempts, wrong=:wrong, correct=:correct,
                     consecutive_correct=:consecutive_correct, last_result=:last_result, sector=:sector,
                     next_review=:next_review, review_stage=:review_stage,
                     first_correct_at=:first_correct_at, discharged_at=:discharged_at, relapsed=:relapsed
                     WHERE telegram_id=:telegram_id AND question_id=:question_id""", p)
        c.execute("UPDATE users SET xp=xp+? WHERE telegram_id=?", (xp, telegram_id))
    return {"kind": kind, "sector": p["sector"], "xp": xp, "next_review": p["next_review"],
            "review_stage": p["review_stage"]}

def next_review_date(telegram_id):
    with connect() as c:
        return c.execute("""SELECT MIN(p.next_review) FROM progress p JOIN questions q ON q.id=p.question_id
                            WHERE p.telegram_id=? AND p.sector='enfermaria' AND q.active=1""",
                         (telegram_id,)).fetchone()[0]

def get_review_history(telegram_id, question_id):
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM review_log WHERE telegram_id=? AND question_id=? ORDER BY id",
            (telegram_id, question_id))]

def get_stats(telegram_id, now=None):
    today = local_date(now or utc_now()).isoformat()
    with connect() as c:
        user = c.execute("SELECT xp FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()
        subjects = [dict(r) for r in c.execute("""
            SELECT q.subject, COUNT(*) answered, SUM(p.correct) correct, SUM(p.wrong) wrong
            FROM progress p JOIN questions q ON q.id=p.question_id
            WHERE p.telegram_id=? AND p.attempts>0 GROUP BY q.subject ORDER BY q.subject
        """, (telegram_id,))]
        sectors = {name: 0 for name in ("emergencia", "uti", "enfermaria", "alta")}
        for r in c.execute("""SELECT sector, COUNT(*) total FROM progress
                              WHERE telegram_id=? AND attempts>0 GROUP BY sector""", (telegram_id,)):
            sectors[r["sector"]] = r["total"]
        new = c.execute("""SELECT COUNT(*) FROM questions q WHERE q.active=1 AND NOT EXISTS (
                               SELECT 1 FROM progress p WHERE p.question_id=q.id AND p.telegram_id=?)""",
                        (telegram_id,)).fetchone()[0]
        pending = [dict(r) for r in c.execute("""
            SELECT q.id, q.subject, p.next_review, p.review_stage
            FROM progress p JOIN questions q ON q.id=p.question_id
            WHERE p.telegram_id=? AND p.sector='enfermaria' AND q.active=1 AND p.next_review<=?
            ORDER BY p.next_review, q.id
        """, (telegram_id, today))]
        discharges = [dict(r) for r in c.execute("""
            SELECT q.id, p.discharged_at FROM progress p JOIN questions q ON q.id=p.question_id
            WHERE p.telegram_id=? AND p.sector='alta' ORDER BY p.discharged_at DESC, q.id
        """, (telegram_id,))]
    correct = sum(s["correct"] for s in subjects)
    wrong = sum(s["wrong"] for s in subjects)
    return {
        "xp": user["xp"] if user else 0,
        "answered": sum(s["answered"] for s in subjects),
        "correct": correct,
        "wrong": wrong,
        "subjects": subjects,
        "sectors": sectors,
        "new": new,
        "pending": pending,
        "next_review": next_review_date(telegram_id),
        "discharges": discharges,
    }
