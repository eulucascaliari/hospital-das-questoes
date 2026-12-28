import os
import sqlite3
import json
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# No Railway, RAILWAY_VOLUME_MOUNT_PATH aponta para o volume persistente, se houver um.
DATA_DIR = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or Path(__file__).parent / "data")
DB_PATH = DATA_DIR / "hospital.db"

# Datas de revisão seguem o calendário de Brasília (sem horário de verão).
LOCAL_TZ = timezone(timedelta(hours=-3))
# Dias após o acerto inicial em que cada revisão é programada.
REVIEW_DAYS = (1, 3, 7)
# Calendário de quem acerta de primeira na Admissão. progress.first_interval diz qual vale para o caso.
FIRST_TRY_REVIEW_DAYS = (2, 4, 8)
SCHEMA_VERSION = 2

# Hierarquia obrigatória de atendimento.
PRIORITY = ("uti", "emergencia", "admissao", "enfermaria")
# Mínimo por sessão. Admissão e Enfermaria não têm teto: cumpre-se tudo o que está disponível.
QUOTAS = {"uti": 3, "emergencia": 2}
# A UTI exige esta quantidade de acertos, em datas diferentes, para liberar o caso.
UTI_RECOVERIES = 2
UTI_RECOVERY_INTERVAL = 2
# Sem atividade por este tempo (ou mudando o dia), começa uma nova sessão.
SESSION_IDLE = timedelta(hours=2)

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
    """Migração aditiva: cria colunas/tabelas e classifica o que já existia."""
    now = now or utc_now()
    c = connect()
    c.isolation_level = None
    try:
        first_time = c.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION
        # Cópia de segurança antes de alterar um banco que já tem histórico.
        if first_time and c.execute("SELECT 1 FROM progress LIMIT 1").fetchone():
            backup_path = DB_PATH.with_name(DB_PATH.name + f".pre-v{SCHEMA_VERSION}.bak")
            if not backup_path.exists():
                backup = sqlite3.connect(backup_path)
                c.backup(backup)
                backup.close()

        c.execute("BEGIN IMMEDIATE")
        try:
            for table, name, definition in (
                ("progress", "review_stage", "INTEGER NOT NULL DEFAULT 0"),
                ("progress", "first_correct_at", "TEXT"),
                ("progress", "discharged_at", "TEXT"),
                ("progress", "sector_errors", "INTEGER NOT NULL DEFAULT 0"),
                ("progress", "uti_correct", "INTEGER NOT NULL DEFAULT 0"),
                ("progress", "first_interval", "INTEGER NOT NULL DEFAULT 1"),
                ("progress", "awaiting_admission", "INTEGER NOT NULL DEFAULT 0"),
                ("answer_log", "sector", "TEXT"),
                ("answer_log", "destination", "TEXT"),
            ):
                if name not in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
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
            c.execute("""
                CREATE TABLE IF NOT EXISTS study_session (
                    telegram_id INTEGER PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    last_activity_at TEXT NOT NULL,
                    after_answer_id INTEGER NOT NULL
                )""")
            _schedule_legacy_cases(c, now)
            c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    finally:
        c.close()

def _schedule_legacy_cases(c, now):
    """Encaixa no novo fluxo casos gravados pela versão anterior.

    Todo caso fora da alta gravado por esta versão tem data; sem data, veio da
    anterior (inclusive se ela voltou a rodar após um rollback). Roda a cada início.
    """
    rows = c.execute("""
        SELECT p.telegram_id, p.question_id, p.sector, p.last_result,
            (SELECT MAX(a.answered_at) FROM answer_log a WHERE a.telegram_id=p.telegram_id
                AND a.question_id=p.question_id) AS last_answer
        FROM progress p WHERE p.attempts>0 AND p.sector!='alta' AND p.next_review IS NULL
    """).fetchall()
    for r in rows:
        moment = (datetime.fromisoformat(r["last_answer"]).replace(tzinfo=timezone.utc)
                  if r["last_answer"] else now)
        # Na regra antiga a UTI era um único erro: no novo fluxo isso é Enfermaria.
        sector = "enfermaria" if r["sector"] == "uti" else r["sector"]
        first_correct = moment.isoformat() if sector == "enfermaria" and r["last_result"] == "correct" else None
        c.execute("""UPDATE progress SET sector=?, sector_errors=0, review_stage=0, uti_correct=0,
                     first_correct_at=?, next_review=? WHERE telegram_id=? AND question_id=?""",
                  (sector, first_correct, (local_date(moment) + timedelta(days=1)).isoformat(),
                   r["telegram_id"], r["question_id"]))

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

def _touch_session(c, telegram_id, now):
    """Retorna o id da última resposta anterior à sessão atual, abrindo outra se preciso."""
    row = c.execute("SELECT * FROM study_session WHERE telegram_id=?", (telegram_id,)).fetchone()
    if row:
        last = datetime.fromisoformat(row["last_activity_at"])
        if now - last <= SESSION_IDLE and local_date(now) == local_date(last):
            c.execute("UPDATE study_session SET last_activity_at=? WHERE telegram_id=?",
                      (max(now, last).isoformat(), telegram_id))
            return row["after_answer_id"]
    after = c.execute("SELECT COALESCE(MAX(id),0) FROM answer_log").fetchone()[0]
    c.execute("""INSERT OR REPLACE INTO study_session(telegram_id, started_at, last_activity_at, after_answer_id)
                 VALUES (?, ?, ?, ?)""", (telegram_id, now.isoformat(), now.isoformat(), after))
    return after

def _eligible(c, telegram_id, sector, today):
    """Casos que o estudante pode atender hoje no setor, como (id, data programada)."""
    if sector == "admissao":
        sql = """SELECT q.id, CASE WHEN p.question_id IS NULL THEN '1' ELSE '0' END FROM questions q
                 LEFT JOIN progress p ON p.question_id=q.id AND p.telegram_id=? AND p.attempts>0
                 WHERE q.active=1 AND (p.question_id IS NULL OR p.sector='admissao')"""
        args = (telegram_id,)
    elif sector == "alta":
        sql = """SELECT q.id, '' FROM questions q JOIN progress p ON p.question_id=q.id
                 WHERE p.telegram_id=? AND p.sector='alta' AND q.active=1"""
        args = (telegram_id,)
    else:
        sql = """SELECT q.id, p.next_review FROM questions q JOIN progress p ON p.question_id=q.id
                 WHERE p.telegram_id=? AND p.sector=? AND p.attempts>0 AND q.active=1 AND p.next_review<=?
                     AND p.awaiting_admission=0"""
        args = (telegram_id, sector, today.isoformat())
    return [(r[0], r[1]) for r in c.execute(sql, args)]

def _release_waiting(c, telegram_id):
    """Libera a Emergência vinda da Admissão quando não há mais casos a admitir."""
    if not _eligible(c, telegram_id, "admissao", None):
        c.execute("UPDATE progress SET awaiting_admission=0 WHERE telegram_id=? AND awaiting_admission=1",
                  (telegram_id,))

def _overview(c, telegram_id, now):
    today = local_date(now)
    after = _touch_session(c, telegram_id, now)
    _release_waiting(c, telegram_id)
    pending = {s: len(_eligible(c, telegram_id, s, today)) for s in PRIORITY}
    attended = {s: c.execute("""SELECT COUNT(DISTINCT question_id) FROM answer_log
                                WHERE telegram_id=? AND sector=? AND id>?""",
                             (telegram_id, s, after)).fetchone()[0] for s in PRIORITY}
    # Quantos atendimentos ainda faltam em cada setor para liberar o seguinte.
    remaining = {s: max(0, min(QUOTAS[s] - attended[s], pending[s])) if s in QUOTAS else pending[s]
                 for s in PRIORITY}
    recommended = (
        next((s for s in PRIORITY if remaining[s]), None)
        or next((s for s in PRIORITY if pending[s]), None)
    )
    waiting = c.execute("""SELECT COUNT(*) FROM progress p JOIN questions q ON q.id=p.question_id
                           WHERE p.telegram_id=? AND p.awaiting_admission=1 AND q.active=1""",
                        (telegram_id,)).fetchone()[0]
    return {"pending": pending, "attended": attended, "remaining": remaining,
            "recommended": recommended, "waiting": waiting}

def _blocker(overview, sector):
    """Setor prioritário que ainda impede o acesso a `sector` (ou None)."""
    if sector not in PRIORITY:
        return None  # Sala de Alta é prática opcional e não libera nenhum setor.
    for higher in PRIORITY[:PRIORITY.index(sector)]:
        if overview["remaining"][higher]:
            return higher
    return None

def get_overview(telegram_id, now=None):
    with connect() as c:
        c.execute("BEGIN IMMEDIATE")
        return _overview(c, telegram_id, now or utc_now())

def get_blocker(telegram_id, sector, now=None):
    return _blocker(get_overview(telegram_id, now), sector)

def get_question_for_sector(telegram_id, sector, exclude_id=None, now=None):
    """Sorteia um caso entre os de maior prioridade (data mais antiga) do setor.

    O sorteio a cada atendimento é o embaralhamento: nada de ordem fica salvo.
    `exclude_id` evita repetir o último caso exibido quando há outra opção.
    """
    with connect() as c:
        cases = _eligible(c, telegram_id, sector, local_date(now or utc_now()))
    cases = [case for case in cases if case[0] != exclude_id] or cases
    if not cases:
        return None
    oldest = min(date_ for _, date_ in cases)
    return get_question(random.choice([qid for qid, date_ in cases if date_ == oldest]))

def get_progress(telegram_id, question_id):
    with connect() as c:
        row = c.execute("SELECT * FROM progress WHERE telegram_id=? AND question_id=?",
                        (telegram_id, question_id)).fetchone()
    return dict(row) if row else None

def record_answer(telegram_id, question_id, chosen_index, correct, now=None, attempt=None):
    """Registra uma tentativa e aplica a progressão do caso.

    `attempt` é o número de tentativas que o caso tinha quando foi exibido; se não
    bater, o botão é antigo. "kind" do retorno: "stale", "blocked" e "not_due"
    (nada é gravado), "retry" (1º erro na Admissão), "first_correct" (inicia o
    ciclo), "review", "discharge", "maintenance" (caso já em alta), "recovery"
    (1º acerto na UTI), "recovered" (saiu da UTI), "wrong" (segue na UTI),
    "escalated" (subiu de prioridade) ou "relapse" (saiu da alta).
    """
    now = now or utc_now()
    today = local_date(now)
    with connect() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""INSERT OR IGNORE INTO progress(telegram_id, question_id) VALUES (?, ?)""",
                  (telegram_id, question_id))
        p = dict(c.execute("SELECT * FROM progress WHERE telegram_id=? AND question_id=?",
                           (telegram_id, question_id)).fetchone())
        origin = p["sector"] if p["attempts"] else "admissao"
        overview = _overview(c, telegram_id, now)
        # A liberação feita pelo resumo acima precisa valer para este caso.
        p["awaiting_admission"] = c.execute(
            "SELECT awaiting_admission FROM progress WHERE telegram_id=? AND question_id=?",
            (telegram_id, question_id)).fetchone()[0]
        refusal = None
        # Botão antigo, antes da data ou fora da ordem: nada conta, nem XP nem erro.
        if attempt is not None and attempt != p["attempts"]:
            refusal = {"kind": "stale"}
        elif origin not in ("admissao", "alta") and p["next_review"] > today.isoformat():
            refusal = {"kind": "not_due", "next_review": p["next_review"]}
        elif p["awaiting_admission"]:
            refusal = {"kind": "blocked", "blocker": "admissao"}
        elif _blocker(overview, origin):
            refusal = {"kind": "blocked", "blocker": _blocker(overview, origin)}
        if refusal:
            if not p["attempts"]:
                c.execute("DELETE FROM progress WHERE telegram_id=? AND question_id=?",
                          (telegram_id, question_id))
            return {"sector": origin, "xp": 0, **refusal}

        first_attempt = p["attempts"] == 0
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

        def after_days(days):
            return (today + timedelta(days=days)).isoformat()

        def move(sector):
            # Cada entrada em um setor começa uma contagem nova.
            p.update(sector=sector, sector_errors=0, uti_correct=0, review_stage=0, first_correct_at=None,
                     first_interval=REVIEW_DAYS[0], awaiting_admission=0)

        def start_cycle(first_interval=REVIEW_DAYS[0]):
            move("enfermaria")
            p.update(first_correct_at=now.isoformat(), first_interval=first_interval,
                     next_review=after_days(first_interval))

        def escalate(sector):
            move(sector)
            p["next_review"] = after_days(1)

        in_cycle = origin == "enfermaria" and p["first_correct_at"] is not None
        xp = 10 if correct else 0
        if origin == "admissao":
            if correct:
                kind = "first_correct"
                start_cycle(FIRST_TRY_REVIEW_DAYS[0] if first_attempt else REVIEW_DAYS[0])
            elif first_attempt:
                kind = "retry"
                p.update(sector="admissao", sector_errors=1, next_review=today.isoformat())
            else:
                # Disponível no mesmo dia, assim que a Admissão acabar.
                kind = "escalated"
                move("emergencia")
                p.update(next_review=today.isoformat(), awaiting_admission=1)
        elif origin == "alta":
            if correct:
                kind, xp = "maintenance", 0
            else:
                kind = "relapse"
                log_review(0)  # etapa 0: fora do ciclo
                escalate("enfermaria")
                p["discharged_at"] = None
        elif not correct:
            if origin == "enfermaria":
                if in_cycle:
                    log_review(p["review_stage"] + 1)
                kind = "escalated"
                escalate("emergencia")
            elif origin == "emergencia":
                kind = "escalated"
                escalate("uti")
            else:
                kind = "wrong"
                p["sector_errors"] += 1
                p.update(uti_correct=0, next_review=after_days(1))
        elif origin == "uti":
            p["uti_correct"] += 1
            if p["uti_correct"] >= UTI_RECOVERIES:
                # Sai da UTI; para a alta, as revisões começam do zero.
                kind = "recovered"
                start_cycle()
            else:
                kind = "recovery"
                p["next_review"] = after_days(UTI_RECOVERY_INTERVAL)
        elif in_cycle:
            stage = p["review_stage"] + 1
            p["review_stage"] = stage
            if stage >= len(REVIEW_DAYS):
                kind = "discharge"
                p.update(sector="alta", sector_errors=0, next_review=None, discharged_at=now.isoformat())
            else:
                kind = "review"
                first = local_date(datetime.fromisoformat(p["first_correct_at"]))
                plan = FIRST_TRY_REVIEW_DAYS if p["first_interval"] == FIRST_TRY_REVIEW_DAYS[0] else REVIEW_DAYS
                # Revisão atrasada mantém o intervalo até a próxima etapa.
                p["next_review"] = max(
                    first + timedelta(days=plan[stage]),
                    today + timedelta(days=plan[stage] - plan[stage - 1]),
                ).isoformat()
            log_review(stage, discharged=kind == "discharge")
        else:  # acerto na Emergência, ou na Enfermaria sem ciclo aberto
            kind = "first_correct"
            start_cycle()

        c.execute("""INSERT INTO answer_log(telegram_id, question_id, chosen_index, is_correct, answered_at,
                     sector, destination) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                  (telegram_id, question_id, chosen_index, int(correct),
                   now.strftime("%Y-%m-%d %H:%M:%S"), origin, p["sector"]))
        c.execute("""UPDATE progress SET attempts=:attempts, wrong=:wrong, correct=:correct,
                     consecutive_correct=:consecutive_correct, last_result=:last_result, sector=:sector,
                     next_review=:next_review, review_stage=:review_stage, sector_errors=:sector_errors,
                     uti_correct=:uti_correct, first_correct_at=:first_correct_at, discharged_at=:discharged_at,
                     first_interval=:first_interval, awaiting_admission=:awaiting_admission
                     WHERE telegram_id=:telegram_id AND question_id=:question_id""", p)
        c.execute("UPDATE users SET xp=xp+? WHERE telegram_id=?", (xp, telegram_id))
        _release_waiting(c, telegram_id)
        waiting = c.execute("SELECT awaiting_admission FROM progress WHERE telegram_id=? AND question_id=?",
                            (telegram_id, question_id)).fetchone()[0]
    return {"kind": kind, "sector": p["sector"], "xp": xp, "next_review": p["next_review"],
            "review_stage": p["review_stage"], "sector_errors": p["sector_errors"],
            "uti_correct": p["uti_correct"], "waiting": bool(waiting)}

def next_review_date(telegram_id, sector):
    with connect() as c:
        return c.execute("""SELECT MIN(p.next_review) FROM progress p JOIN questions q ON q.id=p.question_id
                            WHERE p.telegram_id=? AND p.sector=? AND q.active=1 AND p.awaiting_admission=0""",
                         (telegram_id, sector)).fetchone()[0]

def get_schedule(telegram_id, now=None):
    """Atendimentos futuros, agrupados por data e setor."""
    with connect() as c:
        return [dict(r) for r in c.execute("""
            SELECT p.next_review, p.sector, COUNT(*) total FROM progress p JOIN questions q ON q.id=p.question_id
            WHERE p.telegram_id=? AND p.sector!='alta' AND q.active=1 AND p.next_review>?
            GROUP BY p.next_review, p.sector ORDER BY p.next_review, p.sector
        """, (telegram_id, local_date(now or utc_now()).isoformat()))]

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
        sectors = {name: 0 for name in ("uti", "emergencia", "enfermaria", "alta")}
        for r in c.execute("""SELECT sector, COUNT(*) total FROM progress
                              WHERE telegram_id=? AND attempts>0 GROUP BY sector""", (telegram_id,)):
            sectors[r["sector"]] = r["total"]
        sectors["admissao"] = len(_eligible(c, telegram_id, "admissao", None))
        pending = [dict(r) for r in c.execute("""
            SELECT q.id, q.subject, p.sector, p.next_review, p.review_stage, p.first_correct_at,
                p.sector_errors, p.uti_correct, p.awaiting_admission
            FROM progress p JOIN questions q ON q.id=p.question_id
            WHERE p.telegram_id=? AND p.sector!='alta' AND p.attempts>0 AND q.active=1 AND p.next_review<=?
            ORDER BY CASE p.sector WHEN 'uti' THEN 0 WHEN 'emergencia' THEN 1 WHEN 'admissao' THEN 2 ELSE 3 END,
                p.next_review, q.id
        """, (telegram_id, today))]
        discharges = [dict(r) for r in c.execute("""
            SELECT q.id, p.discharged_at FROM progress p JOIN questions q ON q.id=p.question_id
            WHERE p.telegram_id=? AND p.sector='alta' ORDER BY p.discharged_at DESC, q.id
        """, (telegram_id,))]
        history = [dict(r) for r in c.execute("""
            SELECT question_id, sector, destination, is_correct, answered_at FROM answer_log
            WHERE telegram_id=? ORDER BY id DESC LIMIT 10
        """, (telegram_id,))]
        errors_by_sector = {r["sector"]: r["total"] for r in c.execute("""
            SELECT sector, COUNT(*) total FROM answer_log WHERE telegram_id=? AND is_correct=0 GROUP BY sector
        """, (telegram_id,))}
    return {
        "xp": user["xp"] if user else 0,
        "answered": sum(s["answered"] for s in subjects),
        "correct": sum(s["correct"] for s in subjects),
        "wrong": sum(s["wrong"] for s in subjects),
        "subjects": subjects,
        "sectors": sectors,
        "pending": pending,
        "discharges": discharges,
        "history": history,
        "errors_by_sector": errors_by_sector,
    }
