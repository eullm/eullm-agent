"""The public diary prepared from each version (diary.py): nothing goes out
without a person, no name of a customer, no "verified" without counts."""

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete, insert, select

from editor import accounts, diary, models as m, publishing as pub, quality, queue, work
from editor.db import Database

from test_proposals import setup_site

LOG = """# Changelog

## 9.0.2

### Fixed

- Gli articoli con due notizie diverse non escono più.

## 9.0.1

### Changed

- Fatture più chiare.

## 9.0.0

- Vecchio.
"""
FILE = {"counted": "2026-12-28", "entries": [
    {"id": "nuova", "date": "2026-12-28", "status": "experimental", "compare": {"kind": "simulation"},
     "limits": {"it": "x", "en": "x"}},
    {"id": "vecchia", "date": "2026-11-03", "status": "verified"}]}
TEXT = {k: {"it": f"Testo {k}.", "en": f"Text {k}."} for k in diary.FIELDS if k not in diary.OPTIONAL}


@pytest.fixture
def admin(db):
    a = Database.from_url(db.admin_url)

    def clean():
        with a.engine.begin() as conn:
            conn.execute(delete(m.diary_entries))
    clean()
    yield a
    clean()


@pytest.fixture
def site(db, tenant, monkeypatch):
    sid = setup_site(db, tenant)
    monkeypatch.setenv(pub.secret_variable(tenant, "GH"), "ghp_test")
    monkeypatch.setattr(diary, "installed", lambda: "9.0.0")
    return pub.add_target(db, tenant, sid, "github", "Sito", {"repo": "acme/site", "verify": True}, "GH")


class Model:
    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def chat_json(self, system, user, validate, model=None, attempts=2):
        self.prompts.append(user)
        return validate(self.answers.pop(0)), []


def github(lines=200, name="autopilot"):
    def handler(request):
        if "/compare/" in str(request.url):
            return httpx.Response(200, json={"files": [
                {"filename": f"editor-mode/src/editor/{name}.py", "additions": lines, "deletions": 0},
                {"filename": "editor-mode/src/editor/billing.py", "additions": 900, "deletions": 0}]})
        return httpx.Response(200, text=LOG)
    return httpx.Client(transport=httpx.MockTransport(handler))


def answer(**more):
    return {"significant": True, "origin": "external_review", "entry": {**TEXT, **more}}


def test_only_a_change_to_the_newsroom_makes_a_draft(db, admin, tenant, site, monkeypatch):
    assert diary.prepare(db, admin, Model()) == {"skipped": "no site"}
    assert not diary.hourly(db, admin)
    assert diary.choose(admin, site, "op")["repo"] == "acme/site"
    assert diary.seen(admin) == "9.0.0" and not diary.hourly(db, admin)  # what came before is history
    monkeypatch.setattr(diary, "installed", lambda: "9.0.2")
    assert diary.hourly(db, admin)
    assert diary.prepare(db, admin, Model(), http=github(name="console")) == {"skipped": "small"}
    assert diary.seen(admin) == "9.0.2" and not diary.hourly(db, admin)
    model = Model(answer())
    out = diary.prepare(db, admin, model, version="9.0.2", http=github(), force=True)
    assert "due notizie diverse" in model.prompts[0] and "Vecchio" not in model.prompts[0]
    row = diary._get(admin, m.diary_entries.c.id == out["entry"])
    assert row.state == "draft" and row.entry["status"] == "experimental" and row.entry["change"] == "software"
    assert row.entry["versions"][0]["version"] == "9.0.2"


def test_the_notes_of_the_versions_in_between(db):
    both = diary.sections(LOG, "9.0.0", "9.0.2")
    assert "Fatture" in both and "due notizie" in both and "Vecchio" not in both
    assert "Fatture" not in diary.sections(LOG, None, "9.0.2")
    assert diary.sections(LOG, "9.0.2", "9.0.3") == ""
    real = (Path(__file__).parents[2] / "CHANGELOG.md").read_text()
    assert "Punto della Sera" in diary.sections(real, "0.41.0", "0.41.1")


def _draft(db, admin, site, **more):
    diary.choose(admin, site, "op")
    return diary.prepare(db, admin, Model(answer(**more)), version="9.0.2", http=github(), force=True)["entry"]


def test_a_name_stops_the_entry(db, admin, tenant, site):
    with admin.engine.begin() as conn:
        uid = conn.execute(insert(m.users).values(email="g@x.example", name="Gualtiero Prova", operator=False,
                                                  failed_logins=0).returning(m.users.c.id)).scalar()
    try:
        eid = _draft(db, admin, site, example={"it": "Lo ha segnalato Gualtiero.", "en": "Reported by a reader."})
        with pytest.raises(diary.DiaryError, match="Gualtiero"):
            diary.approve(db, admin, eid, "op")
        row = diary._get(admin, m.diary_entries.c.id == eid)
        form = {f"{k}_{x}": v for k in diary.FIELDS for x, v in (row.entry.get(k) or {}).items()}
        diary.save(admin, eid, {**form, "example_it": "Lo ha segnalato un lettore.", "status": "monitoring"})
        assert diary.approve(db, admin, eid, "op")["tenant"] == tenant
        with pytest.raises(diary.DiaryError):
            diary.approve(db, admin, eid, "op")
    finally:
        with admin.engine.begin() as conn:
            conn.execute(delete(m.users).where(m.users.c.id == uid))


def test_verified_asks_for_days_and_evidence(db, admin, tenant, site):
    eid = _draft(db, admin, site)
    now = datetime.now(UTC)
    row = diary._get(admin, m.diary_entries.c.id == eid)
    diary._set(admin, eid, entry={**row.entry, "status": "verified"})
    row = diary._get(admin, m.diary_entries.c.id == eid)
    assert len(diary.problems(db, admin, row, now)) == 2
    diary._set(admin, eid, entry={**row.entry, "evidence": {"it": "3 su 100", "en": "3 in 100"}})
    row = diary._get(admin, m.diary_entries.c.id == eid)
    with db.tenant(tenant) as s:
        s.execute(delete(m.quality_events))
        quality.begin(s, tenant, now - timedelta(days=40))
    assert len(diary.problems(db, admin, row, now + timedelta(days=3))) == 1
    assert not diary.problems(db, admin, row, now + timedelta(days=9))


class Site:
    """GitHub, as far as one file and one pull request go."""

    def __init__(self, content=FILE, checks="success"):
        self.content, self.checks, self.blob, self.merged, self.asked = content, checks, None, 0, []

    def __call__(self, request):
        path, method = request.url.path, request.method
        self.asked.append((method, path))
        if path == "/repos/acme/site":
            return httpx.Response(200, json={"default_branch": "main"})
        if "/contents/" in path:
            if self.content is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={"content": base64.b64encode(json.dumps(self.content).encode()).decode()})
        if path.endswith("/git/blobs"):
            self.blob = json.loads(base64.b64decode(json.loads(request.content)["content"]))
            return httpx.Response(201, json={"sha": "blob"})
        if "/git/ref/heads/" in path:
            return httpx.Response(200, json={"object": {"sha": "head"}})
        if path.endswith("/status"):
            return httpx.Response(200, json={"statuses": [{"state": self.checks, "target_url": "https://ci.example"}]})
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": []})
        if path.endswith("/merge"):
            self.merged += 1
            return httpx.Response(200, json={"sha": "merged"})
        if path.endswith("/pulls"):
            return httpx.Response(201, json={"number": 7, "html_url": "https://github.com/acme/site/pull/7"})
        return httpx.Response(200, json={"sha": "x", "tree": {"sha": "t"}})


def _publisher(site):
    return pub.Publisher(httpx.Client(transport=httpx.MockTransport(site)), sleep=lambda s: None,
                         resolver=lambda *a, **k: [(0, 0, 0, "", ("93.184.216.34", 443))])


def test_an_approved_entry_reaches_the_site_after_its_checks(db, admin, tenant, site):
    eid = _draft(db, admin, site)
    gh = Site()
    jobs = work.handlers(db, publisher=_publisher(gh), admin=admin)
    queue.enqueue(db, tenant, "diary", f"diary entry {eid}", {"op": "publish", "entry": eid})
    queue.drain(db, jobs, tenant)
    assert not gh.asked  # nobody approved it
    diary.approve(db, admin, eid, "op")
    queue.enqueue(db, tenant, "diary", f"diary entry {eid}", {"op": "publish", "entry": eid})
    queue.drain(db, jobs, tenant)
    row = diary._get(admin, m.diary_entries.c.id == eid)
    assert row.state == "published" and gh.merged == 1 and row.error is None
    assert [e["id"] for e in gh.blob["entries"]] == [row.slug, "nuova", "vecchia"] and gh.blob["counted"] == "2026-12-28"
    assert gh.blob["entries"][1]["compare"] == {"kind": "simulation"}


@pytest.mark.parametrize("gh, why", [(Site(checks="failure"), "checks failed"), (Site(content=None), "newsroom-diary.json"),
                                     (Site(content={"entries": {}}), "forma")])
def test_a_site_that_refuses_it_gives_it_back(db, admin, tenant, site, gh, why):
    eid = _draft(db, admin, site)
    diary.approve(db, admin, eid, "op")
    diary.publish(db, admin, _publisher(gh), eid)
    row = diary._get(admin, m.diary_entries.c.id == eid)
    assert row.state == "draft" and why in row.error and gh.merged == 0


def test_an_entry_corrected_replaces_itself_and_keeps_the_rest():
    new = json.loads(diary.merged(json.dumps(FILE).encode(), "nuova", {"date": "2026-12-28", "status": "monitoring"}))
    assert [e["id"] for e in new["entries"]] == ["nuova", "vecchia"]
    first = new["entries"][0]
    assert first["status"] == "monitoring" and first["compare"] and "limits" not in first


def test_the_channels_come_after_the_approval(db, admin, tenant, site):
    eid = _draft(db, admin, site)
    texts = {k: f"Testo per {k}" for k in diary.CHANNELS}
    assert diary.channels(db, admin, Model(texts), eid) == {"skipped": "not approved"}
    diary._set(admin, eid, state="published")
    assert diary.channels(db, admin, Model(texts), eid) == {"channels": len(texts)}
    assert diary._get(admin, m.diary_entries.c.id == eid).channels["reddit"] == "Testo per reddit"


def test_the_page_is_the_administrators_only(db, admin, tenant, site):
    from editor.api import create_app
    from fastapi.testclient import TestClient
    from test_billing import unique
    from test_ui import logged_in

    owner = logged_in(db, tenant, "owner")
    assert "Diario pubblico" not in owner.get("/admin/diary", follow_redirects=True).text
    assert owner.post("/admin/diary/site", data={"target": str(site)}).status_code == 403
    c = TestClient(create_app(db))
    op = f"{unique('op')}@example.com"
    accounts.create_user(admin, op, password="password operatore", operator=True)
    c.post("/login", data={"email": op, "password": "password operatore"})
    assert "Dove si pubblica" in c.get("/admin/diary").text
    assert "Il diario si pubblica su" in c.post("/admin/diary/site", data={"target": str(site)}).text
    assert "Bozza in preparazione" in c.post("/admin/diary/prepare", data={"version": "9.0.2"}).text
    assert "Versione non valida" in c.post("/admin/diary/prepare", data={"version": "../x"}).text
    eid = _draft(db, admin, site)
    page = c.get("/admin/diary").text
    assert "Testo title." in page and "Approva e pubblica" in page
    assert "Approvata" in c.post(f"/admin/diary/{eid}/approve").text
    assert "già stata decisa" in c.post(f"/admin/diary/{eid}/discard").text
    with db.tenant(tenant) as s:
        kinds = s.execute(select(m.jobs.c.args).where(m.jobs.c.kind == "diary")).scalars().all()
    assert {k["op"] for k in kinds} == {"prepare", "publish"}


@pytest.mark.postgres
def test_no_newsroom_can_read_the_diary(db, tenant):
    from sqlalchemy.exc import ProgrammingError

    with pytest.raises(ProgrammingError):
        with db.tenant(tenant) as s:
            s.execute(select(m.diary_entries))


def test_a_failure_shows_on_the_page_and_goes_when_it_works(db, admin, tenant, site):
    diary.choose(admin, site, "op")
    diary.work(db, admin, None, None, {"op": "prepare", "version": "abc", "force": True})
    assert "abc" in diary.page(db, admin)["error"]
    diary.failed(admin, None)
    assert diary.page(db, admin)["error"] is None
