"""Unit tests for video_import/handler.py. Run: python3 -m pytest test/test_video_import.py"""
import io
import json
import socket
import sys
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "video_import"))
import handler as vi  # noqa: E402

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 52
PUBLIC = lambda host, port: [(socket.AF_INET, 1, 6, "", ("93.184.216.34", port))]  # noqa: E731


def headers(**values):
    msg = Message()
    for name, value in values.items():
        msg[name.replace("_", "-")] = value
    return msg


class Response(io.BytesIO):
    def __init__(self, body, **hdrs):
        super().__init__(body)
        self.headers = headers(**hdrs)


class S3:
    def __init__(self):
        self.parts, self.completed, self.aborted, self.created = [], False, False, None

    def create_multipart_upload(self, **kw):
        self.created = kw
        return {"UploadId": "u1"}

    def upload_part(self, **kw):
        self.parts.append(len(kw["Body"]))
        return {"ETag": f"e{kw['PartNumber']}"}

    def complete_multipart_upload(self, **kw):
        self.completed = kw["MultipartUpload"]["Parts"]

    def abort_multipart_upload(self, **kw):
        self.aborted = True


class Ddb:
    def __init__(self):
        self.rows = []

    def put_item(self, TableName, Item):
        self.rows.append({k: list(v.values())[0] for k, v in Item.items()})


class Lam:
    def __init__(self):
        self.calls = []

    def invoke(self, **kw):
        self.calls.append(kw)


@pytest.fixture(autouse=True)
def table(monkeypatch):
    monkeypatch.setattr(vi, "PHOTOS_TABLE", "t")
    monkeypatch.setattr(vi, "SOURCE_BUCKET", "src")


@pytest.mark.parametrize("url", ["https://www.youtube.com/watch?v=x", "https://youtu.be/x", "https://vimeo.com/1",
                                 "https://m.tiktok.com/@a/video/1"])
def test_video_pages_are_refused_with_what_to_do_instead(url):
    with pytest.raises(vi.ImportRefused, match="video page, not a video file"):
        vi.check_url(url, resolve=PUBLIC)


@pytest.mark.parametrize("address", ["169.254.169.254", "10.0.0.5", "127.0.0.1", "192.168.1.2", "::1", "fd00::1"])
def test_private_and_metadata_addresses_are_refused(address):
    resolve = lambda host, port: [(socket.AF_INET, 1, 6, "", (address, port))]  # noqa: E731
    with pytest.raises(vi.ImportRefused, match="private address"):
        vi.check_url("https://files.example.com/a.mp4", resolve=resolve)


def test_a_redirect_to_a_private_address_is_refused_before_it_is_fetched():
    fetched = []

    class Opener:
        def open(self, request, timeout):
            fetched.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 302, "Found", headers(Location="http://internal.example/x"), None)

    def resolve(host, port):
        return [(socket.AF_INET, 1, 6, "", ("10.1.2.3" if host == "internal.example" else "93.184.216.34", port))]

    with pytest.raises(vi.ImportRefused, match="private address"):
        vi.open_checked("https://files.example.com/a.mp4", opener=Opener(), resolve=resolve)
    assert fetched == ["https://files.example.com/a.mp4"]


def test_a_video_streams_in_parts_with_the_upload_metadata(monkeypatch):
    monkeypatch.setattr(vi, "PART_BYTES", 100)
    monkeypatch.setattr(vi, "READ_BYTES", 40)
    s3 = S3()
    size, ext = vi.stream_to_s3(Response(MP4 + b"x" * 250, Content_Type="video/mp4"), s3=s3, bucket="src",
                                key="videos/abc/original", metadata={"id": "abc"})
    assert (size, ext) == (len(MP4) + 250, "mp4")
    assert s3.created["Key"] == "videos/abc/original.mp4" and s3.created["ContentType"] == "video/mp4"
    assert sum(s3.parts) == size and [p["PartNumber"] for p in s3.completed] == list(range(1, len(s3.parts) + 1))
    assert not s3.aborted


def test_a_web_page_or_another_format_is_refused_before_any_upload():
    s3 = S3()
    with pytest.raises(vi.ImportRefused, match="web page"):
        vi.stream_to_s3(Response(b"<html>", Content_Type="text/html"), s3=s3, bucket="b", key="k", metadata={})
    with pytest.raises(vi.ImportRefused, match="isn't an MP4 or WebM"):
        vi.stream_to_s3(Response(b"GIF89a" + b"\x00" * 60, Content_Type="application/octet-stream"), s3=s3,
                        bucket="b", key="k", metadata={})
    assert s3.created is None


def test_an_oversize_video_is_refused_up_front_or_aborted_midway(monkeypatch):
    s3 = S3()
    with pytest.raises(vi.ImportRefused, match="limit"):
        vi.stream_to_s3(Response(MP4, Content_Type="video/mp4", Content_Length="999999"), s3=s3, bucket="b",
                        key="k", metadata={}, max_bytes=1000)
    assert s3.created is None
    monkeypatch.setattr(vi, "READ_BYTES", 100)
    with pytest.raises(vi.ImportRefused, match="over the"):
        vi.stream_to_s3(Response(MP4 + b"x" * 5000, Content_Type="video/mp4"), s3=s3, bucket="b", key="k",
                        metadata={}, max_bytes=1000)
    assert s3.aborted


def test_start_requires_rights_and_hands_off_without_a_url_in_the_status(monkeypatch):
    ddb, lam = Ddb(), Lam()
    with pytest.raises(vi.ImportRefused, match="own this video"):
        vi.start({"url": "https://files.example.com/a.mp4", "tenant_id": "t"}, ddb=ddb, lam=lam, resolve=PUBLIC)
    out = vi.start({"url": "https://files.example.com/a.mp4", "tenant_id": "t", "rights_confirmed": True,
                    "base_prefix": "offers"}, ddb=ddb, lam=lam, resolve=PUBLIC)
    assert out["status"] == "pending" and out["baseKey"] == f"offers/{out['id']}/"
    row, = ddb.rows
    assert row["status"] == "pending" and "urls" not in row and row["sourceUrl"].endswith("a.mp4")
    payload = json.loads(lam.calls[0]["Payload"])
    assert lam.calls[0]["InvocationType"] == "Event" and payload["action"] == "run" and payload["id"] == out["id"]


def test_run_writes_an_error_the_tenant_can_read(monkeypatch):
    ddb = Ddb()

    class Opener:
        def open(self, request, timeout):
            return Response(b"<html>", Content_Type="text/html")

    out = vi.run({"id": "i1", "url": "https://files.example.com/a", "tenant_id": "t", "base_key": "videos/i1/",
                  "base_prefix": "videos"}, ddb=ddb, s3=S3(), opener=Opener(), resolve=PUBLIC)
    assert out["status"] == "error"
    assert [row["status"] for row in ddb.rows] == ["importing", "error"]
    assert "web page" in ddb.rows[-1]["error"]


def test_ids_match_the_node_format():
    a, b = vi.generate_id(), vi.generate_id()
    assert len(a) == 11 and a != b and all(ch in vi._ALPHABET for ch in a)
