import os
import logging
from datetime import date, datetime
from html import escape
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, ContextTypes
)
from database import (
    DB_PATH, PRIORITY, QUOTAS, REVIEW_DAYS, UTI_RECOVERIES, init_db, get_or_create_user,
    get_overview, get_blocker, get_stats, get_schedule, get_question_for_sector, record_answer,
    get_question, get_progress, get_review_history, next_review_date, local_date
)
from seed import seed_questions

logging.basicConfig(level=logging.INFO)
# O httpx registra a URL de cada chamada, que contém o token do bot.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
LETTERS = ["A", "B", "C", "D", "E"]
SECTORS = {
    "uti": "🫀 UTI",
    "emergencia": "🚨 Emergência",
    "admissao": "🏥 Admissão",
    "enfermaria": "🩺 Enfermaria",
    "alta": "🏆 Sala de Alta",
}
SECTOR_INFO = {
    "uti": f"sai com {UTI_RECOVERIES} acertos em datas diferentes",
    "emergencia": "2 erros na Admissão ou 1 erro na Enfermaria",
    "admissao": "questões inéditas, com até duas tentativas",
    "enfermaria": "revisões programadas",
    "alta": f"{len(REVIEW_DAYS)} revisões corretas em datas diferentes, após o acerto inicial",
}

# Pistas por enunciado: orientam o raciocínio sem citar a alternativa correta.
HINTS = {
    "Durante a ventilação mecânica invasiva, a pressão de platô é obtida preferencialmente por meio de:":
        "Pense na diferença entre mecânica estática e dinâmica: além das propriedades elásticas, que fatores podem interferir em uma medida?",
    "Em um paciente hospitalizado, qual achado deve levar à interrupção imediata da mobilização e reavaliação clínica?":
        "Pense nos critérios de segurança: como distinguir uma adaptação fisiológica esperada de um sinal de que o organismo não está tolerando a atividade?",
    "Na avaliação da mecânica respiratória em ventilação controlada, a driving pressure é calculada por:":
        "Pense na diferença entre os componentes elástico e resistivo da ventilação, e no que significa medir uma variação a partir de uma linha de base.",
}
DEFAULT_HINT = "Releia o enunciado, identifique o conceito central da pergunta e avalie se cada alternativa responde exatamente a ele."

# Substitui justificativas já gravadas no banco que entregam parte da resposta.
DISTRACTOR_OVERRIDES = {
    ("Na avaliação da mecânica respiratória em ventilação controlada, a driving pressure é calculada por:", 2):
        "Partir da PEEP e subtrair a pressão de pico resulta em valor negativo, que não representa uma pressão de distensão. Além disso, a pressão de pico sofre influência da resistência das vias aéreas.",
}

def question_body(q):
    return (
        f"📋 Caso nº {q['id']} • {q['subject']} • {q['difficulty']}\n\n"
        f"{q['statement']}\n\n" +
        "\n".join(f"{LETTERS[i]}) {opt}" for i, opt in enumerate(q["options"]))
    )

def format_date(value):
    """Aceita data (AAAA-MM-DD) ou instante ISO; mostra no calendário local."""
    day = local_date(datetime.fromisoformat(value)) if "T" in value else date.fromisoformat(value)
    return day.strftime("%d/%m/%Y")

def percent(correct, wrong):
    total = correct + wrong
    return f"{100 * correct / total:.0f}%" if total else "—"

def button(text, data):
    return InlineKeyboardButton(text, callback_data=data)

def home_keyboard():
    return InlineKeyboardMarkup([[button("🏥 Central de Triagem", "home")]])

def triage(user_id, name):
    """Texto e botões da Central de Triagem, a tela principal."""
    o = get_overview(user_id)
    s = get_stats(user_id)
    recommended = o["recommended"]
    lines = [
        "🏥 <b>HOSPITAL DAS QUESTÕES</b>", "<b>CENTRAL DE TRIAGEM</b>", "",
        f"Olá, {escape(name)}. Bom plantão.", "",
        f"🎯 <b>Prioridade agora: {SECTORS[recommended]}</b>" if recommended
        else "🎯 <b>Nenhum atendimento pendente hoje.</b>",
    ]
    if recommended and o["remaining"][recommended]:
        lines.append(f"Atendimentos obrigatórios neste setor: {o['remaining'][recommended]}")
    lines += ["", "<b>Casos pendentes</b>"]
    lines += [f"{SECTORS[key]}: {o['pending'][key]}" for key in PRIORITY]
    if o["waiting"]:
        lines.append(f"⏳ Emergência aguardando o fim da Admissão: {o['waiting']}")
    lines += [
        "",
        f"⭐ XP: {s['xp']}",
        f"📋 Questões respondidas: {s['answered']}",
        f"🎯 Aproveitamento: {percent(s['correct'], s['wrong'])}",
    ]
    rows = [[button(f"▶️ Atender: {SECTORS[recommended]}", "next")]] if recommended else []
    rows += [
        [button("📊 Meu Prontuário", "stats")],
        [button("🏥 Consultar Setores", "sectors")],
        [button("📅 Minha Programação", "schedule")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)

def sectors_screen(user_id):
    o = get_overview(user_id)
    s = get_stats(user_id)
    lines = ["🏥 <b>SETORES DO HOSPITAL</b>", ""]
    rows = []
    for key, title in SECTORS.items():
        locked = get_blocker(user_id, key)
        count = (f"{s['sectors'][key]} em alta" if key == "alta"
                 else f"{o['pending'][key]} pendente(s), {s['sectors'][key]} no setor")
        lines.append(f"{'🔒 ' if locked else ''}<b>{title}</b>: {count}\n<i>{SECTOR_INFO[key]}</i>")
        rows.append([button(f"{'🔒 ' if locked else ''}{title}", f"sector:{key}")])
    rows.append([button("🏥 Central de Triagem", "home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)

def schedule_text(user_id):
    o = get_overview(user_id)
    lines = ["📅 <b>MINHA PROGRAMAÇÃO</b>", "", "<b>Sessão atual (ordem obrigatória)</b>"]
    for key in PRIORITY:
        done, left = o["attended"][key], o["remaining"][key]
        if left:
            status = f"{done} de {done + left} atendido(s)"
        elif done:
            status = f"✅ cumprido ({done} atendido(s))"
        else:
            status = "sem pendências"
        lines.append(f"{'🔒 ' if get_blocker(user_id, key) and left else ''}{SECTORS[key]}: {status}")
    if o["waiting"]:
        lines.append(f"⏳ {o['waiting']} caso(s) da Emergência entram ao concluir a Admissão.")
    lines += ["", "<b>Próximas datas</b>"]
    upcoming = get_schedule(user_id)
    lines += [
        f"• {format_date(item['next_review'])}: {SECTORS[item['sector']]}, {item['total']} caso(s)"
        for item in upcoming[:12]
    ] or ["Nada agendado."]
    return "\n".join(lines)

def case_status(item):
    """Situação de um caso no seu setor, sem revelar respostas."""
    if item["sector"] == "admissao":
        return "2ª tentativa"
    if item["sector"] == "uti":
        return f"recuperação {item['uti_correct']}/{UTI_RECOVERIES}"
    if item["sector"] == "emergencia":
        return "aguardando a Admissão" if item["awaiting_admission"] else "atendimento prioritário"
    if item["first_correct_at"]:
        return f"revisão {item['review_stage'] + 1}/{len(REVIEW_DAYS)}"
    return "retomar consolidação"

def record_text(user_id):
    """Texto (HTML) do prontuário, usado pelo botão e por /prontuario."""
    s = get_stats(user_id)
    lines = [
        "📊 <b>MEU PRONTUÁRIO</b>", "",
        f"⭐ XP total: {s['xp']}",
        f"📋 Questões respondidas: {s['answered']}",
        f"✅ Acertos: {s['correct']}",
        f"❌ Erros: {s['wrong']}",
        f"🎯 Aproveitamento: {percent(s['correct'], s['wrong'])}",
        "", "<b>Por disciplina</b>",
    ]
    lines += [
        f"• {escape(d['subject'])}: {d['answered']} questão(ões), {d['correct']} acerto(s), "
        f"{d['wrong']} erro(s), {percent(d['correct'], d['wrong'])}"
        for d in s["subjects"]
    ] or ["Nenhuma questão respondida ainda."]
    lines += ["", "<b>Casos por setor</b>"]
    lines += [f"{title}: {s['sectors'][key]}" for key, title in SECTORS.items()]
    lines += ["", f"<b>Revisões pendentes: {len(s['pending'])}</b>"]
    lines += [
        f"• Caso nº {item['id']} • {SECTORS[item['sector']]} • {case_status(item)}"
        for item in s["pending"][:10]
    ]
    if len(s["pending"]) > 10:
        lines.append(f"… e mais {len(s['pending']) - 10}.")
    if s["errors_by_sector"]:
        lines += ["", "<b>Erros por setor de origem</b>"]
        lines += [f"{title}: {s['errors_by_sector'][key]}" for key, title in SECTORS.items()
                  if key in s["errors_by_sector"]]
        if None in s["errors_by_sector"]:
            lines.append(f"Antes deste registro: {s['errors_by_sector'][None]}")
    if s["history"]:
        lines += ["", "<b>Últimas tentativas</b>"]
        for item in s["history"]:
            moment = datetime.fromisoformat(item["answered_at"] + "+00:00").isoformat()
            where = f" • {SECTORS[item['sector']]}" if item["sector"] else ""
            if item["destination"] and item["destination"] != item["sector"]:
                where += f" para {SECTORS[item['destination']]}"
            lines.append(f"• {format_date(moment)} • Caso nº {item['question_id']}{where} • "
                         f"{'✅' if item['is_correct'] else '❌'}")
    if s["discharges"]:
        lines += ["", "<b>Altas</b>"]
        for item in s["discharges"][:10]:
            when = format_date(item["discharged_at"]) if item["discharged_at"] else "pela regra anterior"
            lines.append(f"• Caso nº {item['id']}: {when}")
        if len(s["discharges"]) > 10:
            lines.append(f"… e mais {len(s['discharges']) - 10}.")
    return "\n".join(lines)

def case_header(user_id, question_id):
    """Situação do caso antes de responder (revisão, UTI ou alta)."""
    p = get_progress(user_id, question_id)
    if not p:
        return ""
    if p["sector"] != "alta":
        status = case_status(p)
        return f"🔁 {status[0].upper()}{status[1:]}\n"
    if not p["discharged_at"]:
        return "🏆 Alta concedida pela regra anterior\n"
    dates = [format_date(r["review_date"]) for r in get_review_history(user_id, question_id) if r["is_correct"]]
    return (f"🏆 Alta em {format_date(p['discharged_at'])}\n"
            f"Revisões corretas: {', '.join(dates[-len(REVIEW_DAYS):])}\n")

def blocked_screen(sector, blocker):
    return (
        f"🔒 <b>{SECTORS[sector]} ainda não está liberado.</b>\n\n"
        f"Cumpra antes o atendimento prioritário: <b>{SECTORS[blocker]}</b>.",
        InlineKeyboardMarkup([
            [button(f"▶️ Atender: {SECTORS[blocker]}", f"sector:{blocker}")],
            [button("🏥 Central de Triagem", "home")],
        ]),
    )

async def edit(query, text, markup):
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)

async def send_triage(update):
    user = update.effective_user
    get_or_create_user(user.id, user.first_name or "Estudante")
    text, markup = triage(user.id, user.first_name or "Estudante")
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_triage(update)

async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_triage(update)

def option_rows(q, attempts):
    # O número de tentativas vai no botão para que um toque repetido não conte duas vezes.
    return [[button(f"{LETTERS[i]}) {option[:55]}", f"answer:{q['id']}:{i}:{attempts}")]
            for i, option in enumerate(q["options"])]

async def show_question(query, user_id, sector, context):
    blocker = get_blocker(user_id, sector)
    if blocker:
        await edit(query, *blocked_screen(sector, blocker))
        return
    q = get_question_for_sector(user_id, sector, context.user_data.get("last_question"))
    if not q:
        upcoming = next_review_date(user_id, sector) if sector not in ("admissao", "alta") else None
        detail = f"\nPróximo atendimento: {format_date(upcoming)}." if upcoming else ""
        overview = get_overview(user_id)
        if sector == "emergencia" and overview["waiting"]:
            detail += f"\n{overview['waiting']} caso(s) aguardam a conclusão da Admissão."
        rows = []
        if overview["recommended"]:
            rows.append([button("▶️ Seguir para a prioridade", "next")])
        rows.append([button("🏥 Central de Triagem", "home")])
        await edit(query, f"{SECTORS[sector]}\n\nSem casos disponíveis neste setor agora.{detail}",
                   InlineKeyboardMarkup(rows))
        return
    context.user_data["last_question"] = q["id"]
    progress = get_progress(user_id, q["id"])
    text = (
        f"<b>{SECTORS[sector]}</b>\n"
        f"{case_header(user_id, q['id'])}"
        f"{escape(question_body(q))}"
        "\n\n🩺 Qual é sua conduta?"
    )
    rows = option_rows(q, progress["attempts"] if progress else 0)
    rows.append([button("🏥 Central de Triagem", "home")])
    await edit(query, text, InlineKeyboardMarkup(rows))

def destination(result):
    """Para onde o caso foi e quando volta."""
    kind = result["kind"]
    lines = [f"🗂️ Destino do caso: <b>{SECTORS[result['sector']]}</b>"]
    if kind == "discharge":
        lines.append(f"🎓 {len(REVIEW_DAYS)} revisões corretas em datas diferentes: <b>alta concedida hoje.</b>")
    elif kind == "maintenance":
        lines.append("🏆 Caso já em alta (prática sem XP).")
    else:
        if result["waiting"]:
            lines.append("⏳ Será liberado quando você concluir os casos da Admissão.")
            return "\n".join(lines)
        if kind == "review":
            lines.append(f"📅 Revisão {result['review_stage']} de {len(REVIEW_DAYS)} registrada.")
        elif kind == "recovered":
            lines.append(f"✅ Recuperação concluída: {UTI_RECOVERIES} acertos em datas diferentes. "
                         f"Para a alta ainda faltam {len(REVIEW_DAYS)} revisões.")
        elif kind == "recovery":
            lines.append(f"🫀 Recuperação {result['uti_correct']} de {UTI_RECOVERIES}.")
        elif kind == "escalated":
            lines.append("⚠️ O caso subiu de prioridade.")
        if date.fromisoformat(result["next_review"]) <= local_date(datetime.now().astimezone()):
            lines.append("📅 Já disponível para atendimento.")
        else:
            lines.append(f"📅 Volta em {format_date(result['next_review'])}")
    return "\n".join(lines)

async def answer_case(query, user_id, qid, answer, attempt):
    q = get_question(qid)
    if not q or not 0 <= answer < len(q["options"]):
        await edit(query, "Este caso não está disponível.", home_keyboard())
        return

    correct = answer == q["correct_index"]
    if attempt is None:
        # Botão da versão anterior: não pode valer como segunda tentativa.
        progress = get_progress(user_id, qid)
        if progress and progress["sector"] == "admissao":
            attempt = -1
    result = record_answer(user_id, qid, answer, correct, attempt=attempt)
    if result["kind"] == "stale":
        await edit(query, "⏳ Esta mensagem é antiga. A resposta não foi registrada.", InlineKeyboardMarkup([
            [button("➡️ Continuar", "next")],
            [button("🏥 Central de Triagem", "home")],
        ]))
        return
    if result["kind"] == "not_due":
        await edit(query,
                   f"⏳ O caso nº {qid} está programado para {format_date(result['next_review'])}.\n"
                   "Esta resposta não foi registrada.", home_keyboard())
        return
    if result["kind"] == "blocked":
        await edit(query, *blocked_screen(result["sector"], result["blocker"]))
        return

    if correct:
        message = (
            "✅ <b>CONDUTA CORRETA!</b>\n\n"
            f"Resposta correta: <b>{LETTERS[answer]}) {escape(q['options'][answer])}</b>\n\n"
            f"📚 <b>Explicação:</b>\n{escape(q['explanation'])}\n\n"
            f"⭐ +{result['xp']} XP\n"
            f"{destination(result)}"
        )
    else:
        # Nunca incluir aqui o gabarito nem q["explanation"].
        reason = DISTRACTOR_OVERRIDES.get((q["statement"], answer), q["distractor_explanations"][answer])
        message = (
            "🚨 <b>CONDUTA INCORRETA</b>\n\n"
            f"{escape(question_body(q))}\n\n"
            f"🔎 <b>Por que a alternativa {LETTERS[answer]} não é adequada?</b>\n{escape(reason)}\n\n"
            f"💡 <b>Pista:</b>\n{escape(HINTS.get(q['statement'], DEFAULT_HINT))}\n\n"
        )
        if result["kind"] == "retry":
            attempts = get_progress(user_id, qid)["attempts"]
            await edit(query, message + "🔁 <b>Você tem uma segunda tentativa neste caso:</b>",
                       InlineKeyboardMarkup(option_rows(q, attempts)
                                            + [[button("🏥 Central de Triagem", "home")]]))
            return
        message += destination(result)
    await edit(query, message, InlineKeyboardMarkup([
        [button("➡️ Próximo caso", "next")],
        [button("🏥 Central de Triagem", "home")],
    ]))

async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    name = query.from_user.first_name or "Estudante"
    data = query.data
    get_or_create_user(user_id, name)

    if data == "home":
        await edit(query, *triage(user_id, name))
    elif data == "stats":
        await edit(query, record_text(user_id), home_keyboard())
    elif data == "sectors":
        await edit(query, *sectors_screen(user_id))
    elif data == "schedule":
        await edit(query, schedule_text(user_id), home_keyboard())
    elif data == "next" or data.startswith("next:"):
        # "next:..." vem de mensagens enviadas pela versão anterior.
        recommended = get_overview(user_id)["recommended"]
        if recommended:
            await show_question(query, user_id, recommended, context)
        else:
            await edit(query, *triage(user_id, name))
    elif data.startswith("sector:") and data.split(":", 1)[1] in SECTORS:
        await show_question(query, user_id, data.split(":", 1)[1], context)
    elif data.startswith("answer:"):
        _, qid, answer, *attempt = data.split(":")
        await answer_case(query, user_id, int(qid), int(answer), int(attempt[0]) if attempt else None)

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start ou /menu — Central de Triagem\n/prontuario — ver desempenho\n\n"
        "MVP: banco inicial demonstrativo. Questões reais e referências serão adicionadas e revisadas antes do uso para estudo."
    )

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    get_or_create_user(user.id, user.first_name or "Estudante")
    await update.message.reply_text(record_text(user.id), parse_mode="HTML", reply_markup=home_keyboard())

def register_handlers(app):
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("prontuario", stats_command))
    app.add_handler(CallbackQueryHandler(callbacks))

def run():
    if not TOKEN:
        raise RuntimeError("Defina a variável TELEGRAM_BOT_TOKEN com o token do BotFather.")
    if os.getenv("RAILWAY_ENVIRONMENT_ID") and not os.getenv("RAILWAY_VOLUME_MOUNT_PATH"):
        log.warning("SEM VOLUME PERSISTENTE: o banco SQLite será apagado na próxima implantação.")
    init_db()
    seed_questions()
    log.info("Banco SQLite: %s (volume: %s)", DB_PATH, os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "nenhum")
    app = Application.builder().token(TOKEN).build()
    register_handlers(app)
    log.info("Hospital das Questões iniciado.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    run()
