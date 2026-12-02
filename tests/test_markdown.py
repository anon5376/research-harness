"""rh/markdown.py: Markdown and LaTeX math to safe HTML, ported from v0.1's chat renderer."""
import time
import unittest
from html.parser import HTMLParser

from rh.markdown import render

LINK = '<a href="{}" target="_blank" rel="noopener noreferrer">'

# Every tag and attribute the renderer may write. Anything else in the output means raw HTML got through.
ALLOWED = {
    "p": set(), "br": set(), "h1": set(), "h2": set(), "h3": set(), "h4": set(), "h5": set(), "h6": set(),
    "strong": set(), "em": set(), "s": set(), "code": {"class"}, "pre": set(), "blockquote": set(), "hr": set(),
    "ul": set(), "ol": {"start"}, "li": set(), "table": set(), "thead": set(), "tbody": set(), "tr": set(),
    "th": set(), "td": set(), "a": {"href", "target", "rel"},
    "math": {"display"}, "mrow": set(), "mi": set(), "mn": set(), "mo": {"stretchy"}, "mtext": set(),
    "mfrac": {"linethickness"}, "msqrt": set(), "mroot": set(), "msub": set(), "msup": set(), "msubsup": set(),
    "munder": {"accentunder"}, "mover": {"accent"}, "munderover": set(), "mstyle": {"mathvariant"},
    "mspace": {"width"}, "mtable": set(), "mtr": set(), "mtd": set(),
}


class Audit(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.problems = []

    def handle_starttag(self, tag, attrs):
        if tag not in ALLOWED:
            self.problems.append(f"tag {tag}")
            return
        for name, value in attrs:
            if name not in ALLOWED[tag]:
                self.problems.append(f"{tag} {name}")
            if name == "href" and not value.lower().startswith(("http://", "https://", "mailto:")):
                self.problems.append(f"href {value}")
            if name == "class" and not value.startswith("language-"):
                self.problems.append(f"class {value}")

    handle_startendtag = handle_starttag


def audit(html):
    parser = Audit()
    parser.feed(html)
    parser.close()
    return parser.problems


class BlockTest(unittest.TestCase):
    def test_paragraphs_split_on_blank_lines_and_keep_line_breaks(self):
        self.assertEqual(render("one\ntwo\n\nthree"), "<p>one<br>two</p>\n<p>three</p>")

    def test_headings_take_their_level_and_drop_closing_hashes(self):
        self.assertEqual(render("# One"), "<h1>One</h1>")
        self.assertEqual(render("###### Six ##"), "<h6>Six</h6>")
        self.assertEqual(render("## C#"), "<h2>C#</h2>")
        self.assertEqual(render("#nospace"), "<p>#nospace</p>")

    def test_fenced_code_keeps_language_and_text(self):
        self.assertEqual(render("```python\nx = 1 < 2\n```"),
                         '<pre><code class="language-python">x = 1 &lt; 2</code></pre>')
        self.assertEqual(render("~~~\nplain\n~~~"), "<pre><code>plain</code></pre>")

    def test_fenced_code_gets_no_markdown_or_math(self):
        out = render("```\n**b** $x$ [l](https://a.b) # h\n```")
        self.assertEqual(out, "<pre><code>**b** $x$ [l](https://a.b) # h</code></pre>")

    def test_fence_closes_only_on_a_bare_fence(self):
        out = render("```\n```python\nstill code\n```")
        self.assertEqual(out, "<pre><code>```python\nstill code</code></pre>")

    def test_unclosed_fence_runs_to_the_end(self):
        self.assertEqual(render("```\na\n\nb"), "<pre><code>a\n\nb</code></pre>")

    def test_unordered_and_ordered_lists(self):
        self.assertEqual(render("- a\n* b\n+ c"), "<ul><li>a</li><li>b</li><li>c</li></ul>")
        self.assertEqual(render("1. a\n2) b"), "<ol><li>a</li><li>b</li></ol>")
        self.assertEqual(render("4. d\n5. e"), '<ol start="4"><li>d</li><li>e</li></ol>')

    def test_lists_nest_by_indentation(self):
        out = render("1. step\n   - detail\n     - deeper\n2. next")
        self.assertEqual(out, "<ol><li>step<ul><li>detail<ul><li>deeper</li></ul></li></ul></li><li>next</li></ol>")

    def test_blank_lines_between_items_keep_one_list(self):
        self.assertEqual(render("1. a\n\n2. b"), "<ol><li>a</li><li>b</li></ol>")

    def test_list_switching_kind_starts_a_new_list(self):
        self.assertEqual(render("- a\n1. b"), "<ul><li>a</li></ul>\n<ol><li>b</li></ol>")

    def test_list_item_can_hold_code(self):
        out = render("- run:\n  ```sh\n  ls\n  ```")
        self.assertEqual(out, '<ul><li>run:<pre><code class="language-sh">ls</code></pre></li></ul>')

    def test_blockquotes_nest(self):
        self.assertEqual(render("> a\n> > b"), "<blockquote><p>a</p><blockquote><p>b</p></blockquote></blockquote>")

    def test_table(self):
        out = render("| a | *b* |\n|---|:-:|\n| 1 | 2 \\| 3 |\n| 4 |")
        self.assertEqual(out, "<table><thead><tr><th>a</th><th><em>b</em></th></tr></thead><tbody>"
                              "<tr><td>1</td><td>2 | 3</td></tr><tr><td>4</td><td></td></tr></tbody></table>")

    def test_pipe_without_delimiter_row_is_a_paragraph(self):
        self.assertEqual(render("a | b\nc | d"), "<p>a | b<br>c | d</p>")

    def test_horizontal_rules(self):
        for rule in ("---", "***", "_ _ _", "- - -"):
            self.assertEqual(render(f"a\n\n{rule}\n\nb"), "<p>a</p>\n<hr>\n<p>b</p>", rule)

    def test_block_starts_end_a_paragraph(self):
        self.assertEqual(render("text\n# h"), "<p>text</p>\n<h1>h</h1>")
        self.assertEqual(render("text\n- i"), "<p>text</p>\n<ul><li>i</li></ul>")


class InlineTest(unittest.TestCase):
    def test_bold_italic_strike(self):
        self.assertEqual(render("**b** __B__ *i* _I_ ~~s~~"),
                         "<p><strong>b</strong> <strong>B</strong> <em>i</em> <em>I</em> <s>s</s></p>")
        self.assertEqual(render("***x***"), "<p><strong><em>x</em></strong></p>")

    def test_underscores_inside_words_stay(self):
        self.assertEqual(render("snake_case_name"), "<p>snake_case_name</p>")

    def test_inline_code_gets_no_markdown_or_math(self):
        self.assertEqual(render("`**x** $y$ _z_`"), "<p><code>**x** $y$ _z_</code></p>")
        self.assertEqual(render("`` a`b ``"), "<p><code>a`b</code></p>")

    def test_code_span_beats_emphasis_around_it(self):
        self.assertEqual(render("*see `a*b`*"), "<p><em>see <code>a*b</code></em></p>")

    def test_backslash_escapes(self):
        self.assertEqual(render(r"\*not\* \`tick\`"), "<p>*not* `tick`</p>")

    def test_unmatched_markers_stay_literal(self):
        self.assertEqual(render("**open and `tick"), "<p>**open and `tick</p>")

    def test_links(self):
        self.assertEqual(render("[a **b**](https://x.org/p?q=1&r=2)"),
                         "<p>" + LINK.format("https://x.org/p?q=1&amp;r=2") + "a <strong>b</strong></a></p>")
        self.assertEqual(render("[mail](mailto:a@b.c)"), "<p>" + LINK.format("mailto:a@b.c") + "mail</a></p>")

    def test_link_target_keeps_underscores_and_dollars(self):
        self.assertEqual(render("[x](https://a.b/c_d_e/$1$)"), "<p>" + LINK.format("https://a.b/c_d_e/$1$") + "x</a></p>")

    def test_autolinks(self):
        self.assertEqual(render("<https://a.b/c>"), "<p>" + LINK.format("https://a.b/c") + "https://a.b/c</a></p>")
        self.assertEqual(render("<me@example.org>"), "<p>" + LINK.format("mailto:me@example.org") + "me@example.org</a></p>")

    def test_bare_urls_drop_trailing_punctuation_and_keep_underscores(self):
        self.assertEqual(render("see https://a.b/x_y_z."), "<p>see " + LINK.format("https://a.b/x_y_z")
                         + "https://a.b/x_y_z</a>.</p>")
        self.assertEqual(render("(https://a.b/w_(x))"), "<p>(" + LINK.format("https://a.b/w_(x)")
                         + "https://a.b/w_(x)</a>)</p>")

    def test_url_in_link_text_does_not_nest_links(self):
        out = render("[https://a.b](https://c.d)")
        self.assertEqual(out, "<p>" + LINK.format("https://c.d") + "https://a.b</a></p>")
        self.assertEqual(render("[`]` <https://a.b>](mailto:c@d.e)").count("<a "), 1)


class MathTest(unittest.TestCase):
    def test_inline_dollar_and_paren(self):
        expected = "<math><mrow><msup><mi>x</mi><mn>2</mn></msup></mrow></math>"
        self.assertEqual(render("$x^2$"), f"<p>{expected}</p>")
        self.assertEqual(render(r"\(x^2\)"), f"<p>{expected}</p>")

    def test_display_dollars_and_brackets(self):
        expected = '<math display="block"><mrow><msub><mi>a</mi><mi>i</mi></msub></mrow></math>'
        self.assertEqual(render("$$\na_i\n$$"), expected)
        self.assertEqual(render(r"\[a_i\]"), expected)
        self.assertEqual(render("$$a_i$$ after"), expected + "\n<p>after</p>")

    def test_fraction_sqrt_and_root(self):
        self.assertIn("<mfrac><mrow><mn>1</mn></mrow><mrow><mn>2</mn></mrow></mfrac>", render(r"$\frac{1}{2}$"))
        self.assertIn("<msqrt><mi>x</mi></msqrt>", render(r"$\sqrt x$"))
        self.assertIn("<mroot><mrow><mi>x</mi></mrow><mrow><mn>3</mn></mrow></mroot>", render(r"$\sqrt[3]{x}$"))

    def test_greek_operators_and_relations(self):
        out = render(r"$\alpha \le \beta \times \Omega \to \infty \ne 0 \sin x$")
        for part in ("<mi>α</mi>", "<mo>≤</mo>", "<mi>β</mi>", "<mo>×</mo>", "<mi>Ω</mi>", "<mo>→</mo>",
                     "<mo>∞</mo>", "<mo>≠</mo>", "<mo>sin</mo>"):
            self.assertIn(part, out)

    def test_big_operators_take_limits_only_in_display(self):
        self.assertIn("<munderover><mo>∑</mo>", render("$$\\sum_{i=1}^{n} i$$"))
        self.assertIn("<msubsup><mo>∑</mo>", render("$\\sum_{i=1}^{n} i$"))
        self.assertIn("<munderover><mo>∏</mo>", render("$$\\prod_{k}^{m} k$$"))
        self.assertIn("<msubsup><mo>∫</mo>", render("$$\\int_0^1 x\\,dx$$"))

    def test_text_bold_and_blackboard(self):
        out = render(r"$\mathbf{v} + \text{if } \mathbb{R}$")
        self.assertIn('<mstyle mathvariant="bold"><mrow><mi>v</mi></mrow></mstyle>', out)
        self.assertIn("<mtext>if </mtext>", out)
        self.assertIn("<mtext>ℝ</mtext>", out)

    def test_matrices_and_cases(self):
        out = render("$$\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}$$")
        self.assertIn('<mo stretchy="true">(</mo><mtable><mtr><mtd><mrow><mn>1</mn></mrow></mtd>', out)
        self.assertEqual(out.count("<mtr>"), 2)
        self.assertEqual(out.count("<mtd>"), 4)
        cases = render("\\begin{cases} 0 & x < 0 \\\\ 1 & x \\ge 0 \\end{cases}")
        self.assertTrue(cases.startswith('<math display="block"><mrow><mrow><mo stretchy="true">{</mo><mtable>'))

    def test_matrix_keeps_a_last_row_ending_in_ampersand(self):
        self.assertEqual(render(r"$\begin{matrix} a & \end{matrix}$").count("<mtr>"), 1)

    def test_math_fence(self):
        self.assertEqual(render("```math\nx\n```"), '<math display="block"><mrow><mi>x</mi></mrow></math>')

    def test_bad_math_falls_back_to_escaped_source(self):
        self.assertEqual(render(r"$\frac{a$"), r"<p><code>$\frac{a$</code></p>")
        self.assertEqual(render(r"$\nosuchcommand<b>$"), r"<p><code>$\nosuchcommand&lt;b&gt;$</code></p>")
        self.assertEqual(render("$$\n{x\n$$"), "<pre><code>$$\n{x\n$$</code></pre>")
        self.assertEqual(render("$x^1^2$"), "<p><code>$x^1^2$</code></p>")

    def test_math_nesting_and_token_limits_fall_back(self):
        self.assertIn("<code>", render("$" + "{" * 40 + "x" + "}" * 40 + "$"))
        self.assertIn("<math>", render("$" + "{" * 10 + "x" + "}" * 10 + "$"))
        self.assertIn("<code>", render("$" + "x" * 3001 + "$"))

    def test_unclosed_display_is_text(self):
        self.assertEqual(render("$$\nx"), "<p>$$</p>\n<p>x</p>")


class DollarTest(unittest.TestCase):
    def test_prices_are_not_math(self):
        for text in ("$5 and $10", "it costs $5, or $ 6", "between $3.50 and $4", "$20-$30 range",
                     "pay $x $5"):
            self.assertNotIn("<math", render(text), text)
            self.assertNotIn("<code", render(text), text)

    def test_closing_dollar_rules(self):
        self.assertNotIn("<math", render("$x $"))        # space before the closer
        self.assertNotIn("<math", render("$x$5"))        # digit after the closer
        self.assertNotIn("<math", render(r"\$x\$"))      # escaped
        self.assertNotIn("<math", render("$x\ny$"))      # crosses a line
        self.assertNotIn("<math", render("\\(x\ny\\)"))  # \( \) crosses a line
        self.assertNotIn("<math", render(r"\\$x$"))     # v0.1: a $ right after a backslash never opens
        self.assertIn("<math", render("costs $5 when $n=1$"))  # v0.1: the first $ never closes, the second pair does


class SafetyTest(unittest.TestCase):
    ATTACKS = [
        "<script>alert(1)</script>",
        "<img src=x onerror=alert(1)>",
        "<a href=\"javascript:alert(1)\">x</a>",
        "[x](javascript:alert(1))",
        "[x](JaVaScRiPt:alert(1))",
        "[x](data:text/html;base64,PHNjcmlwdD4=)",
        "[x](vbscript:msgbox)",
        "[x](//evil.example/)",
        "[x](/relative)",
        '[x](https://a.b/"onmouseover="alert(1))',
        "[x](https://a.b/'onmouseover='alert(1))",
        '[<img src=x onerror=alert(1)>](https://a.b)',
        '[x" onclick="alert(1)](https://a.b)',
        "<javascript:alert(1)>",
        "<https://a.b/\"onmouseover=\"x>",
        "https://a.b/\"onmouseover=\"alert(1)",
        "`<script>alert(1)</script>`",
        "```html\n<script>alert(1)</script>\n```",
        "```\"><script>alert(1)</script>\nx\n```",
        "<math><mtext><script>alert(1)</script></mtext></math>",
        "<math href=\"javascript:alert(1)\"><mi>x</mi></math>",
        r"$\text{<script>alert(1)</script>}$",
        r"$\operatorname{\" onload=\"x}$",
        r"$$\left<img src=x onerror=alert(1)> x \right.$$",
        r"$\mathbb{<svg onload=alert(1)>}$",
        "| <b onclick=x> | b |\n|---|---|\n| <style>*{}</style> | x |",
        "# <iframe src=javascript:alert(1)>",
        "> <svg/onload=alert(1)>",
        "- <details open ontoggle=alert(1)>",
        "**<x style=\"color:red\">**",
        "\x00<script>\x02\x01",
        "&lt;script&gt; &#106;avascript:",
    ]

    def test_attack_corpus_yields_only_allowed_tags_and_attributes(self):
        for attack in self.ATTACKS:
            out = render(attack)
            self.assertEqual(audit(out), [], f"{attack!r} -> {out!r}")
            self.assertNotIn("<script", out.lower(), attack)

    def test_raw_html_is_escaped_not_dropped(self):
        self.assertEqual(render("<b>hi</b> & \"q\""), "<p>&lt;b&gt;hi&lt;/b&gt; &amp; &quot;q&quot;</p>")

    def test_unsafe_link_stays_literal_text(self):
        self.assertEqual(render("[x](javascript:alert(1))"), "<p>[x](javascript:alert(1))</p>")
        self.assertEqual(render("[x](/relative)"), "<p>[x](/relative)</p>")

    def test_quote_in_link_target_cannot_open_an_attribute(self):
        out = render('[x](https://a.b/"onmouseover="alert(1))')
        self.assertIn('href="https://a.b/&quot;onmouseover=&quot;alert(1"', out)

    def test_fence_language_cannot_inject(self):
        out = render('```x"onclick="y\ncode\n```')
        self.assertEqual(out, "<pre><code>code</code></pre>")

    def test_entities_are_shown_not_decoded(self):
        self.assertEqual(render("&amp; &#60;"), "<p>&amp;amp; &amp;#60;</p>")

    def test_placeholder_marks_in_input_cannot_forge_spans(self):
        self.assertEqual(render("a\x000\x01b `c`"), "<p>a\ufffd0\ufffdb <code>c</code></p>")


class PerformanceTest(unittest.TestCase):
    N = 200_000
    SHAPES = {
        "prose": ("Some **bold**, *it*, `code`, $x^2$ for $5. [l](https://x.y) https://a.b/c\n\n- i\n  - j\n\n"),
        "open parens": "\\(",
        "open brackets": "[",
        "open stars": "**a ",
        "open dollars": "$a ",
        "escaped dollars": "\\$",
        "quotes": ">",
        "list markers": "- ",
        "unclosed displays": "\\[\n",
        "angles": "<",
        "table rows": "|1|2|\n",
        "spaces": " ",
    }

    def test_200kb_inputs_finish_under_a_second(self):
        for name, unit in self.SHAPES.items():
            text = (unit * (self.N // len(unit) + 1))[:self.N]
            if name == "table rows":
                text = "|a|b|\n|-|-|\n" + text
            if name == "open brackets":
                text = "[" * (self.N // 2) + "](" + "a" * (self.N // 2)
            if name == "spaces":
                text = "# a" + text + "b"
            start = time.perf_counter()
            render(text)
            self.assertLess(time.perf_counter() - start, 1.0, name)


if __name__ == "__main__":
    unittest.main()
