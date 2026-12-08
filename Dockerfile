FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=5000
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
RUN useradd --system --uid 10001 --create-home apex && mkdir -p /data && chown -R apex:apex /app /data
USER apex
EXPOSE 5000
CMD ["gunicorn","--workers","1","--threads","8","--timeout","90","--bind","0.0.0.0:5000","--access-logfile","-","--error-logfile","-","app:app"]
