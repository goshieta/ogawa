FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OGAWA_CONFIG=/config/config.toml \
    OGAWA_DB=/data/ogawa.db

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin ogawa \
    && mkdir -p /data \
    && chown ogawa:ogawa /data \
    && chmod 700 /data

COPY ogawa ./ogawa

USER ogawa

EXPOSE 8080
VOLUME ["/data"]

CMD ["python", "-m", "ogawa"]
