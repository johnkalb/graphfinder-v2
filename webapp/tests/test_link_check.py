"""link_check: reading a player's source and deciding approved / rejected / unsure
(2026-12-16). No network: the fetcher, DNS and model are fakes."""
import json
import socket

import pytest

try:
    import link_check as lc
except ImportError:
    from webapp import link_check as lc

PUBLIC = lambda host, port: [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))]
PRIVATE = lambda host, port: [(socket.AF_INET, 0, 0, "", ("10.0.0.5", 0))]


class Resp:
    def __init__(self, status=200, body=b"", ctype="text/html", location=None):
        self.status_code, self._body = status, body
        self.headers = {"content-type": ctype}
        if location:
            self.headers["location"] = location
        self.encoding = "utf-8"

    def iter_content(self, n):
        yield self._body

    def close(self):
        pass


ARTICLE = ("<html><head><script>ignore me</script></head><body><h1>News</h1>" + "<p>Filler paragraph about the weather.</p>" * 40 +
           "<p>Bob Iger and Steve Jobs worked closely together after Disney bought Pixar in 2006, and Jobs joined "
           "the Disney board.</p><p>Steven Spielberg was not involved.</p></body></html>").encode()


def fake_get(pages):
    calls = []

    def get(url, **kw):
        calls.append(url)
        return pages[url]
    get.calls = calls
    return get


class FakeClient:
    def __init__(self, answer):
        self.answer, self.sent = answer, None
        self.messages = self

    def create(self, **kw):
        self.sent = kw
        return type("R", (), {"content": [type("B", (), {"text": json.dumps(self.answer)})()]})()


def test_fetch_refuses_private_addresses_bad_schemes_and_ports():
    get = fake_get({})
    for url, err in [("file:///etc/passwd", "bad_url"), ("http://example.com:8080/x", "bad_port"),
                     ("ftp://example.com/x", "bad_url")]:
        with pytest.raises(lc.FetchError, match=err):
            lc.fetch(url, get=get, resolver=PUBLIC)
    with pytest.raises(lc.FetchError, match="private_address"):
        lc.fetch("http://169.254.169.254/latest", get=get, resolver=lambda h, p: [(0, 0, 0, "", ("169.254.169.254", 0))])
    with pytest.raises(lc.FetchError, match="private_address"):
        lc.fetch("https://internal.example/", get=get, resolver=PRIVATE)
    assert get.calls == []                                   # nothing was requested


def test_redirects_are_rechecked():
    get = fake_get({"https://a.example/": Resp(302, location="http://10.1.1.1/admin")})
    resolver = lambda h, p: PRIVATE(h, p) if h == "10.1.1.1" else PUBLIC(h, p)
    with pytest.raises(lc.FetchError, match="private_address"):
        lc.fetch("https://a.example/", get=get, resolver=resolver)


def test_pdfs_and_errors_go_to_a_person():
    get = fake_get({"https://x.example/a.pdf": Resp(ctype="application/pdf"), "https://x.example/gone": Resp(404)})
    r = lc.check("https://x.example/a.pdf", "Bob Iger", "Steve Jobs", "worked together", "they worked together",
                 True, True, client=FakeClient({}), get=get, resolver=PUBLIC)
    assert r["status"] == "unsure" and r["detail"] == "not_a_web_page"
    r = lc.check("https://x.example/gone", "Bob Iger", "Steve Jobs", "worked together", "x" * 10,
                 True, True, client=FakeClient({}), get=get, resolver=PUBLIC)
    assert r["status"] == "unsure" and r["detail"] == "http_404"


def run(answer, a="Bob Iger", b="Steve Jobs", body=ARTICLE):
    client = FakeClient(answer)
    get = fake_get({"https://news.example/story": Resp(body=body)})
    return lc.check("https://news.example/story", a, b, "worked together", "they worked together at Disney",
                    True, True, client=client, get=get, resolver=PUBLIC), client


def test_approves_only_with_a_real_quote_naming_both():
    quote = "Bob Iger and Steve Jobs worked closely together after Disney bought Pixar in 2006"
    r, client = run({"verdict": "supported", "relation": "COLLEAGUE", "quote": quote, "reason": "They worked together."})
    assert r["status"] == "approved" and r["relation"] == "COLLEAGUE"
    assert "ignore me" not in client.sent["messages"][0]["content"]       # scripts stripped
    # a made-up quote (e.g. talked into it by text on the page) is not enough
    r, _ = run({"verdict": "supported", "relation": "COLLEAGUE", "quote": "Bob Iger and Steve Jobs are best friends forever."})
    assert r["status"] == "unsure"
    # nor a relation code the graph doesn't know
    r, _ = run({"verdict": "supported", "relation": "BESTIES", "quote": quote})
    assert r["status"] == "unsure"


def test_rejects_a_page_that_doesnt_show_the_link():
    r, _ = run({"verdict": "not_supported", "reason": "Spielberg is only said not to be involved."},
               a="Steven Spielberg", b="Steve Jobs")
    assert r["status"] == "rejected"
    r, _ = run({"verdict": "not_supported"}, a="Taylor Swift", b="Steve Jobs")
    assert r["status"] == "rejected" and r["reason"] == "The source doesn't mention Taylor Swift."
    short = b"<p>Bob Iger.</p><p>Steve Jobs.</p>" * 10           # too little read to say no
    r, _ = run({"verdict": "not_supported"}, body=short)
    assert r["status"] == "unsure"


def test_quote_match_ignores_footnotes_and_curly_quotes():
    body = ("<p>" + "Filler about other things. " * 80 + "</p><p>In 2006 Steve Jobs joined Disney’s board[12] "
            "alongside Bob Iger.[13]</p>").encode()
    r, _ = run({"verdict": "supported", "relation": "CO_DIRECTOR",
                "quote": "In 2006 Steve Jobs joined Disney's board alongside Bob Iger."}, body=body)
    assert r["status"] == "approved"


def test_surname_and_company_suffix_count_as_mentions():
    assert "jobs" in lc.name_forms("Steve Jobs", True)
    assert "apple" in lc.name_forms("Apple, Inc.", False)
