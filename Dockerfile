FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MPLCONFIGDIR=/tmp/matplotlib \
    FINAGENT_LOG_FORMAT=json

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY finagent/ finagent/
COPY config.example.yaml .

# Run as non-root; /data holds cache, state (sqlite) and dry-run output
RUN useradd -u 10001 -m finagent && mkdir -p /data && chown -R finagent /data /app
USER 10001
WORKDIR /data

ENTRYPOINT ["python", "-m", "finagent.main"]
CMD ["--config", "/etc/finagent/config.yaml", "run", "--job", "daily"]
