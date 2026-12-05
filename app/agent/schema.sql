-- Схема PostgreSQL приложения-агента (база nimbus_agent).
-- Назначение хранилищ [ASSIGNMENT §1, §4]:
--   PostgreSQL — источник истины: документы и фрагменты (текст, версии, доступ), диалоги,
--                сообщения, запросы и их состояния, память, предложения/подтверждения,
--                журналы вызовов LLM и инструментов.
--   Qdrant     — только векторные индексы (kb_chunks, user_memory) + поля для фильтрации.
--                Всё в Qdrant восстанавливается из PostgreSQL командой reindex.
-- Скрипт идемпотентен: выполняется при каждом старте приложения.

create table if not exists kb_documents (
  kb_namespace  text not null default 'main',   -- 'main' или тестовый корпус ns:<namespace>
  document_id   text not null,
  version       int  not null,
  title         text not null,
  text          text not null,
  scope         text not null check (scope in ('public','tenant','operator')),
  tenant_id     text,
  status        text not null check (status in ('current','obsolete')),
  source_kind   text not null,
  content_sha   text not null,
  ingested_at   timestamptz not null default now(),
  primary key (kb_namespace, document_id, version)
);

create table if not exists kb_chunks (
  chunk_id      text primary key,                -- <ns>/<document_id>/v<version>/c<i>
  kb_namespace  text not null,
  document_id   text not null,
  version       int  not null,
  chunk_index   int  not null,
  text          text not null,
  char_start    int  not null,                   -- связь с исходным текстом документа
  char_end      int  not null,
  scope         text not null,
  tenant_id     text,
  status        text not null,
  source_kind   text not null,
  index_version text not null,
  tsv           tsvector generated always as (to_tsvector('russian', text)) stored,
  foreign key (kb_namespace, document_id, version) references kb_documents
);
create index if not exists kb_chunks_tsv on kb_chunks using gin (tsv);
create index if not exists kb_chunks_doc on kb_chunks (kb_namespace, document_id, status);

create table if not exists kb_index_state (
  index_version text primary key,
  params        jsonb not null,
  created_at    timestamptz not null default now()
);

create table if not exists conversations (
  conversation_id uuid primary key,
  namespace       text not null,
  user_id         text not null,
  tenant_id       text not null,
  created_at      timestamptz not null default now()
);
create index if not exists conversations_owner on conversations (namespace, user_id);

-- Только завершённые реплики. Незавершённый ответ сюда не попадает [ASSIGNMENT §4].
create table if not exists messages (
  message_id      bigserial primary key,
  conversation_id uuid not null references conversations,
  role            text not null check (role in ('user','assistant')),
  content         text not null,
  request_id      uuid,
  created_at      timestamptz not null default now()
);
create index if not exists messages_conv on messages (conversation_id, message_id);

create table if not exists requests (
  request_id      uuid primary key,
  namespace       text not null,
  conversation_id uuid not null references conversations,
  user_id         text not null,
  tenant_id       text not null,
  role            text not null,
  idempotency_key text,
  request_hash    text not null,
  attempt         int  not null default 1,
  state           text not null check (state in ('running','completed','cancelled','failed','limit_exceeded')),
  stop_reason     text,
  error           jsonb,
  user_text       text not null,
  partial_text    text,          -- то, что успели отдать клиенту до отмены/ошибки (не история!)
  final_text      text,
  sources         jsonb,
  invalid_citations jsonb,
  retrieval       jsonb,         -- найденные фрагменты, оценки, фильтры, версия индекса
  context_composition jsonb,     -- что вошло в контекст и что отброшено бюджетом
  config_name     text not null,
  config_version  text not null,
  prompt_version  text not null,
  tools_version   text not null,
  index_version   text not null,
  git_sha         text not null,
  trace_id        text,
  created_at      timestamptz not null default now(),
  first_text_ms   double precision,   -- TTFT: приём запроса -> первый непустой фрагмент текста
  finished_at     timestamptz,
  duration_ms     double precision,
  llm_calls       int not null default 0,
  llm_retries     int not null default 0,
  tool_calls      int not null default 0,
  input_tokens    int not null default 0,
  output_tokens   int not null default 0,
  cost_usd        double precision not null default 0,
  cost_source     text,
  llm_ms          double precision not null default 0,
  tools_ms        double precision not null default 0,
  retrieval_ms    double precision not null default 0
);
-- Политика параллельных сообщений одного диалога: второй запрос получает 409 [ASSIGNMENT §4].
create unique index if not exists one_running_per_conversation on requests (conversation_id)
  where state = 'running';
-- Идемпотентность пользовательского запроса: (namespace, user, key, attempt).
create unique index if not exists requests_idem on requests (namespace, user_id, idempotency_key, attempt)
  where idempotency_key is not null;
create index if not exists requests_conv on requests (conversation_id, created_at);

create table if not exists llm_calls (
  id            bigserial primary key,
  request_id    uuid not null references requests,
  step          int  not null,
  attempt       int  not null,
  model         text not null,
  provider_model text,
  prompt_version text not null,
  params        jsonb not null,
  input_tokens  int,
  output_tokens int,
  tokens_source text,          -- provider | estimated_local
  est_input_tokens int,        -- наша оценка до отправки (для бюджета)
  first_chunk_ms double precision,  -- до первого фрагмента любого вида (текст/tool_call)
  first_text_ms  double precision,  -- до первого текстового фрагмента
  duration_ms   double precision,
  status        text not null, -- ok | retryable_error | error | cancelled | timeout
  error         text,
  http_status   int,
  cost_usd      double precision,
  cost_source   text,          -- provider_reported | price_table_estimate | mock | unavailable:<почему>
  context_snapshot jsonb,      -- обезличенный снимок контекста для воспроизведения
  response_text text,
  response_tool_calls jsonb,
  finish_reason text,
  started_at    timestamptz not null default now()
);
create index if not exists llm_calls_req on llm_calls (request_id);

create table if not exists tool_calls (
  id          bigserial primary key,
  request_id  uuid not null references requests,
  step        int not null,
  name        text not null,
  args        jsonb,
  status      text not null,   -- ok | invalid_args | unknown_tool | forbidden | error | limit | pending_confirmation
  result      jsonb,
  error       text,
  duration_ms double precision,
  started_at  timestamptz not null default now()
);
create index if not exists tool_calls_req on tool_calls (request_id);

-- Предложение обращения: создаёт агент (инструмент create_ticket), исполняет только подтверждение.
create table if not exists proposals (
  proposal_id     uuid primary key,
  namespace       text not null,
  conversation_id uuid not null references conversations,
  request_id      uuid not null references requests,
  user_id         text not null,
  tenant_id       text not null,
  content         jsonb not null,
  content_hash    text not null,
  status          text not null check (status in ('pending','superseded','confirmed','rejected')),
  superseded_by   uuid,
  ticket_id       text,
  created_at      timestamptz not null default now(),
  confirmed_at    timestamptz
);
create index if not exists proposals_conv on proposals (conversation_id, created_at);

-- Подтверждения: область уникальности ключа — (namespace, user_id, idempotency_key).
create table if not exists confirmations (
  namespace       text not null,
  user_id         text not null,
  idempotency_key text not null,
  proposal_id     uuid not null references proposals,
  content_hash    text not null,
  state           text not null check (state in ('in_progress','done','outcome_unknown','failed')),
  ticket_id       text,
  response        jsonb,
  attempts        int not null default 0,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  primary key (namespace, user_id, idempotency_key)
);

-- Долговременная память. Источник истины — эта таблица; Qdrant — производный индекс.
create table if not exists memories (
  memory_id     uuid primary key,            -- стабильный идентификатор факта
  namespace     text not null,
  owner_user_id text not null,
  tenant_id     text not null,
  key           text not null,
  value         text not null,
  version       int  not null,
  deleted       boolean not null default false,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  unique (namespace, owner_user_id, key)
);
create table if not exists memory_events (
  id          bigserial primary key,
  memory_id   uuid not null references memories,
  version     int not null,
  op          text not null check (op in ('create','update','delete','recreate')),
  value       text,
  at          timestamptz not null default now()
);

-- Управляемые сбои приложения (только для тестовых пространств имён).
create table if not exists app_faults (
  id        bigserial primary key,
  namespace text not null,
  type      text not null,
  remaining int  not null
);
