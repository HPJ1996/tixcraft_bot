"""Playwright implementation of the browser calls used by chrome_tixcraft."""

import json
from collections import deque
from itertools import groupby

from selenium.common.exceptions import (
    InvalidSelectorException, JavascriptException, NoAlertPresentException,
    NoSuchElementException, NoSuchFrameException, NoSuchWindowException,
    TimeoutException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys


_KEYS = {Keys.ENTER: "Enter", Keys.CONTROL: "Control", Keys.COMMAND: "Meta"}


def _send_keys(keyboard, *values):
    for value in values:
        for special, chars in groupby(str(value), lambda char: char in _KEYS):
            if special:
                for char in chars:
                    keyboard.press(_KEYS[char])
            else:
                keyboard.type("".join(chars))


class _SearchContext:
    @staticmethod
    def _selector(by, value):
        if by == By.XPATH:
            return f"xpath={value}"
        if by in (By.CSS_SELECTOR, By.TAG_NAME):
            return value
        raise InvalidSelectorException(f"Unsupported locator strategy: {by}")

    def find_elements(self, by, value):
        handles = self._root.query_selector_all(self._selector(by, value))
        return [_Element(handle, self._page) for handle in handles]

    def find_element(self, by, value):
        handle = self._root.query_selector(self._selector(by, value))
        if handle is None:
            raise NoSuchElementException(f"No element matching {value!r}")
        return _Element(handle, self._page)


class _Element(_SearchContext):
    def __init__(self, handle, page):
        self._root = handle
        self._page = page

    @property
    def text(self):
        if self.tag_name == "option":
            return self._root.evaluate("(option) => option.text")
        if not self.is_displayed():
            return ""
        return self._root.inner_text().strip()

    @property
    def tag_name(self):
        return self._root.evaluate("(element) => element.localName")

    def get_dom_attribute(self, name):
        return self._root.get_attribute(name)

    def get_attribute(self, name):
        return self._root.evaluate("""(element, name) => {
            const value = element[name];
            if (typeof value === 'boolean') return String(value);
            if (typeof value === 'string' || typeof value === 'number') return String(value);
            return element.getAttribute(name);
        }""", name)

    def value_of_css_property(self, name):
        return self._root.evaluate("(element, name) => getComputedStyle(element).getPropertyValue(name)", name)

    def is_enabled(self):
        return self._root.is_enabled()

    def is_displayed(self):
        return self._root.is_visible()

    def is_selected(self):
        return self._root.evaluate("(element) => Boolean(element.selected || element.checked)")

    def click(self):
        if self.tag_name == "option":
            select = self._root.query_selector("xpath=ancestor::select[1]")
            if select is None:
                raise NoSuchElementException("Option has no parent select")
            try:
                select.select_option(element=self._root)
            finally:
                select.dispose()
        else:
            self._root.click()

    def clear(self):
        self._root.fill("")

    def send_keys(self, *values):
        self._root.focus()
        _send_keys(self._page.keyboard, *values)


class _SwitchTo:
    def __init__(self, driver):
        self._driver = driver

    def window(self, handle):
        if handle not in self._driver.window_handles:
            raise NoSuchWindowException()
        self._driver._page = handle
        self.default_content()
        handle.bring_to_front()
        if self._driver._network_commands:
            self._driver._cdp_session()

    def frame(self, element):
        frame = element._root.content_frame()
        if frame is None:
            raise NoSuchFrameException()
        self._driver._frame = frame

    def default_content(self):
        self._driver._frame = None

    @property
    def alert(self):
        raise NoAlertPresentException()


class _ActionChains:
    def __init__(self, keyboard):
        self._keyboard = keyboard
        self._actions = []

    def move_to_element(self, element):
        self._actions.append(element._root.hover)

    def click(self, element):
        self._actions.append(element.click)

    def key_down(self, key):
        self._actions.append(lambda: self._keyboard.down(_KEYS[key]))

    def key_up(self, key):
        self._actions.append(lambda: self._keyboard.up(_KEYS[key]))

    def send_keys(self, *values):
        if len(values) == 1 and len(values[0]) == 1 and values[0].isascii():
            self._actions.append(lambda: self._keyboard.press(values[0]))
        else:
            self._actions.append(lambda: _send_keys(self._keyboard, *values))

    def perform(self):
        actions, self._actions = self._actions, []
        for action in actions:
            action()


class PlaywrightDriver(_SearchContext):
    def __init__(self, *, headless, proxy="", performance_log=False, channel=None, executable_path=None):
        from playwright.sync_api import sync_playwright

        options = {"headless": headless}
        if channel:
            options["channel"] = channel
        if executable_path:
            options["executable_path"] = executable_path
        if proxy:
            options["proxy"] = {"server": proxy}
        self._playwright = sync_playwright().start()
        self._browser = None
        self._frame = None
        self._script_timeout = 30_000
        self._sessions = {}
        self._network_commands = {}
        self._capture_performance_log = performance_log
        self._performance_log = deque(maxlen=2048)
        self.switch_to = _SwitchTo(self)
        try:
            self._browser = self._playwright.chromium.launch(**options)
            self._context = self._browser.new_context(locale="zh-TW", no_viewport=True)
            if not headless:
                # Keep native dialogs open so the person using Chromium can respond.
                # Page operations resume after the browser user closes the dialog.
                self._context.on("dialog", lambda _dialog: None)
            self._context.set_default_timeout(1500)
            self._context.set_default_navigation_timeout(30_000)
            self._page = self._context.new_page()
        except Exception:
            self.quit()
            raise

    @property
    def _root(self):
        return self._frame or self._page

    @property
    def current_url(self):
        # A protocol call also lets the synchronous client receive window events.
        if self._page.is_closed():
            raise NoSuchWindowException()
        try:
            return self._page.evaluate("location.href")
        except Exception as exc:
            if self._page.is_closed() or not self._browser.is_connected():
                raise NoSuchWindowException() from exc
            return self._page.url

    @property
    def title(self):
        return self._page.title()

    @property
    def page_source(self):
        return self._root.content()

    @property
    def window_handles(self):
        return self._context.pages

    def get(self, url):
        self.switch_to.default_content()
        self._page.goto(url, wait_until="domcontentloaded")

    def refresh(self):
        self.switch_to.default_content()
        self._page.reload(wait_until="domcontentloaded")

    def back(self):
        self.switch_to.default_content()
        self._page.go_back(wait_until="domcontentloaded")

    def close(self):
        self._page.close()
        self._sessions.pop(self._page, None)
        if not self.window_handles:
            self.quit()

    def quit(self):
        if self._playwright is None:
            return
        try:
            if self._browser is not None:
                self._browser.close()
        finally:
            self._playwright.stop()
            self._playwright = None

    def _cdp_session(self):
        if self._page not in self._sessions:
            session = self._context.new_cdp_session(self._page)
            self._sessions[self._page] = session
            if self._capture_performance_log:
                session.on("Network.requestWillBeSent", self._record_request)
            for method, params in self._network_commands.items():
                session.send(method, params)
        return self._sessions[self._page]

    def _record_request(self, params):
        message = {"method": "Network.requestWillBeSent", "params": params}
        self._performance_log.append({"message": json.dumps({"message": message})})

    def execute_cdp_cmd(self, method, params):
        result = self._cdp_session().send(method, params)
        if method.startswith("Network."):
            self._network_commands[method] = params
        return result

    def get_log(self, log_type):
        if log_type != "performance":
            return []
        logs = list(self._performance_log)
        self._performance_log.clear()
        return logs

    def set_window_size(self, width, height):
        self._set_window_bounds({"width": width, "height": height})

    def set_window_position(self, x, y):
        self._set_window_bounds({"left": x, "top": y})

    def _set_window_bounds(self, bounds):
        window_id = self.execute_cdp_cmd("Browser.getWindowForTarget", {})["windowId"]
        self.execute_cdp_cmd("Browser.setWindowBounds", {"windowId": window_id, "bounds": bounds})

    def get_cookies(self):
        return self._context.cookies(self._page.url)

    def delete_cookie(self, name):
        for cookie in self.get_cookies():
            if cookie["name"] == name:
                self._context.clear_cookies(name=name, domain=cookie["domain"], path=cookie["path"])

    def add_cookie(self, cookie):
        cookie = dict(cookie)
        if "expiry" in cookie:
            cookie["expires"] = cookie.pop("expiry")
        if not cookie.get("domain"):
            cookie["url"] = self._page.url
        else:
            cookie.setdefault("path", "/")
        self._context.add_cookies([cookie])

    def execute_script(self, script, *args):
        return self._evaluate(f"args => (function() {{\n{script}\n}}).apply(null, args)", args)

    def set_script_timeout(self, seconds):
        self._script_timeout = seconds * 1000

    def execute_async_script(self, script, *args):
        expression = f"""([args, timeout]) => new Promise((resolve, reject) => {{
            const timer = setTimeout(() => reject(new Error('WebDriver script timed out')), timeout);
            try {{
                (function() {{\n{script}\n}}).apply(null, [...args, result => {{
                    clearTimeout(timer);
                    resolve(result);
                }}]);
            }} catch (error) {{
                clearTimeout(timer);
                reject(error);
            }}
        }})"""
        return self._evaluate(expression, [self._script_arguments(args), self._script_timeout])

    @staticmethod
    def _script_arguments(args):
        return [arg._root if isinstance(arg, _Element) else arg for arg in args]

    def _evaluate(self, expression, args):
        from playwright.sync_api import Error

        try:
            return self._root.evaluate(expression, self._script_arguments(args))
        except Error as exc:
            if "WebDriver script timed out" in str(exc):
                raise TimeoutException(str(exc)) from exc
            raise JavascriptException(str(exc)) from exc

    def action_chains(self):
        return _ActionChains(self._page.keyboard)
