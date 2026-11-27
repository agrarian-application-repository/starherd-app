FROM python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535

ARG RELEASE_VERSION=0.2.0-cds.1
ARG SOURCE_REVISION=unknown
ARG SOURCE_TREE_SHA256=unknown
LABEL org.opencontainers.image.title="STAR-HERD CDS TCP Backend" \
      org.opencontainers.image.version=$RELEASE_VERSION \
      org.opencontainers.image.revision=$SOURCE_REVISION \
      org.star-herd.source-tree-sha256=$SOURCE_TREE_SHA256

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt /build/requirements.txt
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.7.0+cpu \
    && pip install --no-cache-dir -r /build/requirements.txt

# The candidate builder supplies an explicit allowlisted context with no gateway,
# UI, edge scripts, Git metadata, runtime settings or internal project material.
COPY src/app.py /app/src/app.py
COPY src/agrarian_app/ /app/src/agrarian_app/
COPY docs/schemas/ /app/docs/schemas/
COPY model/ /opt/models/all-MiniLM-L6-v2/
COPY licenses/ /opt/star-herd/licenses/
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --no-create-home appuser \
    && pip freeze > /opt/star-herd/runtime-requirements.txt

ENV PYTHONPATH=/app/src \
    STAR_HERD_EMBEDDING_MODEL=/opt/models/all-MiniLM-L6-v2 \
    STAR_HERD_CDS_MODEL_REVISION=1110a243fdf4706b3f48f1d95db1a4f5529b4d41 \
    STAR_HERD_TCP_BIND_ADDRESS=0.0.0.0 \
    STAR_HERD_TCP_PORT=8000 \
    HF_HOME=/tmp/huggingface HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 USE_TF=0 TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=2

RUN chgrp -R 10001 /app/src/app.py /app/src/agrarian_app /app/docs/schemas /opt/models/all-MiniLM-L6-v2 /opt/star-herd/licenses
RUN chmod -R g+rX,g-w,o-rwx /app/src/app.py /app/src/agrarian_app /app/docs/schemas /opt/models/all-MiniLM-L6-v2 /opt/star-herd/licenses

USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=15s --start-period=120s --retries=3 \
    CMD ["python", "-m", "agrarian_app.cds_runtime", "health"]
ENTRYPOINT ["python", "/app/src/app.py"]
CMD ["serve"]
