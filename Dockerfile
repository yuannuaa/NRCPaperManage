FROM python:3.10-slim

WORKDIR /app

# System deps for PDF rendering (libGL) and OpenCV (libglib2.0)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libgl1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pre-download RapidOCR ONNX models at build time so the container
# can start without network access. Models are ~12 MB total.
RUN python3 -c "from rapidocr_onnxruntime import RapidOCR; RapidOCR()"

COPY . .

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
