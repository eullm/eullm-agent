"""The plan of the Punto della Sera: one question, the stories that answer it.

Until 0.40.2 the evening analysis received the whole day and was told to
connect it: the text went from a Chinese bill to a hospital, to servers and
to an iPhone, under a title about the bill (aitoday.it, 2026-12-28; the
same drift on the 21st, 24th and 26th). Now the director first decides,
apart from the writing: the question, a provisional answer, and for each
story what the answer loses without it. A story that takes nothing away is
not given to the writer at all, and is only linked after the text
(evening.others). An analysis connects at least two articles (PARTS), of
today or of the archive: on 29 December 2026 one story alone said again what
its own article had said in the morning. Otherwise the piece is a declared
roundup.

The plan reads the day's articles whole, the newsroom's view included, and
a few earlier articles of the same site: those where it took a position and
those on the same subjects. An earlier article is cited as itself, never
through the article of today that repeats it.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime

from sqlalchemy import select

from . import line, models as m
from .text import tokens

ANALYSIS, ROUNDUP = "analysis", "roundup"
CENTRAL, PRECEDENT = "central", "precedent"
ROLES = (CENTRAL, "evidence", "objection", "consequence", "difference", "change", PRECEDENT)
ARCHIVE_DAYS = 120
SIMILAR = 3  # earlier articles offered for each article of the day
ARCHIVE = 12  # earlier articles offered for their subject
POSITIONS = 20  # positions offered, with their article
COMMON = 0.08  # a word in more of the site's titles than this says little (seo.COMMON)
PARTS = 2  # articles an analysis connects, of today or earlier; with fewer the evening is a roundup. 1: one is enough
ROUNDUP_STORIES = 4  # stories of a roundup the director did not choose
LIMITS = 6  # limits kept, and facts against the answer
READ = 6000  # characters of each article of the day
READ_ALL = 150_000  # of all of them


def as_of(s, profile: dict, now: datetime) -> dict:
    """The profile with the positions the newsroom held at `now`: none taken
    later, a later change of mind not yet made, and none left by an article
    that is not on the site (never published, or withdrawn)."""
    st = line.state(profile)
    if not st["positions"]:
        return profile

    def at(value) -> datetime | None:
        try:
            when = datetime.fromisoformat(str(value))
        except ValueError:
            return None
        return when if when.tzinfo else when.replace(tzinfo=UTC)

    ids = [p["draft_id"] for p in st["positions"] if p.get("draft_id")]
    p_ = m.publications.c
    online = set(s.execute(select(p_.draft_id).where(
        p_.draft_id.in_(ids or [0]), p_.status == "published", p_.mode == "publish",
        p_.withdrawn_at.is_(None))).scalars())
    held = []
    for p in st["positions"]:
        taken, changed = at(p.get("at")), at(p.get("changed_at"))
        if (taken and taken > now) or (p.get("draft_id") and p["draft_id"] not in online):
            continue
        if changed and changed > now:
            p = {k: v for k, v in p.items() if k not in ("changed_by", "changed_at")} | {"status": "active"}
        held.append(p)
    settings = profile.get("settings") or {}
    return {**profile, "settings": {**settings, "line": {**(settings.get("line") or {}), "positions": held}}}


def similar(day: list, earlier: list) -> list:
    """The earlier articles closest to the day's by the words of their
    titles, the rare ones counting most; the closest first."""
    words = {r.id: set(tokens(f"{r.title} {(r.seo or {}).get('keyphrase') or ''}")) for r in [*day, *earlier]}
    df: dict[str, int] = {}
    for r in earlier:
        for w in words[r.id]:
            df[w] = df.get(w, 0) + 1
    n = max(1, len(earlier))
    best: dict[int, float] = {}
    for d in day:
        scored = []
        for r in earlier:
            shared = words[d.id] & words[r.id]
            if len(shared) >= 2 and any(n < 25 or df[w] / n <= COMMON for w in shared):
                scored.append((sum(math.log(1 + n / df[w]) for w in shared), r.id))
        for score, rid in sorted(scored, reverse=True)[:SIMILAR]:
            best[rid] = max(best.get(rid, 0), score)
    chosen = sorted(best, key=lambda i: (-best[i], -i))[:ARCHIVE]
    by_id = {r.id: r for r in earlier}
    return [by_id[i] for i in chosen]


# "What is documented?": asked every evening in the previews of 20 to 28 December 2026, whatever the prompt said.
PROOF = re.compile(
    r"\b(?:documentat|dimostrat|provat|verificat|verificabil)[a-z]*\b|\bdi(?:cono|ce) (?:davvero|realmente)\b|"
    r"\b(?:proven|documented|verified|verifiable|really (?:say|know)|bewiesen|belegt|nachgewiesen|prouvée?s?|avérée?s?|"
    r"demostrad[oa]s?|probad[oa]s?)\b", re.IGNORECASE)

SYSTEM = (
    "You are the editorial director of the news site named below. Tonight the site publishes the piece named "
    "below, for readers who have already read the day's news. Before anyone writes it, you decide what it is "
    "about. You receive the articles the site published today, whole, with the outlets each rests on; the "
    "positions the newsroom took earlier; and earlier articles of the site. "
    "(1) Find ONE question the day's news allow you to answer better than any single article does, and a "
    "provisional answer the facts can bear. The centre is one article of today: the one with the consequences "
    "that matter most to this site's readers and enough facts to reason on, not the most popular one. "
    "Prefer a question about what the facts change: for whom, what it costs, who gains or loses, what someone "
    "should now do or decide differently. \"How much of this is proven?\" is a question only when the news itself is a "
    "disputed proof; elsewhere what is not proven is a limit, not the subject. The questions of the last evenings are "
    "given: do not ask the same kind of question again. "
    "The answer says only what was measured or told: never that something weighs little or much, grows or "
    "matters less, when no article gives a measure of it. "
    "(2) Then choose what else the answer needs. A story comes in only if it does something precise for it: it "
    "gives a proof (evidence), raises an objection (objection), shows a consequence (consequence), makes a "
    "difference clear (difference), documents a change (change), or is what the newsroom wrote before on the same "
    "question (precedent). Test each one: if the story were removed, which step of the answer would become less "
    "solid, less clear or less useful? If none, leave it out. A word in common, the same sector, the same "
    "company, \"both are about AI\", \"both are about computing power\" or being talked about are not reasons. Two "
    "different events may stay together when comparing them explains something precise; say what differs. Judge a "
    "proposal, a product or a study on what its author says it is for: never pair it with an event it does not claim "
    "to address to find it wanting. An "
    "analysis connects at least two articles, of today or earlier: look among the earlier ones too, for what the news "
    "changes in a story the site has followed. Never add a story to reach two, to fill the piece or to cover the day: "
    "without a real second one the evening is a roundup. The "
    "order in which the articles are listed means nothing. "
    "Then read the chosen articles again, whole, against your answer: \"against\" lists the facts in them, and in the "
    "earlier articles given, that contradict it, narrow it or do not fit it (a fourth case when you count three, an "
    "earlier purchase when you speak of two). Correct the answer until it stands with them. "
    "Every limit too is something the articles say: never write that a study, a measure or a decision leaves something "
    "out unless an article says it does. "
    "(3) Say what the piece adds to what readers already have. Some articles end with the newsroom's view: "
    "the piece must not say it again; it needs a new consequence, a comparison, an objection or a change of "
    "mind. Sorting what one article says into known and unknown adds nothing: if that is all you could do with a "
    "story, take another one as the centre, or the roundup. "
    "(4) Keep the limits, five at most: only those without which the answer would mislead. A bill is "
    "not a law in force; an allegation is not a proven fact; a proposal is its author's; a test through an API "
    "is not a test of the app; a percentage has its denominator. When an article rests on a report or a summary "
    "of a document, what the report does not say is unknown, never missing from the document. Articles resting on "
    "the same outlet or agency are one source, not two confirmations. "
    "(5) A precedent is the earlier article where the newsroom took the position or told the fact, chosen by its "
    "id among the earlier ones, never an article of today that recalls it. Choose one only when it changes "
    "something tonight: it is confirmed, made more precise, contradicted. A position of the newsroom is an "
    "opinion: repeating it proves nothing. That something \"must be verifiable\" is not by itself an answer. "
    "(6) If no story allows an answer of the newsroom's own that its facts can bear, do not force one: the "
    "format is \"roundup\", the question and the answer are null, and the choices are the three to five stories of today "
    "that matter most, each on its own. "
    "Write every text in the site's language. Reply with JSON only: "
    '{"format": "analysis"|"roundup", '
    '"question": "<the question>", '
    '"answer": "<the provisional answer, one or two sentences>", '
    '"theme": "<what the piece is about, a plain noun phrase of 3 to 10 words, no verb, no '
    'judgement>", '
    '"picks": [{"id": <id>, "role": "central|evidence|objection|consequence|difference|change|precedent", '
    '"adds": "<what the answer loses without it, one sentence>"}], '
    '"against": ["<a fact that does not fit the answer, and how the answer takes it in, one sentence>"], '
    '"limits": ["<one limit, one sentence>"], '
    '"new": "<what the piece adds to the articles and views of today, one sentence>", '
    '"closing": "<what the reader is left with: the answer, one consequence, or the precise fact still to come '
    'that could change the judgement>"}'
)


def _text(value, limit: int = 400) -> str:
    return " ".join(str(value or "").split())[:limit]


def validator(today: set[int], earlier: set[int]):
    sent_back = set()  # reasons a plan was already refused for: each is asked for once, so the evening is never lost

    def check(v) -> dict:
        if not isinstance(v, dict) or v.get("format") not in (ANALYSIS, ROUNDUP):
            raise ValueError('expected {"format": "analysis"|"roundup", "picks": [...], ...}')
        picks, seen = [], set()
        for p in v.get("picks") if isinstance(v.get("picks"), list) else []:
            if not isinstance(p, dict):
                raise ValueError("each pick is an object with id, role and adds")
            try:
                i = int(p.get("id"))
            except (TypeError, ValueError):
                raise ValueError("the id of a pick must be one of the ids given") from None
            if i not in today | earlier:
                raise ValueError(f"unknown id {i}")
            if i in seen:
                continue
            seen.add(i)
            role, adds = p.get("role"), _text(p.get("adds"))
            if v["format"] == ROUNDUP:
                if i in earlier:
                    raise ValueError(f"a roundup is about today: {i} is an earlier article")
                picks.append({"id": i, "role": None, "adds": adds})
                continue
            if role not in ROLES:
                raise ValueError(f"the role of {i} must be one of {', '.join(ROLES)}")
            if (role == PRECEDENT) != (i in earlier):
                raise ValueError(f"{i}: a precedent is an earlier article, and an earlier article is a precedent")
            if role != CENTRAL and len(adds) < 10:
                raise ValueError(f"say what the answer loses without {i}, or leave it out")
            picks.append({"id": i, "role": role, "adds": adds})
        if not picks:
            raise ValueError("no story chosen")
        out = {"format": v["format"], "theme": _text(v.get("theme"), 90), "picks": picks, "question": "", "answer": "",
               "limits": [x for x in (_text(x) for x in v.get("limits") or [] if isinstance(x, str)) if x][:LIMITS],
               "against": [x for x in (_text(x) for x in v.get("against") or [] if isinstance(x, str)) if x][:LIMITS],
               "new": _text(v.get("new")), "closing": _text(v.get("closing"))}
        if v["format"] == ROUNDUP:
            return out
        if sum(p["role"] == CENTRAL for p in picks) != 1:
            raise ValueError("exactly one pick is the central one")
        if len(picks) < PARTS:
            if "parts" not in sent_back:
                sent_back.add("parts")
                raise ValueError(f"an analysis connects at least {PARTS} articles, of today or earlier, each needed by "
                                 "the answer. If none truly is, do not force one: the format is roundup, with the three "
                                 "to five stories of today that matter most")
            chosen = [p["id"] for p in picks] + sorted(today - {p["id"] for p in picks}, reverse=True)
            return {**out, "format": ROUNDUP, "theme": "", "limits": [], "against": [], "new": "", "closing": "",
                    "picks": [{"id": i, "role": None, "adds": ""} for i in chosen[:ROUNDUP_STORIES]]}
        out["question"], out["answer"] = _text(v.get("question"), 280), _text(v.get("answer"), 600)
        if len(out["question"]) < 10 or len(out["answer"]) < 10 or not out["theme"]:
            raise ValueError("an analysis needs its question, its answer and its theme (else the format is roundup)")
        if PROOF.search(out["question"]) and "proof" not in sent_back:  # some evening it may be the right one
            sent_back.add("proof")
            raise ValueError("the question asks what is proven or documented, as every evening. Ask what the facts change "
                             "for someone, or choose another centre; keep it only if the news itself is a disputed proof")
        picks.sort(key=lambda p: p["role"] != CENTRAL)
        return out
    return check


def prompt(day, notes: str | None = None, previous: dict | None = None) -> str:
    """`day`: evening.Day. `notes` and `previous`: why the last version was
    refused, and its plan."""
    from .autopilot import brief_lines

    profile = day.profile
    lines = [
        f"Site: {profile.get('name')} ({profile.get('domain')}), language: {profile.get('language')}",
        f"Audience: {(profile.get('audience') or {}).get('value') or 'not determined'}",
        f"Piece: {day.piece}, {day.date}",
        *brief_lines(profile),
        *line.line_lines({**profile, "settings": {**(profile.get("settings") or {}), "line": {
            **((profile.get("settings") or {}).get("line") or {}), "positions": []}}}),
    ]
    if day.positions:
        lines.append("Positions the newsroom took (date, subject: stance, and the id of the article that took it):")
        lines += [f"- {str(p.get('at') or '')[:10]} {p.get('subject')}: {p.get('stance')} "
                  f"(article {p['draft_id']}{', later changed' if p.get('status') == 'changed' else ''})"
                  for p in day.positions]
    if day.earlier:
        lines.append("Earlier articles of the site (id, date, title: subtitle):")
        lines += [f"[{x.id}] {x.published} {x.title}: {x.summary}" for x in day.earlier.values()]
    if day.recent:
        lines.append("The last evenings (title, and question when known):")
        lines += [f"- {x}" for x in day.recent]
    lines.append("Today's articles:")
    read = min(READ, READ_ALL // max(1, len(day.today)))
    for x in day.today.values():
        lines.append(f"[{x.id}] {x.title} ({day.sections.get(x.id) or 'no section'}, rests on: "
                     f"{', '.join(day.origins.get(x.id) or []) or 'not known'})\n{x.summary}\n{x.content[:read]}")
    if notes:
        lines.append(f"\nThe piece written from the previous plan was refused: {notes}")
        if previous:
            kept = ", ".join(str(p["id"]) for p in previous.get("picks") or [])
            lines.append(f"Previous plan: {previous.get('question') or 'roundup'} (articles {kept}). Keep it if the "
                         "writing was the problem; if a fact it rests on fell, change the question or choose the "
                         "roundup. Never add stories to make up for what was refused.")
    return "\n".join(lines)


def lines_for_check(plan: dict | None) -> list[str]:
    """What the editor-in-chief is told of the plan."""
    if not plan:
        return []
    if plan.get("format") == ROUNDUP:
        return ["The piece is a declared roundup: separate stories, with no common thesis. Refuse any sentence that "
                "ties them together."]
    return ["The director's plan (notes for the piece, not a source: what only the plan says has no source):",
            f"Question of the piece: {plan.get('question')}", f"Answer it argues: {plan.get('answer')}",
            *(["Facts of the articles that do not fit the answer, which the text must not hide:",
               *(f"- {x}" for x in plan["against"])] if plan.get("against") else []),
            *(["Limits the text, the title and the subtitle must keep:", *(f"- {x}" for x in plan["limits"])]
              if plan.get("limits") else [])]
