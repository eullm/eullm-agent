"""The register of the newsroom's work: how many sources it read, what it
turned down and why, what the checks removed, what was corrected after it
went out (Francesco 2026-12-28, "registro della qualità editoriale").

Two tables. `quality_events` keeps the facts nothing else keeps, each once:
the key (site, kind, object) is unique, so a job tried again, the hourly
round or an article written again adds nothing. `quality_daily` keeps each
day's totals by site and metric, closed once a night for the day before, in
the newsroom's time zone, before the old news are pruned; the same day
computed again gives the same numbers. Weeks and months are read from the
days.

What the numbers are not: a sentence removed is a sentence the check could
not confirm, not an error avoided, and there is no reliability score.

A newsroom sees only its own work. The news live in an archive every
newsroom shares: only the sources the site follows are counted, and the
rounds of the archive are read by the calculation, never shown.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from sqlalchemy import Text, cast, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert

from . import models as m
from . import repo
from .i18n import N_

log = logging.getLogger(__name__)

KEEP_EVENTS = 180  # days
KEEP_READS = 35  # days: the rounds of the archive, once every day they touch is closed
CATCH_UP = 30  # days closed late at most, after a worker that was down
START = "start"  # when a site's register began: before it nothing is counted, and no zero is shown
READS = "sources_read"
TEXT = 400  # characters kept of a sentence

# The metrics, in the order of the page: name, what it counts, what it does not.
METRICS = {
    "sources": (N_("Fonti lette"), N_("Fonti seguite dal sito lette con successo almeno una volta nel periodo."),
                N_("Le letture ripetute della stessa fonte.")),
    "news": (N_("Notizie raccolte"), N_("Notizie nuove arrivate da quelle fonti, copie comprese."),
             N_("Notizie già viste, documenti originali, articoli del sito stesso.")),
    "topics": (N_("Temi interessanti"), N_("Temi arrivati a 35 punti di opportunità per il sito, la prima volta."),
               N_("I ricalcoli dello stesso tema.")),
    "discarded": (N_("Proposte scartate"), N_("Proposte chiuse per un motivo editoriale."),
                  N_("Le proposte scadute e le storie già raccontate, contate a parte.")),
    "lapsed": (N_("Proposte scadute"), N_("Proposte che la redazione automatica non ha usato entro 36 ore."),
               N_("Nessun giudizio sulla notizia: c'era di meglio.")),
    "copies": (N_("Notizie copia"), N_("Notizie raccolte che ne ripetono un'altra già in archivio."),
               N_("Documenti originali.")),
    "told": (N_("Storie già raccontate"), N_("Storie fermate perché il sito le aveva già pubblicate, prima o dopo averne scritto la bozza."),
             N_("La stessa storia rivista a ogni giro orario.")),
    "documents": (N_("Documenti originali trovati"), N_("Documenti ufficiali letti e collegati a una notizia."),
                  N_("Un documento già trovato per un altro articolo.")),
    "documents_cited": (N_("Documenti originali citati"), N_("Documenti originali che una bozza cita."),
                        N_("Lo stesso documento citato due volte.")),
    "sentences": (N_("Frasi tolte o riscritte"), N_("Frasi cambiate dai controlli o dal caporedattore AI prima dell'uscita."),
                  N_("Refusi, traduzioni, modifiche fatte da una persona.")),
    "refused": (N_("Bozze respinte"), N_("Articoli con almeno una versione respinta nel merito."),
                N_("Guasti del modello, redazione spenta, la seconda bocciatura dello stesso articolo.")),
    "recovered": (N_("Respinti e poi pubblicati"), N_("Articoli usciti nel periodo dopo una bocciatura, una volta corretti."),
                  N_("Articoli passati al primo controllo.")),
    "rewritten": (N_("Articoli riscritti"), N_("Articoli scritti di nuovo per intero, una volta per articolo."),
                  N_("Traduzioni, tentativi interni del modello.")),
    "suggested": (N_("Aggiornamenti suggeriti"), N_("Articoli online per cui è arrivato un fatto nuovo."),
                  N_("Lo stesso articolo due volte per lo stesso fatto.")),
    "corrections": (N_("Rettifiche"), N_("Articoli online corretti per un errore o ritirati, una volta al giorno per articolo."),
                    N_("Nuove copertine, modifiche di forma, aggiornamenti con fatti nuovi.")),
    "published": (N_("Articoli pubblicati"), N_("Articoli usciti, una volta in tutte le lingue."),
                  N_("Traduzioni, bozze inviate al sito, nuove versioni dello stesso articolo.")),
}
GROUPS = (
    (N_("Che cosa ha letto"), ("sources", "news", "copies", "documents", "documents_cited")),
    (N_("Che cosa ha scelto"), ("topics", "discarded", "told", "lapsed")),
    (N_("Che cosa hanno cambiato i controlli"), ("sentences", "refused", "recovered", "rewritten")),
    (N_("Che cosa è uscito"), ("published", "corrections", "suggested")),
)
# The metrics born from one kind of event each.
EVENTS = {"topics": "topic", "discarded": "proposal_discarded", "lapsed": "proposal_lapsed", "told": "story_told",
          "documents": "document", "documents_cited": "document_cited", "sentences": "sentence",
          "refused": "draft_refused", "rewritten": "article_rewritten", "corrections": "correction"}
# Known from the tables also before the register began (the news for as long as they are kept).
ALWAYS = ("news", "copies", "published")
OPENS = tuple(EVENTS) + ("published", "recovered", "suggested")  # those with a list of facts to open

REASONS = {
    "avoided": N_("argomento da evitare"), "off_sections": N_("fuori dalle rubriche del sito"),
    "too_thin": N_("troppo poco materiale letto"), "opinion": N_("un parere, non un fatto"),
    "bundle": N_("più fatti separati insieme"), "already_covered": N_("già trattato"),
    "off_topic": N_("fuori tema"), "too_generic": N_("troppo generica"),
    "unreliable_source": N_("fonte poco affidabile"), "person": N_("scelta di una persona"),
    "no_source": N_("nessuna fonte valida"), "numbers": N_("numeri che le fonti non riportano"),
    "copied": N_("copiata da una fonte"), "about_sources": N_("parla delle fonti, non della notizia"),
    "stock": N_("frase fatta"), "editor": N_("rilievo del caporedattore AI"), "aligned": N_("riallineata dopo un taglio"),
    "story_told": N_("storia già raccontata"), "checks": N_("controlli sulle fonti non superati"),
    "few_sources": N_("troppo poche fonti citate"), "newsroom": N_("decisa dalla redazione automatica"),
    "director": N_("chiesta da una persona"), "error": N_("errore corretto"), "withdrawn": N_("articolo ritirato"),
    "outside": N_("corretto fuori da Redazia"),
}
# Why a director updates an article online: only an error is a correction.
UPDATE_REASONS = {"error": N_("Correggo un errore"), "news": N_("Aggiungo un fatto nuovo"),
                  "form": N_("Forma, copertina o rubrica")}


@cache
def version() -> str:
    from importlib import metadata

    try:
        return metadata.version("eullm-editor-mode")
    except metadata.PackageNotFoundError:
        return ""


def record(s, tenant_id: str, site_id: int | None, kind: str, key, reason: str | None = None,
           ref: dict | None = None, at: datetime | None = None) -> None:
    """One fact, in the caller's transaction; the same one again changes
    nothing. The register never stops the work it describes."""
    e = m.quality_events
    try:
        with s.begin_nested():
            s.execute(insert(e).values(tenant_id=tenant_id, site_id=site_id, at=at or datetime.now(UTC), kind=kind,
                                       key=str(key)[:200], reason=reason, ref=ref or {}, version=version())
                      .on_conflict_do_nothing())
    except Exception:  # noqa: BLE001 - the article goes on
        log.exception("fact %s %s not recorded", kind, key)


def _norm(text: str | None) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split())


def sentences(s, tenant_id: str, d, changes: list[tuple[str, str | None, str]]) -> None:
    """Sentences of a draft that the checks took away or reworded: (before,
    after or None, reason). Once per article, whatever its versions; one
    reworded twice counts once. Translations are not counted."""
    if not changes or getattr(d, "translation_of", None):
        return
    e = m.quality_events.c
    done = {_norm((r or {}).get("after")) for r in s.execute(select(e.ref).where(
        e.site_id == d.site_id, e.kind == "sentence", e.key.like(f"{d.proposal_id}:%"))).scalars()} - {""}
    for before, after, reason in changes:
        if not _norm(before) or _norm(before) in done or _norm(before) == _norm(after):
            continue
        digest = hashlib.sha256(_norm(before).encode()).hexdigest()[:16]
        record(s, tenant_id, d.site_id, "sentence", f"{d.proposal_id}:{digest}", reason,
               {"title": d.title, "draft_id": d.id, "before": before[:TEXT], "after": (after or "")[:TEXT] or None})


def flag_reason(flags, ordinal: int) -> str:
    """Which check a sentence failed, as a category."""
    from . import drafts

    found = next((f.get("problems") or [] for f in flags or [] if f.get("claim") == ordinal), [])
    for problem in found:
        if problem == drafts.NO_SOURCE:
            return "no_source"
        if problem.startswith(drafts.NUMBERS_MISSING):
            return "numbers"
        if problem == drafts.COPIED:
            return "copied"
        if problem == drafts.ABOUT_SOURCES:
            return "about_sources"
    return "editor"


def rewording(before: list[str], after: list[str], reason: str) -> list[tuple[str, str | None, str]]:
    """The sentences of `before` that are no longer in `after`, with the
    one that took their place when there is one close enough."""
    import difflib

    left = [x for x in after if x not in before]
    out = []
    for old in before:
        if old in after:
            continue
        best = max(left, key=lambda x: difflib.SequenceMatcher(None, old, x).ratio(), default=None)
        if best is not None and difflib.SequenceMatcher(None, old, best).ratio() >= 0.5:
            left.remove(best)
            out.append((old, best, reason))
        else:
            out.append((old, None, reason))
    return out


def refused(s, tenant_id: str, d, reason: str, why: str) -> None:
    """An article a version of which was turned down on its merits."""
    if d.translation_of or not d.proposal_id:
        return
    record(s, tenant_id, d.site_id, "draft_refused", f"proposal:{d.proposal_id}", reason,
           {"title": d.title, "draft_id": d.id, "why": why[:TEXT]})


def told(s, tenant_id: str, site_id: int, proposal_id: int, title: str, by: str | None = None,
         draft_id: int | None = None) -> None:
    """A story the site had already published, stopped."""
    record(s, tenant_id, site_id, "story_told", f"proposal:{proposal_id}", None,
           {"title": title, "why": by, "proposal_id": proposal_id, **({"draft_id": draft_id} if draft_id else {})})


def corrected(s, tenant_id: str, d, reason: str, by: str, note: str | None = None,
              now: datetime | None = None) -> None:
    """An article online corrected or withdrawn: once a day, in all its languages."""
    now = now or datetime.now(UTC)
    record(s, tenant_id, d.site_id, "correction", f"proposal:{d.proposal_id}:{now.astimezone(UTC).date()}", reason,
           {"title": d.title, "draft_id": d.id, "by": by, "why": (note or "")[:TEXT] or None}, now)


def updated(s, tenant_id: str, d, reason: str | None, by: str) -> None:
    """The article online replaced, for the reason the director gave; the
    newsroom's own updates (a cover drawn late) give none."""
    if reason == "error":
        corrected(s, tenant_id, d, "error", by)
    if reason == "news":
        u = m.update_suggestions
        s.execute(update(u).where(u.c.proposal_id == d.proposal_id, u.c.status.in_(("open", "writing"))).values(
            status="done", decided_at=datetime.now(UTC), decided_by=by))


def rounds(s, archive: str, source_ids: list[int], at: datetime | None = None) -> None:
    """A round of the archive: the sources it read."""
    at = at or datetime.now(UTC)
    if source_ids:
        record(s, archive, None, READS, at.isoformat(), None, {"sources": sorted(source_ids)}, at)


# --- the day ------------------------------------------------------------------------------


def bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The local day, as moments."""
    return (datetime.combine(day, time(), tz).astimezone(UTC),
            datetime.combine(day + timedelta(days=1), time(), tz).astimezone(UTC))


def reads(db, tenant_id: str, a: datetime, b: datetime) -> set[int]:
    """The archive sources read between two moments."""
    archive = repo.archive_of(db, tenant_id)
    e = m.quality_events.c
    with db.tenant(archive) as s:
        rows = s.execute(select(e.ref).where(e.tenant_id == archive, e.site_id.is_(None), e.kind == READS,
                                             e.at >= a, e.at < b)).scalars().all()
    return {i for r in rows for i in (r or {}).get("sources") or []}


def follows(s, site_id: int) -> set[int]:
    """The archive sources the site follows."""
    f = m.sources.c
    rows = s.execute(select(f.archive_id).where(
        f.status == "active", f.shared.is_not(True), (f.site_id == site_id) | f.site_id.is_(None),
        f.archive_id.is_not(None))).scalars()
    away = s.execute(select(f.archive_id).where(
        f.status == "rejected", f.status_set_by.is_not(None), f.shared.is_not(True),
        (f.site_id == site_id) | f.site_id.is_(None), f.archive_id.is_not(None))).scalars()
    return set(rows) - set(away)


def _first_out(site_id: int):
    """When each article first went out, in any language and destination."""
    d, p = m.drafts.c, m.publications.c
    return (select(d.proposal_id, func.min(p.published_at).label("at"), func.min(d.id).label("draft_id"))
            .select_from(m.publications.join(m.drafts, d.id == p.draft_id))
            .where(d.site_id == site_id, p.status == "published", p.mode == "publish", p.published_at.is_not(None))
            .group_by(d.proposal_id).subquery())


def _recovered(site_id: int, out):
    e = m.quality_events
    return (select(out.c.proposal_id, out.c.draft_id, out.c.at, e.c.reason, e.c.ref)
            .join(e, (e.c.site_id == site_id) & (e.c.kind == "draft_refused")
                  & (e.c.key == literal("proposal:").concat(cast(out.c.proposal_id, Text))) & (e.c.at <= out.c.at)))


def compute(s, site_id: int, a: datetime, b: datetime, read: set[int], register: bool = True) -> dict[str, tuple[int, dict | None]]:
    """The metrics between two moments. Without `register` (before it
    began) only those the tables know anyway."""
    si, e, u = m.source_items.c, m.quality_events.c, m.update_suggestions.c
    fetched = (repo.followed_by(site_id), si.fetched_at >= a, si.fetched_at < b)
    news, copies = s.execute(select(func.count(), func.count(si.duplicate_of)).select_from(m.source_items)
                             .where(*fetched)).one()
    out = _first_out(site_id)
    published = s.execute(select(func.count()).select_from(out).where(out.c.at >= a, out.c.at < b)).scalar() or 0
    values: dict[str, tuple[int, dict | None]] = {"news": (news, None), "copies": (copies, None),
                                                  "published": (published, None)}
    if not register:
        return values
    ids = sorted(read & follows(s, site_id))
    values["sources"] = (len(ids), {"ids": ids})
    by_kind: dict[str, dict[str, int]] = {}
    for kind, reason, n in s.execute(select(e.kind, e.reason, func.count()).where(
            e.site_id == site_id, e.at >= a, e.at < b).group_by(e.kind, e.reason)).all():
        by_kind.setdefault(kind, {})[reason or ""] = n
    for metric, kind in EVENTS.items():
        found = by_kind.get(kind, {})
        reasons = {k: n for k, n in found.items() if k}
        values[metric] = (sum(found.values()), {"reasons": reasons} if reasons else None)
    rec = _recovered(site_id, out).where(out.c.at >= a, out.c.at < b).subquery()
    values["recovered"] = (s.execute(select(func.count()).select_from(rec)).scalar() or 0, None)
    values["suggested"] = (s.execute(select(func.count()).select_from(m.update_suggestions).where(
        u.site_id == site_id, u.created_at >= a, u.created_at < b)).scalar() or 0, None)
    return values


def begin(s, tenant_id: str, now: datetime | None = None) -> None:
    """The register of each site begins the first time it is asked to."""
    e = m.quality_events.c
    have = set(s.execute(select(e.site_id).where(e.kind == START)).scalars())
    for site_id in s.execute(select(m.sites.c.id)).scalars().all():
        if site_id not in have:
            record(s, tenant_id, site_id, START, START, at=now)


def since(s, site_id: int, tz: ZoneInfo) -> date | None:
    e = m.quality_events.c
    at = s.execute(select(e.at).where(e.site_id == site_id, e.kind == START)).scalar()
    return at.astimezone(tz).date() if at else None


def seal(db, tenant_id: str, tz: ZoneInfo, now: datetime | None = None) -> int:
    """Close the days gone and not closed yet, yesterday first of all;
    returns how many. The first time, the days before it too for the
    metrics the tables still know."""
    now = now or datetime.now(UTC)
    today = now.astimezone(tz).date()
    q = m.quality_daily
    with db.tenant(tenant_id) as s:
        begin(s, tenant_id, now)
        sites = list(s.execute(select(m.sites.c.id)).scalars())
        last = dict(s.execute(select(q.c.site_id, func.max(q.c.day)).group_by(q.c.site_id)).all())
        began = {i: since(s, i, tz) for i in sites}
    first = today - timedelta(days=CATCH_UP - 1)
    n = 0
    for back in range(CATCH_UP - 1, 0, -1):
        day = today - timedelta(days=back)
        due = [i for i in sites if day >= first and (last.get(i) is None or day > last[i])]
        if not due:
            continue
        a, b = bounds(day, tz)
        read = reads(db, tenant_id, a, b)
        for site_id in due:
            with db.tenant(tenant_id) as s:
                values = compute(s, site_id, a, b, read, register=began[site_id] is not None and day >= began[site_id])
                store(s, tenant_id, site_id, day, values)
            n += 1
    return n


def store(s, tenant_id: str, site_id: int, day: date, values: dict) -> None:
    q = m.quality_daily
    s.execute(delete(q).where(q.c.site_id == site_id, q.c.day == day))
    s.execute(insert(q).values([{"tenant_id": tenant_id, "site_id": site_id, "day": day, "metric": k, "value": v,
                                 "detail": detail, "version": version()} for k, (v, detail) in values.items()]))


def prune(db, tenant_id: str, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    e = m.quality_events.c
    with db.tenant(tenant_id) as s:
        s.execute(delete(m.quality_events).where(e.kind != START, e.at < now - timedelta(days=KEEP_EVENTS)))
        s.execute(delete(m.quality_events).where(e.kind == READS, e.at < now - timedelta(days=KEEP_READS)))


# --- a period -----------------------------------------------------------------------------


def period(kind: str, day: date) -> tuple[date, date]:
    """The day, or the week (from Monday) or month it is in."""
    if kind == "month":
        start = day.replace(day=1)
        return start, (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    if kind == "week":
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=6)
    return day, day


def totals(db, tenant_id: str, site_id: int, start: date, end: date, tz: ZoneInfo,
           now: datetime | None = None) -> dict[str, dict]:
    """The period's numbers: {metric: {value, reasons, since}}; a metric
    with no day counted in the period has value None. Today is read as it
    is now. The sources of the days are not added up: the different ones
    are counted."""
    now = now or datetime.now(UTC)
    today = now.astimezone(tz).date()
    q = m.quality_daily.c
    live: dict = {}
    if start <= today <= end:
        a, b = bounds(today, tz)
        read = reads(db, tenant_id, a, b)
    with db.tenant(tenant_id) as s:
        began = since(s, site_id, tz)
        rows = s.execute(select(q.metric, q.value, q.detail, q.day).where(
            q.site_id == site_id, q.day >= start, q.day <= end, q.day < today)).all()
        if start <= today <= end:
            live = compute(s, site_id, a, b, read, register=began is not None)
    out = {k: {"value": None, "reasons": {}, "since": began if k not in ALWAYS else None} for k in METRICS}
    ids: set[int] = set()
    for metric, value, detail in [(r.metric, r.value, r.detail) for r in rows] + [(k, *v) for k, v in live.items()]:
        x = out.get(metric)
        if x is None:
            continue
        x["value"] = (x["value"] or 0) + value
        for k, n in ((detail or {}).get("reasons") or {}).items():
            x["reasons"][k] = x["reasons"].get(k, 0) + n
        if metric == "sources":
            ids |= set((detail or {}).get("ids") or [])
            x["value"] = len(ids)
    for x in out.values():
        x["reasons"] = dict(sorted(x["reasons"].items(), key=lambda kv: -kv[1]))
    return out


def facts(s, site_id: int, metric: str, start: date, end: date, tz: ZoneInfo, limit: int = 300) -> list[dict]:
    """What is behind a number, newest first."""
    a, b = bounds(start, tz)[0], bounds(end, tz)[1]
    e, d, u = m.quality_events.c, m.drafts.c, m.update_suggestions.c
    if metric in EVENTS:
        rows = s.execute(select(e.at, e.reason, e.ref).where(
            e.site_id == site_id, e.kind == EVENTS[metric], e.at >= a, e.at < b)
            .order_by(e.at.desc(), e.id.desc()).limit(limit)).all()
        return [{**(r.ref or {}), "at": r.at, "reason": r.reason} for r in rows]
    if metric == "suggested":
        rows = s.execute(select(u.created_at, u.fact, u.status, d.id, d.title).join(m.drafts, d.id == u.draft_id).where(
            u.site_id == site_id, u.created_at >= a, u.created_at < b).order_by(u.id.desc()).limit(limit)).all()
        return [{"at": r.created_at, "reason": None, "title": r.title, "draft_id": r.id, "why": r.fact} for r in rows]
    out = _first_out(site_id)
    if metric == "recovered":
        rows = s.execute(_recovered(site_id, out).where(out.c.at >= a, out.c.at < b).order_by(out.c.at.desc())
                         .limit(limit)).all()
        return [{**(r.ref or {}), "at": r.at, "reason": r.reason} for r in rows]
    rows = s.execute(select(out.c.at, d.id, d.title).join(m.drafts, d.id == out.c.draft_id).where(
        out.c.at >= a, out.c.at < b).order_by(out.c.at.desc()).limit(limit)).all()
    return [{"at": r.at, "reason": None, "title": r.title, "draft_id": r.id} for r in rows]
