"""The guarded page-text reader (spec §18.32): the owner's note may carry a URL. It
sits behind the SAME SSRF guard as the publish-time reader, on every hop.

Resolver and transport are mocked — no DNS, no network.
"""
from __future__ import annotations

import httpx
import pytest

from app.path_a import research as R
from app.path_a.research import NOTE_MAX_REDIRECTS, NOTE_TEXT_CHARS, NOTE_UA, fetch_text, html_to_text
from tests.path_a.test_research_guards import PUBLIC_IP, _resolver, _transport

PAGE = ("<html><head><title>T</title><style>p{}</style></head><body>"
        "<script>steal()</script><h1>FDA sets Dec&nbsp;30 action date</h1>"
        "<p>The agency &amp; the company said so.</p></body></html>")


def page(html=PAGE, ctype="text/html; charset=utf-8", status=200):
    return lambda req: httpx.Response(status, headers={"content-type": ctype},
                                      content=html.encode())


def test_html_to_text_drops_scripts_styles_tags_and_cuts():
    assert html_to_text(PAGE) == "T FDA sets Dec 30 action date The agency & the company said so."
    assert html_to_text("<p>" + "word " * 5000 + "</p>") == ("word " * 5000).strip()[:NOTE_TEXT_CHARS]
    assert html_to_text("") == "" and html_to_text("<script>x</script>") == ""
    assert html_to_text("a<!-- <p>hidden</p> -->b<br/>c &lt;d&gt;") == "a b c <d>"
    assert html_to_text("<STYLE type='x'>p{}</STYLE >kept<styles>also</styles>") == "kept also"
    assert html_to_text("price 3 > 2<p>x</p>") == "price 3 > 2 x"
    # never closed: nothing after it is shown text
    assert html_to_text("before<script>steal()") == "before"
    assert html_to_text("before<!-- open") == "before" and html_to_text("before<p open") == "before"
    # the head is not dropped as a block (its title is kept, its scripts and styles are
    # dropped like any other): a page may leave </head> out, and </header> is not </head>
    assert html_to_text("<html><head><title>T</title><body><p>Decision on Dec 30</p>") == "T Decision on Dec 30"
    assert html_to_text("<head><title>T</title></head><header>Top</header><p>x</p>") == "T Top x"
    assert html_to_text("<head><title>T</title><BODY class=a><header>Top</header>x") == "T Top x"
    # a script in the head holding the text "<body" does not leak its code
    assert html_to_text('<head><script>var t="<body>"; junk(1);</script><title>T</title></head>'
                        "<body><p>Decision</p>") == "T Decision"
    assert html_to_text("<script>a</scripts>b</script >c") == "c"        # the end tag is a whole name
    # a character whose lower case is longer must not shift the scan (the script stays out)
    assert html_to_text("İ" * 10 + "<SCRIPT>steal()</SCRIPT>after") == "İ" * 10 + " after"


def test_html_to_text_is_linear_on_a_hostile_page():
    """Unclosed tags at the 200 KB limit took 17-30 s with the regexes, on the event
    loop where no timeout can stop them (review, 2026-12-29)."""
    import time
    size = R.NOTE_MAX_BYTES
    shapes = ["<script " * (size // 8), "<" * size, "<!--" * (size // 4),
              "<script>" * (size // 8), "<p " * (size // 3), "&" * size,
              ("<script>x</script>" * (size // 18)), "</script" * (size // 8),
              "<head></head>" * (size // 13), "<head></header>" * (size // 15),
              "<head>" * (size // 6), "<head><bodyx>" * (size // 13),
              "<head></head><body>" * (size // 19)]
    for shape in shapes:
        t0 = time.perf_counter()
        html_to_text(shape)
        assert time.perf_counter() - t0 < 1.0, shape[:12]


async def test_reads_the_text_through_the_pinned_address_with_its_own_user_agent():
    seen: list = []
    got = await fetch_text("https://news.example.com/a", transport=_transport(seen, page()),
                           resolver=_resolver({"news.example.com": [PUBLIC_IP]}))
    assert got.error is None and got.text.startswith("T FDA sets Dec 30 action date")
    assert "steal" not in got.text and got.final_url == "https://news.example.com/a"
    req = seen[0]
    assert req.url.host == PUBLIC_IP and req.headers["host"] == "news.example.com"
    assert req.headers["user-agent"] == NOTE_UA and "Chrome" not in NOTE_UA
    assert req.extensions.get("sni_hostname") == "news.example.com" and req.method == "GET"


@pytest.mark.parametrize("url", [
    "http://edgelane-backend:8789/status", "http://127.0.0.1/", "http://[::1]/",
    "http://169.254.169.254/latest/meta-data/", "http://2130706433/",
    "https://user:pw@news.example.com/", "ftp://news.example.com/x",
    "https://news.example.com:8789/x", "file:///etc/passwd",
])
async def test_refuses_what_the_guard_refuses_without_resolving_or_connecting(url):
    seen: list = []
    calls: list = []
    got = await fetch_text(url, resolver=_resolver({}, calls), transport=_transport(seen))
    assert got.text == "" and got.error == "not a public web address"
    assert seen == [] and calls == []


@pytest.mark.parametrize("host", ["localtest.me", "127.0.0.1.nip.io"])
async def test_refuses_a_public_name_that_resolves_inside(host):
    seen: list = []
    got = await fetch_text(f"https://{host}/x", resolver=_resolver({host: ["127.0.0.1"]}),
                           transport=_transport(seen))
    assert got.text == "" and got.error == "not a public web address" and seen == []


async def test_every_redirect_hop_is_guarded_and_hops_are_limited():
    seen: list = []

    def inward(req):                                   # a public page that points inside
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/"})
    got = await fetch_text("https://news.example.com/a", transport=_transport(seen, inward),
                           resolver=_resolver({"news.example.com": [PUBLIC_IP]}))
    assert got.text == "" and got.error == "not a public web address" and len(seen) == 1

    seen2: list = []

    def loop(req):
        return httpx.Response(302, headers={"location": "/again"})
    got = await fetch_text("https://news.example.com/a", transport=_transport(seen2, loop),
                           resolver=_resolver({"news.example.com": [PUBLIC_IP]}))
    assert got.error == "too many redirects" and len(seen2) == NOTE_MAX_REDIRECTS + 1

    seen3: list = []
    hops = iter([httpx.Response(301, headers={"location": "https://www.example.org/b"}),
                 page()(None)])
    got = await fetch_text("https://news.example.com/a",
                           transport=_transport(seen3, lambda req: next(hops)),
                           resolver=_resolver({"news.example.com": [PUBLIC_IP],
                                               "www.example.org": [PUBLIC_IP]}))
    assert got.error is None and got.final_url == "https://www.example.org/b"
    assert seen3[1].headers["host"] == "www.example.org"


@pytest.mark.parametrize("handler, why", [
    (page(status=403), "the site answered 403"),
    (page(status=404), "the site answered 404"),
    (page(ctype="application/pdf"), "not a web page"),
    (page(html="<html><script>only()</script></html>"), "the page has no readable text"),
])
async def test_a_page_that_cannot_be_read_says_why_in_our_words(handler, why):
    got = await fetch_text("https://news.example.com/a", transport=_transport([], handler),
                           resolver=_resolver({"news.example.com": [PUBLIC_IP]}))
    assert got.text == "" and got.error == why


async def test_reads_at_most_the_byte_limit_and_never_raises():
    big = "<p>" + ("x" * 999 + " ") * 2000 + "</p>"     # 2 MB
    got = await fetch_text("https://news.example.com/a", transport=_transport([], page(big)),
                           resolver=_resolver({"news.example.com": [PUBLIC_IP]}), max_bytes=5000)
    assert got.error is None and len(got.text) <= NOTE_TEXT_CHARS

    def boom(req):
        raise httpx.ConnectError("refused")
    got = await fetch_text("https://news.example.com/a", transport=_transport([], boom),
                           resolver=_resolver({"news.example.com": [PUBLIC_IP]}))
    assert got.text == "" and got.error == "could not be fetched (ConnectError)"

    async def slow(host, port):
        import asyncio
        await asyncio.sleep(5)
        return [PUBLIC_IP]
    got = await fetch_text("https://news.example.com/a", resolver=slow, timeout=0.05,
                           transport=_transport([]))
    assert got.error == "timed out"
    assert R.NOTE_MAX_BYTES == 200_000 and R.NOTE_TIMEOUT_S == 10.0
