import os

from dotenv import load_dotenv

load_dotenv()

# Confluence configuration
CONFLUENCE_BASE_URL = os.environ["CONFLUENCE_BASE_URL"].rstrip("/")
CONFLUENCE_TOKEN = os.environ["CONFLUENCE_TOKEN"]

# Comment IDs that must never enter the archive. Comma-separated in the
# environment. Exclusion happens during export, so the objects are never
# written in the first place.
EXCLUDED_COMMENT_IDS = {
    value.strip()
    for value in os.getenv("EXCLUDED_COMMENT_IDS", "").split(",")
    if value.strip()
}

# SeaweedFS / S3-compatible configuration.
# Variable names follow the AWS convention (AWS_ENDPOINT_URL, etc.).
# The destination bucket is selected per API request and is not part of the
# service configuration.
S3_ENDPOINT_URL = os.environ["AWS_ENDPOINT_URL"].rstrip("/")
S3_ACCESS_KEY_ID = os.environ["AWS_ACCESS_KEY_ID"]
S3_SECRET_ACCESS_KEY = os.environ["AWS_SECRET_ACCESS_KEY"]
S3_REGION = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
