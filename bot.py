import os
import logging
from datetime import date, datetime
from html import escape
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, ContextTypes
)
from database import (
    REVIEW_DAYS, init_db, get_or_create_user, get_stats, get_question_for_sector, record_answer,
    get_question, get_progress, get_review_history, next_review_date, local_date
)
from seed import seed_questions

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
LETTERS = ["A", "B", "C", "D", "E"]
SECTORS = {
    "emergencia": ("🚨 Emergência", "Questões inéditas, erros frequentes e casos prioritários."),
    "uti": ("🫀 UTI", "Questões difíceis e conteúdos que exigem atenção."),
    "enfermaria": ("🩺 Enfermaria", "Questões em consolidação e revisões programadas."),
    "alta": ("🏆 Sala de Alta", "Questões dominadas em três revisões de datas diferentes.")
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
    lines += [f"{SECTORS[key][0]}: {total}" for key, total in s["sectors"].items()]
    lines.append(f"🆕 Ainda não atendidos: {s['new']}")
    lines += ["", f"<b>Revisões pendentes: {len(s['pending'])}</b>"]
    for item in s["pending"][:10]:
        lines.append(
            f"• Caso nº {item['id']} • {escape(item['subject'])} • revisão "
            f"{item['review_stage'] + 1}/{len(REVIEW_DAYS)} (desde {format_date(item['next_review'])})"
        )
    if len(s["pending"]) > 10:
        lines.append(f"… e mais {len(s['pending']) - 10}.")
    if not s["pending"] and s["next_review"]:
        lines.append(f"Próxima revisão: {format_date(s['next_review'])}")
    if s["discharges"]:
        lines += ["", "<b>Altas</b>"]
        for item in s["discharges"][:10]:
            when = format_date(item["discharged_at"]) if item["discharged_at"] else "pela regra anterior"
            lines.append(f"• Caso nº {item['id']}: {when}")
        if len(s["discharges"]) > 10:
            lines.append(f"… e mais {len(s['discharges']) - 10}.")
    return "\n".join(lines)

def case_header(user_id, question_id):
    """Situação do caso no ciclo (revisão atual ou alta), sem revelar respostas."""
    p = get_progress(user_id, question_id)
    if not p:
        return ""
    if p["sector"] == "enfermaria":
        return f"🔁 Revisão {p['review_stage'] + 1} de {len(REVIEW_DAYS)}\n"
    if p["sector"] != "alta":
        return ""
    if not p["discharged_at"]:
        return "🏆 Alta concedida pela regra anterior\n"
    dates = [format_date(r["review_date"]) for r in get_review_history(user_id, question_id) if r["is_correct"]]
    return (f"🏆 Alta em {format_date(p['discharged_at'])}\n"
            f"Revisões corretas: {', '.join(dates[-len(REVIEW_DAYS):])}\n")

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚨 Emergência", callback_data="sector:emergencia"),
         InlineKeyboardButton("🫀 UTI", callback_data="sector:uti")],
        [InlineKeyboardButton("🩺 Enfermaria", callback_data="sector:enfermaria"),
         InlineKeyboardButton("🏆 Sala de Alta", callback_data="sector:alta")],
        [InlineKeyboardButton("📊 Meu Prontuário", callback_data="stats")]
    ])

def answer_keyboard(question_id):
    # Cada alternativa é um botão; a resposta é validada no callback.
    q = get_question(question_id)
    rows = []
    for idx, option in enumerate(q["options"]):
        rows.append([InlineKeyboardButton(f"{LETTERS[idx]}) {option}", callback_data=f"answer:{question_id}:{idx}")])
    return InlineKeyboardMarkup(rows)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    get_or_create_user(user.id, user.first_name or "Estudante")
    await update.message.reply_text(
        "🏥 *HOSPITAL DAS QUESTÕES*\n\nBem-vindo ao seu centro de treinamento em Fisioterapia!\n\n"
        "Escolha um setor para iniciar seu plantão. Cada questão é um caso clínico; "
        "se errar, receberá uma pista e deverá tentar novamente antes de avançar.",
        parse_mode="Markdown", reply_markup=main_menu()
    )

async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🏥 Selecione o setor do hospital:", reply_markup=main_menu())

async def show_question(query, user_id, sector, context, exclude_id=None):
    q = get_question_for_sector(user_id, sector, exclude_id)
    if not q:
        upcoming = next_review_date(user_id) if sector == "enfermaria" else None
        detail = (
            f"Próxima revisão programada: {format_date(upcoming)}." if upcoming
            else "Novos casos serão adicionados ao banco de questões."
        )
        await query.edit_message_text(
            f"{SECTORS[sector][0]}\n\nNão há {'outras ' if exclude_id else ''}questões neste setor no momento.\n"
            f"{detail}",
            reply_markup=main_menu()
        )
        return
    context.user_data["active_question"] = q["id"]
    context.user_data["active_sector"] = sector
    text = (
        f"{SECTORS[sector][0]}\n"
        f"{case_header(user_id, q['id'])}"
        f"{question_body(q)}"
        "\n\n🩺 Qual é sua conduta?"
    )
    # Respostas por botões ficam em uma mensagem separada para evitar duplicar opções.
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{LETTERS[i]}) {option[:55]}", callback_data=f"answer:{q['id']}:{i}")]
        for i, option in enumerate(q["options"])
    ]))

async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data
    # Garante o cadastro de quem chegou pelo /menu, sem passar pelo /start.
    get_or_create_user(user_id, query.from_user.first_name or "Estudante")

    if data == "stats":
        await query.edit_message_text(record_text(user_id), parse_mode="HTML", reply_markup=main_menu())
        return

    if data.startswith("sector:"):
        sector = data.split(":", 1)[1]
        await show_question(query, user_id, sector, context)
        return

    if data.startswith("next:"):
        # O botão leva o id do caso recém-acertado, para não repeti-lo.
        _, sector, previous_id = data.split(":")
        await show_question(query, user_id, sector, context, exclude_id=int(previous_id))
        return

    if data.startswith("answer:"):
        _, qid, answer = data.split(":")
        qid, answer = int(qid), int(answer)
        q = get_question(qid)
        if not q:
            await query.edit_message_text("Este caso não está disponível.", reply_markup=main_menu())
            return

        correct = answer == q["correct_index"]
        result = record_answer(user_id, qid, answer, correct)
        if result["kind"] == "not_due":
            await query.edit_message_text(
                f"⏳ A revisão do caso nº {qid} está programada para {format_date(result['next_review'])}.\n"
                "Esta resposta não foi registrada.",
                reply_markup=main_menu()
            )
            return
        if not correct:
            # Nunca incluir aqui o gabarito nem q["explanation"].
            # A contagem também evita que o Telegram recuse uma edição idêntica
            # quando o estudante repete a mesma alternativa.
            attempts = context.user_data.setdefault("wrong_attempts", {})
            attempts[qid] = attempts.get(qid, 0) + 1
            relapse = (
                "🫀 Erro em revisão: o caso foi encaminhado à UTI e o ciclo recomeça.\n\n"
                if result["kind"] == "relapse" else ""
            )
            reason = DISTRACTOR_OVERRIDES.get((q["statement"], answer), q["distractor_explanations"][answer])
            feedback = (
                "🚨 <b>CONDUTA INCORRETA — CASO NÃO LIBERADO</b>\n\n"
                f"{relapse}"
                f"{escape(question_body(q))}\n\n"
                f"🔎 <b>Por que a alternativa {LETTERS[answer]} não é adequada?</b>\n{escape(reason)}\n\n"
                f"💡 <b>Pista:</b>\n{escape(HINTS.get(q['statement'], DEFAULT_HINT))}\n\n"
                f"🔁 Tentativa incorreta nº {attempts[qid]}. O caso permanece em atendimento. Tente novamente:"
            )
            await query.edit_message_text(feedback, parse_mode="HTML", reply_markup=answer_keyboard(qid))
        else:
            sector_now = result["sector"]
            xp = result["xp"]
            context.user_data.get("wrong_attempts", {}).pop(qid, None)
            total = len(REVIEW_DAYS)
            if result["kind"] == "first_correct":
                schedule = f"📅 1ª revisão: {format_date(result['next_review'])}"
            elif result["kind"] == "review":
                schedule = (f"📅 Revisão {result['review_stage']} de {total} registrada. "
                            f"Próxima: {format_date(result['next_review'])}")
            elif result["kind"] == "discharge":
                schedule = f"🎓 {total} revisões corretas em datas diferentes: <b>alta concedida hoje.</b>"
            else:
                schedule = "🏆 Caso já em alta."
            message = (
                "✅ <b>CONDUTA CORRETA!</b>\n\n"
                f"Resposta correta: <b>{LETTERS[answer]}) {escape(q['options'][answer])}</b>\n\n"
                f"📚 <b>Explicação:</b>\n{escape(q['explanation'])}\n\n"
                f"⭐ +{xp} XP\n"
                f"🗂️ Destino do caso: <b>{SECTORS[sector_now][0]}</b>\n"
                f"{schedule}\n\n"
                "O caso foi registrado no seu prontuário."
            )
            await query.edit_message_text(
                message, parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("➡️ Próximo caso", callback_data=f"next:{context.user_data.get('active_sector', 'emergencia')}:{qid}")],
                    [InlineKeyboardButton("🏥 Menu principal", callback_data="home")]
                ])
            )
        return

    if data == "home":
        await query.edit_message_text("🏥 Escolha seu próximo setor:", reply_markup=main_menu())

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start — iniciar o hospital\n/menu — abrir setores\n/prontuario — ver desempenho\n\n"
        "MVP: banco inicial demonstrativo. Questões reais e referências serão adicionadas e revisadas antes do uso para estudo."
    )

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    get_or_create_user(user.id, user.first_name or "Estudante")
    await update.message.reply_text(record_text(user.id), parse_mode="HTML", reply_markup=main_menu())

def register_handlers(app):
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("prontuario", stats_command))
    app.add_handler(CallbackQueryHandler(callbacks))

def run():
    if not TOKEN:
        raise RuntimeError("Defina a variável TELEGRAM_BOT_TOKEN com o token do BotFather.")
    init_db()
    seed_questions()
    app = Application.builder().token(TOKEN).build()
    register_handlers(app)
    log.info("Hospital das Questões iniciado.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    run()
