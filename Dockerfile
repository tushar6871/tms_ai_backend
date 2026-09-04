FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PYTHONPATH=/app/src

EXPOSE 5001

# Gunicorn ships with workers=1, sync, timeout=30. Agent turns were measured at
# P95 ~15s and minutes once OpenAI rate-limited, so the default silently killed
# requests mid-flight.
#
# gthread, not sync: a turn is almost entirely waiting on OpenAI and MySQL, so
# threads give concurrency far more cheaply than processes.
#
# WEB_CONCURRENCY > 1 is only safe with REDIS_URL set. Conversation memory is
# shared through Redis; with the in-process fallback each worker would hold a
# different slice of the conversation and history would come and go. api.py logs
# an error at startup if that combination is detected.
# The image otherwise runs UTC while the data is written in IST, which makes
# every log timestamp read 5.5 hours off and used to make a date defaulted from
# the app clock select the wrong day. Dates now come from the database
# (db.db_today), so this is about readable logs; override with -e TZ=... .
ENV TZ=Asia/Kolkata
ENV WEB_CONCURRENCY=2 \
    GUNICORN_THREADS=8 \
    GUNICORN_TIMEOUT=180

CMD ["sh", "-c", "gunicorn -b 0.0.0.0:5001 \
     --workers ${WEB_CONCURRENCY} \
     --threads ${GUNICORN_THREADS} \
     --worker-class gthread \
     --timeout ${GUNICORN_TIMEOUT} \
     --graceful-timeout 30 \
     --access-logfile - \
     src.api:app"]
