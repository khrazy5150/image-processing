"""Import a video from a direct file link: stream it into the source bucket, never through memory.

Not on the public UploadApi. Only stripe-link's signed-in upload proxy may invoke this function (IAM), because
it makes the service fetch whatever URL it is given, up to 5 GiB -- open to the internet it would be a free
bandwidth and SSRF tool.

Two invocations, one function:

  {"action": "start", "url", "rights_confirmed", "tenant_id", "base_prefix"?}
      Checks the request, writes a `pending` status row, hands the download to itself asynchronously, and
      returns {"id", "status": "pending"} at once. Poll GET /upload/status/{id} as for an upload.

  {"action": "run", ...}  (asynchronous, from "start")
      Streams the file into the SOURCE bucket at <prefix>/<id>/original.<ext> with the same metadata a
      browser upload carries, so the existing processor publishes it and writes `complete` + urls.original.
      On failure it writes an `error` row whose message is meant for the tenant.

Direct file links only (an .mp4/.webm, S3, a CDN, Dropbox ?dl=1). Video PAGES -- YouTube, Vimeo, TikTok -- are
refused: they are not files, and fetching them means scraping a player (decided 2026-12-01; tested from AWS,
YouTube answered "Sign in to confirm you're not a bot" and serves no file with both picture and sound).
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import quote, urljoin, urlsplit

import boto3

SOURCE_BUCKET = os.environ.get("SOURCE_BUCKET", "")
PHOTOS_TABLE = os.environ.get("PHOTOS_TABLE", "")
TARGET_BUCKET = os.environ.get("DEFAULT_TARGET_BUCKET", "images.juniorbay.net")
MAX_BYTES = int(os.environ.get("MAX_BYTES", str(5 * 1024 ** 3)))
SELF_NAME = os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "")
PART_BYTES = 16 * 1024 * 1024  # S3 multipart: 10,000 parts x 16 MiB is far above the 5 GiB ceiling
READ_BYTES = 1024 * 1024
MAX_REDIRECTS = 5
CONNECT_TIMEOUT = 20
USER_AGENT = "JuniorBayVideoImport/1.0"

# Video PAGES, not files. Refused with a message that says what to do instead.
PLATFORMS = ("youtube.com", "youtu.be", "vimeo.com", "tiktok.com", "instagram.com", "facebook.com", "fb.watch",
             "x.com", "twitter.com", "dailymotion.com", "twitch.tv", "loom.com", "wistia.com", "rumble.com")
GENERIC_TYPES = ("application/octet-stream", "binary/octet-stream", "application/binary", "application/download")


class ImportRefused(Exception):
    """A problem the tenant can act on; the message is shown to them as written."""


# --- ids: the same Snowflake/Base62 scheme as src/id.js, on a different worker id so the two never collide ---
_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_EPOCH_MS = 1735689600000
_WORKER = 2
_last = [0, 0]


def generate_id() -> str:
    now = int(time.time() * 1000)
    if now == _last[0]:
        _last[1] = (_last[1] + 1) & 0x1FFF
        if _last[1] == 0:
            while now <= _last[0]:
                now = int(time.time() * 1000)
    else:
        _last[1] = 0
    _last[0] = now
    value = (((now - _EPOCH_MS) & 0x1FFFFFFFFFF) << 23) | (_WORKER << 13) | _last[1]
    out = ""
    while value:
        value, digit = divmod(value, 62)
        out = _ALPHABET[digit] + out
    return (out or "0").rjust(11, "0")


# --- what a URL may be ---
def check_url(url: str, *, resolve=socket.getaddrinfo) -> str:
    """The URL, or ImportRefused. Run on the first URL and again on every redirect."""
    if not isinstance(url, str) or len(url) > 2048:
        raise ImportRefused("Paste a link to a video file.")
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ImportRefused("Paste a link that starts with https://.")
    if parts.username or parts.password:
        raise ImportRefused("Links with a username or password in them can't be imported.")
    host = parts.hostname.lower().rstrip(".")
    if any(host == domain or host.endswith("." + domain) for domain in PLATFORMS):
        raise ImportRefused(
            "That's a video page, not a video file, so it can't be imported. Download the video you own "
            "(YouTube Studio lets you download your own uploads) and upload it, or paste a direct link to the file.")
    try:
        addresses = {info[4][0] for info in resolve(host, parts.port or (443 if parts.scheme == "https" else 80))}
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise ImportRefused("That link's website couldn't be found.") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        # Private, loopback, link-local (169.254.169.254 is the AWS metadata service), reserved: all refused.
        if not ip.is_global or ip.is_multicast:
            raise ImportRefused("That link points to a private address, so it can't be imported.")
    return url.strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # every hop is checked by `open_checked` instead
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def open_checked(url: str, *, opener=_OPENER, resolve=socket.getaddrinfo):
    """Open the URL, following redirects by hand so each hop's address is checked before it is fetched."""
    for _ in range(MAX_REDIRECTS + 1):
        check_url(url, resolve=resolve)
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "video/*,*/*;q=0.5"})
        try:
            return opener.open(request, timeout=CONNECT_TIMEOUT)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                url = urljoin(url, exc.headers["Location"])
                continue
            raise ImportRefused(f"The link's website answered {exc.code}. Check that the link opens the video "
                                "in a private browser window.") from exc
        except (urllib.error.URLError, socket.timeout, OSError) as exc:
            raise ImportRefused("The link's website didn't respond. Try again, or check the link.") from exc
    raise ImportRefused("That link redirects too many times.")


def sniff(head: bytes) -> str | None:
    """mp4 / webm from the file's own first bytes, which outrank any header a server sends."""
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    return None


def stream_to_s3(response, *, s3, bucket: str, key: str, metadata: dict, max_bytes: int = MAX_BYTES) -> tuple[int, str]:
    """Multipart upload straight from the response. Returns (bytes, extension). Aborts on any failure."""
    declared = response.headers.get("Content-Length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise ImportRefused(f"That video is {int(declared) // 1024 ** 2:,} MB. The limit is {max_bytes // 1024 ** 2:,} MB.")
    content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if not (content_type.startswith("video/") or content_type in GENERIC_TYPES or not content_type):
        raise ImportRefused("That link opens a web page, not a video file. Use the link that downloads the file itself.")
    first = response.read(64)
    ext = sniff(first)
    if not ext:
        raise ImportRefused("That link isn't an MP4 or WebM video. Other formats aren't converted, so they may not play.")
    key = f"{key}.{ext}"
    upload = s3.create_multipart_upload(Bucket=bucket, Key=key, ContentType=f"video/{ext}", Metadata=metadata)
    parts, total, buffer = [], 0, bytearray(first)
    try:
        while True:
            chunk = response.read(READ_BYTES)
            if chunk:
                buffer.extend(chunk)
            if total + len(buffer) > max_bytes:
                raise ImportRefused(f"That video is over the {max_bytes // 1024 ** 2:,} MB limit.")
            if len(buffer) >= PART_BYTES or (not chunk and buffer):
                part = s3.upload_part(Bucket=bucket, Key=key, UploadId=upload["UploadId"],
                                      PartNumber=len(parts) + 1, Body=bytes(buffer))
                parts.append({"ETag": part["ETag"], "PartNumber": len(parts) + 1})
                total += len(buffer)
                buffer.clear()
            if not chunk:
                break
        s3.complete_multipart_upload(Bucket=bucket, Key=key, UploadId=upload["UploadId"],
                                     MultipartUpload={"Parts": parts})
    except BaseException:
        s3.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload["UploadId"])
        raise
    return total, ext


# --- status rows: the same table and shape GET /upload/status/{id} already reads ---
def write_row(ddb, *, id: str, status: str, base_key: str, extra: dict | None = None) -> None:
    if not PHOTOS_TABLE:
        return
    now = int(time.time())
    item = {"PK": {"S": id}, "SK": {"S": str(now).rjust(10, "0")}, "id": {"S": id}, "status": {"S": status},
            "bucket": {"S": TARGET_BUCKET}, "baseKey": {"S": base_key},
            "updatedAt": {"S": datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z")}}
    for name, value in (extra or {}).items():
        item[name] = {"S": str(value)}
    # No `urls` until the processor writes `complete`: a poller treats urls.original as "ready".
    ddb.put_item(TableName=PHOTOS_TABLE, Item=item)


def _prefix(value) -> str:
    cleaned = "".join(ch for ch in str(value or "videos").lower() if ch.isalnum() or ch in "/_-").strip("/")
    return cleaned[:80] or "videos"


def start(event, *, ddb, lam, resolve=socket.getaddrinfo) -> dict:
    if event.get("rights_confirmed") is not True:
        raise ImportRefused("Confirm you own this video or have permission to use it.")
    url = check_url(str(event.get("url") or ""), resolve=resolve)
    tenant_id = str(event.get("tenant_id") or "")[:128]
    if not tenant_id:
        raise ImportRefused("Sign in again to import a video.")
    id = generate_id()
    prefix = _prefix(event.get("base_prefix"))
    base_key = f"{prefix}/{id}/"
    write_row(ddb, id=id, status="pending", base_key=base_key, extra={"sourceUrl": url, "tenantId": tenant_id})
    lam.invoke(FunctionName=SELF_NAME, InvocationType="Event", Payload=json.dumps({
        "action": "run", "id": id, "url": url, "tenant_id": tenant_id, "base_key": base_key, "base_prefix": prefix,
    }).encode())
    return {"id": id, "status": "pending", "baseKey": base_key, "maxBytes": MAX_BYTES}


def run(event, *, ddb, s3, opener=_OPENER, resolve=socket.getaddrinfo) -> dict:
    id, base_key = event["id"], event["base_key"]
    write_row(ddb, id=id, status="importing", base_key=base_key)
    metadata = {  # what a browser upload's presigned POST stamps, so the processor treats both the same
        "id": id, "basekey": base_key, "baseprefix": event["base_prefix"], "primaryext": "mp4",
        "targetbucket": TARGET_BUCKET, "excludeid": "false", "custombasepath": "",
        # Kept on the object so a takedown request can be traced to its source and tenant.
        "sourceurl": quote(event["url"], safe=":/?&=%#+@,;~")[:1024], "tenantid": event["tenant_id"],
        "rightsconfirmed": "true", "importedat": str(int(time.time())),
    }
    try:
        with open_checked(event["url"], opener=opener, resolve=resolve) as response:
            size, ext = stream_to_s3(response, s3=s3, bucket=SOURCE_BUCKET, key=f"{base_key}original", metadata=metadata)
    except ImportRefused as exc:
        write_row(ddb, id=id, status="error", base_key=base_key, extra={"error": str(exc)})
        return {"id": id, "status": "error", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - logged with its type; the tenant gets a retryable message
        print(json.dumps({"video_import_failed": {"id": id, "error": type(exc).__name__, "detail": str(exc)[:300]}}))
        message = "The video couldn't be imported. Try again in a few minutes."
        write_row(ddb, id=id, status="error", base_key=base_key, extra={"error": message})
        return {"id": id, "status": "error", "error": message}
    print(json.dumps({"video_imported": {"id": id, "bytes": size, "ext": ext, "tenant": event["tenant_id"]}}))
    return {"id": id, "status": "uploaded", "bytes": size}


def handler(event, context=None):
    action = (event or {}).get("action")
    try:
        if action == "start":
            return start(event, ddb=boto3.client("dynamodb"), lam=boto3.client("lambda"))
        if action == "run":
            return run(event, ddb=boto3.client("dynamodb"), s3=boto3.client("s3"))
    except ImportRefused as exc:
        return {"error": "import_refused", "message": str(exc)}
    return {"error": "bad_request", "message": "Unknown action."}
