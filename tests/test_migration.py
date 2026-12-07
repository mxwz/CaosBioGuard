from __future__ import annotations

import json
import os
import sqlite3

from deploy.migrate import core


def _make_repo(root):
    (root / "dd").mkdir(parents=True)
    (root / "sideUI" / "face_images").mkdir(parents=True)
    (root / "web_admin" / "uploads").mkdir(parents=True)
    (root / "config.ini").write_text(
        "[Deployment]\nservices = edge\ncloud_id = cloud-1\n"
        "[Sync]\ndevice_id = caos-test-01\nsecret = should-not-be-in-manifest\n",
        encoding="utf-8",
    )
    conn = sqlite3.connect(root / "dd" / "records.db")
    conn.execute("create table records (id integer primary key, name text)")
    conn.execute("insert into records(name) values ('alice')")
    conn.commit()
    conn.close()
    (root / "dd" / "instance.lock").write_text("lock", encoding="utf-8")
    (root / "dd" / "instance.json").write_text('{"pid": 1}', encoding="utf-8")
    (root / "sideUI" / "face_images" / "alice.jpg").write_bytes(b"face")
    (root / "web_admin" / "uploads" / "note.txt").write_text("upload", encoding="utf-8")


def test_backup_and_restore(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    _make_repo(source)

    result = core.create_backup(source, output_dir=tmp_path / "packages")
    assert result.archive.exists()
    assert result.checksum.exists()
    manifest = core.inspect_backup(result.archive)
    assert manifest["source"]["services"] == "edge"
    assert manifest["source"]["device_id"] == "caos-test-01"
    # manifest 不落 secret
    assert "should-not-be-in-manifest" not in json.dumps(manifest, ensure_ascii=False)
    paths = {item["path"] for item in manifest["files"]}
    assert "data/dd/records.db" in paths
    assert "data/dd/instance.lock" not in paths
    assert "data/sideUI/face_images/alice.jpg" in paths

    # 目标机已有自己的数据，恢复后应被迁移包覆盖。
    (target / "dd").mkdir()
    old = sqlite3.connect(target / "dd" / "records.db")
    old.execute("create table records (id integer primary key, name text)")
    old.execute("insert into records(name) values ('old')")
    old.commit()
    old.close()

    report = core.restore_backup(
        target,
        result.archive,
        with_config=True,
        rollback=True,
        yes=True,
    )
    assert report["ok"] is True
    assert "dd" in report["restored"]

    conn = sqlite3.connect(target / "dd" / "records.db")
    rows = conn.execute("select name from records").fetchall()
    conn.close()
    assert rows == [("alice",)]
    assert (target / "config.ini").exists()
    assert "cloud_id = cloud-1" in (target / "config.ini").read_text(encoding="utf-8")
    assert not (target / "dd" / "instance.lock").exists()
    assert not (target / "dd" / "instance.json").exists()
    assert list((target / "migrations").glob("caos-rollback-*.tar.gz"))


def test_restore_refuses_running_instance(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _make_repo(source)
    result = core.create_backup(source, output_dir=tmp_path / "packages")

    target = tmp_path / "target"
    target.mkdir()
    (target / "dd").mkdir()
    (target / "dd" / "instance.json").write_text(
        json.dumps({"pid": os.getpid()}), encoding="utf-8"
    )
    try:
        core.restore_backup(target, result.archive, yes=True)
    except core.MigrationError as exc:
        assert "已有实例在运行" in str(exc)
    else:
        raise AssertionError("运行中的目标机不应被覆盖")
