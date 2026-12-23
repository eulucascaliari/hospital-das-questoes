import os
import logging
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, ContextTypes
)
from database import init_db, get_or_create_user, get_stats, get_question_for_sector, record_answer, get_question
from seed import seed_questions

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
LETTERS = ["A", "B", "C", "D", "E"]
SECTORS = {
    "emergencia": ("🚨 Emergência", "Questões inéditas, erros frequentes e casos prioritários."),
    "uti": ("🫀 UTI", "Questões difíceis e conteúdos que exigem atenção."),
    "enfermaria": ("🩺 Enfermaria", "Questões em consolidação e revisões programadas."),
    "alta": ("🏆 Sala de Alta", "Questões dominadas, acertadas repetidamente.")
}

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚨 Emergência", callback_data="sector:emergencia"),
         InlineKeyboardButton("🫀 UTI", callback_data="sector:uti")],
        [InlineKeyboardButton("🩺 Enfermaria", callback_data="sector:enfermaria"),
         InlineKeyboardButton("🏆 Sala de Alta", callback_data="sector:alta")],
        [InlineKeyboardButton("📊 Meu prontuário", callback_data="stats")]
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
        "se errar, receberá a explicação e deverá tentar novamente antes de avançar.",
        parse_mode="Markdown", reply_markup=main_menu()
    )

async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🏥 Selecione o setor do hospital:", reply_markup=main_menu())

async def show_question(query, user_id, sector, context):
    q = get_question_for_sector(user_id, sector)
    if not q:
        await query.edit_message_text(
            f"{SECTORS[sector][0]}\n\nNão há questões cadastradas neste setor no momento.\n"
            "Novos casos serão adicionados ao banco de questões.",
            reply_markup=main_menu()
        )
        return
    context.user_data["active_question"] = q["id"]
    context.user_data["active_sector"] = sector
    text = (
        f"{SECTORS[sector][0]}\n"
        f"📋 Caso nº {q['id']} • {q['subject']} • {q['difficulty']}\n\n"
        f"{q['statement']}\n\n" +
        "\n".join(f"{LETTERS[i]}) {opt}" for i, opt in enumerate(q["options"])) +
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

    if data == "stats":
        s = get_stats(user_id)
        await query.edit_message_text(
            "📊 *PRONTUÁRIO DO ESTUDANTE*\n\n"
            f"⭐ XP: {s['xp']}\n"
            f"✅ Acertos: {s['correct']}\n"
            f"❌ Erros: {s['wrong']}\n"
            f"🏆 Questões na Sala de Alta: {s['discharged']}\n"
            f"🛏️ Questões em acompanhamento: {s['active']}",
            parse_mode="Markdown", reply_markup=main_menu()
        )
        return

    if data.startswith("sector:"):
        sector = data.split(":", 1)[1]
        await show_question(query, user_id, sector, context)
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
        if not correct:
            correct_letter = LETTERS[q["correct_index"]]
            explanation = (
                f"🚨 *CONDUTA INCORRETA — CASO NÃO LIBERADO*\n\n"
                f"Resposta correta: *{correct_letter}) {q['options'][q['correct_index']]}*\n\n"
                f"📚 *Raciocínio clínico:*\n{q['explanation']}\n\n"
                f"🔎 *Por que sua resposta não foi adequada?*\n{q['distractor_explanations'][answer]}\n\n"
                "O caso permanece em atendimento. Leia a explicação e tente novamente:"
            )
            await query.edit_message_text(
                explanation, parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"Tentar novamente — {LETTERS[i]}", callback_data=f"answer:{qid}:{i}")]
                    for i in range(len(q["options"]))
                ])
            )
        else:
            sector_now = result["sector"]
            xp = result["xp"]
            message = (
                f"✅ *CONDUTA CORRETA!*\n\n"
                f"📚 *Explicação:*\n{q['explanation']}\n\n"
                f"⭐ +{xp} XP\n"
                f"🗂️ Destino do caso: *{SECTORS[sector_now][0]}*\n\n"
                "O caso foi registrado no seu prontuário."
            )
            await query.edit_message_text(
                message, parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("➡️ Próximo caso", callback_data=f"sector:{context.user_data.get('active_sector', 'emergencia')}")],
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
    s = get_stats(update.effective_user.id)
    await update.message.reply_text(
        f"📊 Seu prontuário\nXP: {s['xp']}\nAcertos: {s['correct']}\nErros: {s['wrong']}\nAltas: {s['discharged']}"
    )

def run():
    if not TOKEN:
        raise RuntimeError("Defina a variável TELEGRAM_BOT_TOKEN com o token do BotFather.")
    init_db()
    seed_questions()
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("prontuario", stats_command))
    app.add_handler(CallbackQueryHandler(callbacks))
    log.info("Hospital das Questões iniciado.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    run()
