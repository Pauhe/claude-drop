import io
import threading

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import Settings
from app.main import create_app


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(Settings(root=tmp_path))) as c:
        yield c


def upload(client, files):
    return client.post("/api/uploads", files=files)


def stored(client):
    """Read through the store: the listing route arrives in Task 7, and a
    task's tests must pass at its own commit."""
    return client.app.state.store.list(limit=500).drops


def test_upload_returns_a_batch_and_receipts(client, png_bytes):
    body = upload(client, [("files", ("shot.png", png_bytes, "image/png"))]).json()
    assert len(body["batch"]) == 8
    assert len(body["accepted"]) == 1
    assert body["rejected"] == []
    assert body["accepted"][0]["kind"] == "image"
    assert "view_png" in body["accepted"][0]["variants"]


def test_one_request_shares_one_batch(client, png_bytes, jpeg_bytes):
    body = upload(client, [
        ("files", ("a.png", png_bytes, "image/png")),
        ("files", ("b.jpg", jpeg_bytes, "image/jpeg")),
    ]).json()
    assert len(body["accepted"]) == 2
    assert {d.batch for d in stored(client)} == {body["batch"]}


def test_an_oversized_file_is_rejected_before_it_is_decoded(tmp_path, png_bytes):
    app = create_app(Settings(root=tmp_path, max_file_bytes=len(png_bytes) - 1))
    with TestClient(app) as client:
        body = upload(client,
                      [("files", ("shot.png", png_bytes, "image/png"))]).json()
        assert body["accepted"] == []
        assert "byte limit" in body["rejected"][0]["error"]
        assert stored(client) == []


def test_too_many_files_is_refused(tmp_path, png_bytes):
    app = create_app(Settings(root=tmp_path, max_files_per_request=2))
    with TestClient(app) as client:
        response = upload(client, [
            ("files", (f"{i}.png", png_bytes, "image/png")) for i in range(3)
        ])
        assert response.status_code == 413


def test_a_non_file_field_named_files_is_ignored(client, png_bytes):
    response = client.post(
        "/api/uploads",
        data={"files": "not a file"},
        files=[("files", ("a.png", png_bytes, "image/png"))],
    )
    assert response.status_code == 200
    assert len(response.json()["accepted"]) == 1


def test_a_request_with_no_files_is_400(client):
    response = client.post("/api/uploads", data={"other": "x"})
    assert response.status_code == 400


def test_a_non_image_is_stored_raw(client):
    body = upload(client, [("files", ("notes.txt", b"hello", "text/plain"))]).json()
    assert body["accepted"][0]["kind"] == "raw"
    assert body["accepted"][0]["variants"] == ["orig"]


def test_a_quota_rejection_is_a_receipt_not_a_failed_request(tmp_path, png_bytes):
    app = create_app(Settings(root=tmp_path, quota_bytes=1))
    with TestClient(app) as client:
        response = upload(client, [("files", ("a.png", png_bytes, "image/png"))])
        assert response.status_code == 200
        body = response.json()
        assert body["accepted"] == []
        assert "quota" in body["rejected"][0]["error"]


def test_a_corrupt_image_is_accepted_and_marked_failed(client, png_bytes):
    body = upload(client, [("files", ("x.png", png_bytes[:40], "image/png"))]).json()
    assert body["accepted"][0]["kind"] == "failed"


def test_batch_ids_differ_between_requests(client, png_bytes):
    first = upload(client, [("files", ("a.png", png_bytes, "image/png"))]).json()
    second = upload(client, [("files", ("b.png", png_bytes, "image/png"))]).json()
    assert first["batch"] != second["batch"]


def test_a_retried_upload_creates_a_second_batch(client, png_bytes):
    """Documented behaviour, not a bug: a lost response followed by a retry
    produces duplicate drops in a new batch, which the user deletes in the UI.
    Deduplicating would need client-generated idempotency keys."""
    first = upload(client, [("files", ("a.png", png_bytes, "image/png"))]).json()
    second = upload(client, [("files", ("a.png", png_bytes, "image/png"))]).json()
    assert first["batch"] != second["batch"]
    assert len(stored(client)) == 2


def test_decoding_is_bounded_by_the_semaphore(tmp_path, png_bytes):
    """The bound must be the semaphore, not the arrival rate."""
    app = create_app(Settings(root=tmp_path, max_concurrent_decodes=2))
    peak = 0
    current = 0
    lock = threading.Lock()
    real = app.state.decode_slots

    class Counting:
        def __enter__(self):
            nonlocal peak, current
            real.acquire()
            with lock:
                current += 1
                peak = max(peak, current)
            return self

        def __exit__(self, *exc):
            nonlocal current
            with lock:
                current -= 1
            real.release()

    app.state.decode_slots = Counting()
    with TestClient(app) as client:
        threads = [threading.Thread(target=lambda: client.post(
            "/api/uploads",
            files=[("files", ("a.png", png_bytes, "image/png"))]))
            for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert peak <= 2


# Audit finding 4: a public web page opened on a tailnet device could post a
# form here and make its image the "latest" drop an agent pulls. Browsers
# always send Origin on such a POST; the CLI sends none.
# The proxy forwards the routed host; TestClient sends "testserver".
SITE = "http://testserver"


@pytest.mark.parametrize("origin", ["https://evil.example", "null",
                                    "http://testserver.evil.example",
                                    "http://testserver:8080"])
def test_a_cross_site_upload_is_refused_and_stores_nothing(client, png_bytes, origin):
    response = client.post("/api/uploads", headers={"Origin": origin},
                           files=[("files", ("x.png", png_bytes, "image/png"))])
    assert response.status_code == 403
    assert stored(client) == []


def test_the_web_page_itself_may_upload(client, png_bytes):
    response = client.post("/api/uploads", headers={"Origin": SITE},
                           files=[("files", ("x.png", png_bytes, "image/png"))])
    assert response.status_code == 200
    assert len(stored(client)) == 1


def test_a_page_on_a_different_host_is_refused_even_if_routed_here(client, png_bytes):
    response = client.post("/api/uploads",
                           headers={"Origin": "https://drop.example.ts.net",
                                    "Host": "claude-drop:8000"},
                           files=[("files", ("x.png", png_bytes, "image/png"))])
    assert response.status_code == 403


# Behind a reverse proxy that does not forward the browser's Host (plain
# Nginx proxy_pass sends the upstream's "claude-drop:8000"), Origin and Host
# never match. Browsers since 2023 say directly whether a request is
# same-origin, in a header a page cannot set.
@pytest.mark.parametrize("site", ["same-origin", "none"])
def test_the_web_page_may_upload_through_a_proxy_that_rewrites_host(client, png_bytes, site):
    response = client.post("/api/uploads",
                           headers={"Origin": "https://drop.example.ts.net",
                                    "Host": "claude-drop:8000",
                                    "Sec-Fetch-Site": site},
                           files=[("files", ("x.png", png_bytes, "image/png"))])
    assert response.status_code == 200


# same-site matters here: every tailnet service shares *.ts.net.
@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_a_browser_saying_cross_site_is_refused_even_with_a_matching_origin(
        client, png_bytes, site):
    response = client.post("/api/uploads",
                           headers={"Origin": SITE, "Sec-Fetch-Site": site},
                           files=[("files", ("x.png", png_bytes, "image/png"))])
    assert response.status_code == 403
    assert stored(client) == []


def test_the_stored_original_carries_no_gps(client):
    from tests.test_images_scrub import GPS_IFD, located

    body = upload(client, [("files", ("photo.jpg", located("JPEG"), "image/jpeg"))]).json()
    drop_id = body["accepted"][0]["id"]
    original = client.get(f"/api/drops/{drop_id}/orig").content
    with Image.open(io.BytesIO(original)) as img:
        assert not img.getexif().get_ifd(GPS_IFD)
