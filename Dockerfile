# OPTIONAL — not required to evaluate this project.
#
# The default, expected path is a zero-dependency local run: `pip install -r requirements.txt`
# then `uvicorn app.main:app`. This image exists only for parity with a container deployment; it
# bundles the app and its SQLite file with no external services, so `docker run -p 8000:8000
# <image>` is self-contained. It is deliberately kept minimal.

FROM python:3.11-slim

WORKDIR /app

# Copy requirements first so the dependency layer is cached across code-only changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# SQLite lives inside the container by default; mount a volume at /app for persistence across
# container restarts if desired. Single process, matching the MVP's single-process state model.
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
