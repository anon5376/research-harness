"""Offline checks of the public research tools and their MCP entry point."""
import io
import json
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from rh import research

ROOT = Path(__file__).resolve().parents[1]
PAPER_URL = "https://arxiv.org/abs/2501.12345"
ARTICLE = "https://example.org/article"
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <id>http://arxiv.org/abs/2501.12345</id>
    <published>2025-05-01T00:00:00Z</published><title>Electrode arrays</title>
    <summary>Abstract text.</summary><author><name>A Author</name></author>
    </entry></feed>"""


def json_page(url, data):
    return research.Page(url, json.dumps(data).encode(), "application/json")


def answer(address, port=443):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    target = (address, port, 0, 0) if family == socket.AF_INET6 else (address, port)
    return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", target


def response(raw):
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.makefile.return_value = io.BytesIO(raw)
    return sock


class ResearchTests(unittest.TestCase):
    def test_collect_urls_normalizes_and_preserves_existing_entries(self):
        seen = {ARTICLE}
        result = research.collect_urls(
            '(HTTPS://EXAMPLE.ORG:443#section). https://example.org/a/../reading?x=1, '
            '<http://example.org:80/page#part> and ftp://example.org/no', seen,
        )
        self.assertIs(result, seen)
        self.assertEqual(seen, {ARTICLE, "https://example.org/", "https://example.org/reading?x=1",
                                "http://example.org/page"})

    def test_search_then_fetch_seen_page_and_links(self):
        seen = set()

        def opener(url, *, accept):
            if url.startswith(research.ARXIV):
                self.assertEqual(parse_qs(urlsplit(url).query),
                                 {"start": ["0"], "max_results": ["5"],
                                  "search_query": ["all:electrode AND all:impedance"]})
                return research.Page(url, ATOM, "application/atom+xml")
            self.assertEqual(url, PAPER_URL)
            return research.Page(url, b"""<head><title>Abs &amp; methods</title></head>
                <p>Full abstract: impedance fell 40 percent.</p>
                <a href="/methods#start"><b>Methods</b></a>
                <a href="mailto:editor@example.org">Contact</a><script>hidden</script>""", "text/html")

        result = research.run("search_papers", {"source": "arxiv", "query": " electrode impedance "}, seen, opener=opener)
        self.assertEqual(result["tool"], "Search papers")
        self.assertFalse(result["is_error"])
        self.assertIn("[arXiv] Electrode arrays (2025)\nA Author", result["text"])
        self.assertIn("Abstract: Abstract text.", result["text"])
        self.assertEqual(result["sources"], [PAPER_URL])
        page = research.run("fetch_url", {"url": PAPER_URL + "#figures"}, seen, opener=opener)
        self.assertEqual(page["tool"], "Fetch page")
        self.assertFalse(page["is_error"])
        self.assertEqual(page["sources"], [PAPER_URL])
        self.assertIn("Title: Abs & methods", page["text"])
        self.assertIn("impedance fell 40 percent", page["text"])
        self.assertIn("Methods — https://arxiv.org/methods", page["text"])
        self.assertNotIn("hidden", page["text"])
        self.assertNotIn("mailto:", page["text"])
        self.assertEqual(seen, {PAPER_URL, "https://arxiv.org/methods"})
        blocked = research.run("fetch_url", {"url": ARTICLE}, seen, opener=opener)
        self.assertTrue(blocked["is_error"])
        self.assertIn("appear in the conversation", blocked["text"])
        self.assertEqual(blocked["sources"], [])

    def test_review_regressions_idn_head_and_late_links(self):
        # faß.de and fass.de are different sites; Python's codec would quietly turn one into the other
        with self.assertRaisesRegex(research.FetchError, "xn--"):
            research._normal_url("https://faß.de/")
        self.assertEqual(research._normal_url("https://bücher.de/"), "https://xn--bcher-kva.de/")
        long_text = "word " * 4000  # past the first window, so the links are on a later part of the page
        body = (f"<html><head><title>T</title><body><p>Hello body</p><p>{long_text}</p>"
                '<a href="/next">Next</a></body></html>').encode()
        seen = {PAPER_URL}
        opener = lambda url, *, accept: research.Page(url, body, "text/html")
        first = research.run("fetch_url", {"url": PAPER_URL}, set(seen), opener=opener)
        self.assertIn("Hello body", first["text"])  # no </head>, and the body is still read
        late = research.run("fetch_url", {"url": PAPER_URL, "offset": 12000}, seen, opener=opener)
        self.assertFalse(late["is_error"])
        self.assertIn("https://arxiv.org/next", seen)  # read from a later window, and fetchable all the same

    def test_search_reports_partial_failure_and_returns_pubmed_and_crossref(self):
        def opener(url, *, accept):
            if url.startswith(research.ARXIV):
                raise ConnectionError
            params = parse_qs(urlsplit(url).query)
            if url.startswith(research.PUBMED + "/esearch.fcgi"):
                self.assertEqual(params["retmax"], ["1"])
                return json_page(url, {"esearchresult": {"idlist": ["42"]}})
            if url.startswith(research.PUBMED + "/esummary.fcgi"):
                self.assertEqual(params["id"], ["42"])
                return json_page(url, {"result": {"42": {"title": "A PubMed paper", "pubdate": "2024 Jan",
                                                         "fulljournalname": "A journal", "authors": [{"name": "A A"}]}}})
            self.assertTrue(url.startswith(research.CROSSREF))
            self.assertEqual(params["rows"], ["1"])
            return json_page(url, {"message": {"items": [{"DOI": "10.5555/example", "title": ["A Crossref paper"],
                                                          "issued": {"date-parts": [[2023]]},
                                                          "abstract": "<p>Rock &amp; ice.</p>"}]}})

        seen = set()
        result = research.run("search_papers", {"query": "test", "limit": 1}, seen, opener=opener)
        self.assertFalse(result["is_error"])
        self.assertIn("arXiv search failed", result["text"])
        self.assertIn("[PubMed] A PubMed paper (2024)\nA A · A journal", result["text"])
        self.assertIn("[Crossref] A Crossref paper (2023)", result["text"])
        self.assertIn("Abstract: Rock & ice.", result["text"])
        self.assertEqual(result["sources"], ["https://pubmed.ncbi.nlm.nih.gov/42/", "https://doi.org/10.5555/example"])
        self.assertEqual(seen, set(result["sources"]))

    def test_all_sources_fail_or_return_no_results(self):
        opener = Mock(side_effect=OSError)
        failed = research.run("search_papers", {"query": "test"}, set(), opener=opener)
        self.assertTrue(failed["is_error"])
        self.assertEqual(failed["sources"], [])
        for source in ("arXiv", "PubMed", "Crossref"):
            self.assertIn(source + " search failed", failed["text"])
        opener = Mock(return_value=research.Page(research.ARXIV, b"<feed/>", "application/atom+xml"))
        empty = research.run("search_papers", {"query": "test", "source": "arxiv"}, set(), opener=opener)
        self.assertFalse(empty["is_error"])
        self.assertIn("arXiv: no results.", empty["text"])

    def test_invalid_arguments_are_refused_without_opening(self):
        opener = Mock()
        for tool, args in [
            ("search_papers", None), ("search_papers", {"query": ""}),
            ("search_papers", {"query": "a" * 301}), ("search_papers", {"query": "q", "source": []}),
            ("search_papers", {"query": "q", "limit": 11}), ("search_papers", {"query": "q", "limit": 0}),
            ("search_papers", {"query": "q", "limit": True}), ("search_papers", {"query": "q", "extra": 1}),
            ("fetch_url", {"url": ARTICLE, "offset": -1}), ("fetch_url", {"url": ARTICLE, "offset": "1"}),
            ("fetch_url", {"url": "file:///example"}), ("fetch_url", {"url": "https://u:p@example.org/article"}),
            ("unknown", {}),
        ]:
            with self.subTest(tool=tool, args=args):
                result = research.run(tool, args, {ARTICLE}, opener=opener)
                self.assertTrue(result["is_error"])
                self.assertEqual(result["sources"], [])
        opener.assert_not_called()

    def test_fetch_paginates_and_reports_size_cap_and_pdf(self):
        text = b"a" * 12000 + b"last page"
        opener = Mock(return_value=research.Page(ARTICLE, text, "text/plain", True))
        seen = {ARTICLE}
        first = research.run("fetch_url", {"url": ARTICLE}, seen, opener=opener)
        self.assertIn("Characters 0–12000 of 12009 (page cut at 2 MiB)", first["text"])
        self.assertIn("offset 12000", first["text"])
        self.assertNotIn("last page", first["text"])
        last = research.run("fetch_url", {"url": ARTICLE, "offset": 12000}, seen, opener=opener)
        self.assertTrue(last["text"].endswith("last page"))
        for content_type, body in [("application/pdf; charset=utf-8", b"binary"), ("text/plain", b"%PDF-1")]:
            opener.return_value = research.Page(ARTICLE, body, content_type)
            result = research.run("fetch_url", {"url": ARTICLE}, seen, opener=opener)
            self.assertTrue(result["is_error"])
            self.assertIn("PDF", result["text"])


class SafeGetTests(unittest.TestCase):
    def test_blocked_addresses(self):
        for address in ("0.0.0.0", "127.0.0.2", "10.0.0.1", "172.31.0.1", "192.168.0.1", "169.254.169.254",
                        "100.64.0.1", "192.0.0.9", "192.0.2.1", "198.18.0.1", "198.51.100.1", "203.0.113.1",
                        "224.0.0.1", "240.0.0.1", "::", "::1", "fc00::1", "fe80::1", "ff02::1", "2001:db8::1",
                        "::ffff:127.0.0.1", "::ffff:8.8.8.8", "::ffff:808:808", "64:ff9b::808:808", "invalid"):
            with self.subTest(address=address):
                self.assertTrue(research._is_blocked_address(address))
        for address in ("8.8.8.8", "1.1.1.1", "2606:4700::1111"):
            with self.subTest(address=address):
                self.assertFalse(research._is_blocked_address(address))

    def test_local_literals_and_hostnames_are_blocked_before_dns(self):
        with patch.object(research.socket, "getaddrinfo") as resolver:
            for host in ("localhost.", "name.local", "name.internal.", "127.0.0.1", "[::ffff:808:808]"):
                with self.subTest(host=host), self.assertRaisesRegex(research.FetchError, "private network"):
                    research.safe_get(f"http://{host}/")
        resolver.assert_not_called()

    def test_any_blocked_dns_answer_prevents_connection(self):
        with (patch.object(research.socket, "getaddrinfo",
                           return_value=[answer("8.8.8.8"), answer("fd00::1")]),
              patch.object(research.socket, "socket") as connect):
            with self.assertRaisesRegex(research.FetchError, "private network"):
                research.safe_get(ARTICLE)
        connect.assert_not_called()

    def test_dns_wait_has_a_deadline(self):
        release = Event()

        def slow_lookup(*args, **kwargs):
            release.wait(1)
            return [answer("8.8.8.8")]

        with (patch.object(research, "FETCH_TIMEOUT", 0.1),
              patch.object(research.socket, "getaddrinfo", side_effect=slow_lookup),
              patch.object(research.socket, "socket") as connect):
            try:
                with self.assertRaisesRegex(research.FetchError, "took too long"):
                    research.safe_get(ARTICLE)
            finally:
                release.set()
        connect.assert_not_called()

    def test_redirect_target_is_resolved_and_checked_before_a_second_connection(self):
        sock = response(b"HTTP/1.1 302 Found\r\nLocation: http://next.example/page\r\nContent-Length: 0\r\n\r\n")
        with (patch.object(research.socket, "getaddrinfo",
                           side_effect=lambda host, port, **_: [answer({"example.org": "8.8.8.8"}.get(host, "192.168.1.1"),
                                                                        port)]) as resolver,
              patch.object(research.socket, "socket", return_value=sock) as connect):
            with self.assertRaisesRegex(research.FetchError, "private network"):
                research.safe_get("http://example.org/article")
        self.assertEqual([call.args[0] for call in resolver.call_args_list], ["example.org", "next.example"])
        connect.assert_called_once()
        sock.connect.assert_called_once_with(("8.8.8.8", 80))  # an http: URL's port, not https's

    def test_https_uses_original_hostname_and_caps_body(self):
        data = b"a" * (research.MAX_BYTES + 1)
        raw = f"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: {len(data)}\r\n\r\n".encode()
        sock = response(raw + data)
        with (patch.object(research.socket, "getaddrinfo", return_value=[answer("8.8.8.8")]),
              patch.object(research.socket, "socket", return_value=sock),
              patch.object(research.ssl, "create_default_context") as context):
            wrap = context.return_value.wrap_socket
            wrap.return_value = sock
            page = research.safe_get(ARTICLE)
        sock.connect.assert_called_once_with(("8.8.8.8", 443))
        wrap.assert_called_once_with(sock, server_hostname="example.org", do_handshake_on_connect=False)
        sock.do_handshake.assert_called_once()
        self.assertIn(b"Host: example.org\r\n", sock.sendall.call_args.args[0])
        self.assertTrue(page.truncated)
        self.assertEqual(len(page.body), 2 * 1024 * 1024)

    def test_redirect_limit(self):
        def redirect(*args):
            return response(b"HTTP/1.1 302 Found\r\nLocation: /again\r\nContent-Length: 0\r\n\r\n")

        with (patch.object(research.socket, "getaddrinfo", return_value=[answer("8.8.8.8")]),
              patch.object(research.socket, "socket", side_effect=redirect) as connect):
            with self.assertRaisesRegex(research.FetchError, "redirected too many times"):
                research.safe_get("http://example.org/first")
        self.assertEqual(connect.call_count, 6)


class ResearchMCPTests(unittest.TestCase):
    def test_stdio_initialize_list_and_reject_unseen_fetch(self):
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": "fetch_url", "arguments": {"url": ARTICLE}}},
            {"id": 4, "method": "tools/call", "params": {"name": "list_jobs", "arguments": {}}},
        ]
        wire = "".join(json.dumps(dict(request, jsonrpc="2.0")) + "\n" for request in requests)
        proc = subprocess.run([sys.executable, "-m", "rh", "research-mcp"], cwd=ROOT, input=wire,
                              capture_output=True, text=True, timeout=5, check=True)
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual([tool["name"] for tool in replies[1]["result"]["tools"]], ["search_papers", "fetch_url"])
        self.assertTrue(replies[2]["result"]["isError"])
        self.assertIn("appear in the conversation", replies[2]["result"]["content"][0]["text"])
        self.assertEqual(replies[3]["error"]["code"], -32602)
        self.assertEqual(proc.stderr, "")

    def test_server_shares_seen_across_calls_but_not_across_instances(self):
        from rh.mcp import ResearchServer

        def call(server, name, arguments):
            return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments}})["result"]

        server = ResearchServer()
        with patch.object(research, "safe_get", side_effect=[
            research.Page(research.ARXIV, ATOM, "application/atom+xml"),
            research.Page(PAPER_URL, b"Read the paper", "text/plain"),
        ]) as opener:
            self.assertFalse(call(server, "search_papers", {"query": ARTICLE, "source": "arxiv"})["isError"])
            self.assertTrue(call(server, "fetch_url", {"url": ARTICLE})["isError"])
            fetched = call(server, "fetch_url", {"url": PAPER_URL})
            self.assertFalse(fetched["isError"])
            self.assertIn("Read the paper", fetched["content"][0]["text"])
            self.assertTrue(call(ResearchServer(), "fetch_url", {"url": PAPER_URL})["isError"])
        self.assertEqual(opener.call_count, 2)
