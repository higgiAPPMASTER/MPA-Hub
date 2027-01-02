from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
import uvicorn, os, secrets, hashlib
import stripe
from supabase import create_client

app = FastAPI()

# ── Config ─────────────────────────────────────────────────────────────────────
SUPABASE_URL      = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY      = os.environ.get("SUPABASE_SERVICE_KEY", "")
STRIPE_SECRET     = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_PRICE_ID        = os.environ.get("STRIPE_PRICE_ID", "")
STRIPE_PRICE_ID_SINGLE = os.environ.get("STRIPE_PRICE_ID_SINGLE", "")
STRIPE_PRICE_ID_YEARLY = os.environ.get("STRIPE_PRICE_ID_YEARLY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
SITE_URL          = os.environ.get("SITE_URL", "http://localhost:8000")
SECRET_KEY        = os.environ.get("SECRET_KEY", secrets.token_hex(32))

stripe.api_key = STRIPE_SECRET
JWT_SECRET = os.environ.get("JWT_SECRET", "")

def make_app_token(email):
    from jose import jwt as _jwt
    from datetime import datetime, timedelta
    key = JWT_SECRET or SECRET_KEY
    return _jwt.encode({"sub": email, "exp": datetime.utcnow() + timedelta(days=30)}, key, algorithm="HS256")

# ── Cross-sport parlay (admin only) ──────────────────────────────────────────
# Each sport app exposes a read-only cached-picks JSON endpoint that accepts the
# hub's JWT. We mint a token for the admin, pull the latest cached picks from all
# four server-side (no fresh runs), normalize every market into one common leg
# shape, and feed them to the admin-only combined parlay builder. Admin runs each
# sport app first; this just reads whatever each app last cached.
SPORT_APPS = {
    "MLB": os.environ.get("MLB_URL", "https://moneyball-1.onrender.com"),
    "NHL": os.environ.get("NHL_URL", "https://nhl-shots.onrender.com"),
    "NBA": os.environ.get("NBA_URL", "https://nba-money-buckets.onrender.com"),
    "NFL": os.environ.get("NFL_URL", "https://nfl-money-bombs.onrender.com"),
}

def _am_to_dec(odds):
    """American odds -> decimal multiplier (mirror of each app's _amToDec)."""
    try:
        n = float(str(odds).replace("+", "").strip())
    except (TypeError, ValueError):
        return None
    if not n:
        return None
    return 1 + n / 100.0 if n > 0 else 1 + 100.0 / abs(n)

def _floor_ok(odds, floor=-500):
    """A priced leg only qualifies at -500 or better; None/empty is rejected."""
    if odds is None or odds == "":
        return False
    try:
        a = float(str(odds).replace("+", "").strip())
    except (TypeError, ValueError):
        return False
    if a == 0:
        return False
    return a >= floor

def _frac(h, t, rate=None):
    """Render a hit fraction like '6/10 (60%)' from whatever pieces exist."""
    if h is not None and t:
        return "%s/%s (%s%%)" % (h, t, rate) if rate not in (None, "") else "%s/%s" % (h, t)
    if rate not in (None, ""):
        return "%s%%" % rate
    return None

def _mklog(rows, vkeys, n=8):
    """Normalize a sport's recent-game log into [{d,v,opp}] for the 'why' ladder.
    vkeys is a tuple of candidate value keys (first present, non-None wins)."""
    out = []
    if isinstance(vkeys, str):
        vkeys = (vkeys,)
    for g in (rows or [])[:n]:
        if not isinstance(g, dict):
            continue
        v = None
        for k in vkeys:
            if g.get(k) is not None:
                v = g.get(k)
                break
        if v is None:
            continue
        out.append({"d": g.get("d") or g.get("date") or "",
                    "v": v, "opp": g.get("opp") or g.get("o") or ""})
    return out

def _why(head=None, stats=None, log=None, log_label=None):
    """Bundle the reasoning behind a pick: a headline, key/value stats, and a
    recent-game ladder. Empty pieces are dropped so the modal only shows real data."""
    w = {}
    if head:
        w["head"] = head
    if stats:
        s = [[a, b] for a, b in stats if b not in (None, "", "None")]
        if s:
            w["stats"] = s
    if log:
        w["log"] = log
        if log_label:
            w["logLabel"] = log_label
    return w or None

def _mk_leg(sport, player, team, opp, market, line, side, odds, rate=0, why=None):
    dec = _am_to_dec(odds)
    if not dec:
        return None
    pair = [x for x in [team, opp] if x]
    game = " vs ".join(sorted(pair)) if len(pair) == 2 else (("vs " + opp) if opp else (team or ""))
    leg = {"sport": sport, "player": player or "", "team": team or "", "opp": opp or "",
           "market": market or "", "line": line, "side": side or "OVER",
           "odds": str(odds), "dec": round(dec, 4), "rate": int(rate or 0), "game": game}
    if why:
        leg["why"] = why
    return leg

def _dedup_best(legs, by="player_market"):
    """Keep the single best leg per key (priced, then rate, then odds). `by` mirrors
    each app's own pool granularity:
      "player"             -> one best leg per player            (NFL pool)
      "player_market"      -> one best leg per player+market     (MLB type|stat, NBA player|stat)
      "player_market_side" -> one best leg per player+market+side (NHL: keeps the OVER
                              AND the UNDER side of the same market so both are draftable).
    For "player"/"player_market" side is NOT in the key, so a conflicting OVER and UNDER
    for the same player/market collapse to the better one."""
    best = {}
    for lg in legs:
        if not lg:
            continue
        if by == "player":
            key = (lg["sport"], lg["player"])
        elif by == "player_market_side":
            key = (lg["sport"], lg["player"], lg["market"], lg["side"])
        else:
            key = (lg["sport"], lg["player"], lg["market"])
        score = (1 if lg["dec"] else 0, lg["rate"], min(lg["dec"] or 0, 11))
        cur = best.get(key)
        if cur is None or score > cur[0]:
            best[key] = (score, lg)
    return [v[1] for v in best.values()]

def _legs_mlb(r):
    out = []
    if not isinstance(r, dict):
        return out
    for p in (r.get("top9") or []) + (r.get("also_ran") or []):
        s4 = p.get("s4_pct")
        why = _why(
            head=("Records a hit in %s%% of head-to-head games" % s4) if s4 not in (None, "") else "Top hitter to record a hit",
            stats=[["Hit rate vs opp", ("%s%%" % s4) if s4 not in (None, "") else None],
                   ["Line", "0.5 hits"]],
            log=_mklog(p.get("recent_hit_log"), "h"),
            log_label="Recent games \u2014 hits")
        out.append(_mk_leg("MLB", p.get("full_name") or p.get("name"), p.get("team"),
                           p.get("opp"), "Hits", 0.5, "OVER", p.get("hit_odds"),
                           s4 or 0, why))
    for p in (r.get("under_picks") or []):
        u_stats = [["Lifetime vs pitcher", p.get("s1_disp")],
                   ["Under score", p.get("under_score")]]
        if _floor_ok(p.get("under_odds")):
            out.append(_mk_leg("MLB", p.get("name"), p.get("team"), p.get("opp"),
                               "Under Hits", 1.5, "UNDER", p.get("under_odds"), 0,
                               _why(head="Cold matchup / recent form \u2014 model leans under",
                                    stats=u_stats, log=_mklog(p.get("recent_hit_log"), "h"),
                                    log_label="Recent games \u2014 hits")))
        if _floor_ok(p.get("tb_under_odds")):
            out.append(_mk_leg("MLB", p.get("name"), p.get("team"), p.get("opp"),
                               "Under Total Bases", 1.5, "UNDER", p.get("tb_under_odds"), 0,
                               _why(head="Cold matchup / recent form \u2014 model leans under",
                                    stats=u_stats, log=_mklog(p.get("recent_hit_log"), "tb"),
                                    log_label="Recent games \u2014 total bases")))
    for p in ((r.get("pitcher_k") or {}).get("all") or []):
        if not (p.get("pick") and (p.get("starts") or 0) > 0):
            continue
        has_sugg = p.get("sugg_line") is not None
        side = "OVER" if has_sugg else p.get("pick")
        line = p.get("sugg_line") if has_sugg else p.get("line")
        odds = p.get("sugg_odds") if has_sugg else (
            p.get("over_odds") if p.get("pick") == "OVER" else p.get("under_odds"))
        why = _why(
            head=("Avg %s K vs a %s line" % (p.get("avg_k"), line)) if p.get("avg_k") not in (None, "") else None,
            stats=[["Avg K", p.get("avg_k")],
                   ["Blended", p.get("blended_avg_k") if p.get("blended_avg_k") is not None else p.get("blended")],
                   ["Hit rate", p.get("k_hit_rate") if p.get("k_hit_rate") not in (None, "") else p.get("hit_rate")],
                   ["Line", line]],
            log=_mklog(p.get("recent_k_log"), "v"),
            log_label="Recent starts \u2014 Ks")
        out.append(_mk_leg("MLB", p.get("name"), "", p.get("opp"), "Strikeouts", line, side, odds, 0, why))
    for p in (r.get("runs_picks") or []):
        od = p.get("over_odds") if p.get("pick") == "OVER" else p.get("under_odds")
        ln = p.get("line") if p.get("line") is not None else 0.5
        why = _why(
            head=("Scores a run in %s of games (%s)" % (p.get("rate_disp"), p.get("basis"))) if p.get("rate_disp") not in (None, "") else None,
            stats=[["Runs rate", p.get("rate_disp")], ["Basis", p.get("basis")],
                   ["Wilson LB", p.get("wilson")], ["Games", p.get("games")]],
            log=_mklog(p.get("recent_runs_log"), "r"),
            log_label="Recent games \u2014 runs")
        out.append(_mk_leg("MLB", p.get("name"), p.get("team"), p.get("opp"), "Runs", ln, p.get("pick"), od, 0, why))
    _prop_lbl = {"pitcher_hits_allowed": "Hits Allowed", "pitcher_outs": "Outs",
                 "pitcher_earned_runs": "Earned Runs", "pitcher_walks": "Walks Allowed"}
    for mkt, bucket in (r.get("pitcher_props") or {}).items():
        for p in ((bucket or {}).get("picks") or []):
            od = p.get("over_odds") if p.get("pick") == "OVER" else p.get("under_odds")
            why = _why(
                head=("Blend %s vs a %s line" % (p.get("blended"), p.get("line"))) if p.get("blended") not in (None, "") else None,
                stats=[["Career avg", p.get("career_avg")], ["Recent avg", p.get("recent_avg")],
                       ["Blended", p.get("blended")], ["Hit rate", p.get("hit_rate")],
                       ["Line", p.get("line")]],
                log=_mklog(p.get("recent_log"), "v"),
                log_label="Recent starts")
            out.append(_mk_leg("MLB", p.get("name"), p.get("team"), p.get("opp"),
                               _prop_lbl.get(mkt, mkt), p.get("line"), p.get("pick"), od, 0, why))
    return _dedup_best(out)

def _legs_nhl(r):
    out = []
    if not isinstance(r, dict):
        return out
    plays = []
    for k in ("picks", "rest", "ptsPicks", "ptsRest", "astPicks", "astRest", "savesPicks", "savesRest"):
        plays += (r.get(k) or [])
    for p in plays:
        if not p or not p.get("name"):
            continue
        name = p.get("name"); team = p.get("team"); opp = p.get("opponent")
        mkt = p.get("mkt") or "Shots on Goal"
        glog = _mklog(p.get("glog"), "v")
        line = p.get("realLine")
        if line is None:
            line = p.get("dispLine")
        if line is None:
            line = 1.5
        # OVER leg — the app's headline lean. Skip when the model tags the pick FADE
        # (it is telling you to bet the under, not force an over on that player).
        if p.get("tag") != "FADE" and _floor_ok(p.get("realOdds")):
            o_rate = p.get("vsLineRate") or p.get("rateB") or p.get("rateA") or 0
            why_o = _why(
                head=p.get("head"),
                stats=[["Avg", p.get("avg")],
                       ["Career vs opp", _frac(p.get("hitsA"), p.get("totA"), p.get("rateA"))],
                       ["L10 home/road", _frac(p.get("hitsB"), p.get("totB"), p.get("rateB"))],
                       ["Cleared line", _frac(p.get("vsLineHits"), p.get("vsLineTotal"), p.get("vsLineRate"))],
                       ["Projected", p.get("proj")], ["Line", line]],
                log=glog, log_label="Recent games")
            out.append(_mk_leg("NHL", name, team, opp, mkt, line, "OVER",
                               p.get("realOdds"), o_rate, why_o))
        # UNDER leg — every pick with a posted, priced under side. Mirrors the NHL
        # app's full UNDER tracks (shots/points/assists/saves) so all of them are
        # draftable in the hub, not just FADE-tagged players.
        if _floor_ok(p.get("realUnderOdds")):
            uline = p.get("underLine")
            if uline is None:
                uline = line
            u_rate = p.get("underRate") or 0
            why_u = _why(
                head=("Stays under %s in %s%% of recent games" % (uline, u_rate)) if u_rate else p.get("head"),
                stats=[["Avg", p.get("avg")],
                       ["Under line L10", _frac(p.get("underHits"), p.get("underTotal"), p.get("underRate"))],
                       ["Cleared line", _frac(p.get("vsLineHits"), p.get("vsLineTotal"), p.get("vsLineRate"))],
                       ["Projected", p.get("proj")], ["Line", uline]],
                log=glog, log_label="Recent games")
            out.append(_mk_leg("NHL", name, team, opp, mkt, uline, "UNDER",
                               p.get("realUnderOdds"), u_rate, why_u))
    return _dedup_best(out, "player_market_side")

def _legs_nfl(r):
    out = []
    if not isinstance(r, dict):
        return out
    for p in (r.get("all") or []):
        if not p or not p.get("name") or not p.get("pick"):
            continue
        if p.get("score") is None or (p.get("score") or 0) < 55:  # NFL pool gate (matches _parlayPool)
            continue
        pick = p.get("pick")
        side = "OVER" if pick in ("O", "OVER") else "UNDER" if pick in ("U", "UNDER") else pick
        odds = p.get("realOdds") if side == "OVER" else p.get("realUnderOdds") if side == "UNDER" else None
        if not _floor_ok(odds):
            continue
        line = p.get("realLine")
        if line is None:
            line = p.get("dispLine")
        rate = p.get("vsLineRate") or p.get("rateB") or p.get("rateA") or 0
        why = _why(
            head=p.get("head"),
            stats=[["Avg", p.get("avg")],
                   ["Career vs opp", _frac(p.get("hitsA"), p.get("totA"), p.get("rateA"))],
                   ["Recent home/road", _frac(p.get("hitsB"), p.get("totB"), p.get("rateB"))],
                   ["Cleared line", _frac(p.get("vsLineHits"), p.get("vsLineTotal"), p.get("vsLineRate"))],
                   ["Score", p.get("score")], ["Line", line]],
            log=_mklog(p.get("glog"), "v"),
            log_label="Recent games")
        out.append(_mk_leg("NFL", p.get("name"), p.get("team"), p.get("opponent"),
                           p.get("mkt") or p.get("label") or "", line, side, odds, rate, why))
    return _dedup_best(out, "player")

def _legs_nba(r):
    out = []
    if not isinstance(r, dict):
        return out
    for p in (r.get("all_picks") or []):
        if not p:
            continue
        mpg = p.get("mpg")
        if mpg is not None and mpg < 18:
            continue
        line = p.get("dk_line")
        if line is None:
            line = p.get("fd_line")
        stat = p.get("stat_label") or p.get("stat") or ""
        pat = bool(p.get("has_consistency"))
        cands = []
        if pat:
            cands.append(("OVER", p.get("pct") or 0))
        lr = p.get("line_rec")
        if lr and not (pat and lr != "OVER"):
            cands.append((lr, p.get("line_rec_pct") or 0))
        sr = p.get("streak_rec")
        if sr and not (pat and sr != "OVER"):
            cands.append((sr, min(99, 85 + (p.get("streak_n") or 0))))
        ar = p.get("alt_rec")
        if ar and not (pat and ar != "OVER"):
            cands.append((ar, 0))
        why = _why(
            head=("Recent avg %s vs a %s line" % (p.get("recent_avg"), line)) if p.get("recent_avg") not in (None, "") else None,
            stats=[["Recent avg", p.get("recent_avg")], ["Gap vs line", p.get("gap")],
                   ["Consistency %", p.get("pct")], ["Line rec", p.get("line_rec")],
                   ["Streak rec", p.get("streak_rec")], ["Min/game", p.get("mpg")]],
            log=_mklog(p.get("glog"), "v"),
            log_label="Recent games vs opp")
        for side, conf in cands:
            odds = (p.get("dk_over_odds") or p.get("fd_odds")) if side == "OVER" else p.get("dk_under_odds")
            if not _floor_ok(odds):
                continue
            out.append(_mk_leg("NBA", p.get("player"), p.get("team"), p.get("opp"),
                               stat, line, side, odds, conf, why))
    return _dedup_best(out)

async def _fetch_sport_legs(token, dates):
    import asyncio
    import httpx
    # `dates` is a per-sport map {MLB,NHL,NBA,NFL: "YYYY-MM-DD"} so playoff slates on
    # different days (e.g. NHL tomorrow, NBA in 2 days) can be combined in one pool.
    endpoints = {
        "MLB": (SPORT_APPS["MLB"] + "/api/results/" + dates["MLB"], None),
        "NHL": (SPORT_APPS["NHL"] + "/api/cached", {"target_date": dates["NHL"]}),
        "NBA": (SPORT_APPS["NBA"] + "/api/cached", {"target_date": dates["NBA"]}),
        "NFL": (SPORT_APPS["NFL"] + "/api/cached", {"target_date": dates["NFL"]}),
    }
    normalizers = {"MLB": _legs_mlb, "NHL": _legs_nhl, "NBA": _legs_nba, "NFL": _legs_nfl}
    headers = {"Authorization": "Bearer " + token}

    async def one(client, sport):
        url, params = endpoints[sport]
        try:
            resp = await client.get(url, params=params, headers=headers)
            if resp.status_code != 200:
                return sport, {"ok": False, "error": "HTTP " + str(resp.status_code), "legs": []}
            legs = [l for l in normalizers[sport](resp.json()) if l]
            return sport, {"ok": True, "error": "", "legs": legs}
        except Exception as e:
            return sport, {"ok": False, "error": str(e)[:160], "legs": []}

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        pairs = await asyncio.gather(*[one(client, s) for s in endpoints])
    return {sport: info for sport, info in pairs}


async def _fetch_sport_bets(token):
    """Fan out to every sport app's GET /api/bets (admin JWT), pull the {summary}
    block, so the hub can show one combined My Record across all four apps."""
    import asyncio
    import httpx
    headers = {"Authorization": "Bearer " + token}

    async def one(client, sport):
        url = SPORT_APPS[sport] + "/api/bets"
        try:
            resp = await client.get(url, params={"token": token, "settle": "true"}, headers=headers)
            if resp.status_code != 200:
                # Settlement runs ESPN calls per game date and can transiently rate-limit
                # (HTTP 429). Fall back to a read-only fetch so a settle hiccup never blanks
                # a sport on the combined My Record card; each app settles itself elsewhere.
                resp = await client.get(url, params={"token": token, "settle": "false"}, headers=headers)
            if resp.status_code != 200:
                return sport, {"ok": False, "error": "HTTP " + str(resp.status_code), "summary": None}
            return sport, {"ok": True, "error": "", "summary": (resp.json() or {}).get("summary")}
        except Exception as e:
            return sport, {"ok": False, "error": str(e)[:160], "summary": None}

    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        pairs = await asyncio.gather(*[one(client, s) for s in SPORT_APPS])
    return {sport: info for sport, info in pairs}

db = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

ADMIN_EMAIL    = os.environ.get("ADMIN_EMAIL", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

SESSIONS: dict[str, str] = {}

def hash_pw(pw: str) -> str:
    return hashlib.sha256((pw + SECRET_KEY).encode()).hexdigest()

def get_user(request: Request) -> str:
    sid = request.cookies.get("sid")
    return SESSIONS.get(sid, "") if sid else ""

def _norm_email(e: str) -> str:
    return (e or "").strip().lower()

def _find_subscriber(email: str):
    """Case-insensitive lookup of a subscriber row by email."""
    if not db:
        return None
    try:
        res = db.table("subscribers").select("*").ilike("email", _norm_email(email)).execute()
        return res.data[0] if res.data else None
    except Exception:
        return None

def _find_stripe_active(email: str):
    """(customer_id, subscription_id) for an active Stripe sub for this email, else ('','')."""
    email = _norm_email(email)
    if not email or not STRIPE_SECRET:
        return ("", "")
    try:
        custs = stripe.Customer.list(email=email, limit=20)
    except Exception:
        return ("", "")
    for c in custs.data:
        try:
            subs = stripe.Subscription.list(customer=c.id, status="all", limit=20)
        except Exception:
            continue
        for s in subs.data:
            if getattr(s, "status", "") in ("active", "trialing", "past_due"):
                return (c.id, s.id)
    return ("", "")

# ── HTML ───────────────────────────────────────────────────────────────────────
BASE_STYLE = """
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
@import url('https://fonts.googleapis.com/css2?family=Playfair+Display:wght@400;700;900&family=Source+Sans+Pro:wght@300;400;600;700&display=swap');
/* responsive: phones & tablets (mobile fit) */
html,body{max-width:100%;overflow-x:hidden}
img{max-width:100%;height:auto}
@media (max-width:1200px){table{display:block;width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;white-space:nowrap}}
@media (max-width:560px){table{font-size:12px}table th,table td{padding:6px 8px}}
*{margin:0;padding:0;box-sizing:border-box}
body{background:#0a0a0a;color:#fff;font-family:'Source Sans Pro',sans-serif;min-height:100vh}
.font-display{font-family:'Playfair Display',serif}
nav{position:fixed;top:0;width:100%;background:rgba(10,10,10,.9);backdrop-filter:blur(12px);border-bottom:1px solid #1c1c1c;z-index:100;padding:0 24px;height:80px;display:flex;align-items:center;justify-content:space-between}
.brand{display:flex;align-items:center;gap:12px;text-decoration:none}
.brand img{height:68px;width:68px;object-fit:contain;mix-blend-mode:lighten}
.brand-text{font-family:'Playfair Display',serif;font-size:40px;font-weight:900;letter-spacing:.01em;line-height:1}
.brand-text .m,.brand-text .a{color:#fff}
.brand-text .p{color:#f59e0b}
@media(max-width:640px){.brand-text{display:none}}
.nav-links{display:flex;align-items:center;gap:20px}
.nav-link{color:#9ca3af;font-size:13px;text-decoration:none;font-weight:600;transition:color .2s}
.nav-link:hover{color:#fff}
.btn{display:inline-block;background:#f59e0b;color:#000;font-weight:700;padding:10px 24px;border-radius:8px;text-decoration:none;font-size:14px;border:none;cursor:pointer;transition:all .2s;font-family:'Source Sans Pro',sans-serif}
.btn:hover{background:#fbbf24;transform:translateY(-1px);box-shadow:0 4px 20px rgba(245,158,11,.4)}
.btn-lg{font-size:18px;padding:16px 40px;border-radius:12px}
.btn-outline{background:transparent;color:#f59e0b;border:2px solid #f59e0b}
.btn-outline:hover{background:#f59e0b;color:#000}
.card{background:#161616;border:1px solid #262626;border-radius:20px;padding:32px;transition:all .2s}
.card:hover{border-color:rgba(245,158,11,.3);transform:translateY(-2px)}
.gold{color:#f59e0b}
.error-box{background:rgba(239,68,68,.08);border:1px solid rgba(239,68,68,.2);color:#f87171;border-radius:10px;padding:14px 16px;font-size:13px;margin-bottom:16px}
.success-box{background:rgba(74,222,128,.08);border:1px solid rgba(74,222,128,.2);color:#4ade80;border-radius:10px;padding:14px 16px;font-size:13px;margin-bottom:16px}
input[type=email],input[type=password],input[type=text]{width:100%;background:#0a0a0a;border:1px solid #2a2a2a;border-radius:10px;padding:13px 16px;color:#fff;font-size:14px;font-family:'Source Sans Pro',sans-serif;outline:none;transition:border .2s;margin-bottom:4px}
input:focus{border-color:#f59e0b}
label{display:block;color:#9ca3af;font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;margin-bottom:6px;margin-top:16px}
form button[type=submit]{width:100%;margin-top:20px}
footer{border-top:1px solid #1a1a1a;padding:28px 32px;text-align:center;color:#374151;font-size:11px;line-height:1.7}
</style>
"""

HOME_HTML = BASE_STYLE + """
<nav>
  <a href="/" class="brand">
    <img src="https://moneypicksarena.com/logo.png" alt="Money Picks Arena"/>
    <span class="brand-text"><span class="m">Money </span><span class="p">Picks </span><span class="a">Arena</span></span>
  </a>
  <div class="nav-links">
    <a href="/login" class="nav-link">Login</a>
    <a href="/pricing" class="btn">Plans</a>
  </div>
</nav>

<div style="padding-top:80px">
  <!-- HERO -->
  <section style="padding:100px 24px 80px;text-align:center;position:relative;overflow:hidden">
    <div style="position:absolute;inset:0;background:radial-gradient(ellipse at 50% 40%,rgba(245,158,11,.04),transparent 65%);pointer-events:none"></div>
    <div style="position:relative;max-width:760px;margin:0 auto">
      <h1 class="font-display" style="font-size:clamp(42px,7vw,76px);line-height:1.05;margin-bottom:20px">
        Score Big in the<br><span class="gold">Money Picks Arena</span>
      </h1>
      <p style="color:#9ca3af;font-size:18px;margin-bottom:10px;max-width:520px;margin-left:auto;margin-right:auto;line-height:1.6">
        Data-driven picks for <strong style="color:#fff">4 sports</strong> — MLB, NHL, NBA &amp; NFL — powered by real stats and sportsbook lines.
      </p>
      <p style="color:#4b5563;font-size:13px;letter-spacing:.14em;margin-bottom:40px">ONE SUBSCRIPTION. ALL 4 SPORTS.</p>
      <div style="display:flex;flex-direction:column;align-items:center;gap:12px">
        <a href="/pricing" class="btn btn-lg" style="box-shadow:0 0 40px rgba(245,158,11,.3)">View Plans</a>
        <a href="/login" style="color:#4b5563;font-size:13px;text-decoration:none">Already a member? Login →</a>
      </div>
    </div>
  </section>

  <!-- SPORTS -->
  <section style="padding:60px 24px;max-width:1000px;margin:0 auto">
    <h2 class="font-display" style="text-align:center;font-size:32px;margin-bottom:10px">Choose Your Sport</h2>
    <p style="text-align:center;color:#6b7280;margin-bottom:40px">Money Picks Arena shows you the plays — you choose what to do.</p>
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:16px">
      <div class="card" style="text-align:center">
        <div style="font-size:44px;margin-bottom:12px">⚾</div>
        <div style="font-size:10px;font-weight:700;letter-spacing:.1em;color:#fff;background:#b5804a;padding:3px 10px;border-radius:4px;display:inline-block;margin-bottom:10px">BASEBALL</div>
        <h3 class="font-display" style="font-size:18px;margin-bottom:8px">MLB Money Ball</h3>
        
      </div>
      <div class="card" style="text-align:center">
        <div style="font-size:44px;margin-bottom:12px"><img src="data:image/svg+xml;base64,PHN2ZyB3aWR0aD0iMzIiIGhlaWdodD0iMzIiIHZpZXdCb3g9IjAgMCAzMiAzMiIgZmlsbD0ibm9uZSIgeG1sbnM9Imh0dHA6Ly93d3cudzMub3JnLzIwMDAvc3ZnIj4KPGc+CjxwYXRoIGQ9Ik0xNC43NiAyMC4zOTExSDYuMDlDMy44MyAyMC4zOTExIDIgMjIuMjIxMSAyIDI0LjQ4MTFDMiAyNi43NDExIDMuODMgMjguNTcxMSA2LjA5IDI4LjU3MTFIMTQuNzZDMTcuNzIgMjguNTcxMSAyMC40IDI2Ljg0MTEgMjEuNjEgMjQuMTQxMUwyOS44NSA1LjgwMTEzQzI5Ljk1IDUuNTgxMTMgMzAgNS4zNTExMyAzMCA1LjExMTEzQzMwIDMuMzAxMTMgMjcuNTMgMi43NzExMyAyNi43OSA0LjQyMTEzTDIxLjYxIDE1Ljk1MTFDMjAuMzkgMTguNjYxMSAxNy43MSAyMC4zOTExIDE0Ljc2IDIwLjM5MTFaIiBmaWxsPSIjRERBRDcxIi8+CjxwYXRoIGQ9Ik0xNC43NiAyMC4zOTExSDYuMDlDMy44MyAyMC4zOTExIDIgMjIuMjIxMSAyIDI0LjQ4MTFDMiAyNi43NDExIDMuODMgMjguNTcxMSA2LjA5IDI4LjU3MTFIMTQuNzZDMTcuNzIgMjguNTcxMSAyMC40IDI2Ljg0MTEgMjEuNjEgMjQuMTQxMUwyOS44NSA1LjgwMTEzQzI5Ljk1IDUuNTgxMTMgMzAgNS4zNTExMyAzMCA1LjExMTEzQzMwIDMuMzAxMTMgMjcuNTMgMi43NzExMyAyNi43OSA0LjQyMTEzTDIxLjYxIDE1Ljk1MTFDMjAuMzkgMTguNjYxMSAxNy43MSAyMC4zOTExIDE0Ljc2IDIwLjM5MTFaIiBmaWxsPSJ1cmwoI3BhaW50MF9yYWRpYWxfMThfMjUxNSkiLz4KPHBhdGggZD0iTTE0Ljc2IDIwLjM5MTFINi4wOUMzLjgzIDIwLjM5MTEgMiAyMi4yMjExIDIgMjQuNDgxMUMyIDI2Ljc0MTEgMy44MyAyOC41NzExIDYuMDkgMjguNTcxMUgxNC43NkMxNy43MiAyOC41NzExIDIwLjQgMjYuODQxMSAyMS42MSAyNC4xNDExTDI5Ljg1IDUuODAxMTNDMjkuOTUgNS41ODExMyAzMCA1LjM1MTEzIDMwIDUuMTExMTNDMzAgMy4zMDExMyAyNy41MyAyLjc3MTEzIDI2Ljc5IDQuNDIxMTNMMjEuNjEgMTUuOTUxMUMyMC4zOSAxOC42NjExIDE3LjcxIDIwLjM5MTEgMTQuNzYgMjAuMzkxMVoiIGZpbGw9InVybCgjcGFpbnQxX3JhZGlhbF8xOF8yNTE1KSIvPgo8cGF0aCBkPSJNMTQuNzYgMjAuMzkxMUg2LjA5QzMuODMgMjAuMzkxMSAyIDIyLjIyMTEgMiAyNC40ODExQzIgMjYuNzQxMSAzLjgzIDI4LjU3MTEgNi4wOSAyOC41NzExSDE0Ljc2QzE3LjcyIDI4LjU3MTEgMjAuNCAyNi44NDExIDIxLjYxIDI0LjE0MTFMMjkuODUgNS44MDExM0MyOS45NSA1LjU4MTEzIDMwIDUuMzUxMTMgMzAgNS4xMTExM0MzMCAzLjMwMTEzIDI3LjUzIDIuNzcxMTMgMjYuNzkgNC40MjExM0wyMS42MSAxNS45NTExQzIwLjM5IDE4LjY2MTEgMTcuNzEgMjAuMzkxMSAxNC43NiAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDJfcmFkaWFsXzE4XzI1MTUpIi8+CjwvZz4KPHBhdGggZD0iTTkuOTk5OTcgMjAuMzkxMUg3LjE5OTk4TDYuMDk5OTggMjguNTgxMUg4Ljg5OTk2TDkuOTk5OTcgMjAuMzkxMVoiIGZpbGw9IiNDQ0NGRDQiLz4KPHBhdGggZD0iTTkuOTk5OTcgMjAuMzkxMUg3LjE5OTk4TDYuMDk5OTggMjguNTgxMUg4Ljg5OTk2TDkuOTk5OTcgMjAuMzkxMVoiIGZpbGw9InVybCgjcGFpbnQzX2xpbmVhcl8xOF8yNTE1KSIvPgo8cGF0aCBkPSJNOS45OTk5NyAyMC4zOTExSDcuMTk5OThMNi4wOTk5OCAyOC41ODExSDguODk5OTZMOS45OTk5NyAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDRfbGluZWFyXzE4XzI1MTUpIi8+CjxwYXRoIGQ9Ik05Ljk5OTk3IDIwLjM5MTFINy4xOTk5OEw2LjA5OTk4IDI4LjU4MTFIOC44OTk5Nkw5Ljk5OTk3IDIwLjM5MTFaIiBmaWxsPSJ1cmwoI3BhaW50NV9yYWRpYWxfMThfMjUxNSkiLz4KPHBhdGggZD0iTTEyLjggMjAuMzkxMUgxMEw4LjkwMDAyIDI4LjU4MTFIMTEuN0wxMi44IDIwLjM5MTFaIiBmaWxsPSIjQ0NDRkQ0Ii8+CjxwYXRoIGQ9Ik0xMi44IDIwLjM5MTFIMTBMOC45MDAwMiAyOC41ODExSDExLjdMMTIuOCAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDZfbGluZWFyXzE4XzI1MTUpIi8+CjxwYXRoIGQ9Ik0xMi44IDIwLjM5MTFIMTBMOC45MDAwMiAyOC41ODExSDExLjdMMTIuOCAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDdfbGluZWFyXzE4XzI1MTUpIi8+CjxwYXRoIGQ9Ik0xMi44MDAzIDIwLjM5MTFIMTQuNzZDMTUuMDQxOCAyMC4zOTExIDE1LjMyMTIgMjAuMzc1MyAxNS41OTcxIDIwLjM0NDRMMTQuNTAxMyAyOC41NzExSDExLjcwMTRMMTIuODAwMyAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDhfbGluZWFyXzE4XzI1MTUpIi8+CjxwYXRoIGQ9Ik0xMi44MDAzIDIwLjM5MTFIMTQuNzZDMTUuMDQxOCAyMC4zOTExIDE1LjMyMTIgMjAuMzc1MyAxNS41OTcxIDIwLjM0NDRMMTQuNTAxMyAyOC41NzExSDExLjcwMTRMMTIuODAwMyAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDlfbGluZWFyXzE4XzI1MTUpIi8+CjxnPgo8cGF0aCBkPSJNMjYuNzkgNC40MzExTDIwLjkgMTcuMjAxMUwyMy45OSAxOC44NTExTDI5Ljg1IDUuODAxMTNDMjkuOTUgNS41ODExMyAzMCA1LjM1MTEzIDMwIDUuMTExMTNDMzAgMy4zMTExMyAyNy41NCAyLjc4MTEgMjYuNzkgNC40MzExWiIgZmlsbD0idXJsKCNwYWludDEwX3JhZGlhbF8xOF8yNTE1KSIvPgo8L2c+CjxnPgo8cGF0aCBkPSJNMjYuNzkgNC40MzExTDI1LjE0IDguMDAxMTFMMjguMjUgOS4zNzExMUwyOS44NSA1LjgxMTExQzI5Ljk1IDUuNTkxMTEgMzAgNS4zNjExMSAzMCA1LjEyMTExQzMwIDMuMzExMTEgMjcuNTQgMi43ODExIDI2Ljc5IDQuNDMxMVoiIGZpbGw9IiM2MzREQTIiLz4KPHBhdGggZD0iTTI2Ljc5IDQuNDMxMUwyNS4xNCA4LjAwMTExTDI4LjI1IDkuMzcxMTFMMjkuODUgNS44MTExMUMyOS45NSA1LjU5MTExIDMwIDUuMzYxMTEgMzAgNS4xMjExMUMzMCAzLjMxMTExIDI3LjU0IDIuNzgxMSAyNi43OSA0LjQzMTFaIiBmaWxsPSJ1cmwoI3BhaW50MTFfcmFkaWFsXzE4XzI1MTUpIi8+CjwvZz4KPGc+CjxwYXRoIGQ9Ik0yOS4xMiAyNC45NzExSDIzLjY1QzIzLjE2IDI0Ljk3MTEgMjIuNzcgMjUuMzcxMSAyMi43NyAyNS44NTExVjI3LjY5MTFDMjIuNzcgMjguMTgxMSAyMy4xNyAyOC41NzExIDIzLjY1IDI4LjU3MTFIMjkuMTJDMjkuNjEgMjguNTcxMSAzMCAyOC4xNzExIDMwIDI3LjY5MTFWMjUuODUxMUMzMCAyNS4zNjExIDI5LjYxIDI0Ljk3MTEgMjkuMTIgMjQuOTcxMVoiIGZpbGw9InVybCgjcGFpbnQxMl9saW5lYXJfMThfMjUxNSkiLz4KPHBhdGggZD0iTTI5LjEyIDI0Ljk3MTFIMjMuNjVDMjMuMTYgMjQuOTcxMSAyMi43NyAyNS4zNzExIDIyLjc3IDI1Ljg1MTFWMjcuNjkxMUMyMi43NyAyOC4xODExIDIzLjE3IDI4LjU3MTEgMjMuNjUgMjguNTcxMUgyOS4xMkMyOS42MSAyOC41NzExIDMwIDI4LjE3MTEgMzAgMjcuNjkxMVYyNS44NTExQzMwIDI1LjM2MTEgMjkuNjEgMjQuOTcxMSAyOS4xMiAyNC45NzExWiIgZmlsbD0idXJsKCNwYWludDEzX2xpbmVhcl8xOF8yNTE1KSIvPgo8L2c+CjxkZWZzPgo8ZmlsdGVyIGlkPSJmaWx0ZXIwX2lpXzE4XzI1MTUiIHg9IjIiIHk9IjIuODI4ODkiIHdpZHRoPSIyOCIgaGVpZ2h0PSIyNi4zNDIyIiBmaWx0ZXJVbml0cz0idXNlclNwYWNlT25Vc2UiIGNvbG9yLWludGVycG9sYXRpb24tZmlsdGVycz0ic1JHQiI+CjxmZUZsb29kIGZsb29kLW9wYWNpdHk9IjAiIHJlc3VsdD0iQmFja2dyb3VuZEltYWdlRml4Ii8+CjxmZUJsZW5kIG1vZGU9Im5vcm1hbCIgaW49IlNvdXJjZUdyYXBoaWMiIGluMj0iQmFja2dyb3VuZEltYWdlRml4IiByZXN1bHQ9InNoYXBlIi8+CjxmZUNvbG9yTWF0cml4IGluPSJTb3VyY2VBbHBoYSIgdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDEyNyAwIiByZXN1bHQ9ImhhcmRBbHBoYSIvPgo8ZmVPZmZzZXQgZHk9Ii0wLjYiLz4KPGZlR2F1c3NpYW5CbHVyIHN0ZERldmlhdGlvbj0iMC41Ii8+CjxmZUNvbXBvc2l0ZSBpbjI9ImhhcmRBbHBoYSIgb3BlcmF0b3I9ImFyaXRobWV0aWMiIGsyPSItMSIgazM9IjEiLz4KPGZlQ29sb3JNYXRyaXggdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMC45NTY4NjMgMCAwIDAgMCAwLjQ5NDExOCAwIDAgMCAwIDAuNzAxOTYxIDAgMCAwIDEgMCIvPgo8ZmVCbGVuZCBtb2RlPSJub3JtYWwiIGluMj0ic2hhcGUiIHJlc3VsdD0iZWZmZWN0MV9pbm5lclNoYWRvd18xOF8yNTE1Ii8+CjxmZUNvbG9yTWF0cml4IGluPSJTb3VyY2VBbHBoYSIgdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDEyNyAwIiByZXN1bHQ9ImhhcmRBbHBoYSIvPgo8ZmVPZmZzZXQgZHk9IjAuNiIvPgo8ZmVHYXVzc2lhbkJsdXIgc3RkRGV2aWF0aW9uPSIwLjUiLz4KPGZlQ29tcG9zaXRlIGluMj0iaGFyZEFscGhhIiBvcGVyYXRvcj0iYXJpdGhtZXRpYyIgazI9Ii0xIiBrMz0iMSIvPgo8ZmVDb2xvck1hdHJpeCB0eXBlPSJtYXRyaXgiIHZhbHVlcz0iMCAwIDAgMCAwLjg5ODAzOSAwIDAgMCAwIDAuNjM1Mjk0IDAgMCAwIDAgMC40NTg4MjQgMCAwIDAgMSAwIi8+CjxmZUJsZW5kIG1vZGU9Im5vcm1hbCIgaW4yPSJlZmZlY3QxX2lubmVyU2hhZG93XzE4XzI1MTUiIHJlc3VsdD0iZWZmZWN0Ml9pbm5lclNoYWRvd18xOF8yNTE1Ii8+CjwvZmlsdGVyPgo8ZmlsdGVyIGlkPSJmaWx0ZXIxX2lfMThfMjUxNSIgeD0iMjAuOSIgeT0iMy40MzgxNyIgd2lkdGg9IjkuMDk5OTgiIGhlaWdodD0iMTYuNDEyOSIgZmlsdGVyVW5pdHM9InVzZXJTcGFjZU9uVXNlIiBjb2xvci1pbnRlcnBvbGF0aW9uLWZpbHRlcnM9InNSR0IiPgo8ZmVGbG9vZCBmbG9vZC1vcGFjaXR5PSIwIiByZXN1bHQ9IkJhY2tncm91bmRJbWFnZUZpeCIvPgo8ZmVCbGVuZCBtb2RlPSJub3JtYWwiIGluPSJTb3VyY2VHcmFwaGljIiBpbjI9IkJhY2tncm91bmRJbWFnZUZpeCIgcmVzdWx0PSJzaGFwZSIvPgo8ZmVDb2xvck1hdHJpeCBpbj0iU291cmNlQWxwaGEiIHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAxMjcgMCIgcmVzdWx0PSJoYXJkQWxwaGEiLz4KPGZlT2Zmc2V0IGR5PSIxIi8+CjxmZUdhdXNzaWFuQmx1ciBzdGREZXZpYXRpb249IjAuNSIvPgo8ZmVDb21wb3NpdGUgaW4yPSJoYXJkQWxwaGEiIG9wZXJhdG9yPSJhcml0aG1ldGljIiBrMj0iLTEiIGszPSIxIi8+CjxmZUNvbG9yTWF0cml4IHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAuODA3ODQzIDAgMCAwIDAgMC4yNzA1ODggMCAwIDAgMCAwLjMxNzY0NyAwIDAgMCAxIDAiLz4KPGZlQmxlbmQgbW9kZT0ibm9ybWFsIiBpbjI9InNoYXBlIiByZXN1bHQ9ImVmZmVjdDFfaW5uZXJTaGFkb3dfMThfMjUxNSIvPgo8L2ZpbHRlcj4KPGZpbHRlciBpZD0iZmlsdGVyMl9pXzE4XzI1MTUiIHg9IjI1LjE0IiB5PSIzLjQzODg3IiB3aWR0aD0iNS4yNTk5OSIgaGVpZ2h0PSI2LjMzMjI0IiBmaWx0ZXJVbml0cz0idXNlclNwYWNlT25Vc2UiIGNvbG9yLWludGVycG9sYXRpb24tZmlsdGVycz0ic1JHQiI+CjxmZUZsb29kIGZsb29kLW9wYWNpdHk9IjAiIHJlc3VsdD0iQmFja2dyb3VuZEltYWdlRml4Ii8+CjxmZUJsZW5kIG1vZGU9Im5vcm1hbCIgaW49IlNvdXJjZUdyYXBoaWMiIGluMj0iQmFja2dyb3VuZEltYWdlRml4IiByZXN1bHQ9InNoYXBlIi8+CjxmZUNvbG9yTWF0cml4IGluPSJTb3VyY2VBbHBoYSIgdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDEyNyAwIiByZXN1bHQ9ImhhcmRBbHBoYSIvPgo8ZmVPZmZzZXQgZHg9IjAuNCIgZHk9IjAuNCIvPgo8ZmVHYXVzc2lhbkJsdXIgc3RkRGV2aWF0aW9uPSIwLjM3NSIvPgo8ZmVDb21wb3NpdGUgaW4yPSJoYXJkQWxwaGEiIG9wZXJhdG9yPSJhcml0aG1ldGljIiBrMj0iLTEiIGszPSIxIi8+CjxmZUNvbG9yTWF0cml4IHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAuMzU2ODYzIDAgMCAwIDAgMC4yODYyNzUgMCAwIDAgMCAwLjQ1MDk4IDAgMCAwIDEgMCIvPgo8ZmVCbGVuZCBtb2RlPSJub3JtYWwiIGluMj0ic2hhcGUiIHJlc3VsdD0iZWZmZWN0MV9pbm5lclNoYWRvd18xOF8yNTE1Ii8+CjwvZmlsdGVyPgo8ZmlsdGVyIGlkPSJmaWx0ZXIzX2lpXzE4XzI1MTUiIHg9IjIyLjM3IiB5PSIyNC45NzExIiB3aWR0aD0iOC4wMjk5OCIgaGVpZ2h0PSIzLjYwMDAxIiBmaWx0ZXJVbml0cz0idXNlclNwYWNlT25Vc2UiIGNvbG9yLWludGVycG9sYXRpb24tZmlsdGVycz0ic1JHQiI+CjxmZUZsb29kIGZsb29kLW9wYWNpdHk9IjAiIHJlc3VsdD0iQmFja2dyb3VuZEltYWdlRml4Ii8+CjxmZUJsZW5kIG1vZGU9Im5vcm1hbCIgaW49IlNvdXJjZUdyYXBoaWMiIGluMj0iQmFja2dyb3VuZEltYWdlRml4IiByZXN1bHQ9InNoYXBlIi8+CjxmZUNvbG9yTWF0cml4IGluPSJTb3VyY2VBbHBoYSIgdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDEyNyAwIiByZXN1bHQ9ImhhcmRBbHBoYSIvPgo8ZmVPZmZzZXQgZHg9IjAuNCIvPgo8ZmVHYXVzc2lhbkJsdXIgc3RkRGV2aWF0aW9uPSIwLjMiLz4KPGZlQ29tcG9zaXRlIGluMj0iaGFyZEFscGhhIiBvcGVyYXRvcj0iYXJpdGhtZXRpYyIgazI9Ii0xIiBrMz0iMSIvPgo8ZmVDb2xvck1hdHJpeCB0eXBlPSJtYXRyaXgiIHZhbHVlcz0iMCAwIDAgMCAwLjM3NjQ3MSAwIDAgMCAwIDAuMjM1Mjk0IDAgMCAwIDAgMC41MjU0OSAwIDAgMCAxIDAiLz4KPGZlQmxlbmQgbW9kZT0ibm9ybWFsIiBpbjI9InNoYXBlIiByZXN1bHQ9ImVmZmVjdDFfaW5uZXJTaGFkb3dfMThfMjUxNSIvPgo8ZmVDb2xvck1hdHJpeCBpbj0iU291cmNlQWxwaGEiIHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAxMjcgMCIgcmVzdWx0PSJoYXJkQWxwaGEiLz4KPGZlT2Zmc2V0IGR4PSItMC40Ii8+CjxmZUdhdXNzaWFuQmx1ciBzdGREZXZpYXRpb249IjAuMyIvPgo8ZmVDb21wb3NpdGUgaW4yPSJoYXJkQWxwaGEiIG9wZXJhdG9yPSJhcml0aG1ldGljIiBrMj0iLTEiIGszPSIxIi8+CjxmZUNvbG9yTWF0cml4IHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAuNDU0OTAyIDAgMCAwIDAgMC40MzEzNzMgMCAwIDAgMCAwLjcyOTQxMiAwIDAgMCAxIDAiLz4KPGZlQmxlbmQgbW9kZT0ibm9ybWFsIiBpbjI9ImVmZmVjdDFfaW5uZXJTaGFkb3dfMThfMjUxNSIgcmVzdWx0PSJlZmZlY3QyX2lubmVyU2hhZG93XzE4XzI1MTUiLz4KPC9maWx0ZXI+CjxyYWRpYWxHcmFkaWVudCBpZD0icGFpbnQwX3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDEzLjk4MjYgMjQuODUzOSkgcm90YXRlKDMuMzI3NDEpIHNjYWxlKDMuNjY3MTcgNi44NTQxMikiPgo8c3RvcCBzdG9wLWNvbG9yPSIjREZCMTc4Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0RGQjE3OCIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxyYWRpYWxHcmFkaWVudCBpZD0icGFpbnQxX3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDE2LjQ0NDYgMjQuMzcyNCkgcm90YXRlKC0xODApIHNjYWxlKDE0LjQ0NDYgOC4zNzI0MykiPgo8c3RvcCBvZmZzZXQ9IjAuODg1NTU5IiBzdG9wLWNvbG9yPSIjRDI5MjQyIiBzdG9wLW9wYWNpdHk9IjAiLz4KPHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjRDI5MjQyIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxyYWRpYWxHcmFkaWVudCBpZD0icGFpbnQyX3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDYuOTAyNzkgMjMuOTU3Nikgcm90YXRlKDk4LjYxNTcpIHNjYWxlKDUuNzY5NDQgMC45NzU3MykiPgo8c3RvcCBzdG9wLWNvbG9yPSIjRDlBMjVGIi8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0Q5QTI1RiIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQzX2xpbmVhcl8xOF8yNTE1IiB4MT0iNi40NTcyMSIgeTE9IjI0LjU3MDkiIHgyPSI2Ljk5NTM5IiB5Mj0iMjQuNjUyNCIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiPgo8c3RvcCBzdG9wLWNvbG9yPSIjQTFBNUFFIi8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0ExQTVBRSIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQ0X2xpbmVhcl8xOF8yNTE1IiB4MT0iOS45OTk5NyIgeTE9IjIzLjkyNTgiIHgyPSI4LjcyOTc3IiB5Mj0iMjMuNzY5NiIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiPgo8c3RvcCBzdG9wLWNvbG9yPSIjOTU5QUE0Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzk1OUFBNCIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxyYWRpYWxHcmFkaWVudCBpZD0icGFpbnQ1X3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDkuODEwMzkgMTkuNjA5NSkgcm90YXRlKDE0Ny41NzIpIHNjYWxlKDIuMjc5ODggMS4xNDIxOCkiPgo8c3RvcCBvZmZzZXQ9IjAuMjk3MTA5IiBzdG9wLWNvbG9yPSIjRDFEM0Q3Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0QxRDNENyIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQ2X2xpbmVhcl8xOF8yNTE1IiB4MT0iOS4yNTcyNiIgeTE9IjI0LjU3MDkiIHgyPSI5Ljc5NTQ0IiB5Mj0iMjQuNjUyNCIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiPgo8c3RvcCBzdG9wLWNvbG9yPSIjOUJBMEFBIi8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzlCQTBBQSIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQ3X2xpbmVhcl8xOF8yNTE1IiB4MT0iMTIuOCIgeTE9IjIzLjkyNTgiIHgyPSIxMS44MjU0IiB5Mj0iMjMuODA0MyIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiPgo8c3RvcCBzdG9wLWNvbG9yPSIjOTU5QUE0Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzk1OUFBNCIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQ4X2xpbmVhcl8xOF8yNTE1IiB4MT0iMTIuNTk0NyIgeTE9IjI0Ljk0IiB4Mj0iMTUuMzA1OCIgeTI9IjI1LjI2OTgiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIj4KPHN0b3Agc3RvcC1jb2xvcj0iI0JEQzBDNiIvPgo8c3RvcCBvZmZzZXQ9IjEiIHN0b3AtY29sb3I9IiNGNkY2RjciLz4KPC9saW5lYXJHcmFkaWVudD4KPGxpbmVhckdyYWRpZW50IGlkPSJwYWludDlfbGluZWFyXzE4XzI1MTUiIHgxPSIxMS44MjQxIiB5MT0iMjQuMjg1OSIgeDI9IjEzLjA1MDEiIHkyPSIyNC40NTc3IiBncmFkaWVudFVuaXRzPSJ1c2VyU3BhY2VPblVzZSI+CjxzdG9wIHN0b3AtY29sb3I9IiM5Q0ExQUIiLz4KPHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjOUNBMUFCIiBzdG9wLW9wYWNpdHk9IjAiLz4KPC9saW5lYXJHcmFkaWVudD4KPHJhZGlhbEdyYWRpZW50IGlkPSJwYWludDEwX3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDI3LjU3NjcgOS41MDY2KSByb3RhdGUoMTE0LjgpIHNjYWxlKDExLjA0NDQgNC4wNjA3OSkiPgo8c3RvcCBvZmZzZXQ9IjAuMzQwNTU4IiBzdG9wLWNvbG9yPSIjREVBRjM4Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0RCQTgyNyIvPgo8L3JhZGlhbEdyYWRpZW50Pgo8cmFkaWFsR3JhZGllbnQgaWQ9InBhaW50MTFfcmFkaWFsXzE4XzI1MTUiIGN4PSIwIiBjeT0iMCIgcj0iMSIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiIGdyYWRpZW50VHJhbnNmb3JtPSJ0cmFuc2xhdGUoMzAgNC42MjMyMykgcm90YXRlKDE0Ny45ODMpIHNjYWxlKDEuNjUwNjYgMS44MTgwMikiPgo8c3RvcCBzdG9wLWNvbG9yPSIjN0E3MkI5Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzdBNzJCOSIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQxMl9saW5lYXJfMThfMjUxNSIgeDE9IjI5LjQ1OTYiIHkxPSIyNi43NzExIiB4Mj0iMjIuNzciIHkyPSIyNi43NzExIiBncmFkaWVudFVuaXRzPSJ1c2VyU3BhY2VPblVzZSI+CjxzdG9wIHN0b3AtY29sb3I9IiM2ODUyQjkiLz4KPHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjNjU0OEEwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQxM19saW5lYXJfMThfMjUxNSIgeDE9IjI2LjM4NSIgeTE9IjI4Ljk1NzEiIHgyPSIyNi4zODUiIHkyPSIyNy45MjU4IiBncmFkaWVudFVuaXRzPSJ1c2VyU3BhY2VPblVzZSI+CjxzdG9wIHN0b3AtY29sb3I9IiM2NDM2QTAiLz4KPHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjNjQzNkEwIiBzdG9wLW9wYWNpdHk9IjAiLz4KPC9saW5lYXJHcmFkaWVudD4KPC9kZWZzPgo8L3N2Zz4K" alt="Hockey" style="width:1.25em;height:1.25em;vertical-align:middle"></div>
        <div style="font-size:10px;font-weight:700;letter-spacing:.1em;color:#fff;background:#1583b0;padding:3px 10px;border-radius:4px;display:inline-block;margin-bottom:10px">HOCKEY</div>
        <h3 class="font-display" style="font-size:18px;margin-bottom:8px">NHL Money Shots</h3>
        
      </div>
      <div class="card" style="text-align:center">
        <div style="font-size:44px;margin-bottom:12px">🏀</div>
        <div style="font-size:10px;font-weight:700;letter-spacing:.1em;color:#fff;background:#d9691a;padding:3px 10px;border-radius:4px;display:inline-block;margin-bottom:10px">BASKETBALL</div>
        <h3 class="font-display" style="font-size:18px;margin-bottom:8px">NBA Money Buckets</h3>
        
      </div>
      <div class="card" style="text-align:center">
        <div style="font-size:44px;margin-bottom:12px">🏈</div>
        <div style="font-size:10px;font-weight:700;letter-spacing:.1em;color:#fff;background:#1b6b4a;padding:3px 10px;border-radius:4px;display:inline-block;margin-bottom:10px">FOOTBALL</div>
        <h3 class="font-display" style="font-size:18px;margin-bottom:8px">NFL Money Bombs</h3>
        
      </div>
    </div>
  </section>

  
</div>

<footer>
  <div style="font-family:'Playfair Display',serif;font-size:16px;color:#4b5563;margin-bottom:10px">Money Picks Arena</div>
  <p style="color:#4b5563;font-size:12px;max-width:600px;margin:0 auto 8px;line-height:1.8">
    For entertainment and informational purposes only. We do not accept bets or guarantee results. 
    Please gamble responsibly. Must be 18+ (21+ in some states).
  </p>
  <p style="margin-top:4px;color:#374151">
    <a href="https://www.ncpgambling.org" target="_blank" style="color:#4b5563;text-decoration:underline">Problem Gambling Help</a>
    &nbsp;·&nbsp; 1-800-522-4700
  </p>
  <p style="margin-top:8px">© 2026 Money Picks Arena. All Rights Reserved.</p>
</footer>
"""


PRICING_HTML = BASE_STYLE + """
<nav>
  <a href="/" class="brand">
    <img src="https://moneypicksarena.com/logo.png" alt="Money Picks Arena"/>
    <span class="brand-text"><span class="m">Money </span><span class="p">Picks </span><span class="a">Arena</span></span>
  </a>
  <div class="nav-links">
    <a href="/login" class="nav-link">Login</a>
    <a href="/" class="btn">Home</a>
  </div>
</nav>
<div style="padding-top:100px;padding-bottom:60px;min-height:100vh">
  <div style="text-align:center;margin-bottom:44px;padding:0 24px">
    <h1 class="font-display" style="font-size:42px;margin-bottom:10px">Choose Your Plan</h1>
    <p style="color:#6b7280;font-size:15px">Pick the plan that works for you. Cancel anytime.</p>
  </div>
  <div style="max-width:1000px;margin:0 auto;padding:0 24px;display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:24px;align-items:start">
    <div class="card" style="border-color:rgba(245,158,11,.25);padding:36px;text-align:center">
      <div style="font-size:11px;font-weight:700;letter-spacing:.15em;color:#9ca3af;text-transform:uppercase;margin-bottom:16px">Single Sport</div>
      <div style="font-size:64px;font-weight:900;color:#fff;line-height:1;font-family:'Playfair Display',serif">$20</div>
      <div style="color:#6b7280;font-size:13px;margin-bottom:28px">per month</div>
      <div style="text-align:left;margin-bottom:28px;display:flex;flex-direction:column;gap:10px">
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;1 sport of your choice</div>
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;Daily picks at 10 AM ET</div>
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;Real sportsbook lines</div>
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;Cancel anytime</div>
      </div>
      <a href="/subscribe/single" class="btn" style="display:block;width:100%;text-align:center;font-size:14px">Get Started</a>
    </div>
    <div class="card" style="border-color:rgba(245,158,11,.5);padding:36px;text-align:center;position:relative">
      <div style="position:absolute;top:-14px;left:50%;transform:translateX(-50%);background:#f59e0b;color:#000;font-size:10px;font-weight:900;letter-spacing:.15em;padding:4px 16px;border-radius:999px;white-space:nowrap">MOST POPULAR</div>
      <div style="font-size:11px;font-weight:700;letter-spacing:.15em;color:#f59e0b;text-transform:uppercase;margin-bottom:16px">All Sports</div>
      <div style="font-size:64px;font-weight:900;color:#fff;line-height:1;font-family:'Playfair Display',serif">$50</div>
      <div style="color:#6b7280;font-size:13px;margin-bottom:28px">per month</div>
      <div style="text-align:left;margin-bottom:28px;display:flex;flex-direction:column;gap:10px">
        <div style="display:flex;align-items:center;gap:8px;color:#d1d5db;font-size:13px"><span style="background:#1d4ed8;border-radius:3px;padding:1px 6px;font-size:9px;font-weight:700;color:#fff">MLB</span> Money Ball</div>
        <div style="display:flex;align-items:center;gap:8px;color:#d1d5db;font-size:13px"><span style="background:#15803d;border-radius:3px;padding:1px 6px;font-size:9px;font-weight:700;color:#fff">NHL</span> Money Shots</div>
        <div style="display:flex;align-items:center;gap:8px;color:#d1d5db;font-size:13px"><span style="background:#7e22ce;border-radius:3px;padding:1px 6px;font-size:9px;font-weight:700;color:#fff">NBA</span> Money Buckets</div>
        <div style="display:flex;align-items:center;gap:8px;color:#d1d5db;font-size:13px"><span style="background:#b45309;border-radius:3px;padding:1px 6px;font-size:9px;font-weight:700;color:#fff">NFL</span> Money Bombs</div>
        <div style="height:1px;background:#262626;margin:2px 0"></div>
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;Real sportsbook lines</div>
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;Cancel anytime</div>
      </div>
      <a href="/subscribe" class="btn btn-lg" style="display:block;width:100%;text-align:center;box-shadow:0 0 30px rgba(245,158,11,.3);font-size:15px">Subscribe Now</a>
    </div>
    <div class="card" style="border-color:rgba(245,158,11,.25);padding:36px;text-align:center">
      <div style="font-size:11px;font-weight:700;letter-spacing:.15em;color:#9ca3af;text-transform:uppercase;margin-bottom:16px">Yearly Pass</div>
      <div style="font-size:64px;font-weight:900;color:#fff;line-height:1;font-family:'Playfair Display',serif">$500</div>
      <div style="color:#6b7280;font-size:13px;margin-bottom:8px">per year</div>
      <div style="background:rgba(74,222,128,.08);border:1px solid rgba(74,222,128,.2);color:#4ade80;border-radius:6px;padding:4px 12px;font-size:11px;font-weight:700;display:inline-block;margin-bottom:20px">Save $100 vs monthly</div>
      <div style="text-align:left;margin-bottom:28px;display:flex;flex-direction:column;gap:10px">
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;All 4 sports included</div>
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;Daily picks at 10 AM ET</div>
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;Best value &mdash; 2 months free</div>
        <div style="color:#9ca3af;font-size:13px">&#10003; &nbsp;Real sportsbook lines</div>
      </div>
      <a href="/subscribe/yearly" class="btn" style="display:block;width:100%;text-align:center;font-size:14px">Get Annual Pass</a>
    </div>
  </div>
  <p style="text-align:center;margin-top:32px;color:#374151;font-size:11px;line-height:1.8;padding:0 24px">
    Already a member? <a href="/login" style="color:#f59e0b;text-decoration:none">Login here</a>
    &nbsp;&middot;&nbsp; For entertainment only. Must be 18+. Please gamble responsibly.
  </p>
</div>
"""

LOGIN_HTML = BASE_STYLE + """
<nav>
  <a href="/" class="brand">
    <img src="https://moneypicksarena.com/logo.png" alt="Money Picks Arena"/>
    <span class="brand-text"><span class="m">Money </span><span class="p">Picks </span><span class="a">Arena</span></span>
  </a>
  <div class="nav-links">
    <a href="/pricing" class="btn">Plans</a>
  </div>
</nav>
<div style="min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;padding-top:100px">
  <div style="width:100%;max-width:400px">
    <div style="text-align:center;margin-bottom:28px">
      <h1 style="font-size:26px;font-weight:900;margin-bottom:4px">Member Login</h1>
      <p style="color:#ffffff;font-size:13px">Access your picks dashboard</p>
    </div>
    <div class="card">
      {error}
      <form method="post" action="/login">
        <label>Email Address</label>
        <input type="email" name="email" placeholder="you@example.com" required autocomplete="email"/>
        <label>Password</label>
        <input type="password" name="password" placeholder="••••••••" required autocomplete="current-password"/>
        <button type="submit" class="btn" style="font-size:16px;padding:14px">LOGIN →</button>
      </form>
      <p style="text-align:center;margin-top:18px;font-size:13px;color:#ffffff">
        Not a member? <a href="/pricing" style="color:#f59e0b;text-decoration:none">View our Plans</a>
      </p>
      <p style="text-align:center;margin-top:8px;font-size:13px;color:#ffffff">
        Paid but can't log in? <a href="/setup" style="color:#f59e0b;text-decoration:none">Set your password</a>
      </p>
    </div>
    <p style="text-align:center;margin-top:16px"><a href="/" style="color:#ffffff;font-size:12px;text-decoration:none">← Back to home</a></p>
  </div>
</div>
"""

REGISTER_HTML = BASE_STYLE + """
<nav>
  <a href="/" class="brand">
    <img src="https://moneypicksarena.com/logo.png" alt="Money Picks Arena"/>
    <span class="brand-text"><span class="m">Money </span><span class="p">Picks </span><span class="a">Arena</span></span>
  </a>
</nav>
<div style="min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;padding-top:100px">
  <div style="width:100%;max-width:420px">
    <div style="text-align:center;margin-bottom:28px">
      <div style="font-size:48px;margin-bottom:8px">🎉</div>
      <h1 class="font-display" style="font-size:26px;margin-bottom:4px">Payment Successful!</h1>
      <p style="color:#6b7280;font-size:14px">Create your account to access all 4 sports picks.</p>
    </div>
    <div class="card">
      {error}
      <form method="post" action="/register">
        <input type="hidden" name="session_id" value="{session_id}"/>
        <label>Email Address</label>
        <input type="email" name="email" value="{email}" readonly style="background:#1a1a1a;color:#9ca3af;cursor:not-allowed"/>
        <label>Create a Password</label>
        <input type="password" name="password" placeholder="Choose a strong password (min 6 chars)" required minlength="6" autocomplete="new-password"/>
        <label>Confirm Password</label>
        <input type="password" name="confirm" placeholder="Repeat your password" required minlength="6" autocomplete="new-password"/>
        <button type="submit" class="btn" style="font-size:16px;padding:14px">CREATE ACCOUNT &amp; LOGIN →</button>
      </form>
    </div>
  </div>
</div>
"""

SETUP_HTML = BASE_STYLE + """
<nav>
  <a href="/" class="brand">
    <img src="https://moneypicksarena.com/logo.png" alt="Money Picks Arena"/>
    <span class="brand-text"><span class="m">Money </span><span class="p">Picks </span><span class="a">Arena</span></span>
  </a>
  <div class="nav-links"><a href="/login" class="nav-link">Login</a></div>
</nav>
<div style="min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;padding-top:100px">
  <div style="width:100%;max-width:420px">
    <div style="text-align:center;margin-bottom:28px">
      <div class="font-display gold" style="font-size:22px;margin-bottom:4px">Money Picks Arena</div>
      <h1 style="font-size:26px;font-weight:900;margin-bottom:4px">Set Your Password</h1>
      <p style="color:#6b7280;font-size:13px">Already paid but never set a password? Set it here using the email you used at checkout.</p>
    </div>
    <div class="card">
      {error}
      <form method="post" action="/setup">
        <label>Email Address</label>
        <input type="email" name="email" value="{email}" placeholder="you@example.com" required autocomplete="email"/>
        <label>Create a Password</label>
        <input type="password" name="password" placeholder="Choose a strong password (min 6 chars)" required minlength="6" autocomplete="new-password"/>
        <label>Confirm Password</label>
        <input type="password" name="confirm" placeholder="Repeat your password" required minlength="6" autocomplete="new-password"/>
        <button type="submit" class="btn" style="font-size:16px;padding:14px">SET PASSWORD &amp; LOGIN →</button>
      </form>
      <p style="text-align:center;margin-top:18px;font-size:13px;color:#4b5563">
        Already have a password? <a href="/login" style="color:#f59e0b;text-decoration:none">Login here</a>
      </p>
    </div>
  </div>
</div>
"""

DASHBOARD_HTML = BASE_STYLE + """
<nav>
  <div style="display:flex;align-items:center;gap:16px;min-width:0;flex:1">
    <a href="/dashboard" class="brand">
      <img src="https://moneypicksarena.com/logo.png" alt="Money Picks Arena"/>
      <span class="brand-text"><span class="m">Money </span><span class="p">Picks </span><span class="a">Arena</span></span>
    </a>
  </div>
  <div class="nav-links">
    <span style="color:#ffffff;font-size:12px" class="hide-sm">{email}</span>
    <span style="background:rgba(74,222,128,.08);border:1px solid rgba(74,222,128,.2);color:#4ade80;font-size:11px;font-weight:700;padding:4px 12px;border-radius:999px;white-space:nowrap">✓ ACTIVE</span>
    {admin_link}
    <a href="/tracker" class="nav-link">&#128200; Bet Tracker</a>
    <a href="/logout" class="nav-link">Logout</a>
  </div>
</nav>
<div style="max-width:1000px;margin:0 auto;padding:136px 24px 60px">
  <h1 class="font-display" style="font-size:28px;color:#ffffff;margin-bottom:6px;padding-left:57px">Welcome Back!</h1>
  <p style="color:#ffffff;margin-bottom:16px;padding-left:57px">Choose your sport below and get today's picks.</p>
  <div style="background:rgba(245,158,11,.06);border:1px solid rgba(245,158,11,.2);border-radius:10px;padding:12px 18px;margin-bottom:32px;display:flex;align-items:center;gap:12px;font-size:12px">
    <span style="font-size:20px;display:inline-block;width:26px;text-align:center;flex-shrink:0">🔐</span>
    <span style="color:#ffffff">These picks are exclusively for <strong style="color:#f59e0b">{email}</strong> — sharing your account or picks violates our terms and will result in immediate cancellation.</span>
  </div>
  <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:20px">
    <div class="card" style="text-align:center;display:flex;flex-direction:column;gap:14px;align-items:center">
      <div style="font-size:52px">⚾</div>
      <span style="font-size:10px;font-weight:700;letter-spacing:.1em;background:#b5804a;color:#fff;padding:3px 10px;border-radius:4px">BASEBALL</span>
      <h3 class="font-display" style="font-size:20px">MLB Money<br>Ball</h3>
        <a href="#" onclick="openApp('https://moneyball-1.onrender.com');return false;" class="btn" style="width:100%;text-align:center;margin-top:auto">🎯 OPEN PICKS</a>
    </div>
    <div class="card" style="text-align:center;display:flex;flex-direction:column;gap:14px;align-items:center">
      <div style="font-size:52px"><img src="data:image/svg+xml;base64,PHN2ZyB3aWR0aD0iMzIiIGhlaWdodD0iMzIiIHZpZXdCb3g9IjAgMCAzMiAzMiIgZmlsbD0ibm9uZSIgeG1sbnM9Imh0dHA6Ly93d3cudzMub3JnLzIwMDAvc3ZnIj4KPGc+CjxwYXRoIGQ9Ik0xNC43NiAyMC4zOTExSDYuMDlDMy44MyAyMC4zOTExIDIgMjIuMjIxMSAyIDI0LjQ4MTFDMiAyNi43NDExIDMuODMgMjguNTcxMSA2LjA5IDI4LjU3MTFIMTQuNzZDMTcuNzIgMjguNTcxMSAyMC40IDI2Ljg0MTEgMjEuNjEgMjQuMTQxMUwyOS44NSA1LjgwMTEzQzI5Ljk1IDUuNTgxMTMgMzAgNS4zNTExMyAzMCA1LjExMTEzQzMwIDMuMzAxMTMgMjcuNTMgMi43NzExMyAyNi43OSA0LjQyMTEzTDIxLjYxIDE1Ljk1MTFDMjAuMzkgMTguNjYxMSAxNy43MSAyMC4zOTExIDE0Ljc2IDIwLjM5MTFaIiBmaWxsPSIjRERBRDcxIi8+CjxwYXRoIGQ9Ik0xNC43NiAyMC4zOTExSDYuMDlDMy44MyAyMC4zOTExIDIgMjIuMjIxMSAyIDI0LjQ4MTFDMiAyNi43NDExIDMuODMgMjguNTcxMSA2LjA5IDI4LjU3MTFIMTQuNzZDMTcuNzIgMjguNTcxMSAyMC40IDI2Ljg0MTEgMjEuNjEgMjQuMTQxMUwyOS44NSA1LjgwMTEzQzI5Ljk1IDUuNTgxMTMgMzAgNS4zNTExMyAzMCA1LjExMTEzQzMwIDMuMzAxMTMgMjcuNTMgMi43NzExMyAyNi43OSA0LjQyMTEzTDIxLjYxIDE1Ljk1MTFDMjAuMzkgMTguNjYxMSAxNy43MSAyMC4zOTExIDE0Ljc2IDIwLjM5MTFaIiBmaWxsPSJ1cmwoI3BhaW50MF9yYWRpYWxfMThfMjUxNSkiLz4KPHBhdGggZD0iTTE0Ljc2IDIwLjM5MTFINi4wOUMzLjgzIDIwLjM5MTEgMiAyMi4yMjExIDIgMjQuNDgxMUMyIDI2Ljc0MTEgMy44MyAyOC41NzExIDYuMDkgMjguNTcxMUgxNC43NkMxNy43MiAyOC41NzExIDIwLjQgMjYuODQxMSAyMS42MSAyNC4xNDExTDI5Ljg1IDUuODAxMTNDMjkuOTUgNS41ODExMyAzMCA1LjM1MTEzIDMwIDUuMTExMTNDMzAgMy4zMDExMyAyNy41MyAyLjc3MTEzIDI2Ljc5IDQuNDIxMTNMMjEuNjEgMTUuOTUxMUMyMC4zOSAxOC42NjExIDE3LjcxIDIwLjM5MTEgMTQuNzYgMjAuMzkxMVoiIGZpbGw9InVybCgjcGFpbnQxX3JhZGlhbF8xOF8yNTE1KSIvPgo8cGF0aCBkPSJNMTQuNzYgMjAuMzkxMUg2LjA5QzMuODMgMjAuMzkxMSAyIDIyLjIyMTEgMiAyNC40ODExQzIgMjYuNzQxMSAzLjgzIDI4LjU3MTEgNi4wOSAyOC41NzExSDE0Ljc2QzE3LjcyIDI4LjU3MTEgMjAuNCAyNi44NDExIDIxLjYxIDI0LjE0MTFMMjkuODUgNS44MDExM0MyOS45NSA1LjU4MTEzIDMwIDUuMzUxMTMgMzAgNS4xMTExM0MzMCAzLjMwMTEzIDI3LjUzIDIuNzcxMTMgMjYuNzkgNC40MjExM0wyMS42MSAxNS45NTExQzIwLjM5IDE4LjY2MTEgMTcuNzEgMjAuMzkxMSAxNC43NiAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDJfcmFkaWFsXzE4XzI1MTUpIi8+CjwvZz4KPHBhdGggZD0iTTkuOTk5OTcgMjAuMzkxMUg3LjE5OTk4TDYuMDk5OTggMjguNTgxMUg4Ljg5OTk2TDkuOTk5OTcgMjAuMzkxMVoiIGZpbGw9IiNDQ0NGRDQiLz4KPHBhdGggZD0iTTkuOTk5OTcgMjAuMzkxMUg3LjE5OTk4TDYuMDk5OTggMjguNTgxMUg4Ljg5OTk2TDkuOTk5OTcgMjAuMzkxMVoiIGZpbGw9InVybCgjcGFpbnQzX2xpbmVhcl8xOF8yNTE1KSIvPgo8cGF0aCBkPSJNOS45OTk5NyAyMC4zOTExSDcuMTk5OThMNi4wOTk5OCAyOC41ODExSDguODk5OTZMOS45OTk5NyAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDRfbGluZWFyXzE4XzI1MTUpIi8+CjxwYXRoIGQ9Ik05Ljk5OTk3IDIwLjM5MTFINy4xOTk5OEw2LjA5OTk4IDI4LjU4MTFIOC44OTk5Nkw5Ljk5OTk3IDIwLjM5MTFaIiBmaWxsPSJ1cmwoI3BhaW50NV9yYWRpYWxfMThfMjUxNSkiLz4KPHBhdGggZD0iTTEyLjggMjAuMzkxMUgxMEw4LjkwMDAyIDI4LjU4MTFIMTEuN0wxMi44IDIwLjM5MTFaIiBmaWxsPSIjQ0NDRkQ0Ii8+CjxwYXRoIGQ9Ik0xMi44IDIwLjM5MTFIMTBMOC45MDAwMiAyOC41ODExSDExLjdMMTIuOCAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDZfbGluZWFyXzE4XzI1MTUpIi8+CjxwYXRoIGQ9Ik0xMi44IDIwLjM5MTFIMTBMOC45MDAwMiAyOC41ODExSDExLjdMMTIuOCAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDdfbGluZWFyXzE4XzI1MTUpIi8+CjxwYXRoIGQ9Ik0xMi44MDAzIDIwLjM5MTFIMTQuNzZDMTUuMDQxOCAyMC4zOTExIDE1LjMyMTIgMjAuMzc1MyAxNS41OTcxIDIwLjM0NDRMMTQuNTAxMyAyOC41NzExSDExLjcwMTRMMTIuODAwMyAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDhfbGluZWFyXzE4XzI1MTUpIi8+CjxwYXRoIGQ9Ik0xMi44MDAzIDIwLjM5MTFIMTQuNzZDMTUuMDQxOCAyMC4zOTExIDE1LjMyMTIgMjAuMzc1MyAxNS41OTcxIDIwLjM0NDRMMTQuNTAxMyAyOC41NzExSDExLjcwMTRMMTIuODAwMyAyMC4zOTExWiIgZmlsbD0idXJsKCNwYWludDlfbGluZWFyXzE4XzI1MTUpIi8+CjxnPgo8cGF0aCBkPSJNMjYuNzkgNC40MzExTDIwLjkgMTcuMjAxMUwyMy45OSAxOC44NTExTDI5Ljg1IDUuODAxMTNDMjkuOTUgNS41ODExMyAzMCA1LjM1MTEzIDMwIDUuMTExMTNDMzAgMy4zMTExMyAyNy41NCAyLjc4MTEgMjYuNzkgNC40MzExWiIgZmlsbD0idXJsKCNwYWludDEwX3JhZGlhbF8xOF8yNTE1KSIvPgo8L2c+CjxnPgo8cGF0aCBkPSJNMjYuNzkgNC40MzExTDI1LjE0IDguMDAxMTFMMjguMjUgOS4zNzExMUwyOS44NSA1LjgxMTExQzI5Ljk1IDUuNTkxMTEgMzAgNS4zNjExMSAzMCA1LjEyMTExQzMwIDMuMzExMTEgMjcuNTQgMi43ODExIDI2Ljc5IDQuNDMxMVoiIGZpbGw9IiM2MzREQTIiLz4KPHBhdGggZD0iTTI2Ljc5IDQuNDMxMUwyNS4xNCA4LjAwMTExTDI4LjI1IDkuMzcxMTFMMjkuODUgNS44MTExMUMyOS45NSA1LjU5MTExIDMwIDUuMzYxMTEgMzAgNS4xMjExMUMzMCAzLjMxMTExIDI3LjU0IDIuNzgxMSAyNi43OSA0LjQzMTFaIiBmaWxsPSJ1cmwoI3BhaW50MTFfcmFkaWFsXzE4XzI1MTUpIi8+CjwvZz4KPGc+CjxwYXRoIGQ9Ik0yOS4xMiAyNC45NzExSDIzLjY1QzIzLjE2IDI0Ljk3MTEgMjIuNzcgMjUuMzcxMSAyMi43NyAyNS44NTExVjI3LjY5MTFDMjIuNzcgMjguMTgxMSAyMy4xNyAyOC41NzExIDIzLjY1IDI4LjU3MTFIMjkuMTJDMjkuNjEgMjguNTcxMSAzMCAyOC4xNzExIDMwIDI3LjY5MTFWMjUuODUxMUMzMCAyNS4zNjExIDI5LjYxIDI0Ljk3MTEgMjkuMTIgMjQuOTcxMVoiIGZpbGw9InVybCgjcGFpbnQxMl9saW5lYXJfMThfMjUxNSkiLz4KPHBhdGggZD0iTTI5LjEyIDI0Ljk3MTFIMjMuNjVDMjMuMTYgMjQuOTcxMSAyMi43NyAyNS4zNzExIDIyLjc3IDI1Ljg1MTFWMjcuNjkxMUMyMi43NyAyOC4xODExIDIzLjE3IDI4LjU3MTEgMjMuNjUgMjguNTcxMUgyOS4xMkMyOS42MSAyOC41NzExIDMwIDI4LjE3MTEgMzAgMjcuNjkxMVYyNS44NTExQzMwIDI1LjM2MTEgMjkuNjEgMjQuOTcxMSAyOS4xMiAyNC45NzExWiIgZmlsbD0idXJsKCNwYWludDEzX2xpbmVhcl8xOF8yNTE1KSIvPgo8L2c+CjxkZWZzPgo8ZmlsdGVyIGlkPSJmaWx0ZXIwX2lpXzE4XzI1MTUiIHg9IjIiIHk9IjIuODI4ODkiIHdpZHRoPSIyOCIgaGVpZ2h0PSIyNi4zNDIyIiBmaWx0ZXJVbml0cz0idXNlclNwYWNlT25Vc2UiIGNvbG9yLWludGVycG9sYXRpb24tZmlsdGVycz0ic1JHQiI+CjxmZUZsb29kIGZsb29kLW9wYWNpdHk9IjAiIHJlc3VsdD0iQmFja2dyb3VuZEltYWdlRml4Ii8+CjxmZUJsZW5kIG1vZGU9Im5vcm1hbCIgaW49IlNvdXJjZUdyYXBoaWMiIGluMj0iQmFja2dyb3VuZEltYWdlRml4IiByZXN1bHQ9InNoYXBlIi8+CjxmZUNvbG9yTWF0cml4IGluPSJTb3VyY2VBbHBoYSIgdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDEyNyAwIiByZXN1bHQ9ImhhcmRBbHBoYSIvPgo8ZmVPZmZzZXQgZHk9Ii0wLjYiLz4KPGZlR2F1c3NpYW5CbHVyIHN0ZERldmlhdGlvbj0iMC41Ii8+CjxmZUNvbXBvc2l0ZSBpbjI9ImhhcmRBbHBoYSIgb3BlcmF0b3I9ImFyaXRobWV0aWMiIGsyPSItMSIgazM9IjEiLz4KPGZlQ29sb3JNYXRyaXggdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMC45NTY4NjMgMCAwIDAgMCAwLjQ5NDExOCAwIDAgMCAwIDAuNzAxOTYxIDAgMCAwIDEgMCIvPgo8ZmVCbGVuZCBtb2RlPSJub3JtYWwiIGluMj0ic2hhcGUiIHJlc3VsdD0iZWZmZWN0MV9pbm5lclNoYWRvd18xOF8yNTE1Ii8+CjxmZUNvbG9yTWF0cml4IGluPSJTb3VyY2VBbHBoYSIgdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDEyNyAwIiByZXN1bHQ9ImhhcmRBbHBoYSIvPgo8ZmVPZmZzZXQgZHk9IjAuNiIvPgo8ZmVHYXVzc2lhbkJsdXIgc3RkRGV2aWF0aW9uPSIwLjUiLz4KPGZlQ29tcG9zaXRlIGluMj0iaGFyZEFscGhhIiBvcGVyYXRvcj0iYXJpdGhtZXRpYyIgazI9Ii0xIiBrMz0iMSIvPgo8ZmVDb2xvck1hdHJpeCB0eXBlPSJtYXRyaXgiIHZhbHVlcz0iMCAwIDAgMCAwLjg5ODAzOSAwIDAgMCAwIDAuNjM1Mjk0IDAgMCAwIDAgMC40NTg4MjQgMCAwIDAgMSAwIi8+CjxmZUJsZW5kIG1vZGU9Im5vcm1hbCIgaW4yPSJlZmZlY3QxX2lubmVyU2hhZG93XzE4XzI1MTUiIHJlc3VsdD0iZWZmZWN0Ml9pbm5lclNoYWRvd18xOF8yNTE1Ii8+CjwvZmlsdGVyPgo8ZmlsdGVyIGlkPSJmaWx0ZXIxX2lfMThfMjUxNSIgeD0iMjAuOSIgeT0iMy40MzgxNyIgd2lkdGg9IjkuMDk5OTgiIGhlaWdodD0iMTYuNDEyOSIgZmlsdGVyVW5pdHM9InVzZXJTcGFjZU9uVXNlIiBjb2xvci1pbnRlcnBvbGF0aW9uLWZpbHRlcnM9InNSR0IiPgo8ZmVGbG9vZCBmbG9vZC1vcGFjaXR5PSIwIiByZXN1bHQ9IkJhY2tncm91bmRJbWFnZUZpeCIvPgo8ZmVCbGVuZCBtb2RlPSJub3JtYWwiIGluPSJTb3VyY2VHcmFwaGljIiBpbjI9IkJhY2tncm91bmRJbWFnZUZpeCIgcmVzdWx0PSJzaGFwZSIvPgo8ZmVDb2xvck1hdHJpeCBpbj0iU291cmNlQWxwaGEiIHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAxMjcgMCIgcmVzdWx0PSJoYXJkQWxwaGEiLz4KPGZlT2Zmc2V0IGR5PSIxIi8+CjxmZUdhdXNzaWFuQmx1ciBzdGREZXZpYXRpb249IjAuNSIvPgo8ZmVDb21wb3NpdGUgaW4yPSJoYXJkQWxwaGEiIG9wZXJhdG9yPSJhcml0aG1ldGljIiBrMj0iLTEiIGszPSIxIi8+CjxmZUNvbG9yTWF0cml4IHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAuODA3ODQzIDAgMCAwIDAgMC4yNzA1ODggMCAwIDAgMCAwLjMxNzY0NyAwIDAgMCAxIDAiLz4KPGZlQmxlbmQgbW9kZT0ibm9ybWFsIiBpbjI9InNoYXBlIiByZXN1bHQ9ImVmZmVjdDFfaW5uZXJTaGFkb3dfMThfMjUxNSIvPgo8L2ZpbHRlcj4KPGZpbHRlciBpZD0iZmlsdGVyMl9pXzE4XzI1MTUiIHg9IjI1LjE0IiB5PSIzLjQzODg3IiB3aWR0aD0iNS4yNTk5OSIgaGVpZ2h0PSI2LjMzMjI0IiBmaWx0ZXJVbml0cz0idXNlclNwYWNlT25Vc2UiIGNvbG9yLWludGVycG9sYXRpb24tZmlsdGVycz0ic1JHQiI+CjxmZUZsb29kIGZsb29kLW9wYWNpdHk9IjAiIHJlc3VsdD0iQmFja2dyb3VuZEltYWdlRml4Ii8+CjxmZUJsZW5kIG1vZGU9Im5vcm1hbCIgaW49IlNvdXJjZUdyYXBoaWMiIGluMj0iQmFja2dyb3VuZEltYWdlRml4IiByZXN1bHQ9InNoYXBlIi8+CjxmZUNvbG9yTWF0cml4IGluPSJTb3VyY2VBbHBoYSIgdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDEyNyAwIiByZXN1bHQ9ImhhcmRBbHBoYSIvPgo8ZmVPZmZzZXQgZHg9IjAuNCIgZHk9IjAuNCIvPgo8ZmVHYXVzc2lhbkJsdXIgc3RkRGV2aWF0aW9uPSIwLjM3NSIvPgo8ZmVDb21wb3NpdGUgaW4yPSJoYXJkQWxwaGEiIG9wZXJhdG9yPSJhcml0aG1ldGljIiBrMj0iLTEiIGszPSIxIi8+CjxmZUNvbG9yTWF0cml4IHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAuMzU2ODYzIDAgMCAwIDAgMC4yODYyNzUgMCAwIDAgMCAwLjQ1MDk4IDAgMCAwIDEgMCIvPgo8ZmVCbGVuZCBtb2RlPSJub3JtYWwiIGluMj0ic2hhcGUiIHJlc3VsdD0iZWZmZWN0MV9pbm5lclNoYWRvd18xOF8yNTE1Ii8+CjwvZmlsdGVyPgo8ZmlsdGVyIGlkPSJmaWx0ZXIzX2lpXzE4XzI1MTUiIHg9IjIyLjM3IiB5PSIyNC45NzExIiB3aWR0aD0iOC4wMjk5OCIgaGVpZ2h0PSIzLjYwMDAxIiBmaWx0ZXJVbml0cz0idXNlclNwYWNlT25Vc2UiIGNvbG9yLWludGVycG9sYXRpb24tZmlsdGVycz0ic1JHQiI+CjxmZUZsb29kIGZsb29kLW9wYWNpdHk9IjAiIHJlc3VsdD0iQmFja2dyb3VuZEltYWdlRml4Ii8+CjxmZUJsZW5kIG1vZGU9Im5vcm1hbCIgaW49IlNvdXJjZUdyYXBoaWMiIGluMj0iQmFja2dyb3VuZEltYWdlRml4IiByZXN1bHQ9InNoYXBlIi8+CjxmZUNvbG9yTWF0cml4IGluPSJTb3VyY2VBbHBoYSIgdHlwZT0ibWF0cml4IiB2YWx1ZXM9IjAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDEyNyAwIiByZXN1bHQ9ImhhcmRBbHBoYSIvPgo8ZmVPZmZzZXQgZHg9IjAuNCIvPgo8ZmVHYXVzc2lhbkJsdXIgc3RkRGV2aWF0aW9uPSIwLjMiLz4KPGZlQ29tcG9zaXRlIGluMj0iaGFyZEFscGhhIiBvcGVyYXRvcj0iYXJpdGhtZXRpYyIgazI9Ii0xIiBrMz0iMSIvPgo8ZmVDb2xvck1hdHJpeCB0eXBlPSJtYXRyaXgiIHZhbHVlcz0iMCAwIDAgMCAwLjM3NjQ3MSAwIDAgMCAwIDAuMjM1Mjk0IDAgMCAwIDAgMC41MjU0OSAwIDAgMCAxIDAiLz4KPGZlQmxlbmQgbW9kZT0ibm9ybWFsIiBpbjI9InNoYXBlIiByZXN1bHQ9ImVmZmVjdDFfaW5uZXJTaGFkb3dfMThfMjUxNSIvPgo8ZmVDb2xvck1hdHJpeCBpbj0iU291cmNlQWxwaGEiIHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAwIDAgMCAxMjcgMCIgcmVzdWx0PSJoYXJkQWxwaGEiLz4KPGZlT2Zmc2V0IGR4PSItMC40Ii8+CjxmZUdhdXNzaWFuQmx1ciBzdGREZXZpYXRpb249IjAuMyIvPgo8ZmVDb21wb3NpdGUgaW4yPSJoYXJkQWxwaGEiIG9wZXJhdG9yPSJhcml0aG1ldGljIiBrMj0iLTEiIGszPSIxIi8+CjxmZUNvbG9yTWF0cml4IHR5cGU9Im1hdHJpeCIgdmFsdWVzPSIwIDAgMCAwIDAuNDU0OTAyIDAgMCAwIDAgMC40MzEzNzMgMCAwIDAgMCAwLjcyOTQxMiAwIDAgMCAxIDAiLz4KPGZlQmxlbmQgbW9kZT0ibm9ybWFsIiBpbjI9ImVmZmVjdDFfaW5uZXJTaGFkb3dfMThfMjUxNSIgcmVzdWx0PSJlZmZlY3QyX2lubmVyU2hhZG93XzE4XzI1MTUiLz4KPC9maWx0ZXI+CjxyYWRpYWxHcmFkaWVudCBpZD0icGFpbnQwX3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDEzLjk4MjYgMjQuODUzOSkgcm90YXRlKDMuMzI3NDEpIHNjYWxlKDMuNjY3MTcgNi44NTQxMikiPgo8c3RvcCBzdG9wLWNvbG9yPSIjREZCMTc4Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0RGQjE3OCIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxyYWRpYWxHcmFkaWVudCBpZD0icGFpbnQxX3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDE2LjQ0NDYgMjQuMzcyNCkgcm90YXRlKC0xODApIHNjYWxlKDE0LjQ0NDYgOC4zNzI0MykiPgo8c3RvcCBvZmZzZXQ9IjAuODg1NTU5IiBzdG9wLWNvbG9yPSIjRDI5MjQyIiBzdG9wLW9wYWNpdHk9IjAiLz4KPHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjRDI5MjQyIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxyYWRpYWxHcmFkaWVudCBpZD0icGFpbnQyX3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDYuOTAyNzkgMjMuOTU3Nikgcm90YXRlKDk4LjYxNTcpIHNjYWxlKDUuNzY5NDQgMC45NzU3MykiPgo8c3RvcCBzdG9wLWNvbG9yPSIjRDlBMjVGIi8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0Q5QTI1RiIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQzX2xpbmVhcl8xOF8yNTE1IiB4MT0iNi40NTcyMSIgeTE9IjI0LjU3MDkiIHgyPSI2Ljk5NTM5IiB5Mj0iMjQuNjUyNCIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiPgo8c3RvcCBzdG9wLWNvbG9yPSIjQTFBNUFFIi8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0ExQTVBRSIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQ0X2xpbmVhcl8xOF8yNTE1IiB4MT0iOS45OTk5NyIgeTE9IjIzLjkyNTgiIHgyPSI4LjcyOTc3IiB5Mj0iMjMuNzY5NiIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiPgo8c3RvcCBzdG9wLWNvbG9yPSIjOTU5QUE0Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzk1OUFBNCIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxyYWRpYWxHcmFkaWVudCBpZD0icGFpbnQ1X3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDkuODEwMzkgMTkuNjA5NSkgcm90YXRlKDE0Ny41NzIpIHNjYWxlKDIuMjc5ODggMS4xNDIxOCkiPgo8c3RvcCBvZmZzZXQ9IjAuMjk3MTA5IiBzdG9wLWNvbG9yPSIjRDFEM0Q3Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0QxRDNENyIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQ2X2xpbmVhcl8xOF8yNTE1IiB4MT0iOS4yNTcyNiIgeTE9IjI0LjU3MDkiIHgyPSI5Ljc5NTQ0IiB5Mj0iMjQuNjUyNCIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiPgo8c3RvcCBzdG9wLWNvbG9yPSIjOUJBMEFBIi8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzlCQTBBQSIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQ3X2xpbmVhcl8xOF8yNTE1IiB4MT0iMTIuOCIgeTE9IjIzLjkyNTgiIHgyPSIxMS44MjU0IiB5Mj0iMjMuODA0MyIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiPgo8c3RvcCBzdG9wLWNvbG9yPSIjOTU5QUE0Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzk1OUFBNCIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQ4X2xpbmVhcl8xOF8yNTE1IiB4MT0iMTIuNTk0NyIgeTE9IjI0Ljk0IiB4Mj0iMTUuMzA1OCIgeTI9IjI1LjI2OTgiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIj4KPHN0b3Agc3RvcC1jb2xvcj0iI0JEQzBDNiIvPgo8c3RvcCBvZmZzZXQ9IjEiIHN0b3AtY29sb3I9IiNGNkY2RjciLz4KPC9saW5lYXJHcmFkaWVudD4KPGxpbmVhckdyYWRpZW50IGlkPSJwYWludDlfbGluZWFyXzE4XzI1MTUiIHgxPSIxMS44MjQxIiB5MT0iMjQuMjg1OSIgeDI9IjEzLjA1MDEiIHkyPSIyNC40NTc3IiBncmFkaWVudFVuaXRzPSJ1c2VyU3BhY2VPblVzZSI+CjxzdG9wIHN0b3AtY29sb3I9IiM5Q0ExQUIiLz4KPHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjOUNBMUFCIiBzdG9wLW9wYWNpdHk9IjAiLz4KPC9saW5lYXJHcmFkaWVudD4KPHJhZGlhbEdyYWRpZW50IGlkPSJwYWludDEwX3JhZGlhbF8xOF8yNTE1IiBjeD0iMCIgY3k9IjAiIHI9IjEiIGdyYWRpZW50VW5pdHM9InVzZXJTcGFjZU9uVXNlIiBncmFkaWVudFRyYW5zZm9ybT0idHJhbnNsYXRlKDI3LjU3NjcgOS41MDY2KSByb3RhdGUoMTE0LjgpIHNjYWxlKDExLjA0NDQgNC4wNjA3OSkiPgo8c3RvcCBvZmZzZXQ9IjAuMzQwNTU4IiBzdG9wLWNvbG9yPSIjREVBRjM4Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iI0RCQTgyNyIvPgo8L3JhZGlhbEdyYWRpZW50Pgo8cmFkaWFsR3JhZGllbnQgaWQ9InBhaW50MTFfcmFkaWFsXzE4XzI1MTUiIGN4PSIwIiBjeT0iMCIgcj0iMSIgZ3JhZGllbnRVbml0cz0idXNlclNwYWNlT25Vc2UiIGdyYWRpZW50VHJhbnNmb3JtPSJ0cmFuc2xhdGUoMzAgNC42MjMyMykgcm90YXRlKDE0Ny45ODMpIHNjYWxlKDEuNjUwNjYgMS44MTgwMikiPgo8c3RvcCBzdG9wLWNvbG9yPSIjN0E3MkI5Ii8+CjxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzdBNzJCOSIgc3RvcC1vcGFjaXR5PSIwIi8+CjwvcmFkaWFsR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQxMl9saW5lYXJfMThfMjUxNSIgeDE9IjI5LjQ1OTYiIHkxPSIyNi43NzExIiB4Mj0iMjIuNzciIHkyPSIyNi43NzExIiBncmFkaWVudFVuaXRzPSJ1c2VyU3BhY2VPblVzZSI+CjxzdG9wIHN0b3AtY29sb3I9IiM2ODUyQjkiLz4KPHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjNjU0OEEwIi8+CjwvbGluZWFyR3JhZGllbnQ+CjxsaW5lYXJHcmFkaWVudCBpZD0icGFpbnQxM19saW5lYXJfMThfMjUxNSIgeDE9IjI2LjM4NSIgeTE9IjI4Ljk1NzEiIHgyPSIyNi4zODUiIHkyPSIyNy45MjU4IiBncmFkaWVudFVuaXRzPSJ1c2VyU3BhY2VPblVzZSI+CjxzdG9wIHN0b3AtY29sb3I9IiM2NDM2QTAiLz4KPHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjNjQzNkEwIiBzdG9wLW9wYWNpdHk9IjAiLz4KPC9saW5lYXJHcmFkaWVudD4KPC9kZWZzPgo8L3N2Zz4K" alt="Hockey" style="width:1.25em;height:1.25em;vertical-align:middle"></div>
      <span style="font-size:10px;font-weight:700;letter-spacing:.1em;background:#1583b0;color:#fff;padding:3px 10px;border-radius:4px">HOCKEY</span>
      <h3 class="font-display" style="font-size:20px">NHL Money<br>Shots</h3>
      <a href="#" onclick="openApp('https://nhl-shots.onrender.com');return false;" class="btn" style="width:100%;text-align:center;margin-top:auto">🎯 OPEN PICKS</a>
    </div>
    <div class="card" style="text-align:center;display:flex;flex-direction:column;gap:14px;align-items:center">
      <div style="font-size:52px">🏀</div>
      <span style="font-size:10px;font-weight:700;letter-spacing:.1em;background:#d9691a;color:#fff;padding:3px 10px;border-radius:4px">BASKETBALL</span>
      <h3 class="font-display" style="font-size:20px">NBA Money<br>Buckets</h3>
      <a href="#" onclick="openApp('https://nba-money-buckets.onrender.com');return false;" class="btn" style="width:100%;text-align:center;margin-top:auto">🎯 OPEN PICKS</a>
    </div>
    <div class="card" style="text-align:center;display:flex;flex-direction:column;gap:14px;align-items:center">
      <div style="font-size:52px">🏈</div>
      <span style="font-size:10px;font-weight:700;letter-spacing:.1em;background:#1b6b4a;color:#fff;padding:3px 10px;border-radius:4px">FOOTBALL</span>
      <h3 class="font-display" style="font-size:20px">NFL Money<br>Bombs</h3>
      <a href="#" onclick="openApp('https://nfl-money-bombs.onrender.com');return false;" class="btn" style="width:100%;text-align:center;margin-top:auto">🎯 OPEN PICKS</a>
    </div>
  </div>
<!--MY_RECORDS-->
</div>
<script>
var _hubTok='__HUB_TOKEN__';
function openApp(url){window.open(url+'?token='+encodeURIComponent(_hubTok),'_blank');}
</script>
"""

PARLAY_HTML = BASE_STYLE + r"""<style>
html,body{margin:0;padding:0;background:#0a0a0a;color:#fff}
.lx{position:fixed;inset:0;box-sizing:border-box;padding:8px;display:grid;grid-template-rows:auto auto minmax(0,1fr);gap:7px;font-family:'Source Sans Pro',system-ui,sans-serif;color:#fff}
.lx *{box-sizing:border-box}
.lx button,.lx select,.lx input{font-family:inherit;color:#fff}
.lx button{cursor:pointer;background:#1c1c1c;border:1px solid #555;border-radius:8px;font-weight:800}
.lx button.on{background:#c29530;border-color:#c29530;color:#111}
.lx button:disabled{opacity:.55;cursor:default}
.lx select,.lx input{background:#111;border:1px solid #c29530;border-radius:7px;padding:4px 6px;font-size:13px;font-weight:700;color-scheme:dark;margin:0;width:100%}
.lx .row{display:flex;gap:6px;align-items:center;min-width:0}
.lx h1{margin:0;font-size:18px;white-space:nowrap;font-family:'Playfair Display',serif}
.lx h2{margin:0;font-size:13px;color:#c29530;display:flex;justify-content:space-between;align-items:center;gap:6px}
.lx-tabs{display:flex;gap:5px;flex:1;min-width:0}
.lx-tabs button{flex:1 1 auto;padding:7px 4px;font-size:12px;white-space:nowrap}
.lx a.close{background:#dc2626;color:#fff;text-decoration:none;border-radius:8px;padding:7px 12px;font-weight:900;font-size:12px;white-space:nowrap}
.lx-sports{display:flex;gap:6px;align-items:stretch;flex-wrap:wrap}
.lx-sports button.sp{padding:5px 12px;font-size:12.5px;min-width:150px;text-align:left;line-height:1.25;border-width:2px}
.lx-sports button.sp small{display:block;font-size:10.5px;font-weight:700}
.lx-sports .date{display:flex;align-items:center;gap:6px;font-size:10px;font-weight:800;text-transform:uppercase;margin-left:auto}
.lx-sports .date input{width:140px}
.lx-body{display:grid;grid-template-columns:minmax(230px,.85fr) minmax(0,1.55fr) minmax(290px,1.15fr);grid-template-rows:minmax(0,1fr);gap:8px;min-height:0}
.lx-col{background:#161616;border:1px solid #444;border-radius:10px;padding:8px;min-height:0;overflow-y:auto;overscroll-behavior:contain;display:flex;flex-direction:column;gap:6px}
.lx-opts{display:grid;grid-template-columns:1fr 1fr;gap:5px 7px}
.lx label{font-size:9.5px;font-weight:800;text-transform:uppercase;display:flex;flex-direction:column;gap:2px;margin:0;color:#fff;letter-spacing:0}
.lx label.wide{grid-column:1/-1}
.lx button.build{background:#c29530;color:#111;border-color:#c29530;padding:9px;font-size:14px;position:sticky;bottom:0;margin-top:auto}
.lx .sub{font-size:11px;text-align:center}.lx button.link{background:none;border:0;text-decoration:underline;padding:0;font-size:11px}
.lx-quick{flex:1;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));grid-auto-rows:minmax(66px,1fr);gap:6px;min-height:0}
.lx-quick button{display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:4px;font-size:12.5px;line-height:1.2;background:#111}
.lx-quick button:nth-child(10){grid-column:1/-1;flex-direction:row;gap:8px}
.lx-quick i{font-style:normal;font-size:18px}.lx-quick small{font-size:10.5px;font-weight:600}
.lx .bulk{display:flex;gap:5px;flex-wrap:wrap}.lx .bulk button{padding:3px 8px;font-size:11px}
.lx-mode{display:grid;grid-template-columns:1fr 1fr 1fr;gap:5px}
.lx .lx-mode button{min-height:40px;font-size:12px;border:2px solid #9ca3af;background:#111;padding:3px;line-height:1.15}
.lx .lx-mode button.on{background:#c29530;border-color:#fff;color:#111}
.lx .lx-mode button.ov.on{background:hsl(142,75%,28%);color:#fff}.lx .lx-mode button.un.on{background:hsl(0,75%,42%);color:#fff}
.lx .sh{font-size:11.5px;font-weight:900;color:#c29530;border-bottom:1px solid #333;padding:3px 0 2px;display:flex;justify-content:space-between}
.lx-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(145px,1fr));gap:5px}
.lx-card{background:#111;border:1px solid #444;border-radius:8px;padding:4px}
.lx-card.on{border-color:#c29530}
.lx .lx-card .nm{display:block;width:100%;background:none;border:0;text-align:left;font-size:11.5px;padding:1px 2px 3px;line-height:1.2}
.lx-card .sides{display:flex;gap:4px}.lx .lx-card .sides button{flex:1;min-height:34px;padding:3px;font-size:12px;border:2px solid #777}
.lx .lx-card .sides button.on.ov{background:hsl(142,75%,28%);border-color:#fff;color:#fff}.lx .lx-card .sides button.on.un{background:hsl(0,75%,42%);border-color:#fff;color:#fff}
.lx-list .r{display:grid;grid-template-columns:34px minmax(0,1.4fr) minmax(0,1.1fr) 48px 40px 28px;gap:6px;align-items:center;padding:3px 0;border-bottom:1px solid #2a2a2a;font-size:12px;font-weight:800}
.lx-list .r small{display:block;font-size:10px;font-weight:600}
.lx .tag{font-size:9.5px;font-weight:900;background:#c29530;color:#111;border-radius:4px;padding:1px 3px;text-align:center}
.lx .who{background:none;border:0;padding:0;text-align:left;font-size:12.5px;text-decoration:underline dotted;text-underline-offset:3px}
.lx .ov{color:#4ade80}.lx .un{color:#f87171}
.lx-list .r button.add{width:26px;height:26px;border-radius:50%;background:#c29530;color:#111;border:0;font-size:16px;padding:0}
.lx-tk{background:#111;border:1px solid #444;border-radius:9px;padding:4px 7px}
.lx-tk>.th{display:flex;justify-content:space-between;font-weight:900;font-size:13px;align-items:center}
.lx-tk>.th b{color:#c29530;font-size:16px}
.lx-leg{display:flex;gap:6px;align-items:center;border-top:1px solid #2a2a2a;padding:3px 0}
.lx-leg .t{flex:1;min-width:0;font-size:11.5px;font-weight:800;line-height:1.3}.lx-leg .t small{display:block;font-size:10px;font-weight:600}
.lx-leg .o{font-size:12px;font-weight:900}
.lx-leg>button{width:23px;height:23px;padding:0;font-size:11px;border-color:#c29530;border-radius:6px}
.lx-pay{display:flex;justify-content:space-between;align-items:flex-end;gap:8px;font-size:9.5px;font-weight:800;text-transform:uppercase;padding-top:4px;border-top:1px solid #c29530}
.lx-pay b{display:block;font-size:14px;color:#4ade80}.lx-pay button{padding:4px 11px;font-size:11.5px}
.lx button.track{width:100%;background:#c29530;color:#111;border-color:#c29530;padding:6px;font-size:12.5px;margin-top:4px}
.lx-foot{margin-top:auto;position:sticky;bottom:-8px;background:#161616;padding:5px 0 2px;display:flex;align-items:center;gap:7px;font-size:11px;font-weight:800}
.lx-foot input{width:90px}
.lx .empty{font-size:12.5px;line-height:1.5;padding:8px 2px}
.lx.lx-pop{position:fixed;inset:0;background:rgba(0,0,0,.8);z-index:9000;display:flex;align-items:center;justify-content:center;padding:14px}
.lx-pop>div{background:#111;border:2px solid #c29530;border-radius:12px;padding:14px;max-width:480px;width:100%;max-height:85vh;overflow:auto;font-size:13px}
.lx-checks label{flex-direction:row;align-items:center;gap:8px;font-size:13px;text-transform:none;padding:4px 0}.lx-checks input{width:16px}
#lxFrames{position:fixed;left:-9999px;top:0;width:1200px;height:800px}#lxFrames iframe{width:1200px;height:800px;border:0}
@media (max-width:900px){.lx{position:static;display:block}.lx>*{margin-bottom:8px}.lx-tabs{overflow-x:auto;order:3;flex-basis:100%}.lx>.row{flex-wrap:wrap}.lx-body{display:block}.lx-col{overflow:visible;margin-bottom:8px}.lx-quick{grid-template-columns:repeat(2,1fr)}.lx-sports button.sp{min-width:0;flex:1 1 45%}.lx-foot{position:static}}
</style>
<div class="lx">
  <div class="row">
    <h1>&#127920; Parlay Lab</h1>
    <div class="lx-tabs" id="lxTabs"></div>
    <a class="close" href="/dashboard">&#10005; Close</a>
  </div>
  <div class="lx-sports" id="lxSports"></div>
  <div class="lx-body">
    <div class="lx-col" id="lxOpts"></div>
    <div class="lx-col" id="lxMain"></div>
    <div class="lx-col" id="lxSlip"></div>
  </div>
</div>
<div id="lxPop"></div>
<div id="lxFrames" aria-hidden="true"></div>
<script>
(function(){
var APPS=__APPS__;
var ORDER=['NBA','NHL','NFL','MLB'],ICON={NBA:'&#127936;',NHL:'&#127954;',NFL:'&#127944;',MLB:'&#9918;'},NAME={NBA:'Basketball',NHL:'Hockey',NFL:'Football',MLB:'Baseball'};
var TABS=[['quick','&#9889; Quick Builds'],['markets','&#127942; Player Markets'],['coach','&#129504; Coach Lists'],['boards','&#127919; Boards'],['hotcold','&#128293; Hot &amp; Cold'],['spots','&#128165; Game Spots'],['browse','&#128269; Browse Plays']];
var QUICK=[['safe2','&#128737;&#65039;','Safe Double','Two high-confidence legs',2,'safe'],['steady3','&#9878;&#65039;','Steady Three','Three legs, all player markets',3,'safe'],['value3','&#128176;','Value Builder','Three legs at better prices',3,'value'],
  ['hot3','&#128293;','Hot Streak','Players on a hot run',3,'safe'],['under3','&#11015;&#65039;','Under Special','An all-Unders ticket',3,'safe'],['over3','&#11014;&#65039;','Over Party','An all-Overs ticket',3,'safe'],
  ['coach3','&#11088;','Coach&#39;s Picks','Stars and Coach Edge',3,'safe'],['spots4','&#128165;','Game Spots','Four legs from game situations',4,'safe'],['lotto6','&#127922;','Lotto Ticket','Six legs for a big payout',6,'payout'],
  ['each','&#127760;','One From Each','A leg from every sport switched on',0,'safe']];
var D={},ST={},sel={},P={tab:'quick',on:{NBA:true,NHL:true,NFL:true,MLB:true},date:today(),legs:3,tickets:1,sort:'safe',mix:'even',custom:{NBA:1,NHL:1,NFL:1,MLB:0},side:'ALL',odds:'ANY',prob:0,mins:'PREFER',perTeam:0,oneGame:false,book:'ANY',off:{},stake:100,slips:[],locked:{},note:'',find:''};
var WHY=null;
function $(i){return document.getElementById(i);}
function today(){return new Date().toLocaleDateString('en-CA',{timeZone:'America/Toronto'});}
function esc(v){return String(v==null?'':v).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function norm(v){return String(v||'').toLowerCase().replace(/[^a-z0-9]/g,'');}
function dec(o){return o>0?1+o/100:1+100/Math.abs(o);}
function amer(d){return !d||d<=1?'&mdash;':d>=2?'+'+Math.round((d-1)*100):String(-Math.round(100/(d-1)));}
function fmt(o){return (o>0?'+':'')+o;}
function active(){return ORDER.filter(function(s){return P.on[s];});}
function loaded(){return active().filter(function(s){return D[s];});}
function pid(x){return x.sport+'|'+norm(x.player);}
function gid(x){return x.sport+'|'+x.game;}
function opts(list,cur){return list.map(function(o){return '<option value="'+esc(o[0])+'"'+(String(cur)===String(o[0])?' selected':'')+'>'+o[1]+'</option>';}).join('');}
function picked(s,k){var v=sel[s+'|'+k];return v&&(v.OVER||v.UNDER);}
function chosen(){return Object.keys(sel).filter(function(k){return (sel[k].OVER||sel[k].UNDER)&&D[k.split('|')[0]]&&P.on[k.split('|')[0]];}).length;}

/* ── loading each sport's saved picks from its own app ── */
var timers={};
function load(s){
  ST[s]={state:'loading'};delete D[s];
  var old=$('lxF'+s);if(old)old.remove();
  var f=document.createElement('iframe');f.id='lxF'+s;f.name='mpafeed-'+s;f.title=s+' picks';f.src=APPS[s];
  $('lxFrames').appendChild(f);
  clearTimeout(timers[s]);
  timers[s]=setTimeout(function(){if(ST[s].state==='loading'){ST[s]={state:'error',error:'No answer from the app. Tap to retry.'};all();}},90000);
}
window.addEventListener('message',function(e){
  var m=e.data||{},s=m.sport;
  if(ORDER.indexOf(s)<0||!APPS[s]||e.origin!==new URL(APPS[s],location.href).origin)return;
  var f=$('lxF'+s);if(!f||e.source!==f.contentWindow)return;
  if(m.mpaFeed==='ready'){if(ST[s]&&ST[s].state==='loading'&&!ST[s].asked){ST[s].asked=true;f.contentWindow.postMessage({mpaFeed:'load',date:P.date},e.origin);}}
  else if(m.mpaFeed==='data'){
    clearTimeout(timers[s]);
    if(m.ok){D[s]={plays:m.plays||[],items:m.items||[],quick:m.quick||[]};D[s].plays.forEach(function(x){x.sport=s;});ST[s]={state:'ok'};}
    else ST[s]={state:'error',error:m.error||'Could not load.'};
    f.remove();all();
  }
});
function reload(){P.slips=[];P.locked={};P.off={};WHY=null;ORDER.forEach(load);all();}

/* ── ranking and filling ── */
function minOk(x){return x.sport!=='NBA'||P.mins!=='ONLY'||x.starter;}
function passes(x){
  var o=x.odds;
  if(P.side!=='ALL'&&x.side!==P.side)return false;
  if(P.odds==='HEAVY'&&!(o<=-200))return false;
  if(P.odds==='MID'&&!(o>-200&&o<=100))return false;
  if(P.odds==='PLUS'&&!(o>=100))return false;
  if(P.odds==='MINUS'&&!(o<0))return false;
  if(P.prob&&!(x.prob!=null&&x.prob*100>=P.prob-1e-9))return false;
  if(P.book!=='ANY'&&norm(x.book)!==norm(P.book))return false;
  if(P.off[gid(x)])return false;
  return minOk(x);
}
function score(x){return x.prob!=null?x.prob:-1+Number(x.signal||0)/100;}
function order(a,b){
  var first=P.sort==='value'?Number(b.edge==null?-9:b.edge)-Number(a.edge==null?-9:a.edge):P.sort==='payout'?dec(b.odds)-dec(a.odds):score(b)-score(a);
  var st=P.mins==='PREFER'&&a.sport==='NBA'&&b.sport==='NBA'?(b.starter?1:0)-(a.starter?1:0):0;
  return st||first||(score(b)-score(a))||String(a.player).localeCompare(String(b.player));
}
function realistic(x){return P.sort==='safe'||(x.odds<=150&&(x.prob==null?x.sport==='MLB':x.prob>=0.55));}
function ranked(){
  var out={};
  loaded().forEach(function(s){
    var seen={};
    out[s]=D[s].plays.filter(function(x){return x.cats.some(function(c){var v=sel[s+'|'+c];return v&&v[x.side];})&&passes(x)&&realistic(x);})
      .sort(order).filter(function(x){var k=pid(x);if(seen[k])return false;seen[k]=1;return true;});
  });
  return out;
}
function fits(x,legs){
  var k=pid(x),team=String(x.team||'').toUpperCase();
  if(legs.some(function(l){return pid(l)===k;}))return false;
  if(x.sport==='NFL'&&team&&legs.some(function(l){return l.sport==='NFL'&&String(l.team).toUpperCase()===team&&l.category===x.category&&l.side===x.side;}))return false;
  if(P.perTeam&&team&&legs.filter(function(l){return l.sport===x.sport&&String(l.team||'').toUpperCase()===team;}).length>=P.perTeam)return false;
  if(P.oneGame&&x.game&&legs.some(function(l){return gid(l)===gid(x);}))return false;
  return true;
}
function fill(lists,keep,avoid){
  var used={},tickets=[],sports=Object.keys(lists).filter(function(s){return lists[s].length;});
  keep.forEach(function(t){t.forEach(function(x){used[pid(x)]=1;});});
  var want=P.mix==='custom'?active().reduce(function(a,s){return a+(Number(P.custom[s])||0);},0):P.legs;
  function next(list,legs,skip){for(var i=0;i<list.length;i++){var x=list[i],k=pid(x);if(!used[k]&&!(skip&&avoid[k])&&fits(x,legs))return x;}return null;}
  for(var t=0;t<P.tickets;t++){
    var legs=(keep[t]||[]).slice(0,want);
    var take=function(list){var x=next(list,legs,true)||next(list,legs,false);if(x){legs.push(x);used[pid(x)]=1;}return !!x;};
    if(P.mix==='custom'){
      active().forEach(function(s){var have=legs.filter(function(l){return l.sport===s;}).length;while(have<(Number(P.custom[s])||0)&&take(lists[s]||[]))have++;});
    }else if(P.mix==='best'){
      var all_=[].concat.apply([],sports.map(function(s){return lists[s];})).sort(order);
      while(legs.length<want&&take(all_));
    }else{
      var live=sports.slice(),i=0;
      live.sort(function(a,b){var n=function(s){return legs.filter(function(l){return l.sport===s;}).length;};return n(a)-n(b);});
      while(legs.length<want&&live.length){var s=live[i%live.length];if(take(lists[s]))i++;else live.splice(i%live.length,1);}
    }
    if(want&&legs.length===want)tickets.push(legs);else break;
  }
  return tickets;
}
function build(fresh){
  if(!loaded().length){P.note='Wait for a sport to finish loading.';slip();return;}
  if(!chosen()){P.note='Choose at least one category, or tap a Quick Build.';slip();return;}
  var avoid={},keep=[];
  if(fresh){P.slips.forEach(function(t,i){keep[i]=[];t.forEach(function(x){if(P.locked[pid(x)])keep[i].push(x);else avoid[pid(x)]=1;});});}
  else P.locked={};
  var lists=ranked();
  P.slips=fill(lists,keep,avoid);
  var have=Object.keys(lists).reduce(function(a,s){return a+lists[s].length;},0);
  P.note=!P.slips.length?'Only '+have+' player'+(have===1?'':'s')+' match. Add categories or sports, loosen options or pick fewer legs.':P.slips.length<P.tickets?'Enough players for '+P.slips.length+' of '+P.tickets+' tickets.':'';
  slip();
  if(window.innerWidth<900)$('lxSlip').scrollIntoView({behavior:'smooth'});
}
function clearSel(){sel={};}
function shows(it){return P.side==='ALL'||!it.fixed||it.fixed===P.side;}
function select(s,it,sides){
  if(!shows(it)){delete sel[s+'|'+it.key];return;}
  if(P.side!=='ALL')sides=P.side;
  var v={};(it.fixed?[it.fixed]:['OVER','UNDER']).forEach(function(x){if(sides==='ALL'||sides===x)v[x]=1;});sel[s+'|'+it.key]=v;
}
/* switching Overs / Unders moves everything already chosen to that side */
function setMode(side){
  P.side=side;
  Object.keys(sel).forEach(function(k){
    var s=k.slice(0,k.indexOf('|')),key=k.slice(s.length+1),v=sel[k];
    if(!v.OVER&&!v.UNDER){delete sel[k];return;}
    var it=D[s]&&D[s].items.filter(function(i){return i.key===key;})[0];
    if(it)select(s,it,'ALL');else if(side!=='ALL'){sel[k]={};sel[k][side]=1;}
  });
}
/* a slip on screen is rebuilt for the new side so nothing from the old side stays */
function refresh(had){
  options();main();
  if(!had){P.note='';slip();return;}
  P.slips=[];P.locked={};P.note='';
  if(chosen())build(false);else slip();
}
function quick(id){
  var q=QUICK.filter(function(x){return x[0]===id;})[0];clearSel();
  if(id==='under3')P.side='UNDER';if(id==='over3')P.side='OVER';
  loaded().forEach(function(s){
    var def=D[s].quick.filter(function(x){return x.id===id||(id==='coach3'&&x.id==='star3')||(id==='each'&&x.id==='steady3');});
    if(id==='coach3'&&s==='NBA')def=D[s].quick.filter(function(x){return x.id==='star3';});
    def.forEach(function(d){
      D[s].items.forEach(function(it){
        if(d.keys.indexOf(it.key)>=0)select(s,it,'ALL');
        else if(d.markets&&it.tab==='markets')select(s,it,d.markets);
      });
    });
  });
  P.sort=q[5];
  if(id==='each'){P.mix='even';P.legs=Math.max(2,loaded().length);}else{P.legs=q[4];if(P.mix==='custom')P.mix='even';}
  options();build(false);tabs();
}

/* ── screen ── */
function tabs(){
  $('lxTabs').innerHTML=TABS.map(function(t){return '<button type="button" class="'+(P.tab===t[0]?'on':'')+'" data-a="tab" data-v="'+t[0]+'">'+t[1]+'</button>';}).join('');
}
function sports(){
  $('lxSports').innerHTML=ORDER.map(function(s){
    var st=ST[s]||{},sub=st.state==='ok'?D[s].plays.length+' plays ready':st.state==='loading'?'Loading saved picks&hellip;':esc(st.error||'');
    return '<button type="button" class="sp'+(P.on[s]?' on':'')+'" aria-pressed="'+P.on[s]+'" data-a="sport" data-v="'+s+'">'+ICON[s]+' '+s+' '+(P.on[s]?'&#10003;':'')+'<small>'+sub+'</small></button>';
  }).join('')+'<div class="date">Slate date <input type="date" id="lxDate" value="'+P.date+'" min="'+today()+'"><button type="button" data-a="reload" style="padding:5px 10px;font-size:12px">&#8635; Reload</button></div>';
  $('lxDate').onchange=function(){if(this.value&&this.value>=today()){P.date=this.value;reload();}};
}
function books(){var m={};loaded().forEach(function(s){D[s].plays.forEach(function(x){if(x.book&&!/^sportsbook/i.test(x.book))m[norm(x.book)]=x.book;});});return Object.keys(m).sort().map(function(k){return m[k];});}
function games(){var m={};loaded().forEach(function(s){D[s].plays.forEach(function(x){if(x.game)m[gid(x)]={id:gid(x),sport:s,name:x.gameName||x.game};});});return Object.keys(m).sort().map(function(k){return m[k];});}
function options(){
  var legs=[];for(var n=2;n<=15;n++)legs.push([n,n+' legs']);
  var g=games(),off=g.filter(function(x){return P.off[x.id];}).length;
  function f(label,key,list,cls){return '<label'+(cls?' class="'+cls+'"':'')+'>'+label+'<select data-o="'+key+'">'+opts(list,P[key])+'</select></label>';}
  $('lxOpts').innerHTML='<h2>Ticket Options</h2><div class="lx-mode" role="group" aria-label="Overs or Unders">'+[['ALL','','Both'],['OVER','ov','Overs only'],['UNDER','un','Unders only']].map(function(m){var on=P.side===m[0];return '<button type="button" class="'+m[1]+(on?' on':'')+'" aria-pressed="'+on+'" data-a="mode" data-v="'+m[0]+'">'+(on?'&#10003; ':'')+m[2]+'</button>';}).join('')+'</div><div class="lx-opts">'+
    f('Legs per ticket','legs',legs)+f('Number of tickets','tickets',[[1,'1 ticket'],[3,'3 tickets'],[5,'5 tickets']])+
    f('Build for','sort',[['safe','Safest'],['value','Best value'],['payout','Big payout']])+f('Sport mix','mix',[['even','Even mix'],['best','Best plays'],['custom','My numbers']])+
    (P.mix==='custom'?active().map(function(s){var c=[];for(var i=0;i<=8;i++)c.push([i,i]);return '<label>'+s+' legs<select data-c="'+s+'">'+opts(c,P.custom[s])+'</select></label>';}).join(''):'')+
    f('Odds per leg','odds',[['ANY','Any'],['HEAVY','-1000 to -200'],['MID','-199 to +100'],['PLUS','Plus money'],['MINUS','Minus odds']])+
    f('Hit rate at least','prob',[[0,'Any'],[60,'60%'],[70,'70%'],[80,'80%']])+f('Players per team','perTeam',[[0,'Any'],[1,'Max 1'],[2,'Max 2']])+
    f('Same game','oneGame',[['false','Same game OK'],['true','One leg per game']])+(P.on.NBA?f('NBA minutes','mins',[['PREFER','Prefer 24+'],['ONLY','24+ only'],['ANY','Any']]):'')+
    f('Sportsbook','book',[['ANY','Any sportsbook']].concat(books().map(function(b){return [b,esc(b)];})))+
    '<label>Games<button type="button" data-a="games" style="padding:5px;font-size:12px;border-color:#c29530;border-radius:7px">'+(off?(g.length-off)+' of '+g.length:'All '+g.length)+' games &#9662;</button></label>'+
    '</div><button type="button" class="build" data-a="build">Build '+(P.tickets>1?P.tickets+' Tickets':'My Parlay')+'</button>'+
    '<div class="sub">'+chosen()+' categor'+(chosen()===1?'y':'ies')+' selected &middot; <button type="button" class="link" data-a="clear">Clear all</button></div>';
}
function count(s,key,side){var m={};D[s].plays.forEach(function(x){if(x.side===side&&x.cats.indexOf(key)>=0)m[pid(x)]=1;});return Object.keys(m).length;}
function card(s,it){
  var v=sel[s+'|'+it.key]||{};
  var b=function(side){return '<button type="button" class="'+(side==='OVER'?'ov':'un')+(v[side]?' on':'')+'" aria-pressed="'+!!v[side]+'" data-a="side" data-s="'+s+'" data-k="'+esc(it.key)+'" data-v="'+side+'">'+(v[side]?'&#10003; ':'')+(side==='OVER'?'Overs':'Unders')+' '+count(s,it.key,side)+'</button>';};
  return '<div class="lx-card'+(picked(s,it.key)?' on':'')+'"><button type="button" class="nm" data-a="cat" data-s="'+s+'" data-k="'+esc(it.key)+'">'+esc(it.label)+(picked(s,it.key)?' &#10003;':'')+'</button><div class="sides">'+(it.fixed?b(it.fixed):P.side!=='ALL'?b(P.side):b('OVER')+b('UNDER'))+'</div></div>';
}
function waiting(){return '<div class="empty">'+(active().length?(active().some(function(s){return ST[s]&&ST[s].state==='loading';})?'Loading saved picks from your apps&hellip; this can take a minute.':'No saved picks loaded. Check the sport buttons above.'):'Switch on at least one sport above.')+'</div>';}
function main(){
  var el=$('lxMain'),title=TABS.filter(function(t){return t[0]===P.tab;})[0][1];
  if(P.tab==='quick'){
    el.innerHTML='<h2>Quick Builds<span style="color:#fff;font-size:11px">One tap builds a ticket from the sports switched on</span></h2><div class="lx-quick">'+QUICK.map(function(q){return '<button type="button" data-a="quick" data-v="'+q[0]+'"'+(loaded().length?'':' disabled')+'><i>'+q[1]+'</i>'+q[2]+'<small>'+q[3]+'</small></button>';}).join('')+'</div>'+(loaded().length?'':waiting());return;
  }
  if(P.tab==='browse'){
    el.innerHTML='<h2>Browse Plays<span style="color:#fff;font-size:11px">Tap + to add a play to your slip</span></h2><input type="search" id="lxFind" placeholder="Search a player, team, market or sport" value="'+esc(P.find)+'"><div class="lx-list" id="lxList"></div>';
    $('lxFind').oninput=function(){P.find=this.value;list();};list();return;
  }
  var h='<h2>'+title+'</h2><div class="bulk"><button type="button" data-a="bulk" data-v="ALL">Select all</button><button type="button" data-a="bulk" data-v="">Clear tab</button></div>',any=false;
  loaded().forEach(function(s){
    var items=D[s].items.filter(function(i){return i.tab===P.tab&&shows(i);});if(!items.length)return;any=true;
    h+='<div class="sh"><span>'+ICON[s]+' '+s+' &middot; '+NAME[s]+'</span><span>'+items.length+'</span></div><div class="lx-cards">'+items.map(function(i){return card(s,i);}).join('')+'</div>';
  });
  var y=el.scrollTop;el.innerHTML=h+(any?'':loaded().length?'<div class="empty">The sports switched on have no lists on this tab.</div>':waiting());el.scrollTop=y;
}
function browseRows(){
  var q=norm(P.find),rows=[];
  loaded().forEach(function(s){D[s].plays.forEach(function(x){if(passes(x)&&(!q||norm(x.sport+x.player+x.team+x.category+x.gameName).indexOf(q)>=0))rows.push(x);});});
  return rows.sort(order);
}
var shown=[];
function list(){
  var box=$('lxList');if(!box)return;var on={};P.slips.forEach(function(t){t.forEach(function(x){on[pid(x)]=1;});});
  var rows=browseRows();shown=rows.slice(0,200);
  box.innerHTML=shown.map(function(x,i){return '<div class="r"><span class="tag">'+x.sport+'</span><div><button type="button" class="who" data-a="why" data-v="'+i+'" data-from="list">'+esc(x.player)+'</button><small>'+esc(x.team)+' &middot; '+esc(x.gameName)+'</small></div><div><span class="'+(x.side==='OVER'?'ov':'un')+'">'+x.side+' '+esc(x.line)+'</span><small>'+esc(x.category)+'</small></div><div>'+fmt(x.odds)+'<small>'+esc(x.book)+'</small></div><div>'+(x.prob==null?'&mdash;':(x.prob*100).toFixed(0)+'%')+'<small>Hit rate</small></div><button type="button" class="add" data-a="add" data-v="'+i+'"'+(on[pid(x)]?' disabled':'')+' aria-label="Add '+esc(x.player)+'">+</button></div>';}).join('')
    +(rows.length>200?'<div class="empty">Showing 200 of '+rows.length+'. Search to narrow it down.</div>':rows.length?'':'<div class="empty">No plays match.</div>');
}
function tdec(t){return t.reduce(function(d,x){return d*dec(x.odds);},1);}
function slip(){
  var h='<h2>My Slip'+(P.slips.length?'<button type="button" data-a="fresh" style="padding:3px 9px;font-size:11px">&#8635; New Mix</button>':'')+'</h2>';
  if(P.note)h+='<div class="empty">'+esc(P.note)+'</div>';
  if(!P.slips.length&&!P.note)h+='<div class="empty">Tap a Quick Build, choose categories and press Build, or add plays from Browse Plays. Legs from any sport can share one ticket.</div>';
  P.slips.forEach(function(t,ti){
    var d=tdec(t);
    h+='<div class="lx-tk"><div class="th"><span>'+(P.slips.length>1?'Ticket '+(ti+1)+' &middot; ':'')+t.length+' leg'+(t.length===1?'':'s')+'</span><b>'+amer(d)+'</b></div>'+t.map(function(x,i){
      var at=ti+'|'+i,lk=P.locked[pid(x)];
      return '<div class="lx-leg"><span class="tag">'+x.sport+'</span><div class="t"><button type="button" class="who" data-a="why" data-v="'+at+'">'+esc(x.player)+'</button><small><b class="'+(x.side==='OVER'?'ov':'un')+'">'+x.side+' '+esc(x.line)+'</b> '+esc(x.category)+' &middot; '+esc(x.team)+(x.prob==null?'':' &middot; '+(x.prob*100).toFixed(0)+'%')+'</small></div><span class="o">'+fmt(x.odds)+'</span>'+
        '<button type="button" data-a="lock" data-v="'+at+'" title="'+(lk?'Unlock':'Lock: keeps this leg on New Mix')+'" class="'+(lk?'on':'')+'">'+(lk?'&#128274;':'&#128275;')+'</button><button type="button" data-a="swap" data-v="'+at+'" title="Swap in a different play">&#8635;</button><button type="button" data-a="remove" data-v="'+at+'" title="Remove">&#10005;</button></div>';}).join('')+
      '<div class="lx-pay"><div>To win<b data-win="'+d+'">$'+(P.stake*(d-1)).toFixed(2)+'</b></div><div>Total return<b data-ret="'+d+'">$'+(P.stake*d).toFixed(2)+'</b></div><button type="button" data-a="copy" data-v="'+ti+'">Copy</button></div><button type="button" class="track" data-a="track" data-v="'+ti+'">+ Add to Tracker</button></div>';
  });
  if(P.slips.length>1)h+='<button type="button" class="track" data-a="track" data-v="all" style="flex:0 0 auto">+ Add all '+P.slips.length+' tickets</button>';
  if(P.slips.length)h+='<div class="lx-foot">Bet per ticket $<input type="number" min="0.01" step="0.01" id="lxStake" value="'+P.stake+'"><span>Estimate if every leg wins.</span></div>';
  var el=$('lxSlip'),y=el.scrollTop;el.innerHTML=h;el.scrollTop=y;
  var st=$('lxStake');if(st)st.oninput=function(){var v=Number(this.value);if(!(v>0))return;P.stake=v;
    el.querySelectorAll('[data-win]').forEach(function(b){b.textContent='$'+(v*(Number(b.getAttribute('data-win'))-1)).toFixed(2);});
    el.querySelectorAll('[data-ret]').forEach(function(b){b.textContent='$'+(v*Number(b.getAttribute('data-ret'))).toFixed(2);});};
}
function all(){sports();tabs();options();main();slip();}

/* ── pop-ups ── */
function pop(h){$('lxPop').innerHTML='<div class="lx lx-pop" data-a="shut"><div>'+h+'</div></div>';}
function gamesPop(){
  pop('<h2>Games<button type="button" data-a="shut" style="padding:3px 10px">Done</button></h2><div class="lx-checks">'+games().map(function(g){return '<label><input type="checkbox" data-g="'+esc(g.id)+'"'+(P.off[g.id]?'':' checked')+'> <span class="tag">'+g.sport+'</span> '+esc(g.name)+'</label>';}).join('')+'</div><div class="bulk"><button type="button" data-a="gall">All</button><button type="button" data-a="gnone">None</button></div>');
}
/* the old lab's "why this pick" detail, when the app saved one */
function why(x){
  function show(extra){
    var lists=D[x.sport].items.filter(function(i){return x.cats.indexOf(i.key)>=0;}).map(function(i){return i.label;});
    pop('<h2>'+esc(x.player)+'<button type="button" data-a="shut" style="padding:3px 10px">Close</button></h2><p><span class="tag">'+x.sport+'</span> '+esc(x.category)+' &middot; <b class="'+(x.side==='OVER'?'ov':'un')+'">'+x.side+' '+esc(x.line)+'</b> &middot; '+fmt(x.odds)+' '+esc(x.book)+'</p><p>'+esc(x.team)+' &middot; '+esc(x.gameName)+(x.prob==null?'':' &middot; Hit rate '+(x.prob*100).toFixed(1)+'%')+'</p><p><b>On these lists:</b> '+esc(lists.join(', '))+'</p>'+extra);
  }
  show('<p>Loading recent games&hellip;</p>');
  if(!WHY)WHY=fetch('/admin/parlay/data?date='+P.date,{credentials:'same-origin'}).then(function(r){return r.ok?r.json():{legs:[]};}).catch(function(){return {legs:[]};});
  WHY.then(function(j){
    if(!$('lxPop').innerHTML)return;
    var hit=(j.legs||[]).filter(function(l){return l.sport===x.sport&&norm(l.player)===norm(x.player)&&l.side===x.side&&Number(l.line)===Number(x.line);})[0],w=(hit&&hit.why)||{},h='';
    if(w.head)h+='<p>'+esc(w.head)+'</p>';
    (w.stats||[]).forEach(function(s){h+='<div>'+esc(s[0])+': <b>'+esc(s[1])+'</b></div>';});
    if(w.log&&w.log.length)h+='<p>'+esc(w.logLabel||'Recent games')+'</p><p>'+w.log.map(function(g){var v=Number(g.v),ok=x.side==='UNDER'?v<Number(x.line):v>Number(x.line);return '<span class="'+(ok?'ov':'un')+'" style="display:inline-block;margin:0 8px 4px 0;font-weight:900">'+esc(g.v)+' <small>'+esc(g.d)+'</small></span>';}).join('')+'</p>';
    show(h);
  });
}
function at(v){var p=v.split('|');return [Number(p[0]),Number(p[1])];}
document.addEventListener('click',function(e){
  var b=e.target.closest&&e.target.closest('[data-a]');if(!b)return;
  var a=b.getAttribute('data-a'),v=b.getAttribute('data-v'),s=b.getAttribute('data-s'),k=b.getAttribute('data-k');
  if(a==='shut'){if(b.classList.contains('lx-pop')&&e.target!==b)return;$('lxPop').innerHTML='';return;}
  if(a==='tab'){P.tab=v;tabs();main();return;}
  if(a==='sport'){
    if(ST[v]&&ST[v].state==='error'){P.on[v]=true;load(v);}else P.on[v]=!P.on[v];
    if(!P.on[v]){P.slips=P.slips.map(function(t){return t.filter(function(x){return x.sport!==v;});}).filter(function(t){return t.length;});}
    all();return;
  }
  if(a==='reload'){reload();return;}
  if(a==='games'){gamesPop();return;}
  if(a==='gall'||a==='gnone'){games().forEach(function(g){if(a==='gall')delete P.off[g.id];else P.off[g.id]=1;});gamesPop();options();main();return;}
  if(a==='quick'){quick(v);return;}
  if(a==='build'){build(false);return;}
  if(a==='fresh'){build(true);return;}
  if(a==='clear'){clearSel();options();main();return;}
  if(a==='mode'){var had=P.slips.length>0||/players? match/.test(P.note);setMode(v===P.side?'ALL':v);refresh(had);return;}
  if(a==='side'){
    var had2=P.slips.length>0||/players? match/.test(P.note),it2=D[s].items.filter(function(i){return i.key===k;})[0],cur=sel[s+'|'+k]||{};
    if(cur[v]&&!cur[v==='OVER'?'UNDER':'OVER']){delete sel[s+'|'+k];P.side='ALL';}else{if(P.side!==v)setMode(v);select(s,it2,v);}
    refresh(had2);
    return;
  }
  if(a==='cat'){var it=D[s].items.filter(function(i){return i.key===k;})[0],had3=P.slips.length>0;if(picked(s,k)){delete sel[s+'|'+k];P.side='ALL';refresh(had3);}else{select(s,it,'ALL');options();main();}return;}
  if(a==='bulk'){loaded().forEach(function(sp){D[sp].items.filter(function(i){return i.tab===P.tab;}).forEach(function(i){if(!v)delete sel[sp+'|'+i.key];else select(sp,i,v);});});options();main();return;}
  if(a==='add'){
    var x=shown[Number(v)];if(!x)return;
    var t=P.slips[P.slips.length-1];if(!t){P.slips=[[]];t=P.slips[0];}
    if(P.slips.some(function(q){return q.some(function(l){return pid(l)===pid(x);});}))return;
    if(t.length>=15){P.note='A ticket holds up to 15 legs.';slip();return;}
    t.push(x);P.note='';slip();list();return;
  }
  if(a==='why'){var from=b.getAttribute('data-from')==='list';var leg=from?shown[Number(v)]:P.slips[at(v)[0]][at(v)[1]];if(leg)why(leg);return;}
  if(a==='track'){window.mptAddBuilt(v==='all'?P.slips:[P.slips[Number(v)]],'category','Parlay Lab');return;}
  if(a==='copy'){
    var tk=P.slips[Number(v)],text=tk.map(function(x){return x.sport+' '+x.player+' '+x.side+' '+x.line+' '+x.category+' ('+fmt(x.odds)+' '+x.book+')';}).join('\n')+'\nCombined '+amer(tdec(tk));
    navigator.clipboard.writeText(text).then(function(){b.textContent='Copied';},function(){b.textContent='Copy failed';});return;
  }
  var pos=at(v),ticket=P.slips[pos[0]],x2=ticket&&ticket[pos[1]];if(!x2)return;
  if(a==='lock'){if(P.locked[pid(x2)])delete P.locked[pid(x2)];else P.locked[pid(x2)]=1;slip();return;}
  if(a==='remove'){delete P.locked[pid(x2)];ticket.splice(pos[1],1);if(!ticket.length)P.slips.splice(pos[0],1);P.note='';slip();list();return;}
  if(a==='swap'){
    var used={};P.slips.forEach(function(t){t.forEach(function(x){used[pid(x)]=1;});});
    var others=ticket.filter(function(x,n){return n!==pos[1];}),lists=ranked(),pool=lists[x2.sport]||[];
    if(!pool.length)pool=D[x2.sport].plays.filter(passes).sort(order);
    var start=pool.findIndex(function(x){return pid(x)===pid(x2);}),done=false;
    for(var n=1;n<=pool.length;n++){var nx=pool[(Math.max(start,-1)+n)%pool.length];if(!used[pid(nx)]&&fits(nx,others)){delete P.locked[pid(x2)];ticket[pos[1]]=nx;done=true;break;}}
    P.note=done?'':'No other '+x2.sport+' play fits this spot.';slip();
  }
});
document.addEventListener('change',function(e){
  var t=e.target,o=t.getAttribute('data-o'),c=t.getAttribute('data-c'),g=t.getAttribute('data-g');
  if(g){if(t.checked)delete P.off[g];else P.off[g]=1;options();main();return;}
  if(c){P.custom[c]=Number(t.value);return;}
  if(!o)return;
  var v=t.value;
  P[o]=o==='legs'||o==='tickets'||o==='prob'||o==='perTeam'?Number(v):o==='oneGame'?v==='true':v;
  options();main();
});
reload();
})();
</script>
""" + r"""
<style>
#mptOv,#mptAsk{position:fixed;inset:0;background:rgba(0,0,0,.85);z-index:10150;overflow:auto;display:none;color:#ffffff;font-family:inherit;-webkit-overflow-scrolling:touch}
#mptAsk{z-index:100600}
.mpt-box{max-width:1100px;margin:14px auto;background:#111111;border:2px solid #c29530;border-radius:14px;padding:16px;box-sizing:border-box}
#mptAsk .mpt-box{max-width:520px}
.mpt-box *{box-sizing:border-box}
.mpt-top{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.mpt-title{font-size:1.5rem;font-weight:900;color:#ffffff}.mpt-title b{color:#c29530}
.mpt-btn{background:#1c1c1c;color:#ffffff;border:1px solid #c29530;border-radius:9px;padding:8px 14px;font-weight:800;cursor:pointer;font-size:.85rem;font-family:inherit}
.mpt-btn.gold{background:#c29530;color:#111111}
.mpt-tabs{display:flex;gap:8px;margin:14px 0;flex-wrap:wrap}
.mpt-row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;margin-bottom:12px}
.mpt-row label{font-size:.7rem;font-weight:800;display:flex;flex-direction:column;gap:4px;text-transform:uppercase}
.mpt-box input,.mpt-box select{background:#1c1c1c;color:#ffffff;border:1px solid #c29530;border-radius:8px;padding:7px 9px;font-family:inherit;color-scheme:dark}
.mpt-tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.mpt-tile{background:#1c1c1c;border:1px solid #c29530;border-radius:12px;padding:13px;min-width:0}
.mpt-tile .k{font-size:.68rem;font-weight:800;letter-spacing:.06em;text-transform:uppercase}
.mpt-tile .v{font-size:1.5rem;font-weight:900;margin:8px 0 4px;overflow-wrap:anywhere}
.mpt-tile .s{font-size:.75rem;color:#c29530;font-weight:700}
.mpt-up{color:#4ade80!important}.mpt-dn{color:#f87171!important}
.mpt-card{background:#1c1c1c;border:1px solid #c29530;border-radius:12px;padding:12px;margin-top:12px}
.mpt-card h4{margin:0 0 8px;color:#c29530;font-size:1rem}
.mpt-cal{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px}
.mpt-day{min-height:58px;border:1px solid #444444;border-radius:8px;padding:4px;font-size:.72rem;font-weight:800;cursor:pointer;overflow:hidden}
.mpt-day.has{border-color:#c29530}.mpt-day.sel{background:#2a2414}
.mpt-box table.mpt-perf{display:table!important;width:100%!important;border-collapse:collapse;font-size:.85rem}.mpt-perf th,.mpt-perf td{padding:9px 6px;text-align:right;font-weight:800;white-space:nowrap}.mpt-perf th:first-child,.mpt-perf td:first-child{text-align:left}
.mpt-bet{border:1px solid #c29530;border-radius:10px;padding:10px;margin-top:8px;background:#111111}
.mpt-bet .h{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;font-weight:800;font-size:.85rem}
.mpt-leg{font-size:.8rem;padding:4px 0;border-bottom:1px solid #333333}
.mpt-tag{border:1px solid currentColor;border-radius:6px;padding:1px 7px;font-size:.7rem}
.mpt-acts{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.mpt-acts .mpt-btn{padding:5px 9px;font-size:.74rem}
.mpt-add{display:inline-flex;align-items:center;gap:7px;background:#1c1c1c;color:#ffffff;border:1px solid #c29530;border-radius:999px;padding:5px 12px 5px 8px;margin:6px 6px 6px 0;font-weight:800;font-size:.76rem;cursor:pointer;font-family:inherit}
.mpt-add i{width:15px;height:15px;border-radius:50%;background:#c29530;color:#111111;font-style:normal;display:inline-flex;align-items:center;justify-content:center;font-size:.8rem;line-height:1}
.mpt-add.mpt-in{flex:0 0 auto;margin:0;white-space:nowrap}.mpt-add.mpt-line{float:none;align-self:flex-end;grid-column:1/-1;flex-basis:auto}
.mpt-host.mpt-host{display:flex;flex-wrap:wrap;align-items:center;gap:8px}.mpt-main{flex:1 1 230px;min-width:0;white-space:normal}
#fcBox tr.fc-open td,#fcBox tr.fc-open td *:not(button){white-space:normal}
@media (max-width:600px){.mpt-host.mpt-host{display:block}#fcBox .fc-tk{max-width:calc(100vw - 96px)}.mpt-host .mpt-add.mpt-in{margin-top:8px}}
.mpt-add.all{display:flex;width:max-content;max-width:100%;margin:8px 0;background:#c29530;color:#111111}.mpt-add.all i{background:#111111;color:#c29530}
#rrBox button.mpt-add{background:#1c1c1c;color:#ffffff;border:1px solid #c29530;border-radius:999px;padding:5px 12px 5px 8px;font-size:.76rem}
#rrBox button.mpt-add.all{display:inline-flex;background:#c29530;color:#111111;margin:4px 0;vertical-align:middle}
#rrBox .rr-day>.rr-date{display:inline-block;margin:8px 10px 4px 0;vertical-align:middle}
button.mpt-dot.mpt-dot{width:22px!important;height:22px!important;min-width:22px!important;border-radius:50%!important;background:#c29530!important;color:#111111!important;border:0!important;font-size:15px!important;font-weight:900!important;cursor:pointer;margin:0 7px 0 0!important;vertical-align:middle;padding:0!important;line-height:22px!important;text-align:center}
.mpt-sports{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:10px;margin:14px 0}
.mpt-sport{display:flex;flex-direction:column;align-items:flex-start;gap:5px;text-align:left;background:#1c1c1c;color:#ffffff;border:2px solid #444444;border-radius:12px;padding:13px;cursor:pointer;font-family:inherit;min-width:0}
.mpt-sport:hover,.mpt-sport.on{border-color:#c29530}.mpt-sport.on{background:#2a2414}
.mpt-sport .nm{font-family:'Playfair Display',serif;font-weight:900;font-size:1rem}
.mpt-sport .pl{font-size:1.45rem;font-weight:900}.mpt-sport .sm{font-size:.76rem;font-weight:700;color:#ffffff}
@media (max-width:560px){.mpt-sports{grid-template-columns:repeat(2,minmax(0,1fr))}.mpt-sports .mpt-sport:first-child{grid-column:1/-1}}
.mpt-bank{margin:0 0 14px}.mpt-bank .mpt-row{margin:10px 0 0}
.mpt-books{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
.mpt-book{display:flex;flex-direction:column;align-items:flex-start;gap:2px;background:#1c1c1c;color:#ffffff;border:2px solid #444444;border-radius:10px;padding:8px 13px;font-weight:900;font-size:.85rem;cursor:pointer;font-family:inherit}
.mpt-book small{font-size:.74rem;font-weight:800;color:#c29530}
.mpt-book:hover,.mpt-book.on{border-color:#c29530}.mpt-book.on{background:#2a2414}
.mpt-newbook{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:10px}
.mpt-newbook .mpt-btn{padding:6px 10px;font-size:.76rem}
.mpt-pick{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0 10px;max-height:44vh;overflow:auto}
.mpt-cell{display:flex;flex-direction:column;gap:5px;width:140px}
.mpt-cell .mpt-book{width:100%}.mpt-cell input{width:100%}
.mpt-box .mpt-cell label,.mpt-prices label{font-size:.68rem;font-weight:800;text-transform:uppercase;display:flex;flex-direction:column;gap:3px;margin:0;color:#ffffff}
.mpt-prices{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}.mpt-prices input{width:130px}
.mpt-box h4{text-transform:none;letter-spacing:0}
.mpt-head{position:sticky;top:0;z-index:5;background:#111111;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;padding:6px 0 10px;border-bottom:1px solid #c29530}
.mpt-headacts{display:flex;gap:8px;flex-wrap:wrap}
.mpt-box .mpt-big{padding:11px 18px;font-size:.95rem}
.mpt-box .mpt-btn:disabled{opacity:.6;cursor:wait}
.mpt-box .mpt-btn.mpt-del{border-color:#f87171;color:#f87171}
.mpt-status{margin:10px 0 0;font-size:.85rem;font-weight:700;color:#ffffff}
.mpt-box .mpt-tabs{display:flex;gap:4px;flex-wrap:wrap;border-bottom:1px solid #444444;margin:10px 0 14px}
.mpt-box .mpt-tab{background:transparent;color:#ffffff;border:0;border-bottom:3px solid transparent;border-radius:0;padding:10px 14px;font-weight:900;font-size:.92rem;cursor:pointer;font-family:inherit;margin:0}
.mpt-box .mpt-tab.on{border-bottom-color:#c29530;color:#c29530}
.mpt-tab i{font-style:normal;background:#c29530;color:#111111;border-radius:999px;padding:0 7px;font-size:.72rem;margin-left:4px}
.mpt-box .mpt-filters{background:#1c1c1c;border:1px solid #444444;border-radius:12px;padding:10px 12px}
.mpt-box .mpt-hero .mpt-tile .v{font-size:1.9rem}
.mpt-box .mpt-mini{margin-top:10px}.mpt-mini .mpt-tile{padding:10px 13px}.mpt-box .mpt-mini .mpt-tile .v{font-size:1.15rem;margin:4px 0 2px}
.mpt-box button.mpt-tap{display:block;width:100%;text-align:left;cursor:pointer;color:#ffffff;font-family:inherit}.mpt-tap span{display:block}
.mpt-sec{display:flex;justify-content:space-between;align-items:center;gap:8px;margin:18px 0 4px}.mpt-box .mpt-sec h4{margin:0;color:#c29530;font-size:1.05rem}
.mpt-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,430px),1fr));gap:10px;align-items:start}
.mpt-box .mpt-list .mpt-bet{margin:8px 0 0;border:1px solid #444444;border-left:5px solid #c29530;border-radius:12px;background:#1c1c1c;padding:12px;min-width:0}
.mpt-box .mpt-list .mpt-bet.win{border-left-color:#4ade80}.mpt-box .mpt-list .mpt-bet.loss{border-left-color:#f87171}
.mpt-list .mpt-bet .h{align-items:center;margin-bottom:4px}
.mpt-odds{color:#c29530;font-weight:900;margin-left:4px}.mpt-when{font-size:.76rem;font-weight:700}
.mpt-list .mpt-leg{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid #333333;font-size:.86rem}
.mpt-sp{font-size:.72rem;font-weight:700;color:#c29530;margin-left:4px}
.mpt-legr{text-align:right}.mpt-legr small{display:block;font-size:.72rem;margin-top:3px}
.mpt-badge{display:inline-block;border:1px solid #c29530;border-radius:999px;padding:2px 10px;font-size:.7rem;font-weight:900;text-transform:uppercase;margin-right:4px;white-space:nowrap}
.mpt-badge.win{background:#4ade80;border-color:#4ade80;color:#111111}.mpt-badge.loss{background:#f87171;border-color:#f87171;color:#111111}
.mpt-foot{display:flex;gap:16px;align-items:flex-end;flex-wrap:wrap;margin-top:10px}.mpt-foot div span{display:block;font-size:.66rem;font-weight:800;text-transform:uppercase}.mpt-foot div b{font-size:1.05rem}
.mpt-foot .mpt-btn{margin-left:auto;padding:6px 14px}
.mpt-src{font-size:.7rem;color:#c29530;font-weight:700;margin-top:8px}
.mpt-manage{border-top:1px dashed #c29530;margin-top:10px;padding-top:10px}.mpt-manage .mpt-row{margin-bottom:6px}
.mpt-chips{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 10px}
.mpt-box .mpt-grow{flex:1 1 220px}.mpt-grow input{width:100%}
.mpt-note{font-size:.78rem;font-weight:700;margin-top:8px}
.mpt-box .mpt-empty{text-align:center;padding:22px 12px}.mpt-empty .mpt-btn{margin-top:12px}
.mpt-box svg.mpt-svg{width:100%!important;height:190px!important;display:block;margin-top:6px}.mpt-box svg.mpt-bars{height:90px!important}
.mpt-dow{text-align:center;font-size:.68rem;font-weight:900;color:#c29530}
.mpt-box button.mpt-day{background:transparent;color:#ffffff;font-family:inherit;text-align:left;width:auto;margin:0}.mpt-box button.mpt-day.has{border-color:#c29530}.mpt-box button.mpt-day.sel{background:#2a2414}
.mpt-box button.mpt-day.won{background:#12261a}.mpt-box button.mpt-day.lost{background:#2a1414}
.mpt-form{border-width:2px}.mpt-legform{border-bottom:1px solid #444444;padding-bottom:12px}
@media (max-width:600px){.mpt-box .mpt-hero,.mpt-box .mpt-mini{grid-template-columns:repeat(2,minmax(0,1fr))}.mpt-box .mpt-hero .mpt-tile .v{font-size:1.35rem}.mpt-head{position:static}.mpt-box .mpt-big{padding:9px 12px;font-size:.84rem}.mpt-box .mpt-tab{padding:8px 9px;font-size:.82rem}}
.mpt-toast{position:fixed;left:50%;transform:translateX(-50%);bottom:22px;z-index:100700;background:#c29530;color:#111111;font-weight:900;padding:11px 18px;border-radius:10px;max-width:90vw}
</style>
<div id="mptOv" role="dialog" aria-modal="true" aria-label="Bet Tracker"><div class="mpt-box" id="mptBox"></div></div>
<div id="mptAsk" role="dialog" aria-modal="true" aria-label="Add to tracker"><div class="mpt-box mpa-pl-skip" id="mptAskBox"></div></div>
<script>
(function(){
var SPORT='';
var LAST=null,D=null,TAB='dash',FROM='',TO='',SPT='',BK='',GRP='day',MONTH='',DAY='',ASK=null,SHOWN=60;
function $(id){return document.getElementById(id);}
function esc(v){return String(v==null?'':v).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function money(v){var n=Number(v)||0;return (n<0?'-$':'$')+Math.abs(n).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});}
function sgn(v){return (v>0?'+':'')+money(v);}
function am(o){return o==null?'-':(o>0?'+':'')+o;}
function cl(v){return v>0?'mpt-up':v<0?'mpt-dn':'';}
function dec(o){return 1+(o>0?o/100:100/Math.abs(o));}
function amer(d){return d>=2?Math.round((d-1)*100):Math.round(-100/(d-1));}
function today(){var d=new Date();return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2);}
function api(path,body,extra){
  var q=new URLSearchParams(location.search),p=new URLSearchParams(extra||{}),h={};
  var t=q.get('token')||'';try{t=t||localStorage.getItem('__mpa_token')||'';}catch(x){}
  if(q.get('admin'))p.set('admin',q.get('admin'));
  if(t)h['Authorization']='Bearer '+t;
  var o={headers:h,cache:'no-store'};
  if(body!==undefined){o.method='POST';h['Content-Type']='application/json';o.body=JSON.stringify(body);}
  var s=p.toString();
  return fetch(path+(s?'?'+s:''),o).then(function(r){return r.json().catch(function(){return {};}).then(function(j){
    if(!r.ok)throw new Error(j.detail||'Something went wrong. Please try again.');return j;});});
}
function toast(msg){var t=document.createElement('div');t.className='mpt-toast';t.textContent=msg;document.body.appendChild(t);setTimeout(function(){t.remove();},3500);}
function load(){return api('/api/tracker').then(function(j){D=j;});}

/* ── bank ── */
var PCT={1:1.5,2:1,3:0.5,4:0.4,5:0.25},RISK={safe:0.5,standard:1,aggressive:2};
var KNOWN=['bet365','DraftKings','FanDuel','BetMGM','Caesars','theScore','bet99','BetRivers','Bally Bet'];
var ALIAS={williamhill:'Caesars',williamhillus:'Caesars',thescorebet:'theScore',espnbet:'theScore',bally:'Bally Bet',ballybet:'Bally Bet'};
function norm(v){return String(v||'').toLowerCase().replace(/[^a-z0-9\u00c0-\u024f]/g,'');}
function myBooks(){
  var seen={};
  Object.keys((D&&D.banks)||{}).forEach(function(k){seen[k]=1;});
  ((D&&D.slips)||[]).forEach(function(s){seen[s.book]=1;});
  return Object.keys(seen).sort(function(a,b){return (b==='bet365')-(a==='bet365')||a.localeCompare(b);});
}
function bookOf(name){
  var clean=String(name||'').replace(/\([^)]*\)/g,' ').trim().replace(/\bCA\s*-?\s*ON\b\s*$/i,'').replace(/[^a-zA-Z0-9\u00c0-\u024f .&+-]/g,'').replace(/\s+/g,' ').trim().slice(0,30).trim(),k=norm(clean);
  if(!k||/^(sportsbook|bookunavailable$|unknown$|na$)/.test(k))return 'Other';
  var hit=myBooks().concat(KNOWN).filter(function(b){return norm(b)===k;})[0];
  return hit||ALIAS[k]||clean;
}
function allBooks(){var m=myBooks();return m.concat(KNOWN.filter(function(k){return m.indexOf(k)<0;}));}
function betsAt(k){return ((D&&D.slips)||[]).filter(function(s){return s.book===k;});}
function inBook(s){return !BK||s.book===BK;}
function bankNow(book){
  var b=D&&D.banks&&D.banks[book];if(!b||!b.start)return null;
  var net=0,pend=0;
  (D.slips||[]).forEach(function(s){
    if(s.book!==book||s.date<b.from)return;
    if(s.result==='PENDING'||s.profit==null)pend+=s.stake;else net+=s.profit;
  });
  var moves=(b.moves||[]).filter(function(m){return m.date>=b.from;}),moved=moves.reduce(function(t,m){return t+Number(m.amount||0);},0);
  return {start:b.start,from:b.from,risk:b.risk||'standard',net:net,pending:pend,moves:moves,moved:moved,now:b.start+moved+net,free:b.start+moved+net-pend};
}
function pctFor(n,risk){return PCT[Math.min(5,Math.max(1,n))]*RISK[risk||'standard'];}
function recStake(n,book){
  var b=bankNow(book);if(!b||b.now<=0)return null;
  return Math.max(1,Math.round(b.now*pctFor(n,b.risk))/100);
}
function bankBooks(){return myBooks().filter(function(k){return bankNow(k);});}
function bankTotal(){
  var t={start:0,net:0,pending:0,moved:0,now:0,free:0};
  bankBooks().forEach(function(k){var b=bankNow(k);t.start+=b.start;t.net+=b.net;t.pending+=b.pending;t.moved+=b.moved;t.now+=b.now;t.free+=b.free;});
  return t;
}
function record(a){var r=stats(a);return r.w+'W - '+r.l+'L &middot; '+sgn(r.net);}
function bookBar(){
  var mine=myBooks(),left=KNOWN.filter(function(k){return mine.indexOf(k)<0;});
  return '<div class="mpt-books">'+[''].concat(mine).map(function(k){
    var b=k?bankNow(k):null,top=k?(b?'Bank '+money(b.now):'No bank yet'):(bankBooks().length?'Bank '+money(bankTotal().now):'Every book');
    return '<button type="button" class="mpt-book'+(BK===k?' on':'')+'" aria-pressed="'+(BK===k)+'" onclick="mptSet(\'book\',\''+esc(k)+'\')">'+(esc(k)||'All Books')+'<small>'+top+'</small><small>'+record(k?betsAt(k):(D.slips||[]))+'</small></button>';
  }).join('')+'</div>'
  +'<div class="mpt-newbook"><input type="text" id="mptNewBook" maxlength="30" aria-label="Sportsbook name" placeholder="Type any sportsbook name"><button type="button" class="mpt-btn gold" onclick="mptAddBook($(\'mptNewBook\').value)">+ Add book</button></div>'
  +(left.length?'<div class="mpt-newbook">'+left.map(function(k){return '<button type="button" class="mpt-btn" onclick="mptAddBook(\''+k+'\')">+ '+k+'</button>';}).join('')+'</div>':'');
}
function bankTiles(b){
  var base=b.start+b.moved>0?b.start+b.moved:b.start,inout=b.moved?' &middot; '+(b.moved>0?'added ':'took out ')+money(Math.abs(b.moved)):'';
  return '<div class="mpt-tiles">'
    +tile('Current bank',money(b.now),'Started with '+money(b.start)+inout,cl(b.net))
    +tile('Profit since start',sgn(b.net),(b.from?'Since '+esc(b.from)+' &middot; ':'')+(base?(b.net>0?'+':'')+(b.net/base*100).toFixed(1)+'%':''),cl(b.net))
    +tile('In play',money(b.pending),'Pending bets')
    +tile('Available',money(b.free),'Bank less pending')
    +'</div>';
}
function bankPanel(){
  var h='<div class="mpt-card mpt-bank"><h4>&#127974; '+(BK?esc(BK)+' Bank':'My Banks &middot; All Books')+'</h4>';
  if(!BK){
    var mine=myBooks(),banked=bankBooks();
    if(!mine.length)return h+'<div>Add each sportsbook you use above, then tap it to enter its starting bank.</div></div>';
    if(banked.length)h+=bankTiles(bankTotal());
    else h+='<div>Tap a book to enter its starting bank.</div>';
    h+='<div style="overflow-x:auto;margin-top:12px"><table class="mpt-perf"><tr><th>Sportsbook</th><th>W-L</th><th>Profit</th><th>ROI</th><th>Started</th><th>Current</th><th>In play</th><th>Bet per single</th></tr>';
    mine.forEach(function(k){var b=bankNow(k),r=recStake(1,k),t=stats(betsAt(k));
      h+='<tr><td><button type="button" class="mpt-btn" onclick="mptSet(\'book\',\''+esc(k)+'\')">'+esc(k)+'</button></td><td>'+t.w+'-'+t.l+'</td><td class="'+cl(t.net)+'">'+sgn(t.net)+'</td><td class="'+cl(t.net)+'">'+(t.risk?(t.net>0?'+':'')+(t.net/t.risk*100).toFixed(1)+'%':'-')+'</td><td>'+(b?money(b.start):'-')+'</td><td>'+(b?money(b.now):'-')+'</td><td>'+money(t.pending)+'</td><td>'+(r==null?'-':money(r))+'</td></tr>';});
    h+='</table></div>';
    var loose=(D.slips||[]).filter(function(s){return banked.indexOf(s.book)<0;}).length;
    if(banked.length&&loose)h+='<div style="color:#c29530;font-size:.78rem;font-weight:800;margin-top:8px">'+loose+' bet'+(loose===1?' is':'s are')+' at a book with no bank saved, so not in the bank totals.</div>';
    return h+'</div>';
  }
  var b=bankNow(BK);
  function inputs(start,from,risk,label){
    return '<div class="mpt-row"><label>Starting bank ($)<input type="number" min="1" step="1" id="mptBankStart" value="'+start+'" style="width:140px"></label>'
      +'<label>Start date<input type="date" id="mptBankFrom" value="'+from+'"></label>'
      +'<label>Bet size style<select id="mptBankRisk">'+['safe|Safe (half size)','standard|Standard','aggressive|Aggressive (double)'].map(function(o){var p=o.split('|');return '<option value="'+p[0]+'"'+(risk===p[0]?' selected':'')+'>'+p[1]+'</option>';}).join('')+'</select></label>'
      +'<button type="button" class="mpt-btn gold" onclick="mptBankSave()">'+label+'</button>'
      +(b?'<button type="button" class="mpt-btn" onclick="mptBankRemove()">Remove this bank</button>':'')
      +(betsAt(BK).length?'':'<button type="button" class="mpt-btn" onclick="mptBookRemove()">Remove this book</button>')+'</div>';
  }
  if(!b)return h+'<div>Enter your starting bank at '+esc(BK)+' to see its running balance and how much to bet on each ticket.</div>'+inputs('',D.today,'standard','Save bank')+'</div>';
  var moneyRow='<div class="mpt-row" style="margin-top:12px"><label>Money you put in or took out ($)<input type="number" min="0.01" step="0.01" id="mptBankMove" style="width:160px"></label>'
    +'<button type="button" class="mpt-btn gold" onclick="mptBankMove(1)">+ Add money</button><button type="button" class="mpt-btn" onclick="mptBankMove(-1)">Take money out</button></div>'
    +b.moves.slice().reverse().map(function(m){return '<div style="margin-top:6px">'+esc(m.date)+' &middot; '+(m.amount>0?'Added ':'Took out ')+money(Math.abs(m.amount))+' <button type="button" class="mpt-btn" onclick="mptBankUndo(\''+esc(m.id)+'\')">Undo</button></div>';}).join('');
  h+=bankTiles(b)+moneyRow+'<h4 style="margin-top:14px">Recommended bet size</h4><div style="overflow-x:auto"><table class="mpt-perf"><tr><th>Ticket</th><th>% of bank</th><th>Bet</th></tr>';
  [1,2,3,4,5].forEach(function(n){
    var s=recStake(n,BK);
    h+='<tr><td>'+(n===1?'Single':n+'-leg parlay'+(n===5?' or more':''))+'</td><td>'+(Math.round(pctFor(n,b.risk)*100)/100)+'%</td><td>'+(s==null?'-':money(s))+'</td></tr>';
  });
  return h+'</table></div>'+inputs(b.start,esc(b.from),b.risk,'Update bank')+'</div>';
}
var SPORTS=[['','All Sports','&#127942;'],['NHL','Hockey','&#127954;'],['NBA','Basketball','&#127936;'],['NFL','Football','&#127944;'],['MLB','Baseball','&#9918;']];
function sportCards(){
  var all=(D.slips||[]).filter(function(s){return inBook(s)&&(!FROM||s.date>=FROM)&&(!TO||s.date<=TO);});
  return '<div class="mpt-sports">'+SPORTS.map(function(p){
    var a=all.filter(function(s){return !p[0]||s.legs.some(function(l){return l.sport===p[0];});}),r=stats(a),n=r.w+r.l;
    return '<button type="button" class="mpt-sport'+(SPT===p[0]?' on':'')+'" aria-pressed="'+(SPT===p[0])+'" onclick="mptSet(\'sport\',\''+p[0]+'\')">'
      +'<span class="nm">'+p[2]+' '+p[1]+'</span><span class="pl '+cl(r.net)+'">'+sgn(r.net)+'</span>'
      +'<span class="sm">'+r.w+'W - '+r.l+'L'+(r.p?' - '+r.p+'P':'')+(n?' &middot; '+(r.w/n*100).toFixed(1)+'%':'')+'</span>'
      +'<span class="sm">ROI '+(r.risk?(r.net>0?'+':'')+(r.net/r.risk*100).toFixed(1)+'%':'-')+' &middot; '+a.length+' bet'+(a.length===1?'':'s')+(r.pe?' &middot; '+r.pe+' pending':'')+'</span></button>';
  }).join('')+'</div>';
}

/* ── tracker screen ── */
var ST='ALL',Q='',SORT='new',RANGE='all',OPEN='',EDIT='',FORM=null,CHECKED='',BUSY=false;
var PAGES=[['dash','Overview'],['hist','My Bets'],['cal','Calendar'],['bank','My Bank'],['rep','Reports']];
var MARKETS={NBA:['Points','Rebounds','Assists','3-Pointers','Pts+Reb+Ast','Pts+Reb','Pts+Ast','Reb+Ast','Blocks','Steals','Double Double'],
  NHL:['Shots on Goal','Points','Goals','Assists','Goalie Saves','Power Play Points','Plus/Minus'],
  NFL:['Pass Yds','Pass TDs','Completions','Pass Att','INT Thrown','Rush Yds','Rush Att','RB Total Yds','Rec Yds','Receptions','Anytime TD','Pass+Rush Yds','Longest Pass','Longest Rec','Longest Rush','Tackles+Ast','Solo Tackles','Tackle Assists','Sacks','Def INT','Kick Pts','FG Made'],
  MLB:['Hits','Total Bases','Runs','RBI','H+R+RBI','Home Runs','Batter Walks','Strikeouts','Pitcher Ks','Pitcher Outs','Hits Allowed','Earned Runs','Walks Allowed']};
function list(){return (D.slips||[]).filter(function(s){
  return inBook(s)&&(!FROM||s.date>=FROM)&&(!TO||s.date<=TO)&&(!SPT||s.legs.some(function(l){return l.sport===SPT;}));}).sort(function(x,y){return x.date<y.date?1:x.date>y.date?-1:0;});}
function open_(s){return s.result==='PENDING'||s.profit==null;}
function stats(a){
  var r={w:0,l:0,p:0,pe:0,net:0,risk:0,pending:0,today:0,units:0,odds:0,no:0,stake:0};
  a.forEach(function(s){
    r.stake+=s.stake;
    if(s.odds){r.odds+=dec(s.odds);r.no++;}
    if(s.result==='PENDING'||s.profit==null){r.pe++;r.pending+=s.stake;return;}
    if(s.result==='WIN')r.w++;else if(s.result==='LOSS')r.l++;else r.p++;
    r.net+=s.profit;if(s.result!=='PUSH'&&s.result!=='VOID')r.risk+=s.stake;
    if(s.date===D.today)r.today+=s.profit;
  });
  return r;
}
function tile(k,v,s,c){return '<div class="mpt-tile"><div class="k">'+k+'</div><div class="v '+(c||'')+'">'+v+'</div><div class="s">'+s+'</div></div>';}
function roi(r){return r.risk?(r.net>0?'+':'')+(r.net/r.risk*100).toFixed(1)+'%':'-';}
function rate(r){var n=r.w+r.l;return n?(r.w/n*100).toFixed(1)+'%':'-';}
function rec(r){return r.w+'-'+r.l+(r.p?'-'+r.p:'');}
function toWin(s){return s.odds?s.stake*(dec(s.odds)-1):null;}
function streak(a){
  var t='',n=0,done=a.filter(function(s){return !open_(s)&&(s.result==='WIN'||s.result==='LOSS');});
  for(var i=0;i<done.length;i++){if(!t)t=done[i].result;if(done[i].result!==t)break;n++;}
  return n?{n:n,win:t==='WIN'}:null;
}
function tiles(a){
  var r=stats(a),k=streak(a),b=BK?bankNow(BK):(bankBooks().length?bankTotal():null);
  var bank=b?tile(BK?esc(BK)+' bank':'My bank',money(b.now),'Available '+money(b.free),cl(b.net))
    :'<button type="button" class="mpt-tile mpt-tap" onclick="mptSet(\'tab\',\'bank\')"><span class="k">My bank</span><span class="v">Set up</span><span class="s">Tap to enter your starting bank</span></button>';
  return '<div class="mpt-tiles mpt-hero">'+bank
    +tile('Profit',sgn(r.net),'Today '+sgn(r.today),cl(r.net))
    +tile('ROI',roi(r),'On '+money(r.risk)+' settled',cl(r.net))
    +tile('Win rate',rate(r),rec(r)+' record')
    +'</div><div class="mpt-tiles mpt-mini">'
    +tile('Open bets',String(r.pe),money(r.pending)+' in play')
    +tile('Streak',k?(k.win?'W':'L')+k.n:'-',k?(k.win?'Wins':'Losses')+' in a row':'No results yet',k?(k.win?'mpt-up':'mpt-dn'):'')
    +tile('Units',(r.net>0?'+':'')+(r.net/(D.unit||1)).toFixed(1),'1 unit = '+money(D.unit),cl(r.net))
    +tile('Average odds',r.no?am(amer(r.odds/r.no)):'-',a.length?'Avg bet '+money(r.stake/a.length):'No bets yet')
    +'</div>';
}
function bucket(d){
  if(GRP==='month')return d.slice(0,7);
  if(GRP==='week'){var x=new Date(d+'T12:00:00');x.setDate(x.getDate()-((x.getDay()+6)%7));return x.getFullYear()+'-'+('0'+(x.getMonth()+1)).slice(-2)+'-'+('0'+x.getDate()).slice(-2);}
  return d;
}
function chart(a){
  var m={};a.forEach(function(s){if(!open_(s)){var k=bucket(s.date);m[k]=(m[k]||0)+s.profit;}});
  var keys=Object.keys(m).sort().slice(-60);
  var h='<div class="mpt-card"><div class="mpt-top"><h4>Profit over time</h4><select aria-label="Chart period" onchange="mptSet(\'grp\',this.value)">'
    +['day|Daily','week|Weekly','month|Monthly'].map(function(o){var p=o.split('|');return '<option value="'+p[0]+'"'+(GRP===p[0]?' selected':'')+'>'+p[1]+'</option>';}).join('')+'</select></div>';
  if(!keys.length)return h+'<div class="mpt-empty">Your chart starts after your first result.</div></div>';
  var run=[],t=0;keys.forEach(function(k){t+=m[k];run.push(t);});
  var W=1000,H=200,hi=Math.max.apply(null,run.concat([0])),lo=Math.min.apply(null,run.concat([0])),span=(hi-lo)||1,step=W/keys.length;
  function y(v){return 6+(hi-v)/span*(H-12);}
  var pts=run.map(function(v,i){return (i*step+step/2).toFixed(1)+','+y(v).toFixed(1);});
  h+='<div class="mpt-note">Running total <b class="'+cl(t)+'">'+sgn(t)+'</b></div><svg viewBox="0 0 '+W+' '+H+'" preserveAspectRatio="none" class="mpt-svg">'
    +'<line x1="0" x2="'+W+'" y1="'+y(0)+'" y2="'+y(0)+'" stroke="#c29530" stroke-width="1" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>'
    +'<polyline fill="none" stroke="#c29530" stroke-width="3" vector-effect="non-scaling-stroke" points="'+(pts.length>1?pts.join(' '):'0,'+y(0)+' '+pts[0])+'"/></svg>';
  var max=Math.max.apply(null,keys.map(function(k){return Math.abs(m[k]);}))||1,bw=Math.max(2,Math.min(40,step*.7));
  h+='<div class="mpt-note">Each '+GRP+': green won, red lost</div><svg viewBox="0 0 '+W+' 100" preserveAspectRatio="none" class="mpt-svg mpt-bars">';
  keys.forEach(function(k,i){var v=m[k],ph=Math.abs(v)/max*46;h+='<rect x="'+(i*step+(step-bw)/2)+'" y="'+(v>=0?50-ph:50)+'" width="'+bw+'" height="'+Math.max(1,ph)+'" fill="'+(v>=0?'#4ade80':'#f87171')+'"><title>'+k+': '+sgn(v)+'</title></rect>';});
  return h+'</svg><div class="mpt-top mpt-note"><span>'+keys[0]+'</span><span>'+keys[keys.length-1]+'</span></div></div>';
}
function badge(r){var t={WIN:'Won',LOSS:'Lost',PUSH:'Push',VOID:'Void',PENDING:'Open'}[r]||r;return '<span class="mpt-badge '+String(r).toLowerCase()+'">'+t+'</span>';}
function tag(r){return '<span class="mpt-tag '+(r==='WIN'?'mpt-up':r==='LOSS'?'mpt-dn':'')+'">'+r+'</span>';}
function legText(l){return [l.side,l.line==null?'':l.line,l.market].join(' ').replace(/\s+/g,' ').trim();}
function bet(s){
  var pend=open_(s),w=toWin(s),shown=OPEN===s.id;
  var h='<div class="mpt-bet '+String(s.result).toLowerCase()+'"><div class="h"><span>'+badge(s.result)+' <b>'+(s.legs.length>1?s.legs.length+'-leg parlay':'Single')+'</b> <span class="mpt-odds">'+am(s.odds)+'</span></span><span class="mpt-when">'+esc(s.date)+' &middot; '+esc(s.book)+'</span></div>'
    +s.legs.map(function(l){return '<div class="mpt-leg"><div>'+(window.mpaPlBtn?window.mpaPlBtn(l):'<b>'+esc(l.name)+'</b>')+' <span class="mpt-sp">'+esc(l.sport)+(l.team?' &middot; '+esc(l.team)+(l.opp?' vs '+esc(l.opp):''):'')+'</span><div>'+esc(legText(l))+' &middot; '+am(l.odds)+'</div></div>'
      +(l.result&&l.result!=='PENDING'?'<div class="mpt-legr">'+badge(l.result)+(l.actual!=null?'<small>Actual '+l.actual+'</small>':'')+'</div>':'')+'</div>';}).join('')
    +'<div class="mpt-foot"><div><span>Bet</span><b>'+money(s.stake)+'</b></div>'
    +'<div><span>'+(pend?'To win':'Returned')+'</span><b>'+(pend?(w==null?'-':money(w)):money(Math.max(0,s.stake+s.profit)))+'</b></div>'
    +'<div><span>'+(pend?'Total payout':'Profit')+'</span><b class="'+(pend?'':cl(s.profit))+'">'+(pend?(w==null?'-':money(s.stake+w)):sgn(s.profit))+'</b></div>'
    +'<button type="button" class="mpt-btn" aria-expanded="'+shown+'" onclick="mptOpenBet(\''+s.id+'\')">'+(shown?'Done':'Edit')+'</button></div>'
    +(s.source?'<div class="mpt-src">'+esc(s.source)+'</div>':'');
  if(shown){
    h+='<div class="mpt-manage"><div class="mpt-row"><label>Bet ($)<input type="number" min="0.01" step="0.01" id="mptEditStake" value="'+s.stake+'" style="width:120px"></label>'
      +'<label>Odds you got<input type="text" inputmode="numeric" id="mptEditOdds" value="'+(s.odds==null?'':am(s.odds))+'" style="width:110px"></label>'
      +'<button type="button" class="mpt-btn gold" onclick="mptEdit(\''+s.id+'\')">Save changes</button>'
      +'<label>Sportsbook<select onchange="mptBook(\''+s.id+'\',this.value)">'+allBooks().map(function(k){return '<option'+(s.book===k?' selected':'')+'>'+esc(k)+'</option>';}).join('')+'</select></label></div>'
      +'<div class="mpt-acts">'+[['WIN','Mark won'],['LOSS','Mark lost'],['PUSH','Mark push']].map(function(r){return '<button type="button" class="mpt-btn" onclick="mptMark(\''+s.id+'\',\''+r[0]+'\')">'+r[1]+'</button>';}).join('')
      +(s.manual?'<button type="button" class="mpt-btn" onclick="mptMark(\''+s.id+'\',\'PENDING\')">Auto grade</button>':'')
      +'<button type="button" class="mpt-btn mpt-del" onclick="mptDel(\''+s.id+'\')">Delete bet</button></div></div>';
  }
  return h+'</div>';
}
function bets(a){
  if(!a.length)return '<div class="mpt-card mpt-empty"><b>No bets here yet.</b><div>Tap <b>Track Bet</b> on any pick, or add one yourself.</div><button type="button" class="mpt-btn gold" onclick="mptNew()">+ Add a bet</button></div>';
  return '<div class="mpt-list">'+a.slice(0,SHOWN).map(bet).join('')+'</div>'+(a.length>SHOWN?'<div class="mpt-acts"><button type="button" class="mpt-btn gold" onclick="mptMore()">Show more ('+(a.length-SHOWN)+')</button></div>':'');
}
function narrowed(a){
  var q=norm(Q);
  var r=a.filter(function(s){
    if(ST==='OPEN'&&!open_(s))return false;
    if(ST!=='ALL'&&ST!=='OPEN'&&(open_(s)||(ST==='PUSH'?s.result!=='PUSH'&&s.result!=='VOID':s.result!==ST)))return false;
    return !q||norm(s.legs.map(function(l){return [l.name,l.team,l.opp,l.market].join(' ');}).join(' ')+' '+s.book).indexOf(q)>=0;
  });
  if(SORT==='old')r.reverse();
  else if(SORT==='profit')r.sort(function(x,y){return (y.profit||0)-(x.profit||0);});
  else if(SORT==='stake')r.sort(function(x,y){return y.stake-x.stake;});
  return r;
}
function history(a){
  var n={ALL:a.length,OPEN:0,WIN:0,LOSS:0,PUSH:0};
  a.forEach(function(s){if(open_(s))n.OPEN++;else if(s.result==='WIN'||s.result==='LOSS')n[s.result]++;else n.PUSH++;});
  return '<div class="mpt-chips">'+[['ALL','All'],['OPEN','Open'],['WIN','Won'],['LOSS','Lost'],['PUSH','Push']].map(function(p){return '<button type="button" class="mpt-btn'+(ST===p[0]?' gold':'')+'" aria-pressed="'+(ST===p[0])+'" onclick="mptSet(\'st\',\''+p[0]+'\')">'+p[1]+' ('+n[p[0]]+')</button>';}).join('')+'</div>'
    +'<div class="mpt-row"><label class="mpt-grow">Search<input type="search" value="'+esc(Q)+'" placeholder="Player, team, market or sportsbook" oninput="mptFind(this.value)"></label>'
    +'<label>Sort<select onchange="mptSet(\'sort\',this.value)">'+[['new','Newest first'],['old','Oldest first'],['profit','Biggest win first'],['stake','Biggest bet first']].map(function(o){return '<option value="'+o[0]+'"'+(SORT===o[0]?' selected':'')+'>'+o[1]+'</option>';}).join('')+'</select></label></div>'
    +'<div id="mptFound">'+bets(narrowed(a))+'</div>';
}
function calendar(a){
  if(!MONTH)MONTH=D.today.slice(0,7);
  var y=+MONTH.slice(0,4),mo=+MONTH.slice(5,7),days=new Date(y,mo,0).getDate(),lead=new Date(y,mo-1,1).getDay(),m={},n={},total=0;
  a.forEach(function(s){if(s.date.slice(0,7)!==MONTH)return;n[s.date]=(n[s.date]||0)+1;if(!open_(s)){m[s.date]=(m[s.date]||0)+s.profit;total+=s.profit;}});
  var h='<div class="mpt-card"><div class="mpt-top"><button type="button" class="mpt-btn" onclick="mptMonth(-1)">&#8249; Previous</button><b>'+new Date(y,mo-1,1).toLocaleString('en-US',{month:'long',year:'numeric'})+' <span class="'+cl(total)+'">'+sgn(total)+'</span></b><button type="button" class="mpt-btn" onclick="mptMonth(1)">Next &#8250;</button></div><div class="mpt-cal" style="margin-top:10px">'
    +['Sun','Mon','Tue','Wed','Thu','Fri','Sat'].map(function(d){return '<div class="mpt-dow">'+d+'</div>';}).join('');
  for(var i=0;i<lead;i++)h+='<div></div>';
  for(var d=1;d<=days;d++){var k=MONTH+'-'+('0'+d).slice(-2);
    h+='<button type="button" class="mpt-day'+(n[k]?' has':'')+(DAY===k?' sel':'')+(m[k]>0?' won':m[k]<0?' lost':'')+'" onclick="mptSet(\'day\',\''+k+'\')">'+d+(m[k]!=null?'<div class="'+cl(m[k])+'">'+(m[k]>0?'+':'')+Math.round(m[k])+'</div>':'')+(n[k]?'<div>'+n[k]+' bet'+(n[k]>1?'s':'')+'</div>':'')+'</button>';}
  h+='</div><div class="mpt-note">Tap a day to see its bets.</div></div>';
  if(DAY&&DAY.slice(0,7)===MONTH)h+=bets(a.filter(function(s){return s.date===DAY;}));
  return h;
}
function groups(a,keys){
  var g={};a.forEach(function(s){keys(s).forEach(function(k){(g[k]=g[k]||[]).push(s);});});
  return Object.keys(g).map(function(k){var r=stats(g[k]);r.name=k;r.n=g[k].length;return r;}).sort(function(x,y){return y.net-x.net;});
}
function table(title,head,rows){
  if(!rows.length)return '';
  return '<div class="mpt-card"><h4>'+title+'</h4><div style="overflow-x:auto"><table class="mpt-perf"><tr><th>'+head+'</th><th>Bets</th><th>W-L</th><th>Win %</th><th>Profit</th><th>ROI</th></tr>'
    +rows.map(function(r){return '<tr><td>'+esc(r.name)+'</td><td>'+r.n+'</td><td>'+rec(r)+'</td><td>'+rate(r)+'</td><td class="'+cl(r.net)+'">'+sgn(r.net)+'</td><td class="'+cl(r.net)+'">'+roi(r)+'</td></tr>';}).join('')+'</table></div></div>';
}
function analytics(a){
  var done=a.filter(function(s){return !open_(s);}).reverse(),w=0,l=0,bw=0,bl=0,best=null,worst=null;
  done.forEach(function(s){
    if(s.result==='WIN'){w++;l=0;bw=Math.max(bw,w);}else if(s.result==='LOSS'){l++;w=0;bl=Math.max(bl,l);}
    if(!best||s.profit>best.profit)best=s;if(!worst||s.profit<worst.profit)worst=s;
  });
  if(!a.length)return bets(a);
  var names={NBA:'Basketball',NFL:'Football',NHL:'Hockey',MLB:'Baseball'};
  function uniq(x){return x.filter(function(v,i){return x.indexOf(v)===i;});}
  var who=function(s){return s?s.date+' &middot; '+esc(s.legs.map(function(x){return x.name;}).join(', ')).slice(0,60):'No results yet';};
  return '<div class="mpt-acts" style="margin-bottom:4px"><button type="button" class="mpt-btn gold" onclick="mptExport()">&#11015; Download my bets (spreadsheet)</button></div>'
    +'<div class="mpt-tiles">'
    +tile('Best win streak',bw,'Wins in a row','mpt-up')
    +tile('Worst loss streak',bl,'Losses in a row','mpt-dn')
    +tile('Biggest win',best&&best.profit>0?sgn(best.profit):'-',who(best&&best.profit>0?best:null),'mpt-up')
    +tile('Biggest loss',worst&&worst.profit<0?sgn(worst.profit):'-',who(worst&&worst.profit<0?worst:null),'mpt-dn')
    +'</div>'
    +table('By sport','Sport',groups(a,function(s){var k=uniq(s.legs.map(function(x){return x.sport;}));return [k.length>1?'Multi-sport':(names[k[0]]||k[0])];}))
    +table('By ticket size','Ticket',groups(a,function(s){return [s.legs.length>1?s.legs.length+'-leg parlay':'Single'];}))
    +table('By sportsbook','Sportsbook',groups(a,function(s){return [s.book];}))
    +table('By market (parlays count under each leg)','Market',groups(a,function(s){return uniq(s.legs.map(function(x){return x.market||'Other';}));}))
    +table('By side (parlays count under each leg)','Side',groups(a,function(s){return uniq(s.legs.map(function(x){return x.side||'Other';}));}));
}
function bankPage(){
  return bookBar()+'<div class="mpt-note" style="margin:10px 0">'+(BK?'Showing '+esc(BK)+'. Tap <b>All Books</b> to see every bank.':'Tap a sportsbook to add money, take money out, or change its bank.')+'</div>'+bankPanel()
    +'<div class="mpt-card"><h4>Unit size</h4><div class="mpt-row" style="margin:0"><label>My unit size ($)<input type="number" min="1" step="1" value="'+D.unit+'" style="width:130px" onchange="mptUnit(this.value)"></label><div class="mpt-note">Used to show your profit in units.</div></div></div>';
}
function filters(){
  var day=function(n){var d=new Date((D.today)+'T12:00:00');d.setDate(d.getDate()-n);return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2);};
  var opt=function(v,t,on){return '<option value="'+esc(v)+'"'+(on?' selected':'')+'>'+esc(t)+'</option>';};
  var h='<div class="mpt-row mpt-filters">';
  if(TAB!=='cal')h+='<label>Dates<select onchange="mptRange(this.value)">'+[['all','All time'],['today','Today'],['yday','Yesterday'],['7','Last 7 days'],['30','Last 30 days'],['month','This month'],['custom','Pick dates']].map(function(o){return opt(o[0],o[1],RANGE===o[0]);}).join('')+'</select></label>';
  if(TAB!=='cal'&&RANGE==='custom')h+='<label>From<input type="date" value="'+FROM+'" onchange="mptSet(\'from\',this.value)"></label><label>To<input type="date" value="'+TO+'" onchange="mptSet(\'to\',this.value)"></label>';
  h+='<label>Sport<select onchange="mptSet(\'sport\',this.value)">'+SPORTS.map(function(p){return opt(p[0],p[1],SPT===p[0]);}).join('')+'</select></label>'
    +'<label>Sportsbook<select onchange="mptSet(\'book\',this.value)">'+opt('','All books',!BK)+myBooks().map(function(k){return opt(k,k,BK===k);}).join('')+'</select></label>';
  if(SPT||BK||RANGE!=='all')h+='<button type="button" class="mpt-btn" onclick="mptReset()">Clear filters</button>';
  return h+'</div>';
}
function formHtml(){
  if(!FORM)return '';
  var opt=function(v,on){return '<option'+(on?' selected':'')+'>'+esc(v)+'</option>';};
  var h='<div class="mpt-card mpt-form"><div class="mpt-top"><h4>Add a bet</h4><button type="button" class="mpt-btn" onclick="mptNew(false)">Cancel</button></div>';
  FORM.legs.forEach(function(g,i){
    var f=function(k){return ' data-leg="'+i+'" data-k="'+k+'"';};
    h+='<div class="mpt-row mpt-legform"><label>Sport<select'+f('sport')+' onchange="mptFormSport()">'+['NBA','NHL','NFL','MLB'].map(function(v){return opt(v,g.sport===v);}).join('')+'</select></label>'
      +'<label class="mpt-grow">Player<input type="text"'+f('name')+' value="'+esc(g.name)+'" placeholder="Full name"></label>'
      +'<label>Team<input type="text" maxlength="4"'+f('team')+' value="'+esc(g.team)+'" placeholder="e.g. '+{NBA:'DEN',NHL:'TOR',NFL:'KC',MLB:'NYY'}[g.sport]+'" style="width:90px"></label>'
      +'<label>Market<select'+f('market')+'>'+MARKETS[g.sport].map(function(v){return opt(v,g.market===v);}).join('')+'</select></label>'
      +'<label>Pick<select'+f('side')+'>'+['OVER','UNDER'].map(function(v){return opt(v,g.side===v);}).join('')+'</select></label>'
      +'<label>Line<input type="number" step="0.5"'+f('line')+' value="'+esc(g.line)+'" style="width:90px"></label>'
      +(FORM.legs.length>1?'<label>Leg odds<input type="text" inputmode="numeric"'+f('odds')+' value="'+esc(g.odds)+'" placeholder="-110" style="width:90px"></label><button type="button" class="mpt-btn" onclick="mptLegDrop('+i+')">Remove leg</button>':'')+'</div>';
  });
  h+='<button type="button" class="mpt-btn" onclick="mptLegAdd()">+ Add another leg (parlay)</button>'
    +'<div class="mpt-row" style="margin-top:12px"><label>Game date<input type="date" data-b="date" value="'+FORM.date+'"></label>'
    +'<label>Sportsbook<input type="text" data-b="book" list="mptBookList" value="'+esc(FORM.book)+'" placeholder="Sportsbook name"><datalist id="mptBookList">'+allBooks().map(function(k){return '<option value="'+esc(k)+'">';}).join('')+'</datalist></label>'
    +'<label>'+(FORM.legs.length>1?'Parlay odds':'Odds')+'<input type="text" inputmode="numeric" data-b="odds" value="'+esc(FORM.odds)+'" placeholder="-110" style="width:110px"></label>'
    +'<label>Bet ($)<input type="number" min="0.01" step="0.01" data-b="stake" value="'+esc(FORM.stake)+'" style="width:110px"></label>'
    +'<button type="button" class="mpt-btn gold" onclick="mptFormSave()">Save bet</button></div>'
    +'<div class="mpt-note">If a bet you typed in does not grade itself, open it in My Bets and mark it won or lost.</div></div>';
  return h;
}
function readForm(){
  if(!FORM)return;
  Array.prototype.forEach.call($('mptBox').querySelectorAll('[data-leg]'),function(e){var g=FORM.legs[+e.getAttribute('data-leg')];if(g)g[e.getAttribute('data-k')]=e.value;});
  Array.prototype.forEach.call($('mptBox').querySelectorAll('[data-b]'),function(e){FORM[e.getAttribute('data-b')]=e.value;});
}
function blankLeg(sport){return {sport:sport,name:'',team:'',market:MARKETS[sport][0],side:'OVER',line:'',odds:''};}
function render(){
  var box=$('mptBox');
  var head='<div class="mpt-head"><div class="mpt-title">My Bet <b>Tracker</b></div><div class="mpt-headacts">'
    +(D?'<button type="button" class="mpt-btn gold mpt-big" onclick="mptGrade()"'+(BUSY?' disabled':'')+'>&#8635; '+(BUSY?'Checking...':'Get Results')+'</button><button type="button" class="mpt-btn mpt-big" onclick="mptNew()">+ Add bet</button>':'')
    +(typeof window.mptClose==='function'?'<button type="button" class="mpt-btn mpt-big" onclick="mptClose()">&#10005; Close</button>':'<a class="mpt-btn mpt-big" href="/dashboard">&#8592; Dashboard</a>')+'</div></div>';
  if(!D){box.innerHTML=head+'<div class="mpt-card">Loading your tracker...</div>';return;}
  var waiting=(D.slips||[]).filter(open_).length;
  var h=head+'<div class="mpt-status">'+(CHECKED||(waiting?waiting+' open bet'+(waiting===1?'':'s')+'. Tap <b>Get Results</b> to check '+(waiting===1?'it.':'them.'):'All your bets are settled.'))+'</div>'
    +'<div class="mpt-tabs" role="tablist">'+PAGES.map(function(p){return '<button type="button" role="tab" aria-selected="'+(TAB===p[0])+'" class="mpt-tab'+(TAB===p[0]?' on':'')+'" onclick="mptSet(\'tab\',\''+p[0]+'\')">'+p[1]+(p[0]==='hist'&&waiting?' <i>'+waiting+'</i>':'')+'</button>';}).join('')+'</div>'
    +formHtml();
  if(TAB==='bank')h+=bankPage();
  else{
    h+=filters();
    var a=list();
    if(TAB==='dash'){
      var op=a.filter(open_);
      h+=tiles(a)+(op.length?'<div class="mpt-sec"><h4>Open bets ('+op.length+')</h4><button type="button" class="mpt-btn" onclick="mptSeeOpen()">See all</button></div><div class="mpt-list">'+op.slice(0,4).map(bet).join('')+'</div>':'')
        +chart(a)+'<div class="mpt-sec"><h4>Results by sport</h4></div>'+sportCards()
        +'<div class="mpt-sec"><h4>Latest results</h4></div>'+bets(a.filter(function(s){return !open_(s);}).slice(0,5));
    }
    else if(TAB==='cal')h+=calendar(a);
    else if(TAB==='rep')h+=analytics(a);
    else h+=history(a);
  }
  box.innerHTML=h;
}
function fail(e){toast(e.message||'Something went wrong.');}
window.mptOpen=function(){$('mptOv').style.display='block';render();load().then(render).catch(function(e){$('mptBox').innerHTML='<div class="mpt-top"><div class="mpt-title">My Bet <b>Tracker</b></div><button type="button" class="mpt-btn" onclick="mptClose()">&#10005; Close</button></div><div class="mpt-card">'+esc(e.message)+'</div>';});};
window.mptClose=function(){$('mptOv').style.display='none';};
window.mptSet=function(k,v){readForm();if(k==='tab'){TAB=v;SHOWN=60;OPEN='';}else if(k==='from')FROM=v;else if(k==='to')TO=v;else if(k==='sport')SPT=v;else if(k==='book')BK=v;else if(k==='grp')GRP=v;else if(k==='day')DAY=v;else if(k==='st'){ST=v;SHOWN=60;}else if(k==='sort')SORT=v;render();};
window.mptFind=function(v){Q=v;var e=$('mptFound');if(e)e.innerHTML=bets(narrowed(list()));};
window.mptSeeOpen=function(){ST='OPEN';Q='';mptSet('tab','hist');};
window.mptRange=function(v){
  var t=D.today,back=function(n){var d=new Date(t+'T12:00:00');d.setDate(d.getDate()-n);return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2);};
  readForm();RANGE=v;
  if(v==='all'){FROM=TO='';}else if(v==='today'){FROM=TO=t;}else if(v==='yday'){FROM=TO=back(1);}else if(v==='7'){FROM=back(6);TO=t;}else if(v==='30'){FROM=back(29);TO=t;}else if(v==='month'){FROM=t.slice(0,8)+'01';TO=t;}
  render();
};
window.mptReset=function(){readForm();SPT=BK=FROM=TO='';RANGE='all';render();};
window.mptOpenBet=function(id){readForm();OPEN=OPEN===id?'':id;render();};
window.mptNew=function(on){
  if(on===false){FORM=null;render();return;}
  if(!FORM)FORM={legs:[blankLeg(SPT||(typeof SPORT==='string'&&MARKETS[SPORT]?SPORT:'NBA'))],date:D.today,book:BK||myBooks()[0]||'',odds:'',stake:''};
  render();var e=$('mptBox').querySelector('.mpt-form');if(e)e.scrollIntoView({block:'nearest'});
};
window.mptLegAdd=function(){readForm();if(FORM.legs.length<12)FORM.legs.push(blankLeg(FORM.legs[FORM.legs.length-1].sport));render();};
window.mptLegDrop=function(i){readForm();FORM.legs.splice(i,1);render();};
window.mptFormSport=function(){readForm();FORM.legs.forEach(function(g){if(MARKETS[g.sport].indexOf(g.market)<0)g.market=MARKETS[g.sport][0];});render();};
window.mptFormSave=function(){
  readForm();
  var odds=Number(String(FORM.odds).replace('+','')),stake=Number(FORM.stake),multi=FORM.legs.length>1;
  if(FORM.legs.some(function(g){return !norm(g.name)||g.line==='';})){toast('Fill in the player and line for each leg.');return;}
  if(!norm(FORM.book)){toast('Type the sportsbook name.');return;}
  if(!(Math.abs(odds)>=100)){toast('Enter the odds, like -110 or +150.');return;}
  if(!(stake>0)){toast('Enter how much you bet.');return;}
  var legs=FORM.legs.map(function(g){var o=multi?Number(String(g.odds).replace('+','')):odds;
    return {sport:g.sport,date:FORM.date,name:g.name.trim(),team:g.team.trim().toUpperCase(),market:g.market,side:g.side,line:Number(g.line),odds:Math.abs(o)>=100?o:null,book:FORM.book};});
  api('/api/tracker/add',{slips:[{legs:legs,stake:stake,odds:odds,book:FORM.book,source:'Added by hand'}]}).then(function(j){
    if(j.added){FORM=null;toast('Bet saved.');}else toast(j.duplicates?'You already have that bet at that sportsbook.':'That bet could not be saved. Check each box.');
    return load().then(render);}).catch(fail);
};
window.mptExport=function(){
  var cell=function(v){var s=String(v==null?'':v);if(/^[=+@\t]/.test(s)||/^-[^0-9]/.test(s))s="'"+s;return '"'+s.replace(/"/g,'""')+'"';};
  var rows=[['Date','Sportsbook','Type','Picks','Odds','Bet','Result','Profit','Source']].concat(list().map(function(s){
    return [s.date,s.book,s.legs.length>1?s.legs.length+'-leg parlay':'Single',s.legs.map(function(l){return l.name+' '+legText(l)+' ('+l.sport+')';}).join(' / '),s.odds,s.stake,s.result,open_(s)?'':s.profit,s.source||''];}));
  var url=URL.createObjectURL(new Blob([rows.map(function(r){return r.map(cell).join(',');}).join('\r\n')],{type:'text/csv'}));
  var e=document.createElement('a');e.href=url;e.download='my-bets-'+D.today+'.csv';document.body.appendChild(e);e.click();e.remove();setTimeout(function(){URL.revokeObjectURL(url);},2000);
};
window.mptMore=function(){SHOWN+=60;render();};
window.mptMonth=function(n){var d=new Date(+MONTH.slice(0,4),+MONTH.slice(5,7)-1+n,1);MONTH=d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2);DAY='';render();};
function change(body){return api('/api/tracker/update',body).then(load).then(render).catch(fail);}
window.mptUnit=function(v){change({unit:v});};
window.mptBankSave=function(){
  var v=Number($('mptBankStart').value);
  if(!(v>0)){toast('Enter your starting bank first.');return;}
  change({bank:{book:BK,start:v,from:$('mptBankFrom').value,risk:$('mptBankRisk').value}});
};
window.mptBankMove=function(dir){
  var v=Number($('mptBankMove').value);
  if(!(v>0)){toast('Type how much money first.');return;}
  change({bank:{book:BK,move:dir*v}});
};
window.mptBankUndo=function(id){if(confirm('Undo this money change?'))change({bank:{book:BK,unmove:id}});};
window.mptBankRemove=function(){if(confirm('Remove the '+BK+' bank? Your bets stay in the tracker.'))change({bank:{book:BK,clear:true}});};
window.mptBookRemove=function(){if(!confirm('Remove '+BK+' from your books?'))return;var k=BK;BK='';change({bank:{book:k,remove:true}});};
window.mptAddBook=function(v){
  if(!norm(v)){toast('Type a sportsbook name first.');return;}
  api('/api/tracker/update',{bank:{book:v,add:true}}).then(function(j){BK=j.book;return load().then(render);}).catch(fail);
};
window.mptBook=function(id,v){change({id:id,book:v});};
window.mptMark=function(id,r){change({id:id,result:r});};
window.mptDel=function(id){if(confirm('Delete this bet from your tracker?'))change({id:id,delete:true});};
window.mptEdit=function(id){
  var st=$('mptEditStake').value,od=String($('mptEditOdds').value).replace('+','').trim(),b={id:id,stake:st};
  if(!(Number(st)>0)){toast('Enter how much you bet.');return;}
  if(od!=='')b.odds=od;OPEN='';change(b);};
window.mptGrade=function(){
  if(BUSY)return;BUSY=true;readForm();render();
  api('/api/tracker/grade',{},{everywhere:1}).then(function(j){return load().then(function(){
    var left=(D.slips||[]).filter(open_).length;
    CHECKED='Results checked at '+new Date().toLocaleTimeString([], {hour:'numeric',minute:'2-digit'})+': <b>'+j.graded+'</b> bet'+(j.graded===1?'':'s')+' updated, <b>'+left+'</b> still open.'+(j.failed&&j.failed.length?' Could not check '+esc(j.failed.join(', '))+'.':'');
    BUSY=false;readForm();render();});}).catch(function(e){BUSY=false;render();fail(e);});
};

/* ── one-click adding ── */
function info(b){try{var i=JSON.parse(b.getAttribute('data-mpapl')||'{}');return (i.n&&i.s&&i.l!=null&&i.l!==''&&!i.auto)?i:null;}catch(x){return null;}}
function dayOf(b){
  var el=b.parentElement;
  for(var k=0;k<7&&el&&el!==document.body;k++){var m=/\d{4}-\d{2}-\d{2}/.exec((el.textContent||'').slice(0,300));if(m)return m[0];el=el.parentElement;}
  return today();
}
function legOf(b){var i=info(b);return {sport:SPORT,date:(i.r&&i.r!=='PENDING')?dayOf(b):today(),name:i.n,team:i.t,opp:i.o,market:i.m,side:i.s,line:i.l,odds:i.od,book:i.b,result:i.r,actual:i.a};}
function openAsk(tickets,source){
  tickets=tickets.filter(function(t){return t.length;});
  if(!tickets.length){toast('There are no picks to add here.');return;}
  ASK={tickets:tickets,source:source||'',mode:'ticket',books:null,stakes:{},prices:{},busy:false};
  $('mptAsk').style.display='block';
  $('mptAskBox').innerHTML='<div>Loading...</div><div class="mpt-acts"><button type="button" class="mpt-btn" onclick="mptAskClose()">Cancel</button></div>';
  load().then(function(){if(!ASK)return;ASK.books=startBooks();askRender();}).catch(function(e){$('mptAskBox').innerHTML='<div>'+esc(e.message)+'</div><div class="mpt-acts"><button type="button" class="mpt-btn" onclick="mptAskClose()">Close</button></div>';});
}
function pickBooks(){
  var out=[];
  ASK.tickets.forEach(function(t){t.forEach(function(l){var k=bookOf(l.book);if(k!=='Other'&&out.indexOf(k)<0)out.push(k);});});
  return out;
}
/* ticked to start with: what was ticked last time, else the book being viewed, else the pick's book */
function startBooks(){
  if(LAST&&LAST.length)return LAST.slice();
  if(BK)return [BK];
  var p=pickBooks();
  if(p.length===1)return p;
  return myBooks().length===1?myBooks():[];
}
function shownBooks(){
  var out=myBooks();
  pickBooks().concat(ASK.books,out.length?[]:KNOWN).forEach(function(k){if(out.indexOf(k)<0)out.push(k);});
  return out;
}
function tickets(){
  var out=[];
  ASK.tickets.forEach(function(t){
    if(ASK.mode==='single')t.forEach(function(l){out.push([l]);});else out.push(t);
  });
  return out.map(function(legs){
    var d=1,ok=true;legs.forEach(function(l){var o=Number(l.odds);if(!o||Math.abs(o)<100)ok=false;else d*=dec(o);});
    return {legs:legs,odds:ok?(legs.length===1?Number(legs[0].odds):amer(d)):null};
  });
}
/* a typed amount wins; otherwise that book's recommended size, otherwise the unit size */
function stakeFor(k,n){return ASK.stakes[k]!=null?ASK.stakes[k]:(recStake(n,k)||D.unit);}
/* the price typed for this book, otherwise the price on the pick */
function priceFor(k,t){var v=ASK.prices[t.i+'|'+k];return v==null?t.odds:Number(v);}
function priceBox(k,t,label){
  var v=ASK.prices[t.i+'|'+k];if(v==null)v=t.odds==null?'':am(t.odds);
  return '<label>'+label+'<input type="text" autocomplete="off" placeholder="-110" value="'+esc(v)+'" oninput="mptAskPrice('+t.i+',\''+esc(k)+'\',this.value)"></label>';
}
function goLabel(){
  var s=slips(),total=s.reduce(function(a,x){return a+x.stake;},0);
  return s.length?'Add '+s.length+' bet'+(s.length>1?'s':'')+' &middot; '+money(total)+' total':'Tick a sportsbook';
}
function slips(){
  var out=[];
  tickets().forEach(function(t,i){
    t.i=i;
    ASK.books.forEach(function(k){out.push({legs:t.legs,book:k,odds:priceFor(k,t),stake:stakeFor(k,t.legs.length),source:ASK.source});});
  });
  return out;
}
function askRender(){
  var t=tickets(),multi=ASK.tickets.some(function(x){return x.length>1;});
  t.forEach(function(x,i){x.i=i;});
  var shown=shownBooks(),rest=allBooks().filter(function(k){return shown.indexOf(k)<0;});
  var cells=shown.map(function(k,i){
    var on=ASK.books.indexOf(k)>=0,b=bankNow(k),h='<div class="mpt-cell"><button type="button" class="mpt-book'+(on?' on':'')+'" aria-pressed="'+on+'" onclick="mptAskBook(\''+esc(k)+'\')">'+(on?'&#10003; ':'')+esc(k)+'<small>'+(b?'Bank '+money(b.now):'No bank yet')+'</small></button>';
    if(on){
      var all=t.map(function(x){return stakeFor(k,x.legs.length);}),same=all.every(function(v){return v===all[0];});
      h+='<label>Amount $<input type="number" min="1" step="any" aria-label="Bet amount at '+esc(k)+'" placeholder="Auto" value="'+(same?all[0]:'')+'" oninput="mptAskStake(\''+esc(k)+'\',this.value)"></label>';
      if(t.length===1)h+=priceBox(k,t[0],'Odds');
    }
    return h+'</div>';
  }).join('');
  $('mptAskBox').innerHTML='<div class="mpt-top"><div class="mpt-title" style="font-size:1.15rem">Add to <b>Tracker</b></div><button type="button" class="mpt-btn" onclick="mptAskClose()">&#10005;</button></div>'
    +'<div style="font-size:.8rem;font-weight:800;margin-top:10px">Tick every sportsbook you bet this at. Change the amount or odds to match what each book gave you.</div>'
    +'<div class="mpt-pick">'+cells+'</div>'
    +'<div class="mpt-row">'+(rest.length?'<label>Another book<select onchange="mptAskBook(this.value)"><option value="">Choose...</option>'+rest.map(function(k){return '<option>'+esc(k)+'</option>';}).join('')+'</select></label>':'')
    +(multi?'<label>Add as<select onchange="mptAskSet(\'mode\',this.value)"><option value="ticket"'+(ASK.mode==='ticket'?' selected':'')+'>Parlay tickets</option><option value="single"'+(ASK.mode==='single'?' selected':'')+'>Separate singles</option></select></label>':'')+'</div>'
    +'<div style="max-height:32vh;overflow:auto">'+t.map(function(x){return '<div class="mpt-bet"><div class="h"><span>'+(x.legs.length>1?x.legs.length+'-leg parlay':'Single')+' &middot; '+esc(x.legs[0].date)+'</span><span>'+am(x.odds)+'</span></div>'
      +x.legs.map(function(l){return '<div class="mpt-leg"><b>'+esc(l.name)+'</b> '+esc([l.side,l.line==null?'':l.line,l.market].join(' ').trim())+(l.odds?' &middot; '+am(l.odds):'')+'</div>';}).join('')
        +(t.length>1&&ASK.books.length?'<div class="mpt-prices">'+ASK.books.map(function(k){return priceBox(k,x,esc(k)+' odds');}).join('')+'</div>':'')+'</div>';}).join('')+'</div>'
    
    +'<div class="mpt-acts" style="margin-top:12px"><button type="button" class="mpt-btn gold" id="mptAskGo" onclick="mptAskSave()">'+goLabel()+'</button><button type="button" class="mpt-btn" onclick="mptAskClose()">Cancel</button></div>';
}
window.mptAskClose=function(){ASK=null;$('mptAsk').style.display='none';};
window.mptAskSet=function(k,v){if(!ASK)return;ASK.mode=v;ASK.prices={};askRender();};
window.mptAskPrice=function(i,k,v){if(!ASK)return;if(v.trim()==='')delete ASK.prices[i+'|'+k];else ASK.prices[i+'|'+k]=v.trim();};
window.mptAskBook=function(k){if(!ASK||!k)return;var i=ASK.books.indexOf(k);if(i<0)ASK.books.push(k);else ASK.books.splice(i,1);askRender();};
window.mptAskStake=function(k,v){if(!ASK)return;if(v==='')delete ASK.stakes[k];else ASK.stakes[k]=Math.max(0,Number(v)||0);$('mptAskGo').innerHTML=goLabel();};
window.mptAskSave=function(){
  if(!ASK||ASK.busy||!ASK.books)return;var s=slips();
  if(!s.length){toast('Tick a sportsbook first.');return;}
  if(!s.every(function(x){return x.stake>0;})){toast('Enter an amount first.');return;}
  for(var k in ASK.prices)if(!(Math.abs(Number(ASK.prices[k]))>=100)){toast('Odds must look like -110 or +150.');return;}
  ASK.busy=true;var ticked=ASK.books.slice();
  api('/api/tracker/add',{slips:s}).then(function(j){LAST=ticked;mptAskClose();toast(j.added+' added to your tracker'+(j.duplicates?'. '+j.duplicates+' already there':''));}).catch(function(e){if(ASK)ASK.busy=false;fail(e);});
};

/* the Track Bet button on pick cards */
window.mptDay=function(v){
  v=String(v||'');var d=v.indexOf('T')>0?new Date(v):null;
  if(d&&!isNaN(d))return d.toLocaleDateString('en-CA',{timeZone:'America/New_York'});
  var m=/^\d{4}-\d{2}-\d{2}/.exec(v);return m?m[0]:today();
};
function legFrom(l){return {sport:l.sport||SPORT,date:window.mptDay(l.date),name:l.name,team:l.team,opp:l.opp,market:l.market,side:l.side,line:l.line,odds:l.odds,book:l.book,key:l.key};}
window.mptTrack=function(l,source){openAsk([[legFrom(l)]],source||'');};
window.mptTrackTicket=function(legs,source){openAsk([legs.map(legFrom)],source||'');};

/* the parlay builders */
function pickedDay(o){
  var r=o.raw||{},c=o.coachDetail||r.coachDetail||{},list=[o,r,r.detail||o.detail||{},c,c.source||{},o.source||{},o.src||{}];
  for(var i=0;i<list.length;i++){var x=list[i],v=x.slate_date||x.game_date||x.game_start||x.date;if(v)return window.mptDay(v);}
  var el=$('datePicker')||$('date-picker');return window.mptDay(el&&el.value);
}
function built(legs,field){
  return (legs||[]).map(function(o){return {sport:o.sport||SPORT,date:pickedDay(o),name:o.player||o.name,team:o.team,opp:o.opp||o.opponent,
    market:o[field],side:o.side||o.dir,line:o.line,odds:o.odds,book:o.book,key:o.key};});
}
window.mptAddBuilt=function(tickets,field,source){openAsk(tickets.map(function(t){return built(t,field);}),source||'Parlay Builder');};
window.mptAddAuto=function(){window.mptAddBuilt([SPORT==='NHL'?window.__NHL_CURRENT_PARLAY__:window._nflParlayLegs],'market','Auto Parlay');};
window.mptAddCoach=function(){window.mptAddBuilt([window.__NHL_FRANK_PARLAY_LEGS__],'market','Coach Parlay');};
var MLBKEY={'Pitcher Strikeouts':'strikeOuts','Batter Strikeouts':'bat_strikeOuts','RBIs':'rbi'};
window.mptAddPerfect=function(){
  var legs=SPORT==='MLB'?window.__mlbPerfectParlayLegs:__nflPerfectParlayLegs;
  if(SPORT==='MLB')legs=(legs||[]).map(function(p){return Object.assign({},p,{key:p.stat_key||MLBKEY[p.market]||''});});
  window.mptAddBuilt([legs],'market','Perfect Parlay');
};

/* put the add buttons on every ticket that shows full picks */
var SKIP='#mptOv,#mptAsk,#mpaPlOv,#nflLadOv,#nhlLadOv,#ladderOverlay';
function ticketOf(b){
  var tr=b.closest('tr');
  if(tr&&!tr.classList.contains('fc-open')&&!tr.classList.contains('rr-open'))return tr.closest('table');
  var row=b.parentElement,t=row?row.parentElement:null;
  return t&&t.classList.contains('mpt-main')?t.parentElement:t;
}
function legsIn(t){return Array.prototype.filter.call(t.querySelectorAll('.mpa-pl-btn[data-mpapl]'),function(b){return info(b)&&ticketOf(b)===t;}).map(legOf);}
function sourceOf(t){
  var el=t;
  for(var k=0;k<7&&el&&el!==document.body;k++){
    var h=el.querySelector('h2,h3,h4,h5,[class*="title"]');
    if(h&&!h.contains(t)){var s=h.textContent.replace(/\s+/g,' ').trim();if(s.length>2&&s.length<110)return s;}
    el=el.parentElement;
  }
  return '';
}
function button(label,cls,fn){var b=document.createElement('button');b.type='button';b.className='mpt-add mpa-pl-skip '+cls;b.innerHTML='<i>+</i>'+label;b.onclick=function(ev){ev.preventDefault();ev.stopPropagation();fn();};return b;}
function decorate(){
  var found=[];
  document.querySelectorAll('.mpa-pl-btn[data-mpapl]').forEach(function(b){
    if(b.closest(SKIP)||!info(b))return;var t=ticketOf(b);if(t&&found.indexOf(t)<0)found.push(t);
  });
  found.forEach(function(t){
    var table=t.tagName==='TABLE'||t.tagName==='TBODY';
    if(table){var prev=t.previousElementSibling;if(prev&&prev.classList.contains('mpt-in'))return;}
    else if(t.querySelector(':scope > .mpt-in'))return;
    var n=legsIn(t).length;if(!n)return;
    var b=button(n>1?'Add ticket ('+n+')':'Add this pick','mpt-in',function(){openAsk([legsIn(t)],sourceOf(t));});
    if(table){t.parentNode.insertBefore(b,t);return;}
    var shape=getComputedStyle(t).display;
    if(shape.indexOf('flex')>=0||shape.indexOf('grid')>=0){b.classList.add('mpt-line');t.appendChild(b);}
    else{
      var main=document.createElement('div');main.className='mpt-main';
      while(t.firstChild)main.appendChild(t.firstChild);
      t.classList.add('mpt-host');t.appendChild(main);t.appendChild(b);
    }
  });
  // "Add all" for a group of tickets shown together
  var groups=[];
  found.forEach(function(t){
    var box=t.parentElement;if(!box)return;var sec=box.classList.contains('fc-tk')?box.parentElement:box.parentElement;
    if(found.filter(function(x){return x.parentElement===box;}).length>1)sec=box;
    if(!sec)return;var g=groups.filter(function(x){return x.sec===sec;})[0];if(!g){g={sec:sec,items:[]};groups.push(g);}g.items.push(t);
  });
  groups.forEach(function(g){
    if(g.items.length<2||g.sec.closest('#cshOv'))return;   // Hit Finder lists too many to add at once
    var have=null;Array.prototype.forEach.call(g.sec.children,function(c){if(c.classList.contains('all'))have=c;});
    if(have&&have.getAttribute('data-n')===String(g.items.length))return;
    if(have)have.remove();
    var items=g.items.slice(),btn=button('Add all '+items.length+' tickets','all',function(){openAsk(items.map(legsIn),sourceOf(items[0]));});
    btn.setAttribute('data-n',items.length);
    var date=g.sec.querySelector(':scope > .rr-date');
    if(date){btn.innerHTML='<i>+</i>Add all '+items.reduce(function(s,t){return s+legsIn(t).length;},0);g.sec.insertBefore(btn,date.nextSibling);return;}
    g.sec.insertBefore(btn,g.sec.firstChild);
  });
}
/* a dot on ROI list rows that have picks today */
window.mptAddRow=function(key,size,start,name){
  var p={key:key,size:size,start:start};
  api('/api/full-category-roi/today',undefined,p).then(function(j){
    openAsk((j.tickets||[]).map(function(t){return t.legs.map(function(l){return {sport:SPORT,date:j.date,name:l.name,team:l.team,opp:l.opp,market:l.market,side:l.side,line:l.line,odds:l.odds,book:l.book,result:l.result};});}),name);
  }).catch(fail);
};
document.addEventListener('click',function(ev){
  var d=ev.target&&ev.target.closest?ev.target.closest('.mpt-dot'):null;if(!d)return;
  ev.preventDefault();ev.stopPropagation();
  mptAddRow(d.getAttribute('data-k'),d.getAttribute('data-n'),d.getAttribute('data-s'),d.getAttribute('data-name'));
},true);
/* menu entry */
function menu(){
  if(document.querySelector('.mpt-menu'))return;
  var item=document.querySelector('[role="menuitem"]');if(!item)return;
  var b=document.createElement('button');b.type='button';b.setAttribute('role','menuitem');b.className=item.className+' mpt-menu';
  b.style.cssText=item.style.cssText;b.style.setProperty('--c','#c29530');b.innerHTML='&#128200; Bet Tracker';b.onclick=function(){mptOpen();};
  var head=document.querySelector('[class*="-menu-head"].tools');
  if(head)head.parentNode.insertBefore(b,head.nextSibling);else item.parentNode.appendChild(b);
}
var timer=0;
function tick(){timer=0;try{menu();decorate();}catch(x){console.error('tracker',x);}}
new MutationObserver(function(){if(!timer)timer=requestAnimationFrame(tick);}).observe(document.body,{childList:true,subtree:true});
tick();
})();
</script>
"""

# ── Routes ─────────────────────────────────────────────────────────────────────

import re

# ── Charcoal & Gold theme ────────────────────────────────────────────────
# One pass over the finished page so menus, records and pop-ups all match.
_TH_COL = re.compile(r"(?<![&\x00\w#])(?:#[0-9a-fA-F]{8}|#[0-9a-fA-F]{6}|#[0-9a-fA-F]{3})(?![\w-])|rgba?\(\s*\d+\s*,\s*\d+\s*,\s*\d+\s*(?:,\s*[\d.]+\s*)?\)")
_TH_DECL = re.compile(r"(?<![\w-])(background(?:-color|-image)?|border(?:-[a-z]+)*|color|outline(?:-color)?|--[\w-]+)(\s*:\s*)([^;{}\"'<>\n]*)")
_TH_EXACT = {"201c16": "#1b1b1d", "2c261d": "#27272a", "17140f": "#121213", "3d3426": "#36363b",
             "4a3f2e": "#43434a", "d99a2b": "#d4a53a",
             "065f46": "#36363b", "047857": "#36363b", "0d9488": "#36363b", "b45309": "#36363b", "c2410c": "#36363b", "be185d": "#36363b"}
_TH_GOLD = "212,165,58"


def _th_parse(c):
    if c[0] == "#":
        h = c[1:]
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
        a = int(h[6:8], 16) / 255 if len(h) == 8 else 1.0
    else:
        v = [float(x) for x in re.findall(r"[\d.]+", c)]
        r, g, b = v[:3]
        a = v[3] if len(v) > 3 else 1.0
    mx, mn = max(r, g, b), min(r, g, b)
    d, light = mx - mn, (mx + mn) / 510
    hue = sat = 0.0
    if d:
        hue = (((g - b) / d) % 6 if mx == r else (b - r) / d + 2 if mx == g else (r - g) / d + 4) * 60
        sat = d / (255 - abs(mx + mn - 255))
    return r, g, b, a, hue, sat, light


def _th_out(value, a):
    if a >= 1:
        return "\x00" + value
    r, g, b = (int(value[i:i + 2], 16) for i in (1, 3, 5))
    return "\x00rgba(%d,%d,%d,%g)" % (r, g, b, a)


def _th_map(c, role, selected=False, filled=False):
    r, g, b, a, hue, sat, light = _th_parse(c)
    if a == 0:
        return c
    brown = "%02x%02x%02x" % (int(r), int(g), int(b))
    if brown in ("b5804a", "1583b0", "d9691a", "1b6b4a"):
        return c
    if brown in _TH_EXACT:
        return _th_out(_TH_EXACT[brown], a)
    cool = 185 <= hue <= 345 and sat >= .2 and light <= .95 and not (hue > 320 and sat > .6 and light > .3)
    orange = 14 <= hue <= 50 and sat > .75 and .38 < light < .68
    if role == "background":
        if a < .5:
            return "\x00rgba(%s,%g)" % (_TH_GOLD, a) if (cool or orange) else c
        if orange:
            return _th_out("#36363b" if selected else "#d4a53a", a)
        if cool:
            return _th_out("#121213" if light < .075 else "#27272a" if light < .35 else "#36363b", a)
        warm_dark = 20 <= hue <= 50 and sat >= .15 and light < .2
        if light < .36 and (sat < .2 or warm_dark):
            if light < .055:
                return c
            return _th_out("#121213" if light < .075 else "#1b1b1d" if light < .14 else "#27272a", a)
        return c
    if role == "border":
        if orange:
            return _th_out("#d4a53a", a)
        if (cool and light < .45) or (sat < .2 and .08 <= light < .42 and a >= .5) or (200 <= hue <= 240 and sat >= .08 and light < .66):
            return "\x00rgba(%s,.35)" % _TH_GOLD
        if cool:
            return _th_out("#d4a53a", a)
        return c
    if role == "accent":
        if cool or orange:
            return _th_out("#d4a53a", a)
        return c
    # text
    if light < .3 and (filled or selected):
        return "\x00#ffffff"
    if (cool and light >= .3) or (sat < .25 and .15 < light < .72 and a >= .9):
        return _th_out("#e8e2d4", a)
    return c


def _th_role(prop):
    if prop.startswith("background"):
        return "background"
    if prop.startswith("border") or prop.startswith("outline"):
        return "border"
    if prop.startswith("--"):
        return "accent"
    return "text"


def _th_block(body, selector=""):
    selected = bool(re.search(r"\.(on|active|is-on|selected|sel)(?![\w-])|aria-(pressed|selected)", selector))
    filled = False
    for m in _TH_DECL.finditer(body):
        if m.group(1).startswith("background"):
            for c in _TH_COL.findall(m.group(3)):
                p = _th_parse(c)
                cool = 185 <= p[4] <= 345 and p[5] >= .2 and p[6] >= .4
                orange = 20 <= p[4] <= 50 and p[5] > .75 and .38 < p[6] < .68
                if p[3] >= .5 and (cool or (orange and selected)):
                    filled = True

    def one(m):
        role = _th_role(m.group(1))
        return m.group(1) + m.group(2) + _TH_COL.sub(
            lambda x: _th_map(x.group(0), role, selected, filled and role == "text"), m.group(3))
    return _TH_DECL.sub(one, body)


def _th_loose(m):
    """Colours kept in script variables: judge the role from the words just before."""
    text, start = m.string, m.start()
    before = text[max(0, start - 90):start]
    if not re.search(r"(['\"(]|[:,?=]\s*)$", before):
        return m.group(0)
    words = re.findall(r"(background|border|color|accent|bg)", before, re.I)
    last = words[-1].lower() if words else ""
    p = _th_parse(m.group(0))
    if last in ("background", "bg") or (last not in ("color", "border", "accent") and p[6] < .35):
        return _th_map(m.group(0), "background")
    if last == "border":
        return _th_map(m.group(0), "border")
    if p[6] < .3:
        return _th_map(m.group(0), "background") if p[5] >= .2 else m.group(0)
    return _th_map(m.group(0), "text")


def _app_theme(page):
    page = re.sub(r"<style[^>]*>.*?</style>",
                  lambda s: re.sub(r"([^{}>]*)\{([^{}]*)\}",
                                   lambda m: m.group(1) + "{" + _th_block(m.group(2), m.group(1)) + "}",
                                   s.group(0)),
                  page, flags=re.S)
    page = _TH_DECL.sub(lambda m: _th_block(m.group(0)), page)
    page = _TH_COL.sub(_th_loose, page)
    page = page.replace("\x00", "")
    i = page.rfind("</body>")
    return page[:i] + _TH_FINISH + page[i:] if i >= 0 else page + _TH_FINISH


_TH_FINISH = """<style>
.card{background:#1b1b1d!important;border:2px solid #d4a53a!important}
.btn:hover{background:#e0b552!important;color:#121213!important}
</style>"""


def _th_bright(m):
    """Over / Under greens and reds, about 20% brighter."""
    c = m.group(0)
    r, g, b, a, hue, sat, light = _th_parse(c)
    red = hue <= 12 or hue >= 345
    if a == 0 or sat < .5 or not .2 <= light <= .85 or not (red or 95 <= hue <= 165):
        return c
    top = max(r, g, b)
    k = min(1.2, 255 / top)
    keep = 1 - (1.2 - k)
    r, g, b = (min(255, round(v * k * (1 if v == top else keep))) for v in (r, g, b))
    if c[0] == "#":
        return "#%02x%02x%02x" % (r, g, b) + (c[7:9] if len(c) == 9 else "")
    return "rgba(%d,%d,%d,%g)" % (r, g, b, a)


_th_plain = _app_theme


def _app_theme(page):
    return _TH_COL.sub(_th_bright, _th_plain(page))



class _ThemedHTML(HTMLResponse):
    """Every page the hub serves gets the same Charcoal & Gold as the sport apps."""
    def render(self, content):
        return super().render(_app_theme(content))

@app.get("/", response_class=_ThemedHTML)
async def home():
    return HOME_HTML

# ── Stripe Checkout ────────────────────────────────────────────────────────────
@app.get("/pricing", response_class=_ThemedHTML)
async def pricing():
    return PRICING_HTML

@app.get("/subscribe/single")
async def subscribe_single():
    try:
        session = stripe.checkout.sessions.create(
            payment_method_types=["card"], mode="subscription",
            line_items=[{"price": STRIPE_PRICE_ID_SINGLE, "quantity": 1}],
            success_url=f"{SITE_URL}/register?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{SITE_URL}/pricing",
        )
        return RedirectResponse(url=session.url)
    except Exception as e:
        return _ThemedHTML(f"<p style='color:red;font-family:sans-serif;padding:40px'>Stripe error: {e}<br><a href='/pricing'>Go back</a></p>")

@app.get("/subscribe/yearly")
async def subscribe_yearly():
    try:
        session = stripe.checkout.sessions.create(
            payment_method_types=["card"], mode="subscription",
            line_items=[{"price": STRIPE_PRICE_ID_YEARLY, "quantity": 1}],
            success_url=f"{SITE_URL}/register?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{SITE_URL}/pricing",
        )
        return RedirectResponse(url=session.url)
    except Exception as e:
        return _ThemedHTML(f"<p style='color:red;font-family:sans-serif;padding:40px'>Stripe error: {e}<br><a href='/pricing'>Go back</a></p>")

@app.get("/subscribe")
async def subscribe():
    try:
        if not STRIPE_SECRET_KEY:
            return _ThemedHTML("<pre style='color:red;padding:40px'>ERROR: STRIPE_SECRET_KEY not set in Render env vars</pre>")
        if not STRIPE_PRICE_ID:
            return _ThemedHTML("<pre style='color:red;padding:40px'>ERROR: STRIPE_PRICE_ID not set in Render env vars</pre>")
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            mode="subscription",
            line_items=[{"price": STRIPE_PRICE_ID, "quantity": 1}],
            success_url=f"{SITE_URL}/register?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{SITE_URL}/",
        )
        return RedirectResponse(url=session.url)
    except Exception as e:
        import traceback
        return _ThemedHTML(f"<pre style='color:red;font-family:monospace;padding:40px;background:#111'>STRIPE ERROR: {repr(e)}\n\n{traceback.format_exc()}\n\nKey starts with: {STRIPE_SECRET_KEY[:12]}...\nPrice ID: {STRIPE_PRICE_ID}\nSite URL: {SITE_URL}</pre><a href='/' style='color:#f59e0b;padding:40px;display:block'>Go back</a>")

# ── Register (after Stripe payment) ───────────────────────────────────────────
@app.get("/register", response_class=_ThemedHTML)
async def register_get(session_id: str = ""):
    if not session_id:
        return RedirectResponse(url="/")
    try:
        session = stripe.checkout.sessions.retrieve(session_id)
        email = session.customer_details.email if session.customer_details else ""
        return REGISTER_HTML.replace("{email}", email).replace("{session_id}", session_id).replace("{error}", "")
    except:
        return RedirectResponse(url="/")

@app.post("/register", response_class=_ThemedHTML)
async def register_post(
    email: str = Form(...),
    password: str = Form(...),
    confirm: str = Form(...),
    session_id: str = Form(...)
):
    if password != confirm:
        return REGISTER_HTML.replace("{email}", email).replace("{session_id}", session_id).replace(
            "{error}", '<div class="error-box">❌ Passwords do not match.</div>')

    if len(password) < 6:
        return REGISTER_HTML.replace("{email}", email).replace("{session_id}", session_id).replace(
            "{error}", '<div class="error-box">❌ Password must be at least 6 characters.</div>')

    # Verify the email matches the Stripe checkout session (ownership proof:
    # only the person who completed checkout has this session_id).
    try:
        session = stripe.checkout.sessions.retrieve(session_id)
        sess_email = _norm_email((session.customer_details.email if session.customer_details else "") or "")
        customer_id = session.customer or ""
        subscription_id = session.subscription or ""
    except Exception:
        sess_email = ""
        customer_id = ""
        subscription_id = ""
    if not sess_email or _norm_email(email) != sess_email:
        return REGISTER_HTML.replace("{email}", email).replace("{session_id}", session_id).replace(
            "{error}", '<div class="error-box">❌ This email does not match your payment. Use the email you checked out with.</div>')
    email = sess_email

    # Account may already exist (e.g. created by the Stripe webhook). Be idempotent.
    existing = _find_subscriber(email)
    if existing and existing.get("password_hash"):
        return REGISTER_HTML.replace("{email}", email).replace("{session_id}", session_id).replace(
            "{error}", '<div class="error-box">❌ An account with this email already exists. <a href="/login" style="color:#f59e0b">Login here.</a></div>')

    if existing:
        # Row exists without a password yet — set it and activate.
        db.table("subscribers").update({
            "password_hash": hash_pw(password),
            "stripe_customer_id": customer_id or existing.get("stripe_customer_id") or "",
            "stripe_subscription_id": subscription_id or existing.get("stripe_subscription_id") or "",
            "is_active": True
        }).eq("email", existing["email"]).execute()
    else:
        try:
            db.table("subscribers").insert({
                "email": email,
                "password_hash": hash_pw(password),
                "stripe_customer_id": customer_id,
                "stripe_subscription_id": subscription_id,
                "is_active": True
            }).execute()
        except Exception:
            # Race: webhook created the row a moment ago — update it instead.
            db.table("subscribers").update({
                "password_hash": hash_pw(password),
                "stripe_customer_id": customer_id,
                "stripe_subscription_id": subscription_id,
                "is_active": True
            }).eq("email", email).execute()

    # Auto-login
    sid = secrets.token_hex(32)
    SESSIONS[sid] = email
    resp = RedirectResponse(url="/dashboard", status_code=302)
    resp.set_cookie("sid", sid, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
    return resp

# ── Set / recover password (paid but no password yet) ─────────────────────────
@app.get("/setup", response_class=_ThemedHTML)
async def setup_get(email: str = ""):
    return SETUP_HTML.replace("{email}", email).replace("{error}", "")

@app.post("/setup", response_class=_ThemedHTML)
async def setup_post(
    email: str = Form(...),
    password: str = Form(...),
    confirm: str = Form(...)
):
    email = _norm_email(email)
    if password != confirm:
        return SETUP_HTML.replace("{email}", email).replace(
            "{error}", '<div class="error-box">❌ Passwords do not match.</div>')
    if len(password) < 6:
        return SETUP_HTML.replace("{email}", email).replace(
            "{error}", '<div class="error-box">❌ Password must be at least 6 characters.</div>')

    user = _find_subscriber(email)

    if user and user.get("password_hash"):
        return SETUP_HTML.replace("{email}", email).replace(
            "{error}", '<div class="error-box">❌ This account already has a password. <a href="/login" style="color:#f59e0b">Login here.</a></div>')

    if user:
        # Paid account exists without a password — set it.
        db.table("subscribers").update({
            "password_hash": hash_pw(password),
            "is_active": True
        }).eq("email", user["email"]).execute()
    else:
        # No row yet — verify they actually paid via Stripe before creating one.
        customer_id, subscription_id = _find_stripe_active(email)
        if not customer_id:
            return SETUP_HTML.replace("{email}", email).replace(
                "{error}", '<div class="error-box">❌ No active subscription found for this email. <a href="/subscribe" style="color:#f59e0b">Subscribe here.</a></div>')
        try:
            db.table("subscribers").insert({
                "email": email,
                "password_hash": hash_pw(password),
                "stripe_customer_id": customer_id,
                "stripe_subscription_id": subscription_id,
                "is_active": True
            }).execute()
        except Exception:
            # Race: row created concurrently — update it instead.
            db.table("subscribers").update({
                "password_hash": hash_pw(password),
                "is_active": True
            }).eq("email", email).execute()

    # Auto-login
    sid = secrets.token_hex(32)
    SESSIONS[sid] = email
    resp = RedirectResponse(url="/dashboard", status_code=302)
    resp.set_cookie("sid", sid, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
    return resp

# ── Login ──────────────────────────────────────────────────────────────────────
@app.get("/login", response_class=_ThemedHTML)
async def login_get():
    return LOGIN_HTML.replace("{error}", "")

@app.post("/login", response_class=_ThemedHTML)
async def login_post(request: Request, email: str = Form(...), password: str = Form(...)):
    # ── Admin bypass ──────────────────────────────────────────────────────
    if ADMIN_EMAIL and email == ADMIN_EMAIL and password == ADMIN_PASSWORD:
        sid = secrets.token_hex(32)
        SESSIONS[sid] = email
        resp = RedirectResponse(url="/dashboard", status_code=302)
        resp.set_cookie("sid", sid, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 365)  # 1 year
        return resp

    user = _find_subscriber(email)
    if not user:
        return LOGIN_HTML.replace("{error}", '<div class="error-box">❌ Email not found. <a href="/setup" style="color:#f59e0b">Set your password</a> if you already paid, or <a href="/subscribe" style="color:#f59e0b">subscribe here.</a></div>')

    email = user["email"]
    if not user.get("password_hash"):
        return LOGIN_HTML.replace("{error}", '<div class="error-box">❌ You have not set a password yet. <a href="/setup" style="color:#f59e0b">Set it here.</a></div>')

    if user["password_hash"] != hash_pw(password):
        return LOGIN_HTML.replace("{error}", '<div class="error-box">❌ Incorrect password.</div>')

    if not user.get("is_active"):
        return LOGIN_HTML.replace("{error}", '<div class="error-box">❌ Your subscription is inactive. <a href="/subscribe" style="color:#f59e0b">Renew here.</a></div>')

    # Log this login attempt for IP tracking (skip for admin)
    if email != ADMIN_EMAIL:
        try:
            ip = request.headers.get("X-Forwarded-For", request.client.host or "unknown").split(",")[0].strip()
            ua = request.headers.get("User-Agent", "")[:200]
            db.table("login_log").insert({"email": email, "ip": ip, "user_agent": ua}).execute()
            # Check for suspicious activity (5+ unique IPs in last 24h)
            from datetime import datetime, timedelta, timezone
            since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            logs = db.table("login_log").select("ip").eq("email", email).gte("logged_at", since).execute()
            unique_ips = len(set(l["ip"] for l in logs.data))
            if unique_ips >= 5:
                db.table("subscribers").update({"notes": f"⚠️ SUSPICIOUS: {unique_ips} IPs in 24h"}).eq("email", email).execute()
        except Exception:
            pass

    sid = secrets.token_hex(32)
    SESSIONS[sid] = email
    resp = RedirectResponse(url="/dashboard", status_code=302)
    resp.set_cookie("sid", sid, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
    return resp

# ── Dashboard ──────────────────────────────────────────────────────────────────
@app.get("/dashboard", response_class=_ThemedHTML)
async def dashboard(request: Request):
    user = get_user(request)
    if not user:
        return RedirectResponse(url="/login")
    # Only the admin sees the ⚙️ Admin link. Regular members get an empty string here
    # (the /admin route is still server-side protected by is_admin regardless).
    admin_link = ('<a href="/admin/parlay" style="color:#f59e0b;font-size:12px;font-weight:700;'
                  'text-decoration:none" class="nav-link">🎯 Parlay Lab</a>'
                  '<a href="/admin" style="color:#f59e0b;font-size:12px;font-weight:700;'
                  'text-decoration:none" class="nav-link">⚙️ Admin</a>') if is_admin(request) else ""
    return (DASHBOARD_HTML
            .replace("<!--MY_RECORDS-->", _HUB_TRACKER_CSS + _HUB_STRIP)
            .replace("{admin_link}", admin_link)
            .replace("{email}", user)
            .replace("__IS_ADMIN__", "true" if is_admin(request) else "false")
            .replace("__ADMIN_TOKEN__", os.environ.get("INTERNAL_API_TOKEN", "") if is_admin(request) else "")
            .replace("__HUB_TOKEN__", make_app_token(user)))

# ═══ HUB BET TRACKER ═══
# One screen for every sport. The saved bets live with the four apps' shared tracker,
# so the hub asks an app for them using the signed-in member's own token.
import asyncio
import hashlib as _mt_hash
import httpx
import re as _mt_re
from datetime import datetime as _mt_dt
from zoneinfo import ZoneInfo as _mt_Zone
from fastapi import HTTPException
_mt_os = os
_MT_APP = "mpa_tracker"
_MT_DONE = ("WIN", "LOSS", "PUSH", "VOID")


def _mt_today():
    return _mt_dt.now(_mt_Zone("America/Toronto")).date().isoformat()


def _mt_sb():
    url = _mt_os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    key = _mt_os.environ.get("SUPABASE_SERVICE_KEY", "").strip()
    if not url or not key:
        raise HTTPException(status_code=503, detail="Tracker storage is not set up.")
    return url + "/rest/v1/mpa_track_ledger", {"apikey": key, "Authorization": "Bearer " + key}


def _mt_call(method, **kw):
    url, headers = _mt_sb()
    headers.update(kw.pop("extra", {}))
    try:
        r = httpx.request(method, url, headers=headers, timeout=20, **kw)
    except Exception:
        raise HTTPException(status_code=503, detail="Your tracker could not be reached. Please try again.")
    if r.status_code >= 300:
        raise HTTPException(status_code=503, detail="Your tracker could not be saved or loaded. Please try again.")
    return r


def _mt_rows(user):
    out, offset = [], 0
    while True:
        rows = _mt_call("GET", params={"app": "eq." + _MT_APP, "category": "like." + user + ":*",
                                       "select": "date,category,detail", "order": "date.desc,category.asc",
                                       "limit": "1000", "offset": str(offset)}).json()
        out.extend(rows)
        if len(rows) < 1000:
            return out
        offset += 1000


def _mt_save(user, slips):
    if not slips:
        return
    rows = [{"app": _MT_APP, "date": s["date"], "category": user + ":" + s["id"], "side": "ALL",
             "wins": 0, "losses": 0, "locked": False, "detail": s} for s in slips]
    _mt_call("POST", params={"on_conflict": "app,date,category,side"}, json=rows,
             extra={"Prefer": "resolution=merge-duplicates,return=minimal"})


def _mt_slips(user):
    slips = [r["detail"] for r in _mt_rows(user)
             if isinstance(r.get("detail"), dict) and r["detail"].get("legs")]
    for s in slips:
        s["book"] = _mt_slip_book(s)
    return slips


def _mt_unit(user):
    rows = _mt_call("GET", params={"app": "eq." + _MT_APP, "category": "eq." + user + ":__unit",
                                   "select": "detail", "limit": "1"}).json()
    try:
        return float(rows[0]["detail"]["unit"])
    except Exception:
        return 10.0


_MT_KNOWN = {"bet365": "bet365", "draftkings": "DraftKings", "fanduel": "FanDuel", "betmgm": "BetMGM",
             "caesars": "Caesars", "williamhill": "Caesars", "williamhillus": "Caesars", "thescore": "theScore",
             "thescorebet": "theScore", "espnbet": "theScore", "bet99": "bet99", "betrivers": "BetRivers",
             "bally": "Bally Bet", "ballybet": "Bally Bet"}


def _mt_norm(name):
    return "".join(c for c in str(name or "").lower() if c.isalnum())


def _mt_book(name, have=()):
    """Tidy sportsbook name, matched to one the member already has. "" if there is none."""
    name = _mt_re.sub(r"\([^)]*\)", " ", str(name or ""))
    name = _mt_re.sub(r"(?i)\bCA\s*-?\s*ON\b\s*$", "", name.strip())
    clean = " ".join(_mt_re.sub(r"[^\w .&+-]|_", "", name).split())[:30].strip()
    key = _mt_norm(clean)
    if not key or key.startswith("sportsbook") or key in ("bookunavailable", "unknown", "na"):
        return ""
    return next((h for h in have if _mt_norm(h) == key), None) or _MT_KNOWN.get(key, clean)


def _mt_slip_book(slip):
    """The sportsbook a ticket was placed at; older bets use their picks' book."""
    book = _mt_book(slip.get("book"))
    if book:
        return book
    books = {_mt_book(l.get("book")) for l in slip["legs"]}
    return (books.pop() if len(books) == 1 else "") or "Other"


def _mt_banks(user):
    """The member's sportsbooks; each may or may not have a starting bank yet."""
    rows = _mt_call("GET", params={"app": "eq." + _MT_APP, "category": "eq." + user + ":__bank",
                                   "select": "detail", "limit": "1"}).json()
    d = rows[0].get("detail") if rows else None
    if not isinstance(d, dict):
        return {}
    # a bank saved before books existed is kept under Other
    books = d["books"] if isinstance(d.get("books"), dict) else {"Other": d}
    return {k: v for k, v in books.items() if isinstance(v, dict) and _mt_book(k)}


def _mt_save_bank(user, raw):
    raw = raw or {}
    banks = _mt_banks(user)
    book = _mt_book(raw.get("book"), banks)
    if not book:
        raise HTTPException(status_code=400, detail="Type a sportsbook name first.")
    if book not in banks and not raw.get("remove") and len(banks) >= 100:
        raise HTTPException(status_code=400, detail="You have reached 100 sportsbooks.")
    if raw.get("remove"):
        banks.pop(book, None)
    elif raw.get("add"):
        banks.setdefault(book, {})
    elif raw.get("clear"):
        banks[book] = {}
    elif raw.get("move") is not None or raw.get("unmove") is not None:
        # money the member put in or took out: changes the bank, never the profit
        bank = banks.get(book) or {}
        if not bank.get("start"):
            raise HTTPException(status_code=400, detail="Save a starting bank first.")
        moves = [m for m in bank.get("moves") or [] if isinstance(m, dict)]
        if raw.get("unmove") is not None:
            moves = [m for m in moves if m.get("id") != str(raw.get("unmove"))]
        else:
            amount = round(_mt_num(raw.get("move"), 0), 2)
            if not 0 < abs(amount) <= 100000000:
                raise HTTPException(status_code=400, detail="Enter an amount more than 0.")
            if len(moves) >= 500:
                raise HTTPException(status_code=400, detail="This bank has too many money changes.")
            moves.append({"id": _mt_dt.now().strftime("%Y%m%d%H%M%S%f"), "date": _mt_today(), "amount": amount})
        banks[book] = dict(bank, moves=moves)
    else:
        start = _mt_num(raw.get("start"), 0)
        if not 0 < start <= 100000000:
            raise HTTPException(status_code=400, detail="Starting bank must be more than 0.")
        since = str(raw.get("from") or "")
        if not _mt_re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
            since = _mt_today()
        risk = raw.get("risk") if raw.get("risk") in ("safe", "standard", "aggressive") else "standard"
        banks[book] = {"start": round(start, 2), "from": since, "risk": risk,
                       "moves": (banks.get(book) or {}).get("moves") or []}
    _mt_call("POST", params={"on_conflict": "app,date,category,side"},
             json=[{"app": _MT_APP, "date": "2000-01-01", "category": user + ":__bank", "side": "ALL",
                    "wins": 0, "losses": 0, "locked": False, "detail": {"books": banks}}],
             extra={"Prefer": "resolution=merge-duplicates,return=minimal"})
    return book


def _mt_dec(o):
    return 1 + (o / 100.0 if o > 0 else 100.0 / abs(o))


def _mt_amer(d):
    return int(round((d - 1) * 100)) if d >= 2 else int(round(-100 / (d - 1)))


def _mt_num(v, default=None):
    try:
        n = float(v)
        return default if n != n or n in (float("inf"), float("-inf")) else n
    except Exception:
        return default


def _mt_settle(slip):
    """Ticket result from its legs. A hand-set result always wins."""
    if slip.get("manual"):
        res = slip.get("result") or "PENDING"
        payout = slip.get("odds")
    else:
        results = [l.get("result") for l in slip["legs"]]
        payout = slip.get("odds")
        if "LOSS" in results:
            res = "LOSS"
        elif any(r not in _MT_DONE for r in results):
            res = "PENDING"
        elif all(r in ("PUSH", "VOID") for r in results):
            res = "PUSH"
        else:
            res = "WIN"
            dropped = [l for l in slip["legs"] if l.get("result") in ("PUSH", "VOID")]
            # a pushed leg comes out of the parlay price
            if dropped and payout and all(l.get("odds") for l in dropped):
                d = _mt_dec(payout)
                for l in dropped:
                    d /= _mt_dec(l["odds"])
                payout = _mt_amer(d) if d > 1.0001 else payout
    stake, profit = float(slip.get("stake") or 0), None
    if res == "LOSS":
        profit = -stake
    elif res in ("PUSH", "VOID"):
        profit = 0.0
    elif res == "WIN" and payout:
        profit = stake * (_mt_dec(payout) - 1)
    slip["result"] = res
    slip["profit"] = None if profit is None else round(profit, 2)
    return slip


def _hub_keys(request):
    """The signed-in member's tracker key; the owner also has bets saved through the admin link."""
    email = (get_user(request) or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Please log in again.")
    who = [email] + (["__admin__"] if is_admin(request) else [])
    return ["u:" + _mt_hash.sha256(w.encode()).hexdigest()[:32] for w in who]


@app.get("/api/tracker")
def hub_tracker_list(request: Request):
    keys = _hub_keys(request)
    slips, seen = [], set()
    for user in keys:
        for s in _mt_slips(user):
            if s["id"] not in seen:
                seen.add(s["id"])
                slips.append(s)
    banks = {}
    for user in reversed(keys):
        banks.update(_mt_banks(user))
    return JSONResponse({"slips": slips, "unit": _mt_unit(keys[0]), "banks": banks, "today": _mt_today()},
                        headers={"Cache-Control": "no-store"})


_MT_SPORT = "NHL"
_MT_PEERS = ("NBA", "NHL", "NFL", "MLB")


def _mt_leg(raw):
    name = str(raw.get("name") or "").strip()[:80]
    if not name:
        return None
    sport = str(raw.get("sport") or "").upper()
    if sport not in _MT_PEERS:
        sport = _MT_SPORT
    date_str = str(raw.get("date") or "")
    if not _mt_re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        date_str = _mt_today()
    odds = _mt_num(raw.get("odds"))
    res = str(raw.get("result") or "").upper()
    return {"sport": sport, "date": date_str, "name": name,
            "team": str(raw.get("team") or "")[:8], "opp": str(raw.get("opp") or "")[:8],
            "market": str(raw.get("market") or "")[:60], "side": str(raw.get("side") or "").upper()[:6],
            "line": _mt_num(raw.get("line")), "odds": None if odds is None or abs(odds) < 100 else int(odds),
            "book": str(raw.get("book") or "")[:40], "result": res if res in _MT_DONE else "PENDING",
            "actual": _mt_num(raw.get("actual")), "key": str(raw.get("key") or "")[:30]}


@app.post("/api/tracker/add")
async def bet_tracker_add(request: Request):
    user = _hub_keys(request)[0]
    body = await request.json()

    def work():
        def picks(legs):
            return "|".join(sorted("%s:%s:%s:%s:%s:%s" % (l["sport"], l["date"], l["name"].lower(),
                                   l["market"].lower(), l["side"], l["line"]) for l in legs))

        old = _mt_slips(user)
        ids = {s["id"] for s in old}
        have = {(picks(s["legs"]), s["book"]) for s in old}
        new, dupes = [], 0
        for raw in (body.get("slips") or [])[:1000]:
            legs = [l for l in (_mt_leg(x) for x in (raw.get("legs") or [])[:20]) if l]
            stake = _mt_num(raw.get("stake"), 0)
            if not legs or stake <= 0 or stake > 1000000:
                continue
            day = max(l["date"] for l in legs)
            key = picks(legs)
            book = _mt_slip_book({"book": raw.get("book"), "legs": legs})
            book = next((b for _, b in have if _mt_norm(b) == _mt_norm(book)), book)
            if (key, book) in have:
                dupes += 1
                continue
            have.add((key, book))
            sid = _mt_hash.sha256(key.encode()).hexdigest()[:20]
            if sid in ids:
                sid = _mt_hash.sha256((key + "|" + book).encode()).hexdigest()[:20]
            ids.add(sid)
            odds = _mt_num(raw.get("odds"))
            if odds is None and all(l["odds"] for l in legs):
                d = 1.0
                for l in legs:
                    d *= _mt_dec(l["odds"])
                odds = legs[0]["odds"] if len(legs) == 1 else _mt_amer(d)
            new.append(_mt_settle({"id": sid, "book": book, "date": day, "legs": legs, "stake": round(stake, 2),
                                   "odds": None if odds is None or abs(odds) < 100 else int(odds),
                                   "source": str(raw.get("source") or "")[:120],
                                   "added": _mt_today(), "manual": False, "result": "PENDING"}))
        _mt_save(user, new)
        return {"added": len(new), "duplicates": dupes}

    return JSONResponse(await asyncio.to_thread(work))


@app.post("/api/tracker/update")
async def hub_tracker_update(request: Request):
    keys = _hub_keys(request)
    body = await request.json()
    user = keys[0]
    if "unit" not in body:
        for key in keys:
            if any(s["id"] == body.get("id") for s in await asyncio.to_thread(_mt_slips, key)):
                user = key
                break

    def work():
        if "bank" in body:
            # removing must reach every key the owner has
            raw = body.get("bank") or {}
            target = user
            if raw.get("move") is not None or raw.get("unmove") is not None:
                # change the bank where its starting amount is saved
                target = next((k for k in keys if (_mt_banks(k).get(str(raw.get("book") or "")) or {}).get("start")), user)
            name = [_mt_save_bank(key, raw) for key in (keys if raw.get("remove") or raw.get("clear") else [target])][0]
            return {"ok": True, "book": name}
        if "unit" in body:
            unit = _mt_num(body.get("unit"), 0)
            if not 0 < unit <= 1000000:
                raise HTTPException(status_code=400, detail="Unit size must be more than 0.")
            _mt_call("POST", params={"on_conflict": "app,date,category,side"},
                     json=[{"app": _MT_APP, "date": "2000-01-01", "category": user + ":__unit", "side": "ALL",
                            "wins": 0, "losses": 0, "locked": False, "detail": {"unit": round(unit, 2)}}],
                     extra={"Prefer": "resolution=merge-duplicates,return=minimal"})
            return {"ok": True}
        slip = next((s for s in _mt_slips(user) if s["id"] == body.get("id")), None)
        if not slip:
            raise HTTPException(status_code=404, detail="That bet was not found.")
        if body.get("delete"):
            _mt_call("DELETE", params={"app": "eq." + _MT_APP, "category": "eq." + user + ":" + slip["id"]})
            return {"ok": True}
        if "stake" in body:
            stake = _mt_num(body.get("stake"), 0)
            if not 0 < stake <= 1000000:
                raise HTTPException(status_code=400, detail="Stake must be more than 0.")
            slip["stake"] = round(stake, 2)
        if "book" in body:
            book = _mt_book(body.get("book"))
            if not book:
                raise HTTPException(status_code=400, detail="Choose a sportsbook.")
            slip["book"] = book
        if "odds" in body:
            odds = _mt_num(body.get("odds"), 0)
            if abs(odds) < 100:
                raise HTTPException(status_code=400, detail="Odds must look like -110 or +150.")
            slip["odds"] = int(odds)
        if "result" in body:
            res = str(body.get("result") or "").upper()
            slip["manual"] = res in _MT_DONE
            slip["result"] = res if res in _MT_DONE else "PENDING"
        _mt_save(user, [_mt_settle(slip)])
        return {"ok": True}


    return JSONResponse(await asyncio.to_thread(work))


@app.post("/api/tracker/grade")
async def hub_tracker_grade(request: Request):
    """Each sport app grades its own picks; ask any one that accepts the sign-in."""
    keys = _hub_keys(request)
    email = get_user(request)
    auths = [({"Authorization": "Bearer " + make_app_token(email)}, {})]
    secret = os.environ.get("INTERNAL_API_TOKEN", "")
    if secret and len(keys) > 1:
        auths.append(({}, {"admin": secret}))
    graded, failed, accepted, refused = 0, [], 0, False
    async with httpx.AsyncClient(timeout=240) as client:
        for headers, query in auths:
            for sport in ("NHL", "NBA", "NFL", "MLB"):
                try:
                    r = await client.post(SPORT_APPS[sport] + "/api/tracker/grade", headers=headers,
                                          params={**query, "everywhere": 1}, json={})
                    if r.status_code in (401, 403):
                        refused = True
                        continue
                    r.raise_for_status()
                    data = r.json()
                except Exception:
                    continue
                accepted += 1
                graded += int(data.get("graded") or 0)
                failed += [s for s in data.get("failed") or [] if s not in failed]
                break
    if not accepted:
        raise HTTPException(status_code=502, detail=(
            "The sport apps did not accept the hub sign-in, so results could not be checked."
            if refused else "Results could not be checked. Please try again."))
    return JSONResponse({"graded": graded, "failed": failed})


_HUB_TRACKER_CSS = r"""<style>
#mptOv,#mptAsk{position:fixed;inset:0;background:rgba(0,0,0,.85);z-index:10150;overflow:auto;display:none;color:#ffffff;font-family:inherit;-webkit-overflow-scrolling:touch}
#mptAsk{z-index:100600}
.mpt-box{max-width:1100px;margin:14px auto;background:#111111;border:2px solid #c29530;border-radius:14px;padding:16px;box-sizing:border-box}
#mptAsk .mpt-box{max-width:520px}
.mpt-box *{box-sizing:border-box}
.mpt-top{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.mpt-title{font-size:1.5rem;font-weight:900;color:#ffffff}.mpt-title b{color:#c29530}
.mpt-btn{background:#1c1c1c;color:#ffffff;border:1px solid #c29530;border-radius:9px;padding:8px 14px;font-weight:800;cursor:pointer;font-size:.85rem;font-family:inherit}
.mpt-btn.gold{background:#c29530;color:#111111}
.mpt-tabs{display:flex;gap:8px;margin:14px 0;flex-wrap:wrap}
.mpt-row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;margin-bottom:12px}
.mpt-row label{font-size:.7rem;font-weight:800;display:flex;flex-direction:column;gap:4px;text-transform:uppercase}
.mpt-box input,.mpt-box select{background:#1c1c1c;color:#ffffff;border:1px solid #c29530;border-radius:8px;padding:7px 9px;font-family:inherit;color-scheme:dark}
.mpt-tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.mpt-tile{background:#1c1c1c;border:1px solid #c29530;border-radius:12px;padding:13px;min-width:0}
.mpt-tile .k{font-size:.68rem;font-weight:800;letter-spacing:.06em;text-transform:uppercase}
.mpt-tile .v{font-size:1.5rem;font-weight:900;margin:8px 0 4px;overflow-wrap:anywhere}
.mpt-tile .s{font-size:.75rem;color:#c29530;font-weight:700}
.mpt-up{color:#4ade80!important}.mpt-dn{color:#f87171!important}
.mpt-card{background:#1c1c1c;border:1px solid #c29530;border-radius:12px;padding:12px;margin-top:12px}
.mpt-card h4{margin:0 0 8px;color:#c29530;font-size:1rem}
.mpt-cal{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px}
.mpt-day{min-height:58px;border:1px solid #444444;border-radius:8px;padding:4px;font-size:.72rem;font-weight:800;cursor:pointer;overflow:hidden}
.mpt-day.has{border-color:#c29530}.mpt-day.sel{background:#2a2414}
.mpt-box table.mpt-perf{display:table!important;width:100%!important;border-collapse:collapse;font-size:.85rem}.mpt-perf th,.mpt-perf td{padding:9px 6px;text-align:right;font-weight:800;white-space:nowrap}.mpt-perf th:first-child,.mpt-perf td:first-child{text-align:left}
.mpt-bet{border:1px solid #c29530;border-radius:10px;padding:10px;margin-top:8px;background:#111111}
.mpt-bet .h{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;font-weight:800;font-size:.85rem}
.mpt-leg{font-size:.8rem;padding:4px 0;border-bottom:1px solid #333333}
.mpt-tag{border:1px solid currentColor;border-radius:6px;padding:1px 7px;font-size:.7rem}
.mpt-acts{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.mpt-acts .mpt-btn{padding:5px 9px;font-size:.74rem}
.mpt-add{display:inline-flex;align-items:center;gap:7px;background:#1c1c1c;color:#ffffff;border:1px solid #c29530;border-radius:999px;padding:5px 12px 5px 8px;margin:6px 6px 6px 0;font-weight:800;font-size:.76rem;cursor:pointer;font-family:inherit}
.mpt-add i{width:15px;height:15px;border-radius:50%;background:#c29530;color:#111111;font-style:normal;display:inline-flex;align-items:center;justify-content:center;font-size:.8rem;line-height:1}
.mpt-add.mpt-in{flex:0 0 auto;margin:0;white-space:nowrap}.mpt-add.mpt-line{float:none;align-self:flex-end;grid-column:1/-1;flex-basis:auto}
.mpt-host.mpt-host{display:flex;flex-wrap:wrap;align-items:center;gap:8px}.mpt-main{flex:1 1 230px;min-width:0;white-space:normal}
#fcBox tr.fc-open td,#fcBox tr.fc-open td *:not(button){white-space:normal}
@media (max-width:600px){.mpt-host.mpt-host{display:block}#fcBox .fc-tk{max-width:calc(100vw - 96px)}.mpt-host .mpt-add.mpt-in{margin-top:8px}}
.mpt-add.all{display:flex;width:max-content;max-width:100%;margin:8px 0;background:#c29530;color:#111111}.mpt-add.all i{background:#111111;color:#c29530}
#rrBox button.mpt-add{background:#1c1c1c;color:#ffffff;border:1px solid #c29530;border-radius:999px;padding:5px 12px 5px 8px;font-size:.76rem}
#rrBox button.mpt-add.all{display:inline-flex;background:#c29530;color:#111111;margin:4px 0;vertical-align:middle}
#rrBox .rr-day>.rr-date{display:inline-block;margin:8px 10px 4px 0;vertical-align:middle}
button.mpt-dot.mpt-dot{width:22px!important;height:22px!important;min-width:22px!important;border-radius:50%!important;background:#c29530!important;color:#111111!important;border:0!important;font-size:15px!important;font-weight:900!important;cursor:pointer;margin:0 7px 0 0!important;vertical-align:middle;padding:0!important;line-height:22px!important;text-align:center}
.mpt-sports{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:10px;margin:14px 0}
.mpt-sport{display:flex;flex-direction:column;align-items:flex-start;gap:5px;text-align:left;background:#1c1c1c;color:#ffffff;border:2px solid #444444;border-radius:12px;padding:13px;cursor:pointer;font-family:inherit;min-width:0}
.mpt-sport:hover,.mpt-sport.on{border-color:#c29530}.mpt-sport.on{background:#2a2414}
.mpt-sport .nm{font-family:'Playfair Display',serif;font-weight:900;font-size:1rem}
.mpt-sport .pl{font-size:1.45rem;font-weight:900}.mpt-sport .sm{font-size:.76rem;font-weight:700;color:#ffffff}
@media (max-width:560px){.mpt-sports{grid-template-columns:repeat(2,minmax(0,1fr))}.mpt-sports .mpt-sport:first-child{grid-column:1/-1}}
.mpt-bank{margin:0 0 14px}.mpt-bank .mpt-row{margin:10px 0 0}
.mpt-books{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
.mpt-book{display:flex;flex-direction:column;align-items:flex-start;gap:2px;background:#1c1c1c;color:#ffffff;border:2px solid #444444;border-radius:10px;padding:8px 13px;font-weight:900;font-size:.85rem;cursor:pointer;font-family:inherit}
.mpt-book small{font-size:.74rem;font-weight:800;color:#c29530}
.mpt-book:hover,.mpt-book.on{border-color:#c29530}.mpt-book.on{background:#2a2414}
.mpt-newbook{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:10px}
.mpt-newbook .mpt-btn{padding:6px 10px;font-size:.76rem}
.mpt-pick{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0 10px;max-height:44vh;overflow:auto}
.mpt-cell{display:flex;flex-direction:column;gap:5px;width:140px}
.mpt-cell .mpt-book{width:100%}.mpt-cell input{width:100%}
.mpt-box .mpt-cell label,.mpt-prices label{font-size:.68rem;font-weight:800;text-transform:uppercase;display:flex;flex-direction:column;gap:3px;margin:0;color:#ffffff}
.mpt-prices{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}.mpt-prices input{width:130px}
.mpt-box h4{text-transform:none;letter-spacing:0}
.mpt-head{position:sticky;top:0;z-index:5;background:#111111;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;padding:6px 0 10px;border-bottom:1px solid #c29530}
.mpt-headacts{display:flex;gap:8px;flex-wrap:wrap}
.mpt-box .mpt-big{padding:11px 18px;font-size:.95rem}
.mpt-box .mpt-btn:disabled{opacity:.6;cursor:wait}
.mpt-box .mpt-btn.mpt-del{border-color:#f87171;color:#f87171}
.mpt-status{margin:10px 0 0;font-size:.85rem;font-weight:700;color:#ffffff}
.mpt-box .mpt-tabs{display:flex;gap:4px;flex-wrap:wrap;border-bottom:1px solid #444444;margin:10px 0 14px}
.mpt-box .mpt-tab{background:transparent;color:#ffffff;border:0;border-bottom:3px solid transparent;border-radius:0;padding:10px 14px;font-weight:900;font-size:.92rem;cursor:pointer;font-family:inherit;margin:0}
.mpt-box .mpt-tab.on{border-bottom-color:#c29530;color:#c29530}
.mpt-tab i{font-style:normal;background:#c29530;color:#111111;border-radius:999px;padding:0 7px;font-size:.72rem;margin-left:4px}
.mpt-box .mpt-filters{background:#1c1c1c;border:1px solid #444444;border-radius:12px;padding:10px 12px}
.mpt-box .mpt-hero .mpt-tile .v{font-size:1.9rem}
.mpt-box .mpt-mini{margin-top:10px}.mpt-mini .mpt-tile{padding:10px 13px}.mpt-box .mpt-mini .mpt-tile .v{font-size:1.15rem;margin:4px 0 2px}
.mpt-box button.mpt-tap{display:block;width:100%;text-align:left;cursor:pointer;color:#ffffff;font-family:inherit}.mpt-tap span{display:block}
.mpt-sec{display:flex;justify-content:space-between;align-items:center;gap:8px;margin:18px 0 4px}.mpt-box .mpt-sec h4{margin:0;color:#c29530;font-size:1.05rem}
.mpt-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,430px),1fr));gap:10px;align-items:start}
.mpt-box .mpt-list .mpt-bet{margin:8px 0 0;border:1px solid #444444;border-left:5px solid #c29530;border-radius:12px;background:#1c1c1c;padding:12px;min-width:0}
.mpt-box .mpt-list .mpt-bet.win{border-left-color:#4ade80}.mpt-box .mpt-list .mpt-bet.loss{border-left-color:#f87171}
.mpt-list .mpt-bet .h{align-items:center;margin-bottom:4px}
.mpt-odds{color:#c29530;font-weight:900;margin-left:4px}.mpt-when{font-size:.76rem;font-weight:700}
.mpt-list .mpt-leg{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid #333333;font-size:.86rem}
.mpt-sp{font-size:.72rem;font-weight:700;color:#c29530;margin-left:4px}
.mpt-legr{text-align:right}.mpt-legr small{display:block;font-size:.72rem;margin-top:3px}
.mpt-badge{display:inline-block;border:1px solid #c29530;border-radius:999px;padding:2px 10px;font-size:.7rem;font-weight:900;text-transform:uppercase;margin-right:4px;white-space:nowrap}
.mpt-badge.win{background:#4ade80;border-color:#4ade80;color:#111111}.mpt-badge.loss{background:#f87171;border-color:#f87171;color:#111111}
.mpt-foot{display:flex;gap:16px;align-items:flex-end;flex-wrap:wrap;margin-top:10px}.mpt-foot div span{display:block;font-size:.66rem;font-weight:800;text-transform:uppercase}.mpt-foot div b{font-size:1.05rem}
.mpt-foot .mpt-btn{margin-left:auto;padding:6px 14px}
.mpt-src{font-size:.7rem;color:#c29530;font-weight:700;margin-top:8px}
.mpt-manage{border-top:1px dashed #c29530;margin-top:10px;padding-top:10px}.mpt-manage .mpt-row{margin-bottom:6px}
.mpt-chips{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 10px}
.mpt-box .mpt-grow{flex:1 1 220px}.mpt-grow input{width:100%}
.mpt-note{font-size:.78rem;font-weight:700;margin-top:8px}
.mpt-box .mpt-empty{text-align:center;padding:22px 12px}.mpt-empty .mpt-btn{margin-top:12px}
.mpt-box svg.mpt-svg{width:100%!important;height:190px!important;display:block;margin-top:6px}.mpt-box svg.mpt-bars{height:90px!important}
.mpt-dow{text-align:center;font-size:.68rem;font-weight:900;color:#c29530}
.mpt-box button.mpt-day{background:transparent;color:#ffffff;font-family:inherit;text-align:left;width:auto;margin:0}.mpt-box button.mpt-day.has{border-color:#c29530}.mpt-box button.mpt-day.sel{background:#2a2414}
.mpt-box button.mpt-day.won{background:#12261a}.mpt-box button.mpt-day.lost{background:#2a1414}
.mpt-form{border-width:2px}.mpt-legform{border-bottom:1px solid #444444;padding-bottom:12px}
@media (max-width:600px){.mpt-box .mpt-hero,.mpt-box .mpt-mini{grid-template-columns:repeat(2,minmax(0,1fr))}.mpt-box .mpt-hero .mpt-tile .v{font-size:1.35rem}.mpt-head{position:static}.mpt-box .mpt-big{padding:9px 12px;font-size:.84rem}.mpt-box .mpt-tab{padding:8px 9px;font-size:.82rem}}
.mpt-toast{position:fixed;left:50%;transform:translateX(-50%);bottom:22px;z-index:100700;background:#c29530;color:#111111;font-weight:900;padding:11px 18px;border-radius:10px;max-width:90vw}
</style>
<style>
.mpt-box{font-family:'Source Sans Pro',sans-serif}
.mpt-title{font-family:'Playfair Display',serif}
.mpt-box label{margin:0;color:#ffffff;letter-spacing:0}
.mpt-box a.mpt-btn{text-decoration:none;display:inline-block}
.mpt-box input[type=date],.mpt-box input[type=number]{width:auto}
</style>"""
_HUB_TRACKER_BODY = r"""
<div style="max-width:1150px;margin:0 auto;padding:100px 12px 50px"><div class="mpt-box" id="mptBox"></div></div>
<script>
(function(){
var D=null,TAB='dash',FROM='',TO='',SPT='',BK='',GRP='day',MONTH='',DAY='',SHOWN=60;
function $(id){return document.getElementById(id);}
function esc(v){return String(v==null?'':v).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function money(v){var n=Number(v)||0;return (n<0?'-$':'$')+Math.abs(n).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});}
function sgn(v){return (v>0?'+':'')+money(v);}
function am(o){return o==null?'-':(o>0?'+':'')+o;}
function cl(v){return v>0?'mpt-up':v<0?'mpt-dn':'';}
function dec(o){return 1+(o>0?o/100:100/Math.abs(o));}
function amer(d){return d>=2?Math.round((d-1)*100):Math.round(-100/(d-1));}
function today(){var d=new Date();return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2);}
function api(path,body,extra){
  var q=new URLSearchParams(location.search),p=new URLSearchParams(extra||{}),h={};
  var t=q.get('token')||'';try{t=t||localStorage.getItem('__mpa_token')||'';}catch(x){}
  if(q.get('admin'))p.set('admin',q.get('admin'));
  if(t)h['Authorization']='Bearer '+t;
  var o={headers:h,cache:'no-store'};
  if(body!==undefined){o.method='POST';h['Content-Type']='application/json';o.body=JSON.stringify(body);}
  var s=p.toString();
  return fetch(path+(s?'?'+s:''),o).then(function(r){return r.json().catch(function(){return {};}).then(function(j){
    if(r.status===401){location.href='/login';}
    if(!r.ok)throw new Error(j.detail||'Something went wrong. Please try again.');return j;});});
}
function toast(msg){var t=document.createElement('div');t.className='mpt-toast';t.textContent=msg;document.body.appendChild(t);setTimeout(function(){t.remove();},3500);}
function load(){return api('/api/tracker').then(function(j){D=j;});}

/* ── bank ── */
var PCT={1:1.5,2:1,3:0.5,4:0.4,5:0.25},RISK={safe:0.5,standard:1,aggressive:2};
var KNOWN=['bet365','DraftKings','FanDuel','BetMGM','Caesars','theScore','bet99','BetRivers','Bally Bet'];
var ALIAS={williamhill:'Caesars',williamhillus:'Caesars',thescorebet:'theScore',espnbet:'theScore',bally:'Bally Bet',ballybet:'Bally Bet'};
function norm(v){return String(v||'').toLowerCase().replace(/[^a-z0-9\u00c0-\u024f]/g,'');}
function myBooks(){
  var seen={};
  Object.keys((D&&D.banks)||{}).forEach(function(k){seen[k]=1;});
  ((D&&D.slips)||[]).forEach(function(s){seen[s.book]=1;});
  return Object.keys(seen).sort(function(a,b){return (b==='bet365')-(a==='bet365')||a.localeCompare(b);});
}
function bookOf(name){
  var clean=String(name||'').replace(/\([^)]*\)/g,' ').trim().replace(/\bCA\s*-?\s*ON\b\s*$/i,'').replace(/[^a-zA-Z0-9\u00c0-\u024f .&+-]/g,'').replace(/\s+/g,' ').trim().slice(0,30).trim(),k=norm(clean);
  if(!k||/^(sportsbook|bookunavailable$|unknown$|na$)/.test(k))return 'Other';
  var hit=myBooks().concat(KNOWN).filter(function(b){return norm(b)===k;})[0];
  return hit||ALIAS[k]||clean;
}
function allBooks(){var m=myBooks();return m.concat(KNOWN.filter(function(k){return m.indexOf(k)<0;}));}
function betsAt(k){return ((D&&D.slips)||[]).filter(function(s){return s.book===k;});}
function inBook(s){return !BK||s.book===BK;}
function bankNow(book){
  var b=D&&D.banks&&D.banks[book];if(!b||!b.start)return null;
  var net=0,pend=0;
  (D.slips||[]).forEach(function(s){
    if(s.book!==book||s.date<b.from)return;
    if(s.result==='PENDING'||s.profit==null)pend+=s.stake;else net+=s.profit;
  });
  var moves=(b.moves||[]).filter(function(m){return m.date>=b.from;}),moved=moves.reduce(function(t,m){return t+Number(m.amount||0);},0);
  return {start:b.start,from:b.from,risk:b.risk||'standard',net:net,pending:pend,moves:moves,moved:moved,now:b.start+moved+net,free:b.start+moved+net-pend};
}
function pctFor(n,risk){return PCT[Math.min(5,Math.max(1,n))]*RISK[risk||'standard'];}
function recStake(n,book){
  var b=bankNow(book);if(!b||b.now<=0)return null;
  return Math.max(1,Math.round(b.now*pctFor(n,b.risk))/100);
}
function bankBooks(){return myBooks().filter(function(k){return bankNow(k);});}
function bankTotal(){
  var t={start:0,net:0,pending:0,moved:0,now:0,free:0};
  bankBooks().forEach(function(k){var b=bankNow(k);t.start+=b.start;t.net+=b.net;t.pending+=b.pending;t.moved+=b.moved;t.now+=b.now;t.free+=b.free;});
  return t;
}
function record(a){var r=stats(a);return r.w+'W - '+r.l+'L &middot; '+sgn(r.net);}
function bookBar(){
  var mine=myBooks(),left=KNOWN.filter(function(k){return mine.indexOf(k)<0;});
  return '<div class="mpt-books">'+[''].concat(mine).map(function(k){
    var b=k?bankNow(k):null,top=k?(b?'Bank '+money(b.now):'No bank yet'):(bankBooks().length?'Bank '+money(bankTotal().now):'Every book');
    return '<button type="button" class="mpt-book'+(BK===k?' on':'')+'" aria-pressed="'+(BK===k)+'" onclick="mptSet(\'book\',\''+esc(k)+'\')">'+(esc(k)||'All Books')+'<small>'+top+'</small><small>'+record(k?betsAt(k):(D.slips||[]))+'</small></button>';
  }).join('')+'</div>'
  +'<div class="mpt-newbook"><input type="text" id="mptNewBook" maxlength="30" aria-label="Sportsbook name" placeholder="Type any sportsbook name"><button type="button" class="mpt-btn gold" onclick="mptAddBook($(\'mptNewBook\').value)">+ Add book</button></div>'
  +(left.length?'<div class="mpt-newbook">'+left.map(function(k){return '<button type="button" class="mpt-btn" onclick="mptAddBook(\''+k+'\')">+ '+k+'</button>';}).join('')+'</div>':'');
}
function bankTiles(b){
  var base=b.start+b.moved>0?b.start+b.moved:b.start,inout=b.moved?' &middot; '+(b.moved>0?'added ':'took out ')+money(Math.abs(b.moved)):'';
  return '<div class="mpt-tiles">'
    +tile('Current bank',money(b.now),'Started with '+money(b.start)+inout,cl(b.net))
    +tile('Profit since start',sgn(b.net),(b.from?'Since '+esc(b.from)+' &middot; ':'')+(base?(b.net>0?'+':'')+(b.net/base*100).toFixed(1)+'%':''),cl(b.net))
    +tile('In play',money(b.pending),'Pending bets')
    +tile('Available',money(b.free),'Bank less pending')
    +'</div>';
}
function bankPanel(){
  var h='<div class="mpt-card mpt-bank"><h4>&#127974; '+(BK?esc(BK)+' Bank':'My Banks &middot; All Books')+'</h4>';
  if(!BK){
    var mine=myBooks(),banked=bankBooks();
    if(!mine.length)return h+'<div>Add each sportsbook you use above, then tap it to enter its starting bank.</div></div>';
    if(banked.length)h+=bankTiles(bankTotal());
    else h+='<div>Tap a book to enter its starting bank.</div>';
    h+='<div style="overflow-x:auto;margin-top:12px"><table class="mpt-perf"><tr><th>Sportsbook</th><th>W-L</th><th>Profit</th><th>ROI</th><th>Started</th><th>Current</th><th>In play</th><th>Bet per single</th></tr>';
    mine.forEach(function(k){var b=bankNow(k),r=recStake(1,k),t=stats(betsAt(k));
      h+='<tr><td><button type="button" class="mpt-btn" onclick="mptSet(\'book\',\''+esc(k)+'\')">'+esc(k)+'</button></td><td>'+t.w+'-'+t.l+'</td><td class="'+cl(t.net)+'">'+sgn(t.net)+'</td><td class="'+cl(t.net)+'">'+(t.risk?(t.net>0?'+':'')+(t.net/t.risk*100).toFixed(1)+'%':'-')+'</td><td>'+(b?money(b.start):'-')+'</td><td>'+(b?money(b.now):'-')+'</td><td>'+money(t.pending)+'</td><td>'+(r==null?'-':money(r))+'</td></tr>';});
    h+='</table></div>';
    var loose=(D.slips||[]).filter(function(s){return banked.indexOf(s.book)<0;}).length;
    if(banked.length&&loose)h+='<div style="color:#c29530;font-size:.78rem;font-weight:800;margin-top:8px">'+loose+' bet'+(loose===1?' is':'s are')+' at a book with no bank saved, so not in the bank totals.</div>';
    return h+'</div>';
  }
  var b=bankNow(BK);
  function inputs(start,from,risk,label){
    return '<div class="mpt-row"><label>Starting bank ($)<input type="number" min="1" step="1" id="mptBankStart" value="'+start+'" style="width:140px"></label>'
      +'<label>Start date<input type="date" id="mptBankFrom" value="'+from+'"></label>'
      +'<label>Bet size style<select id="mptBankRisk">'+['safe|Safe (half size)','standard|Standard','aggressive|Aggressive (double)'].map(function(o){var p=o.split('|');return '<option value="'+p[0]+'"'+(risk===p[0]?' selected':'')+'>'+p[1]+'</option>';}).join('')+'</select></label>'
      +'<button type="button" class="mpt-btn gold" onclick="mptBankSave()">'+label+'</button>'
      +(b?'<button type="button" class="mpt-btn" onclick="mptBankRemove()">Remove this bank</button>':'')
      +(betsAt(BK).length?'':'<button type="button" class="mpt-btn" onclick="mptBookRemove()">Remove this book</button>')+'</div>';
  }
  if(!b)return h+'<div>Enter your starting bank at '+esc(BK)+' to see its running balance and how much to bet on each ticket.</div>'+inputs('',D.today,'standard','Save bank')+'</div>';
  var moneyRow='<div class="mpt-row" style="margin-top:12px"><label>Money you put in or took out ($)<input type="number" min="0.01" step="0.01" id="mptBankMove" style="width:160px"></label>'
    +'<button type="button" class="mpt-btn gold" onclick="mptBankMove(1)">+ Add money</button><button type="button" class="mpt-btn" onclick="mptBankMove(-1)">Take money out</button></div>'
    +b.moves.slice().reverse().map(function(m){return '<div style="margin-top:6px">'+esc(m.date)+' &middot; '+(m.amount>0?'Added ':'Took out ')+money(Math.abs(m.amount))+' <button type="button" class="mpt-btn" onclick="mptBankUndo(\''+esc(m.id)+'\')">Undo</button></div>';}).join('');
  h+=bankTiles(b)+moneyRow+'<h4 style="margin-top:14px">Recommended bet size</h4><div style="overflow-x:auto"><table class="mpt-perf"><tr><th>Ticket</th><th>% of bank</th><th>Bet</th></tr>';
  [1,2,3,4,5].forEach(function(n){
    var s=recStake(n,BK);
    h+='<tr><td>'+(n===1?'Single':n+'-leg parlay'+(n===5?' or more':''))+'</td><td>'+(Math.round(pctFor(n,b.risk)*100)/100)+'%</td><td>'+(s==null?'-':money(s))+'</td></tr>';
  });
  return h+'</table></div>'+inputs(b.start,esc(b.from),b.risk,'Update bank')+'</div>';
}
var SPORTS=[['','All Sports','&#127942;'],['NHL','Hockey','&#127954;'],['NBA','Basketball','&#127936;'],['NFL','Football','&#127944;'],['MLB','Baseball','&#9918;']];
function sportCards(){
  var all=(D.slips||[]).filter(function(s){return inBook(s)&&(!FROM||s.date>=FROM)&&(!TO||s.date<=TO);});
  return '<div class="mpt-sports">'+SPORTS.map(function(p){
    var a=all.filter(function(s){return !p[0]||s.legs.some(function(l){return l.sport===p[0];});}),r=stats(a),n=r.w+r.l;
    return '<button type="button" class="mpt-sport'+(SPT===p[0]?' on':'')+'" aria-pressed="'+(SPT===p[0])+'" onclick="mptSet(\'sport\',\''+p[0]+'\')">'
      +'<span class="nm">'+p[2]+' '+p[1]+'</span><span class="pl '+cl(r.net)+'">'+sgn(r.net)+'</span>'
      +'<span class="sm">'+r.w+'W - '+r.l+'L'+(r.p?' - '+r.p+'P':'')+(n?' &middot; '+(r.w/n*100).toFixed(1)+'%':'')+'</span>'
      +'<span class="sm">ROI '+(r.risk?(r.net>0?'+':'')+(r.net/r.risk*100).toFixed(1)+'%':'-')+' &middot; '+a.length+' bet'+(a.length===1?'':'s')+(r.pe?' &middot; '+r.pe+' pending':'')+'</span></button>';
  }).join('')+'</div>';
}

/* ── tracker screen ── */
var ST='ALL',Q='',SORT='new',RANGE='all',OPEN='',EDIT='',FORM=null,CHECKED='',BUSY=false;
var PAGES=[['dash','Overview'],['hist','My Bets'],['cal','Calendar'],['bank','My Bank'],['rep','Reports']];
var MARKETS={NBA:['Points','Rebounds','Assists','3-Pointers','Pts+Reb+Ast','Pts+Reb','Pts+Ast','Reb+Ast','Blocks','Steals','Double Double'],
  NHL:['Shots on Goal','Points','Goals','Assists','Goalie Saves','Power Play Points','Plus/Minus'],
  NFL:['Pass Yds','Pass TDs','Completions','Pass Att','INT Thrown','Rush Yds','Rush Att','RB Total Yds','Rec Yds','Receptions','Anytime TD','Pass+Rush Yds','Longest Pass','Longest Rec','Longest Rush','Tackles+Ast','Solo Tackles','Tackle Assists','Sacks','Def INT','Kick Pts','FG Made'],
  MLB:['Hits','Total Bases','Runs','RBI','H+R+RBI','Home Runs','Batter Walks','Strikeouts','Pitcher Ks','Pitcher Outs','Hits Allowed','Earned Runs','Walks Allowed']};
function list(){return (D.slips||[]).filter(function(s){
  return inBook(s)&&(!FROM||s.date>=FROM)&&(!TO||s.date<=TO)&&(!SPT||s.legs.some(function(l){return l.sport===SPT;}));}).sort(function(x,y){return x.date<y.date?1:x.date>y.date?-1:0;});}
function open_(s){return s.result==='PENDING'||s.profit==null;}
function stats(a){
  var r={w:0,l:0,p:0,pe:0,net:0,risk:0,pending:0,today:0,units:0,odds:0,no:0,stake:0};
  a.forEach(function(s){
    r.stake+=s.stake;
    if(s.odds){r.odds+=dec(s.odds);r.no++;}
    if(s.result==='PENDING'||s.profit==null){r.pe++;r.pending+=s.stake;return;}
    if(s.result==='WIN')r.w++;else if(s.result==='LOSS')r.l++;else r.p++;
    r.net+=s.profit;if(s.result!=='PUSH'&&s.result!=='VOID')r.risk+=s.stake;
    if(s.date===D.today)r.today+=s.profit;
  });
  return r;
}
function tile(k,v,s,c){return '<div class="mpt-tile"><div class="k">'+k+'</div><div class="v '+(c||'')+'">'+v+'</div><div class="s">'+s+'</div></div>';}
function roi(r){return r.risk?(r.net>0?'+':'')+(r.net/r.risk*100).toFixed(1)+'%':'-';}
function rate(r){var n=r.w+r.l;return n?(r.w/n*100).toFixed(1)+'%':'-';}
function rec(r){return r.w+'-'+r.l+(r.p?'-'+r.p:'');}
function toWin(s){return s.odds?s.stake*(dec(s.odds)-1):null;}
function streak(a){
  var t='',n=0,done=a.filter(function(s){return !open_(s)&&(s.result==='WIN'||s.result==='LOSS');});
  for(var i=0;i<done.length;i++){if(!t)t=done[i].result;if(done[i].result!==t)break;n++;}
  return n?{n:n,win:t==='WIN'}:null;
}
function tiles(a){
  var r=stats(a),k=streak(a),b=BK?bankNow(BK):(bankBooks().length?bankTotal():null);
  var bank=b?tile(BK?esc(BK)+' bank':'My bank',money(b.now),'Available '+money(b.free),cl(b.net))
    :'<button type="button" class="mpt-tile mpt-tap" onclick="mptSet(\'tab\',\'bank\')"><span class="k">My bank</span><span class="v">Set up</span><span class="s">Tap to enter your starting bank</span></button>';
  return '<div class="mpt-tiles mpt-hero">'+bank
    +tile('Profit',sgn(r.net),'Today '+sgn(r.today),cl(r.net))
    +tile('ROI',roi(r),'On '+money(r.risk)+' settled',cl(r.net))
    +tile('Win rate',rate(r),rec(r)+' record')
    +'</div><div class="mpt-tiles mpt-mini">'
    +tile('Open bets',String(r.pe),money(r.pending)+' in play')
    +tile('Streak',k?(k.win?'W':'L')+k.n:'-',k?(k.win?'Wins':'Losses')+' in a row':'No results yet',k?(k.win?'mpt-up':'mpt-dn'):'')
    +tile('Units',(r.net>0?'+':'')+(r.net/(D.unit||1)).toFixed(1),'1 unit = '+money(D.unit),cl(r.net))
    +tile('Average odds',r.no?am(amer(r.odds/r.no)):'-',a.length?'Avg bet '+money(r.stake/a.length):'No bets yet')
    +'</div>';
}
function bucket(d){
  if(GRP==='month')return d.slice(0,7);
  if(GRP==='week'){var x=new Date(d+'T12:00:00');x.setDate(x.getDate()-((x.getDay()+6)%7));return x.getFullYear()+'-'+('0'+(x.getMonth()+1)).slice(-2)+'-'+('0'+x.getDate()).slice(-2);}
  return d;
}
function chart(a){
  var m={};a.forEach(function(s){if(!open_(s)){var k=bucket(s.date);m[k]=(m[k]||0)+s.profit;}});
  var keys=Object.keys(m).sort().slice(-60);
  var h='<div class="mpt-card"><div class="mpt-top"><h4>Profit over time</h4><select aria-label="Chart period" onchange="mptSet(\'grp\',this.value)">'
    +['day|Daily','week|Weekly','month|Monthly'].map(function(o){var p=o.split('|');return '<option value="'+p[0]+'"'+(GRP===p[0]?' selected':'')+'>'+p[1]+'</option>';}).join('')+'</select></div>';
  if(!keys.length)return h+'<div class="mpt-empty">Your chart starts after your first result.</div></div>';
  var run=[],t=0;keys.forEach(function(k){t+=m[k];run.push(t);});
  var W=1000,H=200,hi=Math.max.apply(null,run.concat([0])),lo=Math.min.apply(null,run.concat([0])),span=(hi-lo)||1,step=W/keys.length;
  function y(v){return 6+(hi-v)/span*(H-12);}
  var pts=run.map(function(v,i){return (i*step+step/2).toFixed(1)+','+y(v).toFixed(1);});
  h+='<div class="mpt-note">Running total <b class="'+cl(t)+'">'+sgn(t)+'</b></div><svg viewBox="0 0 '+W+' '+H+'" preserveAspectRatio="none" class="mpt-svg">'
    +'<line x1="0" x2="'+W+'" y1="'+y(0)+'" y2="'+y(0)+'" stroke="#c29530" stroke-width="1" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>'
    +'<polyline fill="none" stroke="#c29530" stroke-width="3" vector-effect="non-scaling-stroke" points="'+(pts.length>1?pts.join(' '):'0,'+y(0)+' '+pts[0])+'"/></svg>';
  var max=Math.max.apply(null,keys.map(function(k){return Math.abs(m[k]);}))||1,bw=Math.max(2,Math.min(40,step*.7));
  h+='<div class="mpt-note">Each '+GRP+': green won, red lost</div><svg viewBox="0 0 '+W+' 100" preserveAspectRatio="none" class="mpt-svg mpt-bars">';
  keys.forEach(function(k,i){var v=m[k],ph=Math.abs(v)/max*46;h+='<rect x="'+(i*step+(step-bw)/2)+'" y="'+(v>=0?50-ph:50)+'" width="'+bw+'" height="'+Math.max(1,ph)+'" fill="'+(v>=0?'#4ade80':'#f87171')+'"><title>'+k+': '+sgn(v)+'</title></rect>';});
  return h+'</svg><div class="mpt-top mpt-note"><span>'+keys[0]+'</span><span>'+keys[keys.length-1]+'</span></div></div>';
}
function badge(r){var t={WIN:'Won',LOSS:'Lost',PUSH:'Push',VOID:'Void',PENDING:'Open'}[r]||r;return '<span class="mpt-badge '+String(r).toLowerCase()+'">'+t+'</span>';}
function tag(r){return '<span class="mpt-tag '+(r==='WIN'?'mpt-up':r==='LOSS'?'mpt-dn':'')+'">'+r+'</span>';}
function legText(l){return [l.side,l.line==null?'':l.line,l.market].join(' ').replace(/\s+/g,' ').trim();}
function bet(s){
  var pend=open_(s),w=toWin(s),shown=OPEN===s.id;
  var h='<div class="mpt-bet '+String(s.result).toLowerCase()+'"><div class="h"><span>'+badge(s.result)+' <b>'+(s.legs.length>1?s.legs.length+'-leg parlay':'Single')+'</b> <span class="mpt-odds">'+am(s.odds)+'</span></span><span class="mpt-when">'+esc(s.date)+' &middot; '+esc(s.book)+'</span></div>'
    +s.legs.map(function(l){return '<div class="mpt-leg"><div>'+(window.mpaPlBtn?window.mpaPlBtn(l):'<b>'+esc(l.name)+'</b>')+' <span class="mpt-sp">'+esc(l.sport)+(l.team?' &middot; '+esc(l.team)+(l.opp?' vs '+esc(l.opp):''):'')+'</span><div>'+esc(legText(l))+' &middot; '+am(l.odds)+'</div></div>'
      +(l.result&&l.result!=='PENDING'?'<div class="mpt-legr">'+badge(l.result)+(l.actual!=null?'<small>Actual '+l.actual+'</small>':'')+'</div>':'')+'</div>';}).join('')
    +'<div class="mpt-foot"><div><span>Bet</span><b>'+money(s.stake)+'</b></div>'
    +'<div><span>'+(pend?'To win':'Returned')+'</span><b>'+(pend?(w==null?'-':money(w)):money(Math.max(0,s.stake+s.profit)))+'</b></div>'
    +'<div><span>'+(pend?'Total payout':'Profit')+'</span><b class="'+(pend?'':cl(s.profit))+'">'+(pend?(w==null?'-':money(s.stake+w)):sgn(s.profit))+'</b></div>'
    +'<button type="button" class="mpt-btn" aria-expanded="'+shown+'" onclick="mptOpenBet(\''+s.id+'\')">'+(shown?'Done':'Edit')+'</button></div>'
    +(s.source?'<div class="mpt-src">'+esc(s.source)+'</div>':'');
  if(shown){
    h+='<div class="mpt-manage"><div class="mpt-row"><label>Bet ($)<input type="number" min="0.01" step="0.01" id="mptEditStake" value="'+s.stake+'" style="width:120px"></label>'
      +'<label>Odds you got<input type="text" inputmode="numeric" id="mptEditOdds" value="'+(s.odds==null?'':am(s.odds))+'" style="width:110px"></label>'
      +'<button type="button" class="mpt-btn gold" onclick="mptEdit(\''+s.id+'\')">Save changes</button>'
      +'<label>Sportsbook<select onchange="mptBook(\''+s.id+'\',this.value)">'+allBooks().map(function(k){return '<option'+(s.book===k?' selected':'')+'>'+esc(k)+'</option>';}).join('')+'</select></label></div>'
      +'<div class="mpt-acts">'+[['WIN','Mark won'],['LOSS','Mark lost'],['PUSH','Mark push']].map(function(r){return '<button type="button" class="mpt-btn" onclick="mptMark(\''+s.id+'\',\''+r[0]+'\')">'+r[1]+'</button>';}).join('')
      +(s.manual?'<button type="button" class="mpt-btn" onclick="mptMark(\''+s.id+'\',\'PENDING\')">Auto grade</button>':'')
      +'<button type="button" class="mpt-btn mpt-del" onclick="mptDel(\''+s.id+'\')">Delete bet</button></div></div>';
  }
  return h+'</div>';
}
function bets(a){
  if(!a.length)return '<div class="mpt-card mpt-empty"><b>No bets here yet.</b><div>Tap <b>Track Bet</b> on any pick, or add one yourself.</div><button type="button" class="mpt-btn gold" onclick="mptNew()">+ Add a bet</button></div>';
  return '<div class="mpt-list">'+a.slice(0,SHOWN).map(bet).join('')+'</div>'+(a.length>SHOWN?'<div class="mpt-acts"><button type="button" class="mpt-btn gold" onclick="mptMore()">Show more ('+(a.length-SHOWN)+')</button></div>':'');
}
function narrowed(a){
  var q=norm(Q);
  var r=a.filter(function(s){
    if(ST==='OPEN'&&!open_(s))return false;
    if(ST!=='ALL'&&ST!=='OPEN'&&(open_(s)||(ST==='PUSH'?s.result!=='PUSH'&&s.result!=='VOID':s.result!==ST)))return false;
    return !q||norm(s.legs.map(function(l){return [l.name,l.team,l.opp,l.market].join(' ');}).join(' ')+' '+s.book).indexOf(q)>=0;
  });
  if(SORT==='old')r.reverse();
  else if(SORT==='profit')r.sort(function(x,y){return (y.profit||0)-(x.profit||0);});
  else if(SORT==='stake')r.sort(function(x,y){return y.stake-x.stake;});
  return r;
}
function history(a){
  var n={ALL:a.length,OPEN:0,WIN:0,LOSS:0,PUSH:0};
  a.forEach(function(s){if(open_(s))n.OPEN++;else if(s.result==='WIN'||s.result==='LOSS')n[s.result]++;else n.PUSH++;});
  return '<div class="mpt-chips">'+[['ALL','All'],['OPEN','Open'],['WIN','Won'],['LOSS','Lost'],['PUSH','Push']].map(function(p){return '<button type="button" class="mpt-btn'+(ST===p[0]?' gold':'')+'" aria-pressed="'+(ST===p[0])+'" onclick="mptSet(\'st\',\''+p[0]+'\')">'+p[1]+' ('+n[p[0]]+')</button>';}).join('')+'</div>'
    +'<div class="mpt-row"><label class="mpt-grow">Search<input type="search" value="'+esc(Q)+'" placeholder="Player, team, market or sportsbook" oninput="mptFind(this.value)"></label>'
    +'<label>Sort<select onchange="mptSet(\'sort\',this.value)">'+[['new','Newest first'],['old','Oldest first'],['profit','Biggest win first'],['stake','Biggest bet first']].map(function(o){return '<option value="'+o[0]+'"'+(SORT===o[0]?' selected':'')+'>'+o[1]+'</option>';}).join('')+'</select></label></div>'
    +'<div id="mptFound">'+bets(narrowed(a))+'</div>';
}
function calendar(a){
  if(!MONTH)MONTH=D.today.slice(0,7);
  var y=+MONTH.slice(0,4),mo=+MONTH.slice(5,7),days=new Date(y,mo,0).getDate(),lead=new Date(y,mo-1,1).getDay(),m={},n={},total=0;
  a.forEach(function(s){if(s.date.slice(0,7)!==MONTH)return;n[s.date]=(n[s.date]||0)+1;if(!open_(s)){m[s.date]=(m[s.date]||0)+s.profit;total+=s.profit;}});
  var h='<div class="mpt-card"><div class="mpt-top"><button type="button" class="mpt-btn" onclick="mptMonth(-1)">&#8249; Previous</button><b>'+new Date(y,mo-1,1).toLocaleString('en-US',{month:'long',year:'numeric'})+' <span class="'+cl(total)+'">'+sgn(total)+'</span></b><button type="button" class="mpt-btn" onclick="mptMonth(1)">Next &#8250;</button></div><div class="mpt-cal" style="margin-top:10px">'
    +['Sun','Mon','Tue','Wed','Thu','Fri','Sat'].map(function(d){return '<div class="mpt-dow">'+d+'</div>';}).join('');
  for(var i=0;i<lead;i++)h+='<div></div>';
  for(var d=1;d<=days;d++){var k=MONTH+'-'+('0'+d).slice(-2);
    h+='<button type="button" class="mpt-day'+(n[k]?' has':'')+(DAY===k?' sel':'')+(m[k]>0?' won':m[k]<0?' lost':'')+'" onclick="mptSet(\'day\',\''+k+'\')">'+d+(m[k]!=null?'<div class="'+cl(m[k])+'">'+(m[k]>0?'+':'')+Math.round(m[k])+'</div>':'')+(n[k]?'<div>'+n[k]+' bet'+(n[k]>1?'s':'')+'</div>':'')+'</button>';}
  h+='</div><div class="mpt-note">Tap a day to see its bets.</div></div>';
  if(DAY&&DAY.slice(0,7)===MONTH)h+=bets(a.filter(function(s){return s.date===DAY;}));
  return h;
}
function groups(a,keys){
  var g={};a.forEach(function(s){keys(s).forEach(function(k){(g[k]=g[k]||[]).push(s);});});
  return Object.keys(g).map(function(k){var r=stats(g[k]);r.name=k;r.n=g[k].length;return r;}).sort(function(x,y){return y.net-x.net;});
}
function table(title,head,rows){
  if(!rows.length)return '';
  return '<div class="mpt-card"><h4>'+title+'</h4><div style="overflow-x:auto"><table class="mpt-perf"><tr><th>'+head+'</th><th>Bets</th><th>W-L</th><th>Win %</th><th>Profit</th><th>ROI</th></tr>'
    +rows.map(function(r){return '<tr><td>'+esc(r.name)+'</td><td>'+r.n+'</td><td>'+rec(r)+'</td><td>'+rate(r)+'</td><td class="'+cl(r.net)+'">'+sgn(r.net)+'</td><td class="'+cl(r.net)+'">'+roi(r)+'</td></tr>';}).join('')+'</table></div></div>';
}
function analytics(a){
  var done=a.filter(function(s){return !open_(s);}).reverse(),w=0,l=0,bw=0,bl=0,best=null,worst=null;
  done.forEach(function(s){
    if(s.result==='WIN'){w++;l=0;bw=Math.max(bw,w);}else if(s.result==='LOSS'){l++;w=0;bl=Math.max(bl,l);}
    if(!best||s.profit>best.profit)best=s;if(!worst||s.profit<worst.profit)worst=s;
  });
  if(!a.length)return bets(a);
  var names={NBA:'Basketball',NFL:'Football',NHL:'Hockey',MLB:'Baseball'};
  function uniq(x){return x.filter(function(v,i){return x.indexOf(v)===i;});}
  var who=function(s){return s?s.date+' &middot; '+esc(s.legs.map(function(x){return x.name;}).join(', ')).slice(0,60):'No results yet';};
  return '<div class="mpt-acts" style="margin-bottom:4px"><button type="button" class="mpt-btn gold" onclick="mptExport()">&#11015; Download my bets (spreadsheet)</button></div>'
    +'<div class="mpt-tiles">'
    +tile('Best win streak',bw,'Wins in a row','mpt-up')
    +tile('Worst loss streak',bl,'Losses in a row','mpt-dn')
    +tile('Biggest win',best&&best.profit>0?sgn(best.profit):'-',who(best&&best.profit>0?best:null),'mpt-up')
    +tile('Biggest loss',worst&&worst.profit<0?sgn(worst.profit):'-',who(worst&&worst.profit<0?worst:null),'mpt-dn')
    +'</div>'
    +table('By sport','Sport',groups(a,function(s){var k=uniq(s.legs.map(function(x){return x.sport;}));return [k.length>1?'Multi-sport':(names[k[0]]||k[0])];}))
    +table('By ticket size','Ticket',groups(a,function(s){return [s.legs.length>1?s.legs.length+'-leg parlay':'Single'];}))
    +table('By sportsbook','Sportsbook',groups(a,function(s){return [s.book];}))
    +table('By market (parlays count under each leg)','Market',groups(a,function(s){return uniq(s.legs.map(function(x){return x.market||'Other';}));}))
    +table('By side (parlays count under each leg)','Side',groups(a,function(s){return uniq(s.legs.map(function(x){return x.side||'Other';}));}));
}
function bankPage(){
  return bookBar()+'<div class="mpt-note" style="margin:10px 0">'+(BK?'Showing '+esc(BK)+'. Tap <b>All Books</b> to see every bank.':'Tap a sportsbook to add money, take money out, or change its bank.')+'</div>'+bankPanel()
    +'<div class="mpt-card"><h4>Unit size</h4><div class="mpt-row" style="margin:0"><label>My unit size ($)<input type="number" min="1" step="1" value="'+D.unit+'" style="width:130px" onchange="mptUnit(this.value)"></label><div class="mpt-note">Used to show your profit in units.</div></div></div>';
}
function filters(){
  var day=function(n){var d=new Date((D.today)+'T12:00:00');d.setDate(d.getDate()-n);return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2);};
  var opt=function(v,t,on){return '<option value="'+esc(v)+'"'+(on?' selected':'')+'>'+esc(t)+'</option>';};
  var h='<div class="mpt-row mpt-filters">';
  if(TAB!=='cal')h+='<label>Dates<select onchange="mptRange(this.value)">'+[['all','All time'],['today','Today'],['yday','Yesterday'],['7','Last 7 days'],['30','Last 30 days'],['month','This month'],['custom','Pick dates']].map(function(o){return opt(o[0],o[1],RANGE===o[0]);}).join('')+'</select></label>';
  if(TAB!=='cal'&&RANGE==='custom')h+='<label>From<input type="date" value="'+FROM+'" onchange="mptSet(\'from\',this.value)"></label><label>To<input type="date" value="'+TO+'" onchange="mptSet(\'to\',this.value)"></label>';
  h+='<label>Sport<select onchange="mptSet(\'sport\',this.value)">'+SPORTS.map(function(p){return opt(p[0],p[1],SPT===p[0]);}).join('')+'</select></label>'
    +'<label>Sportsbook<select onchange="mptSet(\'book\',this.value)">'+opt('','All books',!BK)+myBooks().map(function(k){return opt(k,k,BK===k);}).join('')+'</select></label>';
  if(SPT||BK||RANGE!=='all')h+='<button type="button" class="mpt-btn" onclick="mptReset()">Clear filters</button>';
  return h+'</div>';
}
function formHtml(){
  if(!FORM)return '';
  var opt=function(v,on){return '<option'+(on?' selected':'')+'>'+esc(v)+'</option>';};
  var h='<div class="mpt-card mpt-form"><div class="mpt-top"><h4>Add a bet</h4><button type="button" class="mpt-btn" onclick="mptNew(false)">Cancel</button></div>';
  FORM.legs.forEach(function(g,i){
    var f=function(k){return ' data-leg="'+i+'" data-k="'+k+'"';};
    h+='<div class="mpt-row mpt-legform"><label>Sport<select'+f('sport')+' onchange="mptFormSport()">'+['NBA','NHL','NFL','MLB'].map(function(v){return opt(v,g.sport===v);}).join('')+'</select></label>'
      +'<label class="mpt-grow">Player<input type="text"'+f('name')+' value="'+esc(g.name)+'" placeholder="Full name"></label>'
      +'<label>Team<input type="text" maxlength="4"'+f('team')+' value="'+esc(g.team)+'" placeholder="e.g. '+{NBA:'DEN',NHL:'TOR',NFL:'KC',MLB:'NYY'}[g.sport]+'" style="width:90px"></label>'
      +'<label>Market<select'+f('market')+'>'+MARKETS[g.sport].map(function(v){return opt(v,g.market===v);}).join('')+'</select></label>'
      +'<label>Pick<select'+f('side')+'>'+['OVER','UNDER'].map(function(v){return opt(v,g.side===v);}).join('')+'</select></label>'
      +'<label>Line<input type="number" step="0.5"'+f('line')+' value="'+esc(g.line)+'" style="width:90px"></label>'
      +(FORM.legs.length>1?'<label>Leg odds<input type="text" inputmode="numeric"'+f('odds')+' value="'+esc(g.odds)+'" placeholder="-110" style="width:90px"></label><button type="button" class="mpt-btn" onclick="mptLegDrop('+i+')">Remove leg</button>':'')+'</div>';
  });
  h+='<button type="button" class="mpt-btn" onclick="mptLegAdd()">+ Add another leg (parlay)</button>'
    +'<div class="mpt-row" style="margin-top:12px"><label>Game date<input type="date" data-b="date" value="'+FORM.date+'"></label>'
    +'<label>Sportsbook<input type="text" data-b="book" list="mptBookList" value="'+esc(FORM.book)+'" placeholder="Sportsbook name"><datalist id="mptBookList">'+allBooks().map(function(k){return '<option value="'+esc(k)+'">';}).join('')+'</datalist></label>'
    +'<label>'+(FORM.legs.length>1?'Parlay odds':'Odds')+'<input type="text" inputmode="numeric" data-b="odds" value="'+esc(FORM.odds)+'" placeholder="-110" style="width:110px"></label>'
    +'<label>Bet ($)<input type="number" min="0.01" step="0.01" data-b="stake" value="'+esc(FORM.stake)+'" style="width:110px"></label>'
    +'<button type="button" class="mpt-btn gold" onclick="mptFormSave()">Save bet</button></div>'
    +'<div class="mpt-note">If a bet you typed in does not grade itself, open it in My Bets and mark it won or lost.</div></div>';
  return h;
}
function readForm(){
  if(!FORM)return;
  Array.prototype.forEach.call($('mptBox').querySelectorAll('[data-leg]'),function(e){var g=FORM.legs[+e.getAttribute('data-leg')];if(g)g[e.getAttribute('data-k')]=e.value;});
  Array.prototype.forEach.call($('mptBox').querySelectorAll('[data-b]'),function(e){FORM[e.getAttribute('data-b')]=e.value;});
}
function blankLeg(sport){return {sport:sport,name:'',team:'',market:MARKETS[sport][0],side:'OVER',line:'',odds:''};}
function render(){
  var box=$('mptBox');
  var head='<div class="mpt-head"><div class="mpt-title">My Bet <b>Tracker</b></div><div class="mpt-headacts">'
    +(D?'<button type="button" class="mpt-btn gold mpt-big" onclick="mptGrade()"'+(BUSY?' disabled':'')+'>&#8635; '+(BUSY?'Checking...':'Get Results')+'</button><button type="button" class="mpt-btn mpt-big" onclick="mptNew()">+ Add bet</button>':'')
    +(typeof window.mptClose==='function'?'<button type="button" class="mpt-btn mpt-big" onclick="mptClose()">&#10005; Close</button>':'<a class="mpt-btn mpt-big" href="/dashboard">&#8592; Dashboard</a>')+'</div></div>';
  if(!D){box.innerHTML=head+'<div class="mpt-card">Loading your tracker...</div>';return;}
  var waiting=(D.slips||[]).filter(open_).length;
  var h=head+'<div class="mpt-status">'+(CHECKED||(waiting?waiting+' open bet'+(waiting===1?'':'s')+'. Tap <b>Get Results</b> to check '+(waiting===1?'it.':'them.'):'All your bets are settled.'))+'</div>'
    +'<div class="mpt-tabs" role="tablist">'+PAGES.map(function(p){return '<button type="button" role="tab" aria-selected="'+(TAB===p[0])+'" class="mpt-tab'+(TAB===p[0]?' on':'')+'" onclick="mptSet(\'tab\',\''+p[0]+'\')">'+p[1]+(p[0]==='hist'&&waiting?' <i>'+waiting+'</i>':'')+'</button>';}).join('')+'</div>'
    +formHtml();
  if(TAB==='bank')h+=bankPage();
  else{
    h+=filters();
    var a=list();
    if(TAB==='dash'){
      var op=a.filter(open_);
      h+=tiles(a)+(op.length?'<div class="mpt-sec"><h4>Open bets ('+op.length+')</h4><button type="button" class="mpt-btn" onclick="mptSeeOpen()">See all</button></div><div class="mpt-list">'+op.slice(0,4).map(bet).join('')+'</div>':'')
        +chart(a)+'<div class="mpt-sec"><h4>Results by sport</h4></div>'+sportCards()
        +'<div class="mpt-sec"><h4>Latest results</h4></div>'+bets(a.filter(function(s){return !open_(s);}).slice(0,5));
    }
    else if(TAB==='cal')h+=calendar(a);
    else if(TAB==='rep')h+=analytics(a);
    else h+=history(a);
  }
  box.innerHTML=h;
}
function fail(e){toast(e.message||'Something went wrong.');}
window.mptSet=function(k,v){readForm();if(k==='tab'){TAB=v;SHOWN=60;OPEN='';}else if(k==='from')FROM=v;else if(k==='to')TO=v;else if(k==='sport')SPT=v;else if(k==='book')BK=v;else if(k==='grp')GRP=v;else if(k==='day')DAY=v;else if(k==='st'){ST=v;SHOWN=60;}else if(k==='sort')SORT=v;render();};
window.mptFind=function(v){Q=v;var e=$('mptFound');if(e)e.innerHTML=bets(narrowed(list()));};
window.mptSeeOpen=function(){ST='OPEN';Q='';mptSet('tab','hist');};
window.mptRange=function(v){
  var t=D.today,back=function(n){var d=new Date(t+'T12:00:00');d.setDate(d.getDate()-n);return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2);};
  readForm();RANGE=v;
  if(v==='all'){FROM=TO='';}else if(v==='today'){FROM=TO=t;}else if(v==='yday'){FROM=TO=back(1);}else if(v==='7'){FROM=back(6);TO=t;}else if(v==='30'){FROM=back(29);TO=t;}else if(v==='month'){FROM=t.slice(0,8)+'01';TO=t;}
  render();
};
window.mptReset=function(){readForm();SPT=BK=FROM=TO='';RANGE='all';render();};
window.mptOpenBet=function(id){readForm();OPEN=OPEN===id?'':id;render();};
window.mptNew=function(on){
  if(on===false){FORM=null;render();return;}
  if(!FORM)FORM={legs:[blankLeg(SPT||(typeof SPORT==='string'&&MARKETS[SPORT]?SPORT:'NBA'))],date:D.today,book:BK||myBooks()[0]||'',odds:'',stake:''};
  render();var e=$('mptBox').querySelector('.mpt-form');if(e)e.scrollIntoView({block:'nearest'});
};
window.mptLegAdd=function(){readForm();if(FORM.legs.length<12)FORM.legs.push(blankLeg(FORM.legs[FORM.legs.length-1].sport));render();};
window.mptLegDrop=function(i){readForm();FORM.legs.splice(i,1);render();};
window.mptFormSport=function(){readForm();FORM.legs.forEach(function(g){if(MARKETS[g.sport].indexOf(g.market)<0)g.market=MARKETS[g.sport][0];});render();};
window.mptFormSave=function(){
  readForm();
  var odds=Number(String(FORM.odds).replace('+','')),stake=Number(FORM.stake),multi=FORM.legs.length>1;
  if(FORM.legs.some(function(g){return !norm(g.name)||g.line==='';})){toast('Fill in the player and line for each leg.');return;}
  if(!norm(FORM.book)){toast('Type the sportsbook name.');return;}
  if(!(Math.abs(odds)>=100)){toast('Enter the odds, like -110 or +150.');return;}
  if(!(stake>0)){toast('Enter how much you bet.');return;}
  var legs=FORM.legs.map(function(g){var o=multi?Number(String(g.odds).replace('+','')):odds;
    return {sport:g.sport,date:FORM.date,name:g.name.trim(),team:g.team.trim().toUpperCase(),market:g.market,side:g.side,line:Number(g.line),odds:Math.abs(o)>=100?o:null,book:FORM.book};});
  api('/api/tracker/add',{slips:[{legs:legs,stake:stake,odds:odds,book:FORM.book,source:'Added by hand'}]}).then(function(j){
    if(j.added){FORM=null;toast('Bet saved.');}else toast(j.duplicates?'You already have that bet at that sportsbook.':'That bet could not be saved. Check each box.');
    return load().then(render);}).catch(fail);
};
window.mptExport=function(){
  var cell=function(v){var s=String(v==null?'':v);if(/^[=+@\t]/.test(s)||/^-[^0-9]/.test(s))s="'"+s;return '"'+s.replace(/"/g,'""')+'"';};
  var rows=[['Date','Sportsbook','Type','Picks','Odds','Bet','Result','Profit','Source']].concat(list().map(function(s){
    return [s.date,s.book,s.legs.length>1?s.legs.length+'-leg parlay':'Single',s.legs.map(function(l){return l.name+' '+legText(l)+' ('+l.sport+')';}).join(' / '),s.odds,s.stake,s.result,open_(s)?'':s.profit,s.source||''];}));
  var url=URL.createObjectURL(new Blob([rows.map(function(r){return r.map(cell).join(',');}).join('\r\n')],{type:'text/csv'}));
  var e=document.createElement('a');e.href=url;e.download='my-bets-'+D.today+'.csv';document.body.appendChild(e);e.click();e.remove();setTimeout(function(){URL.revokeObjectURL(url);},2000);
};
window.mptMore=function(){SHOWN+=60;render();};
window.mptMonth=function(n){var d=new Date(+MONTH.slice(0,4),+MONTH.slice(5,7)-1+n,1);MONTH=d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2);DAY='';render();};
function change(body){return api('/api/tracker/update',body).then(load).then(render).catch(fail);}
window.mptUnit=function(v){change({unit:v});};
window.mptBankSave=function(){
  var v=Number($('mptBankStart').value);
  if(!(v>0)){toast('Enter your starting bank first.');return;}
  change({bank:{book:BK,start:v,from:$('mptBankFrom').value,risk:$('mptBankRisk').value}});
};
window.mptBankMove=function(dir){
  var v=Number($('mptBankMove').value);
  if(!(v>0)){toast('Type how much money first.');return;}
  change({bank:{book:BK,move:dir*v}});
};
window.mptBankUndo=function(id){if(confirm('Undo this money change?'))change({bank:{book:BK,unmove:id}});};
window.mptBankRemove=function(){if(confirm('Remove the '+BK+' bank? Your bets stay in the tracker.'))change({bank:{book:BK,clear:true}});};
window.mptBookRemove=function(){if(!confirm('Remove '+BK+' from your books?'))return;var k=BK;BK='';change({bank:{book:k,remove:true}});};
window.mptAddBook=function(v){
  if(!norm(v)){toast('Type a sportsbook name first.');return;}
  api('/api/tracker/update',{bank:{book:v,add:true}}).then(function(j){BK=j.book;return load().then(render);}).catch(fail);
};
window.mptBook=function(id,v){change({id:id,book:v});};
window.mptMark=function(id,r){change({id:id,result:r});};
window.mptDel=function(id){if(confirm('Delete this bet from your tracker?'))change({id:id,delete:true});};
window.mptEdit=function(id){
  var st=$('mptEditStake').value,od=String($('mptEditOdds').value).replace('+','').trim(),b={id:id,stake:st};
  if(!(Number(st)>0)){toast('Enter how much you bet.');return;}
  if(od!=='')b.odds=od;OPEN='';change(b);};
window.mptGrade=function(){
  if(BUSY)return;BUSY=true;readForm();render();
  api('/api/tracker/grade',{},{everywhere:1}).then(function(j){return load().then(function(){
    var left=(D.slips||[]).filter(open_).length;
    CHECKED='Results checked at '+new Date().toLocaleTimeString([], {hour:'numeric',minute:'2-digit'})+': <b>'+j.graded+'</b> bet'+(j.graded===1?'':'s')+' updated, <b>'+left+'</b> still open.'+(j.failed&&j.failed.length?' Could not check '+esc(j.failed.join(', '))+'.':'');
    BUSY=false;readForm();render();});}).catch(function(e){BUSY=false;render();fail(e);});
};

var want=(new URLSearchParams(location.search).get('sport')||'').toUpperCase();
if(['NHL','NBA','NFL','MLB'].indexOf(want)>=0)SPT=want;
render();
load().then(render).catch(function(e){$('mptBox').innerHTML='<div class="mpt-card">'+esc(e.message)+'</div><div class="mpt-acts"><button type="button" class="mpt-btn gold" onclick="location.reload()">Try again</button></div>';});
})();
</script>
"""
_HUB_STRIP = r"""
  <div class="mpt-box" style="margin:28px 0 0">
    <div class="mpt-top"><div class="mpt-title">My <b>Records</b></div><a class="mpt-btn gold" href="/tracker">&#128200; Open Bet Tracker</a></div>
    <div id="mptStrip"><div class="mpt-card">Loading your records...</div></div>
  </div>
<script>
(function(){
var D=null,TAB='dash',FROM='',TO='',SPT='',BK='',GRP='day',MONTH='',DAY='',SHOWN=60;
function $(id){return document.getElementById(id);}
function esc(v){return String(v==null?'':v).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function money(v){var n=Number(v)||0;return (n<0?'-$':'$')+Math.abs(n).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});}
function sgn(v){return (v>0?'+':'')+money(v);}
function am(o){return o==null?'-':(o>0?'+':'')+o;}
function cl(v){return v>0?'mpt-up':v<0?'mpt-dn':'';}
function dec(o){return 1+(o>0?o/100:100/Math.abs(o));}
function amer(d){return d>=2?Math.round((d-1)*100):Math.round(-100/(d-1));}
function today(){var d=new Date();return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2);}
function api(path,body,extra){
  var q=new URLSearchParams(location.search),p=new URLSearchParams(extra||{}),h={};
  var t=q.get('token')||'';try{t=t||localStorage.getItem('__mpa_token')||'';}catch(x){}
  if(q.get('admin'))p.set('admin',q.get('admin'));
  if(t)h['Authorization']='Bearer '+t;
  var o={headers:h,cache:'no-store'};
  if(body!==undefined){o.method='POST';h['Content-Type']='application/json';o.body=JSON.stringify(body);}
  var s=p.toString();
  return fetch(path+(s?'?'+s:''),o).then(function(r){return r.json().catch(function(){return {};}).then(function(j){
    if(r.status===401){location.href='/login';}
    if(!r.ok)throw new Error(j.detail||'Something went wrong. Please try again.');return j;});});
}
function toast(msg){var t=document.createElement('div');t.className='mpt-toast';t.textContent=msg;document.body.appendChild(t);setTimeout(function(){t.remove();},3500);}
function load(){return api('/api/tracker').then(function(j){D=j;});}

/* ── bank ── */
var PCT={1:1.5,2:1,3:0.5,4:0.4,5:0.25},RISK={safe:0.5,standard:1,aggressive:2};
var KNOWN=['bet365','DraftKings','FanDuel','BetMGM','Caesars','theScore','bet99','BetRivers','Bally Bet'];
var ALIAS={williamhill:'Caesars',williamhillus:'Caesars',thescorebet:'theScore',espnbet:'theScore',bally:'Bally Bet',ballybet:'Bally Bet'};
function norm(v){return String(v||'').toLowerCase().replace(/[^a-z0-9\u00c0-\u024f]/g,'');}
function myBooks(){
  var seen={};
  Object.keys((D&&D.banks)||{}).forEach(function(k){seen[k]=1;});
  ((D&&D.slips)||[]).forEach(function(s){seen[s.book]=1;});
  return Object.keys(seen).sort(function(a,b){return (b==='bet365')-(a==='bet365')||a.localeCompare(b);});
}
function bookOf(name){
  var clean=String(name||'').replace(/\([^)]*\)/g,' ').trim().replace(/\bCA\s*-?\s*ON\b\s*$/i,'').replace(/[^a-zA-Z0-9\u00c0-\u024f .&+-]/g,'').replace(/\s+/g,' ').trim().slice(0,30).trim(),k=norm(clean);
  if(!k||/^(sportsbook|bookunavailable$|unknown$|na$)/.test(k))return 'Other';
  var hit=myBooks().concat(KNOWN).filter(function(b){return norm(b)===k;})[0];
  return hit||ALIAS[k]||clean;
}
function allBooks(){var m=myBooks();return m.concat(KNOWN.filter(function(k){return m.indexOf(k)<0;}));}
function betsAt(k){return ((D&&D.slips)||[]).filter(function(s){return s.book===k;});}
function inBook(s){return !BK||s.book===BK;}
function bankNow(book){
  var b=D&&D.banks&&D.banks[book];if(!b||!b.start)return null;
  var net=0,pend=0;
  (D.slips||[]).forEach(function(s){
    if(s.book!==book||s.date<b.from)return;
    if(s.result==='PENDING'||s.profit==null)pend+=s.stake;else net+=s.profit;
  });
  var moves=(b.moves||[]).filter(function(m){return m.date>=b.from;}),moved=moves.reduce(function(t,m){return t+Number(m.amount||0);},0);
  return {start:b.start,from:b.from,risk:b.risk||'standard',net:net,pending:pend,moves:moves,moved:moved,now:b.start+moved+net,free:b.start+moved+net-pend};
}
function pctFor(n,risk){return PCT[Math.min(5,Math.max(1,n))]*RISK[risk||'standard'];}
function recStake(n,book){
  var b=bankNow(book);if(!b||b.now<=0)return null;
  return Math.max(1,Math.round(b.now*pctFor(n,b.risk))/100);
}
function bankBooks(){return myBooks().filter(function(k){return bankNow(k);});}
function bankTotal(){
  var t={start:0,net:0,pending:0,moved:0,now:0,free:0};
  bankBooks().forEach(function(k){var b=bankNow(k);t.start+=b.start;t.net+=b.net;t.pending+=b.pending;t.moved+=b.moved;t.now+=b.now;t.free+=b.free;});
  return t;
}
function record(a){var r=stats(a);return r.w+'W - '+r.l+'L &middot; '+sgn(r.net);}
function bookBar(){
  var mine=myBooks(),left=KNOWN.filter(function(k){return mine.indexOf(k)<0;});
  return '<div class="mpt-books">'+[''].concat(mine).map(function(k){
    var b=k?bankNow(k):null,top=k?(b?'Bank '+money(b.now):'No bank yet'):(bankBooks().length?'Bank '+money(bankTotal().now):'Every book');
    return '<button type="button" class="mpt-book'+(BK===k?' on':'')+'" aria-pressed="'+(BK===k)+'" onclick="mptSet(\'book\',\''+esc(k)+'\')">'+(esc(k)||'All Books')+'<small>'+top+'</small><small>'+record(k?betsAt(k):(D.slips||[]))+'</small></button>';
  }).join('')+'</div>'
  +'<div class="mpt-newbook"><input type="text" id="mptNewBook" maxlength="30" aria-label="Sportsbook name" placeholder="Type any sportsbook name"><button type="button" class="mpt-btn gold" onclick="mptAddBook($(\'mptNewBook\').value)">+ Add book</button></div>'
  +(left.length?'<div class="mpt-newbook">'+left.map(function(k){return '<button type="button" class="mpt-btn" onclick="mptAddBook(\''+k+'\')">+ '+k+'</button>';}).join('')+'</div>':'');
}
function bankTiles(b){
  var base=b.start+b.moved>0?b.start+b.moved:b.start,inout=b.moved?' &middot; '+(b.moved>0?'added ':'took out ')+money(Math.abs(b.moved)):'';
  return '<div class="mpt-tiles">'
    +tile('Current bank',money(b.now),'Started with '+money(b.start)+inout,cl(b.net))
    +tile('Profit since start',sgn(b.net),(b.from?'Since '+esc(b.from)+' &middot; ':'')+(base?(b.net>0?'+':'')+(b.net/base*100).toFixed(1)+'%':''),cl(b.net))
    +tile('In play',money(b.pending),'Pending bets')
    +tile('Available',money(b.free),'Bank less pending')
    +'</div>';
}
function bankPanel(){
  var h='<div class="mpt-card mpt-bank"><h4>&#127974; '+(BK?esc(BK)+' Bank':'My Banks &middot; All Books')+'</h4>';
  if(!BK){
    var mine=myBooks(),banked=bankBooks();
    if(!mine.length)return h+'<div>Add each sportsbook you use above, then tap it to enter its starting bank.</div></div>';
    if(banked.length)h+=bankTiles(bankTotal());
    else h+='<div>Tap a book to enter its starting bank.</div>';
    h+='<div style="overflow-x:auto;margin-top:12px"><table class="mpt-perf"><tr><th>Sportsbook</th><th>W-L</th><th>Profit</th><th>ROI</th><th>Started</th><th>Current</th><th>In play</th><th>Bet per single</th></tr>';
    mine.forEach(function(k){var b=bankNow(k),r=recStake(1,k),t=stats(betsAt(k));
      h+='<tr><td><button type="button" class="mpt-btn" onclick="mptSet(\'book\',\''+esc(k)+'\')">'+esc(k)+'</button></td><td>'+t.w+'-'+t.l+'</td><td class="'+cl(t.net)+'">'+sgn(t.net)+'</td><td class="'+cl(t.net)+'">'+(t.risk?(t.net>0?'+':'')+(t.net/t.risk*100).toFixed(1)+'%':'-')+'</td><td>'+(b?money(b.start):'-')+'</td><td>'+(b?money(b.now):'-')+'</td><td>'+money(t.pending)+'</td><td>'+(r==null?'-':money(r))+'</td></tr>';});
    h+='</table></div>';
    var loose=(D.slips||[]).filter(function(s){return banked.indexOf(s.book)<0;}).length;
    if(banked.length&&loose)h+='<div style="color:#c29530;font-size:.78rem;font-weight:800;margin-top:8px">'+loose+' bet'+(loose===1?' is':'s are')+' at a book with no bank saved, so not in the bank totals.</div>';
    return h+'</div>';
  }
  var b=bankNow(BK);
  function inputs(start,from,risk,label){
    return '<div class="mpt-row"><label>Starting bank ($)<input type="number" min="1" step="1" id="mptBankStart" value="'+start+'" style="width:140px"></label>'
      +'<label>Start date<input type="date" id="mptBankFrom" value="'+from+'"></label>'
      +'<label>Bet size style<select id="mptBankRisk">'+['safe|Safe (half size)','standard|Standard','aggressive|Aggressive (double)'].map(function(o){var p=o.split('|');return '<option value="'+p[0]+'"'+(risk===p[0]?' selected':'')+'>'+p[1]+'</option>';}).join('')+'</select></label>'
      +'<button type="button" class="mpt-btn gold" onclick="mptBankSave()">'+label+'</button>'
      +(b?'<button type="button" class="mpt-btn" onclick="mptBankRemove()">Remove this bank</button>':'')
      +(betsAt(BK).length?'':'<button type="button" class="mpt-btn" onclick="mptBookRemove()">Remove this book</button>')+'</div>';
  }
  if(!b)return h+'<div>Enter your starting bank at '+esc(BK)+' to see its running balance and how much to bet on each ticket.</div>'+inputs('',D.today,'standard','Save bank')+'</div>';
  var moneyRow='<div class="mpt-row" style="margin-top:12px"><label>Money you put in or took out ($)<input type="number" min="0.01" step="0.01" id="mptBankMove" style="width:160px"></label>'
    +'<button type="button" class="mpt-btn gold" onclick="mptBankMove(1)">+ Add money</button><button type="button" class="mpt-btn" onclick="mptBankMove(-1)">Take money out</button></div>'
    +b.moves.slice().reverse().map(function(m){return '<div style="margin-top:6px">'+esc(m.date)+' &middot; '+(m.amount>0?'Added ':'Took out ')+money(Math.abs(m.amount))+' <button type="button" class="mpt-btn" onclick="mptBankUndo(\''+esc(m.id)+'\')">Undo</button></div>';}).join('');
  h+=bankTiles(b)+moneyRow+'<h4 style="margin-top:14px">Recommended bet size</h4><div style="overflow-x:auto"><table class="mpt-perf"><tr><th>Ticket</th><th>% of bank</th><th>Bet</th></tr>';
  [1,2,3,4,5].forEach(function(n){
    var s=recStake(n,BK);
    h+='<tr><td>'+(n===1?'Single':n+'-leg parlay'+(n===5?' or more':''))+'</td><td>'+(Math.round(pctFor(n,b.risk)*100)/100)+'%</td><td>'+(s==null?'-':money(s))+'</td></tr>';
  });
  return h+'</table></div>'+inputs(b.start,esc(b.from),b.risk,'Update bank')+'</div>';
}
var SPORTS=[['','All Sports','&#127942;'],['NHL','Hockey','&#127954;'],['NBA','Basketball','&#127936;'],['NFL','Football','&#127944;'],['MLB','Baseball','&#9918;']];
function sportCards(){
  var all=(D.slips||[]).filter(function(s){return inBook(s)&&(!FROM||s.date>=FROM)&&(!TO||s.date<=TO);});
  return '<div class="mpt-sports">'+SPORTS.map(function(p){
    var a=all.filter(function(s){return !p[0]||s.legs.some(function(l){return l.sport===p[0];});}),r=stats(a),n=r.w+r.l;
    return '<button type="button" class="mpt-sport'+(SPT===p[0]?' on':'')+'" aria-pressed="'+(SPT===p[0])+'" onclick="mptSet(\'sport\',\''+p[0]+'\')">'
      +'<span class="nm">'+p[2]+' '+p[1]+'</span><span class="pl '+cl(r.net)+'">'+sgn(r.net)+'</span>'
      +'<span class="sm">'+r.w+'W - '+r.l+'L'+(r.p?' - '+r.p+'P':'')+(n?' &middot; '+(r.w/n*100).toFixed(1)+'%':'')+'</span>'
      +'<span class="sm">ROI '+(r.risk?(r.net>0?'+':'')+(r.net/r.risk*100).toFixed(1)+'%':'-')+' &middot; '+a.length+' bet'+(a.length===1?'':'s')+(r.pe?' &middot; '+r.pe+' pending':'')+'</span></button>';
  }).join('')+'</div>';
}

function stats(a){
  var r={w:0,l:0,p:0,pe:0,net:0,risk:0,pending:0,today:0,units:0,odds:0,no:0,stake:0};
  a.forEach(function(s){
    r.stake+=s.stake;
    if(s.odds){r.odds+=dec(s.odds);r.no++;}
    if(s.result==='PENDING'||s.profit==null){r.pe++;r.pending+=s.stake;return;}
    if(s.result==='WIN')r.w++;else if(s.result==='LOSS')r.l++;else r.p++;
    r.net+=s.profit;if(s.result!=='PUSH'&&s.result!=='VOID')r.risk+=s.stake;
    if(s.date===D.today)r.today+=s.profit;
  });
  return r;
}

window.mptSet=function(k,v){location.href='/tracker'+(v?'?sport='+v:'');};
load().then(function(){var h='',mine=myBooks();if(mine.length){var some=mine.some(function(k){return bankNow(k);});h='<div class="mpt-card">&#127974; '+(some?'All books: current bank <b>'+money(bankTotal().now)+'</b>':'My sportsbooks')+mine.map(function(k){var b=bankNow(k),r=stats(betsAt(k));return '<div style="margin-top:4px">'+esc(k)+': '+r.w+'W - '+r.l+'L &middot; '+sgn(r.net)+(b?' &middot; Bank <b>'+money(b.now)+'</b> &middot; Bet per single <b>'+money(recStake(1,k)||0)+'</b>':'')+'</div>';}).join('')+'</div>';}$('mptStrip').innerHTML=h+sportCards();}).catch(function(e){$('mptStrip').innerHTML='<div class="mpt-card">'+esc(e.message)+'</div>';});
})();
</script>
"""

_HUB_NAV = """
<nav>
  <a href="/dashboard" class="brand">
    <img src="https://moneypicksarena.com/logo.png" alt="Money Picks Arena"/>
    <span class="brand-text"><span class="m">Money </span><span class="p">Picks </span><span class="a">Arena</span></span>
  </a>
  <div class="nav-links">
    <a href="/dashboard" class="nav-link">Dashboard</a>
    <a href="/logout" class="nav-link">Logout</a>
  </div>
</nav>
"""


@app.get("/tracker", response_class=_ThemedHTML)
async def hub_tracker_page(request: Request):
    if not get_user(request):
        return RedirectResponse(url="/login")
    return BASE_STYLE + _HUB_TRACKER_CSS + _HUB_NAV + _HUB_TRACKER_BODY
# ═══ END HUB BET TRACKER ═══

# ── Logout ─────────────────────────────────────────────────────────────────────
@app.get("/logout")
async def logout(request: Request):
    sid = request.cookies.get("sid")
    if sid and sid in SESSIONS:
        del SESSIONS[sid]
    # Send users to the branded landing page (custom domain) to log in again,
    # not the raw onrender.com URL. NOTE: the apex domain (no "www") is the one
    # that resolves; the "www." subdomain is not configured.
    resp = RedirectResponse(url="https://moneypicksarena.com")
    resp.delete_cookie("sid")
    return resp


# ── Admin Dashboard ────────────────────────────────────────────────────────────
def is_admin(request: Request) -> bool:
    sid = request.cookies.get("sid")
    email = SESSIONS.get(sid, "") if sid else ""
    return email == ADMIN_EMAIL and bool(ADMIN_EMAIL)

@app.get("/admin", response_class=_ThemedHTML)
async def admin_dashboard(request: Request):
    if not is_admin(request):
        return RedirectResponse(url="/login")

    from datetime import datetime, timedelta, timezone
    from collections import defaultdict

    # Get all subscribers (wrapped in try/except)
    try:
        subs = db.table("subscribers").select("*").execute().data or []
        subs.sort(key=lambda x: x.get("created_at",""), reverse=True)
    except Exception as e:
        return _ThemedHTML(f"<h2>DB Error fetching subscribers: {e}</h2>")

    # Get login logs (may not exist yet — handled gracefully)
    all_logs = []
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        all_logs = db.table("login_log").select("email,ip,logged_at").gte("logged_at", since).execute().data or []
    except Exception:
        pass  # login_log table may not exist yet — that's OK

    # Build per-user stats
    from collections import defaultdict
    ip_map = defaultdict(set)
    last_login_map = {}
    for log in all_logs:
        ip_map[log["email"]].add(log["ip"])
        ts = log.get("logged_at","")
        if ts > last_login_map.get(log["email"],""):
            last_login_map[log["email"]] = ts

    rows = ""
    for s in subs:
        em = s["email"]
        active = s.get("is_active", False)
        ips = ip_map.get(em, set())
        ip_count = len(ips)
        last_ip = list(ips)[-1] if ips else "—"
        last_seen = last_login_map.get(em, "—")[:16].replace("T"," ") if last_login_map.get(em) else "—"
        notes = s.get("notes","") or ""
        suspicious = "⚠️" in notes
        status_badge = '<span style="color:#4ade80;font-weight:700">✅ Active</span>' if active else '<span style="color:#f87171;font-weight:700">❌ Inactive</span>'
        sus_badge = '<span style="background:#7f1d1d;color:#fca5a5;padding:2px 8px;border-radius:4px;font-size:11px;font-weight:700">⚠️ SUSPICIOUS</span>' if suspicious else ""
        ip_color = "#fca5a5" if ip_count >= 5 else "#f59e0b" if ip_count >= 3 else "#4ade80"
        cancel_btn = f'<form method="post" action="/admin/cancel" style="display:inline"><input type="hidden" name="email" value="{em}"><button style="background:#7f1d1d;color:#fca5a5;border:1px solid #991b1b;border-radius:6px;padding:4px 12px;font-size:11px;cursor:pointer;font-weight:700">❌ Cancel</button></form>' if active else f'<form method="post" action="/admin/reinstate" style="display:inline"><input type="hidden" name="email" value="{em}"><button style="background:#14532d;color:#86efac;border:1px solid #166534;border-radius:6px;padding:4px 12px;font-size:11px;cursor:pointer;font-weight:700">✅ Reinstate</button></form>'
        rows += f"""<tr style="border-bottom:1px solid #1f2937">
          <td style="padding:12px 14px;color:#e5e7eb;font-size:13px">{em}</td>
          <td style="padding:12px 14px">{status_badge}</td>
          <td style="padding:12px 14px;color:{ip_color};font-weight:700;font-size:13px">{ip_count} IPs {sus_badge}</td>
          <td style="padding:12px 14px;color:#9ca3af;font-size:12px;font-family:monospace">{last_ip}</td>
          <td style="padding:12px 14px;color:#9ca3af;font-size:12px">{last_seen}</td>
          <td style="padding:12px 14px;color:#9ca3af;font-size:11px;max-width:180px">{notes}</td>
          <td style="padding:12px 14px">{cancel_btn}</td>
        </tr>"""

    total = len(subs)
    active_count = sum(1 for s in subs if s.get("is_active"))
    suspicious_count = sum(1 for s in subs if "⚠️" in (s.get("notes","") or ""))

    html = f"""<!DOCTYPE html><html><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MPA Admin</title>
<style>
  body{{background:#0a0a0a;color:#e5e7eb;font-family:'Segoe UI',sans-serif;padding:32px}}
  h1{{color:#f59e0b;font-size:28px;margin-bottom:4px}}
  .stats{{display:flex;gap:20px;margin:20px 0}}
  .stat{{background:#111;border:1px solid #1f2937;border-radius:10px;padding:16px 24px;text-align:center}}
  .stat .n{{font-size:28px;font-weight:900;color:#f59e0b}}
  .stat .l{{font-size:11px;color:#6b7280;text-transform:uppercase;letter-spacing:1px;margin-top:4px}}
  table{{width:100%;border-collapse:collapse;background:#111;border-radius:10px;overflow:hidden;border:1px solid #1f2937}}
  th{{background:#0a0a0a;padding:10px 14px;text-align:left;color:#f59e0b;font-size:11px;text-transform:uppercase;letter-spacing:1px;white-space:nowrap}}
  tr:hover td{{background:#1a1a1a}}
  .back{{color:#f59e0b;text-decoration:none;font-size:13px;display:inline-block;margin-bottom:20px}}
</style></head><body>
  <a href="/dashboard" class="back">← Back to Dashboard</a>
  <h1>🔐 Money Picks Arena — Admin</h1>
  <p style="color:#6b7280;margin-bottom:20px">Manage subscribers, detect sharing, cancel accounts.</p>
  <div class="stats">
    <div class="stat"><div class="n">{total}</div><div class="l">Total Members</div></div>
    <div class="stat"><div class="n" style="color:#4ade80">{active_count}</div><div class="l">Active</div></div>
    <div class="stat"><div class="n" style="color:#fca5a5">{total-active_count}</div><div class="l">Inactive</div></div>
    <div class="stat"><div class="n" style="color:#fca5a5">{suspicious_count}</div><div class="l">Suspicious ⚠️</div></div>
  </div>
  <table>
    <thead><tr>
      <th>Email</th><th>Status</th><th>Unique IPs (30d)</th>
      <th>Last IP</th><th>Last Seen</th><th>Notes</th><th>Action</th>
    </tr></thead>
    <tbody>{rows}</tbody>
  </table>
  <p style="color:#374151;font-size:11px;margin-top:16px">⚠️ = 5+ unique IPs in 24h &nbsp;|&nbsp; 🟡 = 3-4 IPs &nbsp;|&nbsp; 🟢 = 1-2 IPs</p>

  <div style="background:#111;border:1px solid #1f2937;border-radius:10px;padding:24px;margin-top:28px;max-width:480px">
    <h3 style="color:#f59e0b;font-size:16px;margin-bottom:4px">➕ Create User (No Stripe needed)</h3>
    <p style="color:#6b7280;font-size:12px;margin-bottom:16px">Use for test accounts, comped users, or friends.</p>
    <form method="post" action="/admin/create-user">
      <div style="margin-bottom:12px">
        <label style="display:block;color:#9ca3af;font-size:11px;text-transform:uppercase;letter-spacing:1px;margin-bottom:6px">Email</label>
        <input name="email" type="email" required placeholder="user@example.com"
               style="width:100%;background:#0a0a0a;border:1px solid #374151;border-radius:8px;padding:10px 14px;color:#fff;font-size:13px;outline:none;box-sizing:border-box">
      </div>
      <div style="margin-bottom:12px">
        <label style="display:block;color:#9ca3af;font-size:11px;text-transform:uppercase;letter-spacing:1px;margin-bottom:6px">Password</label>
        <input name="password" type="text" required placeholder="Choose a password for them"
               style="width:100%;background:#0a0a0a;border:1px solid #374151;border-radius:8px;padding:10px 14px;color:#fff;font-size:13px;outline:none;box-sizing:border-box">
      </div>
      <div style="margin-bottom:16px">
        <label style="display:block;color:#9ca3af;font-size:11px;text-transform:uppercase;letter-spacing:1px;margin-bottom:6px">Notes (optional)</label>
        <input name="notes" type="text" placeholder="e.g. Test user - John"
               style="width:100%;background:#0a0a0a;border:1px solid #374151;border-radius:8px;padding:10px 14px;color:#fff;font-size:13px;outline:none;box-sizing:border-box">
      </div>
      <button type="submit"
              style="background:linear-gradient(135deg,#f59e0b,#d97706);color:#000;border:none;border-radius:8px;padding:12px 28px;font-size:13px;font-weight:900;cursor:pointer;width:100%">
        ➕ Create User
      </button>
    </form>
  </div>
</body></html>"""
    return _ThemedHTML(html)


@app.get("/admin/parlay", response_class=_ThemedHTML)
async def admin_parlay(request: Request):
    if not is_admin(request):
        return RedirectResponse(url="/login")
    import json
    from urllib.parse import quote
    token = make_app_token(get_user(request))
    secret = os.environ.get("INTERNAL_API_TOKEN", "")
    apps = {k: v + "/?token=" + quote(token) + ("&admin=" + quote(secret) if secret else "") for k, v in SPORT_APPS.items()}
    return _ThemedHTML(PARLAY_HTML.replace("__APPS__", json.dumps(apps).replace("<", "\\u003c")))


@app.get("/admin/parlay/data")
async def admin_parlay_data(request: Request):
    if not is_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    from datetime import datetime, timezone
    qp = request.query_params
    default = qp.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    dates = {s: (qp.get("date_" + s.lower()) or default) for s in ("MLB", "NHL", "NBA", "NFL")}
    email = get_user(request) or ADMIN_EMAIL
    token = make_app_token(email)
    sports = await _fetch_sport_legs(token, dates)
    legs = []
    for info in sports.values():
        legs.extend(info.get("legs", []))
    summary = {s: {"ok": i["ok"], "error": i["error"], "count": len(i["legs"]), "date": dates[s]}
               for s, i in sports.items()}
    return JSONResponse({"date": default, "dates": dates, "summary": summary, "legs": legs})


@app.get("/api/my-record")
async def my_record(request: Request):
    """Combined cross-sport bet record for the LOGGED-IN user (scoped to their own
    email). Fans out to all four apps' /api/bets, aggregates Record / Win% / ROI,
    and returns a per-sport breakdown. Accepts ?admin=INTERNAL_API_TOKEN so the
    admin fetch still works even after a Render restart clears the SESSIONS dict."""
    _tok = request.query_params.get("admin", "")
    _int = os.environ.get("INTERNAL_API_TOKEN", "__none__")
    # Any authenticated subscriber sees THEIR OWN record (scoped via the token
    # minted below); the internal-token path resolves to the admin even when the
    # in-memory session cache was cleared by a restart.
    email = get_user(request)
    if not email and _tok and _tok == _int:
        email = ADMIN_EMAIL
    if not email:
        return JSONResponse({"error": "not logged in"}, status_code=403)
    token = make_app_token(email)
    sports = await _fetch_sport_bets(token)
    agg = {"wins": 0, "losses": 0, "push": 0, "pending": 0, "staked": 0.0, "profit": 0.0}
    by_sport = []
    for s in ("MLB", "NHL", "NBA", "NFL"):
        info = sports.get(s, {})
        summ = info.get("summary")
        row = {"sport": s, "ok": bool(info.get("ok")), "error": info.get("error", "")}
        if summ:
            agg["wins"] += summ.get("wins", 0) or 0
            agg["losses"] += summ.get("losses", 0) or 0
            agg["push"] += summ.get("push", 0) or 0
            agg["pending"] += summ.get("pending", 0) or 0
            agg["staked"] += summ.get("staked", 0) or 0
            agg["profit"] += summ.get("profit", 0) or 0
            for k in ("wins", "losses", "push", "pending", "staked", "profit", "returned", "roi"):
                row[k] = summ.get(k)
        by_sport.append(row)
    staked = agg["staked"]
    profit = agg["profit"]
    decided = agg["wins"] + agg["losses"]
    combined = {
        "wins": agg["wins"], "losses": agg["losses"], "push": agg["push"],
        "pending": agg["pending"], "staked": round(staked, 2), "profit": round(profit, 2),
        "returned": round(staked + profit, 2),
        "roi": round(profit / staked * 100, 1) if staked > 0 else None,
        "win_pct": round(agg["wins"] / decided * 100, 1) if decided > 0 else None,
    }
    return JSONResponse({"combined": combined, "by_sport": by_sport})


@app.post("/admin/cancel")
async def admin_cancel(request: Request, email: str = Form(...)):
    if not is_admin(request):
        return RedirectResponse(url="/login")
    if email == ADMIN_EMAIL:  # Never cancel the master account
        return RedirectResponse(url="/admin", status_code=302)
    try:
        existing = db.table("subscribers").select("notes,stripe_subscription_id").eq("email", email).execute().data or [{}]
        old_notes = existing[0].get("notes", "") or ""
        db.table("subscribers").update({
            "is_active": False,
            "notes": old_notes + " | CANCELLED BY ADMIN"
        }).eq("email", email).execute()
        sid = existing[0].get("stripe_subscription_id")
        if sid:
            try:
                stripe.Subscription.cancel(sid)
            except Exception:
                pass
    except Exception:
        pass
    return RedirectResponse(url="/admin", status_code=302)


@app.post("/admin/reinstate")
async def admin_reinstate(request: Request, email: str = Form(...)):
    if not is_admin(request):
        return RedirectResponse(url="/login")
    try:
        db.table("subscribers").update({"is_active": True}).eq("email", email).execute()
    except Exception:
        pass
    return RedirectResponse(url="/admin", status_code=302)


@app.post("/admin/create-user")
async def admin_create_user(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    notes: str = Form("")
):
    if not is_admin(request):
        return RedirectResponse(url="/login")
    try:
        # Check if user already exists
        existing = db.table("subscribers").select("id").eq("email", email).execute().data
        if existing:
            return _ThemedHTML(f"""<html><body style="background:#0a0a0a;color:#f87171;font-family:sans-serif;padding:40px">
                <h2>❌ User already exists: {email}</h2>
                <a href="/admin" style="color:#f59e0b">← Back to Admin</a>
            </body></html>""")
        # Create the user
        db.table("subscribers").insert({
            "email":         email,
            "password_hash": hash_pw(password),
            "is_active":     True,
            "notes":         notes or "Created by admin (no Stripe)"
        }).execute()
        return _ThemedHTML(f"""<html><body style="background:#0a0a0a;color:#4ade80;font-family:sans-serif;padding:40px">
            <h2>✅ User created successfully!</h2>
            <p style="color:#9ca3af;margin:12px 0">Email: <strong style="color:#fff">{email}</strong></p>
            <p style="color:#9ca3af;margin:12px 0">Password: <strong style="color:#fff">{password}</strong></p>
            <p style="color:#6b7280;font-size:13px;margin-top:20px">Share these credentials with your test user. They can log in at your hub URL.</p>
            <a href="/admin" style="color:#f59e0b;display:inline-block;margin-top:20px">← Back to Admin</a>
        </body></html>""")
    except Exception as e:
        return _ThemedHTML(f"""<html><body style="background:#0a0a0a;color:#f87171;font-family:sans-serif;padding:40px">
            <h2>❌ Error: {e}</h2>
            <a href="/admin" style="color:#f59e0b">← Back to Admin</a>
        </body></html>""")

# ── Stripe Webhook ─────────────────────────────────────────────────────────────
@app.post("/webhook")
async def webhook(request: Request):
    body = await request.body()
    sig = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(body, sig, STRIPE_WEBHOOK_SECRET)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    if event["type"] == "checkout.session.completed":
        sess = event["data"]["object"]
        details = sess.get("customer_details") or {}
        email = _norm_email(details.get("email") or sess.get("customer_email") or "")
        customer_id = sess.get("customer") or ""
        subscription_id = sess.get("subscription") or ""
        if email and db:
            existing = _find_subscriber(email)
            if existing:
                db.table("subscribers").update({
                    "stripe_customer_id": customer_id or existing.get("stripe_customer_id") or "",
                    "stripe_subscription_id": subscription_id or existing.get("stripe_subscription_id") or "",
                    "is_active": True
                }).eq("email", existing["email"]).execute()
            else:
                db.table("subscribers").insert({
                    "email": email,
                    "password_hash": "",
                    "stripe_customer_id": customer_id,
                    "stripe_subscription_id": subscription_id,
                    "is_active": True
                }).execute()

    elif event["type"] == "customer.subscription.updated":
        sub = event["data"]["object"]
        is_active = sub["status"] == "active"
        db.table("subscribers").update({"is_active": is_active}).eq("stripe_subscription_id", sub["id"]).execute()

    elif event["type"] == "customer.subscription.deleted":
        sub = event["data"]["object"]
        db.table("subscribers").update({"is_active": False}).eq("stripe_subscription_id", sub["id"]).execute()

    return JSONResponse({"received": True})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
