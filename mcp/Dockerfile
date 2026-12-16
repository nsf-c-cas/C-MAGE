# Build from the C-MAGE repository root. Runtime never downloads models or packages.
FROM ghcr.io/astral-sh/uv:0.9.11@sha256:5aa820129de0a600924f166aec9cb51613b15b68f1dcd2a02f31a500d2ede568 AS uv
FROM ubuntu:22.04@sha256:252bffe20cd96f4eca79e59b95ac87d05021ab22fcf57f621f9e244645c4eac7 AS science
COPY --from=uv /uv /usr/local/bin/uv
ENV DEBIAN_FRONTEND=noninteractive UV_PYTHON_INSTALL_DIR=/opt/python UV_LINK_MODE=copy
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates poppler-utils libgl1 libglib2.0-0 libgomp1 tini && rm -rf /var/lib/apt/lists/*
RUN uv python install 3.12.9 3.11.11
COPY mcp/pyproject.toml mcp/uv.lock /tmp/control/
RUN uv venv --python 3.12.9 /opt/control && cd /tmp/control && UV_PROJECT_ENVIRONMENT=/opt/control uv sync --frozen --no-dev --no-install-project
ARG TARGETARCH
COPY mcp/locks/${TARGETARCH}/ /tmp/locks/
RUN uv venv --python 3.11.11 /opt/visualheist && uv pip sync --python /opt/visualheist/bin/python --require-hashes /tmp/locks/visualheist.txt --extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match
RUN uv venv --python 3.11.11 /opt/decimer && uv pip sync --python /opt/decimer/bin/python --require-hashes /tmp/locks/decimer.txt
RUN uv venv --python 3.11.11 /opt/cxmolscribe && uv pip sync --python /opt/cxmolscribe/bin/python --require-hashes /tmp/locks/cxmolscribe.txt --extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match
COPY MERMaid/src/visualheist /opt/cmage/MERMaid/src/visualheist
COPY cxmolscribe-wd/DECIMER-Image-Segmentation /opt/cmage/cxmolscribe-wd/DECIMER-Image-Segmentation
COPY cxmolscribe-wd/MolScribe /opt/cmage/cxmolscribe-wd/MolScribe
COPY mcp/src /opt/adapter
COPY mcp/models /models
COPY mcp/scripts/prepare_models.py /opt/model-check/scripts/prepare_models.py
COPY mcp/locks/model-manifest.json /opt/model-check/locks/model-manifest.json
RUN /opt/control/bin/python /opt/model-check/scripts/prepare_models.py --output /models --verify
ENV PYTHONPATH=/opt/adapter HOME=/tmp HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 CMAGE_DEVICE=cpu CUDA_VISIBLE_DEVICES=-1 PYTHONDONTWRITEBYTECODE=1
RUN /opt/control/bin/python -c 'from pathlib import Path; from cmage_mcp.science import checked_models; checked_models(Path("/models"))' && uv pip check --python /opt/control/bin/python && uv pip check --python /opt/visualheist/bin/python && uv pip check --python /opt/decimer/bin/python && uv pip check --python /opt/cxmolscribe/bin/python && /opt/control/bin/python -m cmage_mcp.provenance > /opt/cmage/runtime.json

# Hosted HTTP (plan §0, §15.1): Compose selects these with `target:`. Fixed non-root UID/GID shared by all cmage containers.
FROM ubuntu:22.04@sha256:252bffe20cd96f4eca79e59b95ac87d05021ab22fcf57f621f9e244645c4eac7 AS control
COPY --from=uv /uv /usr/local/bin/uv
ENV DEBIAN_FRONTEND=noninteractive UV_PYTHON_INSTALL_DIR=/opt/python UV_LINK_MODE=copy
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tini && rm -rf /var/lib/apt/lists/*
RUN uv python install 3.12.9
COPY mcp/pyproject.toml mcp/uv.lock /tmp/control/
RUN uv venv --python 3.12.9 /opt/control && cd /tmp/control && UV_PROJECT_ENVIRONMENT=/opt/control uv sync --frozen --no-dev --no-install-project --extra hosted && rm -rf /tmp/control
COPY mcp/src /opt/adapter
ENV PYTHONPATH=/opt/adapter HOME=/tmp PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
WORKDIR /tmp
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/opt/control/bin/python", "-m", "cmage_mcp.hosted.server"]

FROM science AS worker
RUN cd /tmp/control && UV_PROJECT_ENVIRONMENT=/opt/control uv sync --frozen --no-dev --no-install-project --extra hosted && uv pip check --python /opt/control/bin/python
USER 10001:10001
WORKDIR /tmp
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/opt/control/bin/python", "-m", "cmage_mcp.hosted.worker"]

# Default (last) stage: the local stdio image. `docker build -f mcp/Dockerfile -t cmage-local .` is unchanged.
FROM science AS local
LABEL org.cmage.local-mcp="1" org.cmage.resident="1" org.cmage.launcher-lease="1"
WORKDIR /tmp
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/control/bin/python", "-m", "cmage_mcp.session"]
