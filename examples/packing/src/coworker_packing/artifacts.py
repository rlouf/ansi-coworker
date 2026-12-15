"""Put a verified patch in Linear's private file storage."""

import re
from urllib.parse import urlsplit

from aiohttp import ClientError
from yarl import URL

from ansi_coworker.bridge import state, workflow
from ansi_coworker.bridge.linear import Failure

UPLOAD = """mutation PreparePatch($filename: String!, $size: Int!) {
  fileUpload(filename: $filename, size: $size, contentType: "text/plain", makePublic: false) {
    success uploadFile { uploadUrl assetUrl contentType size headers { key value } }
  }
}"""
STORAGE = {"https://storage.googleapis.com", "https://uploads.linear.app"}
ASSETS = {"https://uploads.linear.app"}


def checked_url(value, origins):
    url = urlsplit(value)
    if (
        f"{url.scheme}://{url.netloc}" not in origins
        or not url.path.startswith("/")
        or re.search(r"[\s<>()]", value)
    ):
        raise Failure()
    return value


async def upload(linear, job, patch):
    # A PUT with a lost response must not be blindly repeated on restart.
    db = linear.db
    if db.execute("SELECT 1 FROM pending_writes WHERE id=?", (job["id"],)).fetchone():
        raise Failure()
    data = patch.encode()
    token = await linear.access()
    if not workflow.active(linear, job["request"]):
        raise Failure()
    result = await linear.graphql(
        token, UPLOAD, filename="packing-list.patch", size=len(data)
    )
    prepared = result["fileUpload"]
    file = prepared["uploadFile"]
    if (
        not prepared["success"]
        or file["size"] != len(data)
        or file["contentType"] != "text/plain"
    ):
        raise Failure()
    target = checked_url(file["uploadUrl"], STORAGE)
    asset = checked_url(file["assetUrl"], ASSETS)
    if urlsplit(asset).query or urlsplit(asset).fragment:
        raise Failure()
    headers = {"Content-Type": "text/plain"}
    for header in file["headers"]:
        key, value = header["key"], header["value"]
        if key.lower() == "content-type" and value == "text/plain":
            continue
        if key.lower() == "content-length" and value == str(len(data)):
            continue
        if key.lower() not in (
            "cache-control",
            "content-disposition",
        ) and not re.fullmatch(r"x-[a-zA-Z0-9-]+", key, re.IGNORECASE):
            raise Failure()
        headers[key] = value
    await workflow.require_delivery(linear, job)
    if not workflow.active(linear, job["request"]):
        raise Failure()
    state.begin_write(db, job, "private patch upload")
    try:
        # The signed PUT has its own headers. Never forward the app's OAuth token.
        async with linear.http.put(
            URL(target, encoded=True), data=data, headers=headers, allow_redirects=False
        ) as response:
            if response.status not in (200, 201, 204):
                raise Failure()
    except (ClientError, TimeoutError):
        raise Failure() from None
    return asset
