# Hospital das Questões — MVP Telegram

Bot de estudos gamificado para residência em Fisioterapia.

## O que já está implementado
- Menu com Emergência, UTI, Enfermaria e Sala de Alta.
- Questões de múltipla escolha por botões.
- Explicação após erro e repetição obrigatória da mesma questão.
- XP, histórico básico e prontuário do estudante.
- SQLite local.
- Três questões autorais demonstrativas para testar o fluxo.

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
- A lógica de alta está em versão inicial: três acertos consecutivos elevam a questão à Sala de Alta. Na próxima etapa vamos exigir acertos em revisões espaçadas, para evitar alta por repetição imediata.
- O banco SQLite é adequado para protótipo individual. Para múltiplos usuários em hospedagem, migraremos para PostgreSQL.
- O bot usa long polling. A documentação oficial do Telegram descreve getUpdates e webhooks: https://core.telegram.org/bots/api
- Não coloque o token diretamente no código nem envie o token aqui no chat.

## Próximas etapas recomendadas
1. Ampliar e revisar banco de questões com fontes e referências.
2. Implementar algoritmo de repetição espaçada e níveis progressivos.
3. Criar importação de questões via CSV/JSON e painel administrativo.
4. Migrar para banco gerenciado e hospedagem persistente.
5. Adicionar simulados, ranking, metas e relatórios.
