"""Core pipeline tests: storage dedup, ingest, metadata, search, auth, fixity.

These run against a throwaway data directory so they never touch a real
repository. Run with:  python -m pytest -q
"""
import io
import json
import os
import tempfile
import uuid
import csv
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ["KEEPSTACK_DATA_DIR"] = tempfile.mkdtemp(prefix="keepstack-test-")
os.environ["KEEPSTACK_AI_ENABLED"] = "false"

from PIL import Image  # noqa: E402

from keepstack import ai, ingest, ocr, search, standards, storage, thumbnails, vision  # noqa: E402
from keepstack.auth import (hash_password, make_token, role_at_least,  # noqa: E402
                         verify_password, verify_token)
from keepstack.db import get_conn, init_db  # noqa: E402
from keepstack.app import app  # noqa: E402


def _img_bytes(color=(90, 130, 240), size=(400, 300)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def _xmp_img_bytes():
    xmp = """<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
           xmlns:dc="http://purl.org/dc/elements/1.1/"
           xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">
    <rdf:Description>
      <dc:title><rdf:Alt><rdf:li xml:lang="x-default">XMP Harbor Archive</rdf:li></rdf:Alt></dc:title>
      <dc:description><rdf:Alt><rdf:li xml:lang="x-default">NeedleMuseum catalog caption</rdf:li></rdf:Alt></dc:description>
      <dc:creator><rdf:Seq><rdf:li>Ada Archivist</rdf:li></rdf:Seq></dc:creator>
      <dc:subject><rdf:Bag><rdf:li>estuaries</rdf:li><rdf:li>tidal maps</rdf:li></rdf:Bag></dc:subject>
      <dc:publisher>NeedleMuseum Press</dc:publisher>
      <dc:date>2026-07-02</dc:date>
      <dc:rights>Creative Commons Test License</dc:rights>
      <photoshop:Credit>Archive Credit Line</photoshop:Credit>
    </rdf:Description>
  </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""
    buf = io.BytesIO()
    Image.new("RGB", (180, 120), (20, 90, 130)).save(buf, format="JPEG", xmp=xmp.encode("utf-8"))
    return buf.getvalue()


def _split_img_bytes():
    buf = io.BytesIO()
    img = Image.new("RGB", (100, 60), (20, 40, 80))
    for x in range(100):
        for y in range(60):
            img.putpixel((x, y), (220, 30, 30) if x < 50 else (30, 180, 80))
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _asset_with_tags(title, tags):
    seed = sum(ord(char) for char in title) + get_conn().execute(
        "SELECT COALESCE(MAX(id), 0) FROM assets"
    ).fetchone()[0] * 17
    color = ((seed * 3) % 240 + 1, (seed * 5) % 240 + 1, (seed * 7) % 240 + 1)
    asset = ingest.ingest_stream(io.BytesIO(_img_bytes(color=color)), f"{title.lower().replace(' ', '_')}.jpg",
                                 title=title)
    conn = get_conn()
    for name in tags:
        conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
        tag_id = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()["id"]
        conn.execute("INSERT OR IGNORE INTO asset_tags (asset_id, tag_id) VALUES (?, ?)",
                     (asset["id"], tag_id))
    conn.commit()
    return asset


def _filter_fixture():
    conn = get_conn()
    suffix = conn.execute("SELECT COALESCE(MAX(id), 0) FROM assets").fetchone()[0]
    red = f"query-red-{suffix}"
    blue = f"query-blue-{suffix}"
    green = f"query-green-{suffix}"
    first = _asset_with_tags("Filter Alpha", [red, blue])
    second = _asset_with_tags("Filter Beta", [red, green])
    third = _asset_with_tags("Filter Gamma", [blue, green])
    collection_id = conn.execute(
        "INSERT INTO collections (uuid, name, kind, created_at) VALUES (?, ?, 'folder', ?)",
        (str(uuid.uuid4()), "Filter Collection", "2026-01-01T00:00:00Z"),
    ).lastrowid
    conn.executemany(
        "INSERT INTO collection_assets (collection_id, asset_id) VALUES (?, ?)",
        [(collection_id, first["id"]), (collection_id, second["id"])],
    )
    conn.commit()
    return first, second, third, collection_id, red, blue, green


@pytest.fixture
def api_client():
    with TestClient(app) as client:
        response = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        assert response.status_code == 200
        client.headers.update({"Authorization": f"Bearer {response.json()['token']}"})
        yield client


def setup_module(_):
    init_db()


def test_password_hashing():
    h = hash_password("s3cret")
    assert verify_password("s3cret", h)
    assert not verify_password("wrong", h)


def test_token_roundtrip():
    tok = make_token(42, "admin")
    payload = verify_token(tok)
    assert payload["sub"] == 42 and payload["role"] == "admin"
    assert verify_token(tok + "x") is None


def test_role_hierarchy():
    assert role_at_least("admin", "viewer")
    assert role_at_least("editor", "contributor")
    assert not role_at_least("viewer", "editor")


def test_ingest_creates_asset_with_dimensions_and_thumb():
    a = ingest.ingest_stream(io.BytesIO(_img_bytes()), "skyline.jpg")
    assert a["media_type"] == "image"
    assert a["width"] == 400 and a["height"] == 300
    assert a["sha256"] and storage.blob_path(a["storage_key"]).exists()
    assert storage.thumb_path(a["thumb_key"]).exists()


def test_content_addressable_dedup():
    data = _img_bytes(color=(10, 200, 120), size=(256, 256))
    first = ingest.ingest_stream(io.BytesIO(data), "dup_a.jpg")
    second = ingest.ingest_stream(io.BytesIO(data), "dup_b.jpg")
    assert second.get("duplicate") is True
    assert first["sha256"] == second["sha256"]


def test_keyword_search_finds_by_title():
    ingest.ingest_stream(io.BytesIO(_img_bytes(color=(200, 50, 90), size=(420, 260))),
                         "unique_harbor_photo.jpg", title="Unique Harbor Photo")
    res = search.search(q="harbor")
    assert res["total"] >= 1
    assert any("harbor" in (i["title"] or "").lower() for i in res["items"])


def test_tag_and_collection_filters_use_existing_relations():
    first, second, third, collection_id, red, _, _ = _filter_fixture()

    by_tag = search.search(tag=red)
    assert {item["id"] for item in by_tag["items"]} == {first["id"], second["id"]}

    by_collection = search.search(collection_id=collection_id)
    assert {item["id"] for item in by_collection["items"]} == {first["id"], second["id"]}


def test_combined_tag_filters_use_and_and_exclusion_semantics():
    first, second, third, _, red, blue, green = _filter_fixture()

    included = search.search(include_tag=[red, blue])
    assert [item["id"] for item in included["items"]] == [first["id"]]

    excluded = search.search(include_tag=red, exclude_tag=[green])
    assert [item["id"] for item in excluded["items"]] == [first["id"]]

    assert search.search(include_tag="missing-tag")["total"] == 0
    assert search.search(exclude_tag="missing-tag")["total"] == search.search()["total"]
    assert search.search(include_tag="red", exclude_tag="red")["total"] == 0
    assert search.search(include_tag=[red, red])["total"] == 2
    assert {item["id"] for item in search.search(tag=red)["items"]} == {
        first["id"], second["id"]
    }
    assert third["id"] not in {item["id"] for item in included["items"]}


def test_search_ignores_non_active_status_argument():
    asset = _asset_with_tags("Deleted Filter Asset", ["status-check"])
    conn = get_conn()
    conn.execute("UPDATE assets SET status = 'deleted' WHERE id = ?", (asset["id"],))
    conn.commit()

    assert asset["id"] not in {item["id"] for item in search.search(status="deleted")["items"]}
    assert search.search(status="deleted")["total"] == search.search()["total"]


def test_sort_orders_are_stable_with_id_tiebreaker():
    assets = [_asset_with_tags(f"Stable {letter}", []) for letter in ("A", "B", "C")]
    conn = get_conn()
    ids = [asset["id"] for asset in assets]
    conn.executemany(
        "UPDATE assets SET title = 'Stable', size = 123, created_at = '2026-01-01T00:00:00Z' WHERE id = ?",
        [(asset_id,) for asset_id in ids],
    )
    for asset_id in ids:
        ingest.reindex_fts(asset_id)
    conn.commit()

    assert [item["id"] for item in search.search(q="stable", sort="newest")["items"]] == list(reversed(ids))
    assert [item["id"] for item in search.search(q="stable", sort="oldest")["items"]] == ids
    assert [item["id"] for item in search.search(q="stable", sort="name")["items"]] == ids
    assert [item["id"] for item in search.search(q="stable", sort="largest")["items"]] == list(reversed(ids))


def test_keyword_search_honors_requested_sort():
    first = _asset_with_tags("Alpha ranked result", [])
    second = _asset_with_tags("Zulu ranked result", [])

    result = search.search(q="ranked", sort="name")
    matching = [item["id"] for item in result["items"] if item["id"] in {first["id"], second["id"]}]
    assert matching == [first["id"], second["id"]]


def test_total_matches_filtered_pages_without_duplicates():
    first, second, _, _, red, _, _ = _filter_fixture()
    result = search.search(include_tag=[red], limit=1, offset=0)
    next_page = search.search(include_tag=[red], limit=1, offset=1)

    assert result["total"] == 2
    assert len(result["items"]) == 1
    assert len(next_page["items"]) == 1
    assert result["items"][0]["id"] != next_page["items"][0]["id"]
    assert {result["items"][0]["id"], next_page["items"][0]["id"]} == {first["id"], second["id"]}


def test_assets_api_exposes_combined_filters_and_validates_paging(api_client):
    first, second, third, collection_id, red, blue, green = _filter_fixture()
    params = [("include_tag", red), ("include_tag", blue), ("exclude_tag", green)]
    response = api_client.get("/api/assets", params=params)
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [first["id"]]
    assert third["id"] not in {item["id"] for item in response.json()["items"]}

    legacy = api_client.get("/api/assets", params={"tag": red, "collection_id": collection_id})
    assert {item["id"] for item in legacy.json()["items"]} == {first["id"], second["id"]}
    assert api_client.get("/api/assets?status=deleted").json()["total"] == api_client.get("/api/assets").json()["total"]
    assert api_client.get("/api/assets?limit=0").status_code == 422
    assert api_client.get("/api/assets?offset=-1").status_code == 422


def test_export_route_requires_auth_and_is_before_uuid_route(api_client):
    from keepstack.app import app as application

    with TestClient(application) as anonymous:
        response = anonymous.get("/api/assets/export")
        assert response.status_code == 401

    response = api_client.get("/api/assets/export")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"] == 'attachment; filename="assets-export.csv"'


def test_export_has_fixed_header_for_empty_results(api_client):
    response = api_client.get("/api/assets/export", params={"include_tag": "does-not-exist"})
    assert response.status_code == 200
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert rows == [["uuid", "title", "description", "filename", "media_type", "tags", "created_at"]]


def test_export_contains_all_tags_and_matches_paginated_list(api_client):
    first, second, _, _, red, blue, _ = _filter_fixture()
    conn = get_conn()
    for name in ("zeta", "alpha"):
        conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
        tag_id = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()["id"]
        conn.execute("INSERT OR IGNORE INTO asset_tags (asset_id, tag_id) VALUES (?, ?)",
                     (first["id"], tag_id))
    conn.commit()

    pages = []
    for offset in (0, 1):
        page = api_client.get("/api/assets", params={"tag": red, "limit": 1, "offset": offset})
        pages.extend(item["uuid"] for item in page.json()["items"])
    response = api_client.get("/api/assets/export", params={"tag": red, "limit": 1, "offset": 1})
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert [row["uuid"] for row in rows] == pages
    first_row = next(row for row in rows if row["uuid"] == first["uuid"])
    expected_tags = [row["name"] for row in conn.execute(
        "SELECT t.name FROM asset_tags at JOIN tags t ON t.id = at.tag_id "
        "WHERE at.asset_id = ? ORDER BY t.name", (first["id"],)
    )]
    assert first_row["tags"] == ", ".join(expected_tags)
    assert set(pages) == {first["uuid"], second["uuid"]}


def test_export_escapes_special_characters_and_formula_prefixes(api_client):
    asset = _asset_with_tags("CSV Special", ["csv-tag"])
    conn = get_conn()
    conn.execute(
        "UPDATE assets SET title = ?, description = ?, filename = ? WHERE id = ?",
        (" \t=SUM(A1:A2)", "\n+secret,\"value\"", "line\nfile,\".jpg", asset["id"]),
    )
    conn.commit()

    response = api_client.get("/api/assets/export", params={"tag": "csv-tag"})
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert rows[0]["title"] == "' \t=SUM(A1:A2)"
    assert rows[0]["description"] == "'\n+secret,\"value\""
    assert rows[0]["filename"] == "line\nfile,\".jpg"
    stored = conn.execute("SELECT title, description, filename FROM assets WHERE id = ?", (asset["id"],)).fetchone()
    assert stored["title"] == " \t=SUM(A1:A2)"
    assert stored["description"] == "\n+secret,\"value\""


def test_semantic_search_returns_ranked_results():
    ingest.ingest_stream(io.BytesIO(_img_bytes(color=(40, 150, 90), size=(330, 500))),
                         "mountain_trail.jpg", title="Mountain trail in the alpine forest")
    res = search.search(q="alpine forest trail", mode="semantic")
    assert res["mode"] == "semantic"
    assert res["total"] >= 1
    # scores should be present and sorted descending
    scores = [i.get("score", 0) for i in res["items"]]
    assert scores == sorted(scores, reverse=True)


def test_embedding_similarity_is_symmetric_and_bounded():
    v = ai.embed("a civic poster about public transit")
    assert 0.99 <= ai.cosine(v, v) <= 1.01
    other = ai.embed("a watershed environmental survey diagram")
    assert -1.01 <= ai.cosine(v, other) <= 1.01


def test_fixity_detects_intact_and_corruption():
    a = ingest.ingest_stream(io.BytesIO(_img_bytes(size=(120, 120))), "fixity.jpg")
    assert storage.verify_fixity(a["storage_key"], a["sha256"]) is True
    # corrupt the blob and confirm the check fails
    storage.blob_path(a["storage_key"]).write_bytes(b"tampered")
    assert storage.verify_fixity(a["storage_key"], a["sha256"]) is False


def test_gc_removes_blob_after_asset_delete():
    a = ingest.ingest_stream(io.BytesIO(_img_bytes(color=(5, 20, 250), size=(111, 111))), "gc-delete.jpg")
    path = storage.blob_path(a["storage_key"])
    assert path.exists()

    conn = get_conn()
    conn.execute("UPDATE assets SET status = 'deleted' WHERE id = ?", (a["id"],))
    conn.commit()

    result = storage.collect_orphan_blobs()

    assert result["removed"] >= 1
    assert not path.exists()


def test_gc_keeps_active_asset_versions():
    a = ingest.ingest_stream(io.BytesIO(_img_bytes(color=(250, 20, 5), size=(112, 112))), "gc-version.jpg")
    old_key = a["storage_key"]
    _new_sha, new_key, new_size = storage.store_bytes(b"replacement version", "txt")

    conn = get_conn()
    conn.execute(
        "INSERT INTO asset_versions (asset_id, version_no, sha256, storage_key, size, note, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (a["id"], 1, a["sha256"], old_key, a["size"], "previous current", "2026-07-01T00:00:00Z"),
    )
    conn.execute(
        "UPDATE assets SET storage_key = ?, size = ? WHERE id = ?",
        (new_key, new_size, a["id"]),
    )
    conn.commit()

    result = storage.collect_orphan_blobs()

    assert old_key not in {b["key"] for b in result["blobs"]}
    assert storage.blob_path(old_key).exists()
    assert storage.blob_path(new_key).exists()


def test_dublin_core_mapping():
    a = ingest.ingest_stream(io.BytesIO(_img_bytes(color=(120, 90, 210), size=(360, 360))),
                             "dc_test.jpg", title="DC Test")
    dc = standards.dublin_core(a)
    assert dc["title"] == "DC Test"
    assert dc["type"] == "image"
    assert dc["identifier"] == a["uuid"]


def test_xmp_fields_seed_catalog_and_search():
    a = ingest.ingest_stream(io.BytesIO(_xmp_img_bytes()), "xmp_harbor.jpg")

    assert a["title"] == "XMP Harbor Archive"
    assert a["description"] == "NeedleMuseum catalog caption"
    assert a["dc_creator"] == "Ada Archivist"
    assert a["dc_subject"] == "estuaries, tidal maps"
    assert a["dc_publisher"] == "NeedleMuseum Press"
    assert a["dc_date"] == "2026-07-02"
    assert a["rights_statement"] == "Creative Commons Test License"
    assert a["credit"] == "Archive Credit Line"

    dc = standards.dublin_core(a)
    assert dc["publisher"] == "NeedleMuseum Press"

    meta = get_conn().execute("SELECT xmp_json FROM asset_metadata WHERE asset_id = ?", (a["id"],)).fetchone()
    xmp = json.loads(meta["xmp_json"])
    assert xmp["fields"]["dc:publisher"] == "NeedleMuseum Press"

    res = search.search(q="NeedleMuseum")
    assert any(i["uuid"] == a["uuid"] for i in res["items"])


def test_iiif_info_advertises_level_2():
    info = standards.iiif_info({"uuid": "asset-1", "width": 100, "height": 60})
    assert info["profile"] == "level2"
    assert info["tiles"][0]["width"] == 512


def test_iiif_rendition_crops_and_rotates():
    sha, key, _ = storage.store_bytes(_split_img_bytes(), "jpg")

    data = thumbnails.iiif_rendition(sha, key, "image", "10,20,30,20", "full", "90")
    img = Image.open(io.BytesIO(data))

    assert img.size == (20, 30)


def test_iiif_rendition_supports_percent_region_and_best_fit_size():
    sha, key, _ = storage.store_bytes(_split_img_bytes(), "jpg")

    data = thumbnails.iiif_rendition(sha, key, "image", "pct:0,0,50,100", "!25,25", "0")
    img = Image.open(io.BytesIO(data))

    assert img.size == (21, 25)


def test_oai_identify_is_valid_xml():
    body, status = standards.oai_response({"verb": "Identify"})
    assert status == 200
    assert "<repositoryName>" in body and "OAI-PMH" in body


def test_login_throttle_locks_success_clears_and_expires(monkeypatch):
    from keepstack import auth
    from keepstack.config import config
    monkeypatch.setattr(config, "login_max_attempts", 3)
    monkeypatch.setattr(config, "login_max_attempts_per_ip", 100)  # isolate the pair bucket
    monkeypatch.setattr(config, "login_lockout_seconds", 60)
    auth.reset_login_throttle()
    user, ip = "admin", "203.0.113.9"

    # First two failures do not lock; the third trips it.
    assert auth.note_login_failure(user, ip, now=1000) is False
    assert auth.note_login_failure(user, ip, now=1000) is False
    assert auth.note_login_failure(user, ip, now=1000) is True
    assert auth.login_locked(user, ip, now=1000) > 0
    assert auth.login_locked(user, "198.51.100.4", now=1000) == 0  # a different IP is open

    # A successful login clears an ACTIVE lockout (not just an empty bucket).
    auth.note_login_success(user, ip)
    assert auth.login_locked(user, ip, now=1000) == 0

    # A fresh lockout later expires once the window passes.
    for _ in range(3):
        auth.note_login_failure(user, ip, now=2000)
    assert auth.login_locked(user, ip, now=2000) > 0
    assert auth.login_locked(user, ip, now=2000 + 61) == 0


def test_login_throttle_per_ip_catches_username_spray(monkeypatch):
    from keepstack import auth
    from keepstack.config import config
    monkeypatch.setattr(config, "login_max_attempts", 100)  # pair bucket effectively off
    monkeypatch.setattr(config, "login_max_attempts_per_ip", 4)
    monkeypatch.setattr(config, "login_lockout_seconds", 60)
    auth.reset_login_throttle()
    ip = "203.0.113.50"
    # Every username is distinct, so no pair bucket ever trips, but the per-IP
    # bucket does after four sprayed attempts, locking the whole source IP.
    for i in range(4):
        assert auth.login_locked(f"user{i}", ip, now=500) == 0
        auth.note_login_failure(f"user{i}", ip, now=500)
    assert auth.login_locked("someone-else", ip, now=500) > 0


def test_client_ip_ignores_spoofed_xff(monkeypatch):
    from keepstack.app import client_ip
    from keepstack.config import config

    class _Req:
        def __init__(self, peer, xff=None):
            self.client = type("C", (), {"host": peer})()
            self.headers = {"X-Forwarded-For": xff} if xff else {}

    # No trusted proxies: X-Forwarded-For is ignored, the real peer wins.
    monkeypatch.setattr(config, "trusted_proxies", [])
    assert client_ip(_Req("198.51.100.7", xff="1.2.3.4")) == "198.51.100.7"

    # Behind a trusted proxy: the right-most non-proxy hop is the client.
    monkeypatch.setattr(config, "trusted_proxies", ["10.0.0.0/8"])
    assert client_ip(_Req("10.0.0.9", xff="9.9.9.9, 10.0.0.5")) == "9.9.9.9"
    # An untrusted direct peer still cannot spoof its way past.
    assert client_ip(_Req("203.0.113.1", xff="9.9.9.9")) == "203.0.113.1"


def test_iiif_manifest_shape():
    a = ingest.ingest_stream(io.BytesIO(_img_bytes(size=(300, 200))),
                             "manifest_test.jpg", title="Manifest Test")
    m = standards.iiif_manifest(a)
    assert m["type"] == "Manifest"
    assert m["@context"].endswith("presentation/3/context.json")
    assert m["label"]["none"] == ["Manifest Test"]

    canvas = m["items"][0]
    assert canvas["type"] == "Canvas"
    assert canvas["width"] == 300 and canvas["height"] == 200

    anno = canvas["items"][0]["items"][0]
    assert anno["motivation"] == "painting"
    assert anno["body"]["id"].endswith("/full/max/0/default.jpg")
    service = anno["body"]["service"][0]
    assert service["type"] == "ImageService3"
    assert service["id"].endswith(f"/iiif/3/{a['uuid']}")


@pytest.mark.skipif(not vision.ready(), reason="local vision model not installed")
def test_local_clip_cross_modal_similarity():
    from PIL import ImageDraw, ImageFont
    data_dir = Path(os.environ["KEEPSTACK_DATA_DIR"])

    page = Image.new("RGB", (448, 448), (250, 250, 250))
    draw = ImageDraw.Draw(page)
    try:
        font = ImageFont.truetype("arial.ttf", 28)
    except Exception:
        font = ImageFont.load_default(size=28)
    for i in range(12):
        draw.text((20, 20 + i * 36), "Quarterly report on estuary water quality.", font=font, fill=(20, 20, 20))
    page_path = data_dir / "clip_textpage.png"
    page.save(page_path)
    color_path = data_dir / "clip_colorfield.png"
    Image.new("RGB", (448, 448), (215, 30, 30)).save(color_path)

    tvec = vision.embed_text("a page of printed text")
    pvec = vision.embed_image(page_path)
    cvec = vision.embed_image(color_path)

    assert tvec and pvec and cvec
    assert ai.cosine(tvec, pvec) > ai.cosine(tvec, cvec)


@pytest.mark.skipif(not ocr.available(), reason="tesseract binary not installed")
def test_ocr_makes_image_text_searchable():
    from PIL import ImageDraw, ImageFont
    img = Image.new("RGB", (900, 240), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 96)
    except Exception:
        font = ImageFont.load_default(size=96)
    draw.text((40, 60), "QUILLFEATHER ARCHIVE", font=font, fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    a = ingest.ingest_stream(io.BytesIO(buf.getvalue()), "ocr_sample.png")

    res = search.search(q="quillfeather")
    assert any(i["uuid"] == a["uuid"] for i in res["items"])


def test_version_endpoint_reports_name_and_version():
    from keepstack.app import version
    payload = version()
    assert payload["name"] == "keepstack"
    assert payload["version"]
