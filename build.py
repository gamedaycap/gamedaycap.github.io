#!/usr/bin/env python3
"""Game Day Head to Head Cap Analysis: builds NHL head-to-head cap reports.

No AI is needed for the numbers. Sources:
  - NHL public feed (api-web.nhle.com): schedule, and who actually dressed once a game starts.
  - Daily Faceoff team line-combination pages: lines, pairs, goalies, cap hits, contracts.
  - Daily Faceoff starting-goalies page: starter and whether it is confirmed.
Optional: Gemini writes the headline, matchup takes and notes (set GEMINI_API_KEY).
Every dollar figure Gemini writes is checked against the real numbers; if anything
doesn't match, or Gemini is unavailable, the plain template text is used instead.

Each run:
  1. deletes reports more than 12 hours past puck drop,
  2. creates a report for every game 24 hours before puck drop,
  3. re-checks lineups about 12, 6 and 3 hours and 90 and 20 minutes before puck drop, and once more from
     the NHL's dressed list after the game starts,
  4. writes docs/index.html (served by GitHub Pages).

Usage: python3 build.py            (env: GEMINI_API_KEY, GEMINI_MODEL, SITE_URL, NOW for testing)
Standard library only.
"""
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent
REPORTS = ROOT / "data" / "reports"
DOCS = ROOT / "docs"
ET = ZoneInfo("America/New_York")
UA = "GameDayCapAnalysis/1.0 (+https://gamedaycapclash.com; non-commercial fan page; a few requests per game)"
NOW = dt.datetime.fromisoformat(os.environ["NOW"]) if os.environ.get("NOW") else dt.datetime.now(dt.timezone.utc)
CREATE_LEAD = dt.timedelta(hours=24)     # report appears this long before puck drop
# lineup re-checks: (name, due once within this many minutes of puck drop, nominal minutes before, label)
PASSES = [("t720", 720, 720, "12 hours"), ("t360", 360, 360, "6 hours"), ("t180", 180, 180, "3 hours"),
          ("t90", 100, 90, "90 minutes"), ("t20", 30, 20, "20 minutes")]
KEEP_AFTER = dt.timedelta(hours=12)      # report is deleted this long after puck drop
SHOW_BEFORE = dt.timedelta(hours=24)     # game appears in the dropdown this long before
STARTED = {"LIVE", "CRIT", "OFF", "FINAL"}

log = lambda *a: print(*a, file=sys.stderr)


# ---------------------------------------------------------------- fetching
_cache = {}
_last_dfo = [0.0]


def fetch(url, as_json=True):
    if url in _cache:
        return _cache[url]
    if "dailyfaceoff.com" in url:  # be gentle with Daily Faceoff
        wait = 1.5 - (time.time() - _last_dfo[0])
        if wait > 0:
            time.sleep(wait)
        _last_dfo[0] = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json" if as_json else "text/html"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                body = r.read().decode("utf-8", "replace")
            val = json.loads(body) if as_json else body
            _cache[url] = val
            return val
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            if attempt == 2:
                raise RuntimeError(f"{url}: {err}") from err
            time.sleep(3 * (attempt + 1))


def next_data(url):
    html = fetch(url, as_json=False)
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise RuntimeError(f"{url}: page layout changed (no __NEXT_DATA__)")
    return json.loads(m.group(1))["props"]["pageProps"]


def plain(s):
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", plain(name).lower().replace(".", "").replace("'", "")).strip("-")


def key(first_initial, last):
    return (first_initial[:1] + re.sub(r"[^a-z]", "", plain(last).lower())).lower()


def dfo_key(full):
    parts = full.split()
    return key(parts[0], "".join(parts[1:]))


def nhl_key(abbrev_name):  # "J. Slafkovský" / "L. Del Bel Belluz"
    first, _, last = abbrev_name.partition(" ")
    return key(first, last)


# ---------------------------------------------------------------- schedule
def schedule():
    start = (NOW.astimezone(ET) - dt.timedelta(days=1)).date().isoformat()
    data = fetch(f"https://api-web.nhle.com/v1/schedule/{start}")
    games = []
    for day in data.get("gameWeek", []):
        for g in day.get("games", []):
            if g.get("gameType") not in (2, 3):  # regular season, playoffs
                continue
            drop = dt.datetime.fromisoformat(g["startTimeUTC"].replace("Z", "+00:00"))
            if not (NOW - KEEP_AFTER <= drop <= NOW + SHOW_BEFORE):
                continue
            a, h = g["awayTeam"], g["homeTeam"]
            team = lambda t: (t["placeName"]["default"] + " " + t["commonName"]["default"])
            d = drop.astimezone(ET)
            games.append({
                "id": f"{d.date().isoformat()}-{a['abbrev'].lower()}-at-{h['abbrev'].lower()}",
                "nhl_id": g["id"], "state": g.get("gameState", "FUT"),
                "date": d.date().isoformat(), "puck_drop": d.isoformat(),
                "away": team(a), "home": team(h), "away_abbr": a["abbrev"], "home_abbr": h["abbrev"],
                "away_nick": a["commonName"]["default"], "home_nick": h["commonName"]["default"],
                "venue": g.get("venue", {}).get("default", ""),
            })
    return sorted(games, key=lambda g: g["puck_drop"])


# ---------------------------------------------------------------- one team
def dark_enough(hex_color):
    try:
        r, g, b = (int(hex_color.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4))
    except ValueError:
        return "#333333"
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    if lum <= 0.45:
        return hex_color
    f = 0.45 / lum
    return "#%02x%02x%02x" % tuple(int(c * f * 255) for c in (r, g, b))


CAPS_FILE = ROOT / "data" / "caps.json"
CAPS = json.loads(CAPS_FILE.read_text()) if CAPS_FILE.exists() else {}


def source_label(s):
    s = (s or "").strip()
    if not s or s.lower() == "projected":
        return " (projected)"
    m = re.match(r"(?i)last game \((\d{4}-\d{2}-\d{2})\)", s)
    if m:
        d = dt.date.fromisoformat(m.group(1))
        return f" (based on last game, {d.strftime('%b')} {d.day})"
    return f" (via {s})"


def team_block(name, abbr, goalie_info, dressed_keys):
    """Build one team's half of the report. dressed_keys: set of NHL keys once the game started, else None."""
    url = f"https://www.dailyfaceoff.com/teams/{slug(name)}/line-combinations"
    pp = next_data(url)
    combo, cap = pp["combinations"], pp.get("capSummary") or {}
    season = (cap.get("currentSeason") or {})
    season_end = season.get("year")
    players = combo["players"]
    team_caps = CAPS.setdefault(abbr, {})
    for p in players:  # remember every cap hit we see, for scratches on later nights
        if (p.get("cap") or {}).get("capHit"):
            team_caps[dfo_key(p["name"])] = {"n": p["name"], "cap": round(p["cap"]["capHit"] / 1e6, 3)}
    lasts = {}
    roster_names, roster_goalies = [], []
    try:  # full NHL roster: used to tell same-name players apart and to find scratches
        ros = fetch(f"https://api-web.nhle.com/v1/roster/{abbr}/current")
        roster_names = [rp["firstName"]["default"] + " " + rp["lastName"]["default"]
                        for grp in ("forwards", "defensemen", "goalies") for rp in ros.get(grp, [])]
        roster_goalies = [rp["firstName"]["default"] + " " + rp["lastName"]["default"] for rp in ros.get("goalies", [])]
    except Exception as err:
        log("roster:", err)
    for full in [p["name"] for p in players] + roster_names:
        lasts.setdefault(plain(full.split()[-1]), set()).add(dfo_key(full))
    def short(full):
        last = " ".join(full.split()[1:]) or full
        return (full[0] + ". " + last) if len(lasts.get(plain(full.split()[-1]), ())) > 1 else last
    def player(p, note=None):
        c = p.get("cap") or {}
        hit = c.get("capHit")
        yrs = None
        exp, kind = c.get("contractExpiryYear"), c.get("contractExpiresAs")
        if season_end and exp and exp >= season_end:
            left = exp - season_end + 1
            yrs = f"{left} yr{'s' if left > 1 else ''}" + (f", {kind}" if kind else "")
        d = {"n": short(p["name"]), "full": p["name"], "cap": round(hit / 1e6, 3) if hit else None, "yrs": yrs,
             "exp_this_season": bool(exp and season_end and exp == season_end), "kind": kind,
             "key": dfo_key(p["name"])}
        if note:
            d["note"] = note
        return d

    ev = [p for p in players if p.get("categoryIdentifier") == "ev"]
    out = [p for p in players if p.get("categoryIdentifier") == "ir" or p.get("injuryStatus")]
    groups = {}
    for p in ev:
        groups.setdefault(p["groupIdentifier"], []).append(p)
    lines, injuries, extra = [], [], []
    for gid, label in [("f1", "L1"), ("f2", "L2"), ("f3", "L3"), ("f4", "L4"), ("d1", "D1"), ("d2", "D2"), ("d3", "D3")]:
        ps = []
        for p in groups.get(gid, []):
            pl = player(p, "game-time decision" if p.get("gameTimeDecision") else None)
            if dressed_keys is not None and pl["key"] not in dressed_keys:
                injuries.append({"n": pl["n"], "status": "Not dressed", "cap": pl["cap"]})
                continue
            ps.append(pl)
        if ps:
            lines.append({"label": label, "players": ps})

    # goalies: starter first
    gs = [player(p) for p in groups.get("g", [])]
    starter_name, status = goalie_info or (None, None)
    if starter_name:
        sk = dfo_key(starter_name)
        gs.sort(key=lambda g: g["key"] != sk)
        if gs and gs[0]["key"] == sk:
            gs[0]["note"] = {"Confirmed": "confirmed starter", "Likely": "likely starter"}.get(status, "projected starter")
    elif gs:
        gs[0]["note"] = "listed first, starter not announced"
    if dressed_keys is None and len(gs) < 2:  # Daily Faceoff left out the backup: the healthy goalie on the roster dresses
        hurt = {dfo_key(p["name"]) for p in out}
        for full in roster_goalies:
            k = dfo_key(full)
            if k in hurt or any(g["key"] == k for g in gs):
                continue
            gs.append({"n": short(full), "full": full, "cap": (team_caps.get(k) or {}).get("cap"), "yrs": None, "key": k})
            break
    for g in gs[1:]:
        g["note"] = "backup"
    if dressed_keys is not None:
        for g in [g for g in gs if g["key"] not in dressed_keys]:
            gs.remove(g)
            injuries.append({"n": g["n"], "status": "Not dressed", "cap": g["cap"]})
    if gs:
        lines.append({"label": "G", "players": gs})

    # dressed players Daily Faceoff didn't list
    if dressed_keys is not None:
        listed = {p["key"] for ln in lines for p in ln["players"]}
        by_key = {dfo_key(p["name"]): p for p in players}
        for k, disp in sorted(dressed_keys.items()):
            if k in listed:
                continue
            p = by_key.get(k)
            extra.append(player(p, "dressed, not in projected lines") if p else
                         {"n": disp, "full": disp, "cap": None, "yrs": None, "key": k, "note": "dressed; cap hit not found"})
        if extra:
            lines.insert(len([l for l in lines if l["label"].startswith("L")]), {"label": "Extra", "players": extra})

    if roster_names:  # on the NHL roster but not in tonight's (projected) lineup
        by_key = {dfo_key(p["name"]): p for p in players}
        listed_out = {i["n"] for i in injuries} | {player(p)["n"] for p in out}
        for full in roster_names:
            k = dfo_key(full)
            in_lineup = (k in dressed_keys) if dressed_keys is not None else any(p["key"] == k for ln in lines for p in ln["players"])
            if in_lineup or any(dfo_key(o["name"]) == k for o in out):
                continue
            pl = player(by_key[k]) if k in by_key else {"n": short(full), "cap": (team_caps.get(k) or {}).get("cap")}
            if pl["n"] not in listed_out:
                injuries.append({"n": pl["n"], "status": "Healthy scratch" if dressed_keys is not None else "Healthy scratch (projected)", "cap": pl["cap"]})
    in_lines = {p["key"] for ln in lines for p in ln["players"]}
    for p in out:
        if dfo_key(p["name"]) in in_lines or (dressed_keys is not None and dfo_key(p["name"]) in dressed_keys):
            continue  # listed as hurt but in tonight's lineup: not out
        st = {"ir": "IR", "ltir": "LTIR", "dtd": "Day-to-day", "out": "Out"}.get((p.get("injuryStatus") or "").lower(), (p.get("injuryStatus") or "Out").upper())
        pl = player(p)
        if not any(i["n"] == pl["n"] for i in injuries):
            injuries.append({"n": pl["n"], "status": st, "cap": pl["cap"]})

    for ln in lines:
        ln["total"] = round(sum(p["cap"] or 0 for p in ln["players"]), 2)
    fwd = round(sum(l["total"] for l in lines if l["label"][0] in "LE"), 2)
    dfn = round(sum(l["total"] for l in lines if l["label"][0] == "D"), 2)
    gol = round(sum(l["total"] for l in lines if l["label"] == "G"), 2)
    skaters = sum(len(l["players"]) for l in lines if l["label"] != "G") or 1
    dressed = [p for l in lines for p in l["players"]]
    top = max(dressed, key=lambda p: p["cap"] or 0) if dressed else None
    upd = combo.get("updatedAt", "")
    try:
        upd_txt = dt.datetime.fromisoformat(upd.replace("Z", "+00:00")).astimezone(ET).strftime("%b %-d, %-I:%M %p ET")
    except ValueError:
        upd_txt = upd
    m = lambda v: round(v / 1e6, 2) if isinstance(v, (int, float)) else None
    return {
        "name": name, "abbr": abbr, "color": dark_enough(combo.get("teamPrimaryColor") or "#333333"),
        "cap_total": m(season.get("projectedCapHit")), "cap_space": m(season.get("currentCapSpace")),
        "ltir": "n/a", "roster": f"{season.get('activePlayers', '?')}/{season.get('rosterLimit', 23)} active",
        "cap_source": "Daily Faceoff (PuckPedia data)",
        "dressed_total": round(fwd + dfn + gol, 2), "fwd": fwd, "def": dfn, "goalies": gol,
        "avg_skater": round((fwd + dfn) / skaters, 2),
        "top_paid": f"{top['n']} ${top['cap']:.2f}M" if top and top["cap"] else "unconfirmed",
        "lineup_status": "Confirmed (NHL game roster)" if dressed_keys is not None else "Projected",
        "lineup_source": "NHL.com game roster + Daily Faceoff" if dressed_keys is not None else
                         f"Daily Faceoff, updated {upd_txt}" + source_label(combo.get("sourceName")),
        "lines": lines, "injuries": injuries,
        "_src": url, "_starter": gs[0]["n"] if gs else None, "_starter_status": status, "_dfo_upd": combo.get("updatedAt"),
        "_dressed": {p["key"]: (p["n"], p["cap"]) for p in dressed},
    }


def goalie_lookup(date, team_slug_name):
    try:
        data = next_data(f"https://www.dailyfaceoff.com/starting-goalies/{date}")["data"]
    except Exception as err:  # goalie page is a nice-to-have
        log("goalies:", err)
        return None
    s = slug(team_slug_name)
    for g in data:
        for side in ("home", "away"):
            if g.get(f"{side}TeamSlug") == s:
                return g.get(f"{side}GoalieName"), g.get(f"{side}NewsStrengthName")
    return None


def dressed_from_boxscore(nhl_id, side):
    b = fetch(f"https://api-web.nhle.com/v1/gamecenter/{nhl_id}/boxscore")
    t = (b.get("playerByGameStats") or {}).get(f"{side}Team")
    if not t:
        return None
    ps = t.get("forwards", []) + t.get("defense", []) + t.get("goalies", [])
    return {nhl_key(p["name"]["default"]): p["name"]["default"] for p in ps} or None


# ---------------------------------------------------------------- words
M = lambda v: "unconfirmed" if v is None else f"${v:.2f}M"


def goalie_take(ga, gh):
    if not (ga and gh):
        return "Starters not known yet."
    a, h = ga[0], gh[0]
    d = round((a["cap"] or 0) - (h["cap"] or 0), 2)
    who = f"{a['n']} ({M(a['cap'])}, {a.get('note', 'starter')}) vs {h['n']} ({M(h['cap'])}, {h.get('note', 'starter')})"
    if abs(d) < 0.5:
        return who + ": a wash in dollars, so it comes down to who's hotter."
    return who + f": {(a if d > 0 else h)['n']} costs {M(abs(d))} more in the crease."


def template_text(g, A, H):
    na, nh = g["away_nick"], g["home_nick"]
    when = "tonight" if dt.datetime.fromisoformat(g["puck_drop"]).hour >= 17 else "today"
    gap = round(A["dressed_total"] - H["dressed_total"], 2)
    headline = (f"{na if gap > 0 else nh} dress {M(abs(gap))} more than the {nh if gap > 0 else na} {when}"
                if abs(gap) >= 0.01 else f"{na} and {nh} dress the same money {when}")
    unit = lambda t, lab: next((l for l in t["lines"] if l["label"] == lab), {"total": 0, "players": []})
    def take(lab, what):
        a, h = unit(A, lab)["total"], unit(H, lab)["total"]
        d = round(a - h, 2)
        if abs(d) < 0.5:
            return f"Within {M(abs(d))} of each other: an even {what} in dollars."
        rich, poor = (na, nh) if d > 0 else (nh, na)
        return f"{rich}' {what} costs {M(abs(d))} more; {poor} need theirs to outplay the price tag."
    ga, gh = unit(A, "G")["players"][:1], unit(H, "G")["players"][:1]
    gcap = lambda gs: gs[0]["cap"] if gs else None
    matchups = [
        {"label": "Top line vs top line", "away": unit(A, "L1")["total"], "home": unit(H, "L1")["total"], "take": take("L1", "top line")},
        {"label": "Top pair vs top pair", "away": unit(A, "D1")["total"], "home": unit(H, "D1")["total"], "take": take("D1", "top pair")},
        {"label": "Goalie vs goalie", "away": gcap(ga), "home": gcap(gh),
         "take": goalie_take(ga, gh)},
    ]
    everyone = [(t, p) for t in (A, H) for l in t["lines"] for p in l["players"] if p["cap"]]
    notes = []
    if everyone:
        t, p = max(everyone, key=lambda x: x[1]["cap"])
        notes.append(f"Biggest cap hit in the game: {p['n']} ({t['abbr']}) at {M(p['cap'])}.")
        top6 = [(t, p) for t in (A, H) for l in t["lines"] if l["label"] in ("L1", "L2", "D1") for p in l["players"] if p["cap"]]
        if top6:
            t, p = min(top6, key=lambda x: x[1]["cap"])
            notes.append(f"Bargain in a top spot: {p['n']} ({t['abbr']}) plays {next(l['label'] for l in t['lines'] if p in l['players'])} for {M(p['cap'])}.")
        exp = [f"{p['n']} ({t['abbr']}, {M(p['cap'])}, {p['kind']})" for t, p in everyone if p.get("exp_this_season")]
        if exp:
            notes.append("Contracts ending this season: " + ", ".join(exp[:5]) + ".")
    for t in (A, H):
        hurt = round(sum(i["cap"] or 0 for i in t["injuries"]), 2)
        if hurt >= 1:
            notes.append(f"{t['abbr']}'s injured or out players carry {M(hurt)} in cap hit ({', '.join(i['n'] for i in t['injuries'] if i['cap'])[:120]}).")
    for t in (A, H):
        gs = unit(t, "G")["players"]
        if len(gs) > 1 and (gs[1]["cap"] or 0) >= 3:
            notes.append(f"{gs[1]['n']} is a {M(gs[1]['cap'])} backup for {t['abbr']}.")
    return headline, matchups, notes[:5]


def allowed_amounts(A, H):
    vals = set()
    for t in (A, H):
        for k in ("cap_total", "cap_space", "dressed_total", "fwd", "def", "goalies", "avg_skater"):
            if isinstance(t.get(k), (int, float)):
                vals.add(round(t[k], 2))
        for l in t["lines"]:
            vals.add(round(l["total"], 2))
            vals.update(round(p["cap"], 2) for p in l["players"] if p["cap"])
        vals.update(round(i["cap"], 2) for i in t["injuries"] if i["cap"])
        vals.add(round(sum(i["cap"] or 0 for i in t["injuries"]), 2))
    base = list(vals)
    vals.update(round(abs(a - b), 2) for a in base for b in base)
    return {f"{v:.2f}" for v in vals} | {f"{v:.1f}" for v in vals}


_model = []


def gemini_model(keyv):
    """GEMINI_MODEL if set; otherwise ask Google which Flash models exist and take the newest."""
    if _model:
        return _model[0]
    chosen = os.environ.get("GEMINI_MODEL")
    if not chosen:
        try:
            req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                                         headers={"x-goog-api-key": keyv})
            with urllib.request.urlopen(req, timeout=30) as r:
                models = json.loads(r.read()).get("models", [])
        except Exception as err:
            log(f"Gemini: couldn't list models: {err}")
            models = []
        names = [m["name"].split("/", 1)[-1] for m in models
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
        flash = [n for n in names if "flash" in n and not re.search(r"lite|image|tts|audio|live|thinking|exp|preview|8b", n)]
        if "gemini-flash-latest" in names:
            chosen = "gemini-flash-latest"
        elif flash:
            ver = lambda n: [int(x) for x in re.findall(r"\d+", n)]
            chosen = max(flash, key=ver)
        else:
            log("Gemini: no usable Flash model found" + (f" among {names[:12]}" if names else ""))
    _model.append(chosen)
    if chosen:
        log(f"Gemini model: {chosen}")
    return chosen


def gemini_text(g, A, H, fallback):
    keyv = os.environ.get("GEMINI_API_KEY")
    if not keyv:
        return fallback, False
    model = gemini_model(keyv)
    if not model:
        return fallback, False
    slim = lambda t: {k: t[k] for k in ("name", "abbr", "cap_total", "dressed_total", "fwd", "def", "goalies", "avg_skater", "top_paid", "lineup_status")} | {
        "lines": [{"label": l["label"], "total": l["total"], "players": [{"name": p["n"], "cap_m": p["cap"], "contract": p["yrs"], "note": p.get("note")} for p in l["players"]]} for l in t["lines"]],
        "not_dressed": t["injuries"]}
    facts = {"game": f"{g['away']} at {g['home']}", "puck_drop_et": g["puck_drop"], "away": slim(A), "home": slim(H)}
    prompt = ("You write punchy, plain-English copy for a hockey fan page comparing how much salary-cap money each team dresses. "
              "Use ONLY the facts in this JSON; do not invent players, injuries, stats or records. The comparison is cap HIT dressed in tonight's lineup: "
              "phrase the headline like 'Minnesota dresses $6.48M more than Los Angeles tonight' (do not add 'cap hit', 'cap money' or 'in cap'), never 'cap space' (cap space is unused room under the cap and is not what is being compared). "
              "Dollar amounts must be written like $4.20M with two decimals "
              "and must be values from the facts (or exact differences of two of them). Return JSON: "
              '{"headline": one sentence under 90 characters stating who dresses more money and by how much, '
              '"takes": [three one-sentence takes: top line vs top line, top pair vs top pair, goalie vs goalie], '
              '"notes": [3 to 5 short value notes: bargains, overpays, expiring contracts, money sitting out]}.\n\nFACTS:\n' + json.dumps(facts))
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"responseMimeType": "application/json", "temperature": 0.6}}).encode()
    req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                 data=body, headers={"Content-Type": "application/json", "x-goog-api-key": keyv})
    try:
        with urllib.request.urlopen(req, timeout=150) as r:
            res = json.loads(r.read())
        out = json.loads(res["candidates"][0]["content"]["parts"][0]["text"])
    except Exception as err:
        log(f"Gemini unavailable for {g['id']}: {err}")
        return fallback, False
    ok_amounts = allowed_amounts(A, H)
    def clean(s, limit):
        if not isinstance(s, str) or not s.strip() or len(s) > limit:
            return None
        for amt in re.findall(r"\$(\d+(?:\.\d+)?)\s*M", s):
            if amt not in ok_amounts:
                log(f"Gemini amount ${amt}M not in facts; using template text")
                return None
        return s.strip()
    headline, matchups, notes = fallback
    used = False
    h = clean(out.get("headline"), 120)
    if h:
        h = tidy_headline(h)
    if h and re.search(r"cap space|cap room", h, re.I):
        log("Gemini headline talked about cap space; using template headline")
        h = None
    if h:
        headline, used = h, True
    takes = out.get("takes") or []
    if len(takes) == 3 and all(clean(t, 260) for t in takes):
        matchups = [dict(m, take=clean(t, 260)) for m, t in zip(matchups, takes)]
        used = True
    ns = [clean(n, 260) for n in (out.get("notes") or [])]
    if 3 <= len(ns) <= 5 and all(ns):
        notes, used = ns, True
    return (headline, matchups, notes), used


# ---------------------------------------------------------------- one report
def build_report(g, prev):
    started = g["state"] in STARTED
    teams = {}
    for side in ("away", "home"):
        dk = dressed_from_boxscore(g["nhl_id"], side) if started else None
        teams[side] = team_block(g[side], g[f"{side}_abbr"], goalie_lookup(g["date"], g[side]), dk)
    A, H = teams["away"], teams["home"]

    # what changed since the last version
    changes = list((prev or {}).get("lineup_changes", []))
    if prev:
        for t, old in ((A, prev["away"]), (H, prev["home"])):
            was, now = old.get("_dressed", {}), t["_dressed"]
            ins = [f"{now[k][0]} ({M(now[k][1])})" for k in now if k not in was]
            outs = [f"{was[k][0]} ({M(was[k][1])})" for k in was if k not in now]
            if ins or outs:
                changes.append(f"{t['abbr']}: " + "; ".join(([", ".join(ins) + " in"] if ins else []) + ([", ".join(outs) + " out"] if outs else [])))
            if t["_starter"] and t["_starter"] != old.get("_starter"):
                changes.append(f"{t['abbr']}: {t['_starter']} now in net (was {old.get('_starter') or 'not announced'})")
            elif t["_starter_status"] == "Confirmed" and old.get("_starter_status") != "Confirmed":
                changes.append(f"{t['abbr']}: {t['_starter']} confirmed as starter")
        changes = list(dict.fromkeys(changes))

    fallback = template_text(g, A, H)
    changed = not prev or len(changes) != len(prev.get("lineup_changes", []))
    if changed:
        (headline, matchups, notes), ai = gemini_text(g, A, H, fallback)
    else:  # nothing moved: keep the earlier wording (saves Gemini quota)
        headline, matchups, notes, ai = prev["headline"], prev["matchups"], prev["notes"], prev.get("_ai", False)
        if abs(sum(m["away"] or 0 for m in matchups) - sum(m["away"] or 0 for m in fallback[1])) > 0.01:
            headline, matchups, notes, ai = (*fallback, False)

    unit = lambda t, lab: next((l for l in t["lines"] if l["label"] == lab), {"total": 0, "players": []})
    l1a, l1h = unit(A, "L1")["total"], unit(H, "L1")["total"]
    hurt = lambda t: round(sum(i["cap"] or 0 for i in t["injuries"]), 2)
    drop = dt.datetime.fromisoformat(g["puck_drop"])
    status = ("Lineups are the NHL's official game rosters." if started else
              "Lineups are Daily Faceoff projections until puck drop; they're re-checked about 12, 6 and 3 hours, then 90 and 20 minutes before the game.")
    gaps = []
    for t in (A, H):
        nf = sum(len(l["players"]) for l in t["lines"] if l["label"][0] in "LE")
        nd = sum(len(l["players"]) for l in t["lines"] if l["label"][0] == "D")
        if nf < 12 or nd < 6:
            gaps.append(f"{t['abbr']} lineup lists only {nf} forwards and {nd} defensemen, so its dressed total may be low")
        nocap = [p["n"] for l in t["lines"] for p in l["players"] if not p["cap"]]
        if nocap:
            gaps.append(f"no cap figure found for {', '.join(nocap)} ({t['abbr']}), counted as $0")
    if gaps:
        status += " Data gaps: " + "; ".join(gaps) + "."
    return {
        "id": g["id"], "puck_drop": g["puck_drop"], "nhl_id": g["nhl_id"],
        "away_nick": g["away_nick"], "home_nick": g["home_nick"],
        "headline": headline, "date": drop.strftime("%a, %b %-d, %Y"), "time": drop.strftime("%-I:%M %p ET"), "venue": g["venue"],
        "status_note": status + " Cap figures come from Daily Faceoff (PuckPedia data).",
        "figures": [
            {"label": "Top lines gap comparison", "value": M(abs(round(l1a - l1h, 2))), "sub": f"{A['abbr']} {M(l1a)} vs {H['abbr']} {M(l1h)}"},
            {"label": "In net", "value": f"{M(unit(A, 'G')['players'][0]['cap'] if unit(A, 'G')['players'] else None)} vs {M(unit(H, 'G')['players'][0]['cap'] if unit(H, 'G')['players'] else None)}",
             "sub": f"{A['_starter'] or '?'} vs {H['_starter'] or '?'}"},
            {"label": f"Not dressed, {A['abbr']}", "value": M(hurt(A)), "sub": ", ".join(i["n"] for i in A["injuries"][:4]) or "Nobody listed"},
            {"label": f"Not dressed, {H['abbr']}", "value": M(hurt(H)), "sub": ", ".join(i["n"] for i in H["injuries"][:4]) or "Nobody listed"},
        ],
        "away": A, "home": H, "matchups": matchups, "notes": notes,
        "sources": [{"label": f"Daily Faceoff: {A['name']} lines", "url": A["_src"]},
                    {"label": f"Daily Faceoff: {H['name']} lines", "url": H["_src"]},
                    {"label": "Daily Faceoff: starting goalies", "url": f"https://www.dailyfaceoff.com/starting-goalies/{g['date']}"},
                    {"label": "NHL.com game center", "url": f"https://www.nhl.com/gamecenter/{g['nhl_id']}"}],
        "caveats": "Dressed totals count the players listed in the lineup. "
                   + ("Headline and notes written by Gemini from these numbers; every dollar figure was checked against the data." if ai else
                      "Headline and notes are generated from the numbers."),
        "generated": "Updated " + NOW.astimezone(ET).strftime("%a %b %-d, %-I:%M %p ET"),
        "lineup_checked": NOW.astimezone(ET).isoformat(timespec="minutes"),
        "lineup_checks": list((prev or {}).get("lineup_checks", [])),
        "lineup_changes": changes, "_ai": ai, "code_v": REPORT_V,
    }


# ---------------------------------------------------------------- main
# ---------------------------------------------------------------- matchup stats (refreshed every 6 hours)
STATS_FILE = ROOT / "data" / "stats.json"
STATS_MAX_AGE = dt.timedelta(hours=6)
STATS_VERSION = 9
REPORT_V = 4  # bump to rebuild today's reports once after a fix  # bump when gathering changes, to refresh right away


def season_ids():
    d = NOW.astimezone(ET)
    start = d.year if d.month >= 9 else d.year - 1
    return f"{start}{start + 1}", str(start)   # NHL "20262027", MoneyPuck "2026"


def _csv(url):
    import csv, io
    return list(csv.DictReader(io.StringIO(fetch(url, as_json=False))))


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rank(values, key, reverse=True):
    order = sorted((v for v in values if v.get(key) is not None), key=lambda v: v[key], reverse=reverse)
    for i, v in enumerate(order, 1):
        v[key + "_rank"] = i


def gather_stats(abbrs, opp=None):
    opp = opp or {}
    """Team, player, goalie and news numbers for the teams on the page. Free sources only."""
    nhl_season, mp_season = season_ids()
    teams = {}
    standings = fetch("https://api-web.nhle.com/v1/standings/now").get("standings", [])
    nick = {s["teamAbbrev"]["default"]: (s.get("teamCommonName") or {}).get("default") or s["teamName"]["default"].split()[-1] for s in standings}
    place = {s["teamAbbrev"]["default"]: (s.get("placeName") or {}).get("default", "") for s in standings}
    def others(ab):  # names of teams that aren't this team or tonight's opponent
        keep = {ab, opp.get(ab)}
        out = []
        for a in nick:
            if a in keep:
                continue
            out.append(nick[a])
            if place.get(a) and not any(place.get(k) == place.get(a) for k in keep if k):  # e.g. "Tampa Bay", not "New York" vs Rangers/Islanders
                out.append(place[a])
        return out
    name_to_abbr = {}
    for s in standings:
        ab = s["teamAbbrev"]["default"]
        name_to_abbr[plain(s["teamName"]["default"]).lower()] = ab
        teams[ab] = {"record": f"{s.get('wins', 0)}-{s.get('losses', 0)}-{s.get('otLosses', 0)}",
                     "points": s.get("points"), "l10": f"{s.get('l10Wins', 0)}-{s.get('l10Losses', 0)}-{s.get('l10OtLosses', 0)}",
                     "streak": f"{s.get('streakCode', '')}{s.get('streakCount', '')}",
                     "ptspct": _f(s.get("pointPctg")), "winpct": _f(s.get("winPctg")),
                     "conf": (s.get("conferenceName") or "").replace("ern", "") or s.get("conferenceAbbrev", ""),
                     "conf_rank": s.get("conferenceSequence"), "div": s.get("divisionName", ""),
                     "div_rank": s.get("divisionSequence"), "wc": s.get("wildcardSequence"),
                     "gd": s.get("goalDifferential")}
    _rank(list(teams.values()), "gd")
    for conf in {v.get("conf") for v in teams.values()}:  # playoff picture: top 3 per division + 2 wild cards
        members = [v for v in teams.values() if v.get("conf") == conf]
        cut = next((v.get("points") for v in members if v.get("wc") == 2), None)
        for v in members:
            inside = (v.get("div_rank") or 99) <= 3 or v.get("wc") in (1, 2)
            if inside:
                v["playoff"] = f"{v['div_rank']} in {v['div']}" if (v.get("div_rank") or 99) <= 3 else f"wild card {v['wc']}"
                v["in"] = True
            else:
                back = (cut - v["points"]) if cut is not None and v.get("points") is not None else None
                v["playoff"] = f"out, {back} pts back" if back is not None else "out"
                v["in"] = False
    try:  # the NHL stats API only accepts this exact query shape (changed Dec 2026)
        summ = fetch("https://api.nhle.com/stats/rest/en/team/summary?isAggregate=false&isGame=false"
                     "&sort=%5B%7B%22property%22:%22points%22,%22direction%22:%22DESC%22%7D,%7B%22property%22:%22wins%22,%22direction%22:%22DESC%22%7D,%7B%22property%22:%22teamId%22,%22direction%22:%22ASC%22%7D%5D"
                     "&start=0&limit=50&factCayenneExp=gamesPlayed%3E=1"
                     f"&cayenneExp=gameTypeId=2%20and%20seasonId%3C={nhl_season}%20and%20seasonId%3E={nhl_season}").get("data", [])
    except Exception as err:
        log("team summary:", err)
        summ = []
    rows = []
    for r in summ:
        ab = name_to_abbr.get(plain(r.get("teamFullName", "")).lower())
        if not ab:
            continue
        row = {"abbr": ab, "pp": _f(r.get("powerPlayPct")), "pk": _f(r.get("penaltyKillPct")), "fo": _f(r.get("faceoffWinPct"))}
        rows.append(row)
    for k in ("pp", "pk", "fo"):
        _rank(rows, k)
    for row in rows:
        teams.setdefault(row["abbr"], {}).update({k: v for k, v in row.items() if k != "abbr"})
    try:  # MoneyPuck: free for non-commercial use with credit
        mp = _csv(f"https://moneypuck.com/moneypuck/playerData/seasonSummary/{mp_season}/regular/teams.csv")
        five = [r for r in mp if r.get("situation") == "5on5"]
        adv = []
        for r in five:
            gf, ga, sf, sa = (_f(r.get(k)) for k in ("goalsFor", "goalsAgainst", "shotsOnGoalFor", "shotsOnGoalAgainst"))
            pdo = (gf / sf + 1 - ga / sa) if sf and sa and gf is not None and ga is not None else None
            caf, caa, xf, xa = (_f(r.get(k)) for k in ("shotAttemptsFor", "shotAttemptsAgainst", "xGoalsFor", "xGoalsAgainst"))
            cf = caf / (caf + caa) if caf and caa else _f(r.get("corsiPercentage"))
            xgf = xf / (xf + xa) if xf and xa else _f(r.get("xGoalsPercentage"))
            adv.append({"abbr": r["team"], "cf": cf, "xgf": xgf, "pdo": pdo})
        for k in ("cf", "xgf", "pdo"):
            _rank(adv, k)
        for row in adv:
            teams.setdefault(row["abbr"], {}).update({k: v for k, v in row.items() if k != "abbr"})
        gl = _csv(f"https://moneypuck.com/moneypuck/playerData/seasonSummary/{mp_season}/regular/goalies.csv")
        mp_goalies = {}
        for r in gl:
            if r.get("situation") != "all":
                continue
            xg, g = _f(r.get("xGoals")), _f(r.get("goals"))
            mp_goalies.setdefault(r["team"], []).append({"name": r["name"], "gsax": round(xg - g, 1) if xg is not None and g is not None else None,
                                                         "xga": round(xg, 1) if xg is not None else None, "gp": int(_f(r.get("games_played")) or 0)})
        qualified = sorted((g for gs in mp_goalies.values() for g in gs if g["gp"] >= 5 and g["gsax"] is not None), key=lambda g: -g["gsax"])
        for i, g in enumerate(qualified, 1):
            g["rk"] = i  # league rank among goalies with 5+ games
    except Exception as err:
        log("MoneyPuck:", err)
        mp_goalies = {}
    mp_lines = {}
    try:  # 5-on-5 numbers for each forward line and defense pair
        for r in _csv(f"https://moneypuck.com/moneypuck/playerData/seasonSummary/{mp_season}/regular/lines.csv"):
            if r.get("team") not in abbrs or r.get("situation") != "5on5" or (_f(r.get("icetime")) or 0) < 300:
                continue  # 5+ minutes together
            caf, caa, xf, xa = (_f(r.get(k)) for k in ("shotAttemptsFor", "shotAttemptsAgainst", "xGoalsFor", "xGoalsAgainst"))
            key = "|".join(sorted(plain(n).lower() for n in r["name"].split("-")))
            mp_lines.setdefault(r["team"], {})[key] = {
                "cf": round(caf / (caf + caa), 4) if caf is not None and caa and caf + caa else _f(r.get("corsiPercentage")),
                "xgf": round(xf / (xf + xa), 4) if xf is not None and xa and xf + xa else _f(r.get("xGoalsPercentage")),
                "toi": int(_f(r.get("icetime")) or 0)}
    except Exception as err:
        log("MoneyPuck lines:", err)
    players, goalies, news, more = {}, {}, {}, {}
    league, league_g = [], []
    for ab in sorted(teams):
        try:
            club = fetch(f"https://api-web.nhle.com/v1/club-stats/{ab}/now")
            for p in club.get("skaters", []):
                league.append((p.get("playerId"), p.get("points", 0) or 0, p.get("positionCode")))
            for p in club.get("goalies", []):
                if (p.get("gamesPlayed") or 0) >= 5 and p.get("savePercentage") is not None:
                    league_g.append((p.get("playerId"), p["savePercentage"]))
        except Exception as err:
            log(f"club stats {ab}:", err)
    def ranks(rows):
        out, prev, rank = {}, None, 0
        for i, (pid, pts, _) in enumerate(sorted(rows, key=lambda r: -r[1]), 1):
            if pts != prev:
                rank, prev = i, pts
            out[pid] = rank
        return out
    pts_rank, d_rank = ranks(league), ranks([r for r in league if r[2] == "D"])
    sv_rank = {pid: i for i, (pid, _) in enumerate(sorted(league_g, key=lambda g: -g[1]), 1)}  # goalies with 5+ games
    for ab in sorted(abbrs):
        try:
            cs = fetch(f"https://api-web.nhle.com/v1/club-stats/{ab}/now")
            sk = cs.get("skaters", [])
            lasts = {}
            for p in sk + cs.get("goalies", []):
                lasts[p["lastName"]["default"]] = lasts.get(p["lastName"]["default"], 0) + 1
            nm = lambda p: (p["firstName"]["default"][0] + ". " if lasts.get(p["lastName"]["default"], 0) > 1 else "") + p["lastName"]["default"]
            top = sorted(sk, key=lambda p: (p.get("points", 0), p.get("goals", 0)), reverse=True)[:3]
            dmen = sorted([p for p in sk if p.get("positionCode") == "D"], key=lambda p: (p.get("points", 0), p.get("avgTimeOnIcePerGame", 0)), reverse=True)[:1]
            toi = lambda s: f"{int(round(s)) // 60}:{int(round(s)) % 60:02d}"
            players[ab] = {"top": [{"n": nm(p), "pts": p.get("points", 0), "g": p.get("goals", 0), "a": p.get("assists", 0),
                                    "rk": pts_rank.get(p.get("playerId"))} for p in top],
                           "d": [{"n": nm(p), "pts": p.get("points", 0), "toi": toi(p.get("avgTimeOnIcePerGame", 0) or 0),
                                  "rk": d_rank.get(p.get("playerId"))} for p in dmen]}
            gs = []
            for p in cs.get("goalies", []):
                last = nm(p)
                full_name = p["firstName"]["default"] + " " + p["lastName"]["default"]
                mpm = next((m for m in mp_goalies.get(ab, []) if plain(m["name"]).lower() == plain(full_name).lower()), None) or \
                      next((m for m in mp_goalies.get(ab, []) if plain(m["name"]).lower().endswith(plain(p["lastName"]["default"]).lower())), {})
                gs.append({"n": p["lastName"]["default"], "full": full_name, "gp": p.get("gamesPlayed", 0),
                           "sv": _f(p.get("savePercentage")), "gaa": _f(p.get("goalsAgainstAverage")),
                           "gsax": mpm.get("gsax"), "xga": mpm.get("xga"), "gsax_rk": mpm.get("rk"),
                           "sv_rk": sv_rank.get(p.get("playerId"))})
            goalies[ab] = gs
        except Exception as err:
            log(f"club stats {ab}:", err)
        try:  # headlines and links only
            full = next((n for n, a in name_to_abbr.items() if a == ab), ab)
            team_name = next((s["teamName"]["default"] for s in standings if s["teamAbbrev"]["default"] == ab), full)
            q = urllib.request.quote(f'"{team_name}" when:3d')
            xml = fetch(f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en", as_json=False)
            items = []
            for it in re.findall(r"<item>(.*?)</item>", xml, re.S)[:40]:
                title = re.search(r"<title>(.*?)</title>", it, re.S)
                link = re.search(r"<link>(.*?)</link>", it, re.S)
                src = re.search(r"<source[^>]*>(.*?)</source>", it, re.S)
                if not (title and link):
                    continue
                import html as _h
                tt, so = _h.unescape(title.group(1)).strip(), _h.unescape(src.group(1)).strip() if src else ""
                if so and tt.endswith(" - " + so):
                    tt = tt[: -len(so) - 3]
                if re.search(r"(?i)\bodds\b|\bpicks?\b|\bprediction|\bbet(ting|s)?\b|\bparlay", tt):
                    continue  # skip betting spam
                if is_recap(tt):
                    continue  # no recaps of games already played, no pages that just list lines
                if PREVIEWISH.search(tt) and any(re.search(r"(?i)\b" + re.escape(n) + r"\b", tt) for n in others(ab)):
                    continue  # a preview of some other game
                if says_any(tt, others(ab)) and not says_any(tt, [nick.get(ab), place.get(ab)]):
                    continue  # a story about some other team
                o = opp.get(ab)
                says = lambda names: any(n and re.search(r"(?i)\b" + re.escape(n) + r"\b", tt) for n in names)
                if o and says([nick.get(o), place.get(o)]) and not says([nick.get(ab), place.get(ab)]) and not PREVIEWISH.search(tt):
                    continue  # a story about tonight's opponent, not this team
                items.append({"t": tt, "u": link.group(1).strip(), "s": so, "score": story_score(tt)})
            items.sort(key=lambda x: -x["score"])  # previews, opinion and storylines first (stable: newest first within a tier)
            picked, seen, previews = [], [], 0
            stop = {"the", "a", "an", "to", "of", "and", "for", "in", "on", "with", "as", "at", "vs", "is", "nhl"}
            for x in items:
                norm = re.sub(r"[^a-z0-9 ]", " ", x["t"].lower())
                words = {w for w in norm.split() if w not in stop and len(w) > 2}
                if any(len(words & s) >= max(3, 0.5 * min(len(words), len(s))) for s in seen):
                    continue  # same story from another outlet
                if PREVIEWISH.search(x["t"]):
                    if previews:
                        continue  # one preview per team is plenty
                    previews += 1
                seen.append(words)
                picked.append({k: v for k, v in x.items() if k != "score"})
                if len(picked) == 4:
                    break
            news[ab] = picked
            more[ab] = AGGR.get(ab) or "https://news.google.com/search?q=" + urllib.request.quote(f'"{team_name}"') + "&hl=en-US&gl=US&ceid=US:en"
        except Exception as err:
            log(f"news {ab}:", err)
    return {"version": STATS_VERSION, "fetched": NOW.isoformat(timespec="minutes"), "season": nhl_season, "teams": teams,
            "players": players, "goalies": goalies, "news": news, "more": more, "lines": mp_lines}


RECAP = re.compile(r"(?i)\brecap\b|\bpostgame\b|\bpost-game\b|\bhighlights?\b|\btakeaways\b|\bobservations\b|\bgrades?\b|player ratings"
                   r"|\b(beat|beats|defeat|defeats|topple|topples|edge|edges|top|tops|blank|blanks|rout|routs|rally|rallies|outlast|outlasts|"
                   r"double|doubles|down|downs|stun|stuns|hold off|holds off|fall to|falls to|fell to|lose to|loses to|lost to|drop|drops|"
                   r"snap|snaps|extend|extends|win|wins|won)\b.*\b(over|to|past|in (overtime|ot|shootout)|streak|skid)\b"
                   r"|\b\d{1,2}-\d{1,2}\b(?!\s*(season|year|contract))|\bgive up\b.*\blead\b|^GAME DAY\b|^.+ - .+ - [A-Z][a-z]{2} \d{1,2}, \d{4}$")
PREVIEW = re.compile(r"(?i)\bpreview\b|need to know|what to watch|keys to|storyline|\bmailbag\b|\bopinion\b|\bcolumn\b|\banalysis\b|"
                     r"\bwhy\b|\bshould\b|\bwhat (the|it|this)\b|\bhow (the|they)\b|\bquestions?\b|\btrade\b|\brumou?rs?\b|"
                     r"\bdeadline\b|\bstruggl|\bturnaround\b|\bplayoff (race|push|picture)\b|\bfuture\b|\bextension\b|\bnotebook\b|"
                     r"\bmorning skate\b|\blines?\b|\binjur|\breturn")


NOT_STORY = re.compile(r"(?i)line combinations?|line combos?\b|lines?,? (and )?(defensive |defense |d )?pairings|defensive pairings|"
                       r"projected lineups?|lineups? for|starting goalies|"
                       r"depth chart|roster \| |schedule|tickets|standings")
PREVIEWISH = re.compile(r"(?i)\bpreview\b|\bvs\.?\b|\bversus\b| @ |\bgm \d+|\bgame ?day\b|need to know|what to watch|countdown|how to watch|game central|nuts (&|and) bolts|game information|\bat\b.*\|")


# team news aggregators (sportsaggr.com network): only the Canadian teams have one
AGGR = {"MTL": "https://canadiensaggr.com", "TOR": "https://mapleleafsaggr.com", "WPG": "https://jetsaggr.com",
        "EDM": "https://oilersaggr.com", "CGY": "https://flamesaggr.com", "VAN": "https://canucksaggr.com",
        "OTT": "https://senatorsaggr.com"}


def says_any(title, names):
    return any(n and re.search(r"(?i)\b" + re.escape(n) + r"\b", title) for n in names)


def tidy_headline(h):
    h = re.sub(r"(?i)\s+(in\s+)?(cap hit|cap money|cap dollars|in cap|salary)(?=\s+(than|on|tonight|today)\b|[.!]?$)", "", h)
    return re.sub(r"\s{2,}", " ", h).strip()


def is_recap(title):
    return bool(RECAP.search(title) or NOT_STORY.search(title))


def story_score(title):
    return 2 if PREVIEW.search(title) else 1


def load_stats(abbrs, opp=None):
    old = json.loads(STATS_FILE.read_text()) if STATS_FILE.exists() else {}
    fresh = old.get("fetched") and NOW - dt.datetime.fromisoformat(old["fetched"]) < STATS_MAX_AGE
    if fresh and old.get("version") == STATS_VERSION and set(abbrs) <= set(old.get("players", {})):
        return old
    try:
        new = gather_stats(abbrs, opp)
    except Exception as err:
        log("stats:", err)
        return old
    STATS_FILE.write_text(json.dumps(new, indent=1))
    log(f"stats refreshed for {len(abbrs)} teams")
    return new


WATCH_WINDOW = dt.timedelta(hours=8)  # in this window, also re-check whenever Daily Faceoff updates


def dfo_changed(g, prev, drop):
    if g["state"] in STARTED or not (NOW < drop <= NOW + WATCH_WINDOW):
        return False
    if NOW.minute % 30 >= 15:  # look every 30 minutes (the timer runs every 15)
        return False
    for side in ("away", "home"):
        try:
            upd = next_data(f"https://www.dailyfaceoff.com/teams/{slug(g[side])}/line-combinations")["combinations"].get("updatedAt")
        except Exception as err:
            log(f"dfo watch {g['id']}: {err}")
            continue
        if upd and upd != prev.get(side, {}).get("_dfo_upd"):
            log(f"{g['id']}: Daily Faceoff updated {side} lines ({upd})")
            return True
    return False


def due_check(g, rep):
    mins = (dt.datetime.fromisoformat(g["puck_drop"]) - NOW).total_seconds() / 60
    done = set(rep.get("lineup_checks", [])) if rep else set()
    if g["state"] in STARTED:
        return None if "roster" in done else "roster"
    for name, before, _, _ in reversed(PASSES):  # the latest pass that's due
        if mins <= before and name not in done:
            return name
    return None


def next_check(drop, mins, done):
    """When the next lineup check will happen, for the line at the top of the report."""
    if "roster" in done:
        return None  # final: official game roster already used
    left = [p for p in PASSES if p[0] not in done and p[1] < mins]
    if left:
        name, _, nominal, label = max(left, key=lambda p: p[1])
        return {"at": (drop - dt.timedelta(minutes=nominal)).isoformat(), "label": f"about {label} before puck drop"}
    return {"at": drop.isoformat(), "label": "official game roster at puck drop"}


def main():
    REPORTS.mkdir(parents=True, exist_ok=True)
    DOCS.mkdir(parents=True, exist_ok=True)
    # 1. clean up
    for f in REPORTS.glob("*.json"):
        r = json.loads(f.read_text())
        if dt.datetime.fromisoformat(r["puck_drop"]) + KEEP_AFTER < NOW:
            f.unlink()
            log("deleted", f.name)
    # 2-3. create / re-check
    games = schedule()
    for g in games:
        f = REPORTS / f"{g['id']}.json"
        prev = json.loads(f.read_text()) if f.exists() else None
        drop = dt.datetime.fromisoformat(g["puck_drop"])
        if prev is None and not (drop - CREATE_LEAD <= NOW <= drop + KEEP_AFTER):
            continue
        check = due_check(g, prev) if prev else "new"
        if not check and prev.get("code_v") != REPORT_V and g["state"] not in STARTED:
            check = "refresh"  # built by older code: rebuild once
        if not check and prev and dfo_changed(g, prev, drop):
            check = "dfo"  # Daily Faceoff posted new lines since our last check
        if not check:
            continue
        try:
            rep = build_report(g, prev)
        except Exception as err:
            log(f"{g['id']}: {err}")
            if prev and check != "new":
                prev["lineup_checks"] = sorted(set(prev.get("lineup_checks", [])) | {check})
                prev["code_v"] = REPORT_V
                f.write_text(json.dumps(prev, indent=1))
            continue
        done = set(rep["lineup_checks"]) | ({check} if check != "new" else set())
        mins = (drop - NOW).total_seconds() / 60
        done |= {p[0] for p in PASSES if mins <= p[1]}  # fresh data covers earlier passes
        if g["state"] in STARTED:
            done |= {p[0] for p in PASSES} | {"roster"}
        rep["lineup_checks"] = sorted(done)
        rep["next_check"] = next_check(drop, mins, done)
        f.write_text(json.dumps(rep, indent=1))
        log(f"{g['id']}: {check} -> {rep['headline']}" + (f" | changes: {len(rep['lineup_changes'])}" if rep["lineup_changes"] else ""))
    CAPS_FILE.write_text(json.dumps(CAPS, indent=0, sort_keys=True))
    # 4. page
    reports = {}
    for f in sorted(REPORTS.glob("*.json")):
        r = json.loads(f.read_text())
        drop = dt.datetime.fromisoformat(r["puck_drop"])
        r["next_check"] = next_check(drop, (drop - NOW).total_seconds() / 60, set(r.get("lineup_checks", [])))
        for side in ("away", "home"):
            r[side] = {k: v for k, v in r[side].items() if not k.startswith("_")}
            for l in r[side]["lines"]:
                l["players"] = [{k: v for k, v in p.items() if k in ("n", "cap", "yrs", "note")} for p in l["players"]]
        reports[r["id"]] = {k: v for k, v in r.items() if not k.startswith("_")}
    page_games = [{k: g[k] for k in ("id", "date", "puck_drop", "away", "home", "away_abbr", "home_abbr", "venue")} for g in games]
    for rid, r in reports.items():
        if not any(x["id"] == rid for x in page_games):
            page_games.append({"id": rid, "date": r["puck_drop"][:10], "puck_drop": r["puck_drop"], "away": r["away"]["name"],
                               "home": r["home"]["name"], "away_abbr": r["away"]["abbr"], "home_abbr": r["home"]["abbr"], "venue": r["venue"]})
    abbrs = {r[side]["abbr"] for r in reports.values() for side in ("away", "home")}
    opp = {}
    for r in sorted(reports.values(), key=lambda r: r["puck_drop"]):  # each team's next game on the page
        opp.setdefault(r["away"]["abbr"], r["home"]["abbr"])
        opp.setdefault(r["home"]["abbr"], r["away"]["abbr"])
    stats = load_stats(abbrs, opp) if abbrs else {}
    data = {"games": sorted(page_games, key=lambda g: g["puck_drop"]), "reports": reports, "stats": stats}
    site = os.environ.get("SITE_URL", "")
    cname = (ROOT / "CNAME").read_text().strip() if (ROOT / "CNAME").exists() else ""
    if cname:  # custom domain: GitHub Pages reads docs/CNAME
        (DOCS / "CNAME").write_text(cname + "\n")
        site = site or f"https://{cname}/"
    repo = os.environ.get("GITHUB_REPOSITORY", "")  # set by GitHub Actions, e.g. gamedaycap/gamedaycap.github.io
    if not site and "/" in repo:
        owner, name = repo.split("/", 1)
        site = f"https://{name}/" if name.lower() == f"{owner.lower()}.github.io" else f"https://{owner.lower()}.github.io/{name}/"
    site = site.rstrip("/") + "/"
    html = ((ROOT / "template.html").read_text()
            .replace("__SITE_URL__", site if site != "/" else "")
            .replace("__DATA__", json.dumps(data).replace("</", "<\\/")))
    (DOCS / "index.html").write_text(html)
    for asset in ("logo.webp", "og.png"):
        if (ROOT / "assets" / asset).exists():
            shutil.copyfile(ROOT / "assets" / asset, DOCS / asset)
    (DOCS / ".nojekyll").write_text("")
    log(f"Built docs/index.html: {len(page_games)} games, {len(reports)} reports")


def check_gemini():
    """Try Gemini on an existing report without saving anything."""
    if not os.environ.get("GEMINI_API_KEY"):
        print("Gemini check: no key set (secret GEMINI_API_KEY or FREE_GEMINI_KEY); template text will be used.")
        return
    files = sorted(REPORTS.glob("*.json"))
    if not files:
        print("Gemini check: no report to test with yet.")
        return
    r = json.loads(files[0].read_text())
    g = {"id": r["id"], "away": r["away"]["name"], "home": r["home"]["name"], "puck_drop": r["puck_drop"]}
    nick = lambda side: r.get(f"{side}_nick") or {"Blue Jackets": "Blue Jackets", "Maple Leafs": "Maple Leafs", "Red Wings": "Red Wings", "Golden Knights": "Golden Knights"}.get(" ".join(r[side]["name"].split()[-2:]), r[side]["name"].split()[-1])
    fallback = template_text({**g, "away_nick": nick("away"), "home_nick": nick("home")}, r["away"], r["home"])
    (headline, matchups, notes), used = gemini_text(g, r["away"], r["home"], fallback)
    print(f"Gemini check ({_model[0] if _model else 'no model'}): " + ("WORKING" if used else "NOT used, see messages above"))
    print("  headline:", headline)
    for n in notes:
        print("  note:", n)


if __name__ == "__main__":
    check_gemini() if "--check-gemini" in sys.argv else main()
