#!/usr/bin/env bash
set -euo pipefail

# Create a virtual environment if it doesn't exist
if [ ! -d .venv ]; then
    python3 -m venv .venv
fi

# Activate the virtual environment
source .venv/bin/activate

# Upgrade pip to the latest version
python -m pip install --upgrade pip

# Install the required packages from requirements.txt
pip install -r requirements.txt

# Start the FastAPI application using Uvicorn
uvicorn api:app --host 127.0.0.1 --port 8000 --reload

# Display helpful message with the URL
echo ""
echo "========================================"
echo "Server is running at: http://127.0.0.1:8000"
echo "========================================"