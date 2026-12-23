from database import connect
import json

# Casos demonstrativos autorais para testar o fluxo. Não representam questões oficiais.
QUESTIONS = [
    {
        "subject": "Fisioterapia Respiratória",
        "difficulty": "Básico",
        "weight": 1,
        "statement": "Durante a ventilação mecânica invasiva, a pressão de platô é obtida preferencialmente por meio de:",
        "options": ["Pausa inspiratória com fluxo zero", "Aumento do fluxo inspiratório", "Pausa expiratória prolongada", "Redução da FiO₂"],
        "correct_index": 0,
        "explanation": "A pausa inspiratória, com fluxo igual a zero, permite estimar a pressão estática do sistema respiratório. Em condições adequadas, a pressão de platô aproxima a pressão alveolar ao final da inspiração.",
        "distractor_explanations": [
            "A alternativa está correta.",
            "Aumentar o fluxo pode elevar a pressão de pico por componente resistivo, mas não mede a pressão de platô.",
            "A pausa expiratória não é a manobra utilizada para medir a pressão de platô.",
            "A FiO₂ representa a fração inspirada de oxigênio e não mede pressão."
        ],
        "source": "autoral"
    },
    {
        "subject": "Fisioterapia Cardiovascular",
        "difficulty": "Intermediário",
        "weight": 2,
        "statement": "Em um paciente hospitalizado, qual achado deve levar à interrupção imediata da mobilização e reavaliação clínica?",
        "options": ["Fadiga leve que melhora com pausa", "Dessaturação importante e persistente associada a desconforto", "Aumento discreto da frequência cardíaca durante exercício", "Relato de esforço moderado"],
        "correct_index": 1,
        "explanation": "Dessaturação importante e persistente, especialmente quando associada a desconforto ou instabilidade, exige interrupção da atividade e avaliação dos sinais vitais e da condição clínica.",
        "distractor_explanations": [
            "Fadiga leve pode ser esperada e deve ser monitorada, ajustando-se a carga.",
            "A alternativa está correta.",
            "Um aumento discreto da frequência cardíaca pode ser uma resposta fisiológica ao exercício.",
            "Esforço moderado, isoladamente, não indica necessariamente interrupção."
        ],
        "source": "autoral"
    },
    {
        "subject": "Terapia Intensiva",
        "difficulty": "Avançado",
        "weight": 3,
        "statement": "Na avaliação da mecânica respiratória em ventilação controlada, a driving pressure é calculada por:",
        "options": ["Pressão de pico menos pressão de platô", "Pressão de platô menos PEEP total", "PEEP total menos pressão de pico", "Volume corrente dividido pela frequência respiratória"],
        "correct_index": 1,
        "explanation": "A driving pressure é calculada pela pressão de platô menos a PEEP total. Ela representa a pressão aplicada para distender o sistema respiratório acima da pressão expiratória final.",
        "distractor_explanations": [
            "Essa diferença corresponde ao componente resistivo da pressão, não à driving pressure.",
            "A alternativa está correta.",
            "A subtração está invertida e não corresponde à driving pressure.",
            "Essa relação não é a fórmula da driving pressure."
        ],
        "source": "autoral"
    }
]

def seed_questions():
    with connect() as c:
        count = c.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
        if count:
            return
        for q in QUESTIONS:
            c.execute("""
                INSERT INTO questions(subject,difficulty,weight,statement,options_json,correct_index,
                explanation,distractor_json,source)
                VALUES(?,?,?,?,?,?,?,?,?)
            """, (
                q["subject"], q["difficulty"], q["weight"], q["statement"],
                json.dumps(q["options"], ensure_ascii=False), q["correct_index"],
                q["explanation"], json.dumps(q["distractor_explanations"], ensure_ascii=False),
                q["source"]
            ))
