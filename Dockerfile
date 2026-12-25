FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN python3 -m pip --no-cache-dir install -r requirements.txt
COPY app.py gold_alert.py agentmail_agent.py index.html ./
ENV PORT=3000
EXPOSE 3000
CMD ["python3", "app.py"]
