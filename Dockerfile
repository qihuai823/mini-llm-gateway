FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

# Copy the package before installing: `pip install -e .` resolves app/ and scripts/ at build time,
# so installing from pyproject alone fails on an empty skeleton.
COPY pyproject.toml ./
COPY app ./app
COPY scripts ./scripts
RUN pip install --upgrade pip && pip install -e .

# Nothing runs as root that does not have to.
RUN useradd --create-home --uid 10001 gateway && chown -R gateway:gateway /srv
USER gateway

EXPOSE 8080

# create_all is idempotent, so this is safe on every start and on a fresh volume.
CMD ["sh", "-c", "python scripts/init_db.py && exec uvicorn app.main:app --host 0.0.0.0 --port 8080"]
