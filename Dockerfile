FROM python:3.13-alpine
LABEL gamebot.self="true"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py config.default.yml LICENSE ./
COPY templates/ templates/
CMD ["python", "bot.py"]
