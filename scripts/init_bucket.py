import time

from botocore.exceptions import ClientError

from video_evidence.config import get_settings
from video_evidence.storage import Storage

settings = get_settings()
client = Storage(settings)._client()
for attempt in range(30):
    try:
        try:
            client.head_bucket(Bucket=settings.s3_bucket)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            client.create_bucket(Bucket=settings.s3_bucket)
        break
    except Exception:
        if attempt == 29:
            raise
        time.sleep(2)
