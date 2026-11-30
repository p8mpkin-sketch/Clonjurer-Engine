"""Top1000 第三轮整类修复护栏:

- 动态端点(.php/.aspx)出的样式表/脚本按内容类型落盘扩展名(否则交付侧 MIME 不对, 样式表被拒收);
- 采集时已定义的自定义元素在克隆页按"已定义"匹配 :defined / :not(:defined)(组件脚本剥离后占位样式不再生效);
- head 里的非元数据元素(脚本插入的信标 <img>)序列化前移除(解析器会把它们挂到 body 顶端);
- <base href> 指向别的目录时相对地址按 baseURI 绝对化;
- 机器人管理封禁页(DataDome 等)判环境受阻。
"""
import unittest

from core.clone import support
from core.clone.download import DownloadMixin
from core.clone.js import BASE_ABSOLUTIZE_JS, DEFINED_MARK_JS, HEAD_INVALID_STRIP_JS

from tests._env import chromium_available

try:
    from playwright.sync_api import sync_playwright
except Exception:   # pragma: no cover
    sync_playwright = None


class DynamicExtByCtype(unittest.TestCase):
    def _norm(self, url, ctype, body=b"x{}"):
        return DownloadMixin._normalize_out(None, {"ok": True, "url": url, "content_type": ctype, "content": body})

    def test_php_css_becomes_css(self):
        out = self._norm("https://www.php.net/cached.php?t=1&f=/styles/theme.css", "text/css")
        self.assertEqual(out["ext"], ".css")
        self.assertTrue(out["is_css"])

    def test_aspx_js(self):
        self.assertEqual(self._norm("https://x.com/script.aspx", "application/javascript")["ext"], ".js")

    def test_unknown_ctype_keeps_path_ext(self):
        self.assertEqual(self._norm("https://x.com/data.php", "application/json")["ext"], ".php")

    def test_known_ext_untouched(self):
        self.assertEqual(self._norm("https://x.com/a.png", "image/jpeg")["ext"], ".png")


class BlockedBotManager(unittest.TestCase):
    def test_datadome(self):
        t = "DataDome You have been blocked Why this blocking? Something about the behaviour of the browser"
        self.assertIn("基准页即拦截页", support.detect_blocked_page(t, t))

    def test_ip_range_json(self):
        t = '{"title":"IP-Bereich vorübergehend gesperrt","message":"Zugriff nicht möglich"}'
        self.assertIn("基准页即拦截页", support.detect_blocked_page(t, t))

    def test_normal_page(self):
        t = "Our products have been blocked from export? No. Welcome to the store, see deals."
        # "has been blocked"/"have been blocked" 只在短页(拦截页量级)里才算; 正常长页不误判
        self.assertEqual(support.detect_blocked_page(t * 40, t * 40), "")


@unittest.skipUnless(chromium_available(), "需要 Playwright Chromium")
class BrowserGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls._br = cls._pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls._br.close()
        cls._pw.stop()

    STYLE = ("<style>x-a:not(:defined){display:block;height:54px}"
             "@media (min-width:10px){x-a:defined h1{position:absolute;margin:0}}"
             "x-b:not(:defined){display:none}</style>")

    def _top(self, html, js=True, fix=False):
        page = self._br.new_page(java_script_enabled=js)
        try:
            page.set_content(html)
            page.wait_for_timeout(50)
            if fix:
                page.evaluate(support.DEFINED_STATE_FIX_JS)
            return page.evaluate("[document.getElementById('p').getBoundingClientRect().top,"
                                 " getComputedStyle(document.querySelector('x-b')).display]")
        finally:
            page.close()

    def test_defined_state_guard(self):
        body = "<body style='margin:0'><x-a data-cv-def><h1>hi</h1></x-a><x-b>never</x-b><p id=p style='margin:0'>p</p></body>"
        top0, _ = self._top("<html><head>" + self.STYLE + "</head>" + body)
        self.assertGreaterEqual(top0, 54)
        top1, disp = self._top("<html><head>" + support.DEFINED_STATE_GUARD_JS + self.STYLE + "</head>" + body)
        self.assertEqual(top1, 0)
        self.assertEqual(disp, "none")   # 采集时也未定义的(无标记)照旧
        top2, disp2 = self._top("<html><head>" + self.STYLE + "</head>" + body, js=False, fix=True)
        self.assertEqual((top2, disp2), (0, "none"))

    def test_defined_state_skips_lost_shadow(self):
        # 采集时带影子根的组件在禁脚本回放里没了影子树: 不改写(占位样式更接近原尺寸)
        body = ("<body style='margin:0'><x-a data-cv-def><h1>hi</h1></x-a><x-s data-cv-def='s'></x-s>"
                "<x-b>never</x-b><p id=p style='margin:0'>p</p></body>")
        top, _ = self._top("<html><head>" + self.STYLE + "</head>" + body, js=False, fix=True)
        self.assertGreaterEqual(top, 54)

    def test_defined_mark(self):
        page = self._br.new_page()
        try:
            page.set_content("<x-c></x-c><x-d></x-d><script>customElements.define('x-c', class extends HTMLElement{})</script>")
            self.assertEqual(page.evaluate(DEFINED_MARK_JS), 1)
            self.assertTrue(page.evaluate("document.querySelector('x-c').hasAttribute('data-cv-def')"))
            self.assertFalse(page.evaluate("document.querySelector('x-d').hasAttribute('data-cv-def')"))
        finally:
            page.close()

    def test_head_invalid_strip(self):
        page = self._br.new_page()
        try:
            page.set_content("<html><head><title>t</title><style>p{color:red}</style></head><body><p>x</p></body></html>")
            page.evaluate("() => { const i = document.createElement('img'); i.src = 'https://www.facebook.com/tr/?ev=1';"
                          " document.head.appendChild(i); document.head.appendChild(document.createElement('div')); }")
            self.assertEqual(page.evaluate(HEAD_INVALID_STRIP_JS), 2)
            self.assertEqual(page.evaluate("Array.from(document.head.children).map(e => e.localName).join()"), "title,style")
        finally:
            page.close()

    def test_base_absolutize(self):
        page = self._br.new_page()
        try:
            page.route("https://site.test/**", lambda r: r.fulfill(
                body="<html><head><base href='/sub/'><link rel=stylesheet href='./a.css'></head>"
                     "<body><img src='i.png' srcset='i.png 1x, j.png 2x'><a href='#x'>x</a><img src='/root.png'></body></html>",
                content_type="text/html"))
            page.goto("https://site.test/")
            self.assertGreater(page.evaluate(BASE_ABSOLUTIZE_JS), 0)
            r = page.evaluate("[document.querySelector('link').getAttribute('href'), document.images[0].getAttribute('src'),"
                              " document.images[0].getAttribute('srcset'), document.querySelector('a').getAttribute('href'),"
                              " document.images[1].getAttribute('src')]")
            self.assertEqual(r, ["https://site.test/sub/a.css", "https://site.test/sub/i.png",
                                 "https://site.test/sub/i.png 1x, https://site.test/sub/j.png 2x", "#x", "/root.png"])
        finally:
            page.close()

    def test_base_same_dir_noop(self):
        page = self._br.new_page()
        try:
            page.route("https://site.test/**", lambda r: r.fulfill(
                body="<html><head><base href='/'></head><body><img src='i.png'></body></html>", content_type="text/html"))
            page.goto("https://site.test/")
            self.assertEqual(page.evaluate(BASE_ABSOLUTIZE_JS), 0)
        finally:
            page.close()



class HeadlineDelivered(unittest.TestCase):
    """任务头条分 = 实际交付版的实测分(静态版接管交付时报静态版)。"""

    def test_max_of_tracks(self):
        from core.cloner_engine import headline_score
        self.assertEqual(headline_score(60.0, 80.0), (80.0, "fidelity"))
        self.assertEqual(headline_score(90.0, 80.0), (90.0, "interactive"))
        self.assertEqual(headline_score(None, 70.0), (70.0, "fidelity"))
        self.assertEqual(headline_score(70.0, None), (70.0, "interactive"))

    def test_static_delivered(self):
        from core.cloner_engine import headline_score
        self.assertEqual(headline_score(39.6, 45.3, 96.4), (96.4, "static"))
        self.assertEqual(headline_score(39.6, 45.3, None), (45.3, "fidelity"))


class SelfNavRewrite(unittest.TestCase):
    def test_rewrites(self):
        r = support.rewrite_js_self_navigation
        self.assertEqual(r("window.location.href = u;"), "(window.__cloneSelf||location).href= u;")
        self.assertEqual(r("x&&(location.href=u)"), "x&&((window.__cloneSelf||location).href=u)")
        self.assertEqual(r("location.replace(u)"), "(window.__cloneSelf||location).replace(u)")
        for keep in ("if(location.href==x)", "e.location.href=1", "top.location.href=1", "location.reload()"):
            self.assertEqual(r(keep), keep)

    def test_local_binding_untouched(self):
        r = support.rewrite_js_self_navigation
        for t in ("var location = 5; location = 3", "function f(a,location){location=1}", "(location)=>{location=1}"):
            self.assertEqual(r(t), t)

    def test_html_only_scripts(self):
        h = '<p>the location = Paris</p><script>location.href="https://x.test/"</script><script type="application/json">{"location":1}</script>'
        out = support.rewrite_html_self_navigation(h)
        self.assertIn("<p>the location = Paris</p>", out)
        self.assertIn('(window.__cloneSelf||location).href="https://x.test/"', out)
        self.assertIn('{"location":1}', out)


@unittest.skipUnless(chromium_available(), "需要 Playwright Chromium")
class SelfNavGuardBrowser(unittest.TestCase):
    def test_blocks_cross_origin_without_gesture(self):
        with sync_playwright() as p:
            br = p.chromium.launch()
            try:
                page = br.new_page()
                page.route("https://site.test/**", lambda r: r.fulfill(
                    body="<html><head>" + support.SELF_NAV_GUARD_JS + "</head><body><button id=b"
                         " onclick=\"(window.__cloneSelf||location).href='#clicked'\">b</button><script>"
                         + support.rewrite_js_self_navigation("location.href='https://sso.other.test/sync';") +
                         "</script></body></html>", content_type="text/html"))
                page.goto("https://site.test/")
                page.wait_for_timeout(300)
                self.assertEqual(page.url, "https://site.test/")
                self.assertEqual(page.evaluate("window.__cloneSelfBlocked"), 1)
                page.click("#b")   # 同源 + 用户手势: 照常
                self.assertTrue(page.url.endswith("#clicked"))
            finally:
                br.close()


class CharsetMetaFirst(unittest.TestCase):
    def test_insert_when_missing(self):
        out = support._utf8_charset("<!DOCTYPE html><html><head><title>戰</title></head>")
        self.assertTrue(out.startswith('<!DOCTYPE html><html><head><meta charset="utf-8">'))

    def test_insert_when_pushed_out(self):
        out = support._utf8_charset("<html><head><script>" + "x" * 2000 + '</script><meta charset="utf-8">')
        self.assertTrue(out.startswith('<html><head><meta charset="utf-8"><script>'))

    def test_keep_when_early(self):
        out = support._utf8_charset('<html><head><meta charset="gbk"><title>x</title>')
        self.assertEqual(out.count("charset"), 1)


if __name__ == "__main__":
    unittest.main()
