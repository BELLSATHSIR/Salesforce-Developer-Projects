FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY sf_integration ./sf_integration
COPY mock_salesforce ./mock_salesforce

RUN useradd --create-home app
USER app

EXPOSE 8000
# The REST service. docker-compose.yml overrides this command for the mock org.
CMD ["uvicorn", "sf_integration.api:app", "--host", "0.0.0.0", "--port", "8000"]
