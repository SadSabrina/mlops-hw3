# Один образ на все python-сервисы стенда (app, domain, mockllm, tests): одна фиксированная
# версия зависимостей (app/requirements.lock, uv pip compile --universal).
FROM python:3.12.16-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    FASTEMBED_CACHE_PATH=/opt/models/fastembed TIKTOKEN_CACHE_DIR=/opt/models/tiktoken \
    HF_HUB_DISABLE_TELEMETRY=1 NIMBUS_ROOT=/srv PYTHONPATH=/srv/app:/srv

WORKDIR /srv
COPY app/requirements.lock app/requirements.lock
RUN pip install --no-deps -r app/requirements.lock

# Модель эмбеддингов и словарь токенизатора — в образ: запуск не зависит от сети, версия фиксирована.
ARG EMBED_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('${EMBED_MODEL}'); \
import tiktoken; tiktoken.get_encoding('o200k_base')"

COPY app/agent app/agent
COPY domain domain
COPY mockllm mockllm
COPY configs configs
COPY prompts prompts
COPY data data
COPY evalkit evalkit
COPY tests tests
COPY pytest.ini pytest.ini
ARG GIT_SHA=unknown
ENV GIT_SHA=${GIT_SHA}
