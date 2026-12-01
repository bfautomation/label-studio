"""Harness only: record every name the app's Python code looks up through the socket module, so smoke.sh can spot
unexpected lookups.

Python loads this file automatically because the harness puts its folder on PYTHONPATH; the image is unchanged.
Connections made by IP address and names resolved outside Python, such as by the database driver's C library, are not
seen.
"""

import ipaddress
import sys
from typing import Any

LOG = '/tmp/outbound-lookups.log'
# events whose first argument is the name or address looked up; getnameinfo's is a (host, port) address
LOOKUP_EVENTS = {'socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo'}
# events whose second argument is a socket address; a name in it is looked up without a lookup event
ADDRESS_EVENTS = {'socket.bind', 'socket.connect', 'socket.sendmsg', 'socket.sendto'}


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _looked_up_name(event: str, args: tuple[Any, ...]) -> str | None:
    if event in LOOKUP_EVENTS:
        host = args[0][0] if event == 'socket.getnameinfo' else args[0]
    elif event in ADDRESS_EVENTS and isinstance(args[1], tuple):
        # Unix sockets have a path instead of a (host, port) address
        host = args[1][0]
    else:
        return None
    if isinstance(host, bytes):
        host = host.decode('ascii', 'replace')
    # getaddrinfo(None, port) looks up no name
    if not isinstance(host, str) or not host:
        return None
    # a socket given an IP address needs no lookup
    if event in ADDRESS_EVENTS and _is_ip_address(host):
        return None
    return host


def _record_lookup(event: str, args: tuple[Any, ...]) -> None:
    # an error raised here would fail the app's own call; a lookup left unrecorded is caught by smoke.sh instead,
    # which requires lookups it knows the app makes
    try:
        name = _looked_up_name(event, args)
        if name is not None:
            with open(LOG, 'a') as log:
                log.write(f'{name}\n')
    except Exception:  # noqa: BLE001
        pass


sys.addaudithook(_record_lookup)
