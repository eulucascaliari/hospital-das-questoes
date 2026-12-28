# Hospital das Questões — MVP Telegram

Bot de estudos gamificado para residência em Fisioterapia.

## O que já está implementado
- Central de Triagem com Admissão, Enfermaria, Emergência, UTI e Sala de Alta.
- Questões de múltipla escolha por botões.
- Feedback conceitual após erro, sem gabarito e sem repetição obrigatória.
- XP, histórico por usuário do Telegram e **Meu Prontuário** (aproveitamento geral e por disciplina, revisões pendentes, casos por setor, altas).
- Revisão espaçada, prioridades e Sala de Alta (regras abaixo).
- SQLite local.
- Três questões autorais demonstrativas para testar o fluxo.

## Central de Triagem
`/start` abre a Central: setor recomendado, pendências, XP, respondidas, aproveitamento e botões para Meu Prontuário, Consultar Setores e Minha Programação.

As metas são limitadas aos casos elegíveis hoje: com 1 caso na UTI, atendê-lo cumpre a meta; setor vazio não bloqueia.

Ordem obrigatória: UTI, Emergência, Admissão, Enfermaria. Por sessão: até 3 casos da UTI e 2 da Emergência; Admissão e Enfermaria pedem tudo o que está disponível. As metas são limitadas aos casos elegíveis e setor vazio não bloqueia. A Sala de Alta é prática livre. A sessão acaba com 2 horas sem atividade ou na virada do dia (Brasília).

## Progressão dos casos
| Setor atual | Acerto | Erro |
|---|---|---|
| Admissão, 1ª tentativa | Enfermaria, 1ª revisão em 2 dias | 2ª tentativa no mesmo caso |
| Admissão, 2ª tentativa | Enfermaria, revisão em 1 dia | Emergência |
| Emergência | Enfermaria, revisão em 1 dia | UTI |
| UTI | 2 acertos em datas diferentes: Enfermaria | Continua na UTI e zera a recuperação |
| Enfermaria | Avança as revisões; na 3ª, alta | Emergência |
| Sala de Alta | Continua, sem XP | Enfermaria |

- A Emergência vinda da Admissão espera o fim dos casos da Admissão e fica disponível no mesmo dia. Os demais retornos são em outro dia.
- Acerto de primeira na Admissão: revisões 2, 4 e 8 dias após o acerto. Demais caminhos: 1, 3 e 7 dias.
- Cada data é criada quando a anterior é cumprida. Se uma revisão atrasa, a próxima respeita o intervalo planejado a partir do dia em que ela foi feita.
- Casos já em andamento antes desta versão seguem em 1, 3 e 7 dias, sem mudar as datas já programadas.
- O sorteio é feito entre os casos mais atrasados do setor, evitando o último exibido.
- Cada tentativa fica registrada com data, setor de origem e destino. Erros são contados por setor de origem.
- XP: +10 por acerto fora da Sala de Alta.
- Não há lembretes automáticos.

## Persistência (SQLite)
- O banco fica em `RAILWAY_VOLUME_MOUNT_PATH` ou em `./data`. Datas, sessão e histórico estão no banco.
- **Sem volume persistente no Railway, todos os dados são apagados a cada nova implantação.** O bot registra um aviso no log ao iniciar.
- Com volume, ative backups: a cópia `hospital.db.pre-v2.bak`, criada na migração, fica no mesmo volume.
- Casos gravados pela versão anterior são reclassificados ao iniciar (UTI antiga, de um só erro, vai para a Enfermaria). Altas antigas são mantidas.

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
