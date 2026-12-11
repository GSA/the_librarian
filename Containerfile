# The Librarian: one image, three targets.
#
#   reader          Remote read-only MCP server (Streamable HTTP). Smallest image; no document converters.
#   worker          Intake/qualification worker: reader + bubblewrap for the sandboxed converters.
#   worker-docling  worker + the pinned Docling runtime and models for PDFs and images (about 3 GB). Its conversions
#                   run in unprivileged user namespaces: the container needs a seccomp profile that allows
#                   `unshare` (Docker: --security-opt seccomp=unconfined or a custom profile; not available on Fargate).
#
#   docker build -f Containerfile --target reader -t librarian-reader .
#
# The image holds the released toolkit only (tools.package's allowlist): no deployment names, policy,
# credentials or corpus data. An instance lives on the volume mounted at /var/lib/librarian.
#
# Behind a TLS-inspecting proxy, pass its CA to the build steps that download packages (never stored in a layer):
#   docker build --secret id=build-ca,src=/etc/ssl/certs/ca-certificates.crt ...
ARG PYTHON_IMAGE=python:3.14-slim

FROM ${PYTHON_IMAGE} AS toolkit
WORKDIR /src
COPY . /src
RUN python -m tools.package --output /tmp/toolkit.zip \
 && python -m zipfile -e /tmp/toolkit.zip /opt/librarian

FROM ${PYTHON_IMAGE} AS base
# Numeric ids: the Collector image uses the same pair so both own the shared volumes the same way.
ARG LIBRARIAN_UID=10001
ARG LIBRARIAN_GID=10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LIBRARIAN_INSTANCE_ROOT=/var/lib/librarian LIBRARIAN_CONFIG_DIR=/etc/librarian
RUN groupadd --gid ${LIBRARIAN_GID} librarian \
 && useradd --uid ${LIBRARIAN_UID} --gid ${LIBRARIAN_GID} --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin librarian \
 && install -d -o ${LIBRARIAN_UID} -g ${LIBRARIAN_GID} -m 0700 /var/lib/librarian \
 && install -d -m 0755 /etc/librarian /mnt/intake-handoff
COPY --from=toolkit /opt/librarian /opt/librarian
WORKDIR /opt/librarian
RUN --mount=type=secret,id=build-ca,required=false \
    if [ -f /run/secrets/build-ca ]; then export PIP_CERT=/run/secrets/build-ca; fi; \
    python -m venv .venv && .venv/bin/python -m pip install ./tools/context-mcp
ENV PATH=/opt/librarian/.venv/bin:${PATH}
ENTRYPOINT ["python", "-m", "tools.container"]

FROM base AS reader
USER ${LIBRARIAN_UID}:${LIBRARIAN_GID}
VOLUME /var/lib/librarian
EXPOSE 8080
# Liveness only: /readyz also needs a published index, which a new volume does not have yet.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('LIBRARIAN_MCP_PORT','8080'), timeout=3)"]
CMD ["mcp"]

FROM base AS worker
RUN apt-get update && apt-get install -y --no-install-recommends bubblewrap \
 && rm -rf /var/lib/apt/lists/*
USER ${LIBRARIAN_UID}:${LIBRARIAN_GID}
VOLUME /var/lib/librarian
CMD ["intake"]

FROM ${PYTHON_IMAGE} AS docling-runtime
# Same path as in the final image: a venv records absolute paths.
COPY --from=toolkit /opt/librarian /opt/librarian
# The script's last step (`docling_extract inspect`) needs unprivileged user namespaces, which a build does not have:
# it is dropped here and the same check runs when the worker starts (`python -m tools.extraction.pdf_image status`).
COPY .github/scripts/provision-docling.sh /tmp/provision-docling.sh
RUN sed -e '/^# Fails (non-zero)/,$d' /tmp/provision-docling.sh > /usr/local/bin/provision-docling.sh \
 && chmod 0755 /usr/local/bin/provision-docling.sh
WORKDIR /opt/librarian
RUN --mount=type=secret,id=build-ca,required=false \
    if [ -f /run/secrets/build-ca ]; then \
      export PIP_CERT=/run/secrets/build-ca SSL_CERT_FILE=/run/secrets/build-ca \
             REQUESTS_CA_BUNDLE=/run/secrets/build-ca CURL_CA_BUNDLE=/run/secrets/build-ca; fi; \
    apt-get update && apt-get install -y --no-install-recommends bash \
 && rm -rf /var/lib/apt/lists/* \
 && python -m venv .venv && provision-docling.sh /opt/librarian

FROM worker AS worker-docling
# Same path as where it was built (a venv records absolute paths); outside the instance volume, root-owned.
COPY --from=docling-runtime --chown=0:0 /opt/librarian/tools/extraction/.local /opt/librarian/tools/extraction/.local
ENV LIBRARIAN_DOCLING_PYTHON=/opt/librarian/tools/extraction/.local/venv-docling/bin/python \
    LIBRARIAN_DOCLING_ARTIFACTS=/opt/librarian/tools/extraction/.local/models
