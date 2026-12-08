# plcgate in a container. The image is only the simulator and the CLI: the MCP
# bridge is meant to run where the agent runs, next to its config files.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY examples ./examples

RUN python -m pip install . \
    && useradd --create-home --shell /usr/sbin/nologin plcgate \
    && mkdir -p /app/data \
    && chown -R plcgate:plcgate /app

USER plcgate

EXPOSE 15020

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import socket,sys; s=socket.create_connection(('127.0.0.1',15020),2); s.close()" || exit 1

ENTRYPOINT ["plcgate"]
CMD ["serve", "--config", "examples/water_plant.json", "--host", "0.0.0.0", "--port", "15020", "--dynamics"]
