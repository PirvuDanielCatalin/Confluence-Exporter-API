if (-not (Test-Path -Path .venv)) {
    # Create a virtual environment if it doesn't exist
    python -m venv .venv
}

# Activate the virtual environment
.venv\Scripts\Activate.ps1

# Upgrade pip to the latest version
python -m pip install --upgrade pip

# Install the required packages from requirements.txt
pip install -r requirements.txt

# Start the FastAPI application using Uvicorn
uvicorn api:app --host 127.0.0.1 --port 8000 --reload
