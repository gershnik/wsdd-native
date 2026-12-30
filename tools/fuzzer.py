#!/usr/bin/env python3

# Written by Sonnet 4.6, and Opus 5.5

"""
wsdd-native fuzzer
==================
Black-box fuzzer for wsdd-native targeting both attack surfaces:
  - HTTP/TCP on port 5357  (WS-Transfer Get / SOAP)
  - UDP on port 3702       (WS-Discovery Probe / Resolve)

HTTP requests are generated at random from the HTTP grammar: the request line,
header names, separators and whitespace, Content-Length and Content-Type forms,
charsets and body encodings, Connection tokens, plus deliberate syntax errors.
For each generated request a model built from RFC 9110/9112 and RFC 7303 (and
wsddn's own documented choices, listed in RequestModel) computes which answers
are acceptable. Where the RFCs let a server choose, every allowed answer is
accepted.

UDP datagrams are generated the same way from WS-Discovery, SOAP 1.2,
WS-Addressing and XML: Probe, Resolve and messages that get no answer (Hello,
Bye, matches from other devices, other actions), with random prefixes and
namespace declarations, header order, extension headers with mustUnderstand and
roles, DTDs, Types and Scopes contents, endpoint references, character references,
CDATA, comments, XML declarations, encodings and BOMs, plus deliberate SOAP and
XML errors. UdpModel decides whether each must be answered, may be, or must be
ignored, and answers are checked to be the right ProbeMatches or ResolveMatches.

Every HTTP response is checked: status, Connection header and whether the
connection is then closed or kept open, Content-Length, and for a 200 a
well-formed GetResponse that relates to the request.

After every round (or every --check-every rounds) a health check sends a valid
Get over HTTP and a valid unicast Probe over UDP and checks both answers, so a
server that is up but broken is caught as well as a dead one.

Usage:
    python3 fuzzer.py [--host HOST] [--uuid UUID] [--path PATH] [--seed SEED]
                      [--rounds ROUNDS] [--timeout TIMEOUT] [--check-every N]
                      [--local-ip LOCAL_IP] [--verbose]

    --host        Target IPv4 or IPv6 address (default: main IPv4 interface of this host).
                  An IPv6 link-local address needs its scope, e.g. fe80::1%en0
    --uuid        Server UUID (default: auto-discovered via Probe)
    --path        HTTP path (default: auto-discovered via Resolve, else /UUID)
    --seed        RNG seed for reproducibility
    --rounds      Number of fuzz iterations (default: 1000)
    --timeout     Socket timeout in seconds (default: 2)
    --check-every Run the health check every N rounds (default: 1)
    --local-ip    Local interface IP for IPv4 multicast (default: main interface of this host)
    --verbose     Print every payload sent

Strategies:
  1. Generated HTTP requests checked against the model, sometimes split into
     segments at random points
  2. Generated HTTP requests with random byte mutations (only generic checks)
  3. Keep-alive sequences of generated requests on one connection
  4. A few fixed sanity cases
  5. Valid-but-mutated SOAP bodies over HTTP
  6. Pipelining (several requests in one write)
  7. Random garbage over HTTP
  8. Client aborts: half-close, reset after the request, reset before reading the
     response, the client still sending after an error response (lingering close)
  9. Generated UDP datagrams checked against the model, sometimes followed by a
     second message repeating the MessageID; generated datagrams with random byte
     mutations; a few fixed sanity cases; garbage, oversized, replay
 10. XML stress cases (deeply nested, huge attributes, entity-like strings)
 11. HTTP connection floods (many half-open connections, checks same-address eviction)
 12. Slow sender (one byte at a time, within the server's request time limit)
 13. Slowloris (checks that the server drops a request that takes too long)
 14. Connection reset bursts (RST connections still in the listen queue)
"""

import argparse
import io
import ipaddress
import random
import re
import socket
import string
import struct
import sys
import threading
import time
import traceback
import uuid
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlparse

# ──────────────────────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────────────────────
HTTP_PORT         = 5357
UDP_PORT          = 3702
MULTICAST_ADDR    = "239.255.255.250"
MULTICAST_ADDR_V6 = "ff02::c"
MAX_CONTENT_LEN   = 256 * 1024   # largest request body wsddn accepts
MAX_UDP_DATAGRAM  = 32767        # largest datagram wsddn reads
MAX_REQUEST_TIME  = 5.0          # wsddn drops a request older than this, checking this often
MAX_CONNECTIONS_FROM_SAME_ADDRESS = 20   # wsddn drops the oldest beyond this
UDP_REPLY_WAIT    = 0.4          # replies are sent at once and repeated after 50-250ms

SOAP_NS  = "http://www.w3.org/2003/05/soap-envelope"
WSA_NS   = "http://schemas.xmlsoap.org/ws/2004/08/addressing"
WSD_NS   = "http://schemas.xmlsoap.org/ws/2005/04/discovery"
WSDT_NS  = "http://schemas.xmlsoap.org/ws/2004/09/transfer"
WSDP_NS  = "http://schemas.xmlsoap.org/ws/2006/02/devprof"

GET_RESPONSE    = f"{WSDT_NS}/GetResponse"
PROBE_MATCHES   = f"{WSD_NS}/ProbeMatches"
RESOLVE_MATCHES = f"{WSD_NS}/ResolveMatches"

DISCOVERY_URN = "urn:schemas-xmlsoap-org:ws:2005:04:discovery"
ANONYMOUS     = f"{WSA_NS}/role/anonymous"
SOAP11_NS     = "http://schemas.xmlsoap.org/soap/envelope/"
ROLE_NEXT     = f"{SOAP_NS}/role/next"
ROLE_NONE     = f"{SOAP_NS}/role/none"
ROLE_ULTIMATE = f"{SOAP_NS}/role/ultimateReceiver"
MATCH_BY      = [f"{WSD_NS}/rfc2396", f"{WSD_NS}/uuid", f"{WSD_NS}/ldap", f"{WSD_NS}/strcmp0"]
OTHER_NS      = ["urn:x-fuzz:ext", "http://example.com/fuzz", "urn:x-fuzz:other"]
UDP_MULTICAST_WAIT = 0.8         # WS-Discovery lets a multicast reply be delayed up to 500ms

# RFC 9110 grammar pieces
TCHARS     = "!#$%&'*+-.^_`|~0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
SEPARATORS = '()<>@,;\\"/[]?={}'
UNRESERVED = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~"
OTHER_CTLS = [c for c in range(0x20) if c not in (0x00, 0x09, 0x0A, 0x0D)] + [0x7F]

# Statuses for a method other than POST: wsddn answers 404, RFC 9110 suggests 405 or 501
NOT_ALLOWED = (404, 405, 501)

# Header names the generator controls itself and never produces as random extras
SPECIAL_HEADERS = {"content-length", "content-type", "transfer-encoding", "connection", "host",
                   "expect", "upgrade", "te", "trailer", "keep-alive", "content-encoding"}

CONNECTION_TOKENS = ["close", "Close", "CLOSE", "keep-alive", "Keep-Alive", "KEEP-ALIVE",
                     "upgrade", "foo", "te"]

# Charsets the model knows how to decode; anything else may or may not be supported
KNOWN_CHARSETS = ("utf-8", "iso-8859-1", "us-ascii")
CHARSET_VALUES = ["utf-8", "UTF-8", "Utf-8", "iso-8859-1", "ISO-8859-1", "us-ascii", "US-ASCII",
                  "bogus-charset", "x-unknown"]

# ──────────────────────────────────────────────────────────────
# Stats
# ──────────────────────────────────────────────────────────────
class Stats:
    def __init__(self):
        self.sent       = 0
        self.errors     = 0
        self.crashes    = 0
        self.failures   = 0
        self.start_time = time.time()
        self._lock      = threading.Lock()

    def record(self, sent=0, error=0, crash=0, failure=0):
        with self._lock:
            self.sent     += sent
            self.errors   += error
            self.crashes  += crash
            self.failures += failure

    def report(self):
        elapsed = time.time() - self.start_time
        rate    = self.sent / elapsed if elapsed else 0
        print(f"\n{'─'*60}")
        print("  Fuzzing complete")
        print(f"  Payloads sent : {self.sent}")
        print(f"  Elapsed       : {elapsed:.1f}s  ({rate:.1f}/s)")
        print(f"  Errors        : {self.errors}")
        print(f"  Failures      : {self.failures}")
        print(f"  Possible crash: {self.crashes}")
        print(f"{'─'*60}")

stats = Stats()

# ──────────────────────────────────────────────────────────────
# Mutation engine
# ──────────────────────────────────────────────────────────────
class Mutator:
    def __init__(self, rng: random.Random):
        self.rng = rng

    def mutate(self, data: bytes) -> bytes:
        if not data:
            return data
        choice = self.rng.randint(0, 9)
        data   = bytearray(data)

        if choice == 0:   # bit flip
            idx        = self.rng.randrange(len(data))
            data[idx] ^= 1 << self.rng.randint(0, 7)

        elif choice == 1: # byte substitution
            idx       = self.rng.randrange(len(data))
            data[idx] = self.rng.randint(0, 255)

        elif choice == 2: # insert random byte
            idx = self.rng.randrange(len(data) + 1)
            data.insert(idx, self.rng.randint(0, 255))

        elif choice == 3: # delete byte
            idx = self.rng.randrange(len(data))
            del data[idx]

        elif choice == 4: # duplicate chunk
            if len(data) > 1:
                s     = self.rng.randrange(len(data) - 1)
                e     = self.rng.randrange(s + 1, len(data))
                chunk = bytes(data[s:e])
                data  = data[:e] + bytearray(chunk) + data[e:]

        elif choice == 5: # truncate
            data = data[:self.rng.randint(1, len(data))]

        elif choice == 6: # insert interesting integer as byte
            interesting = [0, 1, 127, 128, 255, 0xFE, 0xFF]
            idx = self.rng.randrange(len(data) + 1)
            data.insert(idx, self.rng.choice(interesting))

        elif choice == 7: # overwrite with control characters
            start = self.rng.randrange(len(data))
            n     = self.rng.randint(1, min(8, len(data) - start))
            ctrl  = self.rng.choice([0, 10, 13, 0x1A, 0x7F, 0xFE, 0xFF])
            for i in range(n):
                data[start + i] = ctrl

        elif choice == 8: # repeat chunk
            if len(data) > 2:
                s     = self.rng.randrange(len(data) - 1)
                e     = self.rng.randrange(s + 1, min(s + 20, len(data)))
                chunk = bytes(data[s:e])
                reps  = self.rng.randint(2, 50)
                data  = data[:s] + bytearray(chunk * reps) + data[e:]

        else:             # replace segment with random bytes
            start = self.rng.randrange(len(data))
            n     = self.rng.randint(1, min(32, len(data) - start))
            for i in range(n):
                data[start + i] = self.rng.randint(0, 255)

        return bytes(data)

    def multi_mutate(self, data: bytes, n: int|None = None) -> bytes:
        if n is None:
            n = self.rng.randint(1, 4)
        for _ in range(n):
            data = self.mutate(data)
        return data


# ──────────────────────────────────────────────────────────────
# SOAP / WSD template builders
# ──────────────────────────────────────────────────────────────
def fresh_uuid() -> str:
    return str(uuid.uuid4())

def new_msg_id() -> str:
    return f"urn:uuid:{fresh_uuid()}"

XML_DECL = b'<?xml version="1.0" encoding="utf-8"?>'

def make_probe(msg_id: str|None = None) -> bytes:
    mid = msg_id or new_msg_id()
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<soap:Envelope'
        f' xmlns:soap="{SOAP_NS}"'
        f' xmlns:wsa="{WSA_NS}"'
        f' xmlns:wsd="{WSD_NS}"'
        f' xmlns:wsdp="{WSDP_NS}">'
        f'<soap:Header>'
        f'<wsa:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</wsa:To>'
        f'<wsa:Action>{WSD_NS}/Probe</wsa:Action>'
        f'<wsa:MessageID>{mid}</wsa:MessageID>'
        f'</soap:Header>'
        f'<soap:Body>'
        f'<wsd:Probe><wsd:Types>wsdp:Device</wsd:Types></wsd:Probe>'
        f'</soap:Body>'
        f'</soap:Envelope>'
    ).encode()

def make_resolve(endpoint_id: str, msg_id: str|None = None) -> bytes:
    mid = msg_id or new_msg_id()
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<soap:Envelope xmlns:soap="{SOAP_NS}" xmlns:wsa="{WSA_NS}" xmlns:wsd="{WSD_NS}">'
        f'<soap:Header>'
        f'<wsa:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</wsa:To>'
        f'<wsa:Action>{WSD_NS}/Resolve</wsa:Action>'
        f'<wsa:MessageID>{mid}</wsa:MessageID>'
        f'</soap:Header>'
        f'<soap:Body>'
        f'<wsd:Resolve>'
        f'<wsa:EndpointReference><wsa:Address>{endpoint_id}</wsa:Address></wsa:EndpointReference>'
        f'</wsd:Resolve>'
        f'</soap:Body>'
        f'</soap:Envelope>'
    ).encode()

def make_wsdt_get(endpoint_id: str, msg_id: str|None = None) -> bytes:
    mid = msg_id or new_msg_id()
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<soap:Envelope xmlns:soap="{SOAP_NS}" xmlns:wsa="{WSA_NS}" xmlns:wsdt="{WSDT_NS}">'
        f'<soap:Header>'
        f'<wsa:To>{endpoint_id}</wsa:To>'
        f'<wsa:Action>{WSDT_NS}/Get</wsa:Action>'
        f'<wsa:MessageID>{mid}</wsa:MessageID>'
        f'<wsa:ReplyTo><wsa:Address>{WSA_NS}/role/anonymous</wsa:Address></wsa:ReplyTo>'
        f'</soap:Header>'
        f'<soap:Body/>'
        f'</soap:Envelope>'
    ).encode()

def with_xml_decl(body: bytes, decl: bytes) -> bytes:
    return body.replace(XML_DECL, decl, 1)

def with_comment(body: bytes, text: bytes) -> bytes:
    """Insert a comment before the closing tag of the root element."""
    idx = body.rfind(b"</")
    return body[:idx] + b"<!-- " + text + b" -->" + body[idx:]

def parse_soap(data: bytes):
    """Parse a SOAP 1.2 envelope. Returns (root, action, relates_to); raises ValueError or ET.ParseError."""
    root = ET.fromstring(data)
    if root.tag != f"{{{SOAP_NS}}}Envelope":
        raise ValueError(f"root element is {root.tag}")
    header = root.find(f"{{{SOAP_NS}}}Header")
    if header is None:
        raise ValueError("no SOAP Header")
    action  = (header.findtext(f"{{{WSA_NS}}}Action") or "").strip()
    relates = (header.findtext(f"{{{WSA_NS}}}RelatesTo") or "").strip()
    return root, action, relates

def relates_to(data: bytes) -> Optional[str]:
    try:
        return parse_soap(data)[2]
    except (ET.ParseError, ValueError):
        return None

def preview(data: bytes, limit: int = 300) -> str:
    if len(data) <= limit:
        return repr(data)
    return f"{data[:limit]!r}... ({len(data)} bytes)"

def normalize_get_response(body: bytes) -> bytes:
    """Remove the parts of a GetResponse that change from one response to the next."""
    body = re.sub(rb"(MessageID>)[^<]*(<)", rb"\1\2", body)
    return re.sub(rb"(RelatesTo>)[^<]*(<)", rb"\1\2", body)


# ──────────────────────────────────────────────────────────────
# Target address
# ──────────────────────────────────────────────────────────────
class Target:
    def __init__(self, host: str, local_ip: str):
        try:
            infos = socket.getaddrinfo(host, HTTP_PORT, socket.AF_UNSPEC, socket.SOCK_STREAM)
        except socket.gaierror as e:
            print(f"  ERROR: Cannot resolve {host}: {e}")
            sys.exit(1)
        family, _, _, _, sockaddr = infos[0]
        self.family   = family
        self.ip       = sockaddr[0].split("%")[0]
        self.scope_id = sockaddr[3] if family == socket.AF_INET6 else 0
        self.local_ip = local_ip

    @property
    def is_v6(self) -> bool:
        return self.family == socket.AF_INET6

    @property
    def can_multicast(self) -> bool:
        return not self.is_v6 or self.scope_id != 0

    def addr(self, port: int):
        if self.is_v6:
            return (self.ip, port, 0, self.scope_id)
        return (self.ip, port)

    def host_header(self) -> str:
        return f"[{self.ip}]:{HTTP_PORT}" if self.is_v6 else f"{self.ip}:{HTTP_PORT}"

    def is_from(self, addr) -> bool:
        try:
            return ipaddress.ip_address(addr[0].split("%")[0]) == ipaddress.ip_address(self.ip)
        except ValueError:
            return False

    def describe(self) -> str:
        if self.is_v6:
            return f"[{self.ip}%{self.scope_id}]"
        return self.ip


# ──────────────────────────────────────────────────────────────
# HTTP client side
# ──────────────────────────────────────────────────────────────
@dataclass
class HttpResponse:
    status_line: str
    version: str
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> list[str]:
        name = name.lower()
        return [v for n, v in self.headers if n.lower() == name]

    def closes(self) -> bool:
        conn = self.header("connection")
        return self.status != 200 or (len(conn) == 1 and conn[0].lower() == "close")

    def describe(self) -> str:
        hdrs = "; ".join(f"{n}: {v}" for n, v in self.headers)
        return f"{self.status_line} [{hdrs}] body {preview(self.body, 120)}"


class HttpConn:
    """A client connection that reads responses by their Content-Length."""

    def __init__(self, target: Target, timeout: float):
        self.timeout = timeout
        self.buf     = b""
        self.sock    = socket.socket(target.family, socket.SOCK_STREAM)
        try:
            self.sock.settimeout(timeout)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock.connect(target.addr(HTTP_PORT))
        except OSError:
            self.sock.close()
            raise

    def send(self, data: bytes):
        self.sock.settimeout(self.timeout)
        self.sock.sendall(data)

    def send_split(self, data: bytes, points: list[int], rng: random.Random, max_delay: float):
        self.sock.settimeout(self.timeout)
        prev = 0
        for p in sorted({x for x in points if 0 < x < len(data)}) + [len(data)]:
            self.sock.sendall(data[prev:p])
            prev = p
            if p != len(data):
                time.sleep(rng.uniform(0, max_delay))

    def _recv_more(self, deadline: float) -> Optional[str]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        self.sock.settimeout(remaining)
        try:
            chunk = self.sock.recv(65536)
        except socket.timeout:
            return "timeout"
        except ConnectionResetError:
            return "reset"
        except OSError as e:
            return f"error {e.errno}"
        if not chunk:
            return "eof"
        self.buf += chunk
        return None

    def read_response(self, timeout: Optional[float] = None) -> tuple[str, Optional[HttpResponse], str]:
        """Returns (outcome, response, detail). outcome is 'response', 'timeout', 'eof',
        'reset', 'error N' or 'malformed'."""
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        while b"\r\n\r\n" not in self.buf:
            if len(self.buf) > 65536:
                return "malformed", None, f"no end of headers in {preview(self.buf)}"
            r = self._recv_more(deadline)
            if r:
                if self.buf:
                    return "malformed", None, f"{r} in the middle of the headers: {preview(self.buf)}"
                return r, None, ""
        head_part, _, rest = self.buf.partition(b"\r\n\r\n")
        lines = head_part.split(b"\r\n")
        status_line = lines[0].decode("latin-1")
        m = re.fullmatch(r"HTTP/(\d\.\d) (\d{3}) (.+)", status_line)
        if not m:
            return "malformed", None, f"bad status line {status_line!r}"
        headers = []
        for line in lines[1:]:
            name, sep, value = line.partition(b":")
            if not sep or not name or name != name.strip():
                return "malformed", None, f"bad header line {line!r}"
            headers.append((name.decode("latin-1"), value.strip(b" \t").decode("latin-1")))
        resp = HttpResponse(status_line, m.group(1), int(m.group(2)), headers, b"")
        lengths = resp.header("content-length")
        if len(lengths) != 1 or not lengths[0].isdigit():
            return "malformed", None, f"Content-Length is {lengths} in {status_line!r}"
        length = int(lengths[0])
        self.buf = rest
        while len(self.buf) < length:
            r = self._recv_more(deadline)
            if r:
                return "malformed", None, f"{r} after {len(self.buf)} of {length} body bytes"
        resp.body, self.buf = self.buf[:length], self.buf[length:]
        return "response", resp, ""

    def read_eof(self, timeout: float) -> str:
        """Expect the server to close: returns 'eof', 'extra data', 'timeout', 'reset' or 'error N'."""
        if self.buf:
            return "extra data"
        r = self._recv_more(time.monotonic() + timeout)
        return "extra data" if r is None else r

    def state(self, wait: float = 0.05) -> str:
        """'open', 'closed' or 'data'."""
        if self.buf:
            return "data"
        self.sock.settimeout(wait)
        try:
            data = self.sock.recv(1)
        except socket.timeout:
            return "open"
        except OSError:
            return "closed"
        return "data" if data else "closed"

    def reset(self):
        """Close with an RST instead of a FIN."""
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        except OSError:
            pass
        self.close()

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


@dataclass
class Expect:
    statuses: frozenset          # acceptable status codes
    allow_timeout: bool = False  # no response at all is acceptable (the server is waiting for more data)
    msg_id: Optional[str] = None # a 200 must relate to this MessageID
    close: Optional[bool] = None # required Connection header of a 200 (True = close, False = keep-alive)

def expect(*statuses: int, **kwargs) -> Expect:
    return Expect(frozenset(statuses), **kwargs)

# Anything a mutated request may get
EXPECT_ANY = expect(200, 400, 404, 405, 414, 431, 501, 505, allow_timeout=True)

def check_get_response(body: bytes, msg_id: Optional[str]) -> list[str]:
    try:
        root, action, relates = parse_soap(body)
    except (ET.ParseError, ValueError) as e:
        return [f"200 body is not a valid SOAP envelope ({e})"]
    problems = []
    if action != GET_RESPONSE:
        problems.append(f"200 body action is {action!r}, expected GetResponse")
    if msg_id is not None and relates != msg_id:
        problems.append("200 body RelatesTo does not match the request MessageID")
    if root.find(f"{{{SOAP_NS}}}Body") is None:
        problems.append("200 body has no SOAP Body")
    return problems

def check_response(resp: HttpResponse, exp: Expect) -> list[str]:
    problems = []
    if resp.version != "1.1":
        problems.append(f"response version is HTTP/{resp.version}, expected HTTP/1.1")
    if resp.status not in exp.statuses:
        wanted = "/".join(map(str, sorted(exp.statuses))) or "no response"
        problems.append(f"status {resp.status}, expected {wanted}")
    conn = resp.header("connection")
    if len(conn) != 1 or conn[0].lower() not in ("close", "keep-alive"):
        problems.append(f"Connection header is {conn}, expected one of close or keep-alive")
    if resp.status == 200:
        ctype = resp.header("content-type")
        if ctype != ["application/soap+xml"]:
            problems.append(f"Content-Type of a 200 is {ctype}")
        problems += check_get_response(resp.body, exp.msg_id)
        if exp.close is not None and len(conn) == 1:
            if (conn[0].lower() == "close") != exp.close:
                problems.append(f"Connection: {conn[0]}, expected {'close' if exp.close else 'keep-alive'}")
    elif len(conn) == 1 and conn[0].lower() != "close":
        # wsddn closes the connection after every error
        problems.append(f"{resp.status} response keeps the connection open")
    return problems


# ──────────────────────────────────────────────────────────────
# Request model
# ──────────────────────────────────────────────────────────────
class RequestModel:
    """What a generated request contains and therefore which answers are acceptable.

    Built from RFC 9110/9112 (HTTP), RFC 7303 (charset of XML media types) and
    these documented wsddn choices:
      - only POST to the advertised path is served; anything else is a 404
      - a missing or zero Content-Length, or one over the size limit, is a 400
      - Transfer-Encoding is not supported
      - when a header is repeated the last one wins
      - Content-Type is optional; if it has parameters the first must be charset,
        and later parameters are ignored
      - bytes after a complete request (pipelining) are a 400
      - a body that is not a WS-Transfer Get the server can answer is a 400
      - errors close the connection
      - Host is not checked
    """

    def __init__(self):
        self.line_bad    = False   # invalid request line: must be 400
        self.unsupported = False   # valid syntax, unsupported major version: 400 or 505
        self.hard        = False   # the server must reject
        self.hard_statuses: set[int] = {400}
        self.soft        = False   # the server may reject (or accept)
        self.soft_statuses: set[int] = set()
        self.route: set[int] = {200}
        self.waiting     = False   # Content-Length longer than the body: no complete request
        self.notes: list[str] = []

    def note(self, text: str):
        self.notes.append(text)

    def must(self, text: str, *statuses: int):
        self.hard = True
        self.hard_statuses |= set(statuses)
        self.notes.append(f"{text} [must reject]")

    def may(self, text: str, *statuses: int):
        self.soft = True
        self.soft_statuses |= set(statuses)
        self.notes.append(f"{text} [may reject]")

    def bad_line(self, text: str):
        self.line_bad = True
        self.notes.append(f"{text} [invalid request line]")

    def outcome(self) -> tuple[frozenset, bool]:
        if self.line_bad:
            return frozenset({400}), False
        if self.unsupported:
            return frozenset({400, 505}), False
        statuses = set(self.route - {200})       # routing errors may be reported before anything else
        if self.hard:
            statuses |= self.hard_statuses
        if self.soft:
            statuses |= {400} | self.soft_statuses
        if not self.hard and 200 in self.route and not self.waiting:
            statuses.add(200)
        return frozenset(statuses), self.waiting

def persistence_closes(version: str, tokens: list[str]) -> bool:
    """RFC 9112 9.3: close wins; HTTP/1.1 is persistent by default; HTTP/1.0 needs keep-alive."""
    lowered = [t.lower() for t in tokens]
    if "close" in lowered:
        return True
    if version == "1.0":
        return "keep-alive" not in lowered
    return False

@dataclass
class Generated:
    payload: bytes
    exp: Expect
    notes: list[str] = field(default_factory=list)


# ──────────────────────────────────────────────────────────────
# UDP client side
# ──────────────────────────────────────────────────────────────
def udp_collect(target: Target, datagrams: list[bytes], wait: float,
                multicast: bool = False, want: Optional[str] = None) -> Optional[list[bytes]]:
    """Send datagrams and collect the target's replies for `wait` seconds, or until
    a reply relating to `want` arrives. Returns None if sending failed."""
    with socket.socket(target.family, socket.SOCK_DGRAM) as s:
        if multicast and target.is_v6 and target.scope_id:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, target.scope_id)
            dest = (MULTICAST_ADDR_V6, UDP_PORT, 0, target.scope_id)
        elif multicast and not target.is_v6:
            s.bind((target.local_ip, 0))
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(target.local_ip))
            dest = (MULTICAST_ADDR, UDP_PORT)
        else:
            dest = target.addr(UDP_PORT)
        try:
            for d in datagrams:
                s.sendto(d, dest)
        except OSError:
            return None
        replies  = []
        deadline = time.monotonic() + wait
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            s.settimeout(remaining)
            try:
                data, addr = s.recvfrom(65535)
            except OSError:
                break
            if not target.is_from(addr):
                continue
            replies.append(data)
            if want is not None and relates_to(data) == want:
                break
        return replies

def check_udp_reply(data: bytes, endpoint_id: str) -> list[str]:
    try:
        root, action, relates = parse_soap(data)
    except (ET.ParseError, ValueError) as e:
        return [f"UDP reply is not a valid SOAP envelope ({e})"]
    problems = []
    if action not in (PROBE_MATCHES, RESOLVE_MATCHES):
        problems.append(f"UDP reply action is {action!r}")
    if not relates:
        problems.append("UDP reply has no RelatesTo")
    address = root.findtext(f".//{{{WSA_NS}}}EndpointReference/{{{WSA_NS}}}Address")
    if (address or "").strip() != endpoint_id:
        problems.append(f"UDP reply endpoint is {address!r}, expected {endpoint_id}")
    return problems

def discover(target: Target, timeout: float) -> tuple[Optional[str], Optional[str]]:
    """Find the endpoint id via Probe and the HTTP path via Resolve."""
    endpoint_id = None
    for multicast in (False, True):
        if multicast and not target.can_multicast:
            break
        mid     = new_msg_id()
        replies = udp_collect(target, [make_probe(mid)], timeout, multicast=multicast, want=mid) or []
        for r in replies:
            if relates_to(r) == mid:
                root = ET.fromstring(r)
                endpoint_id = (root.findtext(f".//{{{WSA_NS}}}EndpointReference/{{{WSA_NS}}}Address") or "").strip()
                break
        if endpoint_id:
            break
    if not endpoint_id:
        return None, None
    return endpoint_id, resolve_path(target, endpoint_id, timeout)

def resolve_path(target: Target, endpoint_id: str, timeout: float) -> Optional[str]:
    mid     = new_msg_id()
    replies = udp_collect(target, [make_resolve(endpoint_id, mid)], timeout, want=mid) or []
    for r in replies:
        if relates_to(r) == mid:
            xaddrs = (ET.fromstring(r).findtext(f".//{{{WSD_NS}}}XAddrs") or "").split()
            if xaddrs:
                return urlparse(xaddrs[0]).path or None
    return None


# ──────────────────────────────────────────────────────────────
# UDP message generation
# ──────────────────────────────────────────────────────────────
NAME_START = string.ascii_letters + "_"
NAME_CHARS = NAME_START + string.digits + ".-"
# Text for comments and extension content: nothing a fault rewrite could mistake for markup
SAFE_TEXT  = string.ascii_letters + string.digits + " .,:;!?/()[]{}+*#%@~^|$"
NON_ASCII  = "àéîõüßçñøåæ€₩中文日本語Ωπ😀"

@dataclass
class El:
    """An XML element to write. Children are El, str (text), QNames or Raw."""
    ns: Optional[str]
    name: str
    attrs: list = field(default_factory=list)      # (namespace or None, local name, value)
    children: list = field(default_factory=list)

@dataclass
class QNames:
    """Text holding a list of QNames, written with the prefixes in scope at its element.
    A str item is written as is."""
    names: list

@dataclass
class Raw:
    text: str

class XmlWriter:
    """Writes El trees in random but equivalent forms: prefixes, default namespaces,
    unused and rebound declarations, attribute order and quoting, whitespace inside tags,
    both empty-element forms, character references, CDATA sections, comments between
    elements and inside text. Characters above max_char become character references
    (comments just leave them out)."""
    def __init__(self, rng: random.Random, max_char: int = 0x10FFFF, non_ascii: bool = False):
        self.rng       = rng
        self.max_char  = max_char
        self.non_ascii = non_ascii

    def new_prefix(self, avoid) -> str:
        while True:
            p = self.rng.choice(NAME_START) + "".join(self.rng.choice(NAME_CHARS)
                                                      for _ in range(self.rng.randint(0, 7)))
            if not p.lower().startswith("xml") and p not in avoid:
                return p

    def ws(self) -> str:
        return self.rng.choices([" ", "  ", "\n", "\t", "\r\n", " \n\t "], [60, 10, 12, 8, 5, 5])[0]

    def misc(self, p: float = 0.3) -> str:
        """Whitespace and comments between elements."""
        out = []
        while self.rng.random() < p:
            out.append(self.comment() if self.rng.random() < 0.4 else self.ws())
        return "".join(out)

    def comment(self) -> str:
        chars = SAFE_TEXT + (NON_ASCII if self.non_ascii else "")
        text  = "".join(self.rng.choice(chars) for _ in range(self.rng.randint(0, 30)))
        return "<!--" + "".join(c for c in text if ord(c) <= self.max_char) + "-->"

    def charref(self, c: str) -> str:
        return self.rng.choice([f"&#{ord(c)};", f"&#x{ord(c):x};", f"&#x{ord(c):X};"])

    def text(self, s: str) -> str:
        rng = self.rng
        if not s:
            return ""
        if rng.random() < 0.06 and "]]>" not in s and all(ord(c) <= self.max_char for c in s):
            return f"<![CDATA[{s}]]>"
        out = []
        for c in s:
            if c == "&":
                out.append(rng.choice(["&amp;", "&#38;"]))
            elif c == "<":
                out.append("&lt;")
            elif c == ">":
                out.append(rng.choice([">", "&gt;"]))
            elif c == "\r":
                out.append("&#13;")
            elif ord(c) > self.max_char or rng.random() < 0.02:
                out.append(self.charref(c))
            else:
                out.append(c)
        if len(out) > 1 and rng.random() < 0.03:   # splits the text, not its value
            out.insert(rng.randrange(1, len(out)), self.comment())
        return "".join(out)

    def attr_value(self, s: str) -> str:
        rng = self.rng
        q   = rng.choice("\"'")
        out = []
        for c in s:
            if c == "&":
                out.append("&amp;")
            elif c == "<":
                out.append("&lt;")
            elif c == q:
                out.append("&quot;" if q == '"' else "&apos;")
            elif c in "\t\n\r" or ord(c) > self.max_char or rng.random() < 0.02:
                out.append(self.charref(c))
            else:
                out.append(c)
        return q + "".join(out) + q

    def element(self, el: El, scope: dict, default: str) -> str:
        rng   = self.rng
        scope = dict(scope)
        decls: list[tuple[Optional[str], str]] = []
        used  = set()
        own_default = False

        def declare(prefix, ns):
            nonlocal default, own_default
            decls.append((prefix, ns))
            if prefix is None:
                default, own_default = ns, True
            else:
                scope[prefix] = ns

        def prefix_for(ns, allow_default):
            if allow_default and default == ns and rng.random() < 0.6:
                return None
            cands = [p for p, u in scope.items() if u == ns]
            if cands and rng.random() < 0.85:
                p = rng.choice(cands)
            elif allow_default and rng.random() < 0.3:
                declare(None, ns)
                return None
            else:
                p = self.new_prefix(scope)
                declare(p, ns)
            used.add(p)
            return p

        if el.ns is None:
            if default:
                declare(None, "")
            pfx = None
        else:
            pfx = prefix_for(el.ns, True)
        attrs = []
        for ans, aname, value in el.attrs:
            attrs.append((aname if ans is None else f"{prefix_for(ans, False)}:{aname}", value))

        qtexts = {}
        for i, c in enumerate(el.children):
            if not isinstance(c, QNames):
                continue
            parts = []
            for n in c.names:
                if isinstance(n, str):
                    parts.append(n)
                    continue
                ns, local = n
                if not own_default and pfx is not None and rng.random() < 0.15:
                    declare(None, ns)     # a QName without prefix is in the default namespace
                if default == ns and rng.random() < 0.6:
                    parts.append(local)
                else:
                    parts.append(f"{prefix_for(ns, False)}:{local}")
            seps = [" ", " ", " ", "  ", "\t", "\n", " \r\n "]
            text = ""
            for j, part in enumerate(parts):
                if j or rng.random() < 0.15:
                    text += rng.choice(seps)
                text += part
            if parts and rng.random() < 0.15:
                text += rng.choice(seps)
            qtexts[i] = self.text(text)

        if rng.random() < 0.08:      # a declaration nothing uses
            declare(self.new_prefix(scope), rng.choice(OTHER_NS + [SOAP_NS, WSA_NS, WSD_NS]))
        if rng.random() < 0.05:      # rebind a prefix this element does not use
            mine = {p for p, _ in decls}
            free = [p for p in scope if p not in used and p not in mine]
            if free:
                declare(rng.choice(free), rng.choice(OTHER_NS))

        name  = el.name if pfx is None else f"{pfx}:{el.name}"
        items = [("xmlns" if p is None else f"xmlns:{p}", ns) for p, ns in decls] + attrs
        rng.shuffle(items)
        tag = "<" + name
        for q, v in items:
            tag += self.ws() + q + rng.choices(["=", " = ", "= ", " ="], [85, 5, 5, 5])[0] + self.attr_value(v)
        if rng.random() < 0.1:
            tag += self.ws()

        content = []
        has_elements = False
        for i, c in enumerate(el.children):
            if isinstance(c, El):
                has_elements = True
                content.append(self.misc() + self.element(c, scope, default))
            elif isinstance(c, Raw):
                content.append(c.text)
            elif i in qtexts:
                content.append(qtexts[i])
            else:
                content.append(self.text(c))
        if has_elements:
            content.append(self.misc())
        content = "".join(content)
        if not content and rng.random() < 0.6:
            return tag + "/>"
        return tag + ">" + content + "</" + name + (self.ws() if rng.random() < 0.05 else "") + ">"

class UdpModel:
    """Decides whether wsddn must answer a generated datagram, may answer it, or must
    ignore it. Sources: WS-Discovery (April 2005), SOAP-over-UDP, SOAP 1.2 Part 1,
    WS-Addressing (August 2004), XML 1.0, Namespaces in XML. Where these leave the
    choice to the receiver, both results are accepted. A SOAP fault is accepted
    wherever an answer is not required.

    Specification rules used:
    - A message that is not well-formed XML is not processed (XML 1.0 fatal errors).
    - The envelope must be SOAP 1.2 with a Header (for the Action) and a Body.
    - Header blocks may come in any order; prefixes and namespace declarations are free.
    - Extension elements and attributes in other namespaces are allowed and ignored.
    - Probe: omitted or empty Types match any type; QNames resolve through the
      namespaces in scope, default namespace included; a type the target does not have
      means no match; any Scopes mean no match, as the target advertises none; an
      unknown MatchBy may get a fault.
    - Resolve: answered only for our endpoint's address.
    - Hello, Bye, ProbeMatches, ResolveMatches and other actions get no answer.
    - A repeated MessageID is a duplicate and is ignored (SOAP-over-UDP).
    - XML parsers must read UTF-8 and UTF-16; other encodings are optional.

    wsddn's own choices:
    - A DTD is accepted as an extension (SOAP 1.2 Part 1 5 forbids one).
    - mustUnderstand is ignored: unknown header blocks are skipped whatever their
      mustUnderstand and role (SOAP 1.2 Part 1 5.2.3 says not to process the message).
    """
    def __init__(self, replies: list[str]):
        self.replies = set(replies)   # actions an answer may have; none: no answer
        self.ignore  = False
        self.maybe   = False
        self.notes: list[str] = []

    def note(self, text: str):
        self.notes.append(text)

    def must(self, text: str):
        self.ignore = True
        self.notes.append(f"{text} [must be ignored]")

    def may(self, text: str):
        self.maybe = True
        self.notes.append(f"{text} [may be ignored]")

    def outcome(self) -> str:
        """'reply', 'either' or 'ignore'"""
        if not self.replies or self.ignore:
            return "ignore"
        return "either" if self.maybe else "reply"

@dataclass
class UdpGenerated:
    payload: bytes
    model: UdpModel
    correlate: set          # MessageIDs an answer may relate to; empty: cannot tell
    multicast: bool
    probed: list            # the types a Probe asks for

def xml_namespaces(data: bytes) -> dict[str, str]:
    """The prefixes declared anywhere in a document (the first binding of each)."""
    ns: dict[str, str] = {}
    for _, (prefix, uri) in ET.iterparse(io.BytesIO(data), events=("start-ns",)):
        ns.setdefault(prefix, uri)
    return ns

def resolve_qnames(text: str, ns: dict[str, str]) -> Optional[list[tuple[str, str]]]:
    out = []
    for token in text.split():
        prefix, sep, local = token.rpartition(":")
        uri = ns.get(prefix if sep else "")
        if uri is None:
            return None
        out.append((uri, local))
    return out

def soap_fault(data: bytes) -> Optional[str]:
    """The reason of a SOAP 1.2 fault, or None if the message is not one."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    fault = root.find(f"{{{SOAP_NS}}}Body/{{{SOAP_NS}}}Fault")
    if fault is None:
        return None
    return (fault.findtext(f".//{{{SOAP_NS}}}Text") or fault.findtext(f".//{{{SOAP_NS}}}Value") or "?").strip()

def check_matches_reply(data: bytes, actions: set, correlate: set, endpoint_id: str,
                        path: str, probed: list) -> list[str]:
    """Check a ProbeMatches or ResolveMatches answer."""
    try:
        root, action, relates = parse_soap(data)
    except (ET.ParseError, ValueError) as e:
        return [f"answer is not a valid SOAP envelope ({e})"]
    if action not in actions:
        return [f"answer action is {action!r}, expected {' or '.join(sorted(actions))}"]
    problems = []
    if correlate and relates not in correlate:
        problems.append(f"answer relates to {relates!r}, not to the message's MessageID")
    header = root.find(f"{{{SOAP_NS}}}Header")
    if (header.findtext(f"{{{WSA_NS}}}To") or "").strip() != ANONYMOUS:
        problems.append("answer To is not anonymous")
    if not (header.findtext(f"{{{WSA_NS}}}MessageID") or "").strip():
        problems.append("answer has no MessageID")
    seq = header.find(f"{{{WSD_NS}}}AppSequence")
    if seq is None or not all((seq.get(a) or "").isdigit() for a in ("InstanceId", "MessageNumber")):
        problems.append("answer has no valid AppSequence")
    match = "ProbeMatch" if action == PROBE_MATCHES else "ResolveMatch"
    found = root.findall(f"{{{SOAP_NS}}}Body/{{{WSD_NS}}}{match}es/{{{WSD_NS}}}{match}")
    if len(found) != 1:
        return problems + [f"answer has {len(found)} {match} elements"]
    found = found[0]
    address = (found.findtext(f"{{{WSA_NS}}}EndpointReference/{{{WSA_NS}}}Address") or "").strip()
    if address != endpoint_id:
        problems.append(f"answer endpoint is {address!r}, expected {endpoint_id}")
    types_text = found.findtext(f"{{{WSD_NS}}}Types") or ""
    types = resolve_qnames(types_text, xml_namespaces(data))
    if types is None or not set(probed) <= set(types):
        problems.append(f"answer Types {types_text!r} do not include the probed types")
    if not (found.findtext(f"{{{WSD_NS}}}MetadataVersion") or "").strip().isdigit():
        problems.append("answer has no valid MetadataVersion")
    if action == RESOLVE_MATCHES:
        xaddrs = (found.findtext(f"{{{WSD_NS}}}XAddrs") or "").split()
        if not xaddrs or urlparse(xaddrs[0]).path != path:
            problems.append(f"XAddrs {xaddrs} do not point to {path}")
    return problems


# ──────────────────────────────────────────────────────────────
# Fuzzer
# ──────────────────────────────────────────────────────────────
class Fuzzer:
    def __init__(self, target: Target, endpoint_id: str, path: str, timeout: float,
                 rng: random.Random, verbose: bool):
        self.target      = target
        self.endpoint_id = endpoint_id
        self.path        = path
        self.timeout     = timeout
        self.rng         = rng
        self.mut         = Mutator(rng)
        self.verbose     = verbose
        self.round       = 0
        self.history     = deque(maxlen=10)
        self.failure_counts: dict[str, int] = {}
        self.golden: Optional[bytes] = None
        self._faults     = False
        self._types: Optional[list] = None
        weighted = [
            (self._fuzz_http_generated,              8),
            (self._fuzz_http_generated_mutated,      2),
            (self._fuzz_http_keep_alive_sequence,    3),
            (self._fuzz_http_sanity,                 1),
            (self._fuzz_http_body_mutation,          1),
            (self._fuzz_http_pipeline,               1),
            (self._fuzz_http_raw_garbage,            1),
            (self._fuzz_http_client_aborts,          1),
            (self._fuzz_udp_generated,               6),
            (self._fuzz_udp_generated_mutated,       2),
            (self._fuzz_udp_cases,                   1),
            (self._fuzz_udp_raw_garbage,             1),
            (self._fuzz_udp_oversized,               1),
            (self._fuzz_xml_stress_http,             1),
            (self._fuzz_xml_stress_udp,              1),
            (self._fuzz_connection_flood,            1),
            (self._fuzz_slow_sender,                 1),
            (self._fuzz_slowloris,                   0.1),
            (self._fuzz_rst_burst,                   1),
        ]
        self.strategies = [s for s, _ in weighted]
        self.weights    = [w for _, w in weighted]

    # ── Reporting ─────────────────────────────────────────────
    def _log(self, strategy: str, payload: bytes):
        self.history.append((self.round, strategy, payload))
        if self.verbose:
            pv = payload[:120].replace(b"\r\n", b"[CRLF]").replace(b"\n", b"[LF]")
            print(f"  [{strategy}] {len(payload)}b: {pv!r}")

    def _fail(self, name: str, problems: list[str], payload: Optional[bytes] = None,
              resp: Optional[HttpResponse] = None, detail: str = "", notes: list[str] = ()):
        stats.record(failure=1)
        sig   = f"{name}: {problems[0]}"
        count = self.failure_counts.get(sig, 0) + 1
        self.failure_counts[sig] = count
        if count > 3 and not self.verbose:
            return
        print(f"  !! FAIL round {self.round} [{name}]")
        for p in problems:
            print(f"       - {p}")
        if notes:
            print(f"       request has: {'; '.join(notes)}")
        if detail:
            print(f"       detail  : {detail}")
        if payload is not None:
            print(f"       request : {preview(payload)}")
        if resp is not None:
            print(f"       response: {resp.describe()}")

    def report_failures(self):
        if not self.failure_counts:
            return
        print("  Distinct failures:")
        for sig, count in sorted(self.failure_counts.items(), key=lambda kv: -kv[1]):
            print(f"    {count:5d} x {sig}")

    # ── Random pieces ─────────────────────────────────────────
    def rcase(self, s: str) -> str:
        return "".join(c.upper() if self.rng.random() < 0.5 else c.lower() for c in s)

    def maybe_rcase(self, s: str, p: float = 0.3) -> str:
        return self.rcase(s) if self.rng.random() < p else s

    def ows(self) -> str:
        return self.rng.choices(["", " ", "  ", "\t", " \t "], [55, 30, 5, 5, 5])[0]

    def rand_token(self, lo: int, hi: int) -> str:
        return "".join(self.rng.choice(TCHARS) for _ in range(self.rng.randint(lo, hi)))

    def rand_value(self, lo: int, hi: int) -> str:
        """A valid field value: VCHAR, obs-text and inner SP/HTAB."""
        out = []
        for _ in range(self.rng.randint(lo, hi)):
            r = self.rng.random()
            if r < 0.08:
                out.append(self.rng.choice(" \t"))
            elif r < 0.12:
                out.append(chr(self.rng.randint(0x80, 0xFF)))
            else:
                out.append(chr(self.rng.randint(0x21, 0x7E)))
        return "".join(out).strip(" \t")

    def rand_header_name(self) -> str:
        while True:
            name = self.rand_token(1, 20)
            if name.lower() not in SPECIAL_HEADERS:
                return name

    def quoted(self, value: str) -> str:
        """quoted-string, escaping some characters that need no escaping (quoted-pair)."""
        out = []
        for c in value:
            if c in '"\\' or self.rng.random() < 0.15:
                out.append("\\" + c)
            else:
                out.append(c)
        return '"' + "".join(out) + '"'

    def random_split_points(self, payload: bytes) -> list[int]:
        points = {self.rng.randrange(1, len(payload)) for _ in range(self.rng.randint(1, 8))}
        header_end = payload.find(b"\r\n\r\n")
        interesting = [payload.find(b"\r\n") + 1, len(payload) - 1]
        if header_end > 0:
            interesting += [header_end + 1, header_end + 2, header_end + 3, header_end + 4]
        interesting = [p for p in interesting if 0 < p < len(payload)]
        points.update(self.rng.sample(interesting, k=self.rng.randint(0, len(interesting))))
        return sorted(points)

    # ── Request generator ─────────────────────────────────────
    def fault(self, p: float) -> bool:
        """Whether to put a fault in this part of the request being generated."""
        return self._faults and self.rng.random() < p

    def generate_request(self, allow_wait: bool = True, repeat_mid: Optional[str] = None) -> Generated:
        """A random request and the answers the model accepts for it. About half the
        requests only vary in ways the grammar allows; the rest also contain faults."""
        rng = self.rng
        m   = RequestModel()
        self._faults = rng.random() < 0.5
        if not self._faults:
            m.note("no deliberate faults")

        method, persist_version, request_line = self._gen_request_line(m)

        groups: list[list[str]] = []       # header lines; the order inside a group is kept
        groups.append(self._gen_host(m, persist_version))
        ct_lines, charset, ct_certain = self._gen_content_type(m)
        groups.append(ct_lines)
        body, mid = self._gen_body(m, repeat_mid, charset, ct_certain)
        groups.append(self._gen_content_length(m, len(body), allow_wait))
        conn_lines, close = self._gen_connection(m, persist_version)
        groups.append(conn_lines)
        if self.fault(0.06):
            te = rng.choice(["chunked", "Chunked", "identity", "gzip, chunked"])
            groups.append([f"{self.maybe_rcase('Transfer-Encoding')}: {te}"])
            m.must(f"Transfer-Encoding: {te}", 501)
        for _ in range(rng.choices([0, 1, 2, 4, 8], [40, 25, 15, 12, 8])[0]):
            groups.append([f"{self.rand_header_name()}:{self.ows()}{self.rand_value(0, 60)}{self.ows()}"])
        first_line_ws = False
        if self.fault(0.25):
            corrupted, first_line_ws = self._gen_corruption(m)
            if corrupted:
                groups.append(corrupted)

        # random interleaving that keeps the order of lines inside each group
        lines = []
        groups = [list(g) for g in groups if g]
        while groups:
            g = rng.choice(groups)
            lines.append(g.pop(0))
            if not g:
                groups.remove(g)
        if first_line_ws:
            lines.insert(0, f"{rng.choice([' ', chr(9)])}X-Indented: 1")

        eol = "\r\n"
        if self.fault(0.05):
            eol = "\n"
            m.may("LF line endings")
        leading = ""
        if self.fault(0.04):
            leading = rng.choice(["\r\n", "\r\n\r\n"])
            m.may("empty line before the request line")

        head = leading + request_line + eol + "".join(line + eol for line in lines) + eol
        payload = head.encode("latin-1") + body

        statuses, allow_timeout = m.outcome()
        exp = Expect(statuses, allow_timeout=allow_timeout, msg_id=mid, close=close)
        return Generated(payload, exp, m.notes)

    def _gen_body(self, m: RequestModel, repeat_mid: Optional[str], charset: Optional[str],
                  ct_certain: bool) -> tuple[bytes, Optional[str]]:
        """Returns (body, MessageID a 200 must relate to). Without faults the encoding of
        the body agrees with the charset and the XML declaration."""
        rng  = self.rng
        mid  = repeat_mid or new_msg_id()
        kind = "get"
        if repeat_mid:
            m.must("repeated MessageID")
        elif self.fault(0.15):
            kind = rng.choice(["probe", "notsoap", "truncated"])
        if kind == "probe":
            body = make_probe(mid)
            m.must("Probe over HTTP")
        elif kind == "notsoap":
            body = XML_DECL + b"<r><x/></r>"
            m.must("XML that is not SOAP")
        else:
            body = make_wsdt_get(self.endpoint_id, mid)

        q = rng.choice(['"', "'"])
        def decl(enc: Optional[str], standalone: Optional[str] = None) -> bytes:
            s = f"<?xml version={q}1.0{q}"
            if enc:
                s += f" encoding={q}{enc}{q}"
            if standalone:
                s += f" standalone={q}{standalone}{q}"
            return (s + "?>").encode()
        decls = [
            (lambda: decl(self.maybe_rcase("utf-8")),      "utf-8",      50),
            (lambda: b"",                                  None,         15),
            (lambda: decl(None),                           None,         10),
            (lambda: decl(self.maybe_rcase("ISO-8859-1")), "iso-8859-1", 10),
            (lambda: decl(self.maybe_rcase("US-ASCII")),   "us-ascii",   5),
            (lambda: decl(None, "yes"),                    None,         5),
            (lambda: decl("utf-8", "no"),                  "utf-8",      5),
        ]
        make_decl, decl_enc, _ = rng.choices(decls, [d[2] for d in decls])[0]
        decl_bytes = make_decl()
        body = with_xml_decl(body, decl_bytes)
        m.note(f"XML declaration {decl_bytes.decode()!r}")

        # RFC 7303: the charset parameter takes precedence over the XML declaration
        enc = (charset or decl_enc or "utf-8").lower()
        valid_contents = {"utf-8": ["ascii", "utf8"], "iso-8859-1": ["ascii", "latin1", "utf8"],
                          "us-ascii": ["ascii"]}.get(enc, ["ascii"])
        if self._faults:
            content = rng.choices(["ascii", "latin1", "utf8"], [50, 25, 25])[0]
            bom = rng.random() < 0.08
        else:
            content = rng.choice(valid_contents)
            bom = enc == "utf-8" and decl_enc in (None, "utf-8") and rng.random() < 0.08
        if content == "latin1":
            body = with_comment(body, b"caf\xe9")
            m.note("Latin-1 é in body")
        elif content == "utf8":
            body = with_comment(body, b"caf\xc3\xa9")
            m.note("UTF-8 é in body")
        if bom:
            body = b"\xef\xbb\xbf" + body
            m.note("UTF-8 BOM")

        if ct_certain and not m.hard:
            if bom and enc != "utf-8":
                m.may("BOM with a non-UTF-8 charset or declaration")
            elif enc not in KNOWN_CHARSETS:
                m.may(f"unknown charset {enc}")
            elif content not in valid_contents:
                m.must(f"{content} body decoded as {enc}")

        if kind == "truncated":
            body = body[:rng.randint(1, len(body) - 1)]
            m.must("truncated XML")
        return body, (mid if kind == "get" else None)

    def _gen_request_line(self, m: RequestModel) -> tuple[str, str, str]:
        """Returns (method, version for persistence rules, request line)."""
        rng = self.rng

        # method
        if self.fault(0.1):
            if rng.random() < 0.3:
                method = self.rand_token(30, 60)
                m.may("very long method")
            else:
                bad = rng.choice(SEPARATORS + "\x00\x01\x7f\xe9")
                base = rng.choice(["POST", self.rand_token(1, 6)])
                pos = rng.randint(0, len(base))
                method = base[:pos] + bad + base[pos:]
                m.bad_line(f"method {method!r}")
        else:
            r = rng.random()
            if r < 0.94:
                method = "POST"
            elif r < 0.97:
                method = rng.choice(["GET", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH", "TRACE"])
            elif r < 0.98:
                method = rng.choice(["post", "Post", "pOST", "POSTS", "POS"])
            else:
                method = self.rand_token(1, 8)
                while method == "POST":
                    method = self.rand_token(1, 8)
        if method != "POST":
            m.note(f"method {method[:20]!r}")
            m.route = set(NOT_ALLOWED)

        # request target
        target, target_route = self._gen_target(m)
        if method == "POST":
            m.route = target_route

        # version
        persist_version = "1.1"
        if self.fault(0.12):
            r = rng.random()
            if r < 0.25:
                version = f"HTTP/1.{rng.randint(2, 9)}"
                m.may(version)        # RFC 9110 2.5: SHOULD be treated as the highest supported 1.x
            elif r < 0.5:
                version = rng.choice(["HTTP/2.0", "HTTP/0.9", "HTTP/3.0", "HTTP/9.9", "HTTP/0.0"])
                m.unsupported = True
                m.note(version)
            else:
                version = rng.choice(["HTTP/1", "HTTP/1.", "HTTP/.1", "http/1.1", "Http/1.1", "HTTP/1.1.1",
                                      "HTTP/11", "HTTP/1.01", "HTTP/01.1", "HTTP/1.1x", "HTTPS/1.1",
                                      "HTTP\\1.1", "HTTP/1,1", "HTTP/a.b", ""])
                m.bad_line(f"version {version!r}")
        elif rng.random() < 0.7:
            version = "HTTP/1.1"
        else:
            version, persist_version = "HTTP/1.0", "1.0"
            m.note("HTTP/1.0")

        # separators: RFC 9112 3 allows recipients to split on any whitespace
        sep1, sep2, trail = " ", " ", ""
        if self.fault(0.06):
            which = rng.randint(0, 2)
            ws = rng.choice(["  ", "\t", " \t"])
            if which == 0:
                sep1 = ws
            elif which == 1:
                sep2 = ws
            else:
                trail = rng.choice([" ", "\t"])
            m.may("non-standard whitespace in the request line")

        if version:
            line = f"{method}{sep1}{target}{sep2}{version}{trail}"
        else:
            line = f"{method}{sep1}{target}{trail}"
        return method, persist_version, line

    def _gen_target(self, m: RequestModel) -> tuple[str, set[int]]:
        rng = self.rng
        P   = self.path
        if self.fault(0.1):
            r = rng.randint(0, 6)
            if r == 0:
                t = rng.choice(["*", self.target.host_header()])
                m.may(f"target {t!r}")
                return t, {404}
            if r == 1:
                m.may("fragment in target")
                return f"{P}#{self.rand_token(1, 5)}", {200, 404}
            if r == 2:
                m.may("non-ASCII byte in target")
                return P + chr(rng.randint(0x80, 0xFF)), {404}
            if r == 3:
                m.may("very long target", 414)
                return "/" + "a" * rng.randint(3000, 7000), {404}
            if r == 6:
                m.bad_line("empty target")
                return "", {400}
            c = chr(rng.choice([0x00, 0x01, 0x09, 0x0A, 0x0D, 0x1F, 0x7F, 0x20]))
            i = rng.randint(1, len(P))
            m.bad_line(f"{c!r} in target")
            return P[:i] + c + P[i:], {400}
        r = rng.random()
        if r < 0.9:
            return P, {200}
        if r < 0.95:
            t = rng.choice([P + "/", P + "/x", "/", "/" + "".join(rng.choice(UNRESERVED) for _ in range(12)),
                            P[:-1], P + "x", P.swapcase() if P.swapcase() != P else P + "y"])
            m.note(f"other target {t!r}")
            return t, {404}
        kind = rng.randint(0, 2)
        if kind == 0:
            t = f"{P}?{self.rand_token(1, 5)}={self.rand_token(0, 5)}"
        elif kind == 1:
            idxs = [i for i, c in enumerate(P) if i > 0 and c in UNRESERVED]
            if not idxs:
                return P, {200}
            i = rng.choice(idxs)
            hexc = f"%{ord(P[i]):02X}"
            t = P[:i] + (hexc if rng.random() < 0.5 else hexc.lower()) + P[i + 1:]
        else:
            t = f"http://{self.target.host_header()}{P}"
        m.note(f"equivalent or near-equivalent target {t!r}")
        return t, {200, 404}

    def _gen_host(self, m: RequestModel, persist_version: str) -> list[str]:
        rng  = self.rng
        name = self.maybe_rcase("Host")
        hv   = self.target.host_header()
        if self.fault(0.1):
            r = rng.randint(0, 2)
            if r == 0:
                if persist_version != "1.0":
                    m.may("no Host")      # RFC requires a 400; wsddn does not check Host
                return []
            if r == 1:
                m.may("two Host headers")
                return [f"{name}: {hv}", f"{name}: {rng.choice([hv, 'example.com'])}"]
            m.may("invalid Host")
            return [f"{name}: {rng.choice(['bad host!', 'a b', '[::1', 'x:y:z'])}"]
        if persist_version == "1.0" and rng.random() < 0.3:
            return []                     # Host is optional in HTTP/1.0
        return [f"{name}:{self.ows()}{hv}{self.ows()}"]

    def _gen_content_length(self, m: RequestModel, length: int, allow_wait: bool) -> list[str]:
        rng  = self.rng
        name = self.maybe_rcase("Content-Length")
        def line(v: str) -> str:
            return f"{name}:{self.ows()}{v}{self.ows()}"
        lines = []
        if self.fault(0.3):
            r = rng.randint(0, 8)
            if r == 0:
                m.must("no Content-Length")
                return []
            if r == 1:
                m.must("Content-Length: 0")
                value = "0"
            elif r == 2:
                value = str(MAX_CONTENT_LEN + rng.randint(1, 10**6))
                m.must("Content-Length over the limit")
            elif r == 3:
                value = str(rng.randint(1, length - 1))
                m.must("Content-Length shorter than the body")
            elif r == 4 and allow_wait:
                value = str(length + rng.randint(1, 500))
                m.waiting = True
                m.note("Content-Length longer than the body")
            elif r == 5:
                value = f"{length},{self.ows()}{length}"
                m.may("Content-Length list of identical values")   # RFC 9110 8.6 allows accepting it
            elif r == 6:
                value = f"{length}, {length + rng.randint(1, 9)}"
                m.must("Content-Length list of different values")
            elif r == 7:
                earlier = rng.choice(["abc", "", "-1", "1 2"])
                m.may(f"earlier invalid Content-Length {earlier!r}")
                lines.append(line(earlier))
                value = str(length)
            else:
                value = rng.choice([f"+{length}", f"-{length}", f"{length} {length}", f"0x{length:x}", "",
                                    f"{length};", f"{length}.0", "abc", f"{length}e0",
                                    "99999999999999999999999999"])
                m.must(f"Content-Length {value!r}")
        else:
            value = str(length)
            if rng.random() < 0.08:
                value = "0" * rng.randint(1, 5) + value
                m.note("leading zeros in Content-Length")
            if rng.random() < 0.05:
                lines.append(line(str(rng.randint(0, 5000))))
                m.note("earlier Content-Length (last wins)")
        lines.append(line(value))
        return lines

    def _gen_content_type(self, m: RequestModel) -> tuple[list[str], Optional[str], bool]:
        """Returns (header lines, charset, whether the charset is certain)."""
        rng  = self.rng
        name = self.maybe_rcase("Content-Type")
        if rng.random() < 0.12:
            m.note("no Content-Type")
            return [], None, True

        certain = True
        if self.fault(0.15):
            if rng.random() < 0.6:
                mt = rng.choice(["text/xml", "application/xml", "text/plain", "application/soap",
                                 "application/soap+xmlx", "soap+xml/application", "application/*",
                                 "*/*", "multipart/related", "application/xop+xml"])
                m.must(f"media type {mt}")
            else:
                mt, must = rng.choice([("application / soap+xml", False), ("application/", True),
                                       ("/soap+xml", True), ("application//soap+xml", False),
                                       ("application/soap+xml/x", False), ("application/ soap+xml", False),
                                       ("application /soap+xml", False), ("application", True)])
                if must:
                    m.must(f"malformed media type {mt!r}")
                else:
                    m.may(f"malformed media type {mt!r}")
                certain = False
        else:
            mt = self.maybe_rcase("application/soap+xml")

        value   = mt
        charset = None
        nparams = rng.choices([0, 1, 2, 3], [35, 40, 15, 10])[0]
        for i in range(nparams):
            if rng.random() < 0.05:
                value += self.ows() + ";"            # an empty parameter is allowed by the grammar
            value += self.ows() + ";" + self.ows()
            if i == 0:
                if self.fault(0.2):
                    pname = rng.choice(["action", "type", "boundary", "foo", "charsets", "char-set",
                                        self.rand_token(1, 8)])
                    if pname.lower() == "charset":
                        pname = "x" + pname
                    text, _ = self._gen_param(pname, self.rand_token(1, 10), token_value=False)
                    m.must(f"first Content-Type parameter is {pname}")
                else:
                    known = [c for c in CHARSET_VALUES if c.lower() in KNOWN_CHARSETS]
                    cs = rng.choice(CHARSET_VALUES if self._faults else known)
                    text, ok = self._gen_param(self.maybe_rcase("charset"), cs, token_value=True)
                    if ok:
                        charset = cs
                    else:
                        m.may("malformed charset parameter")
                        certain = False
                    m.note(f"charset {cs}")
            else:
                pname = self.rand_token(1, 10)
                if pname.lower() == "charset":
                    pname = "x" + pname
                text, ok = self._gen_param(pname, self.rand_value(0, 20), token_value=False)
                if not ok:
                    m.may("malformed later Content-Type parameter")
            value += text
        if rng.random() < 0.05:
            value += self.ows() + ";"                # trailing empty parameter

        lines = []
        if rng.random() < 0.05:
            earlier = rng.choice(["text/plain", "application/xml", "application/soap+xml; charset=bogus",
                                  "application/soap+xml; action=x"])
            lines.append(f"{name}: {earlier}")
            m.note(f"earlier Content-Type {earlier!r} (last wins)")
        lines.append(f"{name}:{self.ows()}{value}{self.ows()}")
        return lines, charset, certain

    def _gen_param(self, name: str, value: str, token_value: bool) -> tuple[str, bool]:
        """parameter = name "=" ( token / quoted-string ). Returns (text, valid)."""
        rng = self.rng
        if self.fault(0.1):
            bad = rng.choice([f"{name} = {value}", f"{name}= {value}", f"{name} ={value}",
                              f'{name}="{value}', f"{name}", f"{name}="])
            return bad, False
        is_token = token_value and value != "" and all(c in TCHARS for c in value)
        if is_token and rng.random() < 0.6:
            return f"{name}={value}", True
        return f"{name}={self.quoted(value)}", True

    def _gen_connection(self, m: RequestModel, persist_version: str) -> tuple[list[str], Optional[bool]]:
        rng = self.rng
        if rng.random() >= 0.45:
            return [], persistence_closes(persist_version, [])
        lines, all_tokens, last_tokens = [], [], []
        for _ in range(1 if rng.random() < 0.9 else 2):
            tokens = rng.sample(CONNECTION_TOKENS, k=rng.randint(1, 3))
            value  = tokens[0]
            for tok in tokens[1:]:
                value += rng.choice([",", ", ", " ,", ",\t", ", ,", ",,"]) + tok   # empty elements are allowed
            if rng.random() < 0.1:
                value = ", " + value
            lines.append(f"{self.maybe_rcase('Connection')}:{self.ows()}{value}{self.ows()}")
            all_tokens  += tokens
            last_tokens  = tokens
            m.note(f"Connection: {value}")
        combined = persistence_closes(persist_version, all_tokens)     # RFC: field lines combine
        last     = persistence_closes(persist_version, last_tokens)    # wsddn: last one wins
        return lines, (combined if combined == last else None)

    def _gen_corruption(self, m: RequestModel) -> tuple[list[str], bool]:
        """A syntax error in a header line of no significance. Returns (lines, first line indented)."""
        rng   = self.rng
        name  = self.rand_header_name()
        value = self.rand_value(1, 30) or "v"
        kind  = rng.randint(0, 9)
        if kind == 0:
            m.must("whitespace between header name and colon")
            return [f"{name}{rng.choice([' ', chr(9)])}: {value}"], False
        if kind == 1:
            c = rng.choice(SEPARATORS.replace(":", "") + " ")
            i = rng.randint(0, len(name))
            m.must(f"{c!r} in a header name")
            return [f"{name[:i]}{c}{name[i:]}: {value}"], False
        if kind == 2:
            m.must("non-ASCII byte in a header name")
            return [f"{name}{chr(rng.randint(0x80, 0xFF))}: {value}"], False
        if kind == 3:
            m.must("empty header name")
            return [f": {value}"], False
        if kind == 4:
            m.must("header line without colon")
            return [rng.choice([name, f"{name} {value}"])], False
        if kind in (5, 6):
            c = rng.choice(["\x00", "\r", "\n"])
            i = rng.randint(1, len(value))
            # RFC 9110 5.5: reject, or replace with SP
            m.may(f"{c!r} in a header value")
            return [f"{name}: {value[:i]}{c}x{value[i:]}"], False
        if kind == 7:
            c = chr(rng.choice(OTHER_CTLS))
            i = rng.randint(0, len(value))
            m.may(f"{c!r} in a header value")       # RFC 9110 5.5: MAY retain
            return [f"{name}: {value[:i]}{c}{value[i:]}"], False
        if kind == 8:
            m.may("obs-fold")                       # RFC 9112 5.2: reject or replace with SP
            return [f"{name}: {value}", f"{rng.choice([' ', chr(9)])}{self.rand_value(1, 20) or 'x'}"], False
        m.may("whitespace before the first header")  # RFC 9112 2.2: reject or ignore the line
        return [], True

    # ── UDP message generator ─────────────────────────────────
    @property
    def types(self) -> list[tuple[str, str]]:
        """The types the server advertises, from its answer to a Probe."""
        if self._types is None:
            self._types = [(WSDP_NS, "Device")]
            mid = new_msg_id()
            for r in udp_collect(self.target, [make_probe(mid)], self.timeout, want=mid) or []:
                if relates_to(r) == mid:
                    types = resolve_qnames(ET.fromstring(r).findtext(f".//{{{WSD_NS}}}Types") or "",
                                           xml_namespaces(r))
                    if types:
                        self._types = types
        return self._types

    def ws_around(self, s: str) -> str:
        w = lambda: self.rng.choice([" ", "\t", "\n", "  ", " \n "])
        r = self.rng.random()
        return (w() if r < 0.7 else "") + s + (w() if r > 0.3 else "")

    def xml_name(self) -> str:
        while True:
            n = self.rng.choice(NAME_START) + "".join(self.rng.choice(NAME_CHARS)
                                                      for _ in range(self.rng.randint(0, 12)))
            if not n.lower().startswith("xml"):
                return n

    def xml_text(self, lo: int, hi: int) -> str:
        chars = SAFE_TEXT + NON_ASCII
        return "".join(self.rng.choice(chars) for _ in range(self.rng.randint(lo, hi)))

    def ext_attr(self) -> tuple:
        return (self.rng.choice(OTHER_NS), self.xml_name(), self.xml_text(0, 15))

    def ext_element(self) -> El:
        rng = self.rng
        children = []
        r = rng.random()
        if r < 0.5:
            children.append(self.xml_text(0, 20))
        elif r < 0.7:
            children.append(El(rng.choice(OTHER_NS), self.xml_name(), [], [self.xml_text(0, 10)]))
        attrs = [self.ext_attr()] if rng.random() < 0.3 else []
        return El(rng.choice(OTHER_NS), self.xml_name(), attrs, children)

    def generate_udp(self, repeat_mid: Optional[str] = None,
                     multicast: Optional[bool] = None) -> UdpGenerated:
        """A random WS-Discovery datagram and what the model expects for it. As with
        HTTP, about half the messages only vary in ways the specifications allow."""
        rng = self.rng
        self._faults = rng.random() < 0.5
        kind = rng.choices(["Probe", "Resolve", "other"], [50, 38, 12])[0]
        m = UdpModel({"Probe": [PROBE_MATCHES], "Resolve": [RESOLVE_MATCHES]}.get(kind, []))
        if not self._faults:
            m.note("no deliberate faults")
        probed = []
        if kind == "Probe":
            body, probed = self._gen_probe_body(m)
            action = f"{WSD_NS}/Probe"
        elif kind == "Resolve":
            body   = self._gen_resolve_body(m)
            action = f"{WSD_NS}/Resolve"
        else:
            kind, action, body = self._gen_other_body(m)
        mid = repeat_mid or new_msg_id()
        headers, correlate = self._gen_udp_headers(m, kind, action, mid, repeat_mid is not None)
        payload = self._gen_udp_bytes(m, self._gen_envelope(m, headers, body))
        if multicast is None:   # only messages wsddn answers: nothing fake is announced to the network
            multicast = kind in ("Probe", "Resolve") and self.target.can_multicast and rng.random() < 0.3
        if multicast:
            m.note("multicast")
        return UdpGenerated(payload, m, correlate, multicast, probed)

    def _gen_udp_headers(self, m: UdpModel, kind: str, action: str, mid: str,
                         repeat: bool) -> tuple[list, set]:
        rng = self.rng
        blocks = []

        actions = [action]
        if kind in ("Probe", "Resolve") and self.fault(0.15):
            v = rng.choice(["missing", "other", "case", "space", "twice", "mismatch"])
            if v == "missing":
                actions = []
                m.must("no Action")
            elif v == "other":
                actions = [rng.choice([f"{WSD_NS}/Hello", f"{WSD_NS}/Bye", f"{WSD_NS}/{kind}Matches",
                                       f"{WSDT_NS}/Get", f"{WSD_NS}/{kind}x", f"urn:x-fuzz:{self.xml_name()}"])]
                m.must(f"Action {actions[0]}")
            elif v == "case":
                i = action.rfind("/") + 1
                j = rng.randrange(i, len(action))
                actions = [action[:j] + action[j].swapcase() + action[j + 1:]]
                m.must(f"Action {actions[0]}")
            elif v == "space":
                actions = [self.ws_around(action)]
                m.may("whitespace around the Action")
            elif v == "twice":
                actions = [action, action]
                m.may("two Action headers")
            else:
                other = "Resolve" if kind == "Probe" else "Probe"
                actions = [f"{WSD_NS}/{other}"]
                m.replies.add(PROBE_MATCHES if other == "Probe" else RESOLVE_MATCHES)
                m.may(f"Action is {other}, the body is {kind}")
        for a in actions:
            attrs = []
            if rng.random() < 0.15:
                attrs.append((SOAP_NS, "mustUnderstand", rng.choice(["true", "1"])))
                m.note("mustUnderstand on Action")
            blocks.append(El(WSA_NS, "Action", attrs, [a]))

        mids, correlate, exact = [mid], {mid}, True
        if self.fault(0.1):
            v = rng.choice(["missing", "empty", "space", "twice"])
            exact = False
            if v == "missing":
                mids, correlate = [], set()
                m.may("no MessageID")
            elif v == "empty":
                mids, correlate = [""], set()
                m.may("empty MessageID")
            elif v == "space":
                mids = [self.ws_around(mid)]
                m.may("whitespace around the MessageID")
            else:
                other = new_msg_id()
                mids, correlate = [mid, other], {mid, other}
                m.may("two MessageID headers")
        if repeat and correlate:
            (m.must if exact else m.may)("MessageID of the previous message")
        blocks += [El(WSA_NS, "MessageID", [], [x]) for x in mids]

        to = [DISCOVERY_URN]
        if self.fault(0.08):
            if rng.random() < 0.5:
                to = []
                m.may("no To")
            else:
                to = [rng.choice([self.endpoint_id, ANONYMOUS, f"urn:x-fuzz:{self.xml_name()}"])]
                m.may(f"To {to[0]}")
        blocks += [El(WSA_NS, "To", [], [x]) for x in to]

        if rng.random() < 0.15:
            blocks.append(El(WSA_NS, "ReplyTo", [], [El(WSA_NS, "Address", [], [ANONYMOUS])]))
            m.note("ReplyTo anonymous")
        elif self.fault(0.05):
            blocks.append(El(WSA_NS, "ReplyTo", [], [El(WSA_NS, "Address", [], ["soap.udp://192.0.2.1:3702"])]))
            m.may("ReplyTo another address")

        if kind not in ("Probe", "Resolve"):
            blocks.append(El(WSD_NS, "AppSequence", [(None, "InstanceId", str(rng.randint(1, 2**31))),
                                                     (None, "MessageNumber", str(rng.randint(1, 1000)))]))
            if kind.endswith("Matches"):
                blocks.append(El(WSA_NS, "RelatesTo", [], [new_msg_id()]))

        for _ in range(rng.choices([0, 1, 2], [65, 25, 10])[0]):
            blocks.append(self._gen_extension_header(m))
        rng.shuffle(blocks)
        return blocks, correlate

    def _gen_extension_header(self, m: UdpModel) -> El:
        """An unknown header block. wsddn ignores mustUnderstand, whatever the role."""
        rng = self.rng
        attrs = []
        v = rng.choice(["plain", "mustUnderstand", "mustUnderstand false", "invalid mustUnderstand"])
        if v == "mustUnderstand":
            attrs.append((SOAP_NS, "mustUnderstand", rng.choice(["true", "1"])))
        elif v == "mustUnderstand false":
            attrs.append((SOAP_NS, "mustUnderstand", rng.choice(["false", "0"])))
        elif v == "invalid mustUnderstand":
            attrs.append((SOAP_NS, "mustUnderstand", rng.choice(["yes", "2", "TRUE", ""])))
        role = rng.choice([None, None, ROLE_ULTIMATE, ROLE_NEXT, ROLE_NONE, "urn:x-fuzz:role"])
        if role:
            attrs.append((SOAP_NS, "role", role))
        m.note(f"unknown header ({v}, role {role})")
        if rng.random() < 0.2:
            attrs.append((SOAP_NS, "relay", rng.choice(["true", "false", "1", "0"])))
        el = self.ext_element()
        el.attrs = attrs + el.attrs
        return el

    def _gen_probe_body(self, m: UdpModel) -> tuple[list, list]:
        rng = self.rng
        children, probed = [], []
        types_el = scopes_el = None
        if rng.random() < 0.88:
            names  = [rng.choice(self.types) for _ in range(rng.choices([0, 1, 2, 3], [5, 60, 30, 5])[0])]
            probed = list(names)
            if not names:
                m.note("empty Types")
            if self.fault(0.25):
                pos = rng.randint(0, len(names))
                if rng.random() < 0.6:
                    ns, local = rng.choice(self.types)
                    other = rng.choice([(ns, local + "x"), (ns, local.lower()), (rng.choice(OTHER_NS), local),
                                        (WSDP_NS, "Printer")])
                    if other not in self.types:
                        names.insert(pos, other)
                        m.must(f"probes for type {{{other[0]}}}{other[1]}")
                else:
                    bad = rng.choice([f"undeclared{rng.randint(0, 99)}:Device", "a:b:c", ":Device", "1x:Device"])
                    names.insert(pos, bad)
                    m.must(f"Types has {bad!r}")
            attrs = [self.ext_attr()] if rng.random() < 0.1 else []
            types_el = El(WSD_NS, "Types", attrs, [QNames(names)])
            children.append(types_el)
        else:
            m.note("no Types")

        if rng.random() < 0.12 or self.fault(0.1):
            attrs, scopes = [], []
            if rng.random() < 0.5:
                attrs.append((None, "MatchBy", rng.choice(MATCH_BY)))
            if self.fault(0.6):
                if rng.random() < 0.4:
                    attrs = [(None, "MatchBy", f"urn:x-fuzz:{self.xml_name()}")]
                    m.may("unknown MatchBy")
                else:
                    scopes = [f"urn:x-fuzz:{self.xml_name()}" for _ in range(rng.randint(1, 3))]
                    m.must("Scopes the target does not have")
            if not scopes:
                m.note("empty Scopes")
            text = " ".join(scopes)
            scopes_el = El(WSD_NS, "Scopes", attrs, [text] if text or rng.random() < 0.5 else [])
            children.append(scopes_el)
            if types_el is not None and self.fault(0.1):
                children = [scopes_el, types_el]
                m.may("Scopes before Types")

        if rng.random() < 0.15:
            children.append(self.ext_element())
            m.note("extension element in Probe")
        if self.fault(0.05):
            children.append(El(WSD_NS, self.xml_name()))
            m.may("unknown element in the discovery namespace")
        attrs = [self.ext_attr()] if rng.random() < 0.1 else []
        return [El(WSD_NS, "Probe", attrs, children)], probed

    def _gen_resolve_body(self, m: UdpModel) -> list:
        rng = self.rng
        address, has_address, eprs = self.endpoint_id, True, 1
        extras = []
        if rng.random() < 0.1:
            extras.append(El(WSA_NS, "ReferenceParameters", [], [self.ext_element()]))
            m.note("ReferenceParameters")
        if rng.random() < 0.1:
            extras.append(self.ext_element())
            m.note("extension element in EndpointReference")
        if self.fault(0.3):
            v = rng.choice(["other", "uuid case", "scheme case", "space", "empty",
                            "no address", "no epr", "reference properties", "two eprs"])
            if v == "other":
                address = new_msg_id()
                m.must("Resolve for another endpoint")
            elif v == "uuid case":
                address = "urn:uuid:" + address.removeprefix("urn:uuid:").upper()
                if address != self.endpoint_id:
                    m.may("endpoint UUID in upper case")
            elif v == "scheme case":
                address = rng.choice(["URN:UUID:", "urn:UUID:", "Urn:uuid:"]) + address.removeprefix("urn:uuid:")
                m.may(f"address {address}")
            elif v == "space":
                address = self.ws_around(address)
                m.may("whitespace around the Address")
            elif v == "empty":
                address = ""
                m.must("empty Address")
            elif v == "no address":
                has_address = False
                m.must("EndpointReference has no Address")
            elif v == "no epr":
                eprs = 0
                m.must("Resolve has no EndpointReference")
            elif v == "reference properties":
                extras.insert(0, El(WSA_NS, "ReferenceProperties", [], [self.ext_element()]))
                m.may("EndpointReference has ReferenceProperties")
            else:
                eprs = 2
                m.may("two EndpointReferences")
        epr = El(WSA_NS, "EndpointReference", [],
                 ([El(WSA_NS, "Address", [], [address])] if has_address else []) + extras)
        children = [epr] * eprs
        if rng.random() < 0.1:
            children.append(self.ext_element())
            m.note("extension element in Resolve")
        attrs = [self.ext_attr()] if rng.random() < 0.1 else []
        return [El(WSD_NS, "Resolve", attrs, children)]

    def _gen_other_body(self, m: UdpModel) -> tuple[str, str, list]:
        """A message wsddn receives but does not answer."""
        rng  = self.rng
        name = rng.choice(["Hello", "Bye", "ProbeMatches", "ResolveMatches", "Get", "other"])
        epr  = El(WSA_NS, "EndpointReference", [],
                  [El(WSA_NS, "Address", [], [rng.choice([self.endpoint_id, new_msg_id()])])])
        info = [epr, El(WSD_NS, "Types", [], [QNames(list(self.types))]),
                El(WSD_NS, "XAddrs", [], [f"http://192.0.2.1:5357/{fresh_uuid()}"]),
                El(WSD_NS, "MetadataVersion", [], [str(rng.randint(1, 100))])]
        if name in ("Hello", "Bye"):
            action, body = f"{WSD_NS}/{name}", [El(WSD_NS, name, [], info if name == "Hello" else [epr])]
        elif name.endswith("Matches"):
            action, body = f"{WSD_NS}/{name}", [El(WSD_NS, name, [], [El(WSD_NS, name[:-2], [], info)])]
        elif name == "Get":
            action, body = f"{WSDT_NS}/Get", []
        else:
            action, body = f"urn:x-fuzz:{self.xml_name()}", [self.ext_element()]
        m.note(f"a {name} message, which gets no answer")
        return name, action, body

    def _gen_envelope(self, m: UdpModel, headers: list, body: list) -> El:
        rng = self.rng
        env_attrs, hdr_attrs, body_attrs = [], [], []
        for attrs in (env_attrs, hdr_attrs, body_attrs):
            if rng.random() < 0.08:
                attrs.append(self.ext_attr())
                m.note("extension attribute on Envelope, Header or Body")
        ns, name = SOAP_NS, "Envelope"
        header = El(SOAP_NS, "Header", hdr_attrs, headers)
        bodyel = El(SOAP_NS, "Body", body_attrs, body)
        children = [header, bodyel]
        if self.fault(0.12):
            v = rng.choice(["soap 1.1", "root", "no body", "no header", "order", "two bodies",
                            "trailing element", "unqualified attribute", "text in body"])
            if v == "soap 1.1":
                ns = header.ns = bodyel.ns = SOAP11_NS
                m.must("SOAP 1.1 envelope")
            elif v == "root":
                name = rng.choice(["envelope", "Envelop", "Body"])
                m.must(f"root element {name}")
            elif v == "no body":
                children = [header]
                m.must("no Body")
            elif v == "no header":
                children = [bodyel]
                m.must("no Header")
            elif v == "order":
                children = [bodyel, header]
                m.may("Body before Header")
            elif v == "two bodies":
                children = [header, bodyel, bodyel]
                m.may("two Bodies")
            elif v == "trailing element":
                children.append(self.ext_element())
                m.may("element after Body")
            elif v == "unqualified attribute":
                env_attrs.append((None, self.xml_name(), "x"))
                m.may("unqualified attribute on Envelope")
            else:
                bodyel.children = ["junk"] + body
                m.may("text in Body")
        return El(ns, name, env_attrs, children)

    UDP_DOC_FAULTS = ["end tag", "duplicate attribute", "undeclared prefix", "ampersand", "less-than",
                      "control character", "bad character reference", "second root", "text after root",
                      "space before declaration", "processing instruction", "XML 1.1",
                      "bad standalone", "truncated", "invalid UTF-8", "UTF-8 declared, ISO-8859-1 sent",
                      "UTF-16 without BOM"]
    UDP_MAY_FAULTS = {"undeclared prefix", "processing instruction", "XML 1.1", "UTF-16 without BOM"}

    def _gen_udp_bytes(self, m: UdpModel, root: El) -> bytes:
        rng = self.rng
        encoding = "utf-8"
        if rng.random() < 0.15:
            encoding = rng.choice(["utf-16-le", "utf-16-be", "iso-8859-1", "us-ascii"])
        utf16 = encoding.startswith("utf-16")
        fault = rng.choice(self.UDP_DOC_FAULTS) if self.fault(0.25) else None
        if fault in ("invalid UTF-8", "UTF-8 declared, ISO-8859-1 sent") and encoding != "utf-8":
            fault = None
        if fault == "UTF-16 without BOM" and not utf16:
            fault = None

        max_char = {"iso-8859-1": 0xFF, "us-ascii": 0x7F}.get(encoding, 0x10FFFF)
        if fault == "UTF-8 declared, ISO-8859-1 sent":
            max_char = 0xFF
        w    = XmlWriter(rng, max_char, non_ascii=rng.random() < 0.4)
        body = w.element(root, {}, "")
        pre, post = w.misc(0.15), w.misc(0.2)

        if encoding == "utf-8":
            label = rng.choices([None, "", "utf-8", "UTF-8", "Utf-8"], [20, 15, 30, 30, 5])[0]
        elif utf16:
            label = rng.choices([None, "UTF-16", "utf-16"], [30, 50, 20])[0]
        else:
            label = rng.choice({"iso-8859-1": ["ISO-8859-1", "iso-8859-1", "latin1"],
                                "us-ascii":   ["US-ASCII", "us-ascii"]}[encoding])
            m.may(f"{label} encoding (XML requires only UTF-8 and UTF-16)")
        if fault in ("space before declaration", "XML 1.1", "bad standalone") and label is None:
            label = ""
        decl = "" if label is None else self._xml_decl(
            label or None, version="1.1" if fault == "XML 1.1" else "1.0",
            standalone="maybe" if fault == "bad standalone" else None)
        bom = (utf16 and fault != "UTF-16 without BOM") or (encoding == "utf-8" and rng.random() < 0.15)
        m.note(f"{encoding}{' with BOM' if bom else ''}, " + (f"declaration {decl!r}" if decl else "no declaration"))
        if rng.random() < 0.05:    # wsddn accepts a DTD as an extension; nothing external is loaded
            dtd = rng.choice(["<!DOCTYPE Envelope>", "<!DOCTYPE x [<!ENTITY e 'v'>]>",
                              '<!DOCTYPE x SYSTEM "http://192.0.2.1/x.dtd">'])
            decl += dtd
            m.note(f"DTD {dtd}")

        gaps = [i + 1 for i in range(len(body) - 1) if body[i] == ">" and body[i + 1] == "<"]
        def insert(s: str):
            nonlocal body
            i = rng.choice(gaps)
            body = body[:i] + s + body[i:]

        if fault == "end tag":
            t = rng.choice(list(re.finditer(r"</[^\s>]+", body)))
            body = body[:t.end()] + "x" + body[t.end():]
        elif fault == "duplicate attribute":
            attrs = list(re.finditer(r"\s[^\s<>=\"']+\s*=\s*(\"[^\"]*\"|'[^']*')", body))
            if attrs:
                a = rng.choice(attrs)
                body = body[:a.end()] + a.group(0) + body[a.end():]
            else:
                fault = None
        elif fault == "undeclared prefix":
            insert(f"<undeclared{rng.randint(0, 99)}:x/>")
        elif fault == "ampersand":
            insert(rng.choice([" & ", "&x", "&amp"]))
        elif fault == "less-than":
            insert(rng.choice(["<1", "< x", "<<"]))
        elif fault == "control character":
            insert(chr(rng.choice([0, 1, 8, 0x0B, 0x0C, 0x1F])))
        elif fault == "bad character reference":
            insert(rng.choice(["&#0;", "&#x1;", "&#xFFFE;", "&#xD800;", "&#x110000;", "&#;", "&#xg;"]))
        elif fault == "second root":
            post += "<x/>"
        elif fault == "text after root":
            post += "junk"
        elif fault == "space before declaration":
            decl = rng.choice([" ", "\n", "\r\n"]) + decl
        elif fault == "processing instruction":
            insert(f"<?{self.xml_name()} {self.xml_name()}?>")
        text = decl + pre + body + post
        codec = "iso-8859-1" if fault == "UTF-8 declared, ISO-8859-1 sent" else encoding
        data = text.encode(codec)
        if fault == "UTF-8 declared, ISO-8859-1 sent" and max(data) < 0x80:
            fault = None    # nothing outside ASCII, so still valid UTF-8
        if fault:
            (m.may if fault in self.UDP_MAY_FAULTS else m.must)(fault)
        if bom:
            data = {"utf-8": b"\xef\xbb\xbf", "utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff"}[encoding] + data
        if fault == "truncated":
            root_end = len(data) - len(post.encode(codec))
            data = data[:rng.randrange(1, root_end)]
        elif fault == "invalid UTF-8":
            gaps = [i + 1 for i in range(len(data) - 1) if data[i:i + 2] == b"><"]
            i = rng.choice(gaps)
            data = data[:i] + rng.choice([b"\xff", b"\xc3", b"\xe2\x82", b"\xc0\xaf", b"\xed\xa0\x80"]) + data[i:]
        return data

    def _xml_decl(self, label: Optional[str], version: str = "1.0", standalone: Optional[str] = None) -> str:
        rng = self.rng
        def q(v):
            c = rng.choice("\"'")
            return c + v + c
        def eq():
            return rng.choices(["=", " = ", "= "], [85, 10, 5])[0]
        parts = [f"version{eq()}{q(version)}"]
        if label:
            parts.append(f"encoding{eq()}{q(label)}")
        if standalone is None and rng.random() < 0.1:
            standalone = rng.choice(["yes", "no"])
        if standalone:
            parts.append(f"standalone{eq()}{q(standalone)}")
        return ("<?xml" + "".join(rng.choice([" ", " ", "  ", "\t", "\n"]) + p for p in parts)
                + rng.choice(["", "", "", " "]) + "?>")

    # ── Exchange and checks ───────────────────────────────────
    def _read_and_check(self, conn: HttpConn, name: str, payload: bytes, exp: Expect,
                        notes: list[str] = (), send_error: Optional[OSError] = None,
                        half_close: bool = False) -> tuple[Optional[HttpResponse], bool]:
        """Read a response and check it. Returns (response, connection still usable)."""
        outcome, resp, detail = conn.read_response()
        problems = []
        if send_error is not None:
            problems.append(f"sending failed ({type(send_error).__name__})")
        usable = False
        if outcome == "response":
            problems += check_response(resp, exp)
            if resp.closes() or half_close:
                eof = conn.read_eof(self.timeout)
                if eof != "eof":
                    problems.append(f"connection not closed after the response ({eof})")
            else:
                usable = True
        elif not (outcome == "timeout" and exp.allow_timeout):
            problems.append(f"no response ({outcome})")
        if problems:
            self._fail(name, problems, payload, resp, detail, notes)
        return resp, usable and not problems

    def _exchange(self, name: str, payload: bytes, exp: Expect, *,
                  sender: Optional[Callable[[HttpConn], None]] = None,
                  half_close: bool = False, notes: list[str] = ()) -> Optional[HttpResponse]:
        """Send a request on a new connection, read the response and check it."""
        self._log(name, payload)
        stats.record(sent=1)
        try:
            conn = HttpConn(self.target, self.timeout)
        except OSError as e:
            stats.record(error=1)
            if self.verbose:
                print(f"  [{name}] connect failed: {e}")
            return None
        try:
            send_error = None
            try:
                if sender:
                    sender(conn)
                else:
                    conn.send(payload)
                if half_close:
                    conn.sock.shutdown(socket.SHUT_WR)
            except OSError as e:
                send_error = e
            resp, _ = self._read_and_check(conn, name, payload, exp, notes, send_error, half_close)
            return resp
        finally:
            conn.close()

    def _check_udp_replies(self, name: str, payload: bytes, replies: Optional[list[bytes]]):
        for r in replies or []:
            problems = check_udp_reply(r, self.endpoint_id)
            if problems:
                self._fail(name, problems, payload, detail=f"reply {preview(r)}")
                return

    def valid_request(self, body: bytes, version: str = "1.1", headers: list[tuple[str, str]] = (),
                      content_type: Optional[str] = "application/soap+xml",
                      content_length: Optional[int] = None) -> bytes:
        lines = [f"POST {self.path} HTTP/{version}", f"Host: {self.target.host_header()}"]
        if content_type is not None:
            lines.append(f"Content-Type: {content_type}")
        lines.append(f"Content-Length: {content_length if content_length is not None else len(body)}")
        lines += [f"{n}: {v}" for n, v in headers]
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body

    def get_golden(self) -> Optional[bytes]:
        mid  = new_msg_id()
        conn = HttpConn(self.target, self.timeout)
        try:
            conn.send(self.valid_request(make_wsdt_get(self.endpoint_id, mid), headers=[("Connection", "close")]))
            outcome, resp, _ = conn.read_response()
        finally:
            conn.close()
        if outcome == "response" and resp.status == 200:
            return normalize_get_response(resp.body)
        return None

    def health_check(self) -> list[str]:
        problems = []

        mid     = new_msg_id()
        payload = self.valid_request(make_wsdt_get(self.endpoint_id, mid), headers=[("Connection", "close")])
        try:
            conn = HttpConn(self.target, self.timeout)
        except OSError as e:
            problems.append(f"HTTP: cannot connect ({e})")
        else:
            try:
                conn.send(payload)
                outcome, resp, detail = conn.read_response()
                if outcome != "response":
                    problems.append(f"HTTP: no response to a valid Get ({outcome}) {detail}")
                else:
                    p = check_response(resp, expect(200, msg_id=mid, close=True))
                    if not p and self.golden is not None and normalize_get_response(resp.body) != self.golden:
                        p.append("Get response differs from the one at startup")
                    if not p and conn.read_eof(self.timeout) != "eof":
                        p.append("connection not closed after 'Connection: close'")
                    problems += [f"HTTP: {x}" for x in p]
            except OSError as e:
                problems.append(f"HTTP: {e}")
            finally:
                conn.close()

        udp_problem = "UDP: no reply to a valid unicast Probe"
        for _ in range(3):
            mid     = new_msg_id()
            replies = udp_collect(self.target, [make_probe(mid)], self.timeout, want=mid) or []
            match   = [r for r in replies if relates_to(r) == mid]
            if match:
                p = check_udp_reply(match[0], self.endpoint_id)
                if not p and parse_soap(match[0])[1] != PROBE_MATCHES:
                    p.append("reply to a Probe is not ProbeMatches")
                udp_problem = f"UDP: {p[0]}" if p else None
                break
        if udp_problem:
            problems.append(udp_problem)
        return problems

    # ── HTTP ──────────────────────────────────────────────────
    def _fuzz_http_generated(self):
        g = self.generate_request()
        if self.rng.random() < 0.25:
            points = self.random_split_points(g.payload)
            self._exchange("http_generated split", g.payload, g.exp, notes=g.notes,
                           sender=lambda conn: conn.send_split(g.payload, points, self.rng, 0.02))
        else:
            self._exchange("http_generated", g.payload, g.exp, notes=g.notes)

    def _fuzz_http_generated_mutated(self):
        g = self.generate_request()
        payload = self.mut.multi_mutate(g.payload, n=self.rng.randint(1, 3))
        self._exchange("http_generated_mutated", payload, EXPECT_ANY)

    def _fuzz_http_keep_alive_sequence(self):
        """Several generated requests on one connection while the server keeps it open."""
        name = "keep_alive"
        try:
            conn = HttpConn(self.target, self.timeout)
        except OSError:
            stats.record(error=1)
            return
        try:
            prev_mid = None
            count    = self.rng.randint(2, 6)
            for k in range(count):
                repeat = prev_mid if prev_mid and self.rng.random() < 0.1 else None
                g      = self.generate_request(allow_wait=False, repeat_mid=repeat)
                label  = f"{name} request {k + 1}"
                if k > 0 and self.rng.random() < 0.2:
                    time.sleep(self.rng.uniform(0, 1.0))   # idle between requests
                self._log(label, g.payload)
                stats.record(sent=1)
                send_error = None
                try:
                    if self.rng.random() < 0.25:
                        conn.send_split(g.payload, self.random_split_points(g.payload), self.rng, 0.01)
                    else:
                        conn.send(g.payload)
                except OSError as e:
                    send_error = e
                resp, usable = self._read_and_check(conn, name, g.payload, g.exp,
                                                    [f"request {k + 1} on the connection"] + g.notes, send_error)
                if not usable:
                    return
                prev_mid = g.exp.msg_id if resp is not None and resp.status == 200 else None
            state = conn.state(0.2)
            if state != "open":
                self._fail(name, [f"keep-alive connection is {state} after the last response"])
        finally:
            conn.close()

    def _fuzz_http_sanity(self):
        """A few fixed cases, so a broken generator cannot hide a broken server."""
        mid  = new_msg_id()
        body = make_wsdt_get(self.endpoint_id, mid)
        latin1 = with_xml_decl(with_comment(body, b"caf\xe9"), b"")
        standalone = with_xml_decl(body, b'<?xml version="1.0" standalone="yes"?>')
        cases = [
            ("valid",               self.valid_request(body), expect(200, msg_id=mid, close=False)),
            ("valid HTTP/1.0",      self.valid_request(body, version="1.0"), expect(200, msg_id=mid, close=True)),
            ("missing Content-Length",
                                    self.valid_request(body).replace(f"Content-Length: {len(body)}\r\n".encode(), b""),
                                    expect(400)),
            ("chunked",             self.valid_request(body, headers=[("Transfer-Encoding", "chunked")]),
                                    expect(400, 501)),
            ("ISO-8859-1 body",     self.valid_request(latin1, content_type="application/soap+xml; charset=ISO-8859-1"),
                                    expect(200, msg_id=mid, close=False)),
            ("charset with standalone declaration",
                                    self.valid_request(standalone, content_type="application/soap+xml; charset=utf-8"),
                                    expect(200, msg_id=mid, close=False)),
            ("64K header",          self.valid_request(body, headers=[("X-Big", "a" * 65536)]), expect(400, 431)),
        ]
        name, payload, exp = self.rng.choice(cases)
        self._exchange(f"http_sanity {name}", payload, exp)

    def _fuzz_http_body_mutation(self):
        base_bodies = [
            make_wsdt_get(self.endpoint_id),
            make_probe(),
            make_resolve(self.endpoint_id),
        ]
        body    = self.mut.multi_mutate(self.rng.choice(base_bodies),
                                        n=self.rng.randint(1, 6))
        body    = body[:MAX_CONTENT_LEN]
        self._exchange("http_body", self.valid_request(body), expect(200, 400))

    def _fuzz_http_pipeline(self):
        """Several requests in one write. The server must answer requests that arrive
        separately and refuse with a 400 once it sees bytes after a complete request."""
        n    = self.rng.randint(2, 15)
        mids = [new_msg_id() for _ in range(n)]
        payload = b"".join(self.valid_request(make_wsdt_get(self.endpoint_id, m),
                                              headers=[("Connection", "keep-alive")]) for m in mids)
        name = "http_pipeline"
        self._log(name, payload)
        stats.record(sent=1)
        try:
            conn = HttpConn(self.target, self.timeout)
        except OSError:
            stats.record(error=1)
            return
        try:
            try:
                conn.send(payload)
            except OSError as e:
                self._fail(name, [f"sending failed ({type(e).__name__})"], payload)
                return
            answered = 0
            while answered < n:
                outcome, resp, detail = conn.read_response()
                if outcome != "response":
                    self._fail(name, [f"no response after {answered} of {n} requests were answered ({outcome})"],
                               payload, detail=detail)
                    return
                if resp.status == 200:
                    problems = check_response(resp, expect(200, msg_id=mids[answered], close=False))
                    answered += 1
                else:
                    problems = check_response(resp, expect(400))
                    if not problems and conn.read_eof(self.timeout) != "eof":
                        problems.append("connection not closed after refusing pipelining")
                if problems:
                    self._fail(name, problems, payload, resp)
                    return
                if resp.status != 200:
                    return
        finally:
            conn.close()

    def _fuzz_http_raw_garbage(self):
        size    = self.rng.randint(1, min(MAX_CONTENT_LEN, 4096))
        payload = bytes(self.rng.randint(0, 255) for _ in range(size))
        self._exchange("http_garbage", payload, expect(400, 404, 405, 414, 431, 501, 505, allow_timeout=True))

    def _fuzz_http_client_aborts(self):
        mid     = new_msg_id()
        payload = self.valid_request(make_wsdt_get(self.endpoint_id, mid))
        case    = self.rng.randint(0, 4)

        if case == 0:
            # Half-close after the request: the server must still answer, then close
            self._exchange("abort half-close", payload, expect(200, msg_id=mid, close=False), half_close=True)
            return

        if case == 4:
            self._lingering_close()
            return

        names = {1: "abort reset after request", 2: "abort reset mid-request", 3: "abort close without reading"}
        self._log(names[case], payload)
        stats.record(sent=1)
        try:
            conn = HttpConn(self.target, self.timeout)
        except OSError:
            stats.record(error=1)
            return
        try:
            if case == 1:
                conn.send(payload)
                conn.reset()
            elif case == 2:
                conn.send(payload[:self.rng.randint(1, len(payload) - 1)])
                conn.reset()
            else:
                conn.send(payload)
                time.sleep(0.1)
                conn.close()    # unread response in the receive buffer makes this an RST
        except OSError:
            conn.close()

    def _lingering_close(self):
        """An error response sent while the client is still sending its body: the
        server must keep reading until the client is done instead of resetting."""
        name  = "abort lingering close"
        total = self.rng.randint(64 * 1024, MAX_CONTENT_LEN)
        head  = self.valid_request(b"", content_type="text/plain", content_length=total)
        first = self.rng.randint(0, 16 * 1024)
        self._log(name, head)
        stats.record(sent=1)
        try:
            conn = HttpConn(self.target, self.timeout)
        except OSError:
            stats.record(error=1)
            return
        try:
            conn.send(head + b"a" * first)
            outcome, resp, detail = conn.read_response()
            if outcome != "response":
                self._fail(name, [f"no response ({outcome})"], head, detail=detail)
                return
            problems = check_response(resp, expect(400))
            try:
                remaining = total - first
                while remaining:
                    chunk = min(16 * 1024, remaining)
                    conn.sock.sendall(b"a" * chunk)
                    remaining -= chunk
                conn.sock.shutdown(socket.SHUT_WR)
            except OSError as e:
                problems.append(f"server reset the connection while the client was still sending ({type(e).__name__})")
            else:
                eof = conn.read_eof(self.timeout)
                if eof != "eof":
                    problems.append(f"connection not closed cleanly after the client finished sending ({eof})")
            if problems:
                self._fail(name, problems, head, resp)
        finally:
            conn.close()

    # ── UDP ───────────────────────────────────────────────────
    def _fuzz_udp_cases(self):
        """Valid and invalid-but-well-formed datagrams with known results."""
        mid   = new_msg_id()
        probe = make_probe(mid)
        cases = [
            ("valid unicast Probe",       probe, False, PROBE_MATCHES),
            ("valid multicast Probe",     probe, True,  PROBE_MATCHES),
            ("Probe with Scopes",         probe.replace(b"<wsd:Types>", b"<wsd:Scopes>x</wsd:Scopes><wsd:Types>"), False, None),
            ("Probe for another type",    probe.replace(b"wsdp:Device", b"wsdp:Printer"), False, None),
            ("Probe with foreign prefix", probe.replace(b"<wsd:Probe>", b'<wsd:Probe xmlns:foo="urn:other">')
                                               .replace(b"wsdp:Device", b"foo:Device"), False, None),
            ("valid Resolve",             make_resolve(self.endpoint_id, mid), False, RESOLVE_MATCHES),
            ("Resolve for another endpoint", make_resolve(f"urn:uuid:{fresh_uuid()}", mid), False, None),
        ]
        name, payload, multicast, want_action = self.rng.choice(cases)
        multicast = multicast and self.target.can_multicast
        name = f"udp_case {name}"
        self._log(name, payload)
        stats.record(sent=1)
        wait    = self.timeout if want_action else UDP_REPLY_WAIT
        replies = udp_collect(self.target, [payload], wait, multicast=multicast,
                              want=mid if want_action else None)
        if replies is None:
            stats.record(error=1)
            return
        matching = [r for r in replies if relates_to(r) == mid]
        if want_action is None:
            if matching:
                self._fail(name, ["server replied to a message it must ignore"], payload,
                           detail=f"reply {preview(matching[0])}")
            return
        if not matching:
            self._fail(name, ["no reply"], payload)
            return
        problems = check_udp_reply(matching[0], self.endpoint_id)
        if not problems:
            root, action, _ = parse_soap(matching[0])
            if action != want_action:
                problems.append(f"reply action is {action}, expected {want_action}")
            if want_action == RESOLVE_MATCHES:
                xaddrs = (root.findtext(f".//{{{WSD_NS}}}XAddrs") or "").split()
                if not xaddrs or urlparse(xaddrs[0]).path != self.path:
                    problems.append(f"XAddrs {xaddrs} do not point to {self.path}")
        if problems:
            self._fail(name, problems, payload, detail=f"reply {preview(matching[0])}")

    def _send_generated_udp(self, name: str, g: UdpGenerated) -> bool:
        """Send a generated datagram and check the answers. Returns whether it was answered."""
        self._log(name, g.payload)
        stats.record(sent=1)
        outcome = g.model.outcome()
        if outcome == "reply":
            wait = self.timeout
            want = next(iter(g.correlate)) if len(g.correlate) == 1 else None
        else:
            wait = UDP_MULTICAST_WAIT if g.multicast else UDP_REPLY_WAIT
            want = None
        replies = udp_collect(self.target, [g.payload], wait, multicast=g.multicast, want=want)
        if replies is None:
            stats.record(error=1)
            return False

        problems, answers = [], []
        for r in replies:
            reason = soap_fault(r)
            if reason is None:
                answers.append(r)
            elif outcome == "reply":
                problems.append(f"answered with a SOAP fault ({reason})")
        if outcome == "ignore":
            if answers:
                try:
                    action = parse_soap(answers[0])[1]
                except (ET.ParseError, ValueError):
                    action = "not SOAP"
                problems.append(f"answered a message it must ignore ({action})")
        elif answers:
            ids = set()
            for r in answers:
                try:
                    ids.add((parse_soap(r)[0].findtext(f"{{{SOAP_NS}}}Header/{{{WSA_NS}}}MessageID") or "").strip())
                except (ET.ParseError, ValueError):
                    pass
            if len(ids) > 1:
                problems.append(f"{len(ids)} different answers")
            problems += check_matches_reply(answers[0], g.model.replies, g.correlate,
                                            self.endpoint_id, self.path, g.probed)
        elif outcome == "reply" and not problems:
            problems.append("no answer")
        if problems:
            self._fail(name, problems, g.payload, notes=g.model.notes,
                       detail=f"answer {preview(replies[0])}" if replies else "")
        return bool(answers)

    def _fuzz_udp_generated(self):
        g = self.generate_udp()
        answered = self._send_generated_udp("udp_generated", g)
        # The same MessageID again: a duplicate, to be ignored
        if answered and g.model.outcome() == "reply" and len(g.correlate) == 1 and self.rng.random() < 0.15:
            g2 = self.generate_udp(repeat_mid=next(iter(g.correlate)), multicast=g.multicast)
            self._send_generated_udp("udp_generated repeat", g2)

    def _fuzz_udp_generated_mutated(self):
        g = self.generate_udp()
        payload = self.mut.multi_mutate(g.payload, n=self.rng.randint(1, 5))[:MAX_UDP_DATAGRAM]
        self._log("udp_generated_mutated", payload)
        stats.record(sent=1)
        self._check_udp_replies("udp_generated_mutated", payload,
                                udp_collect(self.target, [payload],
                                            UDP_MULTICAST_WAIT if g.multicast else UDP_REPLY_WAIT,
                                            multicast=g.multicast))

    def _fuzz_udp_raw_garbage(self):
        size    = self.rng.randint(1, MAX_UDP_DATAGRAM)
        payload = bytes(self.rng.randint(0, 255) for _ in range(size))
        self._log("udp_garbage", payload)
        stats.record(sent=1)
        replies = udp_collect(self.target, [payload], UDP_REPLY_WAIT)
        if replies:
            self._fail("udp_garbage", ["server replied to garbage"], payload, detail=f"reply {preview(replies[0])}")

    def _fuzz_udp_oversized(self):
        size  = self.rng.choice([MAX_UDP_DATAGRAM - 1, MAX_UDP_DATAGRAM,
                                  MAX_UDP_DATAGRAM + 1, 65507])
        base  = make_probe()
        payload = (base * (size // len(base) + 1))[:size]
        self._log("udp_oversized", payload)
        stats.record(sent=1)
        self._check_udp_replies("udp_oversized", payload,
                                udp_collect(self.target, [payload], UDP_REPLY_WAIT))

    # ── XML stress ────────────────────────────────────────────
    def _fuzz_xml_stress_http(self):
        case = self.rng.randint(0, 6)

        if case == 0:
            # Deeply nested elements
            depth      = self.rng.randint(100, 2000)
            open_tags  = "".join(f"<x{i}>" for i in range(depth))
            close_tags = "".join(f"</x{i}>" for i in range(depth - 1, -1, -1))
            body       = f'<?xml version="1.0"?><r>{open_tags}X{close_tags}</r>'.encode()

        elif case == 1:
            # Huge attribute value
            attr_len = self.rng.randint(10_000, MAX_CONTENT_LEN - 500)
            body = (
                f'<?xml version="1.0"?>'
                f'<soap:Envelope xmlns:soap="{SOAP_NS}">'
                f'<soap:Header attr="{"A" * attr_len}"/>'
                f'</soap:Envelope>'
            ).encode()

        elif case == 2:
            # Many attributes
            n_attrs = self.rng.randint(100, 500)
            attrs   = " ".join(f'a{i}="v{i}"' for i in range(n_attrs))
            body    = f'<?xml version="1.0"?><soap:Envelope xmlns:soap="{SOAP_NS}" {attrs}/>'.encode()

        elif case == 3:
            # Null bytes in XML
            body = bytearray(make_wsdt_get(self.endpoint_id))
            for _ in range(self.rng.randint(1, 5)):
                idx       = self.rng.randrange(len(body))
                body[idx] = 0
            body = bytes(body)

        elif case == 4:
            # Entity-like strings without DTD
            body = (
                f'<?xml version="1.0"?>'
                f'<soap:Envelope xmlns:soap="{SOAP_NS}">'
                f'<soap:Header>&amp;xxe;&amp;bomb;{"&amp;x;" * 1000}</soap:Header>'
                f'</soap:Envelope>'
            ).encode()

        elif case == 5:
            # Mismatched namespaces
            body = (
                f'<?xml version="1.0"?>'
                f'<z:Envelope xmlns:z="wrong-ns">'
                f'<z:Header><wsa:Action xmlns:wsa="{WSA_NS}">{WSDT_NS}/Get</wsa:Action></z:Header>'
                f'<z:Body/></z:Envelope>'
            ).encode()

        else:
            # Very long namespace URI
            long_ns = "http://example.com/" + "x" * 5000
            body    = f'<?xml version="1.0"?><r xmlns="{long_ns}"/>'.encode()

        body = body[:MAX_CONTENT_LEN]
        # none of these is a Get the server can answer
        self._exchange(f"xml_stress_http case {case}", self.valid_request(body), expect(400))

    def _fuzz_xml_stress_udp(self):
        case = self.rng.randint(0, 4)

        if case == 0:
            depth      = self.rng.randint(50, 500)
            open_tags  = "".join(f"<x{i}>" for i in range(depth))
            close_tags = "".join(f"</x{i}>" for i in range(depth - 1, -1, -1))
            payload    = f'<?xml version="1.0"?><r>{open_tags}X{close_tags}</r>'.encode()
        elif case == 1:
            # Huge MessageID
            payload = make_probe(msg_id="urn:uuid:" + "x" * 5000)
        elif case == 2:
            # Truncated (malformed)
            p       = make_probe()
            payload = p[:self.rng.randint(1, len(p))]
        elif case == 3:
            payload = self.mut.multi_mutate(make_probe(), n=self.rng.randint(3, 10))
        else:
            # Replay the same MessageID many times: only the first one may be answered
            mid     = new_msg_id()
            payload = make_probe(msg_id=mid)
            name    = "xml_stress_udp replay"
            self._log(name, payload)
            stats.record(sent=15)
            replies = udp_collect(self.target, [payload] * 15, UDP_REPLY_WAIT * 2,
                                  multicast=self.target.can_multicast)
            if replies is None:
                stats.record(error=1)
                return
            distinct = {r for r in replies if relates_to(r) == mid}
            if len(distinct) != 1:
                self._fail(name, [f"{len(distinct)} different replies to a repeated MessageID, expected 1"], payload)
            self._check_udp_replies(name, payload, list(distinct))
            return

        payload = payload[:MAX_UDP_DATAGRAM]
        self._log("xml_stress_udp", payload)
        stats.record(sent=1)
        self._check_udp_replies("xml_stress_udp", payload,
                                udp_collect(self.target, [payload], UDP_REPLY_WAIT,
                                            multicast=self.target.can_multicast))

    # ── Connection / resource ─────────────────────────────────
    def _fuzz_connection_flood(self):
        """Open many half-open connections without completing the request. Past the
        per-address limit the server must drop the oldest ones."""
        n     = self.rng.randint(5, 30)
        conns = []
        name  = "conn_flood"
        partial = (
            f"POST {self.path} HTTP/1.1\r\n"
            f"Host: {self.target.host_header()}\r\n"
            f"Content-Type: application/soap+xml\r\n"
        ).encode()
        try:
            for _ in range(n):
                try:
                    c = HttpConn(self.target, self.timeout)
                    c.send(partial)
                    conns.append(c)
                except OSError:
                    break
            self._log(name, f"opened {len(conns)} half-open conns".encode())
            stats.record(sent=1)
            time.sleep(self.rng.uniform(0.3, 0.6))
            states = [c.state() for c in conns]
            if "data" in states:
                self._fail(name, ["server sent data on an incomplete request"])
                return
            closed = states.count("closed")
            first_open = states.index("open") if "open" in states else len(states)
            problems = []
            if "closed" in states[first_open:]:
                problems.append("server dropped a connection newer than one it kept")
            if closed < len(conns) - MAX_CONNECTIONS_FROM_SAME_ADDRESS:
                problems.append(f"server kept more than {MAX_CONNECTIONS_FROM_SAME_ADDRESS} connections from one address")
            if conns and states[-1] != "open":
                problems.append("server dropped the newest connection")
            if problems:
                self._fail(name, problems, detail=f"states of {len(conns)} connections: {states}")
        finally:
            for c in conns:
                c.close()

    def _fuzz_slow_sender(self):
        """Send a valid request byte-by-byte, finishing within the server's time limit."""
        mid     = new_msg_id()
        payload = self.valid_request(make_wsdt_get(self.endpoint_id, mid), headers=[("Connection", "close")])
        budget  = self.rng.uniform(0.3, MAX_REQUEST_TIME * 0.5)
        weights = [self.rng.random() for _ in payload]
        scale   = budget / sum(weights)

        def sender(conn: HttpConn):
            conn.sock.settimeout(self.timeout)
            for byte, w in zip(payload, weights):
                conn.sock.send(bytes([byte]))
                time.sleep(w * scale)

        self._exchange("slow_sender", payload, expect(200, msg_id=mid, close=True), sender=sender)

    def _fuzz_slowloris(self):
        """Send a request too slowly: the server must drop it after its time limit
        (checked every MAX_REQUEST_TIME seconds) and not before."""
        name = "slowloris"
        head = f"POST {self.path} HTTP/1.1\r\nHost: {self.target.host_header()}\r\nX-Slow: ".encode()
        self._log(name, head)
        stats.record(sent=1)
        try:
            conn = HttpConn(self.target, self.timeout)
        except OSError:
            stats.record(error=1)
            return
        try:
            start     = time.monotonic()
            closed_at = None
            limit     = MAX_REQUEST_TIME * 2 + 1.5
            conn.send(head)
            while time.monotonic() - start < limit:
                state = conn.state(0.5)
                if state == "data":
                    self._fail(name, ["server sent data on an incomplete request"], head)
                    return
                if state == "closed":
                    closed_at = time.monotonic() - start
                    break
                try:
                    conn.sock.sendall(b"a")
                except OSError:
                    closed_at = time.monotonic() - start
                    break
            if closed_at is None:
                self._fail(name, [f"server did not drop a request still incomplete after {limit:.1f}s"], head)
            elif closed_at < MAX_REQUEST_TIME - 0.2:
                self._fail(name, [f"server dropped a slow request after {closed_at:.1f}s, before its {MAX_REQUEST_TIME}s limit"], head)
        finally:
            conn.close()

    def _fuzz_rst_burst(self):
        """Open a burst of connections and reset them before the server gets to them.

        The connections sit in the listen queue when the RST arrives. On macOS/BSD
        this makes accept() fail with ECONNABORTED, on Linux accept() succeeds but
        getpeername() fails with ENOTCONN.
        """
        n     = self.rng.randint(10, 100)
        socks = []
        try:
            for _ in range(n):
                try:
                    s = socket.socket(self.target.family, socket.SOCK_STREAM)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                    s.settimeout(self.timeout)
                    s.connect(self.target.addr(HTTP_PORT))
                    socks.append(s)
                except OSError:
                    break
            self._log("rst_burst", f"resetting {len(socks)} conns".encode())
            stats.record(sent=1)
        finally:
            for s in socks:
                try:
                    s.close()       # linger 0 => RST
                except OSError:
                    pass

    # ── Main loop ─────────────────────────────────────────────
    def run(self, rounds: int, check_every: int):
        print(f"  Target  : {self.target.describe()}:{HTTP_PORT} (HTTP) / {UDP_PORT} (UDP)")
        print(f"  Endpoint: {self.endpoint_id}")
        print(f"  Path    : {self.path}")
        print(f"  Rounds  : {rounds}")
        print(f"  Timeout : {self.timeout}s")
        print(f"{'─'*60}")

        for i in range(rounds):
            self.round = i + 1
            strategy = self.rng.choices(self.strategies, weights=self.weights)[0]
            try:
                strategy()
            except Exception:
                if self.verbose:
                    traceback.print_exc()
                stats.record(error=1)

            if (i + 1) % check_every == 0:
                problems = self.health_check()
                if problems:
                    print(f"\n  !! HEALTH CHECK FAILED after round {i+1} ({strategy.__name__}) !!")
                    for p in problems:
                        print(f"       - {p}")
                    print("  Last payloads:")
                    for rnd, name, payload in self.history:
                        print(f"    round {rnd} [{name}] {preview(payload, 160)}")
                    stats.record(crash=1)
                    time.sleep(2)
                    if self.health_check():
                        print("  !! Server did not recover — stopping !!")
                        break
                    print("  Server recovered")

            if (i + 1) % 50 == 0:
                pct = (i + 1) / rounds * 100
                print(f"  [{pct:5.1f}%] round {i+1}/{rounds}"
                      f"  sent={stats.sent}  errors={stats.errors}  failures={stats.failures}")

def get_local_ip() -> str:
    """Get the machine's real outbound IP (not loopback)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError as e:
        print(f"  ERROR: Cannot determine local IP address: {e}")
        print("  Is the network up?")
        sys.exit(1)

# ──────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────
def main():
    local_ip = get_local_ip()
    parser = argparse.ArgumentParser(
        description="Fuzzer for wsdd-native",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--host",    default=local_ip,
                        help="Target IPv4 or IPv6 address (IPv6 link-local needs %%scope)")
    parser.add_argument("--uuid",    default=None,
                        help="Server UUID (auto-discovered if omitted)")
    parser.add_argument("--path",    default=None,
                        help="HTTP path (auto-discovered if omitted)")
    parser.add_argument("--seed",    type=int, default=None,
                        help="RNG seed for reproducibility")
    parser.add_argument("--rounds",  type=int, default=1000)
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument("--check-every", dest="check_every", type=int, default=1,
                        help="Run the health check every N rounds")
    parser.add_argument("--local-ip", dest='local_ip', default=local_ip)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    seed = args.seed if args.seed is not None else random.randint(0, 2**32)
    rng  = random.Random(seed)

    print(f"{'─'*60}")
    print("  wsdd-native fuzzer")
    print(f"  RNG seed: {seed}  (use --seed {seed} to reproduce)")
    print(f"{'─'*60}")

    target = Target(args.host, args.local_ip)

    if args.uuid:
        endpoint_id = f"urn:uuid:{args.uuid}"
        path = args.path or resolve_path(target, endpoint_id, args.timeout)
    else:
        print("  Discovering server via UDP Probe and Resolve...")
        endpoint_id, path = discover(target, args.timeout)
        if not endpoint_id:
            print(f"\n  ERROR: No reply to a Probe from {target.describe()}")
            print("  Is wsdd-native running? Pass --uuid to skip discovery.")
            sys.exit(1)
        print(f"  Discovered endpoint: {endpoint_id}")
        path = args.path or path
    if not path:
        path = "/" + endpoint_id.removeprefix("urn:uuid:")
        print(f"  Could not resolve the HTTP path, using {path}")

    fuzzer = Fuzzer(
        target=target,
        endpoint_id=endpoint_id,
        path=path,
        timeout=args.timeout,
        rng=rng,
        verbose=args.verbose,
    )

    try:
        fuzzer.golden = fuzzer.get_golden()
    except OSError as e:
        print(f"\n  ERROR: Cannot connect to {target.describe()}:{HTTP_PORT}: {e}")
        print("  Is wsdd-native running?")
        sys.exit(1)
    problems = fuzzer.health_check()
    if problems:
        print("\n  ERROR: The server fails the health check before fuzzing:")
        for p in problems:
            print(f"       - {p}")
        sys.exit(1)

    try:
        fuzzer.run(args.rounds, max(1, args.check_every))
    except KeyboardInterrupt:
        print("\n  Interrupted")

    stats.report()
    fuzzer.report_failures()
    sys.exit(2 if stats.crashes > 0 or stats.failures > 0 else 0)


if __name__ == "__main__":
    main()
