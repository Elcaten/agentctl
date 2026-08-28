FROM ghcr.io/nvidia/openshell-community/sandboxes/base:latest

USER root
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global @openai/codex@0.150.1 \
    && codex --version \
    && rg --version

USER sandbox
WORKDIR /sandbox
