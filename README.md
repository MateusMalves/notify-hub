# Notify Hub

Serviço de notificações multi-canal em Python (FastAPI + SQLAlchemy 2.0 +
Alembic + PostgreSQL/SQLite): templates com variáveis, preferências por
usuário/canal/categoria, enqueue idempotente, supressão por opt-out e
tentativas de entrega persistidas com retry.

Nenhum e-mail/SMS/push real é enviado: o envio passa por um `Sender`
simulado (protocolo substituível), então dá para exercitar retry e falha
sem credenciais de provedor.

## O que demonstra

- **Modelagem**: `NotificationTemplate`, `UserPreference`,
  `Notification` e `DeliveryAttempt` com FK, enums de canal/categoria/
  status, uniques `(user_id, channel, category)` nas preferências,
  `idempotency_key` nas notificações e `(notification_id, attempt_no)`
  nas tentativas — invariantes garantidas pelo banco, não só pela API.
- **Templates validados na criação**: placeholders `{name}` extraídos com
  `string.Formatter`; sintaxe quebrada ou placeholder não-bare
  (`{user.name}`, `{}`) é rejeitado com 422 na criação do template.
  `{{NAME}}` é brace escapado (literal). Variável obrigatória faltando
  no enqueue → 422 listando o que falta, antes de qualquer envio.
- **Preferências com precedência explícita**: ausência de linha =
  habilitado (opt-in default). Opt-out suprime **marketing** naquele
  canal (`status=suppressed`, `suppress_reason=preference_opt_out`, zero
  tentativas); **transacional ignora opt-out e sempre envia** — regra
  pinada em teste. Opt-out em outro canal não afeta este canal.
- **Idempotência de enqueue**: header `Idempotency-Key` com fingerprint
  SHA-256 do payload canônico. Replay com o mesmo payload devolve a
  mesma notificação (HTTP 200, sem reenviar); mesma chave com payload
  diferente → 409. A unique no banco cobre a corrida entre workers.
- **Dispatch com retry persistido**: cada tentativa vira uma linha em
  `delivery_attempts` (número, outcome, erro, `backoff_seconds` de
  1s/2s que um worker esperaria antes da próxima). Sucesso →
  `sent` + `sent_at`; esgotar `NOTIFY_MAX_ATTEMPTS` (default 3) →
  `failed`. O backoff é **registrado, não dormido**: o dispatch aqui é
  síncrono e em processo.
- **Renderização snapshotada**: `rendered_subject`/`rendered_body` são
  gravados na notificação; editar o template depois não muda o que foi
  enviado.
- **Stats**: contagens por status/canal e tentativas totais/falhas.
- **Auth demo por API key compartilhada** (`X-API-Key`, comparada com
  `hmac.compare_digest`, via env `NOTIFY_API_KEY`).

## Como rodar

### Local (SQLite)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
alembic upgrade head
python -m scripts.seed   # 2 templates, 1 opt-out, 1 envio + 1 supressão
uvicorn app.main:app --reload   # http://localhost:8000/docs
```

### Docker Compose (PostgreSQL)

```bash
docker compose up --build       # API em http://localhost:8006/docs
```

### Testes

```bash
pytest -q
ruff check app tests scripts
```

A CI roda `ruff`, `alembic upgrade head` contra PostgreSQL 16 e `pytest`.

## Fluxo rápido (curl)

```bash
KEY=demo-notify-key
H="X-API-Key: $KEY"
CT="Content-Type: application/json"

# template transacional de e-mail
curl -s -X POST localhost:8000/templates -H "$H" -H "$CT" -d '{
  "key":"order_shipped","channel":"email","category":"transactional",
  "subject":"Your order {order_id} shipped",
  "body":"Hi {name}, order {order_id} is on its way."}'

# enqueue idempotente -> sent com 1 tentativa
curl -s -X POST localhost:8000/notifications -H "$H" -H "$CT" \
  -H "Idempotency-Key: req-1" -d '{
  "user_id":"ana","template_key":"order_shipped",
  "variables":{"name":"Ana","order_id":"A-1042"}}'

# opt-out de marketing no push -> a próxima promo é suppressed
curl -s -X PUT localhost:8000/preferences/ana -H "$H" -H "$CT" -d '{
  "channel":"push","category":"marketing","enabled":false}'
```

Para ver retry até `failed` localmente, suba com
`NOTIFY_FAIL_USER_IDS=ana` (o sender simulado sempre rejeita esse
usuário): a notificação termina `failed` com 3 tentativas gravadas.

## Limitações honestas

- **Sender simulado**: `SimulatedSender` não fala com SMTP/SMS/push
  reais. Em produção, troque por um provedor atrás do protocolo
  `Sender` em `app/senders.py`. `NOTIFY_FAIL_USER_IDS` existe só para
  demonstrar o caminho de falha.
- **Dispatch síncrono**: envio + retries acontecem dentro do POST.
  Um worker real (fila/BullMQ/Celery) claimaria linhas `queued`,
  dormiria o backoff entre tentativas e isolaria lentidão do provedor
  da latência da API. O schema já comporta isso (`queued`, tentativas
  persistidas, backoff registrado).
- **Sem agendamento/quiet hours/fila por usuário**: nada de envio
  futuro, horário silencioso, deduplicação por conteúdo ou rate limit
  por provedor — fora do escopo deste demo.
- **Auth demo**: uma API key compartilhada (`NOTIFY_API_KEY`), sem
  multi-tenancy nem IAM. `user_id` é identidade externa opaca.
- **Variáveis são strings**: `variables` é `dict[str, str]`; formatação
  localizada/números formatados ficam para o chamador.
