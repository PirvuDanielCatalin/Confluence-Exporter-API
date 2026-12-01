import truststore

# Must be initialized before importing boto3/botocore
truststore.inject_into_ssl()

import boto3
import requests
from botocore.config import Config

from confluence_s3_config import (
    CONFLUENCE_TOKEN,
    S3_ENDPOINT_URL,
    S3_ACCESS_KEY_ID,
    S3_SECRET_ACCESS_KEY,
    S3_REGION,
)

# Confluence HTTP session
confluence = requests.Session()
confluence.headers.update({
    "Authorization": f"Bearer {CONFLUENCE_TOKEN}",
    "Accept": "application/json",
})

# SeaweedFS S3-compatible client
s3 = boto3.client(
    "s3",
    endpoint_url=S3_ENDPOINT_URL,
    aws_access_key_id=S3_ACCESS_KEY_ID,
    aws_secret_access_key=S3_SECRET_ACCESS_KEY,
    region_name=S3_REGION,
    config=Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
    ),
)
