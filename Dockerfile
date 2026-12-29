FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

# The app user owns /srv so SQLite can create its file there.
RUN useradd --create-home app && install -d -o app /srv
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy only the app, so a local .env or database can never end up in the image.
COPY app ./app

USER app
EXPOSE 8080
# One worker on purpose: the reveal job runs in-process.
# No access log, because pass and sign-in links are secrets that would show up in it.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} --no-access-log"]
