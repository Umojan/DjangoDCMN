#!/usr/bin/env python3
"""After a deploy: does the server ignore a client address that the caller forged? Python 3.7+, standard library.

    python3 scripts/check_client_ip.py https://api.dcmobilenotary.net

From the repository root. If it says CERTIFICATE_VERIFY_FAILED, this Python has no certificate list: use
/usr/bin/python3 (macOS), or run "Install Certificates.command" of that Python once. Never switch the check off.

A person runs it once after the deploy (INVOICES-OWNER-CHECKLIST.md, step A); never a test or an agent. It tries to sign
in to /admin/ 11 times with a made-up name (`zz-ipcheck-<random>`) and a wrong password. Each try sends another forged
X-Real-IP and X-Forwarded-For (198.51.100.N, a documentation range). The login limit (billing/security.py) refuses a
name after 10 failures from one address, so:

    PASS  the 11th try answers "Too many failed logins": the server counted all tries for one address, the one
          Railway saw. The forged headers were ignored.
    FAIL  the 11th try is a normal login error: the server took a forged header as the address, so the quote
          throttles and the login limit per address can be dodged. (Or the login limit counts nothing: Railway logs
          with `billing_login_limit_unavailable` or `billing_login_failure_not_counted`.) Tell the developer; do not
          switch invoices on.

No user has the made-up name, so nobody is locked out; its counter ends by itself after 10 minutes. The 10 counted
failures also count toward the 50 per address in 10 minutes, so run it at most twice in 10 minutes from one office.

--simulate-edge is for a local runserver, where no edge sets X-Real-IP: it sends one fixed X-Real-IP, as Railway's edge
would, and forges X-Forwarded-For only. Without it a local run answers FAIL, which is right there.
"""

from __future__ import annotations   # the annotations below on the macOS system Python 3.9

import argparse
import http.cookiejar
import re
import secrets
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

MAX_FAILURES = 10   # billing.security.MAX_FAILURES: one user name from one address in 10 minutes
LIMITED = 'Too many failed logins'
TOKEN = re.compile(r'name="csrfmiddlewaretoken" value="([^"]+)"')


class Unreachable(Exception):
    pass


def fetch(opener, url: str, data: dict | None = None, headers: dict | None = None) -> tuple[int, str]:
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    request = urllib.request.Request(url, data=body, headers=headers or {})
    try:
        with opener.open(request, timeout=20) as response:
            return response.status, response.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as error:   # first: it is also a URLError
        return error.code, error.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, OSError) as error:   # DNS, TLS, refused, timeout
        raise Unreachable(f'could not reach {url}: {getattr(error, "reason", error)}') from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('base', help='the API origin, e.g. https://api.dcmobilenotary.net')
    parser.add_argument('--simulate-edge', action='store_true', help='local runs only, see the top of this file')
    args = parser.parse_args()

    base = args.base.rstrip('/')
    parts = urllib.parse.urlsplit(base)
    local = parts.hostname in ('127.0.0.1', 'localhost', '::1')
    if parts.scheme != 'https' and not (parts.scheme == 'http' and local):
        print('Use the https:// address (http:// only for a local runserver).')
        return 2
    if args.simulate_edge and not local:
        print('--simulate-edge is for a local runserver only.')
        return 2

    login = base + '/admin/login/'
    handlers = [urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())]
    try:   # certifi's list, where installed (the project's venv): a python.org build may have none of its own
        import certifi
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())))
    except ImportError:
        pass
    opener = urllib.request.build_opener(*handlers)
    status, page = fetch(opener, login)
    token = TOKEN.search(page)
    if status != 200 or not token:
        print(f'ERROR: {login} answered {status} without a login form.')
        return 2

    name = f'zz-ipcheck-{secrets.token_hex(4)}'
    print(f'Made-up name: {name}. {MAX_FAILURES + 1} wrong passwords, each with another forged address.')
    for number in range(1, MAX_FAILURES + 2):
        forged = f'198.51.100.{number}'
        headers = {'Referer': login, 'Origin': base, 'X-Forwarded-For': forged,
                   'X-Real-IP': '203.0.113.9' if args.simulate_edge else forged}
        status, page = fetch(opener, login, {'csrfmiddlewaretoken': token.group(1), 'username': name,
                                             'password': secrets.token_hex(8), 'next': '/admin/'}, headers)
        limited = LIMITED in page
        print(f'  try {number:2}: HTTP {status}{"  limited" if limited else ""}')
        if status == 403 and 'CSRF' in page:
            print('ERROR: the server refused the CSRF check. Is the address right (https, no path)?')
            return 2
        if status != 200:
            print(f'ERROR: unexpected HTTP {status}.')
            return 2
        if limited and number <= MAX_FAILURES:
            print('ERROR: limited too early: this address or this name already has failures. Wait 10 minutes.')
            return 2
        token = TOKEN.search(page) or token

    if limited:
        print('PASS: the forged headers were ignored. The server counts the address Railway saw.')
        return 0
    print('FAIL: the 11th try was not limited: the server took a forged header as the client address '
          '(or the login limit counts nothing: see the top of this file).')
    return 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Unreachable as error:
        print(f'ERROR: {error}')
        if 'CERTIFICATE_VERIFY_FAILED' in str(error):
            print('This Python has no certificate list: see the top of this file.')
        sys.exit(2)
