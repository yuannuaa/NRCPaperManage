#!/bin/bash
# Start the achievement management system
# Usage: ./start.sh [port]
PORT=${1:-8000}
cd "$(dirname "$0")"
echo "Starting Achievement Management System on http://0.0.0.0:${PORT}"
python3 -m uvicorn main:app --host 0.0.0.0 --port "$PORT" --reload
