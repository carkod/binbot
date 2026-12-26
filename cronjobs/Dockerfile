FROM python:3.15
RUN apt-get update && \
    apt-get install -y libpq-dev && \
    rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
COPY . /app/
WORKDIR /app
RUN uv sync --frozen --no-cache --compile-bytecode
STOPSIGNAL SIGTERM
ENV PYTHONUNBUFFERED=1
# Output goes to `docker logs` and to /app/error.log, which the production
# compose file mounts from the host. The file starts empty with each container
# start, which bounds it. `exec` keeps Python as PID 1, so it receives SIGTERM.
ENTRYPOINT ["/bin/bash", "-c", "exec /app/.venv/bin/python -m cronjobs.main > >(tee /app/error.log) 2>&1"]
