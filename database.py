import os
import sqlite3
import json
from pathlib import Path

# No Railway, RAILWAY_VOLUME_MOUNT_PATH aponta para o volume persistente, se houver um.
DATA_DIR = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or Path(__file__).parent / "data")
DB_PATH = DATA_DIR / "hospital.db"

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

def get_question_for_sector(telegram_id, sector, exclude_id=None):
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
                ORDER BY p.next_review IS NULL, p.next_review,
                    (SELECT MAX(a.id) FROM answer_log a WHERE a.telegram_id=p.telegram_id AND a.question_id=q.id)
                LIMIT 1
            """, (telegram_id, skip)).fetchone()
        else:
            row = c.execute("""
                SELECT q.id FROM questions q JOIN progress p ON p.question_id=q.id
                WHERE p.telegram_id=? AND p.sector='alta' AND q.id!=?
                ORDER BY (SELECT MAX(a.id) FROM answer_log a WHERE a.telegram_id=p.telegram_id AND a.question_id=q.id)
                LIMIT 1
            """, (telegram_id, skip)).fetchone()
        if not row and sector == "emergencia":
            row = c.execute("SELECT id FROM questions WHERE active=1 AND id!=? ORDER BY RANDOM() LIMIT 1",
                            (skip,)).fetchone()
    return get_question(row["id"]) if row else None

def record_answer(telegram_id, question_id, chosen_index, correct):
    with connect() as c:
        c.execute("""INSERT OR IGNORE INTO progress(telegram_id, question_id) VALUES (?, ?)""",
                  (telegram_id, question_id))
        c.execute("""INSERT INTO answer_log(telegram_id, question_id, chosen_index, is_correct)
                     VALUES (?, ?, ?, ?)""", (telegram_id, question_id, chosen_index, int(correct)))
        p = c.execute("SELECT * FROM progress WHERE telegram_id=? AND question_id=?",
                      (telegram_id, question_id)).fetchone()
        wrong = p["wrong"] + (0 if correct else 1)
        correct_count = p["correct"] + (1 if correct else 0)
        streak = p["consecutive_correct"] + 1 if correct else 0
        # Falhas recorrentes ficam na Emergência; erro isolado vai para UTI.
        # Acertos entram na Enfermaria; 3 acertos consecutivos em sessões distintas
        # serão refinados para alta quando o agendamento de revisão estiver ativo.
        if not correct:
            sector = "emergencia" if wrong >= 2 else "uti"
        else:
            sector = "alta" if streak >= 3 else "enfermaria"
        xp = 10 if correct else 0
        c.execute("""UPDATE progress SET attempts=attempts+1, wrong=?, correct=?,
                     consecutive_correct=?, last_result=?, sector=? WHERE telegram_id=? AND question_id=?""",
                  (wrong, correct_count, streak, "correct" if correct else "wrong", sector, telegram_id, question_id))
        c.execute("UPDATE users SET xp=xp+? WHERE telegram_id=?", (xp, telegram_id))
    return {"sector": sector, "xp": xp}

def get_stats(telegram_id):
    with connect() as c:
        user = c.execute("SELECT xp FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()
        rows = c.execute("""
            SELECT
            SUM(CASE WHEN last_result='correct' THEN 1 ELSE 0 END) correct,
            SUM(CASE WHEN wrong>0 THEN wrong ELSE 0 END) wrong,
            SUM(CASE WHEN sector='alta' THEN 1 ELSE 0 END) discharged,
            SUM(CASE WHEN sector IN ('uti','enfermaria','emergencia') THEN 1 ELSE 0 END) active
            FROM progress WHERE telegram_id=?
        """, (telegram_id,)).fetchone()
    return {
        "xp": user["xp"] if user else 0,
        "correct": rows["correct"] or 0,
        "wrong": rows["wrong"] or 0,
        "discharged": rows["discharged"] or 0,
        "active": rows["active"] or 0
    }
