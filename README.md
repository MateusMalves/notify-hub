# Notify Hub

Serviço de notificações multi-canal em Python (FastAPI + SQLAlchemy 2.0 +
Alembic + PostgreSQL/SQLite): templates com variáveis, preferências por
usuário/canal/categoria, enqueue idempotente, supressão por opt-out e
tentativas de entrega persistidas com retry assíncrono executado por
worker próprio.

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
  `string.Formatter`; sintaxe quebrada, placeholder não-bare
  (`{user.name}`, `{}`), conversão (`{name!r}`) ou format spec
  (`{name:>20}`) é rejeitado com 422 na criação do template — só
  placeholder simples é aceito, como documentado.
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
- **Retry assíncrono com worker próprio** (`python -m app.worker`, sem
  Celery/Redis/Kafka): o POST só persiste `queued` +
  `next_attempt_at` e retorna — nenhuma tentativa roda dentro da
  requisição HTTP. O worker faz polling no banco, reivindica linhas
  vencidas com claim atômico (UPDATE condicional + `claim_token`/lease)
  e executa **uma tentativa por claim**; falha agenda a próxima em
  `next_attempt_at = agora + backoff` (1s, 2s, ...), que o worker
  espera de verdade via polling. Cada tentativa vira linha em
  `delivery_attempts`. Sucesso → `sent` + `sent_at`; esgotar
  `NOTIFY_MAX_ATTEMPTS` (default 3) → `failed`. Shutdown gracioso em
  SIGTERM/SIGINT (termina o batch atual); erro num ciclo não mata o
  worker. Vários workers podem rodar em paralelo
  (`docker compose up --scale worker=3`).
- **Recuperação de `queued` presas + fencing do envio externo**: se o
  worker morre depois do claim, a linha fica `queued` com lease; ao
  expirar (`NOTIFY_WORKER_LEASE_SECONDS`, default 30), outro worker
  reivindica e entrega. Impedir o worker antigo de *escrever no banco*
  não basta — ele também não pode *enviar* depois de perder a posse.
  Por isso a posse é cercada em três pontos: (1) imediatamente antes
  de chamar o sender, um UPDATE condicional reverifica
  `claim_token` + `claim_generation` (token de fencing monotônico,
  incrementado a cada claim) + lease ainda válido e renova o lease —
  posse perdida ou lease vencido aborta **sem chamar o sender**, mesmo
  que ninguém tenha reivindicado ainda; (2) durante um envio longo,
  heartbeat renova o lease, e o lease é obrigatoriamente maior que o
  orçamento de timeout do sender (`NOTIFY_SENDER_TIMEOUT_SECONDS`,
  default 10); (3) finalizar exige token + geração + lease válido,
  então quem perdeu a posse no meio do envio não sobrescreve o novo
  dono nem grava tentativa concorrente. O sender recebe
  `idempotency_key` estável (= id da notificação) e o
  `fencing_token` (geração) para o provedor deduplicar/rejeitar a
  cópia da janela ambígua restante.
- **Corridas tratadas como domínio, não 500**: criar template e
  upsert de preferência tratam `IntegrityError` com rollback e
  releitura do vencedor (template → 409; preferência atualiza a
  linha existente). Testado com threads/sessões independentes.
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
python -m app.worker            # em outro terminal: entrega + retries
```

### Docker Compose (PostgreSQL)

```bash
docker compose up --build       # API :8006 + worker + PostgreSQL
```

### Testes

```bash
pytest -q
ruff check app tests scripts
```

A CI roda `ruff`, `alembic upgrade head` contra PostgreSQL 16 e
`pytest` — incluindo os testes de integração PostgreSQL reais
(`tests/test_postgres_integration.py`, gated por
`TEST_DATABASE_URL`/`DATABASE_URL` PostgreSQL: idempotência
concorrente, constraints/transacional e persistência de
tentativas/claim). Localmente sem PostgreSQL eles são skipped; a
suíte unitária roda em SQLite.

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

# enqueue idempotente -> queued (o worker entrega; GET mostra sent)
curl -s -X POST localhost:8000/notifications -H "$H" -H "$CT" \
  -H "Idempotency-Key: req-1" -d '{
  "user_id":"ana","template_key":"order_shipped",
  "variables":{"name":"Ana","order_id":"A-1042"}}'

# opt-out de marketing no push -> a próxima promo é suppressed
curl -s -X PUT localhost:8000/preferences/ana -H "$H" -H "$CT" -d '{
  "channel":"push","category":"marketing","enabled":false}'
```

Para ver retry até `failed` localmente, suba API e worker com
`NOTIFY_FAIL_USER_IDS=ana` (o sender simulado sempre rejeita esse
usuário): o worker tenta, espera o backoff entre tentativas e a
notificação termina `failed` com 3 tentativas gravadas.

## Limitações honestas

- **Sender simulado**: `SimulatedSender` não fala com SMTP/SMS/push
  reais. Em produção, troque por um provedor atrás do protocolo
  `Sender` em `app/senders.py`. `NOTIFY_FAIL_USER_IDS` existe só para
  demonstrar o caminho de falha.
- **Fila é o próprio banco**: polling com claim/lease em vez de
  broker (Celery/Redis/Kafka). Adequado ao escopo; em escala, o
  polling vira custo e um broker dedicado faria sentido. Entrega é
  at-least-once na janela ambígua (lease perdido entre a reverificação
  pré-envio e o provedor aceitar, ou provedor aceitou e o processo
  morreu antes de gravar): nenhum fencing de banco desfaz um envio
  externo já feito. A `idempotency_key` estável + `fencing_token`
  monotônico passados ao sender são o mecanismo de dedupe/rejeição do
  lado do provedor — o sender simulado honra os dois em memória; um
  provedor real sem esse suporte mantém a garantia at-least-once.
- **Sem agendamento/quiet hours/fila por usuário**: nada de envio
  futuro, horário silencioso, deduplicação por conteúdo ou rate limit
  por provedor — fora do escopo deste demo.
- **Auth demo**: uma API key compartilhada (`NOTIFY_API_KEY`), sem
  multi-tenancy nem IAM. `user_id` é identidade externa opaca.
- **Variáveis são strings**: `variables` é `dict[str, str]`; formatação
  localizada/números formatados ficam para o chamador.
