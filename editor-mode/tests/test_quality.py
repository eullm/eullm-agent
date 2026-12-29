"""The register of the newsroom's work (quality.py): each fact once, the day
closed the same way however many times, no zeros for what was not counted."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import respx
from sqlalchemy import insert, select, text, update

from editor import autopilot as ap, models as m, proposals as props, publishing as pub, quality, refresh, repo
from editor import opportunity as opp, tenant_data

from test_autopilot import CORE, core, settings
from test_proposals import setup_site
from test_weekly_search import admin  # noqa: F401 - a fixture

ROME = ZoneInfo("Europe/Rome")
NOW = datetime(2026, 12, 29, 11, tzinfo=UTC)


def events(db, tenant, kind=None):
    e = m.quality_events
    with db.tenant(tenant) as s:
        q = select(e).where(e.c.kind != quality.START).order_by(e.c.id)
        return s.execute(q.where(e.c.kind == kind) if kind else q).all()


def test_a_fact_is_recorded_once(db, tenant):
    site = setup_site(db, tenant)
    with db.tenant(tenant) as s:
        for _ in range(3):
            quality.record(s, tenant, site, "proposal_discarded", "proposal:1", "off_topic", {"title": "x"})
        quality.record(s, tenant, None, quality.READS, "round")
        quality.record(s, tenant, None, quality.READS, "round")
    assert len(events(db, tenant)) == 2


def test_recording_never_breaks_the_work(db, tenant):
    setup_site(db, tenant)
    with db.tenant(tenant) as s:
        quality.record(s, tenant, 999_999, "topic", "topic:1")  # no such site
        assert s.execute(select(m.sites.c.id)).first() is not None  # the transaction goes on
    assert not events(db, tenant)


def test_opportunities_count_the_topic_not_the_scoring(db, tenant):
    site = setup_site(db, tenant)
    first = opp.score_site(db, tenant, site)
    opp.score_site(db, tenant, site)
    good = [o for o in first if o.score >= props.MIN_OPPORTUNITY]
    assert good and len(events(db, tenant, "topic")) == len(good)
    with db.tenant(tenant) as s:
        n = s.execute(select(m.opportunity_scores.c.id)).all()
        s.execute(update(m.opportunity_scores).values(computed_at=NOW - timedelta(days=9)))
    assert tenant_data.prune_opportunity(db, tenant, NOW) == len(n) // 2


def test_discarded_and_lapsed_are_two_things(db, tenant):
    site = setup_site(db, tenant)
    ids = props.propose(db, tenant, site, opp.score_site(db, tenant, site), None, limit=5)
    ids = [getattr(i, "id", i) for i in ids]
    assert len(ids) >= 1
    assert props.decide(db, tenant, ids[0], False, "Anna", reason="off_topic")
    assert not props.decide(db, tenant, ids[0], False, "Anna", reason="off_topic")
    with db.tenant(tenant) as s:
        p = s.execute(select(m.proposals).where(m.proposals.c.id == ids[0])).one()._mapping
        row = {k: v for k, v in p.items() if k not in ("id", "decided_by")}
        old = {"status": "proposed", "created_at": NOW - timedelta(hours=40)}
        for title in ("scaduta", "raccontata"):
            s.execute(insert(m.proposals).values({**row, **old, "title": title}))
        told = s.execute(select(m.proposals.c.id).where(m.proposals.c.title == "raccontata")).scalar()
        quality.record(s, tenant, site, ap.WAITING, f"proposal:{told}")
    ap.lapse(db, tenant, site, NOW)
    ap.lapse(db, tenant, site, NOW)
    kinds = [(e.kind, e.reason, e.ref["title"]) for e in events(db, tenant) if e.kind not in ("topic", ap.WAITING)]
    assert sorted(k[0] for k in kinds) == ["proposal_discarded", "proposal_lapsed", "story_told"]
    assert ("story_told", None, "raccontata") in kinds


def test_sentences_count_once_per_article(db, tenant):
    d, _ = _article(db, tenant)
    did = d.id
    with db.tenant(tenant) as s:
        change = [("Il prezzo sale del 20%.", None, "numbers")]
        quality.sentences(s, tenant, d, change)
        quality.sentences(s, tenant, d, change)  # the version written again had it too
        quality.sentences(s, tenant, d, [("Una frase lunga.", "Una frase corta.", "stock")])
        quality.sentences(s, tenant, d, [("Una frase corta.", None, "editor")])  # the same sentence, twice
    found = events(db, tenant, "sentence")
    assert [e.reason for e in found] == ["numbers", "stock"]
    assert found[0].ref["before"] == "Il prezzo sale del 20%." and found[0].ref["draft_id"] == did


def test_rewording_pairs_what_changed():
    before = ["La società ha venduto dieci navi.", "Il porto chiude domani.", "Resta uguale."]
    after = ["La società ha venduto otto navi.", "Resta uguale."]
    assert quality.rewording(before, after, "editor") == [
        (before[0], after[0], "editor"), (before[1], None, "editor")]


def _article(db, tenant):
    from test_publishing import approved_draft

    did, site = approved_draft(db, tenant)
    target = pub.add_target(db, tenant, site, "github", "Sito", {"repo": "acme/site"}, None)
    with db.tenant(tenant) as s:
        d = s.execute(select(m.drafts).where(m.drafts.c.id == did)).one()
    return d, target


def _out(db, tenant, d, target, at, **more):
    with db.tenant(tenant) as s:
        return s.execute(insert(m.publications).values(
            tenant_id=tenant, draft_id=d.id, target_id=target, mode="publish", payload={}, status="published",
            requested_by="x", decided_by="x", published_at=at, attempts=1, **more).returning(m.publications.c.id)).scalar()


def test_the_day_is_closed_once_and_gives_the_same_numbers(db, tenant):
    d, target = _article(db, tenant)
    site = d.site_id
    day = date(2026, 12, 28)
    at = datetime(2026, 12, 28, 10, tzinfo=UTC)
    with db.tenant(tenant) as s:
        s.execute(text("DELETE FROM editor.quality_events"))
        quality.begin(s, tenant, at - timedelta(days=1))
        quality.refused(s, tenant, d, "editor", "titolo più forte del testo")
        s.execute(update(m.quality_events).where(m.quality_events.c.kind == "draft_refused").values(at=at))
        # 23:30 UTC of the 28th is the 29th in Rome.
        quality.record(s, tenant, site, "topic", "topic:late", at=datetime(2026, 12, 28, 23, 30, tzinfo=UTC))
        followed = quality.follows(s, site)
        news = s.execute(select(m.source_items.c.id).where(repo.followed_by(site))).all()
    archive = repo.archive_of(db, tenant)
    with db.tenant(archive) as s:
        s.execute(update(m.source_items).values(fetched_at=at))
        for h in range(3):  # the same sources, three rounds
            quality.rounds(s, archive, [*followed, 987654], at + timedelta(hours=h))
    _out(db, tenant, d, target, at + timedelta(hours=1))
    other = pub.add_target(db, tenant, site, "github", "Copia", {"repo": "acme/copy"}, None)
    _out(db, tenant, d, other, at + timedelta(hours=2))  # the same article on a second destination
    n = quality.seal(db, tenant, ROME, NOW)
    assert n == quality.CATCH_UP - 1 and quality.seal(db, tenant, ROME, NOW) == 0

    def daily():
        q = m.quality_daily.c
        with db.tenant(tenant) as s:
            return {r.metric: (r.value, r.detail) for r in s.execute(select(q.metric, q.value, q.detail).where(
                q.day == day, q.site_id == site))}
    got = daily()
    assert got["sources"][0] == len(followed) >= 1 and 987654 not in got["sources"][1]["ids"]
    assert got["news"][0] == len(news) and got["published"][0] == 1 and got["recovered"][0] == 1
    assert got["refused"] == (1, {"reasons": {"editor": 1}}) and got["topics"][0] == 0
    a, b = quality.bounds(day, ROME)
    with db.tenant(tenant) as s:
        quality.store(s, tenant, site, day, quality.compute(s, site, a, b, quality.reads(db, tenant, a, b)
                                                            if not db.sqlite else set(got["sources"][1]["ids"])))
    assert daily() == got
    # The week: the sources of its days are not added up; today is read live.
    week = quality.totals(db, tenant, site, date(2026, 12, 28), date(2027, 1, 3), ROME, NOW)
    assert week["sources"]["value"] == len(followed) and week["topics"]["value"] == 1
    assert week["refused"]["reasons"] == {"editor": 1} and week["refused"]["since"] == date(2026, 12, 27)
    # Before the register began: what the tables know, and nothing for the rest.
    before = quality.totals(db, tenant, site, date(2026, 12, 20), date(2026, 12, 20), ROME, NOW)
    assert before["published"]["value"] == 0 and before["refused"]["value"] is None
    with db.tenant(tenant) as s:
        for metric in quality.OPENS:
            quality.facts(s, site, metric, day, day, ROME)
        assert [f["title"] for f in quality.facts(s, site, "published", day, day, ROME)] == [d.title]
        assert quality.facts(s, site, "recovered", day, day, ROME)[0]["draft_id"] == d.id


def test_only_an_error_or_a_withdrawal_is_a_correction(db, tenant):
    d, target = _article(db, tenant)
    with db.tenant(tenant) as s:
        for reason in (None, "form", "news"):
            quality.updated(s, tenant, d, reason, "Anna")
        assert not s.execute(select(m.quality_events).where(m.quality_events.c.kind == "correction")).all()
        quality.updated(s, tenant, d, "error", "Anna")
        quality.updated(s, tenant, d, "error", "Anna")  # its translation, or the job tried again
    assert len(events(db, tenant, "correction")) == 1


def test_a_model_that_does_not_answer_is_not_a_refusal(db, tenant):
    d, _ = _article(db, tenant)
    with db.tenant(tenant) as s:
        s.execute(update(m.drafts).where(m.drafts.c.id == d.id).values(status="draft", decided_by=None))
    settings(db, tenant, d.site_id, min_sources=1)
    with respx.mock:
        respx.post(CORE).respond(500)
        out = ap.finish(db, tenant, d.id, core(), lambda *a: None)
    assert out["held"] and not events(db, tenant, "draft_refused")


@pytest.mark.postgres
def test_the_register_is_the_newsrooms_own(db, tenant):
    site = setup_site(db, tenant)
    with db.tenant(tenant) as s:
        quality.record(s, tenant, site, "topic", "topic:mine")
    with db.tenant("another") as s:
        repo.ensure_tenant(s, "another", "another")
        assert not s.execute(select(m.quality_events)).all() and not s.execute(select(m.quality_daily)).all()


def test_old_facts_go_and_the_beginning_stays(db, tenant):
    site = setup_site(db, tenant)
    with db.tenant(tenant) as s:
        s.execute(text("DELETE FROM editor.quality_events"))
        quality.begin(s, tenant, NOW - timedelta(days=400))
        quality.record(s, tenant, site, "topic", "topic:old", at=NOW - timedelta(days=200))
        quality.record(s, tenant, site, "topic", "topic:new", at=NOW - timedelta(days=100))
    quality.prune(db, tenant, NOW)
    assert [e.key for e in events(db, tenant)] == ["topic:new"]
    with db.tenant(tenant) as s:
        assert quality.since(s, site, ROME) == date(2025, 11, 24)


# --- the page, the reasons and the reports ------------------------------------------------


ANGLE = "Open Fiber completa la rete in fibra nei quartieri di Bari"


def _with_register(db, tenant, began=date(2026, 10, 1)):
    """An article out, and a register of a few facts begun on `began`."""
    d, target = _article(db, tenant)
    with db.tenant(tenant) as s:
        s.execute(text("DELETE FROM editor.quality_events"))
        s.execute(update(m.proposals).where(m.proposals.c.id == d.proposal_id).values(angle=ANGLE))
        quality.begin(s, tenant, datetime(began.year, began.month, began.day, 5, tzinfo=UTC))
    return d, target


def test_the_page_shows_numbers_facts_and_no_false_zeros(db, tenant):
    from test_ui import logged_in

    d, target = _with_register(db, tenant)
    today = datetime.now(ROME).date()
    with db.tenant(tenant) as s:
        quality.sentences(s, tenant, d, [("Il fatturato raddoppia.", None, "numbers")])
        s.execute(update(m.quality_events).where(m.quality_events.c.kind == quality.START).values(at=datetime.now(UTC)))
    c = logged_in(db, tenant, "viewer")
    page = c.get("/quality?by=day&open=sentences").text
    assert "Il fatturato raddoppia." in page and "numeri che le fonti non riportano · 1" in page
    assert "Non è il conto degli errori evitati" in page
    old = c.get(f"/quality?by=day&d={(today - timedelta(days=3)).isoformat()}").text
    assert "Non ancora contato in questo periodo" in old
    for odd in ("?by=year&d=boh&open=nothing", "?d=9999-12-31", "?d=0001-01-01", "?by=month&d=0001-01-01"):
        assert c.get(f"/quality{odd}").status_code == 200, odd


def test_an_update_online_says_why(db, tenant):
    from test_ui import logged_in

    d, target = _with_register(db, tenant)
    pid = _out(db, tenant, d, target, datetime.now(UTC))
    c = logged_in(db, tenant, "owner")
    assert 'name="reason" required' in c.get(f"/drafts/{d.id}").text
    assert "Scegli perché" in c.post(f"/ui/publications/{pid}/update", data={}).text
    assert "Rettifica segnata" in c.post(f"/ui/drafts/{d.id}/corrected", data={"note": "la data era sbagliata"}).text
    found = events(db, tenant, "correction")
    assert [(e.reason, e.ref["why"]) for e in found] == [("outside", "la data era sbagliata")]
    viewer = logged_in(db, tenant, "viewer")
    assert viewer.post(f"/ui/drafts/{d.id}/corrected", data={}).status_code == 403


def test_the_monthly_report_goes_once_and_only_for_a_whole_month(db, admin, tenant):
    from editor import weekly
    from test_weekly_search import FakeSMTP, mail_settings

    d, target = _with_register(db, tenant, date(2026, 10, 1))
    with db.tenant(tenant) as s:
        s.execute(insert(m.recipients).values(tenant_id=tenant, channel="email", address="anna@blog.example"))
        for month, n in ((10, 1), (11, 3)):
            for i in range(n):
                quality.store(s, tenant, d.site_id, date(2026, month, 3 + i), {"refused": (1, {"reasons": {"editor": 1}})})
    _, w, (subject, body, page) = weekly.build(db, tenant, date(2026, 11, 1), mail_settings(), store=False, period="month")
    assert "nov 2026" in subject and w.end == date(2026, 11, 30)
    assert "Bozze respinte: 3 (prima 1)" in body and "non un errore evitato" in page
    first = datetime(2026, 12, 1, 9, tzinfo=ROME)  # a Tuesday: the weekly one is due too
    assert weekly.run(db, admin, mail_settings(), now=first, smtp_factory=FakeSMTP)[f"{tenant}:month"]["sent"] == 1
    assert f"{tenant}:month" not in weekly.run(db, admin, mail_settings(), now=first + timedelta(hours=1), smtp_factory=FakeSMTP)
    with db.tenant(tenant) as s:  # begun in the middle of the month: not told as if it were whole
        s.execute(update(m.quality_events).where(m.quality_events.c.kind == quality.START).values(
            at=datetime(2026, 12, 15, tzinfo=UTC)))
    january = datetime(2027, 1, 1, 9, tzinfo=ROME)
    assert f"{tenant}:month" not in weekly.run(db, admin, mail_settings(), now=january, smtp_factory=FakeSMTP)


# --- a new fact on an article online (refresh.py) -----------------------------------------


class Model:
    def __init__(self, answer):
        self.answer, self.asked = answer, 0

    def chat_json(self, system, user, validate, model=None, attempts=2):
        self.asked += 1
        self.prompt = user
        return validate(self.answer), []


def _news_after(db, tenant, d, n=1, title=None, angle=ANGLE):
    """`n` proposals closed as already told, each with a news item newer than the article."""
    archive = repo.archive_of(db, tenant)
    si, now = m.source_items, datetime.now(UTC)
    out = []
    for i in range(n):
        with db.tenant(archive) as s:
            old = s.execute(select(si).limit(1)).one()._mapping
            row = {k: v for k, v in old.items() if k != "id"}
            key = f"{tenant}-{d.id}-{i}"
            new = s.execute(insert(si).values({**row, "external_id": key, "url": f"https://news.example/{key}",
                                               "canonical_url": f"https://news.example/{key}", "url_hash": key,
                                               "content_hash": key, "title": f"{title or d.title}: arrivano i dati {i}",
                                               "published_at": now, "fetched_at": now, "duplicate_of": None})
                            .returning(si.c.id)).scalar()
        with db.tenant(tenant) as s:
            p = s.execute(select(m.proposals).where(m.proposals.c.id == d.proposal_id)).one()._mapping
            row = {k: v for k, v in p.items() if k != "id"}
            pid = s.execute(insert(m.proposals).values({
                **row, "title": title or d.title, "angle": angle, "status": "rejected", "decided_by": ap.AUTO, "created_at": now})
                .returning(m.proposals.c.id)).scalar()
            s.execute(insert(m.proposal_citations).values(tenant_id=tenant, proposal_id=pid, item_id=new))
        out.append((pid, new))
    return out


def test_a_new_fact_is_suggested_once_and_a_person_decides(db, tenant):
    d, target = _with_register(db, tenant)
    pid = _out(db, tenant, d, target, datetime.now(UTC) - timedelta(days=2))
    model = Model({"update": True, "fact": "La rete copre anche la provincia dal 3 gennaio."})
    assert refresh.look(db, tenant, d.site_id, model) == 0 and model.asked == 0  # nothing new: no call
    (_, item), = _news_after(db, tenant, d)
    assert refresh.look(db, tenant, d.site_id, model) == 1 and "arrivano i dati" in model.prompt
    assert refresh.look(db, tenant, d.site_id, model) == 0 and model.asked == 1
    with db.tenant(tenant) as s:
        (x,) = refresh.waiting(s, d.site_id)
    assert x["status"] == "open" and x["draft_id"] == d.id and len(x["news"]) == 1

    from test_ui import logged_in
    c = logged_in(db, tenant, "editor")
    assert "La rete copre anche la provincia" in c.get("/quality").text
    assert "È arrivato un fatto nuovo" in c.get(f"/drafts/{d.id}").text
    args = refresh.take(db, tenant, x["id"], "Anna")
    assert args["replaces"] == d.id and "3 gennaio" in args["notes"]
    assert refresh.take(db, tenant, x["id"], "Anna") is None  # asked once
    with db.tenant(tenant) as s:
        cited = set(s.execute(select(m.proposal_citations.c.item_id).where(
            m.proposal_citations.c.proposal_id == d.proposal_id)).scalars())
        assert item in cited
        quality.updated(s, tenant, d, "news", "Anna")
        assert not refresh.waiting(s, d.site_id)
    assert not events(db, tenant, "correction") and pid


def test_a_doubt_costs_a_call_only_once_and_three_a_day_at_most(db, tenant):
    d, target = _with_register(db, tenant)
    _out(db, tenant, d, target, datetime.now(UTC) - timedelta(days=2))
    _news_after(db, tenant, d, 5)
    model = Model({"update": False, "fact": None})
    for _ in range(8):
        assert refresh.look(db, tenant, d.site_id, model) == 0
    assert model.asked == refresh.PER_DAY


def test_another_story_is_never_asked_about(db, tenant):
    d, target = _with_register(db, tenant)
    _out(db, tenant, d, target, datetime.now(UTC) - timedelta(days=2))
    with db.tenant(tenant) as s:
        s.execute(update(m.proposals).where(m.proposals.c.id == d.proposal_id).values(angle=ANGLE))
    _news_after(db, tenant, d, title="Mostra di pittura fiamminga aperta a Vienna", angle="I quadri e le sale")
    model = Model({"update": True, "fact": "Non deve succedere mai."})
    assert refresh.look(db, tenant, d.site_id, model) == 0 and model.asked == 0


def test_a_version_never_written_can_be_asked_again(db, tenant):
    d, target = _with_register(db, tenant)
    _out(db, tenant, d, target, datetime.now(UTC) - timedelta(days=2))
    _news_after(db, tenant, d)
    refresh.look(db, tenant, d.site_id, Model({"update": True, "fact": "Arrivano i dati della provincia."}))
    u = m.update_suggestions
    with db.tenant(tenant) as s:
        sid = refresh.waiting(s, d.site_id)[0]["id"]
    refresh.take(db, tenant, sid, "Anna")
    with db.tenant(tenant) as s:
        assert refresh.waiting(s, d.site_id)[0]["status"] == "writing"
        s.execute(update(u).values(decided_at=datetime.now(UTC) - timedelta(hours=1)))
        assert refresh.waiting(s, d.site_id)[0]["status"] == "open"  # the job failed
    assert refresh.take(db, tenant, sid, "Anna")
    assert refresh.dismiss(db, tenant, sid, "Anna") and not refresh.dismiss(db, tenant, sid, "Anna")
