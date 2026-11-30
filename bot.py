#!/usr/bin/env python3
"""Royal Road History comment-reply bot.

Runs on GitHub Actions every ~10 minutes:
  1. Applies any Telegram decisions (Post / Edit / Skip) made since the last run.
  2. Finds new comments on the channel, plus new replies in threads the channel has joined.
  3. Asks the AI (Gemini, or Claude if configured) for a fact-checked draft and a category.
  4. "simple" comments are replied to automatically; factual/sensitive ones go to
     Telegram for approval; spam is reported; "ignore" is skipped.
State (what has been handled, pending approvals) lives in state.json, committed back to the repo.
"""
import hashlib
import json
import os
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone

import requests

STATE_FILE = "state.json"
PROMPT_FILE = "prompt.md"
YT = "https://www.googleapis.com/youtube/v3"
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG = f"https://api.telegram.org/bot{TG_TOKEN}"
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
MODEL = os.environ.get("CLAUDE_MODEL", "").strip() or "claude-sonnet-5-5"
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "").strip() or 15)
BACKLOG_HOURS = float(os.environ.get("BACKLOG_HOURS", "").strip() or 0)
WATCH_DAYS = 30          # keep following threads we replied in for this long
PENDING_DAYS = 7         # Telegram drafts expire after this
MAX_FAILS = 3            # give up on a comment after this many errors

# Double safety net: even if the AI says "simple", these topics always need approval.
SENSITIVE = re.compile(
    r"israel|palestin|jew|juda|zion|gaza|hamas|idf|muslim|islam|allah|quran|koran|prophet|"
    r"christ|jesus|bible|church|hindu|sikh|caste|genocide|holocaust|terror|nazi|hitler|"
    r"occup|coloni|massacre|religio|\bgod\b|pakistan|kashmir|khalistan",
    re.I,
)


# ----------------------------------------------------------------- helpers
def now():
    return datetime.now(timezone.utc)


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    else:
        st = {}
    for k, v in (("handled", {}), ("pending", {}), ("watch", {}), ("edits", {}), ("fails", {}), ("tg_offset", 0)):
        st.setdefault(k, v)
    return st


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)


def short_key(comment_id):
    return hashlib.sha1(comment_id.encode()).hexdigest()[:12]


# ----------------------------------------------------------------- Telegram
def tg(method, **params):
    if not TG_TOKEN:
        return None
    r = requests.post(f"{TG}/{method}", json=params, timeout=30)
    data = r.json()
    if not data.get("ok"):
        print(f"[telegram] {method} failed: {data}", file=sys.stderr)
        return None
    return data["result"]


def tg_send(text, buttons=None, **extra):
    params = {"chat_id": CHAT_ID, "text": text[:4000], "disable_web_page_preview": True, **extra}
    if buttons:
        params["reply_markup"] = {"inline_keyboard": buttons}
    return tg("sendMessage", **params)


# ----------------------------------------------------------------- YouTube
class YouTube:
    def __init__(self):
        r = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": os.environ["YT_CLIENT_ID"].strip(),
                "client_secret": os.environ["YT_CLIENT_SECRET"].strip(),
                "refresh_token": os.environ["YT_REFRESH_TOKEN"].strip(),
                "grant_type": "refresh_token",
            },
            timeout=30,
        )
        if not r.ok:
            raise RuntimeError(f"YouTube sign-in failed ({r.status_code}): {r.text[:300]}")
        self.h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        self._titles = {}

    def get(self, path, **params):
        r = requests.get(f"{YT}/{path}", headers=self.h, params=params, timeout=30)
        if not r.ok:
            raise RuntimeError(f"YouTube {path} failed ({r.status_code}): {r.text[:300]}")
        return r.json()

    def me(self):
        item = self.get("channels", part="id,snippet", mine="true")["items"][0]
        sn = item["snippet"]
        names = {sn.get("title", ""), sn.get("customUrl", "")}
        return item["id"], {n.lstrip("@").lower().replace(" ", "") for n in names if n}

    def recent_threads(self, channel_id):
        return self.get(
            "commentThreads", part="snippet,replies", allThreadsRelatedToChannelId=channel_id,
            order="time", maxResults=100, textFormat="plainText",
        ).get("items", [])

    def threads_by_id(self, ids):
        out = []
        for i in range(0, len(ids), 50):
            out += self.get("commentThreads", part="snippet", id=",".join(ids[i:i + 50]),
                            textFormat="plainText").get("items", [])
        return out

    def replies(self, parent_id):
        out, token = [], None
        while True:
            params = dict(part="snippet", parentId=parent_id, maxResults=100, textFormat="plainText")
            if token:
                params["pageToken"] = token
            data = self.get("comments", **params)
            out += data.get("items", [])
            token = data.get("nextPageToken")
            if not token:
                return out

    def video_title(self, video_id):
        if not video_id:
            return "(community post)"
        if video_id not in self._titles:
            items = self.get("videos", part="snippet", id=video_id).get("items", [])
            self._titles[video_id] = items[0]["snippet"]["title"] if items else video_id
        return self._titles[video_id]

    def post_reply(self, thread_id, text):
        r = requests.post(
            f"{YT}/comments", params={"part": "snippet"}, headers=self.h, timeout=30,
            json={"snippet": {"parentId": thread_id, "textOriginal": text}},
        )
        if not r.ok:
            raise RuntimeError(f"Posting reply failed ({r.status_code}): {r.text[:300]}")
        return r.json()["id"]


def norm(c):
    sn = c["snippet"]
    return {
        "id": c["id"],
        "author": sn.get("authorDisplayName", ""),
        "author_id": (sn.get("authorChannelId") or {}).get("value", ""),
        "text": sn.get("textOriginal") or sn.get("textDisplay", ""),
        "published": sn.get("publishedAt", ""),
    }


def load_threads(yt, channel_id, state):
    threads = {}

    def add(t, with_replies=True):
        sn = t["snippet"]
        reps = [norm(c) for c in t.get("replies", {}).get("comments", [])] if with_replies else []
        threads[t["id"]] = {
            "video": sn.get("videoId", ""),
            "top": norm(sn["topLevelComment"]),
            "total": sn.get("totalReplyCount", 0),
            "replies": reps,
        }

    for t in yt.recent_threads(channel_id):
        add(t)
    missing = [tid for tid in state["watch"] if tid not in threads]
    for t in yt.threads_by_id(missing):
        add(t, with_replies=False)
    for tid, th in threads.items():
        if th["total"] > len(th["replies"]):
            th["replies"] = [norm(c) for c in yt.replies(tid)]
        th["replies"].sort(key=lambda c: c["published"])
    return threads


# ----------------------------------------------------------------- what needs a reply
def mentions_me(text, my_names):
    handles = {h.lower() for h in re.findall(r"@([\w.\-]+)", text)}
    return bool(handles & my_names)


def find_candidates(threads, my_id, my_names, state, since):
    """Return [(thread_id, thread, comment)] that deserve a reply."""
    out = []
    done = state["handled"]
    pending_ids = {p["comment_id"] for p in state["pending"].values()}
    for tid, th in threads.items():
        convo = [th["top"]] + th["replies"]
        mine = [c for c in convo if c["author_id"] == my_id]

        if not mine:
            top = th["top"]
            if (top["author_id"] != my_id and top["id"] not in done and top["id"] not in pending_ids
                    and top["published"] and ts(top["published"]) > since):
                out.append((tid, th, top))
            continue

        last_mine = max(ts(c["published"]) for c in mine)
        state["watch"][tid] = max(state["watch"].get(tid, ""), last_mine.isoformat())

        latest_per_author = {}
        for c in th["replies"]:
            if (c["author_id"] == my_id or c["id"] in done or c["id"] in pending_ids
                    or ts(c["published"]) <= last_mine or ts(c["published"]) <= since):
                continue
            # Reply unless they are clearly talking to someone else (@someone, but not us).
            others = re.findall(r"@[\w.\-]+", c["text"])
            if mentions_me(c["text"], my_names) or not others:
                prev = latest_per_author.get(c["author_id"])
                if prev:
                    done[prev["id"]] = now().isoformat()  # superseded by a newer message
                latest_per_author[c["author_id"]] = c
        out += [(tid, th, c) for c in latest_per_author.values()]
    out.sort(key=lambda x: x[2]["published"])
    return out


# ----------------------------------------------------------------- AI drafting
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
WIKI = "https://en.wikipedia.org/w/api.php"
UA = {"User-Agent": "RRHReplyBot/1.0 (https://github.com/priyanshu271/rrh-reply-bot)"}
_gemini_model = None
_search_ok = True   # set False once Google refuses web search (free tier), to save time

STEP1 = """
## This step: classify and plan (do NOT write a factual reply yet)
Return ONLY this JSON:
{"category": "simple|factual|sensitive|spam|ignore",
 "reply": "<only for simple: the reply. Otherwise empty>",
 "searches": ["<up to 3 short Wikipedia search phrases to check the facts this reply would need>"],
 "reason": "<one line>"}
For factual/sensitive comments, leave "reply" empty. The facts will be checked against Wikipedia first.
"""

STEP2 = """
## This step: write the reply using ONLY the Wikipedia extracts below
- Every factual statement in your reply must be directly supported by the extracts. Do not add facts from memory.
- If the extracts do not clearly support a good reply, set "supported" to false and leave "reply" empty.
- If the commenter's claim is wrong or only partly right according to the extracts, say so politely.
- Fringe/minority views must be described as such, exactly as the extracts do.
Return ONLY this JSON:
{"supported": true|false, "reply": "<reply text>", "sources": ["<titles of the extracts you used>"],
 "reason": "<one line: which facts you checked, or why it can't be verified>"}
"""


STEP3 = """
You are a strict fact-checker. You get a draft YouTube reply and Wikipedia extracts.
1. List every factual claim in the draft (names, dates, numbers, places, events, "historians say", who did what).
2. For each claim, find a sentence in the extracts that directly supports it. Paraphrase is fine; a guess is not.
3. A claim is unsupported if no extract sentence clearly backs it, or if the draft states it more strongly than the extracts do.
Opinions and questions to the viewer are not claims.
Return ONLY this JSON:
{"claims": [{"claim": "...", "supported": true|false, "evidence": "<short quote from the extracts or empty>"}],
 "all_supported": true|false}
"""


def verify(reply, block):
    """Independent second pass: every factual claim must be backed by the extracts."""
    res = parse_json(ask_model(STEP3, f"Draft reply:\n{reply}\n\nWikipedia extracts:\n\n{block}"))
    claims = res.get("claims") or []
    bad = [c.get("claim", "") for c in claims if not c.get("supported")]
    ok = bool(res.get("all_supported")) and not bad
    return ok, bad


def ask_ai(title, th, target):
    convo = ([th["top"]] + th["replies"])[-15:]
    lines = "\n".join(f"[{c['author']}] {c['text']}" for c in convo)
    user = (
        f"Video: {title}\n\nThread (oldest first):\n{lines}\n\n"
        f"The comment to reply to, by {target['author']}:\n\"{target['text']}\""
    )
    with open(PROMPT_FILE, encoding="utf-8") as f:
        style = f.read()

    plan = parse_json(ask_model(style + STEP1, user))
    cat = str(plan.get("category", "")).lower()
    if cat not in ("simple", "factual", "sensitive", "spam", "ignore"):
        cat = "sensitive"
    if cat in ("spam", "ignore"):
        return {"category": cat, "reply": "", "reason": str(plan.get("reason", "")), "sources": []}
    if cat == "simple":
        reply = clean_reply(plan.get("reply", ""))
        if not re.search(r"\d|\b(king|emperor|empire|war|battle|century|bc|ad|historians?)\b", reply, re.I):
            return {"category": cat, "reply": reply, "reason": str(plan.get("reason", "")), "sources": []}
        cat = "factual"  # a "simple" reply that slips in facts goes through the fact-check

    queries = [str(q) for q in (plan.get("searches") or []) if str(q).strip()][:3] or [title]
    sources = wiki_sources(queries)
    if not sources:
        return {"category": cat, "reply": "", "sources": [],
                "reason": "❓ Could not find Wikipedia sources to verify. Reply yourself or skip."}
    block = "\n\n".join(f"### {s['title']}\n{s['text']}" for s in sources)
    ans = parse_json(ask_model(style + STEP2, user + "\n\nWikipedia extracts:\n\n" + block))
    used = [s for s in sources if s["title"] in (ans.get("sources") or [])] or sources
    if not ans.get("supported") or not str(ans.get("reply", "")).strip():
        return {"category": cat, "reply": "", "sources": used,
                "reason": "❓ Not verifiable from Wikipedia: " + str(ans.get("reason", ""))[:200]}
    reply = clean_reply(ans["reply"])
    ok, bad = verify(reply, block)
    if not ok:
        print(f"verify rejected draft for {target['author']}: {bad}")
        return {"category": cat, "reply": "", "sources": used,
                "reason": "❓ Draft failed the fact-check and was discarded"
                          + (f" (unsupported: {'; '.join(bad)[:180]})" if bad else "") + ". Skip this one or ask me."}
    return {"category": cat, "reply": reply, "sources": used,
            "reason": "✔️ Double-checked: every claim matched Wikipedia. " + str(ans.get("reason", ""))}


def wiki_sources(queries, max_pages=4):
    out, seen = [], set()
    for q in queries:
        try:
            hits = requests.get(WIKI, headers=UA, timeout=20, params={
                "action": "query", "list": "search", "srsearch": q, "srlimit": 2, "format": "json",
            }).json().get("query", {}).get("search", [])
        except (requests.RequestException, ValueError):
            continue
        for h in hits:
            t = h["title"]
            if t in seen or len(out) >= max_pages:
                continue
            seen.add(t)
            try:
                pages = requests.get(WIKI, headers=UA, timeout=20, params={
                    "action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1,
                    "titles": t, "format": "json",
                }).json()["query"]["pages"]
            except (requests.RequestException, ValueError, KeyError):
                continue
            text = next(iter(pages.values())).get("extract", "")
            if text:
                out.append({"title": t, "url": "https://en.wikipedia.org/wiki/" + t.replace(" ", "_"),
                            "text": relevant_part(text, q)})
    return out


def relevant_part(text, query, limit=3500):
    """Intro plus the paragraphs that mention the search words most."""
    paras = [p.strip() for p in text.split("\n") if len(p.strip()) > 60]
    if not paras:
        return text[:limit]
    words = {w.lower() for w in re.findall(r"\w{4,}", query)}
    intro = paras[0][:1200]
    ranked = sorted(paras[1:], key=lambda p: -sum(w in p.lower() for w in words))
    out = intro
    for p in ranked:
        if len(out) + len(p) > limit:
            break
        out += "\n" + p
    return out


def ask_model(system, user):
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return ask_gemini(system, user)
    return ask_claude(system, user)


def gemini_models(key):
    """Models to try, best first: GEMINI_MODEL if set, then stable Flash models (newest first),
    then Flash-Lite models, then Google's moving alias. Busy/limited models are skipped."""
    global _gemini_model
    if _gemini_model:
        return _gemini_model
    forced = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
    found = []
    try:
        r = requests.get(f"{GEMINI}/models", headers={"x-goog-api-key": key}, params={"pageSize": 1000}, timeout=30)
        r.raise_for_status()
        for m in r.json().get("models", []):
            name = m["name"].split("/", 1)[-1]
            hit = re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-flash(-lite)?", name)
            if hit and "generateContent" in m.get("supportedGenerationMethods", []):
                found.append((1 if hit.group(2) else 0, -float(hit.group(1)), name))
    except requests.RequestException as e:
        print(f"Could not list Gemini models: {e}")
    ordered = forced + [n for _, _, n in sorted(found)] + ["gemini-flash-latest", "gemini-flash-lite-latest"]
    _gemini_model = list(dict.fromkeys(ordered))
    print("Gemini models to try:", ", ".join(_gemini_model[:6]))
    return _gemini_model


def ask_gemini(system, user):
    """Returns the model's text. Busy models (503) and quota limits (429) fall through to the next model."""
    key = os.environ["GEMINI_API_KEY"].strip()
    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"temperature": 0.3},
    }
    last = ""
    for model in gemini_models(key)[:6]:
        r = requests.post(f"{GEMINI}/models/{model}:generateContent", headers={"x-goog-api-key": key},
                          json=body, timeout=180)
        if r.ok:
            cands = r.json().get("candidates") or [{}]
            parts = (cands[0].get("content") or {}).get("parts", [])
            return "".join(p.get("text", "") for p in parts)
        last = f"{model} ({r.status_code}): {r.text[:200]}"
        print(f"Gemini {last}")
    raise RuntimeError(f"All Gemini models failed. Last: {last}")


def ask_claude(system, user):
    headers = {
        "x-api-key": os.environ["ANTHROPIC_API_KEY"].strip(),
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    r = requests.post("https://api.anthropic.com/v1/messages", headers=headers, timeout=180, json={
        "model": MODEL, "max_tokens": 1500, "system": system,
        "messages": [{"role": "user", "content": user}],
    })
    if not r.ok:
        raise RuntimeError(f"Claude API failed ({r.status_code}): {r.text[:300]}")
    return "".join(b.get("text", "") for b in r.json()["content"] if b.get("type") == "text")


def parse_json(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        return json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        return {}


def clean_reply(text):
    return re.sub(r"^\s*@[\w.\-]+\s*", "", str(text)).strip()


def can_autopost(draft, comment_text):
    return (
        not DRY_RUN
        and draft["category"] == "simple"
        and draft["reply"]
        and len(draft["reply"]) <= 280
        and "http" not in draft["reply"].lower()
        and not SENSITIVE.search(comment_text + " " + draft["reply"])
    )


def final_text(thread_id, target, reply):
    # Replies to replies get the @mention so the person is notified.
    if target["id"] != thread_id and target["author"].startswith("@"):
        return f"{target['author']} {reply}"
    return reply


# ----------------------------------------------------------------- Telegram decisions
def process_telegram(yt, state):
    updates = tg("getUpdates", offset=state["tg_offset"], timeout=0,
                 allowed_updates=["message", "callback_query"]) or []
    for u in updates:
        state["tg_offset"] = u["update_id"] + 1
        try:
            if "callback_query" in u:
                handle_button(yt, state, u["callback_query"])
            elif "message" in u:
                handle_message(yt, state, u["message"])
        except Exception as e:  # keep going with other updates
            traceback.print_exc()
            tg_send(f"⚠️ Error while handling your Telegram action: {e}")


def close_pending(state, key, status):
    p = state["pending"].pop(key, None)
    if not p:
        return
    state["handled"][p["comment_id"]] = now().isoformat()
    if p.get("tg_msg"):
        tg("editMessageReplyMarkup", chat_id=CHAT_ID, message_id=p["tg_msg"], reply_markup={"inline_keyboard": []})
        tg("sendMessage", chat_id=CHAT_ID, text=status, reply_to_message_id=p["tg_msg"])


def handle_button(yt, state, q):
    tg("answerCallbackQuery", callback_query_id=q["id"])
    if str(q.get("message", {}).get("chat", {}).get("id")) != CHAT_ID:
        return
    action, _, key = q.get("data", "").partition(":")
    p = state["pending"].get(key)
    if not p:
        return
    if action == "ok":
        if not p["reply"]:
            tg_send("This one has no draft. Tap ✏️ Edit and send your own text.", reply_to_message_id=p["tg_msg"])
            return
        yt.post_reply(p["thread_id"], p["text"])
        state["watch"][p["thread_id"]] = now().isoformat()
        close_pending(state, key, "✅ Posted")
    elif action == "sk":
        close_pending(state, key, "❌ Skipped")
    elif action == "ed":
        msg = tg_send("✏️ Reply to THIS message with the exact text to post (no @handle needed).",
                      reply_to_message_id=p["tg_msg"], reply_markup={"force_reply": True})
        if msg:
            state["edits"][str(msg["message_id"])] = key


def handle_message(yt, state, m):
    if str(m.get("chat", {}).get("id")) != CHAT_ID:
        return
    rt = m.get("reply_to_message") or {}
    key = state["edits"].pop(str(rt.get("message_id")), None)
    if key and key in state["pending"] and m.get("text"):
        p = state["pending"][key]
        target = {"id": p["comment_id"], "author": p["author"]}
        text = final_text(p["thread_id"], target, re.sub(r"^\s*@[\w.\-]+\s*", "", m["text"]).strip())
        yt.post_reply(p["thread_id"], text)
        state["watch"][p["thread_id"]] = now().isoformat()
        close_pending(state, key, "✅ Posted your edited reply")


# ----------------------------------------------------------------- main
def handle_comment(yt, state, tid, th, c):
    title = yt.video_title(th["video"])
    draft = ask_ai(title, th, c)
    cat, reply = draft["category"], draft["reply"]

    if cat == "ignore":
        state["handled"][c["id"]] = now().isoformat()
        print(f"ignore  {c['author']}: {c['text'][:60]!r}")
        return
    if cat == "spam":
        state["handled"][c["id"]] = now().isoformat()
        tg_send(f"🚫 Likely spam/hate, not replied. Hide it in Studio if needed.\n🎬 {title}\n💬 {c['author']}: {c['text'][:600]}")
        return

    text = final_text(tid, c, reply) if reply else ""
    if can_autopost(draft, c["text"]):
        yt.post_reply(tid, text)
        state["handled"][c["id"]] = now().isoformat()
        state["watch"][tid] = now().isoformat()
        print(f"posted  {c['author']}: {text[:80]!r}")
        return

    key = short_key(c["id"])
    label = {"simple": "simple", "factual": "📚 factual", "sensitive": "⚠️ sensitive"}.get(cat, cat)
    src = "\n".join(f"📖 {s['url']}" for s in draft.get("sources", [])[:3])
    body = (f"🎬 {title}\n💬 {c['author']}: {c['text'][:700]}\n\n🤖 Draft ({label}):\n"
            f"{text or '(no draft: write your own with ✏️ Edit, or Skip)'}\n\nℹ️ {draft['reason'][:300]}")
    msg = tg_send(
        body + (f"\n\nSources:\n{src}" if src else ""),
        buttons=[[{"text": "✅ Post", "callback_data": f"ok:{key}"},
                  {"text": "✏️ Edit", "callback_data": f"ed:{key}"},
                  {"text": "❌ Skip", "callback_data": f"sk:{key}"}]],
    )
    if msg is None:
        raise RuntimeError("Could not send Telegram message")
    state["pending"][key] = {
        "comment_id": c["id"], "thread_id": tid, "author": c["author"], "reply": reply, "text": text,
        "tg_msg": msg["message_id"], "created": now().isoformat(),
    }
    print(f"queued  {c['author']}: {c['text'][:60]!r}")


def prune(state):
    cutoff = (now() - timedelta(days=60)).isoformat()
    state["handled"] = {k: v for k, v in state["handled"].items() if v > cutoff}
    wcut = (now() - timedelta(days=WATCH_DAYS)).isoformat()
    state["watch"] = {k: v for k, v in state["watch"].items() if v > wcut}
    pcut = (now() - timedelta(days=PENDING_DAYS)).isoformat()
    for key, p in list(state["pending"].items()):
        if p["created"] < pcut:
            close_pending(state, key, "⌛ Expired (no answer in 7 days)")
    state["edits"] = {k: v for k, v in state["edits"].items() if v in state["pending"]}
    state["fails"] = {k: v for k, v in state["fails"].items() if k not in state["handled"]}


def main():
    if not TG_TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN is missing.")
    if not CHAT_ID:
        ups = tg("getUpdates") or []
        ids = {str(u["message"]["chat"]["id"]) for u in ups if "message" in u}
        sys.exit(f"TELEGRAM_CHAT_ID is missing. Send any message to your bot, then rerun. Chat IDs seen: {ids or 'none yet'}")

    state = load_state()
    try:
        yt = YouTube()
        my_id, my_names = yt.me()
        process_telegram(yt, state)

        if "since" not in state:
            state["since"] = (now() - timedelta(hours=BACKLOG_HOURS)).isoformat()
            tg_send("🤖 Royal Road History reply bot is live." + (" (DRY RUN: nothing is posted automatically)" if DRY_RUN else ""))
        since = ts(state["since"])

        threads = load_threads(yt, my_id, state)
        todo = find_candidates(threads, my_id, my_names, state, since)
        print(f"{len(threads)} threads checked, {len(todo)} comments need a reply")
        for tid, th, c in todo[:MAX_NEW_PER_RUN]:
            try:
                handle_comment(yt, state, tid, th, c)
                state["fails"].pop(c["id"], None)
            except Exception as e:
                traceback.print_exc()
                n = state["fails"].get(c["id"], 0) + 1
                state["fails"][c["id"]] = n
                if n >= MAX_FAILS:
                    state["handled"][c["id"]] = now().isoformat()
                    tg_send(f"⚠️ Gave up on a comment after {n} errors: {c['author']}: {c['text'][:200]}\nError: {e}")
        prune(state)
        state.pop("last_error", None)
    except Exception as e:
        traceback.print_exc()
        err = str(e)[:500]
        if state.get("last_error") != err:  # don't repeat the same alert every 10 minutes
            tg_send(f"⚠️ Bot run failed: {err}")
            state["last_error"] = err
        raise
    finally:
        save_state(state)


if __name__ == "__main__":
    main()
