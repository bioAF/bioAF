# bioAF cellxgene explorer: the one recipe both builders use (backend/app/services/cellxgene_recipe/README.md).
#
# Customer cloud builds upload this directory's Dockerfile and requirements.lock (cellxgene_image_service); the
# release builds the same two files (docker/Dockerfile.cellxgene is a checked copy). Every Python package, direct
# and transitive, is installed from the hashed lock. The image serves as 65532:65532 and writes only its home.
FROM python:3.11.18-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS builder
COPY requirements.lock /tmp/requirements.lock
RUN python -m venv /opt/cellxgene && \
    /opt/cellxgene/bin/pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock && \
    /opt/cellxgene/bin/cellxgene --help >/dev/null

FROM python:3.11.18-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS runtime

LABEL org.opencontainers.image.source=https://github.com/bioAF/bioAF

COPY --from=builder /opt/cellxgene /opt/cellxgene
ENV PATH="/opt/cellxgene/bin:$PATH" \
    HOME=/home/cellxgene
RUN install -d -o 65532 -g 65532 -m 0700 /home/cellxgene
USER 65532:65532

EXPOSE 5005

ENTRYPOINT ["cellxgene"]
