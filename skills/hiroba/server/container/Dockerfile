# The inbox hub with the reference store's Postgres driver. psycopg comes from pip inside the
# image, so the host gets nothing installed. Build from the server folder:
#   docker compose -f container/compose.yml build
FROM python:3.12-slim
RUN pip install --no-cache-dir "psycopg[binary]>=3.1,<4"
WORKDIR /app
COPY serve.py board.py ref.py watch.sh ./
COPY static ./static
COPY vendor ./vendor
ENV PYTHONUNBUFFERED=1
# serve.py handles SIGTERM: it wakes long-polls so clients reconnect, then drains for up to 3 s.
STOPSIGNAL SIGTERM
CMD ["python3", "/app/serve.py"]
