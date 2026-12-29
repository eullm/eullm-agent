"""Il Punto della Sera, the analysis in the articles and the stock phrases
of machine-written text (Francesco 2026-11-05)."""

import json
import re
import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import respx
from sqlalchemy import insert, select, update

from editor import autopilot as ap, drafts, evening as ev, models as m, publishing as pub, style
from editor.core_client import CoreClient
from editor.schedule import Runner

from conftest import set_plan
from test_drafts import accepted_proposal, chat
from test_publishing import public_resolver
from test_ui import logged_in

CORE = "http://core.test/v1/llm/chat"


def core():
    return CoreClient("http://core.test", "tok")


def test_stock_phrases_are_found_in_the_article_language():
    assert style.stock("Non si tratta solo di un accordo, ma di una svolta.", "it") == ["Non si tratta solo di"]
    assert style.stock("L'intesa rappresenta un passo importante per il settore.", "it")
    assert style.stock("Resta da vedere se il governo approverà.", "it")
    assert style.stock("La decisione gioca un ruolo chiave nel piano.", "it")
    assert style.stock("This marks a turning point and underscores the importance of chips.", "en")
    assert style.stock("It remains to be seen whether rates fall.", "en") == ["remains to be seen"]
    # Plain news writing is left alone, and a language without a list too.
    assert not style.stock("Il governo ha approvato il decreto con 12 voti di scarto.", "it")
    assert not style.stock("The central bank cut rates by 0.25 points.", "en")
    assert not style.stock("Resta da vedere se il governo approverà.", "pt")


def test_a_stock_phrase_is_reworded_where_it_stands(db, tenant):
    pid, cited = accepted_proposal(db, tenant)
    one = [cited[0]]
    article = json.dumps({"title": "Bari in fibra", "subtitle": "La rete è completa", "sections": [
        {"heading": None, "claims": [
            {"text": "Open Fiber ha completato la rete a Bari.", "sources": one},
            {"text": "Il cantiere rappresenta un passo importante per la città.", "sources": one},
            {"text": "I lavori sono finiti.", "sources": one}]}]})
    asked = []

    def answer(request):
        asked.append(json.loads(request.content)["messages"])
        if len(asked) == 1:
            return chat(article)
        return chat(json.dumps({"sentences": {"1": "Con il cantiere la città ha la fibra in ogni quartiere."}}))

    with respx.mock() as router:
        router.post(CORE).mock(side_effect=answer)
        did = drafts.write_draft(db, tenant, pid, core(), None)
    assert "none of the stock phrases" in asked[0][0]["content"]  # the writer is told first
    assert 'Stock phrases: "rappresenta un passo"' in asked[1][-1]["content"]
    with db.tenant(tenant) as s:
        d = s.execute(select(m.drafts).where(m.drafts.c.id == did)).one()
    assert "passo importante" not in d.body_md and "fibra in ogni quartiere" in d.body_md


def test_the_writer_is_asked_for_a_critical_reading_only_on_the_facts(db, tenant):
    from editor.drafts import _analysis_lines

    assert "Cosa cambia" in _analysis_lines({})[0] and "never as news" in _analysis_lines({})[0]
    assert _analysis_lines({"settings": {"auto": {"analysis": False}}}) == []
    assert any("presents the newsroom's own reading as an established fact" in r for r in ap.RULES)


def _day(db, tenant, n=3):
    """n articles of the site published in the last hours."""
    pid, cited = accepted_proposal(db, tenant)
    dids = []
    for k in range(n):
        article = json.dumps({"title": f"Notizia numero {k + 1} della giornata", "subtitle": "", "sections": [
            {"heading": None, "claims": [
                {"text": f"Open Fiber ha completato la rete a Bari, fase {k + 1}.", "sources": [cited[0]]},
                {"text": "La rete in fibra è completa.", "sources": [cited[0]]},
                {"text": "I lavori sono finiti.", "sources": [cited[0]]}]}]})
        with respx.mock() as router:
            router.post(CORE).mock(return_value=chat(article))
            dids.append(drafts.write_draft(db, tenant, pid, core(), None))
    with db.tenant(tenant) as s:
        site_id = s.execute(select(m.drafts.c.site_id).where(m.drafts.c.id == dids[0])).scalar()
        s.execute(update(m.drafts).where(m.drafts.c.id.in_(dids)).values(status="approved", decided_by="test"))
    target = pub.add_target(db, tenant, site_id, "webhook", "sito", {"url": "https://hooks.example/it"}, None)
    now = datetime.now(UTC)
    with db.tenant(tenant) as s:
        for k, did in enumerate(dids):
            s.execute(insert(m.publications).values(
                tenant_id=tenant, draft_id=did, target_id=target, mode="publish", payload={}, status="published",
                requested_by="test", decided_by="test", published_at=now - timedelta(hours=k + 1),
                external_url=f"https://blog.example/articoli/notizia-{k + 1}"))
    return site_id, dids, target


def is_plan(msgs):
    return "you decide what it is about" in msgs[0]["content"]


def plan_reply(msgs, picks=None, **more):
    """A plan of the director: the first article of today, or `picks`
    [(id, role)]."""
    today = msgs[1]["content"].split("Today's articles:")[1]
    ids = [int(x) for x in re.findall(r"^\[(\d+)\]", today, re.M)]
    picks = picks if picks is not None else [(i, "central" if n == 0 else "consequence") for n, i in enumerate(ids)]
    return chat(json.dumps({
        "format": "analysis", "question": "Che cosa cambia per chi abita a Bari?",
        "answer": "La rete è finita, resta da vedere chi la usa.", "theme": "la fine dei lavori della fibra a Bari",
        "picks": [{"id": i, "role": r, "adds": "Senza questa notizia manca la durata del cantiere."} for i, r in picks],
        "limits": ["La fine dei lavori è dichiarata dall'azienda"], "new": "Mette in fila le fasi.",
        "closing": "Quanti attiveranno la linea.", **more}))


def _analysis(asked):
    def answer(request):
        msgs = json.loads(request.content)["messages"]
        asked.append(msgs)
        if is_plan(msgs):
            return plan_reply(msgs)
        if "editor-in-chief" in msgs[0]["content"]:
            return chat(json.dumps({"publish": True, "problems": [], "section": "Rete"}))
        ids = [int(x) for x in re.findall(r"^\[(\d+)\]", msgs[-1]["content"], re.M)]
        return chat(json.dumps({"title": "Bari chiude la rete in fibra", "subtitle": "Tre fasi in un giorno",
                                "sections": [
                                    {"heading": None, "claims": [
                                        {"text": "A Bari la rete in fibra è completa.", "sources": ids[:1]},
                                        {"text": "Le fasi del giorno raccontano lo stesso cantiere.", "sources": ids}]},
                                    {"heading": "In breve", "claims": [
                                        {"text": "I lavori sono finiti.", "sources": ids[-1:]}]}]}))
    return answer


def test_the_evening_analysis_reads_the_day_and_links_its_articles(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, dids, target = _day(db, tenant)
    with db.tenant(tenant) as s:
        assert ev.save(s, site_id, {"enabled": True, "hour": 21, "min_articles": 3})
        body = s.execute(select(m.editorial_profiles.c.body).where(m.editorial_profiles.c.site_id == site_id,
                                                                   m.editorial_profiles.c.status == "approved")).scalar()
        assert ev.allowed(s)
    assert ev.due(body, datetime(2026, 11, 5, 21, 10)) and not ev.due(body, datetime(2026, 11, 5, 20, 59))

    # Once a day, past its hour: the tick queues it and remembers the day.
    done = []
    Runner.evening(SimpleNamespace(db=db), tenant, datetime(2026, 11, 5, 20, 30, tzinfo=UTC), "Europe/Rome", done, [])
    Runner.evening(SimpleNamespace(db=db), tenant, datetime(2026, 11, 5, 21, 30, tzinfo=UTC), "Europe/Rome", done, [])
    with db.tenant(tenant) as s:
        jobs = s.execute(select(m.jobs.c.subject).where(m.jobs.c.kind == "evening")).scalars().all()
    assert jobs == [f"evening {site_id} 2026-11-05"] and done == ["evening"]

    asked = []
    with respx.mock() as router:
        router.post(CORE).mock(side_effect=_analysis(asked))
        did = ev.write(db, tenant, site_id, core(), datetime.now(UTC), "Europe/Rome")
    # First the choice, on the whole day; then the writing, from the articles chosen.
    assert is_plan(asked[0]) and "rests on: " in asked[0][-1]["content"]
    assert all(f"Notizia numero {k} della giornata" in asked[0][-1]["content"] for k in (1, 2, 3))
    prompt = asked[1][-1]["content"]
    assert "Question: Che cosa cambia per chi abita a Bari?" in prompt and "CENTRAL Notizia numero 1" in prompt
    assert "La fine dei lavori è dichiarata dall'azienda" in prompt
    with db.tenant(tenant) as s:
        d = s.execute(select(m.drafts).where(m.drafts.c.id == did)).one()
        fmt = s.execute(select(m.proposals.c.format).where(m.proposals.c.id == d.proposal_id)).scalar()
    assert fmt == "evening" and d.seo["section"] == "Analisi e Approfondimenti"
    assert d.subtitle.startswith("Il Punto della Sera.")
    assert "https://blog.example/articoli/notizia-1" in d.body_md and "Notizia numero 2 della giornata" in d.body_md

    # With the automatic newsroom on it goes out by itself, read with the evening rules, in its own section.
    with db.tenant(tenant) as s:
        assert ap.save(s, site_id, {**ap.DEFAULTS, "enabled": True, "min_opportunity": 0, "hours": [0, 24],
                                    "min_sources": 2, "sections": ["Rete"], "target_id": target})
    sent = []
    with respx.mock() as router:
        router.post(CORE).mock(side_effect=_analysis(asked))
        out = ap.finish(db, tenant, did, core(), sent.append)
    assert "Question of the piece: Che cosa cambia per chi abita a Bari?" in asked[-1][-1]["content"]
    assert "evening analysis" in asked[-1][0]["content"] and "joins separate news events" not in asked[-1][0]["content"]
    assert out.get("target") == "sito", out
    with db.tenant(tenant) as s:
        p = s.execute(select(m.publications).where(m.publications.c.id == sent[0])).one()
    assert p.payload["section"] == "Analisi e Approfondimenti"
    # The analysis itself is never one of the day's articles of the next one.
    with db.tenant(tenant) as s:
        s.execute(update(m.publications).where(m.publications.c.id == sent[0]).values(
            status="published", published_at=datetime.now(UTC), external_url="https://blog.example/punto"))
        assert did not in {r.id for r in ev.published(s, site_id, datetime.now(UTC))}


def test_the_evening_analysis_is_never_lost_for_its_headline(db, tenant, monkeypatch):
    """aitoday.it, 2026-11-06: the evening analysis discarded because its
    title and subtitle said more than the day's articles. Its headline goes
    plain (name and date) and it is read again; refused still, it waits for
    a person, never discarded."""
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, dids, target = _day(db, tenant)
    with db.tenant(tenant) as s:
        assert ev.save(s, site_id, {"enabled": True, "hour": 21, "min_articles": 3})
        assert ap.save(s, site_id, {**ap.DEFAULTS, "enabled": True, "min_opportunity": 0, "hours": [0, 24],
                                    "min_sources": 2, "sections": ["Rete"], "target_id": target})
        s.execute(update(m.publications).where(m.publications.c.draft_id.in_(dids)).values(
            published_at=datetime(2026, 11, 6, 18, 0, tzinfo=UTC)))
    asked = []
    with respx.mock() as router:
        router.post(CORE).mock(side_effect=_analysis(asked))
        did = ev.write(db, tenant, site_id, core(), datetime(2026, 11, 6, 20, 5, tzinfo=UTC), "Europe/Rome")
    assert "state no more than the text does" in asked[1][0]["content"]
    verdicts = []

    def editor(refusals):
        def answer(request):
            msgs = json.loads(request.content)["messages"]
            if "editor-in-chief" not in msgs[0]["content"]:
                return chat(json.dumps({"title": "x", "subtitle": "", "sections": []}))  # no correction offered
            verdicts.append(msgs[-1]["content"])
            if len(verdicts) <= refusals:
                return chat(json.dumps({"publish": False, "problems": ["il titolo presenta come fatto un legame"]}))
            return chat(json.dumps({"publish": True, "problems": []}))
        return answer

    sent = []
    with respx.mock() as router:
        router.post(CORE).mock(side_effect=editor(1))
        out = ap.finish(db, tenant, did, core(), sent.append)
    assert out.get("target") == "sito" and out["plain_headline"] and len(sent) == 1, out
    with db.tenant(tenant) as s:
        d = s.execute(select(m.drafts).where(m.drafts.c.id == did)).one()
    # The theme, not the date alone: the section's list says what each evening was about.
    assert d.title == "Il Punto della Sera · La fine dei lavori della fibra a Bari" and d.status == "approved"
    assert d.subtitle == "Il Punto della Sera. Che cosa cambia per chi abita a Bari?"
    assert "La fine dei lavori della fibra a Bari" in verdicts[-1]

    # Refused whatever its headline: it waits for a person.
    with respx.mock() as router:
        router.post(CORE).mock(side_effect=_analysis([]))
        again = ev.write(db, tenant, site_id, core(), datetime(2026, 11, 6, 20, 5, tzinfo=UTC), "Europe/Rome",
                         proposal_id=d.proposal_id)
    verdicts.clear()
    with respx.mock() as router:
        router.post(CORE).mock(side_effect=editor(99))
        out = ap.finish(db, tenant, again, core(), sent.append, rewrite=None)
    assert out.get("held") and not out.get("discarded"), out
    with db.tenant(tenant) as s:
        assert s.execute(select(m.drafts.c.status).where(m.drafts.c.id == again)).scalar() != "rejected"


def test_no_analysis_for_a_thin_day_or_a_plan_without_it(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, _ = _day(db, tenant, n=2)
    with db.tenant(tenant) as s:
        ev.save(s, site_id, {"enabled": True, "min_articles": 3})
    with respx.mock(assert_all_called=False) as router:
        llm = router.post(CORE)
        assert ev.write(db, tenant, site_id, core(), datetime.now(UTC)) is None
    assert not llm.calls
    set_plan(db, tenant, evening=False)
    with db.tenant(tenant) as s:
        assert not ev.allowed(s)
    done = []
    Runner.evening(SimpleNamespace(db=db), tenant, datetime(2026, 11, 5, 22, 0, tzinfo=UTC), "Europe/Rome", done, [])
    assert done == []


def test_a_translation_that_copies_its_english_source_is_reworded_not_lost(db, tenant):
    """aitoday.it, 2026-11-05: English versions missing for news from English
    outlets. Translated into the source's language, a sentence came back as
    the source's own words and the translation was discarded."""
    from editor import translate as tr
    from editor.db import Database
    from sqlalchemy import text as sql

    from test_publishing import approved_draft
    from test_translate import ENGLISH

    did, _ = approved_draft(db, tenant)
    source = "Open Fiber has finished laying the full fibre network across every district of the city of Bari"
    admin = Database.from_url(db.admin_url)
    with admin.engine.begin() as conn:
        conn.execute(sql("UPDATE editor.source_items SET summary = :s WHERE id IN (SELECT cs.item_id FROM "
                         "editor.draft_claim_sources cs JOIN editor.draft_claims c ON c.id = cs.claim_id "
                         "WHERE c.draft_id = :d)"), {"s": source, "d": did})
    admin.engine.dispose()
    copied = dict(ENGLISH, sentences=[source + ".", "The fibre network is complete.", "The works are over."])
    asked = []

    def answer(request):
        asked.append(json.loads(request.content)["messages"])
        if len(asked) <= 3:
            return chat(json.dumps(copied))
        return chat(json.dumps({"sentences": {"0": "In Bari, Open Fiber has now completed its fibre network, which reaches every district of the city."}}))

    with respx.mock() as router:
        router.post(CORE).mock(side_effect=answer)
        tid = tr.translate(db, tenant, did, "en", core())
    with db.tenant(tenant) as s:
        d = s.execute(select(m.drafts).where(m.drafts.c.id == tid)).one()
    assert len(asked) == 4 and "Words taken from the source" in asked[3][-1]["content"]
    assert d.status == "draft" and not d.flags and "reaches every district" in d.body_md


# --- 28 December 2026: one question, only the stories it needs -------------------------------


def _write(db, tenant, site_id, answer, now=None, **kw):
    with respx.mock() as router:
        router.post(CORE).mock(side_effect=answer)
        return ev.write(db, tenant, site_id, core(), now or datetime.now(UTC), "Europe/Rome", **kw)


def _draft(db, tenant, did):
    with db.tenant(tenant) as s:
        return s.execute(select(m.drafts).where(m.drafts.c.id == did)).one()


def _ready(db, tenant, site_id, target=None, n=3):
    with db.tenant(tenant) as s:
        assert ev.save(s, site_id, {"enabled": True, "hour": 21, "min_articles": n})
        if target:
            assert ap.save(s, site_id, {**ap.DEFAULTS, "enabled": True, "min_opportunity": 0, "hours": [0, 24],
                                        "min_sources": 2, "sections": ["Rete"], "target_id": target})


def _one_story(asked, *texts, **plan):
    """The director chooses today's first two articles, and `texts` cite both."""
    def answer(request):
        msgs = json.loads(request.content)["messages"]
        asked.append(msgs)
        ids = [int(x) for x in re.findall(r"^\[(\d+)\]", msgs[1]["content"].split("rticles:\n")[-1], re.M)]
        if is_plan(msgs):
            return plan_reply(msgs, [(ids[0], "central"), (ids[1], "consequence")], **plan)
        lines = texts or ("A Bari la rete in fibra è completa.", "I lavori sono finiti.",
                          "Resta da sapere quante famiglie la useranno.")
        return chat(json.dumps({"sections": [{"heading": None, "claims": [
            {"text": x, "sources": ids[:2]} for x in lines]}], "title": "Bari, la fibra c'è e ora serve usarla",
            "subtitle": "La rete è finita"}))
    return answer


def test_a_story_left_out_is_only_a_link_and_never_reaches_the_writer(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, dids, _ = _day(db, tenant)
    _ready(db, tenant, site_id)
    asked = []
    did = _write(db, tenant, site_id, _one_story(asked))
    d = _draft(db, tenant, did)
    assert "Notizia numero 1" in asked[1][-1]["content"]
    assert "Notizia numero 2" in asked[1][-1]["content"] and "Notizia numero 3" not in asked[1][-1]["content"]
    text, links = d.body_md.split("## Le altre notizie di oggi")
    assert "Notizia numero 3" not in text and text.rstrip().endswith("[^1][^2]")
    assert "- [Notizia numero 3 della giornata](https://blog.example/articoli/notizia-3)" in links
    assert "Notizia numero 1" not in links.split("## Fonti")[0]  # already told
    # A person's edit, or a cut, keeps the links.
    with db.tenant(tenant) as s:
        body = drafts.as_text(drafts.stored_claims(s, did))
    drafts.edit_text(db, tenant, did, d.title, d.subtitle, body)
    assert "## Le altre notizie di oggi" in _draft(db, tenant, did).body_md
    # The reasons are on the proposal, for the draft's page.
    with db.tenant(tenant) as s:
        plan = s.execute(select(m.proposals.c.basis).where(m.proposals.c.id == d.proposal_id)).scalar()["plan"]
    assert [p["title"] for p in plan["picks"]] == [
        "Notizia numero 1 della giornata", "Notizia numero 2 della giornata"]
    page = logged_in(db, tenant, "owner").get(f"/drafts/{did}").text
    assert "Perché queste notizie" in page and "Che cosa cambia per chi abita a Bari?" in page


def test_no_empty_list_when_every_story_is_in_the_piece(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, _ = _day(db, tenant)
    _ready(db, tenant, site_id)
    d = _draft(db, tenant, _write(db, tenant, site_id, _analysis([])))
    assert "Le altre notizie" not in d.body_md and "others" not in d.seo


def test_a_day_without_a_question_gets_a_declared_roundup(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, _ = _day(db, tenant)
    _ready(db, tenant, site_id)
    asked = []
    did = _write(db, tenant, site_id, _one_story(asked, format="roundup", question=None, answer=None, theme=None),
                 now=datetime.now(UTC))
    d = _draft(db, tenant, did)
    assert "tonight's roundup" in asked[1][0]["content"] and "Question:" not in asked[1][-1]["content"]
    assert d.title.startswith("Il Punto della Sera del ") and "Rassegna" in d.subtitle and "opinion" not in d.seo


def test_the_plan_is_checked():
    from editor import evening_plan as ep

    good = {"format": "analysis", "question": "Chi decide quali sistemi?", "answer": "Serve il criterio di chi valuta.",
            "theme": "la legge cinese sull'IA", "picks": [
                {"id": 9, "role": "precedent", "adds": "La stessa domanda in una causa."}, {"id": 1, "role": "central"}]}
    check = ep.validator({1, 2}, {9})
    assert [p["id"] for p in check(good)["picks"]] == [1, 9]
    bad = [
        {"picks": [{"id": 5, "role": "central"}]},  # not given
        {"picks": [{"id": 1, "role": "central"}, {"id": 2, "role": "central", "adds": "x" * 20}]},
        {"picks": [{"id": 1, "role": "central"}, {"id": 2, "role": "evidence", "adds": ""}]},  # no reason to be in
        {"picks": [{"id": 1, "role": "central"}, {"id": 2, "role": "precedent", "adds": "x" * 20}]},  # today's
        {"picks": [{"id": 9, "role": "central"}]},  # an earlier article is not today's story
        {"question": ""}, {"picks": []},
        {"format": "roundup", "picks": [{"id": 9}]},
    ]
    for change in bad:
        try:
            check({**good, **change})
        except ValueError:
            continue
        raise AssertionError(change)


def test_one_story_alone_is_not_an_analysis(db, tenant, monkeypatch):
    """29 December 2026: the piece said again what the morning's article had
    said. Asked once for a second article, then the evening is a roundup."""
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, _ = _day(db, tenant)
    _ready(db, tenant, site_id)
    asked = []

    def answer(request):
        msgs = json.loads(request.content)["messages"]
        if is_plan(msgs):
            asked.append(msgs)
            first = int(re.search(r"^\[(\d+)\]", msgs[1]["content"].split("Today's articles:")[1], re.M).group(1))
            return plan_reply(msgs, [(first, "central")])
        return _one_story([])(request)

    d = _draft(db, tenant, _write(db, tenant, site_id, answer))
    assert len(asked) == 2 and "connects at least 2 articles" in asked[1][-1]["content"]
    assert d.title.startswith("Il Punto della Sera del ") and "Rassegna" in d.subtitle


def test_the_second_article_of_the_plan_is_used(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, _ = _day(db, tenant)
    _ready(db, tenant, site_id)
    asked = []

    def answer(request):
        msgs = json.loads(request.content)["messages"]
        if is_plan(msgs):
            return _one_story([])(request)
        asked.append(msgs)
        res = _one_story([])(request)
        if len(asked) > 1:
            return res
        ids = [int(x) for x in re.findall(r"^\[(\d+)\]", msgs[1]["content"], re.M)]
        return chat(json.dumps({"title": "Bari, la fibra c'è", "subtitle": "La rete è finita", "sections": [
            {"heading": None, "claims": [{"text": x, "sources": ids[:1]} for x in (
                "A Bari la rete in fibra è completa.", "I lavori sono finiti.", "La città ha la sua rete.")]}]}))

    d = _draft(db, tenant, _write(db, tenant, site_id, answer))
    assert len(asked) == 2 and "is never used, and the answer needs it" in asked[1][-1]["content"]
    assert "[^2]" in d.body_md


def _past(db, tenant, site_id, did, target, days):
    """An article of the site, published `days` ago."""
    with db.tenant(tenant) as s:
        when = datetime.now(UTC) - timedelta(days=days)
        s.execute(update(m.publications).where(m.publications.c.draft_id == did).values(published_at=when))


def _positions(db, tenant, site_id, positions):
    from editor import line

    with db.tenant(tenant) as s:
        assert line._edit(s, site_id, lambda st: st.update(positions=positions, opinions=True))


def test_a_position_is_recalled_from_the_article_that_took_it(db, tenant, monkeypatch):
    """28 December 2026: the position of the 19th recalled with a note to the
    article of the 28th. Only what was held, and online, at that hour."""
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, dids, target = _day(db, tenant, n=5)
    _past(db, tenant, site_id, dids[4], target, 9)
    _past(db, tenant, site_id, dids[3], target, 5)
    _ready(db, tenant, site_id, target)
    now = datetime.now(UTC)
    ago = lambda d: (now - timedelta(days=d)).isoformat()  # noqa: E731
    _positions(db, tenant, site_id, [
        {"id": 4, "at": (now + timedelta(days=1)).isoformat(), "subject": "Dal futuro", "stance": "Presa domani.",
         "draft_id": dids[0], "status": "active"},
        {"id": 3, "at": ago(2), "subject": "Mai uscita", "stance": "L'articolo non è online.", "draft_id": 999999,
         "status": "active"},
        {"id": 1, "at": ago(9), "subject": "Fibra a Bari", "stance": "Conta chi la usa, non chi la posa.",
         "draft_id": dids[4], "status": "changed", "changed_by": 4, "changed_at": (now + timedelta(days=1)).isoformat()}])
    asked, tries = [], []

    def answer(request):
        msgs = json.loads(request.content)["messages"]
        asked.append(msgs)
        if is_plan(msgs):
            first = int(re.search(r"^\[(\d+)\]", msgs[1]["content"].split("Today's articles:")[1], re.M).group(1))
            return plan_reply(msgs, [(first, "central"), (dids[4], "precedent")])
        tries.append(1)
        today = int(re.search(r"^\[(\d+)\] CENTRAL", msgs[1]["content"], re.M).group(1))
        cite = [today] if len(tries) == 1 else [dids[4]]
        return chat(json.dumps({"sections": [{"heading": None, "claims": [
            {"text": "A Bari la rete in fibra è completa.", "sources": [today]},
            {"text": "Ci eravamo chiesti chi l'avrebbe usata.", "sources": cite},
            {"text": "I lavori sono finiti.", "sources": [today]}]}], "title": "Bari, la fibra c'è",
            "subtitle": "La rete è finita"}))

    did = _write(db, tenant, site_id, answer, now=now)
    plan = asked[0][-1]["content"]
    assert f"Conta chi la usa, non chi la posa. (article {dids[4]})" in plan  # not yet changed at that hour
    assert "Presa domani" not in plan and "Mai uscita" not in plan
    assert "[%d] PRECEDENT" % dids[4] in asked[1][-1]["content"]
    assert len(tries) == 2 and "without citing an article marked PRECEDENT" in asked[2][-1]["content"]
    d = _draft(db, tenant, did)
    assert "Ci eravamo chiesti chi l'avrebbe usata.[^2]" in d.body_md
    assert "[^2]: [Notizia numero 5 della giornata](https://blog.example/articoli/notizia-5)" in d.body_md
    assert "Notizia numero 5" not in d.body_md.split("## Le altre notizie di oggi")[1].split("## Fonti")[0]


def test_what_is_cut_takes_the_closing_the_headline_and_the_positions_with_it(db, tenant, monkeypatch):
    from editor import line

    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, target = _day(db, tenant)
    _ready(db, tenant, site_id, target)
    _positions(db, tenant, site_id, [])
    texts = ("A Bari la rete in fibra è completa.", "I lavori sono finiti.", "Il cantiere è costato troppo alla città.",
             "La città ha la sua rete.", "Il quartiere vecchio è collegato.", "Per questo il costo decide il giudizio.")
    did = _write(db, tenant, site_id, _one_story([], *texts))
    with db.tenant(tenant) as s:
        sd = s.execute(select(m.drafts.c.seo).where(m.drafts.c.id == did)).scalar()
        s.execute(update(m.drafts).where(m.drafts.c.id == did).values(seo={**sd, "opinion": {
            "evening": True, "positions": [
                {"subject": "Costi", "stance": "Il costo decide il giudizio.", "changes": None},
                {"subject": "Uso", "stance": "Una rete vale per chi la usa.", "changes": None}]}}))
    reads = []

    def answer(request):
        msgs = json.loads(request.content)["messages"]
        if "removed some sentences" in msgs[0]["content"]:
            assert "Il cantiere è costato troppo" in msgs[-1]["content"].split("Removed:")[1]
            return chat(json.dumps({"drop": [], "rewrite": {"4": "Per questo il giudizio spetta a chi userà la rete."},
                                    "title": "Bari, la rete è finita", "subtitle": "Il giudizio spetta a chi la usa",
                                    "seo_title": None, "seo_description": None, "positions": [1]}))
        reads.append(msgs[-1]["content"])
        cut = ["Il cantiere è costato troppo alla città."] if len(reads) == 1 else []
        return chat(json.dumps({"publish": True, "problems": ["il costo non è nelle fonti"] if cut else [], "cut": cut}))

    sent = []
    with respx.mock() as router:
        router.post(CORE).mock(side_effect=answer)
        out = ap.finish(db, tenant, did, core(), sent.append)
    d = _draft(db, tenant, did)
    assert out.get("target") == "sito" and out["cut"] == 1 and len(sent) == 1, out
    assert len(reads) == 2 and "spetta a chi userà la rete" in reads[1]  # read as it goes out
    assert "costo" not in d.body_md and d.title == "Il Punto della Sera · Bari, la rete è finita"
    with db.tenant(tenant) as s:
        body = s.execute(select(m.editorial_profiles.c.body).where(
            m.editorial_profiles.c.site_id == site_id, m.editorial_profiles.c.status == "approved")).scalar()
    # The positions survive the correction (they were lost with every edit until 0.40.2), those left standing.
    assert [p["subject"] for p in line.active(body)] == ["Uso"]


def test_a_realignment_that_adds_something_is_refused(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, _ = _day(db, tenant)
    _ready(db, tenant, site_id)
    did = _write(db, tenant, site_id, _one_story([]))
    d = _draft(db, tenant, did)
    for new in ("Resta da sapere se 300 famiglie la useranno.", "Resta da sapere se Telecom la userà."):
        with respx.mock() as router:
            router.post(CORE).mock(return_value=chat(json.dumps({"rewrite": {"2": new}, "title": None})))
            assert not ev.realign(db, tenant, d, ["x"], core())
    assert _draft(db, tenant, did).body_md == d.body_md


def test_written_again_it_keeps_to_the_plan_and_never_fills_up(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, _ = _day(db, tenant)
    _ready(db, tenant, site_id)
    did = _write(db, tenant, site_id, _one_story([]))
    asked = []
    again = _write(db, tenant, site_id, _one_story(asked), notes="la chiusa non regge",
                   proposal_id=_draft(db, tenant, did).proposal_id)
    assert "la chiusa non regge" in asked[0][-1]["content"]
    assert "Never add stories to make up for what was refused" in asked[0][-1]["content"]
    assert _draft(db, tenant, again).version == 2


def test_the_director_sees_the_last_evenings_and_what_does_not_fit(db, tenant, monkeypatch):
    """The previews of 20 to 28 December 2026: every evening the same
    question, and a fourth case left out of "three uses"."""
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, target = _day(db, tenant)
    _ready(db, tenant, site_id)
    asked = []
    did = _write(db, tenant, site_id, _one_story(asked, against=["Una fase su tre è solo annunciata."]))
    assert "The last evenings" not in asked[0][-1]["content"]
    assert "- Una fase su tre è solo annunciata." in asked[1][-1]["content"]
    now = datetime.now(UTC)
    with db.tenant(tenant) as s:
        s.execute(insert(m.publications).values(
            tenant_id=tenant, draft_id=did, target_id=target, mode="publish", payload={}, status="published",
            requested_by="test", decided_by="test", published_at=now + timedelta(hours=1), external_url="https://x.it/p"))
    asked = []
    _write(db, tenant, site_id, _one_story(asked), now=now)  # not yet out at that hour
    assert "The last evenings" not in asked[0][-1]["content"]
    asked = []
    _write(db, tenant, site_id, _one_story(asked), now=now + timedelta(hours=3))
    assert ("serve usarla (Che cosa cambia per chi abita a Bari?)" in
            asked[0][-1]["content"].split("The last evenings")[1].split("Today's articles:")[0])


def test_the_piece_is_about_the_event_and_not_about_what_was_read(db, tenant, monkeypatch):
    """The previews of 24 to 28 December 2026: "che cosa è documentato?" as
    question, and "l'articolo non dice" in the text."""
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, _ = _day(db, tenant)
    _ready(db, tenant, site_id)
    asked = []
    first = _one_story([], "A Bari la rete in fibra è completa.", "L\u2019articolo non precisa quando.", "I lavori sono finiti.")
    then = _one_story([])

    def answer(request):
        msgs = json.loads(request.content)["messages"]
        asked.append(msgs)
        if is_plan(msgs):
            ids = [int(x) for x in re.findall(r"^\[(\d+)\]", msgs[1]["content"].split("Today's articles:")[1], re.M)]
            return plan_reply(msgs, [(ids[0], "central"), (ids[1], "consequence")], question="Che cosa è documentato dei lavori a Bari?")
        return (then if len(msgs) > 2 else first)(request)

    d = _draft(db, tenant, _write(db, tenant, site_id, answer))
    assert len(asked) == 4  # each sent back once; the second time the question stands
    assert "what is proven or documented" in asked[1][-1]["content"]
    assert "talks about the articles read" in asked[3][-1]["content"]
    assert "articolo non precisa" not in d.body_md


def test_an_article_of_a_law_is_not_the_piece_s_own_reading():
    for text in ("L'articolo 5 dice chi risponde dei danni.", "Il progetto ha 81 articoli.",
                 "Tom's Hardware non indica la base del confronto.", "Articles 5 and 6 say who pays."):
        assert not ev.OWN_READING.search(text), text


def test_the_preview_of_a_past_evening_stores_nothing(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, _, _ = _day(db, tenant)
    _ready(db, tenant, site_id)

    def counts():
        with db.tenant(tenant) as s:
            return [len(s.execute(select(t)).all()) for t in (
                m.drafts, m.proposals, m.source_items, m.sources, m.publications, m.jobs, m.proposal_citations)]

    before, asked = counts(), []
    with respx.mock(assert_all_called=False) as router:
        router.post(CORE).mock(side_effect=_one_story(asked))
        out = ev.preview(db, tenant, site_id, core(), datetime.now(UTC), "Europe/Rome")
        # An hour at which nothing was online yet.
        assert ev.preview(db, tenant, site_id, core(), datetime.now(UTC) - timedelta(days=2), "Europe/Rome") is None
    assert counts() == before
    assert out["left_out"] == ["Notizia numero 3 della giornata"]
    assert "Bari, la fibra c'è e ora serve usarla" in out["body"]


def test_the_preview_command_writes_a_file_a_day(db, tenant, monkeypatch, tmp_path, capsys):
    from editor import cli, runtime

    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, dids, _ = _day(db, tenant)
    _ready(db, tenant, site_id)
    with db.tenant(tenant) as s:
        domain = s.execute(select(m.sites.c.domain).where(m.sites.c.id == site_id)).scalar()
        s.execute(update(m.publications).where(m.publications.c.draft_id.in_(dids)).values(
            published_at=datetime(2026, 11, 6, 12, 0, tzinfo=UTC)))
    monkeypatch.setattr(cli, "_db", lambda: db)
    monkeypatch.setattr(runtime, "runner", lambda: SimpleNamespace(
        core_for=lambda t: core(), tenants=lambda: [tenant]))
    with respx.mock() as router:
        router.post(CORE).mock(side_effect=_one_story([]))
        cli.main(["evening-preview", domain, "--date", "2026-11-06", "--date", "2026-11-01",
                  "--out", str(tmp_path)])
    out = capsys.readouterr()
    assert "2026-11-01: too few articles" in out.err
    text = (tmp_path / "punto-2026-11-06.md").read_text()
    assert "question: Che cosa cambia per chi abita a Bari?" in text and "  - Notizia numero 3" in text.split("left out:")[1]


def test_a_withdrawn_article_takes_its_positions_with_it(db, tenant, monkeypatch):
    from editor import line

    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, dids, _ = _day(db, tenant, n=2)
    _positions(db, tenant, site_id, [
        {"id": 2, "subject": "Resta", "stance": "Questa resta in piedi.", "draft_id": dids[1], "status": "active"},
        {"id": 1, "subject": "Ritirata", "stance": "Questa se ne va.", "draft_id": dids[0], "status": "active"}])
    with db.tenant(tenant) as s:
        line.withdrawn(s, site_id, dids[0])
        body = s.execute(select(m.editorial_profiles.c.body).where(
            m.editorial_profiles.c.site_id == site_id, m.editorial_profiles.c.status == "approved")).scalar()
    assert [p["subject"] for p in line.active(body)] == ["Resta"]


def test_the_translation_links_the_other_articles_in_its_language(db, tenant, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)
    site_id, dids, target = _day(db, tenant)
    with db.tenant(tenant) as s:
        d = s.execute(select(m.drafts).where(m.drafts.c.id == dids[1])).one()
        tid = s.execute(insert(m.drafts).values(
            tenant_id=tenant, proposal_id=d.proposal_id, site_id=site_id, version=90, title="Story number two",
            body_md="x", language="en", status="approved", decided_by="test", flags=[], generated_by="model", seo={},
            translation_of=dids[1]).returning(m.drafts.c.id)).scalar_one()
        s.execute(insert(m.publications).values(
            tenant_id=tenant, draft_id=tid, target_id=target, mode="publish", payload={}, status="published",
            requested_by="test", decided_by="test", published_at=datetime.now(UTC),
            external_url="https://blog.example/en/two"))
        others = [{"draft_id": i, "title": "x", "url": "https://blog.example/x"} for i in dids[1:]]
        found = ev.others_in(s, others, "en")
    assert found == [{"draft_id": tid, "title": "Story number two", "url": "https://blog.example/en/two"}]


def test_a_chinese_dispatch_is_a_document_and_not_a_landing_page():
    link = SimpleNamespace(url="https://www.news.cn/20261228/x/c.html", in_nav=False)
    page = SimpleNamespace(links=[link])
    assert drafts.document_links(page, "https://www.ai4business.it/x") == [link.url]
