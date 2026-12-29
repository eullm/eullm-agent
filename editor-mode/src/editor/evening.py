"""Il Punto della Sera: the director's analysis of the day.

Every evening, at the hour the owner sets (21 by default, in the
newsroom's time zone), an "editorial director" reads every article the
site published in the last 24 hours and writes one piece (Francesco
2026-11-05). In two steps, since 2026-12-28: it first chooses a question
and only the stories its answer needs (evening_plan.py), then writes from
those alone. The day's other articles are links after the text, in their
own list (`others`), never part of the argument; a day without a question
worth answering gets a declared roundup.

The articles are already in the database: each one cited becomes an item,
linked to its page on the site, and every sentence is checked against them
like any article against its sources (numbers, copying). An earlier article
the piece recalls is cited as itself. The AI editor-in-chief
reads it with the evening rules (autopilot.EVENING_RULES): a link between
two stories that no article states is the newsroom's reading, never news.

It is for the plans that include it (plans.evening) and for a day with
enough articles; with the automatic newsroom on it goes out by itself,
otherwise it waits in Drafts for the director.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from . import drafts, evening_plan, line, models as m, quality, quotas, repo, seo, style, usage
from .core_client import CoreError, extract_json
from .i18n import N_
from .progress import step

log = logging.getLogger(__name__)

FORMAT = "evening"  # proposals.format of the analysis
BY = "direttore AI"  # who decides on its proposal (not the automatic newsroom: it does not take a day's article)
WINDOW = timedelta(hours=24)
RECENT = 5  # past evening pieces the director is shown
ARTICLES = "https://articles.redazia.invalid/"  # the newsroom's source rows for its own articles, never collected
MAX_ARTICLES = 40  # read for one analysis, the latest first
TEXT = 9000  # characters of each chosen article the writer reads: whole, its view at the end included
OTHERS = 12  # links to the day's other articles, after the text

PIECE = {"it": "Il Punto della Sera", "en": "The Evening Brief", "de": "Der Abendbericht",
         "fr": "Le Point du soir", "es": "El Punto de la Noche"}
SECTION = {"it": "Analisi e Approfondimenti", "en": "Analysis", "de": "Analysen und Hintergründe",
           "fr": "Analyses et décryptages", "es": "Análisis y profundización"}
DEFAULTS = {"enabled": False, "hour": 21, "min_articles": 6, "section": ""}
MONTHS = {
    "it": ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre", "ottobre",
           "novembre", "dicembre"],
    "en": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"],
    "de": ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
           "November", "Dezember"],
    "fr": ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
           "novembre", "décembre"],
    "es": ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
           "noviembre", "diciembre"],
}
DATED = {"it": "{piece} del {d} {month}", "en": "{piece}, {d} {month}", "de": "{piece} vom {d}. {month}",
         "fr": "{piece} du {d} {month}", "es": "{piece} del {d} de {month}"}
PLAIN_SUBTITLE = {
    "it": "Le notizie del giorno lette insieme dal caporedattore AI.",
    "en": "The day's news read together by the AI editor-in-chief.",
    "de": "Die Nachrichten des Tages, zusammen gelesen vom KI-Chefredakteur.",
    "fr": "Les nouvelles du jour lues ensemble par le rédacteur en chef IA.",
    "es": "Las noticias del día leídas juntas por el redactor jefe IA.",
}
ROUNDUP_SUBTITLE = {
    "it": "Rassegna: le notizie del giorno che contano, una per una.",
    "en": "Roundup: the day's news that matter, one by one.",
    "de": "Überblick: die wichtigen Nachrichten des Tages, eine nach der anderen.",
    "fr": "Revue du jour : les nouvelles qui comptent, une par une.",
    "es": "Resumen: las noticias del día que importan, una por una.",
}


class _Evening(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = False
    hour: int = Field(DEFAULTS["hour"], ge=0, le=23)
    min_articles: int = Field(DEFAULTS["min_articles"], ge=2, le=50)
    section: str = Field("", max_length=80)


def settings_of(body: dict | None) -> dict:
    return {**DEFAULTS, **(((body or {}).get("settings") or {}).get("evening") or {})}


def check_settings(values: dict) -> dict:
    try:
        cfg = _Evening.model_validate(values).model_dump()
    except ValidationError as e:
        raise ValueError("; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"
                                   for err in e.errors()[:3])) from None
    cfg["section"] = " ".join(cfg["section"].split())
    return cfg


def save(s, site_id: int, values: dict) -> bool:
    from .profile import _set_settings

    return _set_settings(s, site_id, evening=check_settings(values))


def section_of(cfg: dict, language: str | None) -> str:
    return cfg.get("section") or SECTION.get((language or "it")[:2], SECTION["it"])


def allowed(s) -> bool:
    """The plan includes the evening analysis and the newsroom is paid for."""
    row = s.execute(select(m.tenants.c.evening, m.tenants.c.proposals_only)).first()
    return row is None or (row.evening is not False and row.proposals_only is None)


def due(body: dict | None, local: datetime) -> bool:
    """Whether the analysis of this day is still to be written: on, past its
    hour, and not yet done today."""
    cfg = settings_of(body)
    last = ((body or {}).get("settings") or {}).get("evening_last")
    return bool(body) and cfg["enabled"] and local.hour >= cfg["hour"] and last != local.date().isoformat()


def _online(s, site_id: int, since: datetime, until: datetime) -> list:
    """The site's articles published between two moments and still online, in
    its own language (no translations, no evening analyses), latest first,
    once each."""
    p, d, t, pr = m.publications.c, m.drafts.c, m.publish_targets.c, m.proposals.c
    rows = s.execute(
        select(d.id, d.title, d.subtitle, d.seo, d.language, p.external_url, p.published_at)
        .select_from(m.publications.join(m.drafts, d.id == p.draft_id)
                     .join(m.publish_targets, t.id == p.target_id)
                     .join(m.proposals, pr.id == d.proposal_id))
        .where(d.site_id == site_id, d.translation_of.is_(None), p.status == "published", p.mode == "publish",
               p.withdrawn_at.is_(None), p.published_at >= since, p.published_at <= until,
               t.kind.in_(("github", "wordpress", "webhook")), pr.format != FORMAT)
        .order_by(p.published_at.desc(), p.id)).all()
    out: dict = {}
    for r in rows:
        out.setdefault(r.id, r)
    return list(out.values())


def published(s, site_id: int, now: datetime) -> list:
    """The site's articles of the last 24 hours."""
    return _online(s, site_id, now - WINDOW, now)[:MAX_ARTICLES]


def _article_text(s, draft_id: int) -> str:
    out, last = [], None
    for c in drafts.stored_claims(s, draft_id):
        if c["section"] and c["section"] != last:
            out.append(f"## {c['section']}")
        last = c["section"]
        out.append(c["text"])
    return "\n".join(out)


def _source(s, tenant_id: str, site_id: int, name: str) -> int:
    """The site's source row for its own articles: rejected, so it is never
    collected nor followed, and with no site, so no list shows it."""
    url = f"{ARTICLES}{site_id}"
    src = m.sources.c
    found = s.execute(select(src.id).where(src.url == url, repo.own())).scalar()
    if found is not None:
        return found
    return s.execute(insert(m.sources).values(
        tenant_id=tenant_id, kind="rss", name=name, url=url, config={}, weight=1.0, site_id=None,
        status="rejected", origin="manual", evidence={}, shared=False,
    ).returning(m.sources.c.id)).scalar_one()


def _items(s, tenant_id: str, site_id: int, domain: str, rows: list) -> dict[int, int]:
    """Each article as an item the analysis can cite, by its draft: linked to
    its page and marked as a copy of the news it told, so it never becomes
    news itself. An article corrected since is read as it is now."""
    from .normalize import canonical_url, content_hash, sha256_hex

    source = _source(s, tenant_id, site_id, domain)
    slash = seo.slash_style(s, site_id)
    si = m.source_items.c
    out = {}
    for r in rows:
        told = next((i for c in drafts.stored_claims(s, r.id) for i in c["sources"]), None)
        if told is None:
            continue
        url = _address(r, site_id, slash)
        key = sha256_hex(canonical_url(url))
        text = _article_text(s, r.id)
        found = s.execute(select(si.id, si.source_id, si.content, si.title)
                          .join(m.sources, m.sources.c.id == si.source_id)
                          .where(si.url_hash == key, repo.own())).first()
        if found is None:
            item = s.execute(insert(m.source_items).values(
                tenant_id=tenant_id, source_id=source, url=url, canonical_url=canonical_url(url), url_hash=key,
                content_hash=content_hash(r.title, text[:500]), title=r.title, summary=r.subtitle or "",
                metrics={"section": (r.seo or {}).get("section")}, minhash=[], duplicate_of=told, content=text,
                published_at=r.published_at, content_fetched_at=datetime.now(UTC),
            ).on_conflict_do_nothing().returning(si.id)).scalar()
        else:
            item = found.id
            if found.source_id == source and (found.content, found.title) != (text, r.title):
                s.execute(update(m.source_items).where(si.id == item).values(
                    title=r.title, summary=r.subtitle or "", content=text))
        if item is not None:
            out[r.id] = item
    return out


def _address(r, site_id: int, slash) -> str:
    return seo.in_site_style(r.external_url, slash) or f"{ARTICLES}{site_id}/draft/{r.id}"


def _topic(s, tenant_id: str) -> int:
    """The topic its proposals hang on: one per newsroom, with no news and an
    old date, so no clustering and no list ever picks it up."""
    tp = m.topics.c
    found = s.execute(select(tp.id).where(tp.label == PIECE["it"], tp.labelled_by == BY)).scalar()
    if found is not None:
        return found
    old = datetime(2000, 1, 1, tzinfo=UTC)
    return s.execute(insert(m.topics).values(tenant_id=tenant_id, label=PIECE["it"], keywords=[], labelled_by=BY,
                                             created_at=old, updated_at=old).returning(tp.id)).scalar_one()


_CRAFT = (
    "Use only facts the articles given state: add no fact, number, name, quote or date from elsewhere; a forecast "
    "stays someone's and is attributed. Keep every fact in the order and at the date the articles give it. Keep its "
    "certainty from the articles to the title: a bill, an allegation, a proposal or a test stays one everywhere. "
    "When an article rests on a report of a document, what the report leaves out is said of the report (\"the "
    "Xinhua summary does not give the criteria\"), never of the document (\"the law leaves the criteria open\"). "
    "Give the limits by the way things are said (\"according to\", \"the company says\"), once each; a sentence of its own "
    "only for the one or two that change the answer. The piece is about the event, never an audit of who confirmed "
    "it. Count and say \"only\", \"the first\", \"two in two days\" only after checking it against the whole article and "
    "its dates; add no detail to how things went (who came first, who from outside helped) that is not there; never say that an act worked or limited the damage unless an article does. "
    "Never say what a study, a measure or a decision does not cover, compare or claim unless the article says so. "
    "Never write about sources in general (\"the available sources\") nor about your own reading (\"this is a "
    "reading, not a fact\"): a careful verb is enough. "
    "Tone: analytical, for people who decide, in the manner of Il Sole 24 Ore or The Economist, in the site's "
    "language. No stock openings (\"In questa giornata\", \"Today was\"), no closing formulas (\"In "
    "conclusione\", \"it will be necessary to verify\", \"the fact that could change the judgement is\"). Write in your own words, never copying the articles' "
    "sentences. No em dashes, en dashes or double hyphens as pauses, no triplets of adjectives, none of the stock "
    "phrases of machine-written text (" + style.examples() + "). "
)
_JSON = (
    "Write it as claims: every claim is one to three sentences and lists the ids of the articles it rests on; a "
    "claim that compares two stories cites both. Write the sections first and the headline last, from the text as it "
    "ended. Reply with JSON only: "
    '{"sections": [{"heading": "<or null>", "claims": [{"text": "...", "sources": [<ids>]}]}], '
    '"title": "...", "subtitle": "...", '
    '"seo": {"keyphrase": "<2-4 words>", "title": "<search title, max 60 chars>", '
    '"description": "<meta description, 120-155 chars>", "slug": "<url-words-with-hyphens>"}}'
)
SYSTEM = (
    "You are the editorial director of the news site named below and you write tonight's analysis, the piece named "
    "below, for readers who have already read the day's news. You have already chosen its question, the answer "
    "it argues and the articles it needs, each with what it does for the answer. Rules: "
    "(1) One line of reasoning. Open with the central fact and why it raises the question; then every paragraph "
    "moves towards the answer. The readers know the news: recall it in two or three sentences, then reason. Each article is used only for what it adds to the answer, not summed up: leave "
    "out its other details. Nothing else happened today as far as this piece is concerned: do not mention that "
    "there is other news. "
    "(2) Compare honestly: when two stories stand together say what differs between them, so nobody takes one for "
    "the cause, the proof or the example of the other. A link no article states is written as the newsroom's "
    "reading (\"suggests\", \"read together\"), never as news. "
    "(3) An article marked PRECEDENT is what this site wrote before: recall it in the first person plural with its "
    "date (\"on 19 December we asked...\"), cite it, and say what is different tonight. Recall nothing the site "
    "wrote that is not among the articles marked PRECEDENT. Readers know the newsroom's view printed under "
    "today's articles: go beyond it, do not repeat it. "
    "(4) The last paragraph closes the reasoning: the answer to the question, one circumscribed consequence, or "
    "the precise fact still to come that could change the judgement and why it matters. No new story there and no "
    "heading such as \"Conclusions\". Say the answer in full once: do not state it again in other words along the way. "
    "(5) One hypothetical example is allowed when it makes the answer clearer, declared as such (\"take two "
    "hypothetical uses of the same assistant\"), without names or numbers, citing the article it explains. "
    + _CRAFT +
    "The title says the story and the question of this piece, in words of its own, never the title of one of the "
    "articles nor close to it; it is one clause of at most 90 characters; the subtitle is one analytical sentence. Title, subtitle and search fields speak only "
    "of the piece's subject, state no more than the text does, and do not put side by side stories whose "
    "relation the text explains. "
    "Length follows the reasoning: usually 350 to 900 words; never pad. The first "
    "section has no heading; add others only where the reasoning turns. " + _JSON
)
ROUNDUP_SYSTEM = (
    "You are the editorial director of the news site named below and you write tonight's roundup, the piece named "
    "below. The day has no single question worth an analysis, and the piece says so by its form: the stories "
    "given, one after the other, the most important first, each in a section of its own with a plain heading and "
    "two to four sentences: what happened and why it matters to this site's readers. No sentence ties two "
    "stories together and none looks for a common thread. The first story has no heading. " + _CRAFT
    + "The title and the subtitle are set by the site: give the main story's. " + _JSON
)
# The newsroom's own thinking (line.py): when it has a line or positions, the director's reading
# follows them, and leaves the positions it takes.
LINE = (
    "The newsroom's editorial line and the positions it has taken are given: your reading follows the line and "
    "agrees with the positions; when today's facts make the newsroom change its mind on one, say so plainly in "
    "the text (\"we wrote that ...; today we think ...\") and say which fact did it. Add to the JSON the positions this analysis takes, "
    "at most three, only where it takes a clear stance: " + line.POSITIONS_FORMAT + ".")


def named(title: str, piece: str) -> str:
    """The analysis' title with the name of the piece in front (Francesco,
    2026-11-28: "è uguale anche il titolo": the evening analysis took the
    title of the day's main article, and the two sat side by side on the
    home page)."""
    title = (title or "").strip()
    if not title or title.casefold().startswith(piece.casefold()):
        return title or piece
    return f"{piece} · {title}"


def plain_title(language: str | None, day) -> str:
    """The analysis' name and date, as its title when the one it was given
    said more than the day's articles."""
    lang = (language or "en")[:2] if (language or "en")[:2] in PIECE else "en"
    return DATED[lang].format(piece=PIECE[lang], d=day.day, month=MONTHS[lang][day.month - 1])


def plain_headline(db, tenant_id: str, d) -> bool:
    """The analysis with its theme as title and its question as subtitle, the
    text unchanged (2026-11-06: the evening analysis of aitoday.it discarded
    for a title and a subtitle more certain than the articles). Without a
    theme, its name and date, which in the section's list say nothing (24 and
    26 December 2026). False when it already has them."""
    from datetime import date

    with db.tenant(tenant_id) as s:
        basis = s.execute(select(m.proposals.c.basis).where(m.proposals.c.id == d.proposal_id)).scalar() or {}
        text = drafts.as_text(drafts.stored_claims(s, d.id))
    try:
        day = date.fromisoformat(str(basis.get("evening")))
    except ValueError:
        day = (d.created_at or datetime.now(UTC)).date()
    lang = (d.language or "en")[:2]
    piece = PIECE.get(lang, PIECE["en"])
    plan = basis.get("plan") or {}
    if plan.get("theme") and plan.get("question"):
        theme = plan["theme"][:1].upper() + plan["theme"][1:]
        title, subtitle, short = named(theme, piece), f"{piece}. {plan['question']}", theme
    else:
        title = short = plain_title(d.language, day)
        subtitle = f"{piece}. {PLAIN_SUBTITLE.get(lang, PLAIN_SUBTITLE['en'])}"
    if d.title == title:
        return False
    try:
        drafts.edit_text(db, tenant_id, d.id, title, subtitle, text, search={"title": short[:60], "description": None})
    except (ValueError, LookupError):
        return False
    return True


@dataclass
class Day:
    """What the director has on the table at the hour of the piece. Articles
    are known by their draft's id."""
    site_id: int
    profile_id: int
    profile: dict  # with the positions held at that moment (evening_plan.as_of)
    cfg: dict
    lang: str
    piece: str
    date: str
    domain: str
    rows: dict  # draft id -> the published article, today's and earlier ones
    today: dict[int, drafts.Source]
    earlier: dict[int, drafts.Source] = field(default_factory=dict)
    positions: list[dict] = field(default_factory=list)
    sections: dict[int, str | None] = field(default_factory=dict)
    origins: dict[int, list[str]] = field(default_factory=dict)
    recent: list[str] = field(default_factory=list)  # the last evenings' pieces, latest first


@dataclass
class Piece:
    article: drafts.Article
    plan: dict
    sources: dict[int, drafts.Source]  # by draft id
    seo: seo.Seo


def _origins(s, draft_ids: list[int]) -> dict[int, list[str]]:
    """The outlets each article rests on, once each."""
    c, cs, si, src = m.draft_claims.c, m.draft_claim_sources.c, m.source_items.c, m.sources.c
    out: dict[int, list[str]] = {}
    for r in s.execute(select(c.draft_id, src.name, si.url).select_from(m.draft_claim_sources)
                       .join(m.draft_claims, c.id == cs.claim_id).join(m.source_items, si.id == cs.item_id).join(m.sources, src.id == si.source_id)
                       .where(c.draft_id.in_(draft_ids or [0])).distinct()):
        name = f"{r.name} ({drafts._host(r.url)})"
        if name not in out.setdefault(r.draft_id, []):
            out[r.draft_id].append(name)
    return {k: sorted(v) for k, v in out.items()}


def _recent(s, site_id: int, now: datetime) -> list[str]:
    """The site's last evening pieces before `now`: title, and the question of
    their plan. Without them every evening asked how much was proven
    (the previews of 20 to 28 December 2026)."""
    p, d, pr = m.publications.c, m.drafts.c, m.proposals.c
    rows = s.execute(select(d.id, d.title, pr.basis, p.published_at).select_from(
        m.publications.join(m.drafts, d.id == p.draft_id).join(m.proposals, pr.id == d.proposal_id)).where(
        d.site_id == site_id, d.translation_of.is_(None), pr.format == FORMAT, p.status == "published",
        p.published_at <= now - timedelta(hours=1)).order_by(p.published_at.desc()).limit(RECENT * 3))
    out = {}
    for r in rows:
        question = ((r.basis or {}).get("plan") or {}).get("question")
        out.setdefault(r.id, r.title + (f" ({question})" if question else ""))
    return list(out.values())[:RECENT]


def load(s, site_id: int, now: datetime, tz: str = "UTC") -> Day | None:
    """The day of a site as it was at `now`: nothing published, and no
    position taken, after it. None without an approved profile or with too
    few articles."""
    from zoneinfo import ZoneInfo

    prof = s.execute(select(m.editorial_profiles.c.id, m.editorial_profiles.c.body).where(
        m.editorial_profiles.c.site_id == site_id, m.editorial_profiles.c.status == "approved")).first()
    if prof is None:
        return None
    cfg = settings_of(prof.body)
    rows = published(s, site_id, now)
    slash = seo.slash_style(s, site_id)

    def source(r) -> drafts.Source | None:
        if not any(c["sources"] for c in drafts.stored_claims(s, r.id)):
            return None
        # The notes and the list of sources name each article.
        return drafts.Source(r.id, r.title, _address(r, site_id, slash), r.title, r.subtitle or "",
                             _article_text(s, r.id), r.published_at.date().isoformat())

    today = {r.id: x for r in rows if (x := source(r))}
    if len(today) < cfg["min_articles"]:
        return None
    profile = evening_plan.as_of(s, prof.body, now)
    before = _online(s, site_id, now - timedelta(days=evening_plan.ARCHIVE_DAYS), now - WINDOW)
    by_id = {r.id: r for r in before}
    st = line.state(profile)
    near = {p["id"] for p in line.relevant(profile, " ".join(x.title for x in today.values()),
                                           evening_plan.POSITIONS)}
    positions = [p for p in st["positions"] if p.get("draft_id") in by_id
                 and (p["id"] in near or p.get("changed_by") in near)]
    wanted = dict.fromkeys([p["draft_id"] for p in positions]
                           + [r.id for r in evening_plan.similar([r for r in rows if r.id in today], before)])
    earlier = {i: x for i in wanted if (x := source(by_id[i]))}
    lang = (profile.get("language") or "it")[:2]
    return Day(site_id=site_id, profile_id=prof.id, profile=profile, cfg=cfg, lang=lang,
               piece=PIECE.get(lang, PIECE["en"]), date=now.astimezone(ZoneInfo(tz)).date().isoformat(),
               domain=s.execute(select(m.sites.c.domain).where(m.sites.c.id == site_id)).scalar() or "",
               rows={r.id: r for r in rows} | by_id, today=today, earlier=earlier,
               positions=[p for p in positions if p["draft_id"] in earlier],
               sections={r.id: (r.seo or {}).get("section") for r in rows}, origins=_origins(s, list(today)),
               recent=_recent(s, site_id, now))


# "We wrote that": the site's own past, to be cited as itself (28 December 2026: the position of the
# 19th was recalled with a note to the article of the day).
RECALL = re.compile(
    r"\b(?:(?:l')?abbiamo (?:già )?(?:scritto|sostenuto|chiesto)|avevamo (?:già )?(?:scritto|sostenuto|chiesto)|"
    r"ci (?:eravamo|siamo) (?:già )?(?:chiesti|posti)|scrivevamo|we (?:wrote|argued|asked|have written)|"
    r"wir (?:schrieben|fragten|haben geschrieben)|nous (?:avons écrit|écrivions|demandions)|"
    r"(?:escribimos|escribíamos|hemos escrito|nos preguntábamos))\b", re.IGNORECASE)


def uncited_recalls(article: drafts.Article, plan: dict) -> list[str]:
    """Sentences that recall what the site wrote without citing the earlier
    article that wrote it."""
    past = {p["id"] for p in plan["picks"] if p["role"] == evening_plan.PRECEDENT}
    return [c.text for c in article.claims if RECALL.search(c.text) and not past & set(c.sources)]


# The piece talking about its own reading instead of the event: eleven times in the previews of 24 to 28
# December 2026 ("l'articolo non dice", "nel materiale", "una lettura della redazione").
_SAYS = {"it": r"(?:dic|precis|spieg|descriv|indic|riport|colleg|afferm|risult|chiarisc)", "en": r"(?:sa|state|explain|give|describe|mention)"}
OWN_READING = re.compile(
    r"\b(?:l'articolo|gli articoli|nessuno dei due articoli)\s+(?:lo\s+)?(?:non\s+)?(?:lo\s+)?" + _SAYS["it"] + r"\w*|"
    r"\b(?:nell'articolo|dall'articolo|dagli articoli|nel materiale|(?:una )?lettura della (?:nostra )?redazione)\b|"
    r"\b(?:the|neither|no) articles?\s+(?:does not |do not |doesn't |don't )?" + _SAYS["en"] + r"\w*|"
    r"\b(?:in the material|the newsroom's reading)\b", re.IGNORECASE)


def own_reading(article: drafts.Article) -> list[str]:
    """Sentences about the articles read, not about what happened."""
    return [c.text for c in article.claims if OWN_READING.search(c.text.replace("\u2019", "'"))]


def _prompt(day: Day, plan: dict, sources: dict, notes: str | None) -> str:
    from .autopilot import brief_lines

    profile = day.profile
    lines = [
        f"Site: {profile.get('name')} ({profile.get('domain')}), language: {profile.get('language')}",
        f"Audience: {(profile.get('audience') or {}).get('value') or 'not determined'}",
        f"Tone of the site: {(profile.get('style') or {}).get('tone') or 'not determined'}",
        f"Piece: {day.piece}, {day.date}",
        *brief_lines(profile),
    ]
    if plan["format"] == evening_plan.ANALYSIS:
        lines += [
            *line.line_lines(profile, f"{plan['theme']} {plan['question']}"),
            *([LINE] if line.opinions_on(profile) else []),
            f"Question: {plan['question']}", f"Answer to argue: {plan['answer']}",
            f"What it adds to today's articles: {plan['new']}", f"Closing: {plan['closing']}",
        ]
    if plan.get("against"):
        lines += ["Facts that do not fit the answer (the text gives them where the reader would otherwise be misled):",
                  *(f"- {x}" for x in plan["against"])]
    if plan["limits"]:
        lines += ["Limits to keep, in the text and in the headline (each said once at most, where it matters):", *(f"- {x}" for x in plan["limits"])]
    lines.append("Articles:")
    for p in plan["picks"]:
        src = sources[p["id"]]
        role = f" {p['role'].upper()}" if p["role"] else ""
        outlets = ", ".join(day.origins.get(src.id) or [])
        lines.append(f"[{src.id}]{role} {src.title} ({src.published or ''})\n"
                     + (f"Rests on: {outlets}\n" if outlets else "")
                     + (f"What it is for: {p['adds']}\n" if p["adds"] else "") + f"{src.summary}\n{src.content[:TEXT]}")
    if notes:
        lines.append(f"\nA previous version was refused. Write it again and fix this: {notes}")
    return "\n".join(lines)


def compose(core, day: Day, notes: str | None = None, previous: dict | None = None) -> Piece:
    """The plan and the piece, by the model; nothing is stored."""
    step(N_("Il direttore AI legge i {n} articoli del giorno"), n=len(day.today))
    plan, _calls = core.chat_json(evening_plan.SYSTEM, evening_plan.prompt(day, notes, previous),
                                  evening_plan.validator(set(day.today), set(day.earlier)), attempts=4)
    known = day.today | day.earlier
    sources = {p["id"]: known[p["id"]] for p in plan["picks"]}
    analysis = plan["format"] == evening_plan.ANALYSIS
    messages = [{"role": "system", "content": SYSTEM if analysis else ROUNDUP_SYSTEM},
                {"role": "user", "content": _prompt(day, plan, sources, notes)}]
    for p in plan["picks"]:
        p["title"] = sources[p["id"]].title  # for the draft's page
    article = None
    for attempt in range(3):
        step(N_("Il direttore AI scrive il Punto della Sera") if attempt == 0
             else N_("Il direttore AI corregge il Punto della Sera"))
        res = core.chat(messages)
        try:
            value = extract_json(res.content)
            article = drafts.check(drafts.parse_article(value, set(sources)), sources)
            if analysis and line.opinions_on(day.profile) and isinstance(value, dict):
                taken = line.parse_positions(value.get("positions"), {int(p["id"]) for p in line.active(day.profile)})
                article.opinion = {"evening": True, "positions": taken} if taken else None
        except ValueError as e:
            problem = str(e)
        else:
            recalls, about = uncited_recalls(article, plan), own_reading(article)
            cited = {i for c in article.claims for i in c.sources}
            unused = [p for p in plan["picks"] if analysis and p["id"] not in cited]
            if not article.flags and not recalls and not about and not unused:
                break
            problem = "; ".join([drafts._problem(f, article, sources) for f in article.flags] + [
                f"\"{x[:120]}\" recalls what the site wrote without citing an article marked PRECEDENT: cite it, or "
                "take the recall out" for x in recalls] + [
                f"\"{x[:160]}\" talks about the articles read: name who says or does not say it (the company, the "
                "report, the outlet), or take the remark out" for x in about] + [
                f"article [{p['id']}] is never used, and the answer needs it: {p['adds']}" for p in unused])
        messages += [{"role": "assistant", "content": res.content},
                     {"role": "user", "content": f"Fix these problems and reply with the whole JSON again: {problem}"}]
    if article is None:
        raise CoreError("the model did not produce a valid analysis")
    if analysis:
        article.subtitle = f"{day.piece}. {article.subtitle}".strip()[:300] if article.subtitle else day.piece
        article.title = named(article.title, day.piece)
    else:  # declared as what it is, whatever headline the model gave
        article.title = plain_title(day.lang, datetime.fromisoformat(day.date))
        article.subtitle = f"{day.piece}. {ROUNDUP_SUBTITLE.get(day.lang, ROUNDUP_SUBTITLE['en'])}"
        article.seo = {**article.seo, "title": article.title, "description": article.subtitle}
    sd = seo.parse(article.seo, article.title)
    first = next((c.section for c in article.claims), None)
    lead = " ".join(c.text for c in article.claims if c.section == first)
    sd.checks = seo.checks(sd, article.title, lead, list(dict.fromkeys(c.section for c in article.claims)),
                           len({i for c in article.claims for i in c.sources}))
    article.others = [{"draft_id": x.id, "title": x.title, "url": x.url} for x in day.today.values()
                      if x.id not in sources and not x.url.startswith(ARTICLES)][:OTHERS]
    return Piece(article, plan, sources, sd)


def write(db, tenant_id: str, site_id: int, core, now: datetime, tz: str = "UTC", notes: str | None = None,
          proposal_id: int | None = None) -> int | None:
    """Write the evening analysis of the site's day and store it as a draft;
    None when the day has too few articles. `notes` and `proposal_id`: the
    same analysis written again, for these reasons."""
    previous = None
    with db.tenant(tenant_id) as s:
        day = load(s, site_id, now, tz)
        if day is None:
            return None
        if proposal_id is None:
            quotas.check(s, "drafts")
            proposal_id = s.execute(insert(m.proposals).values(
                tenant_id=tenant_id, site_id=site_id, topic_id=_topic(s, tenant_id), profile_id=day.profile_id,
                opportunity=100.0, title=f"{day.piece} · {day.date}", angle="", why_now="",
                format=FORMAT, generated_by="model", status="accepted", decided_by=BY,
                basis={"evening": day.date, "articles": len(day.today)},
            ).returning(m.proposals.c.id)).scalar_one()
        else:
            previous = (s.execute(select(m.proposals.c.basis).where(
                m.proposals.c.id == proposal_id)).scalar() or {}).get("plan")
    with usage.tagged(db, tenant_id, "evening", site_id=site_id, ref=f"proposal:{proposal_id}"):
        piece = compose(core, day, notes, previous)
    article = piece.article
    body = drafts.render(article, piece.sources, day.profile.get("language"), [])
    with db.tenant(tenant_id) as s:
        items = _items(s, tenant_id, site_id, day.domain, [day.rows[i] for i in piece.sources])
        s.execute(insert(m.proposal_citations).values(
            [{"tenant_id": tenant_id, "proposal_id": proposal_id, "item_id": i} for i in dict.fromkeys(items.values())]
        ).on_conflict_do_nothing())
        basis = s.execute(select(m.proposals.c.basis).where(m.proposals.c.id == proposal_id)).scalar() or {}
        quotas.lock(s, f"editor-draft-version:{proposal_id}")
        version = (s.execute(select(func.max(m.drafts.c.version)).where(
            m.drafts.c.proposal_id == proposal_id)).scalar() or 0) + 1
        did = s.execute(insert(m.drafts).values(
            tenant_id=tenant_id, proposal_id=proposal_id, site_id=site_id, version=version, title=article.title,
            subtitle=article.subtitle, body_md=body, language=day.profile.get("language"),
            status="needs_review" if article.flags else "draft", flags=article.flags, generated_by="model",
            seo={**piece.seo.as_dict(), "section": section_of(day.cfg, day.lang),
                 **({"others": article.others} if article.others else {}),
                 **({"opinion": article.opinion} if article.opinion else {})},
        ).returning(m.drafts.c.id)).scalar_one()
        for n, c in enumerate(article.claims):
            cid = s.execute(insert(m.draft_claims).values(
                tenant_id=tenant_id, draft_id=did, ordinal=n, section=c.section, text=c.text,
            ).returning(m.draft_claims.c.id)).scalar_one()
            s.execute(insert(m.draft_claim_sources).values(
                [{"tenant_id": tenant_id, "claim_id": cid, "item_id": items[i]} for i in c.sources]))
        s.execute(update(m.proposals).where(m.proposals.c.id == proposal_id).values(
            status="drafted", basis={**basis, "plan": piece.plan}, angle=piece.plan["question"],
            why_now=piece.plan["answer"]))
    if any(drafts.COPIED in c.flags or style.stock(c.text, day.lang) for c in article.claims):
        drafts.reword(db, tenant_id, did, core, "evening")
    return did


def preview(db, tenant_id: str, site_id: int, core, now: datetime, tz: str = "UTC") -> dict | None:
    """The piece of a past evening written again from what the site had
    online then, to compare: no draft, no position, nothing published."""
    with db.tenant(tenant_id) as s:
        day = load(s, site_id, now, tz)
    if day is None:
        return None
    with usage.tagged(db, tenant_id, "evening", site_id=site_id, ref=f"preview:{day.date}"):
        piece = compose(core, day)
    return {"date": day.date, "plan": piece.plan,
            "left_out": [x.title for i, x in day.today.items() if i not in piece.sources],
            "flags": piece.article.flags,
            "body": drafts.render(piece.article, piece.sources, day.profile.get("language"), [])}


def plan_of(db, tenant_id: str, proposal_id: int | None) -> dict | None:
    with db.tenant(tenant_id) as s:
        return (s.execute(select(m.proposals.c.basis).where(m.proposals.c.id == proposal_id)).scalar()
                or {}).get("plan")


def others_in(s, others: list[dict], language: str) -> list[dict]:
    """The day's other articles for a translation of the piece: their
    translations that are online; one without is left out."""
    d = m.drafts.c
    ids = [x["draft_id"] for x in others or [] if x.get("draft_id")]
    rows = {r.translation_of: r for r in s.execute(select(d.id, d.title, d.translation_of, d.site_id).where(
        d.translation_of.in_(ids or [0]), d.language == language, d.status == "approved").order_by(d.id))}
    urls = line._addresses(s, [r.id for r in rows.values()])
    slash = seo.slash_style(s, next(iter(rows.values())).site_id) if rows else None
    return [{"draft_id": rows[i].id, "title": rows[i].title, "url": seo.in_site_style(urls[rows[i].id], slash)}
            for i in ids if i in rows and rows[i].id in urls]


REALIGN_SYSTEM = (
    "You are the editorial director of a news site. The editor-in-chief removed some sentences from the analysis "
    "below. Make what is left hold together without them. Look at the sentences left, numbered, at the title, the "
    "subtitle and the search fields: does any of them rest on what was removed, recall it, or promise it? "
    "\"drop\": the numbers of the sentences that no longer stand and must go. \"rewrite\": the sentences that "
    "stand once reworded (above all in the last paragraph, which must still answer the question with what is "
    "left), each written again: add no fact, number or name, state nothing more certain than before, and never "
    "bring back what was removed. The title, the subtitle, the search title (max 60 characters) and the description "
    "(120-155 characters) say only what the text left says; null for those that are right as they are. "
    "\"positions\": the numbers of the listed positions the text left still argues. Same language as the "
    'text. Reply with JSON only: {"drop": [<n>], "rewrite": {"<n>": "..."}, "title": "<or null>", "subtitle": '
    '"<or null>", "seo_title": "<or null>", "seo_description": "<or null>", "positions": [<n>]}'
)


def _realign_validator(v) -> dict:
    if not isinstance(v, dict):
        raise ValueError("expected an object")
    drop = {int(x) for x in v.get("drop") or []}
    rewrite = {int(k): " ".join(str(x).split()) for k, x in (v.get("rewrite") or {}).items() if str(x or "").strip()}
    return {"drop": drop, "rewrite": {k: x for k, x in rewrite.items() if k not in drop},
            "positions": {int(x) for x in v.get("positions") or []},
            **{k: _line(v.get(k)) for k in ("title", "subtitle", "seo_title", "seo_description")}}


def _line(value) -> str | None:
    text = " ".join(str(value or "").split())
    return text if text and text.lower() != "null" else None


def realign(db, tenant_id: str, d, removed: list[str], core) -> bool:
    """After the editor-in-chief's cuts: the closing, the headline and the
    positions follow the text that is left. False, and nothing changed, when
    the model's answer cannot be used."""
    with db.tenant(tenant_id) as s:
        claims = drafts.stored_claims(s, d.id)
    plan = plan_of(db, tenant_id, d.proposal_id) or {}
    sd, old = d.seo or {}, " ".join([d.title, *(c["text"] for c in claims)])
    positions = (sd.get("opinion") or {}).get("positions") or []
    prompt = "\n".join([
        f"Language: {d.language}", f"Question: {plan.get('question') or 'none'}",
        *(f"Limit: {x}" for x in plan.get("limits") or []),
        f"Title: {d.title}", f"Subtitle: {d.subtitle or ''}", f"Search title: {sd.get('title') or ''}",
        f"Search description: {sd.get('description') or ''}", "Sentences left:",
        *(f"{c['ordinal']}. {c['text']}" for c in claims), "Removed:", *(f"- {x}" for x in removed),
        *(["Positions:", *(f"{n}. {p['subject']}: {p['stance']}" for n, p in enumerate(positions))] if positions else [])])
    try:
        with usage.tagged(db, tenant_id, "evening", site_id=d.site_id, ref=f"draft:{d.id}"):
            v, _calls = core.chat_json(REALIGN_SYSTEM, prompt, _realign_validator)
    except CoreError as e:
        log.info("draft %s: headline and closing not realigned: %s", d.id, e)
        return False
    kept = [dict(c) for c in claims if c["ordinal"] not in v["drop"]]
    if len(kept) < 3 or kept[0]["ordinal"] != claims[0]["ordinal"]:
        return False  # the opening fell: written again, not patched
    known = drafts._names(old)
    for c in kept:
        new = v["rewrite"].get(c["ordinal"])
        if new and drafts.numbers(new) <= drafts.numbers(old) and drafts._names(new) <= known:
            c["text"] = new
        elif new:
            return False  # it adds something
    piece = PIECE.get((d.language or "en")[:2], PIECE["en"])
    title = named(v["title"], piece) if v["title"] else d.title
    subtitle = d.subtitle or ""
    if v["subtitle"]:
        subtitle = v["subtitle"] if v["subtitle"].startswith(piece) else f"{piece}. {v['subtitle']}"
    search = {k: v[f"seo_{k}"] for k in ("title", "description") if v[f"seo_{k}"]}
    try:
        drafts.edit_text(db, tenant_id, d.id, title, subtitle, drafts.as_text(kept), search=search)
    except (ValueError, LookupError):
        return False
    with db.tenant(tenant_id) as s:
        quality.sentences(s, tenant_id, d, quality.rewording([c["text"] for c in claims], [c["text"] for c in kept], "aligned"))
    if positions:
        left = [p for n, p in enumerate(positions) if n in v["positions"]]
        with db.tenant(tenant_id) as s:
            now = s.execute(select(m.drafts.c.seo).where(m.drafts.c.id == d.id)).scalar() or {}
            s.execute(update(m.drafts).where(m.drafts.c.id == d.id).values(
                seo={**now, "opinion": {**sd["opinion"], "positions": left}}))
    return True
