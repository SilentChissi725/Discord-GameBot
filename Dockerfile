FROM python:3.13-alpine
LABEL gamebot.self="true"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py servers.py templates.yml config.default.yml ./
CMD ["python", "bot.py"]
