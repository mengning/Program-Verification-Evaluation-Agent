ARG DOCKER_CLI_IMAGE=docker:27-cli
ARG CONTROLLER_BASE=python:3.12-slim
FROM ${DOCKER_CLI_IMAGE} AS docker-cli
FROM ${CONTROLLER_BASE}

ENV PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /opt/program-verification
COPY requirements.txt requirements-eval.lock.txt ./
RUN python3 -c 'from importlib.metadata import version; assert version("programbench") == "1.2.5"' \
    || python3 -m pip install --no-cache-dir -r requirements.txt

COPY verification ./verification
COPY manifests ./manifests
COPY .devstar/agent.json .devstar/entrypoint.sh .devstar/Dockerfile.native ./.devstar/
CMD ["sleep", "infinity"]
