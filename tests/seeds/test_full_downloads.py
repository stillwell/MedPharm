"""Full downloads: every FDA, NIH and DailyMed source, resumable and safe to
re-run. The real hosts are never contacted: a tiny local HTTP server stands
in for the downloader tests, and the loaders get sample pages and files."""
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.seeds.conftest import make_ndc_zip, make_orange_book_zip, spl_xml

SETID_A = "aaaaaaaa-0000-0000-0000-000000000001"
SETID_B = "bbbbbbbb-0000-0000-0000-000000000002"


# ── resumable downloader ─────────────────────────────────────────────────────

BODY = bytes(range(256)) * 1200          # ~300 KB


class _Server:
    """Serves BODY at /file.zip with Range support. `cut_first` sends only
    half of the body on the first request, then closes the connection."""

    def __init__(self, cut_first=False, status=200):
        self.ranges = []
        self.cut_first = cut_first
        self.status = status
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                rng = self.headers.get("Range")
                server.ranges.append(rng)
                if server.status != 200:
                    self.send_error(server.status)
                    return
                start = int(rng.split("=")[1].rstrip("-")) if rng else 0
                body = BODY[start:]
                self.send_response(206 if rng else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if server.cut_first and len(server.ranges) == 1:
                    self.wfile.write(body[: len(body) // 2])
                    self.wfile.flush()
                    self.connection.close()
                    return
                self.wfile.write(body)

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(BODY)))
                self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/file.zip"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture()
def local_net(monkeypatch):
    # Keep the local test server off any outbound proxy.
    for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def test_download_resumes_a_partial_file(tmp_path, local_net):
    from database import downloads
    srv = _Server()
    try:
        dest = tmp_path / "file.zip"
        (tmp_path / "file.zip.part").write_bytes(BODY[:100_000])
        downloads.fetch(srv.url, dest, backoff=0)
        assert dest.read_bytes() == BODY
        assert srv.ranges == ["bytes=100000-"]
        assert not (tmp_path / "file.zip.part").exists()
        # Complete file in the cache: not fetched again.
        downloads.fetch(srv.url, dest, backoff=0)
        assert len(srv.ranges) == 1
        assert downloads.remote_size(srv.url) == len(BODY)
    finally:
        srv.close()


def test_download_carries_on_after_the_connection_drops(tmp_path, local_net):
    from database import downloads
    srv = _Server(cut_first=True)
    try:
        dest = downloads.fetch(srv.url, tmp_path / "file.zip", backoff=0)
        assert dest.read_bytes() == BODY
        assert srv.ranges[0] is None and srv.ranges[1].startswith("bytes=")
    finally:
        srv.close()


def test_download_gives_up_on_a_missing_file(tmp_path, local_net):
    from database import downloads
    srv = _Server(status=404)
    try:
        with pytest.raises(downloads.DownloadError, match="HTTP 404"):
            downloads.fetch(srv.url, tmp_path / "file.zip", backoff=0)
        assert len(srv.ranges) == 1          # a 404 is not retried
        assert not (tmp_path / "file.zip").exists()
    finally:
        srv.close()


# ── NIH DSLD: every label, resumable ─────────────────────────────────────────

def _fake_dsld(labels, *, fail_at=None, count=None):
    calls = []

    def get_page(offset, size, **_):
        calls.append(offset)
        if fail_at is not None and offset == fail_at and calls.count(offset) == 1:
            from database.load_fda_data import _DownloadError
            raise _DownloadError(f"dsld: HTTP 503 at label {offset}")
        hits = [{"_id": str(i), "_source": {"fullName": f"Supplement {i}",
                                           "brandName": "Brand"}}
                for i in range(offset, min(offset + size, labels))]
        return {"hits": hits, "stats": {"count": count or labels}}
    return get_page, calls


@pytest.fixture()
def fast_dsld(monkeypatch):
    from database import load_fda_data as fda
    monkeypatch.setattr(fda, "DSLD_PAGE_DELAY", 0)
    monkeypatch.setattr(fda, "COMMIT_BATCH", 50)
    return fda


def _dsld_rows(dm):
    from database.models import Medication
    with dm.get_session() as s:
        return s.query(Medication).filter_by(data_source="dsld").count()


def test_dsld_loads_every_label_and_resumes_after_a_break(dm, tmp_path, fast_dsld, monkeypatch):
    import argparse
    fda = fast_dsld
    args = argparse.Namespace(refresh=False, max_rows=None, dry_run=False)
    get_page, calls = _fake_dsld(250, fail_at=200)
    monkeypatch.setattr(fda, "_dsld_get_page", get_page)

    with pytest.raises(fda._DownloadError, match="resumes from label 200"):
        fda.cmd_dsld(args, dm, tmp_path)
    assert _dsld_rows(dm) == 200                      # what arrived is kept
    saved = json.loads((tmp_path / fda.DSLD_PROGRESS_FILE).read_text())
    assert saved["offset"] == 200

    calls.clear()
    fda.cmd_dsld(args, dm, tmp_path)
    assert calls[0] == 200 - fda.COMMIT_BATCH - 100   # steps back, not to 0
    assert _dsld_rows(dm) == 250                      # no duplicates
    assert not (tmp_path / fda.DSLD_PROGRESS_FILE).exists()


def test_dsld_reports_a_load_that_stops_short_of_the_api_count(dm, tmp_path, fast_dsld, monkeypatch):
    import argparse
    fda = fast_dsld
    get_page, _ = _fake_dsld(150, count=400)
    monkeypatch.setattr(fda, "_dsld_get_page", get_page)
    with pytest.raises(fda._DownloadError, match="150 of the 400"):
        fda.cmd_dsld(argparse.Namespace(refresh=False, max_rows=None, dry_run=False),
                     dm, tmp_path)
    assert _dsld_rows(dm) == 150


# ── DailyMed: every label from the full release ──────────────────────────────

PAGE = """
<a href="https://dailymed-data.nlm.nih.gov/public-release-files/dm_spl_release_human_rx_part1.zip">Rx 1</a>
<a href="https://dailymed-data.nlm.nih.gov/public-release-files/dm_spl_release_human_rx_part2.zip">Rx 2</a>
<a href='/public-release-files/dm_spl_release_animal.zip'>Animal</a>
<a href="https://dailymed-data.nlm.nih.gov/public-release-files/dm_spl_daily_update_12052026.zip">daily</a>
<a href="https://evil.example.com/dm_spl_release_human_otc_part1.zip">elsewhere</a>
<a href="http://dailymed-data.nlm.nih.gov/dm_spl_release_homeopathic.zip">plain http</a>
<a href="https://dailymed-data.nlm.nih.gov/public-release-files/dm_spl_release_human_rx_part1.zip">dup</a>
"""


def test_full_release_file_list_comes_from_the_download_page():
    from database import load_dailymed_spl as dmd
    urls = dmd.find_full_release_files(PAGE)
    assert urls == [
        "https://dailymed-data.nlm.nih.gov/public-release-files/dm_spl_release_human_rx_part1.zip",
        "https://dailymed-data.nlm.nih.gov/public-release-files/dm_spl_release_human_rx_part2.zip",
        "https://dailymed.nlm.nih.gov/public-release-files/dm_spl_release_animal.zip",
    ]
    assert [dmd.release_set(u.rsplit("/", 1)[-1]) for u in urls] == ["human_rx", "human_rx", "animal"]
    assert len(dmd.full_release_plan(["animal"], get_page=lambda u: PAGE)) == 1


def _release_zip(path, labels):
    """A full-release ZIP: one inner ZIP per label, XML inside."""
    with zipfile.ZipFile(path, "w") as outer:
        for setid, ndcs in labels:
            inner = io.BytesIO()
            with zipfile.ZipFile(inner, "w") as zf:
                zf.writestr(f"{setid}.xml", spl_xml(ndcs, setid=setid))
                zf.writestr("image.jpg", b"\xff\xd8")
            outer.writestr(f"prescription/20261201_{setid}.zip", inner.getvalue())


def _fake_fetch(fetched):
    def fetch(url, dest, refresh=False, label=""):
        if "dm_spl_release" not in url:      # the FDA file is already cached
            return dest
        fetched.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _release_zip(dest, [(SETID_A, ["0002-1152-01"])] if "part1" in url
                     else [(SETID_B, ["12345-678-01"])])
        return dest
    return fetch


def _add_bulk_rows(dm):
    from database.models import Medication
    with dm.get_session() as s:
        s.add(Medication(ndc_code="00002-1152-00", brand_name="Testdrug",
                         generic_name="testamine", drug_class="x", data_source="fda_ndc"))
        s.add(Medication(ndc_code="12345-0678-00", brand_name="Calmex",
                         generic_name="calmazepam", drug_class="x", data_source="fda_ndc"))


def test_full_release_ingests_every_file_and_skips_them_next_time(dm, tmp_path):
    from database import load_dailymed_spl as dmd
    from database.models import Medication
    _add_bulk_rows(dm)
    fetched = []
    totals = dmd.ingest_full_release(dm, tmp_path, sets=["human_rx"],
                                     get_page=lambda u: PAGE, fetch=_fake_fetch(fetched),
                                     delete_zips=True)
    assert totals["failures"] == []
    assert totals["files"] == 2 and totals["seen"] == 2
    with dm.get_session() as s:
        assert all(m.indications == "Treats testing." for m in s.query(Medication).all())
    folder = tmp_path / "full-release"
    assert sorted(p.name for p in folder.iterdir()) == [
        "dm_spl_release_human_rx_part1.zip.done", "dm_spl_release_human_rx_part2.zip.done"]

    again = dmd.ingest_full_release(dm, tmp_path, sets=["human_rx"],
                                    get_page=lambda u: PAGE, fetch=_fake_fetch(fetched))
    assert len(fetched) == 2 and again["seen"] == 0 and again["files"] == 2


def test_full_release_reports_a_failed_file_and_finishes_the_rest(dm, tmp_path):
    from database import downloads, load_dailymed_spl as dmd
    _add_bulk_rows(dm)
    ok = _fake_fetch([])

    def flaky(url, dest, refresh=False, label=""):
        if "part2" in url:
            raise downloads.DownloadError("connection reset (partial file kept)")
        return ok(url, dest)
    totals = dmd.ingest_full_release(dm, tmp_path, sets=["human_rx"],
                                     get_page=lambda u: PAGE, fetch=flaky)
    assert totals["files"] == 1
    assert len(totals["failures"]) == 1 and "part2" in totals["failures"][0]
    assert not (tmp_path / "full-release" / "dm_spl_release_human_rx_part2.zip.done").exists()


def test_a_label_with_no_matching_drug_is_tried_again_later(dm, tmp_path):
    from database import load_dailymed_spl as dmd
    from database.models import Medication
    zpath = tmp_path / "release.zip"
    _release_zip(zpath, [(SETID_A, ["0002-1152-01"])])
    first = dmd._run_ingest(dm, dmd._iter_xmls_from_zip(zpath))
    assert first["parsed"] == 1 and first["updated_rows"] == 0
    _add_bulk_rows(dm)                       # the FDA catalogue arrives later
    second = dmd._run_ingest(dm, dmd._iter_xmls_from_zip(zpath))
    assert second["skipped"] == 0 and second["updated_rows"] == 1
    with dm.get_session() as s:
        assert s.query(Medication).filter_by(brand_name="Testdrug").one().indications
    third = dmd._run_ingest(dm, dmd._iter_xmls_from_zip(zpath))
    assert third["skipped"] == 1


# ── installer ────────────────────────────────────────────────────────────────

def test_cli_full_installs_every_source_from_samples(db_path, tmp_path, monkeypatch, fast_dsld):
    from database import downloads, install_seeds, load_dailymed_spl as dmd
    from database.db_manager import DatabaseManager
    from database.models import Medication, OrangeBookProduct
    fda = fast_dsld
    cache = tmp_path / "fda-cache"
    cache.mkdir()
    make_ndc_zip(cache / "ndctext.zip")
    make_orange_book_zip(cache / "orangebook.zip")
    get_page, _ = _fake_dsld(120)
    monkeypatch.setattr(fda, "_dsld_get_page", get_page)
    monkeypatch.setattr(dmd, "_get_page", lambda url: PAGE)
    fetched = []
    monkeypatch.setattr(downloads, "fetch", _fake_fetch(fetched))

    argv = ["--db", db_path, "--full", "--fda-cache-dir", str(cache),
            "--dailymed-cache-dir", str(tmp_path / "dm")]
    assert install_seeds.main(argv) == 0
    dm = DatabaseManager(db_path=db_path)
    dm.init_db()
    with dm.get_session() as s:
        assert s.query(Medication).filter_by(data_source="fda_ndc").count() == 3
        assert s.query(Medication).filter_by(data_source="dsld").count() == 120
        labelled = s.query(Medication).filter(Medication.indications.isnot(None),
                                              Medication.data_source == "fda_ndc").count()
        assert labelled == 2
        assert s.query(OrangeBookProduct).count() == 3
    # Three DailyMed files (rx part 1 and 2, animal); animal's labels match nothing.
    assert len(fetched) == 3

    # The same command again: nothing re-downloaded, nothing duplicated.
    assert install_seeds.main(argv) == 0
    assert len(fetched) == 3
    with dm.get_session() as s:
        assert s.query(Medication).filter_by(data_source="dsld").count() == 120
        assert s.query(OrangeBookProduct).count() == 3


def test_cli_full_fails_when_a_row_could_not_be_saved(db_path, tmp_path, monkeypatch, capsys):
    from database import install_seeds, load_fda_data as fda
    stats = fda._UpsertStats()
    stats.errors = 2
    monkeypatch.setattr(fda, "cmd_ndc", lambda *a: stats)
    assert install_seeds.main(["--db", db_path, "--fda", "ndc"]) == 1
    assert "ndc: 2 row(s) could not be saved" in capsys.readouterr().out


def test_show_sizes_downloads_nothing_and_touches_no_database(db_path, monkeypatch, capsys):
    import os
    from database import downloads, install_seeds, load_dailymed_spl as dmd, load_fda_data as fda
    monkeypatch.setattr(downloads, "remote_size", lambda url: 2 * 1024 ** 3)
    monkeypatch.setattr(dmd, "_get_page", lambda url: PAGE)
    monkeypatch.setattr(fda, "_dsld_get_page", lambda *a, **k: {"hits": [], "stats": {"count": 214000}})
    monkeypatch.setattr(downloads, "fetch", lambda *a, **k: pytest.fail("downloaded"))
    assert install_seeds.main(["--db", db_path, "--full", "--show-sizes"]) == 0
    out = capsys.readouterr().out
    assert "214000 labels" in out and "10.0 GB" in out
    assert not os.path.exists(db_path)


def test_verify_only_reports_missing_tables_without_creating_them(tmp_path):
    import sqlite3
    from sqlalchemy import create_engine, inspect
    from database import install_seeds
    path = tmp_path / "broken.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE unrelated (id INTEGER)")
    con.commit()
    con.close()
    assert install_seeds.main(["--db", str(path), "--verify-only"]) == 1
    assert inspect(create_engine(f"sqlite:///{path}")).get_table_names() == ["unrelated"]

    missing = tmp_path / "nothing-here.db"
    assert install_seeds.main(["--db", str(missing), "--verify-only"]) == 1
    assert not missing.exists()
