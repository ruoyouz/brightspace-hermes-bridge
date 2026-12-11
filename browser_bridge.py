"""Run inside Hermes browser_exec. Browser cookies and tokens stay out of tool output."""

import base64
import json
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

# browser_exec invokes this module with runpy from its own interpreter.
if "request_path" in globals():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from bridge_files import atomic_json
    from operations import execute, Problem
else:
    from .bridge_files import atomic_json
    from .operations import execute, Problem


def site(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.lower()}"


def is_duo(url):
    host = urlsplit(url).hostname or ""
    return urlsplit(url).scheme == "https" and any(
        host == domain or host.endswith("." + domain) for domain in ("duosecurity.com", "duofederal.com")
    )


def read_state(path):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (ValueError, OSError):
            pass
    return {}


VISIBLE = """node => Boolean(node && node.getClientRects().length && !node.disabled &&
    getComputedStyle(node).visibility !== 'hidden')"""

FIELD_STATE = r"""(([userSelector, passwordSelector]) => {
    const visible = VISIBLE;
    const first = selector => [...document.querySelectorAll(selector)].find(visible);
    const username = first(userSelector);
    const password = first(passwordSelector);
    const status = [...document.querySelectorAll('[role="alert"], .error, #loginError, #usernameError, #passwordError')]
        .filter(visible).map(node => node.innerText || '').join(' ');
    return {
        username: Boolean(username),
        password: Boolean(password),
        rejected: /invalid (?:credentials|password|username)|incorrect|login failed|authentication failed|unable to authenticate|bad credentials|locked out|not recognize/i.test(status),
    };
})(PARAMS)""".replace("VISIBLE", VISIBLE)


def login_input(user_selector, password_selector, username, password, custom, allowed):
    """Fill and submit the currently visible fields on a configured credential origin."""
    params = json.dumps([user_selector, password_selector, username, password, custom, allowed])
    return r"""(([userSelector, passwordSelector, username, password, custom, allowed]) => {
        const visible = VISIBLE;
        const first = selector => [...document.querySelectorAll(selector)].find(visible);
        const user = first(userSelector);
        const pass = first(passwordSelector);
        const field = pass || user;
        if (!field || !allowed.includes(location.origin)) return false;
        const form = field.form;
        const trusted = url => allowed.includes(new URL(url, location.href).origin);
        if ((form && !trusted(form.action)) || (user?.form && !trusted(user.form.action))) return false;
        const fill = (node, value) => {
            if (!node) return;
            node.focus();
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(node, value);
            node.dispatchEvent(new Event('input', {bubbles:true}));
            node.dispatchEvent(new Event('change', {bubbles:true}));
        };
        const controls = [...(form || document).querySelectorAll('button,input[type="submit"],[role="button"]')]
            .filter(visible);
        const label = node => (node.innerText || node.value || node.getAttribute('aria-label') || '').trim();
        const primary = /^(?:log\s*in|sign\s*in|continue|next|submit)(?:\s*[›»→])?$/i;
        const button = custom ? first(custom) : controls.find(node => primary.test(label(node))) ||
            controls.find(node => node.type === 'submit');
        if (button?.formAction && button.hasAttribute('formaction') && !trusted(button.formAction)) return false;
        if (button?.form && !trusted(button.form.action)) return false;
        if (!button && !form) return false;
        fill(user, username);
        if (pass) fill(pass, password);
        if (button) button.click();
        else form.requestSubmit();
        return true;
    })(PARAMS)""".replace("VISIBLE", VISIBLE).replace("PARAMS", params)


CONTINUE_LOGIN = r"""(([custom, allowed, stage]) => {
    const visible = VISIBLE;
    if (!allowed.includes(location.origin)) return null;
    const trusted = url => allowed.includes(new URL(url, location.href).origin);
    const text = (document.body?.innerText || '').slice(0, 18000);
    const controls = [...document.querySelectorAll('button,a,input[type=submit],[role=button]')].filter(visible);
    const name = node => (node.innerText || node.getAttribute('aria-label') || node.value || '').trim();
    const explicit = custom && [...document.querySelectorAll(custom)].find(visible);
    const decline = /stay signed in|trust this browser|remember this device|is this your device/i.test(text);
    let button = explicit;
    if (!button && decline) button = controls.find(node => /^(?:no(?:[,.].*)?|no thanks|not now|skip|don.t remember)$/i.test(name(node)));
    if (!button && !stage) {
        button = controls.find(node => /\b(?:single.sign.on|sso|institutional login|university login|school account)\b/i.test(name(node)));
        if (!button) {
            const links = controls.filter(node => node.tagName === 'A' && node.href && trusted(node.href) &&
                new URL(node.href).origin !== location.origin && /\b(?:log\s*in|sign\s*in)\b/i.test(name(node)));
            if (links.length === 1) button = links[0];
        }
    }
    if (!button && stage) button = controls.find(node => /^(?:continue|next|proceed|return to brightspace|back to brightspace)$/i.test(name(node)));
    if (!button) return null;
    if ((button.href && !trusted(button.href)) || (button.form && !trusted(button.form.action)) ||
        (button.hasAttribute('formaction') && !trusted(button.formAction))) return null;
    button.click();
    return explicit ? 'configured_control' : (decline ? 'declined_device_memory' : 'continue');
})(PARAMS)""".replace("VISIBLE", VISIBLE)


DUO_STATE = r"""(() => {
    const visible = VISIBLE;
    const text = (document.body?.innerText || '').slice(0, 18000);
    const known = [...document.querySelectorAll('#verification-code, #verificationCode, .verification-code, [class*="verification-code"], [data-testid="verification-code"]')].filter(visible);
    const nearby = text.match(/(?:enter|type|use)[\s\S]{0,70}?(?:code|number)[\s\S]{0,55}?\b(\d{3})\b/i);
    const isolated = /verification code|verified duo push|enter (?:this|the) number/i.test(text)
        ? text.match(/^\s*(\d{3})\s*$/m) : null;
    const code = known.map(node => (node.textContent || '').replace(/\s+/g, '')).find(value => /^\d{3}$/.test(value))
        || nearby?.[1] || isolated?.[1];
    if (code) return {code};
    const controls = [...document.querySelectorAll('button,a,input[type="submit"],[role="button"]')].filter(visible);
    const labels = controls.map(node => (node.innerText || node.getAttribute('aria-label') || node.value || '').trim().replace(/\s+/g, ' '));
    const choose = pattern => labels.find(label => pattern.test(label));
    const retry = /request (?:timed out|expired|denied)|authentication (?:timed out|denied)|you denied/i.test(text);
    if (retry) return {expired:true};
    const trust = /is this your device|trust this browser|remember this device/i.test(text);
    if (trust) return {advance:choose(/^(?:no(?:[,.].*)?|no thanks|not now|skip)$/i)};
    if (/successfully authenticated|authentication complete|authentication successful/i.test(text))
        return {advance:choose(/^(?:continue|proceed|return to (?:the )?application)$/i)};
    const push = choose(/^(?:send (?:me )?(?:(?:a|the) )?(?:duo )?push(?: notification)?|duo push)$/i);
    if (push) return {push};
    if (/check (?:your|the) (?:phone|device)|check for a duo push|push (?:sent|notification was sent)|approve (?:the|this) (?:request|sign.in)|request sent|waiting for (?:a )?response/i.test(text))
        return {waiting:true};
    return {options:choose(/^(?:other options|try another way)$/i)};
})()""".replace("VISIBLE", VISIBLE)


class Browser:
    def __init__(self, request, helpers):
        self.cfg = request["settings"]
        self.action = request["action"]
        self.args = request["args"]
        self.base = self.cfg["base"]
        self.data = Path(request["state"])
        self.scratch = Path(request.get("result", self.data / "result.json")).parent
        self.cookie_path = self.data / "cookies.json"
        self.flow_path = self.data / (request["session"] + ".json")
        self.flow = read_state(self.flow_path)
        self.helpers = helpers
        self.approval_reported = request.get("duo_approved", False)
        self.duo_resume_until = 0
        self.duo_activated = False
        self.token = None
        self.versions = {}
        self.user = None
        self.deadline = time.monotonic() + self.cfg["timeout"] - 7

    def cdp(self, method, **kwargs):
        return self.helpers["cdp"](method, **kwargs)

    def evaluate(self, expression, frame=None):
        if frame and frame[0] == "target":
            return self.helpers["js"](expression, target_id=frame[1])
        options = {"expression": expression, "awaitPromise": True, "returnByValue": True}
        if frame:
            world = self.cdp("Page.createIsolatedWorld", frameId=frame[1], worldName="brightspace-bridge")
            options["contextId"] = world["executionContextId"]
        result = self.cdp("Runtime.evaluate", **options)
        if result.get("exceptionDetails"):
            raise Problem("The browser could not evaluate a page request.", "browser")
        return result.get("result", {}).get("value")

    def current_url(self):
        try:
            return self.evaluate("location.href") or ""
        except Exception:
            return ""

    def navigate(self, url):
        self.helpers["goto_url" if self.current_url().startswith(("https:", "http:")) else "new_tab"](url)
        # Browser Use reports when DOM is ready. SSO redirects can still follow.
        self.helpers["wait_for_load"]()

    def site_cookies(self):
        urls = [self.base + path for path in ("/", "/d2l/home", "/d2l/api/versions/", "/d2l/lp/auth/oauth2/token", "/content/")]
        host = urlsplit(self.base).hostname
        return [
            item for item in self.cdp("Network.getCookies", urls=urls).get("cookies", [])
            if host == item["domain"].lstrip(".") or host.endswith("." + item["domain"].lstrip("."))
        ]

    def save_cookies(self):
        if self.cfg["save_cookies"]:
            atomic_json(self.cookie_path, {"cookies": self.site_cookies()})

    def restore_cookies(self):
        if not self.cfg["save_cookies"]:
            return
        field_names = {"name", "value", "path", "secure", "httpOnly", "sameSite", "expires", "partitionKey"}
        host = urlsplit(self.base).hostname
        cookies = []
        for item in read_state(self.cookie_path).get("cookies", []):
            domain = item.get("domain", "")
            if not domain or (host != domain.lstrip(".") and not host.endswith("." + domain.lstrip("."))):
                continue
            if item.get("expires", -1) > 0 and item["expires"] <= time.time():
                continue
            parameters = {key: value for key, value in item.items() if key in field_names}
            if domain.startswith("."):
                parameters["domain"] = domain
            else:
                parameters["url"] = self.base
            if parameters.get("expires", -1) < 0:
                parameters.pop("expires", None)
            cookies.append(parameters)
        if cookies:
            self.cdp("Network.setCookies", cookies=cookies)

    def open_home(self):
        if not self.current_url():
            self.helpers["new_tab"]("about:blank")
        remembered = self.flow.get("authenticated") or (self.cfg["save_cookies"] and self.cookie_path.is_file())
        self.restore_cookies()
        home = self.base + "/d2l/home"
        self.flow = {"started": time.time(), "try_login_url": remembered and self.cfg["start"] != home}
        self.navigate(home if remembered else self.cfg["start"])

    def sign_out(self):
        scope = self.args.get("scope", "this_computer")
        ended = "not_confirmed"
        try:
            if not self.current_url():
                self.helpers["new_tab"]("about:blank")
            if scope == "everywhere":
                self.restore_cookies()
                self.navigate(self.base + "/d2l/logout")
                ended = "ended" if not self.mint() else "not_confirmed"
            for item in self.site_cookies():
                parameters = {key: item[key] for key in ("name", "domain", "path", "partitionKey") if key in item}
                self.cdp("Network.deleteCookies", **parameters)
            self.navigate("about:blank")
        finally:
            self.cookie_path.unlink(missing_ok=True)
            self.flow_path.unlink(missing_ok=True)
        return {"status": "signed_out", "scope": scope, "brightspaceServerSignOut": ended} if scope == "everywhere" else {
            "status": "signed_out", "scope": scope
        }

    def mint(self):
        if site(self.current_url()) != self.base:
            return None
        return self.evaluate(r"""(async () => {
            let csrf = window.D2L?.LP?.Web?.Authentication?.Xsrf?.GetXsrfToken?.()
                || localStorage.getItem('XSRF.Token') || document.querySelector('meta[name="d2l-xsrf-token"]')?.content
                || window.D2L?.LP?.Web?.Authentication?.Xsrf?.GetToken?.();
            if (!csrf) {
                const home = await fetch('/d2l/home', {redirect:'manual', signal:AbortSignal.timeout(10000)});
                if (!home.ok) return null;
                const doc = new DOMParser().parseFromString(await home.text(), 'text/html');
                csrf = doc.querySelector('meta[name="d2l-xsrf-token"]')?.content;
            }
            if (!csrf) return null;
            const response = await fetch('/d2l/lp/auth/oauth2/token', {
                method:'POST', redirect:'manual', signal:AbortSignal.timeout(10000),
                headers:{'content-type':'application/x-www-form-urlencoded','x-csrf-token':csrf},
                body:'scope=*:*:*'
            });
            if (!response.ok) return null;
            return (await response.json().catch(() => null))?.access_token || null;
        })()""")

    def duo_frame(self, url):
        if is_duo(url):
            return True, None
        try:
            urls = self.evaluate("[...document.querySelectorAll('iframe[src]')].map(node => node.src)") or []
            duo_urls = {url for url in urls if is_duo(url)}
            nodes = [self.cdp("Page.getFrameTree")["frameTree"]]
            for node in nodes:
                nodes.extend(node.get("childFrames", []))
                frame = node["frame"]
                if is_duo(frame["url"]):
                    duo_urls.add(frame["url"])
                    target = next((target for target in self.cdp("Target.getTargets").get("targetInfos", [])
                                   if target.get("type") == "iframe" and target.get("targetId") == frame["id"]), None)
                    return True, ("target" if target else "frame", frame["id"])
            if duo_urls:
                targets = [target for target in self.cdp("Target.getTargets").get("targetInfos", [])
                           if target.get("type") == "iframe" and target.get("url") in duo_urls]
                if len(targets) == 1:
                    return True, ("target", targets[0]["targetId"])
        except Exception:
            pass
        return False, None

    def click_label(self, label, frame=None):
        return self.evaluate(r"""(wanted => {
            const visible = VISIBLE;
            const match = [...document.querySelectorAll('button,a,input[type=submit],[role=button]')].filter(visible)
                .find(node => (node.innerText || node.getAttribute('aria-label') || node.value || '').trim().replace(/\s+/g, ' ') === wanted);
            if (!match) return false;
            match.click();
            return true;
        })(LABEL)""".replace("VISIBLE", VISIBLE).replace("LABEL", json.dumps(label)), frame)

    def duo_prompt(self, frame):
        if not self.duo_activated:
            self.duo_activated = True
            # The Browser Use driver may open a named tab in the background. Duo can
            # defer its prompt while that tab is hidden, even in headless Chrome.
            try:
                tab = self.helpers["current_tab"]()
                self.cdp("Target.activateTarget", targetId=tab["targetId"])
            except Exception:
                pass
        try:
            state = self.evaluate(DUO_STATE, frame) or {}
        except Exception:
            state = {}
        if state.get("expired"):
            self.flow["restart"] = True
            raise Problem("The Duo request was denied or expired. Retry the Brightspace request for a fresh challenge.",
                          "mfa_expired")
        if state.get("advance") and self.click_label(state["advance"], frame):
            return
        if state.get("push") and self.cfg["duo_push"] and not self.flow.get("push"):
            if self.click_label(state["push"], frame):
                self.flow["push"] = True
                self.flow["duo_seen"] = time.time()
                return
        if state.get("options") and self.cfg["duo_push"] and not self.flow.get("duo_options"):
            if self.click_label(state["options"], frame):
                self.flow["duo_options"] = True
                return
        started = self.flow.setdefault("duo_seen", time.time())
        code = state.get("code")
        if self.approval_reported or self.flow.get("awaiting_approval"):
            if time.monotonic() < self.duo_resume_until:
                return
        if code:
            prompt = f"Open Duo Mobile, enter the three-digit verification code {code}, and approve the Brightspace sign-in."
        elif time.time() - started < 6:
            return
        elif state.get("waiting") or self.flow.get("push"):
            prompt = "Open Duo Mobile and tap Approve on the Brightspace sign-in request."
        elif not self.cfg["duo_push"] and state.get("push"):
            raise Problem("Duo requires the Push button to be selected. Set BRIGHTSPACE_DUO_AUTO_PUSH=true for headless sign-in.",
                          "login_configuration")
        else:
            return
        self.flow["awaiting_approval"] = True
        raise Problem(prompt, "mfa_required", prompt=prompt, code=code, retryAfterApproval=True)

    def form_step(self, url):
        username_selector = self.cfg["username_selector"] or (
            'input[autocomplete="username"],input[type="email"],input[name="username"],input[name="loginfmt"],'
            '#username,#userName,input[name="j_username"],input[name="UserName"],input[name="userid"],'
            'input[name="user"],#email,#identifierId,input[name="identifier"],input[name="login"]'
        )
        password_selector = self.cfg["password_selector"] or 'input[type="password"]'
        selectors = json.dumps([username_selector, password_selector])
        fields = self.evaluate(FIELD_STATE.replace("PARAMS", selectors)) or {}
        submitted = self.flow.setdefault("submitted", [])
        if fields.get("rejected") and submitted:
            raise Problem("The identity provider rejected the sign-in. Check the Brightspace credentials or account status.",
                          "credentials_rejected", origin=site(url))
        if fields.get("username") or fields.get("password"):
            if not all(self.cfg[key] for key in ("username", "password")):
                raise Problem("Set BRIGHTSPACE_USERNAME and BRIGHTSPACE_PASSWORD in the active Hermes profile.",
                              "login_configuration")
            fingerprint = [site(url), fields.get("username"), fields.get("password")]
            if fingerprint in submitted:
                return False
            if self.evaluate(login_input(username_selector, password_selector, self.cfg["username"], self.cfg["password"],
                                         self.cfg["submit_selector"], self.cfg["login_origins"])):
                submitted.append(fingerprint)
                return True
            return False

        control = [site(url), urlsplit(url).path]
        continued = self.flow.setdefault("continued", [])
        if control not in continued:
            params = json.dumps([self.cfg["login_button_selector"], self.cfg["login_origins"], bool(submitted)])
            if self.evaluate(CONTINUE_LOGIN.replace("PARAMS", params)):
                continued.append(control)
                return True
        return False

    def authenticate(self, refresh=False):
        # Reuse the same named browser until Duo completes, including across chat turns.
        url = self.current_url()
        if refresh or not url.startswith(("https:", "http:")) or not self.flow or self.flow.get("restart") or (
            self.flow.get("authenticated") and site(url) != self.base
        ):
            self.open_home()
        end = min(time.monotonic() + 75, self.deadline)
        self.duo_resume_until = time.monotonic() + 9 if (
            self.approval_reported or self.flow.get("awaiting_approval")
        ) else 0
        last_url, last_probe = "", 0
        unsupported_since = None
        try:
            while time.monotonic() < end:
                url = self.current_url()
                current_site = site(url)
                if url != last_url:
                    last_url = url
                    last_probe = 0
                    unsupported_since = None
                if time.monotonic() - last_probe >= 2 and current_site == self.base:
                    last_probe = time.monotonic()
                    self.token = self.mint()
                    if self.token:
                        self.save_cookies()
                        self.flow = {"authenticated": True}
                        return
                    if (self.flow.pop("try_login_url", False) or self.flow.pop("authenticated", False)) and (
                        urlsplit(url).path != urlsplit(self.cfg["start"]).path
                    ):
                        self.flow = {"started": time.time()}
                        self.navigate(self.cfg["start"])
                        continue
                duo, frame = self.duo_frame(url)
                if duo:
                    self.duo_prompt(frame)
                elif current_site in self.cfg["login_origins"]:
                    if self.form_step(url):
                        last_probe = 0
                        unsupported_since = None
                elif url.startswith(("https:", "http:")):
                    unsupported_since = unsupported_since or time.monotonic()
                    if time.monotonic() - unsupported_since > 5:
                        raise Problem(f"Sign-in reached {current_site}. Set BRIGHTSPACE_LOGIN_ORIGINS to include the "
                                      "trusted identity provider for this tenant.", "untrusted_login_origin", origin=current_site)
                time.sleep(0.8)
            origin = site(self.current_url())
            if self.flow.get("duo_seen"):
                message = "Duo loaded, but the browser did not find an actionable Push control or approval request."
                kind = "duo_step_unrecognized"
            elif self.flow.get("submitted"):
                message = "The identity provider did not advance after the configured credentials were submitted."
                kind = "login_stalled"
            else:
                message = "No supported sign-in form or continuation control appeared. Check BRIGHTSPACE_LOGIN_URL and the optional selectors."
                kind = "login_step_unrecognized"
            self.flow["restart"] = True
            raise Problem(message, kind, origin=origin)
        finally:
            atomic_json(self.flow_path, self.flow)

    def download_chunks(self, key, limit):
        read_chunk = r"""(async ({key, count, timeout}) => {
            const entry = globalThis[key];
            if (!entry) return {missing:true};
            const timer = setTimeout(() => entry.controller.abort(), timeout);
            try {
                const bytes = new Uint8Array(count);
                let offset = 0;
                while (offset < count && entry.reader && !entry.done) {
                    if (!entry.pending?.length) {
                        const {done, value} = await entry.reader.read();
                        entry.done = done;
                        entry.pending = value;
                        if (done) break;
                    }
                    const length = Math.min(count - offset, entry.pending.length);
                    bytes.set(entry.pending.subarray(0, length), offset);
                    entry.pending = entry.pending.subarray(length);
                    offset += length;
                }
                const done = !entry.reader || entry.done;
                if (offset === 0) return {done, data:''};
                const data = await new Promise((resolve, reject) => {
                    const encoder = new FileReader();
                    encoder.onload = () => resolve(encoder.result.split(',')[1]);
                    encoder.onerror = reject;
                    encoder.readAsDataURL(new Blob([bytes.subarray(0, offset)]));
                });
                return {done, data};
            } catch (error) {
                if (entry.controller.signal.aborted) return {timeout:true};
                return {missing:true};
            } finally {
                clearTimeout(timer);
            }
        })(PARAMETERS)"""
        target = self.scratch / key
        total = 0
        complete = False
        try:
            with target.open("xb") as stream:
                while True:
                    remaining = int((self.deadline - time.monotonic()) * 1000)
                    if remaining <= 0:
                        raise Problem("The file transfer reached its browser time budget.", "timeout")
                    count = min(1024**2, limit - total + 1) if limit is not None else 1024**2
                    params = {"key": key, "count": count, "timeout": min(20000, remaining)}
                    chunk = self.evaluate(read_chunk.replace("PARAMETERS", json.dumps(params)))
                    if chunk.get("timeout"):
                        raise Problem("Brightspace stopped sending file data.", "timeout")
                    if chunk.get("missing") or not (chunk.get("done") or chunk.get("data")):
                        raise Problem("The Brightspace file transfer was interrupted.", "unreadable")
                    data = base64.b64decode(chunk["data"], validate=True)
                    total += len(data)
                    if limit is not None and total > limit:
                        raise Problem("The file exceeds the configured download size limit.", "too_large", status=413)
                    stream.write(data)
                    if chunk.get("done"):
                        break
            complete = True
            return target
        finally:
            if not complete:
                target.unlink(missing_ok=True)
            try:
                self.evaluate(
                    f"(key => {{globalThis[key]?.controller.abort(); delete globalThis[key];}})({json.dumps(key)})"
                )
            except Exception:
                pass  # Closing the tab also drops its reader.

    def fetch(self, path, mode="json", limit=None, bearer=True, retry=True):
        if not path.startswith("/") or path.startswith("//"):
            raise Problem("Brightspace returned an invalid request path.", "invalid_input")
        if time.monotonic() >= self.deadline:
            raise Problem("The Brightspace request reached its browser time budget.", "timeout")
        if site(self.current_url()) != self.base:
            raise Problem("The Brightspace browser page changed. Retry in this conversation.", "browser")
        limits = [value for value in (limit, self.cfg.get("max_file")) if value is not None]
        effective_limit = min(limits) if limits else None
        download_key = "brightspace-download-" + uuid.uuid4().hex if mode == "file" else None
        parameters = json.dumps({
            "path": path, "token": self.token if bearer and path.startswith("/d2l/api/") else None,
            "key": download_key, "limit": effective_limit,
        })
        reply = self.evaluate(r"""(async ({path, token, key, limit}) => {
            const headers = token ? {Authorization: 'Bearer ' + token} : {};
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), 20000);
            try {
                const response = await fetch(path, {headers, mode:'same-origin', signal:controller.signal});
                if (!response.ok) return {status:response.status};
                if (!key) {
                    try { return {data:await response.json()}; }
                    catch { return {status:415}; }
                }
                const length = Number(response.headers.get('content-length'));
                if (limit !== null && length > limit && !response.headers.has('content-encoding')) {
                    controller.abort();
                    return {status:413};
                }
                globalThis[key] = {controller, reader:response.body?.getReader()};
                return {mime:response.headers.get('content-type'), disposition:response.headers.get('content-disposition')};
            } catch (error) {
                if (controller.signal.aborted) return {timeout:true};
                throw error;
            } finally {
                clearTimeout(timer);
            }
        })(PARAMETERS)""".replace("PARAMETERS", parameters))
        if reply.get("timeout"):
            raise Problem("Brightspace did not respond within the request time budget.", "timeout")
        if "status" in reply:
            status = reply["status"]
            if status == 401 and retry and self.token:
                self.token = None
                self.authenticate(refresh=True)
                return self.fetch(path, mode, limit, bearer, retry=False)
            if status == 413 and effective_limit is not None:
                raise Problem("The file exceeds the configured download size limit.", "too_large", status=status)
            kind = {401: "session_expired", 403: "permission", 404: "not_found", 413: "too_large",
                    415: "unreadable", 429: "rate_limited"}.get(status, "request_failed")
            raise Problem(f"Brightspace returned HTTP {status} for {path.split('?')[0]}.", kind, status=status)
        if download_key is None:
            return reply["data"]
        return self.download_chunks(download_key, effective_limit), reply.get("mime") or "", reply.get("disposition") or ""

    def api(self, product, path, **kwargs):
        if not self.versions:
            versions = self.fetch("/d2l/api/versions/", bearer=False)
            self.versions = {}
            for item in versions:
                key = item.get("ProductCode")
                candidate = item.get("LatestVersion")
                supported = [value for value in item.get("SupportedVersions") or []
                             if isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+)+", value)]
                if isinstance(candidate, str) and re.fullmatch(r"\d+(?:\.\d+)+", candidate):
                    supported.append(candidate)
                if key in {"lp", "le"} and supported:
                    self.versions[key] = max(supported, key=lambda value: tuple(map(int, value.split("."))))
        if product not in self.versions:
            raise Problem(f"The tenant did not publish a supported {product.upper()} API version.", "unsupported")
        return self.fetch(f"/d2l/api/{product}/{self.versions[product]}{path}", **kwargs)

    def public_data(self, url, program, parameters):
        self.navigate(url)
        if site(self.current_url()) != site(url):
            raise Problem("The provider redirected to another site.", "unavailable")
        value = self.evaluate(f"({program})({json.dumps(parameters)})")
        if not isinstance(value, dict):
            raise Problem("The provider returned an unreadable response.", "unavailable")
        return value

    def whoami(self):
        if self.user is None:
            self.user = self.api("lp", "/users/whoami")
        return self.user


def main(request, helpers):
    browser_client = Browser(request, helpers)
    action = request["action"]
    if action == "sign_out":
        return browser_client.sign_out()
    if not (action == "get_video_transcript" and request["args"].get("videoUrl") and
            site(request["args"]["videoUrl"]) != browser_client.base):
        browser_client.authenticate()
    if action == "sign_in":
        return {"status": "signed_in", "user": browser_client.whoami(),
                "saveCookies": browser_client.cfg["save_cookies"]}
    return execute(browser_client, action, request["args"])


if "request_path" in globals():
    request_file = Path(request_path)
    payload = json.loads(request_file.read_text())
    request_file.unlink()
    try:
        outcome = main(payload, browser)
    except Problem as failure:
        outcome = failure.result
    except Exception as failure:
        # Exception text can include evaluated code, credentials or HTTP headers.
        outcome = {"error": "The browser or Brightspace returned an unexpected response.",
                   "kind": "browser", "detail": type(failure).__name__}
    atomic_json(Path(payload["result"]), outcome)
