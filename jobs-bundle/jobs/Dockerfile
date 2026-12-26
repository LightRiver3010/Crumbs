FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DELIVERY_ARTIFACTS_ROOT=/tmp/delivery-artifacts \
    CRUMBS_GCP_PROJECT=hackumass26 \
    CRUMBS_V2_DATASET=crumbs_v2_dev \
    DBT_TARGET=v2_dev \
    DBT_BIGQUERY_METHOD=oauth \
    AWS_USE_DEFAULT_CREDENTIALS=true

WORKDIR /app

COPY jobs/requirements.txt ./jobs/requirements.txt
RUN pip install --no-cache-dir -r jobs/requirements.txt

COPY config ./config
COPY dbt ./dbt
COPY jobs ./jobs
COPY menu_ingestion ./menu_ingestion
COPY shared ./shared
COPY sql ./sql

ENTRYPOINT ["python", "-m", "jobs.runner"]
