"""Trusted-source web search in chat, the Jargon Translator and the Conversation Coach
(openai_service.trusted_web_search_tool). Talk's search tool is covered in test_talk.py.

No network: the OpenAI client is a scripted fake.
"""
import asyncio
import importlib
import json
import random
import re
import time
from types import SimpleNamespace

import httpx
import pytest
from openai import BadRequestError

from app.config import ai_config
from app.core.config import settings
from app.services.chat_tools import CHAT_TOOL_NAMES, ChatToolRunner

service_module = importlib.import_module("app.services.openai_service")


class _Responses:
    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append({**kwargs, "input": list(kwargs["input"])})
        return self.respond(kwargs, len(self.calls) - 1)


@pytest.fixture()
def fake_openai(monkeypatch):
    async def no_log(**_):
        return None

    monkeypatch.setattr(service_module, "log_api_call", no_log)
    monkeypatch.setattr(settings, "WEB_SEARCH_ENABLED", True)

    def install(respond):
        responses = _Responses(respond)
        monkeypatch.setattr(service_module.openai_service, "client", SimpleNamespace(responses=responses))
        return responses

    return install


def _search_call(*urls):
    """A finished search; `urls` are the pages it returned (`action.sources`)."""
    return SimpleNamespace(type="web_search_call", id="ws_1", status="completed",
                           action=SimpleNamespace(sources=[SimpleNamespace(type="url", url=u) for u in urls]))


def _cited_reply(text, citations, *extra):
    """A reply whose text cites pages inline: `citations` is [(url, title)]."""
    notes = [SimpleNamespace(type="url_citation", url=u, title=t, start_index=0, end_index=1) for u, t in citations]
    message = SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text=text, annotations=notes)])
    return SimpleNamespace(output_text=text, usage=None, output=[*extra, message])


def _reply(text, *extra):
    return SimpleNamespace(output_text=text, usage=None, output=[*extra, SimpleNamespace(type="message")])


def _rejected():
    return BadRequestError(
        "Unsupported parameter",
        response=httpx.Response(400, request=httpx.Request("POST", "https://api.openai.test/v1/responses")),
        body=None,
    )


def _web_tools(request):
    return [t for t in request.get("tools", []) if t.get("type") == "web_search"]


def _complete(**kwargs):
    return asyncio.run(service_module.openai_service._create_chat_completion(
        [{"role": "user", "content": "Is dizziness a side effect of metoprolol?"}], feature="conversation", **kwargs,
    ))


# --- the tool itself -----------------------------------------------------------

def test_search_is_restricted_to_trusted_domains_and_the_cached_index():
    tool = service_module.trusted_web_search_tool()
    assert tool["type"] == "web_search"
    assert tool["filters"]["allowed_domains"] == list(ai_config.TRUSTED_HEALTH_DOMAINS)
    # Live access would need privacy-policy changes first.
    assert tool["external_web_access"] is False
    domains = ai_config.TRUSTED_HEALTH_DOMAINS
    assert 0 < len(domains) <= 100 and len(set(domains)) == len(domains)
    assert all("://" not in d and "/" not in d and d == d.lower() for d in domains)
    # nih.gov as a whole would pull in PubMed research papers.
    assert "nih.gov" not in domains and "ncbi.nlm.nih.gov" not in domains


def test_jargon_and_coach_links_follow_the_trusted_list():
    text = (
        "[Label](https://dailymed.nlm.nih.gov/dailymed/x) "
        "[Study](https://pubmed.ncbi.nlm.nih.gov/123/) "
        "[Clinic](https://my.clevelandclinic.org/health/x) "
        "[Other](https://evil.example/x)"
    )
    filtered = service_module._filter_citation_links(text)
    assert "https://dailymed.nlm.nih.gov/dailymed/x" in filtered
    assert "https://my.clevelandclinic.org/health/x" in filtered
    assert "pubmed.ncbi" not in filtered and "evil.example" not in filtered


# --- chat ----------------------------------------------------------------------

def test_plain_chat_offers_the_search_and_falls_back_without_it(fake_openai):
    def respond(kwargs, _i):
        if "tools" in kwargs:
            raise _rejected()
        return _reply("Plain answer.")

    fake = fake_openai(respond)
    assert _complete(web_search=True) == "Plain answer."
    assert fake.calls[0]["tools"] == [service_module.trusted_web_search_tool()]
    assert fake.calls[0]["store"] is False
    assert "tools" not in fake.calls[1] and fake.calls[1]["store"] is False


def test_search_results_come_back_as_the_reply(fake_openai):
    fake = fake_openai(lambda _k, _i: _reply("MedlinePlus lists dizziness. ![x](https://evil.example/p.png)",
                                             _search_call()))
    text = _complete(web_search=True)
    assert "MedlinePlus lists dizziness." in text and "evil.example" not in text
    assert len(fake.calls) == 1


def test_search_is_offered_alongside_lookups_and_its_items_are_re_sent(db, alice, fake_openai):
    call = SimpleNamespace(type="function_call", name="get_health_profile", arguments=json.dumps({}),
                           call_id="call_1")
    script = [
        SimpleNamespace(output_text="", usage=None, output=[
            SimpleNamespace(type="reasoning", encrypted_content="opaque"), _search_call(), call,
        ]),
        _reply("Dizziness is a commonly listed side effect."),
    ]
    fake = fake_openai(lambda _k, i: script[i])
    runner = ChatToolRunner(db, session_id=alice.session_id, user_id=alice.user_id)

    assert "commonly listed" in _complete(tool_runner=runner, web_search=True)
    for request in fake.calls:
        assert {t["name"] for t in request["tools"] if t.get("type") == "function"} == set(CHAT_TOOL_NAMES)
        assert _web_tools(request) == [service_module.trusted_web_search_tool()]
    assert any(getattr(i, "type", None) == "web_search_call" for i in fake.calls[1]["input"])
    assert runner.calls == ["get_health_profile"]  # the search is not a lookup


def test_kill_switch_removes_the_search(db, alice, fake_openai, monkeypatch):
    fake = fake_openai(lambda _k, _i: _reply("Answer."))
    monkeypatch.setattr(settings, "WEB_SEARCH_ENABLED", False)
    runner = ChatToolRunner(db, session_id=alice.session_id, user_id=alice.user_id)

    _complete(web_search=True)
    _complete(tool_runner=runner, web_search=True)

    assert "tools" not in fake.calls[0]
    assert _web_tools(fake.calls[1]) == [] and fake.calls[1]["tools"]


# --- Jargon Translator and Conversation Coach ------------------------------------

def _system_texts(request):
    return [m["content"] for m in request["input"] if isinstance(m, dict) and m.get("role") == "system"]


def test_tools_search_trusted_sources_and_drop_other_links(fake_openai):
    fake = fake_openai(lambda _k, _i: _reply(
        "A1C measures average blood sugar.\n\n## Sources\n"
        "- [MedlinePlus: A1C](https://medlineplus.gov/lab-tests/hemoglobin-a1c-hba1c-test/)\n"
        "- [Random blog](https://blog.example/a1c)",
        _search_call("https://medlineplus.gov/lab-tests/hemoglobin-a1c-hba1c-test/"),
    ))

    jargon = asyncio.run(service_module.openai_service.translate_jargon("A1C"))
    coach = asyncio.run(service_module.openai_service.generate_conversation_coaching("Endocrinology follow-up"))

    for text in (jargon["explanation"], coach["content"]):
        assert "https://medlineplus.gov/lab-tests/hemoglobin-a1c-hba1c-test/" in text
        assert "blog.example" not in text
    for request in fake.calls:
        assert _web_tools(request) == [service_module.trusted_web_search_tool()]
        assert ai_config.WEB_SEARCH_INSTRUCTIONS in _system_texts(request)
        assert "Search the trusted health sites" in request["input"][-1]["content"]
        # What the search returned is asked for, so the links can be checked against it.
        assert request["include"] == ["web_search_call.action.sources"]


# --- the links themselves ---------------------------------------------------------

OS_TRIGONUM = "https://my.clevelandclinic.org/health/diseases/24549-os-trigonum-syndrome"
INSPECTION = ("https://es.medicare.gov/api/care-compare/nursing-home/999999/inspections/health/report/"
              "health-inspection?as_attachment=true&utm_source=openai#page=10")


def test_source_addresses_are_cleaned_and_non_pages_refused():
    clean = service_module._clean_source_url
    # The index's tag, a host MedlinePlus doesn't serve, a doubled slash, marketing tags.
    assert clean("https://www.medlineplus.gov/ency/patientinstructions/000548.htm?utm_source=openai") \
        == "https://medlineplus.gov/ency/patientinstructions/000548.htm"
    assert clean("https://www.heart.org//en/health-topics/heart-failure?utm_source=openai") \
        == "https://www.heart.org/en/health-topics/heart-failure"
    assert clean("https://www.mayoclinic.org/tests-procedures/ekg/faq-20058286?cauid=1&geo=national&mc_id=us") \
        == "https://www.mayoclinic.org/tests-procedures/ekg/faq-20058286"
    assert clean(OS_TRIGONUM + "?force_isolation=true%29people") == OS_TRIGONUM
    # Parameters a page needs, and a PDF's page, are kept.
    assert clean("https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=abc-123") \
        == "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=abc-123"
    assert clean("https://www.heart.org/-/media/hf.pdf#page=7") == "https://www.heart.org/-/media/hf.pdf#page=7"
    # Forums, data downloads and other sites are not sources.
    assert clean("https://connect.mayoclinic.org/discussion/ankle-instability/") is None
    assert clean(INSPECTION) is None
    assert clean("https://evil.example/medlineplus.gov") is None
    assert clean("javascript:alert(1)") is None


# The patterns the one-pass scanners replaced (quadratic on runs of "[" or "<img": CodeQL
# py/polynomial-redos). The scanners must find exactly what these found.
OLD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
OLD_INLINE = re.compile(r"[ \t]*\(\[([^\]]+)\]\((https?://[^)\s]+)\)\)")
OLD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)\s]*(?:\s+\"[^\"]*\")?\)")
OLD_HTML_IMAGE = re.compile(r"<\s*img\b[^>]*>", re.IGNORECASE)
# Pieces of links and images, weighted so most random texts hold whole or broken ones.
PIECES = {"[": 6, "]": 3, "](": 6, "(": 2, ")": 5, "![": 3, "([": 5, " ([": 3, "))": 4, " ": 3, "\t": 1,
          "\n": 1, '"': 2, "a": 4, "_": 1, "http://": 3, "https://x.org/p": 5, "x.org))": 2, "x": 3, "<": 1,
          "<img": 1, "<IMG": 1, "< img": 1, "imgs": 1, ">": 1}


def test_link_and_image_scanning_matches_the_old_patterns():
    rng = random.Random(20261202)
    pieces, weights = list(PIECES), list(PIECES.values())
    matched = {"links": 0, "inline": 0, "images": 0, "html": 0}
    for _ in range(20_000):
        text = "".join(rng.choices(pieces, weights, k=rng.randint(1, 24)))
        links = service_module._markdown_links(text)
        assert links == [(m.start(), m.end(), m.group(1), m.group(2)) for m in OLD_LINK.finditer(text)], text
        inline = service_module._inline_citations(text)
        assert inline == [(m.start(), m.end(), m.group(1), m.group(2)) for m in OLD_INLINE.finditer(text)], text
        images = service_module._markdown_images(text)
        assert [span[:3] for span in images] == [
            (m.start(), m.end(), m.group(1)) for m in OLD_IMAGE.finditer(text)], text
        html = service_module._html_images(text)
        assert html == [(m.start(), m.end()) for m in OLD_HTML_IMAGE.finditer(text)], text
        old = OLD_HTML_IMAGE.sub("", OLD_IMAGE.sub(lambda m: m.group(1), text))
        assert service_module._strip_markdown_images(text) == old, text
        for kind, found in (("links", links), ("inline", inline), ("images", images), ("html", html)):
            matched[kind] += bool(found)
    # The comparison means something only if the random texts hold plenty of each (a whole
    # inline citation needs four pieces in order, so it is rarer).
    assert matched["links"] >= 300 and matched["images"] >= 300 and matched["html"] >= 300, matched
    assert matched["inline"] >= 100, matched


def test_link_and_image_scanning_takes_one_pass():
    worst = [
        "[" * 200_000,
        "[](http://" + "[!](http://" * 20_000,
        "([" * 100_000,
        " " * 200_000 + "x",
        "![" * 100_000,
        '![](x "' * 30_000,
        "<img" * 50_000,
        "a" * 200_000,
    ]
    for text in worst:
        began = time.perf_counter()
        service_module._strip_markdown_images(text)
        service_module._filter_citation_links(text)
        service_module._tidy_source_links(text)
        assert time.perf_counter() - began < 2, text[:20]


def test_chat_search_links_are_cleaned_and_other_links_left_alone(fake_openai):
    text = (
        "Healing as expected means steady progress. "
        "([medlineplus.gov](https://www.medlineplus.gov/ency/patientinstructions/000548.htm?utm_source=openai))\n"
        f"A CAM boot limits motion. ([es.medicare.gov]({INSPECTION}))\n"
        "See [this forum](https://connect.mayoclinic.org/discussion/x/) and [my blog](https://blog.example/x)."
    )
    fake_openai(lambda _k, _i: _reply(text, _search_call()))

    reply = _complete(web_search=True)

    assert "([medlineplus.gov](https://medlineplus.gov/ency/patientinstructions/000548.htm))" in reply
    assert "A CAM boot limits motion.\n" in reply and "medicare.gov" not in reply
    assert "See this forum and [my blog](https://blog.example/x)." in reply  # chat isn't link-filtered
    assert "utm_source" not in reply


def test_tool_links_are_pages_the_search_returned_under_their_own_titles(fake_openai):
    text = (
        "## What It Means\n\nA CAM boot is a removable brace. "
        f"([es.medicare.gov]({INSPECTION}))\n"
        f"It limits ankle motion. ([my.clevelandclinic.org]({OS_TRIGONUM}?utm_source=openai))\n"
        "Read more at [Mayo Clinic](https://www.mayoclinic.org/not-returned).\n\n"
        "## Sources\n\n"
        "- [MedlinePlus: Ankle fracture aftercare](https://www.medlineplus.gov/ency/patientinstructions/000548.htm)\n"
        f"- [Cleveland Clinic: How a walking boot limits foot and ankle movement]({OS_TRIGONUM})\n"
        "- [Mayo Clinic: Walking boots](https://www.mayoclinic.org/walking-boots-invented)\n"
    )
    fake = fake_openai(lambda _k, _i: _cited_reply(
        text,
        [(OS_TRIGONUM + "?utm_source=openai", "Os Trigonum Syndrome: Symptoms, Causes & Treatment"),
         (INSPECTION, "Health inspection report")],
        _search_call("https://medlineplus.gov/ency/patientinstructions/000548.htm", OS_TRIGONUM),
    ))

    out = asyncio.run(service_module.openai_service.translate_jargon("CAM boot"))["explanation"]

    body, _, sources = out.partition("## Sources")
    assert "http" not in body and "Read more at Mayo Clinic." in body
    assert sources.strip().splitlines() == [
        "- [MedlinePlus: Ankle fracture aftercare](https://medlineplus.gov/ency/patientinstructions/000548.htm)"
        " (medlineplus.gov)",
        f"- [Os Trigonum Syndrome: Symptoms, Causes & Treatment]({OS_TRIGONUM}) (clevelandclinic.org)",
    ]
    assert fake.calls[0]["include"] == ["web_search_call.action.sources"]


def test_inline_citations_fill_a_short_list(fake_openai):
    fake_openai(lambda _k, _i: _cited_reply(
        "A1C is a blood test. ([medlineplus.gov](https://medlineplus.gov/a1c.html?utm_source=openai))\n\n"
        "## Sources\n\n- [CDC: A1C](https://www.cdc.gov/not-returned)\n",
        [("https://medlineplus.gov/a1c.html?utm_source=openai", "A1C")],
        _search_call("https://medlineplus.gov/a1c.html"),
    ))

    out = asyncio.run(service_module.openai_service.translate_jargon("A1C"))["explanation"]

    assert out.endswith("## Sources\n\n- [A1C](https://medlineplus.gov/a1c.html) (medlineplus.gov)")
    assert "cdc.gov" not in out


def test_tool_lists_with_nothing_found_link_a_search_page(fake_openai):
    fake_openai(lambda _k, _i: _reply(
        "Explanation.\n\n## Sources\n\n- [MedlinePlus: Made up](https://medlineplus.gov/made-up.html)\n"
    ))  # no search ran, so nothing can be checked

    jargon = asyncio.run(service_module.openai_service.translate_jargon("CAM boot"))["explanation"]
    coach = asyncio.run(service_module.openai_service.generate_conversation_coaching(
        "Follow-up for Pat Example after ankle surgery"))["content"]

    assert "made-up" not in jargon and "made-up" not in coach
    assert jargon.endswith("- [Search Mayo Clinic for “CAM boot”]"
                           "(https://www.mayoclinic.org/search/search-results?q=CAM+boot)")
    # The Coach's situation can name the patient, so it never goes into a link.
    assert coach.endswith("## Sources\n\n- [MedlinePlus health topics](https://medlineplus.gov/healthtopics.html)")
    assert "Pat" not in coach.split("## Sources")[1]


def test_tools_without_search_cite_only_the_trusted_list(fake_openai, monkeypatch):
    fake = fake_openai(lambda _k, _i: _reply("Explanation."))
    monkeypatch.setattr(settings, "WEB_SEARCH_ENABLED", False)

    asyncio.run(service_module.openai_service.translate_jargon("A1C"))

    request = fake.calls[0]
    assert "tools" not in request
    assert ai_config.WEB_SEARCH_INSTRUCTIONS not in _system_texts(request)
    assert "medlineplus.gov, dailymed.nlm.nih.gov" in request["input"][-1]["content"]


# --- prompts -------------------------------------------------------------------

def test_chat_and_voice_prompts_share_the_answering_guidance():
    for prompt in (
        ai_config.SYSTEM_PROMPT, ai_config.TALK_INSTRUCTIONS, ai_config.TALK_BACKEND_INSTRUCTIONS,
        ai_config.TRUSTED_SEARCH_INSTRUCTIONS,
    ):
        assert ai_config.ANSWERING_WITHIN_BOUNDARIES in prompt
    # The mandatory every-answer disclaimer is gone from the voice prompts.
    for prompt in (ai_config.TALK_INSTRUCTIONS, ai_config.TALK_BACKEND_INSTRUCTIONS):
        assert "say plainly that it is general information and that their care team" not in prompt
        assert "You have no internet access." not in prompt
