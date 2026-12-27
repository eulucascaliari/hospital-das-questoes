# Hospital das Questões — MVP Telegram

Bot de estudos gamificado para residência em Fisioterapia.

## O que já está implementado
- Menu com Emergência, UTI, Enfermaria e Sala de Alta.
- Questões de múltipla escolha por botões.
- Explicação após erro e repetição obrigatória da mesma questão.
- XP, histórico por usuário do Telegram e **Meu Prontuário** (aproveitamento geral e por disciplina, revisões pendentes, casos por setor, altas).
- Revisão espaçada e Sala de Alta (regras abaixo).
- SQLite local.
- Três questões autorais demonstrativas para testar o fluxo.

## Revisão espaçada e alta
- O 1º acerto leva o caso à Enfermaria, com revisões em 1, 3 e 7 dias (calendário de Brasília). O caso só reaparece na data.
- Revisão atrasada mantém o intervalo até a seguinte (2 e depois 4 dias).
- Errar uma revisão (ou um caso em alta) leva à UTI e reinicia o ciclo.
- A alta exige três revisões corretas, cada uma em uma data.
- As datas ficam no SQLite; o bot não envia lembretes, o estudante vê as pendências no prontuário e na Enfermaria.
- Na primeira execução da nova versão é criado o backup `hospital.db.pre-v1.bak`. Altas concedidas pela regra anterior são mantidas.

## Testes
`python -m unittest discover -s tests -v`

## Requisitos
- Python 3.10+
- Token de bot criado no Telegram com o @BotFather

## Executar localmente
1. Descompacte o projeto.
2. Crie ambiente virtual:
   `python -m venv .venv`
3. Ative o ambiente virtual.
4. Instale:
   `pip install -r requirements.txt`
5. Configure a variável `TELEGRAM_BOT_TOKEN` usando `.env.example` como referência.
   Não publique nem compartilhe o token.
6. Execute:
   `python bot.py`

No macOS/Linux:
`export TELEGRAM_BOT_TOKEN="seu_token"`

No Windows PowerShell:
`$env:TELEGRAM_BOT_TOKEN="seu_token"`

## Criar o bot no Telegram
1. Abra o Telegram e procure `@BotFather`.
2. Envie `/newbot`.
3. Escolha nome e username terminando em `bot`.
4. Copie o token e configure-o como variável de ambiente.

## Importante sobre o MVP
- As questões incluídas são autorais e demonstrativas, não são questões oficiais de provas.
- O banco SQLite é adequado para protótipo individual. Para múltiplos usuários em hospedagem, migraremos para PostgreSQL.
- O bot usa long polling. A documentação oficial do Telegram descreve getUpdates e webhooks: https://core.telegram.org/bots/api
- Não coloque o token diretamente no código nem envie o token aqui no chat.

## Próximas etapas recomendadas
1. Ampliar e revisar banco de questões com fontes e referências.
2. Implementar níveis progressivos.
3. Criar importação de questões via CSV/JSON e painel administrativo.
4. Migrar para banco gerenciado e hospedagem persistente.
5. Adicionar simulados, ranking, metas e relatórios.
