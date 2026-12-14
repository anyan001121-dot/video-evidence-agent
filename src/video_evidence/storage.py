from pathlib import Path
from shutil import copyfile

from .config import Settings


class Storage:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.root = settings.data_dir / "objects"

    def _local_path(self, key):
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise ValueError("Invalid storage key")
        return path

    def _client(self):
        import boto3

        return boto3.client(
            "s3",
            endpoint_url=self.settings.s3_endpoint,
            aws_access_key_id=self.settings.s3_access_key,
            aws_secret_access_key=self.settings.s3_secret_key,
        )

    def put(self, source: Path, key: str):
        if self.settings.storage_backend == "s3":
            self._client().upload_file(str(source), self.settings.s3_bucket, key)
        else:
            target = self._local_path(key)
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(target.name + ".upload-" + __import__("uuid").uuid4().hex)
            try:
                copyfile(source, temporary)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)

    def download(self, key: str, target: Path):
        if self.settings.storage_backend == "s3":
            self._client().download_file(self.settings.s3_bucket, key, str(target))
        else:
            copyfile(self._local_path(key), target)
