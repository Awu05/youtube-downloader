"""Run the join automation script against small stand-in Zoom pages in a real browser."""
import json
import unittest

from ytrec.zoom_browser import JOIN_STEP

try:
    from playwright.sync_api import Error as PlaywrightError, sync_playwright
except ImportError:
    sync_playwright = None

PAGES = {
    "https://zoom.us/signin": "<h1>Sign In</h1><input type=email placeholder='Email Address'>",
    "https://team.zoom.us/wc/join/123": "<p>This meeting is for authorized attendees only</p>",
    "https://team.zoom.us/wc/join/124": "<p>Please wait, the meeting host will let you in soon.</p>",
    "https://team.zoom.us/wc/join/125": "<a href=/signin>Sign in to join</a><label for=n>Your Name</label>"
                                        "<input id=n><button>Join</button>",
    "https://team.zoom.us/wc/126": "<h1>Board meeting - authorized attendees only</h1>"
                                   "<button>Leave</button><button>Mute</button>",
    "https://accounts.google.com/signin": "<button onclick='window.clicked = true'>Join</button>",
}


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class JoinStepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = None
        for options in ({}, {"channel": "msedge"}, {"channel": "chrome"}):
            try:
                cls.browser = cls.playwright.chromium.launch(headless=True, **options)
                break
            except PlaywrightError:
                continue
        if cls.browser is None:
            cls.playwright.stop()
            raise unittest.SkipTest("No Chromium-based browser is available")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def step(self, url):
        page = self.browser.new_page()
        self.addCleanup(page.close)
        page.route("**/*", lambda route: route.fulfill(
            content_type="text/html", body=f"<body>{PAGES[route.request.url.rstrip('/')]}</body>"))
        page.goto(url)
        result = page.evaluate(f"({JOIN_STEP})({json.dumps({'name': 'Recorder', 'passcode': ''})})")
        return result, page

    def test_zoom_sign_in_pages_are_reported(self):
        self.assertEqual("signin", self.step("https://zoom.us/signin")[0])
        self.assertEqual("signin", self.step("https://team.zoom.us/wc/join/123")[0])

    def test_a_joined_meeting_with_sign_in_words_in_its_title_still_counts_as_joined(self):
        self.assertEqual("joined", self.step("https://team.zoom.us/wc/126")[0])

    def test_an_optional_sign_in_link_does_not_stop_a_guest_join(self):
        self.assertEqual("joining", self.step("https://team.zoom.us/wc/join/125")[0])
        self.assertEqual("waiting", self.step("https://team.zoom.us/wc/join/124")[0])

    def test_nothing_is_clicked_on_a_single_sign_on_page(self):
        result, page = self.step("https://accounts.google.com/signin")
        self.assertEqual("manual", result)
        self.assertFalse(page.evaluate("Boolean(window.clicked)"))
