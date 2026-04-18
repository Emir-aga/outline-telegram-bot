FROM python:3.11-slim

# Disable .pyc files and enable unbuffered logs for Docker.
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Main working directory inside the container.
WORKDIR /app

# Install Python dependencies first for better Docker layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy project source code.
COPY . .
# Ensure runtime directories exist.
RUN mkdir -p /app/data /app/logs

# Start bot process.
CMD ["python", "main.py"]
