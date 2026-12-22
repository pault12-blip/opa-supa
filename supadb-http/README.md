# supadb-http

An IP-gated HTTP endpoint that turns a JSON POST into a SQL `INSERT` and runs it through `supabase db query --remote`. One Python file, stdlib only. One table, insert only.

## Run

Needs Python 3.8+ and a Supabase CLI whose `db query` accepts `--remote` (checked against the help text of 3.7.0). Link the project once, then start the bridge:

```sh
supabase link --project-ref <ref>        # in ./myproject

(umask 077; cat > token)                 # paste the access token, then Ctrl-D

python3 supadb_http.py \
  --table events --column msg:text --column n:int \
  --allow 127.0.0.1 \
  --token-file ./token --workdir ./myproject

curl -H 'Content-Type: application/json' \
  -d '{"msg":"hello","n":1}' http://127.0.0.1:8787/insert
```

Column types are `text` (default), `int`, `float`, `bool` and `json` (stored as `jsonb`). Every declared column must be present in the body (`null` is allowed). Unknown and duplicate fields are rejected. Identifiers must match `[a-z_][a-z0-9_]*`. Other flags: `--host` (default `127.0.0.1`), `--port` (8787), `--max-body` (32768 bytes), `--timeout` (30 s).

## `--allow`

Repeatable IP or CIDR, IPv4 or IPv6, at least one required. Anything not matched gets `403` before the body is read. It is matched against the TCP peer address only; forwarding headers are ignored. A CIDR with host bits set (`10.0.0.5/8`) is a startup error. Binding to another interface does not widen the list: set both `--host` and `--allow`.

## The CLI call

```
supabase db query --remote --yes --output table 'INSERT INTO public."events" ("msg", "n") VALUES (E'\''hello'\'', 1) RETURNING *;'
```

It is run as an argument list with no shell, in `--workdir`, with `SUPABASE_ACCESS_TOKEN` set in the child environment.

## Trust boundary

The network plus the `--allow` check **is** the security model. There is no authentication: every process and user on an allowed address can insert rows, and on the default localhost setup that means everyone on this machine. Traffic is plain HTTP. The token is read once at startup, never logged or put on a command line, and redacted from CLI output. Request data does appear on the CLI's command line, so local users may be able to see it in the process list.

## Responses

`200` CLI stdout, `400` bad body, `403` address not allowed, `404` path other than `/insert`, `411` no length, `413` too large, `415` not `application/json`, `500` CLI error, exit code and stderr.

A timeout returns `500`, but the row may still have been inserted.

## Test

```sh
python3 test_supadb_http.py
```

Uses a shell stub for `supabase` (POSIX only). It does not contact Supabase.

## Not in it (yet)

- No TLS
- No authentication beyond the source address
- No rate limiting or concurrency cap (each request starts a CLI process)
- The token is account-level, not table-level
- No retry queue or idempotency keys
- No `Host` header check, so a DNS-rebinding page in a browser on an allowed machine could post
- No batch inserts, updates or deletes

## License

MIT, see `LICENSE`.

