import json
import os
import re
import smtplib
import ssl
import subprocess
import sys
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


BASE_URL = "https://mmuu.ai"
HOME_URL = f"{BASE_URL}/"
API_URL = f"{BASE_URL}/health/version"
MISSING_URL = f"{API_URL}/missing-uptime-probe-1124"
STATE_MARKER = "<!-- mmuu-uptime-probe:v1 -->"
FAILURE_THRESHOLD = 2


def targets_for(mode):
    if mode == "live":
        return "live", {"web": HOME_URL, "api": API_URL}
    if mode == "test-failure":
        return "acceptance", {"api": MISSING_URL}
    if mode == "test-recovery":
        return "acceptance", {"api": API_URL}
    raise RuntimeError("Unknown uptime probe mode")


def check_once(url, expect_release):
    options = ["--max-filesize", "65536"] if expect_release else ["--output", os.devnull]
    response = subprocess.run(
        ["curl", "--disable", "--silent", "--max-time", "20", "--write-out", "\n%{http_code}", *options, url],
        capture_output=True, check=False,
    )
    if response.returncode:
        return f"curl exit {response.returncode}"
    body, _, code = response.stdout.rpartition(b"\n")
    if not re.fullmatch(rb"2[0-9]{2}", code):
        return f"HTTP {int(code)}" if code.isdigit() else "missing HTTP status"
    if expect_release:
        try:
            payload = json.loads(body)
        except ValueError:
            return "invalid version JSON"
        if not isinstance(payload, dict) or payload.get("status") != "available":
            return "missing available version status"
        commit = payload.get("deployedCommit")
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            return "invalid deployed commit"
    return None


def check_with_retry(name, url):
    for attempt in (1, 2):
        failure = check_once(url, expect_release=name == "api")
        print(f"{name} attempt {attempt}: {failure or 'OK'}", flush=True)
        if failure is None:
            break
    return failure


class IssueState:
    def __init__(self, url, token):
        self.url = url
        self.token = token

    def request(self, body=None):
        request = Request(
            self.url,
            method="GET" if body is None else "PATCH",
            data=None if body is None else json.dumps({"body": body}).encode(),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=15) as response:
                return json.load(response)
        except HTTPError as error:
            raise RuntimeError(f"State issue API returned HTTP {error.code}") from None
        except (URLError, OSError, ValueError):
            raise RuntimeError("State issue API request failed") from None

    def load(self):
        issue = self.request()
        body = (issue.get("body") or "").strip()
        if "pull_request" in issue or not (body == STATE_MARKER or body.startswith(f"{STATE_MARKER}\n")):
            raise RuntimeError("State issue is missing the uptime probe marker")
        raw = body.removeprefix(STATE_MARKER).strip()
        try:
            state = json.loads(raw) if raw else {}
        except ValueError:
            raise RuntimeError("State issue contains invalid JSON") from None
        if not isinstance(state, dict) or any(
            not isinstance(entry, dict) or type(entry.get("failures")) is not int
            or not 0 <= entry["failures"] <= FAILURE_THRESHOLD or type(entry.get("notified")) is not bool
            for entry in state.values()
        ):
            raise RuntimeError("State issue contains invalid probe state")
        return state

    def save(self, state):
        self.request(f"{STATE_MARKER}\n{json.dumps(state, sort_keys=True, indent=2)}" if state else STATE_MARKER)


def notify(scope, name, url, failure):
    message = EmailMessage()
    prefix = "[MMUU 外部巡检测试]" if scope == "acceptance" else "[MMUU 外部巡检]"
    message["Subject"] = f"{prefix} {'异常' if failure else '已恢复'}：{name}"
    try:
        message["From"] = os.environ["SMTP_SENDER_EMAIL"]
        message["To"] = os.environ["OPERATIONS_ALERT_EMAIL"]
        host = os.environ["SMTP_HOST"]
        port = int(os.environ.get("SMTP_PORT") or "465")
        tls = ssl.create_default_context()
        run_url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        message.set_content(f"检查地址：{url}\n结果：{failure or '正常'}\n运行记录：{run_url}\n")
        client = smtplib.SMTP_SSL(host, port, timeout=15, context=tls) if port == 465 else smtplib.SMTP(host, port, timeout=15)
        with client:
            if port != 465:
                client.starttls(context=tls)
            client.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
            client.send_message(message)
    except (KeyError, ValueError, OSError, smtplib.SMTPException):
        raise RuntimeError("SMTP notification failed; check the configured sender, recipient and credentials") from None


def run(mode, store):
    scope, targets = targets_for(mode)
    before = store.load()
    state = before.copy()
    pending = []
    for name, url in targets.items():
        key = f"{scope}:{name}"
        previous = before.get(key, {"failures": 0, "notified": False})
        failure = check_with_retry(name, url)
        notified = previous["notified"]
        failures = min(previous["failures"] + 1, FAILURE_THRESHOLD) if failure else 0
        if failures or notified:
            state[key] = {"failures": failures, "notified": notified}
        else:
            state.pop(key, None)
        if (failures == FAILURE_THRESHOLD and not notified) or (not failures and notified):
            pending.append((key, name, url, failure))
    if state != before:
        store.save(state)
    for key, name, url, failure in pending:
        notify(scope, name, url, failure)
        if failure:
            state[key]["notified"] = True
        else:
            del state[key]
        store.save(state)
        print(f"{name}: {'alert' if failure else 'recovery'} accepted by SMTP", flush=True)


def main():
    issue = os.environ.get("STATE_ISSUE", "")
    if not re.fullmatch(r"[1-9][0-9]*", issue):
        raise RuntimeError("Set UPTIME_PROBE_STATE_ISSUE to the dedicated issue number")
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/issues/{issue}"
    run(os.environ.get("PROBE_MODE", "live"), IssueState(url, os.environ["GITHUB_TOKEN"]))


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(str(error))
