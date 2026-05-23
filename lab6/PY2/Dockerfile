FROM python:3.12-slim
RUN useradd -m -u 10001 appuser
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt

COPY . .

RUN install -d -m 0750 -o appuser /logs

USER appuser
CMD ["python", "main.py"]
