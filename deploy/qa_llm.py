#!/usr/bin/env python3
"""End-to-end QA harness for the GPU Hub LLM API (OpenAI-compatible, /v1).

Checks the things a user relies on: keys, the model list, chat (plain, streamed, tools, JSON, thinking), the
per-key input-token limit, the load balancer across the Mac Studio replicas (spread, prefix affinity, speed) and,
only when you ask for it, failover.

Stdlib only (Python 3.9+). The API key comes from the environment, never the command line, and is never printed.

  export QA_KEY=ghk_...                                  # a key that may call the model
  python3 deploy/qa_llm.py                               # full default suite against the live portal (~2-3 min)
  python3 deploy/qa_llm.py --quick                       # skips the long-context and affinity/speed checks (~30 s)
  python3 deploy/qa_llm.py --only auth,models,chat       # just these checks (names: --list)
  python3 deploy/qa_llm.py --skip limit,affinity --json /tmp/qa.json
  python3 deploy/qa_llm.py --base http://127.0.0.1:8199/v1      # a test instance (local test ports only)

Admin-only checks (raising a key's input limit) need an admin session, from either
  QA_ADMIN_USER=... QA_ADMIN_PASSWORD=... python3 deploy/qa_llm.py           (signs in to the portal)
  python3 deploy/qa_llm.py --admin-cookie-file cookie.txt     (file holding the portal's "session" cookie value)
The raise-limit check puts the key's original limit back afterwards, also when the check fails.

Failover is never tested unless you pass the commands that take a replica out and bring it back. The harness runs
exactly those commands and nothing else; it never stops a server on its own. Example (the admin decides how):
  python3 deploy/qa_llm.py --only failover \\
      --failover-cmd 'python3 app.py llm stop qwen4-mac1' --restore-cmd 'python3 app.py llm start qwen4-mac1' \\
      --failover-replica mac1
Exit status: 0 when nothing failed (SKIPs are fine), 1 when any check failed, 2 on bad usage.
"""
import argparse
import concurrent.futures as cf
import http.cookiejar
import json
import os
import random
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request

MODEL = "qwen4:35b-a3b"
REPLICA_HEADER = "x-gpuhub-replica"
LIMIT_CODE = "input_tokens_limit_exceeded"
DEFAULT_LIMIT = 70000
MAX_CONC = 8

ARGS = None
KEY = None
PORTAL = None          # opener with the admin session cookie, or None


# ---------------------------------------------------------------- http helpers
class Resp:
    def __init__(self, status, headers, body, elapsed):
        self.status, self.headers, self.body, self.elapsed = status, headers, body, elapsed

    @property
    def json(self):
        try:
            return json.loads(self.body)
        except ValueError:
            return None

    @property
    def replica(self):
        return self.headers.get(REPLICA_HEADER)


def call(path, body=None, key="__default__", method=None, timeout=300, base=None, opener=None, headers=None):
    """One request to <base><path>; HTTP errors are returned, not raised."""
    url = (base or ARGS.base).rstrip("/") + path
    h = {"Content-Type": "application/json", **(headers or {})}
    k = KEY if key == "__default__" else key
    if k:
        h["Authorization"] = "Bearer " + k
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=h, method=method or ("POST" if data is not None else "GET"))
    t0 = time.time()
    try:
        r = (opener or urllib.request.build_opener()).open(req, timeout=timeout)
        return Resp(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(), time.time() - t0)
    except urllib.error.HTTPError as e:
        return Resp(e.code, {k.lower(): v for k, v in e.headers.items()}, e.read(), time.time() - t0)


def chat(messages, max_tokens=64, think=False, **extra):
    body = {"model": ARGS.model, "messages": messages, "max_tokens": max_tokens, "temperature": 0, **extra}
    if think is not None:
        body["chat_template_kwargs"] = {"enable_thinking": think}
    return call("/chat/completions", body)


def stream(body, timeout=300):
    """Streamed chat: returns dict(status, replica, events=[parsed json], done, raw_lines, ttft, total, text, usage)."""
    url = ARGS.base.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(url, data=json.dumps({**body, "stream": True}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + KEY})
    out = dict(status=None, replica=None, events=[], done=False, bad_lines=[], ttft=None, total=None, text="",
               reasoning="", usage=None, after_done=False, ctype="")
    t0 = time.time()
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        out.update(status=e.code, body=e.read()[:500])
        return out
    out.update(status=r.status, replica=r.headers.get(REPLICA_HEADER), ctype=r.headers.get("Content-Type", ""))
    for raw in r:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue                                    # event:/id: lines are allowed by SSE
        d = line[5:].strip()
        if d == "[DONE]":
            out["done"] = True
            continue
        if out["done"]:
            out["after_done"] = True
        try:
            ev = json.loads(d)
        except ValueError:
            out["bad_lines"].append(d[:120])
            continue
        out["events"].append(ev)
        if ev.get("usage"):
            out["usage"] = ev["usage"]
        for ch in ev.get("choices") or []:
            dl = ch.get("delta") or {}
            piece = dl.get("content") or ""
            rpiece = dl.get("reasoning_content") or dl.get("reasoning") or ""
            if (piece or rpiece) and out["ttft"] is None:
                out["ttft"] = time.time() - t0
            out["text"] += piece
            out["reasoning"] += rpiece
    out["total"] = time.time() - t0
    return out


def err_shape(r):
    """None if r's body is an OpenAI error object, else what's wrong."""
    j = r.json
    if not isinstance(j, dict) or not isinstance(j.get("error"), dict):
        return f"body isn't an OpenAI error object: {r.body[:150]!r}"
    e = j["error"]
    missing = [k for k in ("message", "type", "param", "code") if k not in e]
    return f"error object lacks {', '.join(missing)}" if missing else None


def msg_of(r):
    j = r.json
    try:
        return j["choices"][0]["message"]
    except (TypeError, KeyError, IndexError):
        return None


def short(r):
    return f"HTTP {r.status}: {r.body[:200].decode('utf-8', 'replace')!r}"


class Skip(Exception):
    pass


class Fail(Exception):
    pass


def need(cond, why):
    if not cond:
        raise Fail(why)


# ---------------------------------------------------------------- filler sized in tokens
_RATE = {}


def filler(n_units, seed):
    rnd = random.Random(seed)
    words = ["amber", "river", "stone", "lantern", "harbor", "copper", "meadow", "violet", "signal", "orchard"]
    return "\n".join(f"Note {i}: the {rnd.choice(words)} {rnd.choice(words)} code is {rnd.randint(1000, 9999)}."
                     for i in range(n_units))


def tokens_per_unit():
    """Measure how many prompt tokens one filler line costs on the real tokenizer (one small request)."""
    if "r" in _RATE:
        return _RATE["r"]
    base = chat([{"role": "user", "content": "Reply OK."}], max_tokens=1)
    big = chat([{"role": "user", "content": filler(400, "calib") + "\n\nReply OK."}], max_tokens=1)
    need(base.status == 200 and big.status == 200, f"calibration request failed: {short(big if base.status == 200 else base)}")
    rate = (big.json["usage"]["prompt_tokens"] - base.json["usage"]["prompt_tokens"]) / 400
    _RATE["r"] = rate
    return rate


def prompt_of(tokens, seed):
    units = int(tokens / tokens_per_unit())
    return [{"role": "user", "content": f"[{seed}]\n" + filler(units, seed) + "\n\nHow many notes are above? Reply with one word: many."}]


# ---------------------------------------------------------------- checks
def c_auth():
    notes = []
    r = call("/models", key=None)
    need(r.status == 401, f"no key: expected 401, got {short(r)}")
    need(err_shape(r) is None, f"no key: {err_shape(r)}")
    bad = "ghk_" + "qa" * 20 + "WXYZ"
    r = call("/chat/completions", {"model": ARGS.model, "messages": [{"role": "user", "content": "hi"}]}, key=bad)
    need(r.status == 401, f"bad key: expected 401, got {short(r)}")
    need(err_shape(r) is None, f"bad key: {err_shape(r)}")
    m = r.json["error"]["message"]
    need(bad not in m and "qaqaqaqaqaqa" not in m, "bad key: the error message echoes the whole key instead of masking it")
    need(r.json["error"].get("code") == "invalid_api_key", f"bad key: code is {r.json['error'].get('code')!r}, not invalid_api_key")
    notes.append("401 with OpenAI error shape; key masked")
    if "x-request-id" in r.headers:
        notes.append("x-request-id present")
    r = call("/models")
    need(r.status == 200, f"good key: /models gave {short(r)}")
    return "; ".join(notes)


def c_models():
    r = call("/models")
    need(r.status == 200, short(r))
    j = r.json
    need(isinstance(j, dict) and j.get("object") == "list" and isinstance(j.get("data"), list), f"not a model list: {r.body[:200]!r}")
    ids = [m.get("id") for m in j["data"]]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    need(not dup, f"listed more than once: {', '.join(dup)} (one entry per model expected even with several replicas)")
    need(ARGS.model in ids, f"{ARGS.model} isn't listed (running: {', '.join(ids) or 'none'})")
    return f"{len(ids)} model(s), each once: {', '.join(ids)}"


def c_chat():
    r = chat([{"role": "user", "content": "What is 17 multiplied by 23? Reply with just the number."}], max_tokens=32)
    need(r.status == 200, short(r))
    m = msg_of(r)
    need(m is not None, f"no choices[0].message: {r.body[:200]!r}")
    need("391" in (m.get("content") or ""), f"wrong answer: {m.get('content')!r}")
    j = r.json
    need(j.get("object") == "chat.completion", f"object is {j.get('object')!r}")
    u = j.get("usage") or {}
    need(u.get("prompt_tokens", 0) > 0 and u.get("completion_tokens", 0) > 0, f"usage missing or zero: {u}")
    return f"answered 391 in {r.elapsed:.1f}s, replica={r.replica or '-'}"


def c_stream():
    body = {"model": ARGS.model, "max_tokens": 40, "temperature": 0, "chat_template_kwargs": {"enable_thinking": False},
            "messages": [{"role": "user", "content": "Count from 1 to 10 separated by spaces."}]}
    a = stream(body)
    need(a["status"] == 200, f"stream: HTTP {a['status']} {a.get('body', b'')!r}")
    need("text/event-stream" in a["ctype"], f"content type {a['ctype']!r}")
    need(not a["bad_lines"], f"lines that aren't JSON: {a['bad_lines'][:2]}")
    need(a["done"], "no data: [DONE] at the end")
    need(not a["after_done"], "events after [DONE]")
    need("10" in a["text"], f"assembled text looks wrong: {a['text'][:80]!r}")
    extra = [e for e in a["events"] if e.get("usage") and not e.get("choices")]
    need(not extra, "usage-only chunk sent although include_usage wasn't requested")
    b = stream({**body, "stream_options": {"include_usage": True}})
    need(b["status"] == 200 and b["done"], f"include_usage stream: HTTP {b['status']}, done={b['done']}")
    last = [e for e in b["events"] if e.get("usage")]
    need(last and (last[-1]["usage"].get("prompt_tokens") or 0) > 0, "include_usage: no usage chunk with prompt_tokens")
    need(not last[-1].get("choices"), "include_usage: usage chunk should have empty choices (OpenAI shape)")
    return f"well-formed SSE, [DONE]; usage only when asked; TTFT {a['ttft'] or 0:.2f}s"


TOOLS = [{"type": "function", "function": {"name": "get_weather", "description": "Current weather for a city",
          "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]


def c_tools():
    msgs = [{"role": "user", "content": "What's the weather in Mohali right now?"}]
    r = chat(msgs, max_tokens=300, tools=TOOLS)
    need(r.status == 200, short(r))
    ch = r.json["choices"][0]
    calls = ch["message"].get("tool_calls") or []
    need(calls, f"no tool call; content={ch['message'].get('content')!r}")
    need(ch.get("finish_reason") == "tool_calls", f"finish_reason {ch.get('finish_reason')!r}, expected tool_calls")
    fn = calls[0]["function"]
    need(fn["name"] == "get_weather", f"called {fn['name']!r}")
    args = json.loads(fn["arguments"])
    need("mohali" in str(args.get("city", "")).lower(), f"arguments {fn['arguments']!r}")
    msgs += [{"role": "assistant", "content": ch["message"].get("content") or "", "tool_calls": calls},
             {"role": "tool", "tool_call_id": calls[0]["id"], "content": json.dumps({"temp_c": 17, "sky": "clear"})}]
    r2 = chat(msgs, max_tokens=120, tools=TOOLS)
    need(r2.status == 200, f"follow-up with the tool result: {short(r2)}")
    need("17" in (msg_of(r2).get("content") or ""), f"final answer ignores the tool result: {msg_of(r2).get('content')!r}")
    return "called get_weather(city=Mohali) and used the result"


def c_json():
    r = chat([{"role": "user", "content": "Return a JSON object with keys name and age for: Ravi is 31."}],
             max_tokens=80, response_format={"type": "json_object"})
    need(r.status == 200, short(r))
    c = (msg_of(r).get("content") or "").strip()
    try:
        o = json.loads(c)
    except ValueError:
        raise Fail(f"content isn't pure JSON: {c[:120]!r}")
    need(isinstance(o, dict) and o.get("age") in (31, "31") and "ravi" in str(o.get("name", "")).lower(), f"wrong JSON: {o}")
    return f"valid JSON {o}"


def c_thinking():
    q = [{"role": "user", "content": "Is 391 a prime number? Answer yes or no."}]
    on = chat(q, max_tokens=600, think=True)
    off = chat(q, max_tokens=600, think=False)
    need(on.status == 200 and off.status == 200, f"on: HTTP {on.status}, off: HTTP {off.status}")
    mon, moff = msg_of(on), msg_of(off)
    ron = mon.get("reasoning_content") or mon.get("reasoning") or ""
    roff = moff.get("reasoning_content") or moff.get("reasoning") or ""
    need(ron, "enable_thinking=true gave no reasoning_content")
    need(not roff, f"enable_thinking=false still returned reasoning ({len(roff)} chars)")
    need("<think>" not in (moff.get("content") or ""), "thinking leaked into content")
    for m in (mon, moff):
        need("no" in (m.get("content") or "").lower(), f"wrong answer: {m.get('content')!r}")
    return (f"on: {on.json['usage']['completion_tokens']} tokens, {len(ron)} chars of reasoning; "
            f"off: {off.json['usage']['completion_tokens']} tokens, none")


def c_completions():
    r = call("/completions", {"model": ARGS.model, "prompt": "The capital of France is", "max_tokens": 5, "temperature": 0})
    if r.status in (400, 404, 405, 501):
        raise Skip(f"not supported by the model server ({short(r)})")
    need(r.status == 200, short(r))
    t = (r.json.get("choices") or [{}])[0].get("text")
    need(isinstance(t, str), f"no choices[0].text: {r.body[:200]!r}")
    return f"text {t!r}"


def c_responses():
    r = call("/responses", {"model": ARGS.model, "input": "Reply with the word ready.", "max_output_tokens": 64})
    if r.status in (400, 404, 405, 501):
        raise Skip(f"not supported by the model server ({short(r)})")
    need(r.status == 200, short(r))
    j = r.json or {}
    need(j.get("object") == "response" and j.get("output"), f"not a Responses object: {r.body[:200]!r}")
    return f"status {j.get('status')!r}, usage {j.get('usage', {}).get('input_tokens')} in"


def c_openai_sdk():
    try:
        import openai  # noqa
    except ImportError:
        raise Skip("the openai package isn't installed in this Python")
    cl = openai.OpenAI(base_url=ARGS.base, api_key=KEY)
    r = cl.chat.completions.create(model=ARGS.model, messages=[{"role": "user", "content": "Say ok."}], max_tokens=8,
                                   extra_body={"chat_template_kwargs": {"enable_thinking": False}})
    need(r.choices[0].message.content, "empty answer")
    return f"openai {openai.__version__}: {r.choices[0].message.content!r}"


def c_limit():
    rate = tokens_per_unit()
    lim = ARGS.limit
    under, over = int(lim * 0.86), int(lim * 1.07)
    r = chat(prompt_of(under, f"u{random.random()}"), max_tokens=1, timeout=600)
    need(r.status == 200, f"~{under:,} tokens (under the {lim:,} limit) was refused: {short(r)}")
    got = r.json["usage"]["prompt_tokens"]
    _RATE["r"] = rate = got / int(under / rate)          # refine on the big prompt, so "over" lands near 107%
    t0 = time.time()
    r2 = chat(prompt_of(over, f"o{random.random()}"), max_tokens=1, timeout=600)
    dt = time.time() - t0
    if r2.status == 200:
        raise Fail(f"~{r2.json['usage']['prompt_tokens']:,} tokens was processed (HTTP 200, {dt:.1f}s): no per-key "
                   f"input limit is enforced (feature not deployed?)")
    need(r2.status == 400, f"over the limit: expected 400, got {short(r2)}")
    need(err_shape(r2) is None, err_shape(r2) or "")
    e = r2.json["error"]
    need(e.get("code") == LIMIT_CODE, f"code {e.get('code')!r}, expected {LIMIT_CODE}")
    need(e.get("type") == "invalid_request_error", f"type {e.get('type')!r}")
    need(dt < 3, f"refused only after {dt:.1f}s; it should be refused before the model works on it (< 3 s)")
    return f"{got:,} tokens accepted ({r.elapsed:.1f}s); ~{over:,} refused in {dt:.2f}s ({rate:.1f} tokens/line)"


def portal_login():
    """Opener carrying an admin session, or None."""
    global PORTAL
    if PORTAL is not None:
        return PORTAL or None
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    pb = ARGS.base.rstrip("/")[: -len("/v1")] if ARGS.base.rstrip("/").endswith("/v1") else ARGS.base.rstrip("/")
    ARGS.portal_base = pb
    if ARGS.admin_cookie_file:
        val = open(ARGS.admin_cookie_file).read().strip()
        val = val.split("=", 1)[1] if val.startswith("session=") else val
        op.addheaders = [("Cookie", "session=" + val)]
    elif os.environ.get("QA_ADMIN_USER") and os.environ.get("QA_ADMIN_PASSWORD"):
        r = call("/api/login", {"username": os.environ["QA_ADMIN_USER"], "password": os.environ["QA_ADMIN_PASSWORD"]},
                 key=None, base=pb, opener=op)
        need(r.status == 200, f"admin sign-in failed: HTTP {r.status}")
    else:
        PORTAL = False
        return None
    me = call("/api/me", key=None, base=pb, opener=op).json or {}
    need((me.get("user") or {}).get("role") == "admin", "the admin session isn't an admin")
    PORTAL = op
    return op


def c_limit_raise():
    op = portal_login()
    if not op:
        raise Skip("no admin session (set QA_ADMIN_USER/QA_ADMIN_PASSWORD or --admin-cookie-file)")
    pb = ARGS.portal_base
    info = call("/api/llm", key=None, base=pb, opener=op).json or {}
    if "key_input_max" not in info:
        raise Fail("GET /api/llm has no key_input_max: the per-key input limit isn't deployed")
    keys = (info.get("all_keys") or []) + (info.get("keys") or [])
    k = next((x for x in keys if x.get("prefix") and KEY.startswith(x["prefix"])), None)
    need(k, "QA_KEY isn't among the keys the admin can see")
    orig = k.get("max_input") or ARGS.limit
    cap = int(info["key_input_max"])
    target = min(cap, int(ARGS.limit * 1.25))
    need(target > ARGS.limit, f"key_input_max {cap:,} leaves no room above {ARGS.limit:,}")
    try:
        r = call(f"/api/llm/keys/{k['id']}/input-limit", {"max_input": cap + 1}, key=None, base=pb, opener=op)
        need(r.status >= 400, f"raising above key_input_max ({cap + 1:,}) was accepted")
        r = call(f"/api/llm/keys/{k['id']}/input-limit", {"max_input": target}, key=None, base=pb, opener=op)
        need(r.status == 200, f"raise to {target:,}: {short(r)}")
        r2 = chat(prompt_of(int(ARGS.limit * 1.07), f"r{random.random()}"), max_tokens=1, timeout=600)
        need(r2.status == 200, f"after raising to {target:,}, ~{int(ARGS.limit * 1.07):,} tokens was still refused: {short(r2)}")
        return f"raised {orig:,} -> {target:,}: {r2.json['usage']['prompt_tokens']:,} tokens accepted; above max refused"
    finally:
        rr = call(f"/api/llm/keys/{k['id']}/input-limit", {"max_input": orig}, key=None, base=pb, opener=op)
        if rr.status != 200:
            print(f"  !! couldn't restore the key's input limit to {orig:,}: HTTP {rr.status}", file=sys.stderr)


def _short_req(i):
    s = stream({"model": ARGS.model, "max_tokens": 24, "temperature": 0, "chat_template_kwargs": {"enable_thinking": False},
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": f"[{i}-{random.random()}] Name a colour. One word."}]})
    return s


PERF = {}


def _record(s):
    if s["status"] == 200 and s["ttft"] is not None:
        rep = s["replica"] or "?"
        n = (s["usage"] or {}).get("completion_tokens") or 0
        dec = s["total"] - s["ttft"]
        PERF.setdefault(rep, []).append((s["ttft"], n / dec if dec > 0.05 and n > 1 else None))


def c_spread():
    n = 8 if ARGS.quick else 16
    conc = min(ARGS.concurrency, MAX_CONC)
    with cf.ThreadPoolExecutor(conc) as ex:
        res = list(ex.map(_short_req, range(n)))
    bad = [s for s in res if s["status"] != 200]
    need(not bad, f"{len(bad)} of {n} failed: HTTP {[s['status'] for s in bad][:5]}")
    reps = {}
    for s in res:
        reps[s["replica"]] = reps.get(s["replica"], 0) + 1
    if None in reps:
        raise Fail(f"no {REPLICA_HEADER} header on {reps[None]} of {n} responses (load balancer not deployed?)")
    dist = ", ".join(f"{k}={v}" for k, v in sorted(reps.items()))
    need(len(reps) >= ARGS.replicas, f"{n} concurrent requests ({conc} at a time) all went to {dist}; expected {ARGS.replicas} replicas in use")
    return f"{n} requests, {conc} at a time: {dist}"


def c_affinity():
    shared = filler(int(3000 / tokens_per_unit()), f"aff{random.random()}")
    reps, cached = [], []
    for i in range(4):
        r = chat([{"role": "system", "content": "You are a terse assistant.\n" + shared},
                  {"role": "user", "content": f"Question {i}: reply with the number {i}."}], max_tokens=8)
        need(r.status == 200, short(r))
        reps.append(r.replica)
        cached.append(((r.json.get("usage") or {}).get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    if all(x is None for x in reps):
        raise Fail(f"no {REPLICA_HEADER} header (load balancer not deployed?); cached tokens per call: {cached}")
    top = max(set(reps), key=reps.count)
    need(reps.count(top) >= 3, f"same prefix spread over replicas {reps}: prefix cache can't be reused")
    need(sum(1 for c in cached[1:] if c > 0) >= 2, f"repeats didn't reuse the cached prefix: cached_tokens {cached}")
    return f"replicas {reps}; cached tokens {cached}"


def c_perf():
    for i in range(4):
        _record(stream({"model": ARGS.model, "max_tokens": 128, "temperature": 0, "chat_template_kwargs": {"enable_thinking": False},
                        "stream_options": {"include_usage": True},
                        "messages": [{"role": "user", "content": f"[{random.random()}] Describe a harbor at dawn in 100 words."}]}))
    if not PERF:
        raise Fail("no successful streamed requests to measure")
    parts = []
    for rep, xs in sorted(PERF.items()):
        tt = [a for a, _ in xs]
        tps = [b for _, b in xs if b]
        parts.append(f"{rep}: n={len(xs)} TTFT median {statistics.median(tt):.2f}s"
                     + (f", decode median {statistics.median(tps):.0f} tok/s" if tps else ""))
    return "; ".join(parts) + " (shared production load, indicative only)"


def c_failover():
    if not (ARGS.failover_cmd and ARGS.restore_cmd):
        raise Skip("needs --failover-cmd and --restore-cmd (the harness never stops a server itself)")
    down = ARGS.failover_replica
    print(f"  running failover command: {ARGS.failover_cmd}")
    subprocess.run(ARGS.failover_cmd, shell=True, check=True)
    try:
        time.sleep(ARGS.failover_wait)
        with cf.ThreadPoolExecutor(4) as ex:
            res = list(ex.map(_short_req, range(8)))
        bad = [s["status"] for s in res if s["status"] != 200]
        need(not bad, f"{len(bad)} of 8 failed while a replica was out: {bad}")
        need(all(s["replica"] for s in res), f"no {REPLICA_HEADER} header, so the serving replica can't be checked")
        hit = [s["replica"] for s in res if s["replica"] == down]
        need(not hit or not down, f"{len(hit)} request(s) still went to {down}")
        return f"8 of 8 OK with a replica out, served by {sorted({s['replica'] for s in res})}"
    finally:
        print(f"  running restore command: {ARGS.restore_cmd}")
        subprocess.run(ARGS.restore_cmd, shell=True)


def c_queue():
    """Per-key requests at once: limit+3 requests at the same moment; the extra ones must wait (x-gpuhub-queue-wait-ms),
    all must succeed, and never more than the limit may run at once."""
    lim = ARGS.conc_limit
    op = portal_login()
    if op:
        info = call("/api/llm", key=None, base=ARGS.portal_base, opener=op).json or {}
        keys = (info.get("all_keys") or []) + (info.get("keys") or [])
        k = next((x for x in keys if x.get("prefix") and KEY.startswith(x["prefix"])), None)
        if k:
            lim = k.get("max_concurrent") or info.get("key_conc_default") or lim
    n = min(lim + 3, MAX_CONC)
    need(n > lim, f"the key runs {lim} at once; this check can send at most {MAX_CONC}, so nothing would queue")

    def one(i):
        t0 = time.time()
        r = chat([{"role": "user", "content": f"[{i}-{random.random()}] Count from 1 to 40, separated by spaces."}], max_tokens=150)
        return t0, r
    with cf.ThreadPoolExecutor(n) as ex:
        res = list(ex.map(one, range(n)))
    bad = [r for _, r in res if r.status != 200]
    need(not bad, f"{len(bad)} of {n} failed: {[short(r) for r in bad][:2]}")
    if any("x-gpuhub-queue-wait-ms" not in r.headers for _, r in res):
        raise Fail("no x-gpuhub-queue-wait-ms header: the per-key queue isn't deployed")
    waits = [int(r.headers["x-gpuhub-queue-wait-ms"]) for _, r in res]
    spans = [(t0 + w / 1000, t0 + r.elapsed) for (t0, r), w in zip(res, waits)]
    # times are seen from this side of the network, so allow 150 ms of slack at each end
    peak = max(sum(1 for a, b in spans if a <= x + 0.15 < b - 0.15) for x, _ in spans)
    queued = sum(1 for w in waits if w > 0)
    need(queued >= n - lim, f"only {queued} of {n} waited; with {lim} at once, at least {n - lim} should have")
    need(peak <= lim, f"{peak} ran at once (limit {lim})")
    return f"{n} at once with a limit of {lim}: {queued} waited (longest {max(waits) / 1000:.1f}s), at most {peak} ran together"


CHECKS = [  # name, function, in --quick
    ("auth", c_auth, True), ("models", c_models, True), ("chat", c_chat, True), ("stream", c_stream, True),
    ("tools", c_tools, True), ("json", c_json, True), ("thinking", c_thinking, True),
    ("completions", c_completions, True), ("responses", c_responses, True), ("openai_sdk", c_openai_sdk, True),
    ("limit", c_limit, False), ("limit_raise", c_limit_raise, False), ("spread", c_spread, True), ("queue", c_queue, True),
    ("affinity", c_affinity, False), ("perf", c_perf, False), ("failover", c_failover, True),
]


DESC = dict(
    auth="no key and a wrong key get 401 with an OpenAI error object; the wrong key is masked",
    models="/v1/models is a list, each model once, the target model present",
    chat="a deterministic question gets the right answer, with usage",
    stream="SSE is well-formed and ends with [DONE]; a usage chunk only when include_usage is set",
    tools="a tool call with the right arguments, then an answer that uses the tool result",
    json="response_format json_object returns pure JSON",
    thinking="chat_template_kwargs.enable_thinking turns reasoning on and off",
    completions="/v1/completions works (SKIP if the server doesn't support it)",
    responses="/v1/responses works (SKIP if the server doesn't support it)",
    openai_sdk="the official openai Python package works against the API (SKIP if not installed)",
    limit="~86% of the key's input limit is accepted; ~107% is refused fast with input_tokens_limit_exceeded",
    limit_raise="admin raises the key's limit, the larger prompt is accepted, the original limit is restored",
    queue="a key's requests over its requests-at-once limit wait in its queue (never refused) and all succeed",
    spread="concurrent requests are spread across the replicas (x-gpuhub-replica)",
    affinity="requests sharing a long prefix stick to one replica and reuse its prompt cache",
    perf="time to first token and decode speed per replica",
    failover="with a replica taken out by your command, requests still succeed on the other one",
)


def main():
    global ARGS, KEY
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="http://inference.grazitti.com/gpuhub/v1", help="the API's /v1 URL")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="the key's input-token limit per request")
    ap.add_argument("--replicas", type=int, default=2, help="replicas expected to serve the model")
    ap.add_argument("--conc-limit", type=int, default=4, help="the key's requests-at-once limit, when no admin login can read it")
    ap.add_argument("--concurrency", type=int, default=8, help=f"parallel requests in the spread check (max {MAX_CONC})")
    ap.add_argument("--quick", action="store_true", help="skip long-context, affinity and speed checks")
    ap.add_argument("--only", help="comma-separated checks to run")
    ap.add_argument("--skip", help="comma-separated checks to leave out")
    ap.add_argument("--list", action="store_true", help="list the checks and exit")
    ap.add_argument("--json", help="write a JSON report to this file")
    ap.add_argument("--admin-cookie-file")
    ap.add_argument("--failover-cmd")
    ap.add_argument("--restore-cmd")
    ap.add_argument("--failover-replica", help="replica the failover command takes out (e.g. mac1)")
    ap.add_argument("--failover-wait", type=float, default=25, help="seconds to wait after the failover command")
    ARGS = ap.parse_args()
    if ARGS.list:
        for n, f, q in CHECKS:
            print(f"{n:12} {'quick ' if q else '      '}{DESC[n]}")
        return 0
    KEY = os.environ.get("QA_KEY", "").strip()
    if not KEY:
        print("Set QA_KEY to an API key (it is read from the environment so it never shows in the process list).", file=sys.stderr)
        return 2
    names = [n for n, _, _ in CHECKS]
    only = set(ARGS.only.split(",")) if ARGS.only else None
    skip = set(ARGS.skip.split(",")) if ARGS.skip else set()
    unknown = ((only or set()) | skip) - set(names)
    if unknown:
        print(f"Unknown check(s): {', '.join(sorted(unknown))}. Known: {', '.join(names)}", file=sys.stderr)
        return 2
    print(f"GPU Hub LLM API QA: {ARGS.base}  model {ARGS.model}  key {KEY[:8]}…{'*' * 4}")
    results = []
    t_all = time.time()
    for n, fn, in_quick in CHECKS:
        if (only and n not in only) or n in skip:
            continue
        t0 = time.time()
        if ARGS.quick and not in_quick and not only:
            st, detail = "SKIP", "--quick"
        else:
            try:
                st, detail = "PASS", fn()
            except Skip as e:
                st, detail = "SKIP", str(e)
            except Fail as e:
                st, detail = "FAIL", str(e)
            except Exception as e:                                      # a crash is a failure, with its type
                st, detail = "FAIL", f"{type(e).__name__}: {e}"
        dt = time.time() - t0
        detail = (detail or "").replace(KEY, "***")
        results.append(dict(check=n, status=st, seconds=round(dt, 2), detail=detail))
        print(f"{st:4}  {n:12} {dt:6.1f}s  {detail}", flush=True)
    c = {s: sum(1 for r in results if r["status"] == s) for s in ("PASS", "FAIL", "SKIP")}
    print(f"\n{c['PASS']} passed, {c['FAIL']} failed, {c['SKIP']} skipped in {time.time() - t_all:.0f}s")
    if ARGS.json:
        with open(ARGS.json, "w") as f:
            json.dump(dict(base=ARGS.base, model=ARGS.model, at=time.time(), results=results, totals=c,
                           perf={k: [list(x) for x in v] for k, v in PERF.items()}), f, indent=2)
    return 1 if c["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
