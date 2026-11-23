"""A/B tests: grouping posts into versions, and how each version did.

The tests themselves, the comparison and the closing live in
``services/ab_tests.py``; this is the pages and their forms. Posts are put into a
test from the Results page (tick them, then start a test or add to one) or by
pasting a post's link here.
"""

from __future__ import annotations

from collections import defaultdict
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import form_values
from app.config import settings
from app.database import get_db
from app.models import PostTest, PostTestMember, PublishedPost
from app.redirects import see_other
from app.security import require_login
from app.templating import templates
from app.timeutils import utcnow
from services import ab_tests, ab_wording, ollama
from services.platforms import registry

router = APIRouter(tags=["tests"])


def _names() -> dict[str, str]:
    return {k: c.display_name for k, c in registry.ADAPTERS.items()}


def _ids(values) -> list[int]:
    return [i for i in (form_values.digits(v) for v in values) if i is not None][:50]


def _back_to_new(ids: list[int], error: str) -> RedirectResponse:
    """Back to the new-test form with the same posts ticked, and the reason."""
    return RedirectResponse("/tests/new?" + urlencode([("pp", i) for i in ids] + [("error", error)]),
                            status_code=303)


def pooled(tests: list[PostTest]) -> list[dict]:
    """Per kind of change, how often each version won, over counted closed tests.

    Each platform's comparison is one result: a test on two platforms says
    something twice. B is the changed version by convention (the button makes
    it so), so "B won" reads as "the change won".
    """
    by_kind: dict[str, dict] = defaultdict(lambda: {"tests": 0, "wins": defaultdict(int), "ties": 0})
    for test in tests:
        if test.excluded or test.status != "closed" or not test.verdict:
            continue
        entry = by_kind[test.change_kind]
        entry["tests"] += 1
        for p in test.verdict.get("platforms", []):
            if p.get("winner") == "tie":
                entry["ties"] += 1
            elif p.get("winner"):
                entry["wins"][p["winner"]] += 1
    return [
        {"kind": kind, "label": ab_tests.CHANGE_KINDS.get(kind, kind), "tests": e["tests"],
         "wins": dict(sorted(e["wins"].items())), "ties": e["ties"]}
        for kind, e in sorted(by_kind.items(), key=lambda kv: -kv[1]["tests"])
    ]


@router.get("/tests", response_class=HTMLResponse)
async def tests_page(request: Request, message: str | None = None, error: str | None = None,
                     db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    tests = list((await db.execute(select(PostTest).order_by(PostTest.created_at.desc()))).scalars())
    return templates.TemplateResponse(request, "tests.html", {
        "open": [t for t in tests if t.status == "open"],
        "closed": [t for t in tests if t.status == "closed"],
        "pooled": pooled(tests),
        "kinds": ab_tests.CHANGE_KINDS,
        "summary": lambda t: ab_tests.summary_lines(t.verdict, _names()),
        "message": message, "error": error,
    })


@router.get("/tests/new", response_class=HTMLResponse)
async def new_test(request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    ids = _ids(request.query_params.getlist("pp"))
    posts = list(
        (await db.execute(select(PublishedPost).where(PublishedPost.id.in_(ids)).order_by(PublishedPost.posted_at)))
        .scalars()
    ) if ids else []
    return templates.TemplateResponse(request, "test_new.html", {
        "posts": posts, "kinds": ab_tests.CHANGE_KINDS, "labels": ab_tests.LABELS,
        "platform_names": _names(), "error": request.query_params.get("error"),
    })


@router.post("/tests")
async def create_test(request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    form = await request.form()
    chosen: dict[str, list[int]] = defaultdict(list)
    for key, value in form.multi_items():
        if key.startswith("v_") and value in ab_tests.LABELS and (pid := form_values.digits(key[2:])) is not None:
            chosen[value].append(pid)
    labels = [label for label in ab_tests.LABELS if chosen.get(label)]
    ids = _ids(form.getlist("pp"))
    if len(labels) < 2:
        return _back_to_new(ids, "Put the posts in at least two versions (A and B).")
    try:
        test = await ab_tests.create_test(
            db,
            name=str(form.get("name") or ""),
            change_kind=str(form.get("change_kind") or ""),
            expectation=str(form.get("expectation") or ""),
            variants=[(label, str(form.get(f"desc_{label}") or "")) for label in labels],
            now=utcnow(),
        )
        for label in labels:
            await ab_tests.add_published(db, test, label, chosen[label])
        await ab_tests.safe_commit(db)
    except ab_tests.TestError as exc:
        await db.rollback()
        return _back_to_new(ids, str(exc))
    return see_other(f"/tests/{test.id}", message="Test started. It closes itself once every version has its 7-day reading.")


@router.post("/tests/add-posts")
async def add_posts(request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    """From the Results page: put the ticked posts in a version of an open test."""
    form = await request.form()
    test = await ab_tests.load_test(db, form_values.digits(form.get("test_id")) or 0)
    ids = _ids(form.getlist("pp"))
    if test is None:
        return see_other("/results", error="Pick a test to add the posts to.")
    if not ids:
        return see_other("/results", error="Tick the posts to add first.")
    try:
        count = await ab_tests.add_published(db, test, str(form.get("label") or ""), ids)
        await ab_tests.safe_commit(db)
    except ab_tests.TestError as exc:
        await db.rollback()
        return see_other("/results", error=str(exc))
    return see_other(f"/tests/{test.id}", message=f"Added {count} post{'s' if count != 1 else ''} to version {form.get('label')}.")


@router.get("/tests/{test_id}", response_class=HTMLResponse)
async def test_page(test_id: int, request: Request, message: str | None = None, error: str | None = None,
                    db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    test = await ab_tests.load_test(db, test_id)
    if test is None:
        return see_other("/tests", error="That test no longer exists.")
    entries = await ab_tests.variant_posts(db, test)
    member_of = {
        (m.published_post_id, m.scheduled_post_id): m.id for v in test.variants for m in v.members
    }
    return templates.TemplateResponse(request, "test_detail.html", {
        "test": test,
        "entries": entries,
        "member_of": member_of,
        "week": await ab_tests.compare(db, test, prefer=7),
        "month": await ab_tests.compare(db, test, prefer=30),
        "kinds": ab_tests.CHANGE_KINDS,
        "labels": [v.label for v in test.variants],
        "summary": ab_tests.summary_lines(test.verdict, _names()),
        "platform_names": _names(),
        "message": message, "error": error,
    })


@router.post("/tests/{test_id}/link")
async def add_by_link(test_id: int, request: Request, db: AsyncSession = Depends(get_db),
                      _user: str = Depends(require_login)):
    form = await request.form()
    test = await ab_tests.load_test(db, test_id)
    if test is None:
        return see_other("/tests", error="That test no longer exists.")
    url = str(form.get("url") or "").strip()[:1000]
    try:
        post = await ab_tests.add_link_member(db, test, str(form.get("label") or ""), url, utcnow())
        await ab_tests.safe_commit(db)
    except ab_tests.TestError as exc:
        await db.rollback()
        return see_other(f"/tests/{test_id}", error=str(exc))
    where = _names().get(post.platform, post.platform)
    return see_other(f"/tests/{test_id}", message=f"Added the {where} post to version {form.get('label')}.")


@router.post("/tests/{test_id}/members/{member_id}/remove")
async def remove_member(test_id: int, member_id: int, db: AsyncSession = Depends(get_db),
                        _user: str = Depends(require_login)):
    await db.execute(delete(PostTestMember).where(PostTestMember.id == member_id, PostTestMember.test_id == test_id))
    await db.commit()
    return see_other(f"/tests/{test_id}", message="Taken out of the test. The post itself is untouched.")


@router.post("/tests/{test_id}/update")
async def update_test(test_id: int, request: Request, db: AsyncSession = Depends(get_db),
                      _user: str = Depends(require_login)):
    """The name, the guess, what each version is, and whether the test counts."""
    form = await request.form()
    test = await ab_tests.load_test(db, test_id)
    if test is None:
        return see_other("/tests", error="That test no longer exists.")
    name = str(form.get("name") or "").strip()[:200]
    if not name:
        return see_other(f"/tests/{test_id}", error="Give the test a name.")
    test.name = name
    try:
        test.change_kind = ab_tests.check_kind(str(form.get("change_kind") or ""))
    except ab_tests.TestError as exc:
        return see_other(f"/tests/{test_id}", error=str(exc))
    test.expectation = str(form.get("expectation") or "").strip()[:2000] or None
    for variant in test.variants:
        variant.description = str(form.get(f"desc_{variant.label}") or "").strip()[:300] or None
    test.excluded = form.get("excluded") == "on"
    test.excluded_reason = (str(form.get("excluded_reason") or "").strip()[:300] or None) if test.excluded else None
    await db.commit()
    return see_other(f"/tests/{test_id}", message="Saved.")


@router.post("/tests/{test_id}/close")
async def close_test(test_id: int, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    """Close now, with whatever can be compared: for a test that will not get its readings."""
    test = await ab_tests.load_test(db, test_id)
    if test is None:
        return see_other("/tests", error="That test no longer exists.")
    test.verdict = ab_tests.verdict_of(await ab_tests.compare(db, test))
    test.status, test.closed_at = "closed", utcnow()
    await db.commit()
    return see_other(f"/tests/{test_id}", message="Closed with the readings it has.")


@router.post("/tests/{test_id}/reopen")
async def reopen_test(test_id: int, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    test = await db.get(PostTest, test_id)
    if test is None:
        return see_other("/tests", error="That test no longer exists.")
    test.status, test.closed_at, test.verdict = "open", None, None
    await db.commit()
    return see_other(f"/tests/{test_id}", message="Reopened: it closes again once its readings are in.")


@router.post("/tests/{test_id}/delete")
async def delete_test(test_id: int, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    test = await db.get(PostTest, test_id)
    if test is not None:
        await db.delete(test)
        await db.commit()
    return see_other("/tests", message="Test deleted. Its posts are untouched.")


# --- Version B's wording, from Ollama on the operator's PC --------------------------------------


@router.get("/api/ab/models")
async def ab_models(_user: str = Depends(require_login)):
    """The models Ollama has, for the picker beside "Write B for me"."""
    try:
        names = await ollama.models()
    except ollama.OllamaUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return {"models": names, "default": settings.ollama_model if settings.ollama_model in names else None}


@router.post("/api/ab/rewrite")
async def ab_rewrite(request: Request, _user: str = Depends(require_login)):
    """Version B's text in the chosen style. Nothing is saved: the page puts it in B's box."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "That request could not be read."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "That request could not be read."}, status_code=400)
    try:
        text, model = await ab_wording.rewrite(
            str(body.get("text") or "")[:5000], str(body.get("style") or ""),
            platform=str(body.get("platform") or "") or None, model=str(body.get("model") or "") or None,
        )
    except ollama.OllamaUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"text": text, "model": model, "style": ab_wording.label(str(body.get("style")))}
