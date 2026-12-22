#!/usr/bin/env python3
"""supadb-http: IP-gated JSON POST -> SQL INSERT via `supabase db query --remote`."""
import argparse
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IDENT = re.compile(r"[a-z_][a-z0-9_]{0,62}")
TYPES = ("text", "int", "float", "bool", "json")
MAX_SQL = 131000  # Linux caps a single argv string at 128 KiB


def ident(name):
    if not IDENT.fullmatch(name):
        raise argparse.ArgumentTypeError(f"bad identifier: {name!r}")
    return name


def column(spec):
    name, _, kind = spec.partition(":")
    kind = kind or "text"
    if kind not in TYPES:
        raise argparse.ArgumentTypeError(f"bad type {kind!r}, use one of {TYPES}")
    return ident(name), kind


def network(spec):
    try:
        return ipaddress.ip_network(spec)  # strict: 10.0.0.5/8 is an error
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))


def allowed(addr, networks):
    ip = ipaddress.ip_address(addr.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in net for net in networks)


def quote(s):
    """E'' literal: safe whatever standard_conforming_strings is set to."""
    if "\x00" in s:
        raise ValueError("NUL character not allowed")
    s.encode("utf-8")  # rejects lone surrogates
    return "E'" + s.replace("\\", "\\\\").replace("'", "''") + "'"


def literal(value, kind):
    if value is None:
        return "NULL"
    if kind == "text" and type(value) is str:
        return quote(value)
    if kind == "int" and type(value) is int and -2**63 <= value < 2**63:
        return str(value)
    if kind == "float" and type(value) in (int, float) and math.isfinite(value):
        return repr(value)
    if kind == "bool" and type(value) is bool:
        return "TRUE" if value else "FALSE"
    if kind == "json":
        return quote(json.dumps(value, ensure_ascii=False, allow_nan=False)) + "::jsonb"
    raise ValueError(f"expected {kind}")


def unique_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def build_sql(body, table, columns):
    def no_constants(name):
        raise ValueError(f"{name} is not JSON")

    data = json.loads(body.decode("utf-8"), object_pairs_hook=unique_keys,
                      parse_constant=no_constants)
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    names = [n for n, _ in columns]
    unknown = sorted(set(data) - set(names))
    missing = [n for n in names if n not in data]
    if unknown or missing:
        raise ValueError(f"unknown fields: {unknown}, missing fields: {missing}")
    values = []
    for name, kind in columns:
        try:
            values.append(literal(data[name], kind))
        except (ValueError, OverflowError) as e:
            raise ValueError(f"field {name!r}: {e}")
    cols = ", ".join(f'"{n}"' for n in names)
    return (f'INSERT INTO public."{table}" ({cols}) '
            f"VALUES ({', '.join(values)}) RETURNING *;")


class Handler(BaseHTTPRequestHandler):
    server_version = "supadb-http"
    sys_version = ""
    timeout = 10  # socket timeout, seconds

    def parse_request(self):
        # The IP gate: runs for every method, before the body is read.
        if not super().parse_request():
            return False
        if not allowed(self.client_address[0], self.server.cfg.allow):
            self.reply(403, "forbidden\n")
            self.discard()
            return False
        return True

    def handle_expect_100(self):
        if allowed(self.client_address[0], self.server.cfg.allow):
            return super().handle_expect_100()
        return True  # no "100 Continue"; parse_request sends the 403

    def discard(self):
        """Drop unread input so close() does not reset the reply."""
        try:
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(0.5)
            for _ in range(16):
                if not self.connection.recv(65536):
                    break
        except OSError:
            pass

    def reply(self, status, text):
        payload = text.encode("utf-8", "replace")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        cfg = self.server.cfg
        if self.path != "/insert":
            return self.reply(404, "not found\n")
        # Also stops cross-site browser "simple requests" from an allowed host.
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, "Content-Type must be application/json\n")
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,10}", length):
            return self.reply(411, "Content-Length required\n")
        if int(length) > cfg.max_body:
            self.reply(413, "body too large\n")
            return self.discard()
        try:
            body = self.rfile.read(int(length))
            if len(body) != int(length):
                raise ValueError("truncated body")
            sql = build_sql(body, cfg.table, cfg.column)
        except (ValueError, RecursionError) as e:
            return self.reply(400, f"bad request: {e}\n")
        if len(sql.encode("utf-8")) > MAX_SQL:
            return self.reply(413, "statement too large\n")
        self.run_cli(sql)

    def run_cli(self, sql):
        cfg = self.server.cfg
        argv = ["supabase", "db", "query", "--remote", "--yes",
                "--output", "table", sql]
        env = dict(os.environ, SUPABASE_ACCESS_TOKEN=cfg.token)
        try:
            proc = subprocess.run(
                argv, env=env, cwd=cfg.workdir, stdin=subprocess.DEVNULL,
                capture_output=True, encoding="utf-8", errors="replace",
                timeout=cfg.timeout)
        except subprocess.TimeoutExpired:
            return self.reply(500, "supabase CLI timed out; the row may or may "
                                   "not have been inserted\n")
        except OSError as e:
            return self.reply(500, f"cannot run supabase CLI: {e}\n")
        if proc.returncode != 0:
            err = proc.stderr.replace(cfg.token, "[redacted]")
            return self.reply(500, f"supabase exit {proc.returncode}\n{err}")
        self.reply(200, proc.stdout.replace(cfg.token, "[redacted]"))


class Server(ThreadingHTTPServer):
    def __init__(self, cfg):
        if ":" in cfg.host:
            self.address_family = socket.AF_INET6
        self.cfg = cfg
        super().__init__((cfg.host, cfg.port), Handler)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--table", required=True, type=ident, help="table in public")
    p.add_argument("--column", required=True, action="append", type=column,
                   metavar="NAME[:TYPE]", help="repeatable; TYPE: " + ", ".join(TYPES))
    p.add_argument("--allow", required=True, action="append", type=network,
                   metavar="IP|CIDR", help="repeatable")
    p.add_argument("--token-file", required=True)
    p.add_argument("--workdir", default=".", help="directory where `supabase link` was run")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", default=8787, type=int)
    p.add_argument("--max-body", default=32768, type=int, help="bytes")
    p.add_argument("--timeout", default=30, type=float, help="CLI timeout, seconds")
    cfg = p.parse_args()

    names = [n for n, _ in cfg.column]
    if len(names) != len(set(names)):
        p.error("duplicate --column")
    try:
        with open(cfg.token_file, encoding="ascii") as f:
            cfg.token = f.read().strip()
    except (OSError, UnicodeError):
        p.error("cannot read --token-file")
    if not cfg.token or cfg.token.split() != [cfg.token]:
        p.error("--token-file must contain exactly one token")

    with Server(cfg) as server:
        print(f"listening on {cfg.host}:{server.server_port}", file=sys.stderr, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

