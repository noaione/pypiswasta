"""Download collection, statistics and shields.io badge endpoints."""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from conftest import (
    ADMIN_USERNAME,
    build_wheel,
    parse_credentials,
    wheel_filename,
)
from pypiswasta.app import create_app
from pypiswasta.cli import main
from pypiswasta.config import MetricsConfig, default_config, render_config, write_config_atomic
from pypiswasta.db import Database
from pypiswasta.metrics import DownloadCounter

FILENAME = "demo-1.0.0-py3-none-any.whl"


def _publish(instance, name: str = "demo", version: str = "1.0.0") -> tuple[str, str]:
    """Upload a wheel, return ``(digest, filename)``; the project stays private."""
    wheel = build_wheel(name, version)
    filename = wheel_filename(name, version)
    response = instance.upload(wheel, filename)
    assert response.status_code == 200, response.text
    return response.json()["sha256"], filename


def _make_public(instance, name: str = "demo") -> None:
    response = instance.client.patch(
        f"/api/admin/packages/{name}",
        json={"private": False},
        auth=instance.auth("admin"),
    )
    assert response.status_code == 200, response.text


def _publish_public(instance, name: str = "demo", version: str = "1.0.0") -> tuple[str, str]:
    digest, filename = _publish(instance, name, version)
    _make_public(instance, name)
    return digest, filename


def _download(instance, digest: str, filename: str) -> None:
    response = instance.client.get(f"/files/{digest}/{filename}")
    assert response.status_code == 200, response.text


# --------------------------------------------------------------------------- #
# counting rules
# --------------------------------------------------------------------------- #


def test_counts_unconditional_get_but_not_head_or_sidecar(instance) -> None:
    digest, filename = _publish_public(instance)

    _download(instance, digest, filename)
    _download(instance, digest, filename)
    assert instance.client.head(f"/files/{digest}/{filename}").status_code == 200
    assert instance.client.get(f"/files/{digest}/{filename}.metadata").status_code == 200

    payload = instance.client.get("/api/stats/demo").json()
    assert payload["downloads"] == 2
    assert payload["files"] == [
        {"filename": filename, "version": "1.0.0", "downloads": 2, "yanked": False},
    ]


def test_private_downloads_count_but_public_statistics_hide_the_project(instance) -> None:
    digest, filename = _publish(instance, "secret")

    allowed = instance.client.get(f"/private/files/{digest}/{filename}", auth=instance.auth("reader"))
    assert allowed.status_code == 200

    # Public statistics and badges never reveal a private project, even to a
    # caller that presents reader credentials.
    for url in ("/api/stats/secret", "/api/badges/downloads/secret", "/api/badges/version/secret"):
        assert instance.client.get(url).status_code == 404, url
        assert instance.client.get(url, auth=instance.auth("reader")).status_code == 404, url

    # The admin listing still reports the count.
    packages = instance.client.get("/api/admin/packages", auth=instance.auth("admin")).json()["packages"]
    assert packages[0]["downloads"] == 1
    assert packages[0]["files"][0]["downloads"] == 1


def test_unknown_project_and_unknown_badge_metric_are_not_found(instance) -> None:
    assert instance.client.get("/api/stats/absent").status_code == 404
    _publish_public(instance)
    assert instance.client.get("/api/badges/stars/demo").status_code == 404


# --------------------------------------------------------------------------- #
# statistics payload and badges
# --------------------------------------------------------------------------- #


def test_statistics_include_versions_and_skip_yanked_for_latest(instance) -> None:
    digest_one, filename_one = _publish_public(instance, "demo", "1.0.0")
    digest_two, filename_two = _publish(instance, "demo", "2.0.0")
    _download(instance, digest_one, filename_one)
    _download(instance, digest_two, filename_two)
    _download(instance, digest_two, filename_two)

    database = instance.client.app.state.database
    package = database.get_package("demo")
    assert package is not None
    with database.write() as conn:
        assert database.set_release_yanked(conn, package["id"], "2.0.0", reason="broken")

    payload = instance.client.get("/api/stats/demo").json()
    assert payload["name"] == "demo"
    assert payload["downloads"] == 3
    assert payload["latest_version"] == "1.0.0"
    assert payload["versions"] == [
        {"version": "1.0.0", "downloads": 1, "yanked": False},
        {"version": "2.0.0", "downloads": 2, "yanked": True},
    ]
    assert payload["files"] == [
        {"filename": filename_two, "version": "2.0.0", "downloads": 2, "yanked": True},
        {"filename": filename_one, "version": "1.0.0", "downloads": 1, "yanked": False},
    ]


def test_shields_badge_documents_a_public_project(instance) -> None:
    digest, filename = _publish_public(instance)
    for _ in range(3):
        _download(instance, digest, filename)

    downloads = instance.client.get("/api/badges/downloads/demo")
    assert downloads.status_code == 200
    assert downloads.headers["cache-control"] == "no-cache, must-revalidate"
    assert downloads.json() == {
        "schemaVersion": 1,
        "label": "downloads",
        "message": 3,
        "color": "blue",
    }

    version = instance.client.get("/api/badges/version/demo")
    assert version.status_code == 200
    assert version.json() == {
        "schemaVersion": 1,
        "label": "version",
        "message": "1.0.0",
        "color": "blue",
    }


# --------------------------------------------------------------------------- #
# buffering and persistence
# --------------------------------------------------------------------------- #


def test_flush_persists_buffered_hits_and_counts_survive_file_deletion(instance) -> None:
    digest, filename = _publish_public(instance)
    _download(instance, digest, filename)
    _download(instance, digest, filename)

    app_state = instance.client.app.state
    database: Database = app_state.database
    assert database.total_downloads(database.get_package("demo")["id"]) == 0

    assert app_state.downloads.flush(database) == 2
    assert database.total_downloads(database.get_package("demo")["id"]) == 2

    deleted = instance.client.delete(f"/api/admin/packages/demo/files/{filename}", auth=instance.auth("admin"))
    assert deleted.status_code == 204
    # The count belongs to the filename, so deleting the file keeps it.
    assert database.total_downloads(database.get_package("demo")["id"]) == 2


def test_flush_restores_hits_when_the_write_fails(instance, monkeypatch) -> None:
    _publish_public(instance)
    app_state = instance.client.app.state
    counter: DownloadCounter = app_state.downloads
    package = app_state.database.get_package("demo")
    assert package is not None
    counter.record(int(package["id"]), FILENAME)

    def boom(self):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(Database, "write", boom)
    with pytest.raises(RuntimeError):
        counter.flush(app_state.database)

    # The hit is back in the buffer, so a later successful flush keeps it.
    monkeypatch.undo()
    counter.flush(app_state.database)
    assert app_state.database.total_downloads(int(package["id"])) == 1


def test_flush_drops_hits_for_a_project_deleted_while_buffered(instance) -> None:
    digest_gone, filename_gone = _publish_public(instance, "gone")
    digest_kept, filename_kept = _publish_public(instance, "kept")
    _download(instance, digest_gone, filename_gone)
    _download(instance, digest_kept, filename_kept)

    app_state = instance.client.app.state
    database: Database = app_state.database
    package = database.get_package("gone")
    assert package is not None
    with database.write() as conn:
        database.delete_artifact(conn, int(package["id"]), filename_gone)
        database.delete_package(conn, "gone")

    # The stale row is skipped; the batch's other hit is still committed.
    assert app_state.downloads.flush(database) == 1
    kept = database.get_package("kept")
    assert kept is not None
    assert database.total_downloads(int(kept["id"])) == 1


def test_disabled_collection_counts_nothing(tmp_path) -> None:
    config = replace(default_config(tmp_path / "data"), metrics=MetricsConfig(downloads=False))
    path = tmp_path / "config.toml"
    write_config_atomic(path, render_config(config))

    with TestClient(create_app(path)) as client:
        response = client.post("/setup", data={"username": ADMIN_USERNAME})
        credentials = parse_credentials(response.text)
        wheel = build_wheel()
        upload = client.post(
            "/legacy/",
            data={":action": "file_upload", "name": "demo", "version": "1.0.0"},
            files={"file": (FILENAME, wheel, "application/octet-stream")},
            auth=credentials["upload"],
        )
        assert upload.status_code == 200, upload.text
        digest = upload.json()["sha256"]
        client.patch("/api/admin/packages/demo", json={"private": False}, auth=credentials["admin"])

        assert client.get(f"/files/{digest}/{FILENAME}").status_code == 200
        assert client.get("/api/stats/demo").json()["downloads"] == 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def test_cli_reports_persisted_counts_and_badge_urls(instance, config_path, capsys) -> None:
    digest, filename = _publish_public(instance)
    _download(instance, digest, filename)

    app_state = instance.client.app.state
    app_state.downloads.flush(app_state.database)
    capsys.readouterr()

    assert main(["package", "stats", "--config", str(config_path)]) == 0
    output = capsys.readouterr().out
    assert "demo" in output
    assert "1 download(s)" in output

    assert main(["package", "stats", "demo", "--config", str(config_path)]) == 0
    output = capsys.readouterr().out
    assert "demo: 1 download(s)" in output
    assert filename in output

    assert (
        main(
            ["package", "badge", "demo", "--base-url", "https://pypi.example.com/", "--config", str(config_path)],
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "https://pypi.example.com/api/stats/demo" in output
    assert "https://pypi.example.com/api/badges/downloads/demo" in output
    assert "img.shields.io/endpoint?url=https%3A%2F%2Fpypi.example.com%2Fapi%2Fbadges%2Fdownloads%2Fdemo" in output
