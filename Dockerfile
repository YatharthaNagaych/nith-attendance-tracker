FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py ./
COPY data/buildings.json data/sample_schedule.csv ./data/
COPY static/ ./static/
EXPOSE 8787
CMD ["python3", "server.py", "--host", "0.0.0.0", "--port", "8787"]
