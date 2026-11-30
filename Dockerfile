FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=5000
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY templates ./templates
EXPOSE 5000
CMD ["gunicorn","--workers","1","--threads","8","--timeout","120","--bind","0.0.0.0:5000","--access-logfile","-","--error-logfile","-","app:app"]
