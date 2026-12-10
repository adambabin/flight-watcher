"""The two kinds of run.

tick:  answer Telegram commands, check every route's flights from today through
       LOOKAHEAD_DAYS out (seats have opened well before the night before, so this
       finds the real opening edge), fire armed alerts, send the morning report when due.
night: started at 10:40 PM; checks the date that's about to open every few minutes
       until 12:30 AM, every 2 minutes around midnight Eastern and midnight local, so we
       see the exact release and can ping right away.
"""
import json
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import commands, messages, rules, tracker
from .airports import airport_tz
from .frontier import FrontierError
from .state import BLOCK_ALERT_AFTER, BLOCK_STRIKE_MINUTES, HEALTH_ALERT_AFTER, route_key
from .timeutil import iso, parse_clock, parse_iso

NIGHT_START = (22, 30)          # local time from which a run counts as the night watch
NIGHT_END_AFTER_MIDNIGHT = 30   # minutes
NIGHT_LATE_START = 20           # a run starting this many minutes after midnight still watches
POLL_EVERY = 4                  # minutes between checks
POLL_HOT = 2                    # minutes between checks around a likely release moment
HOT_ZONES = ("America/New_York",)   # midnights besides the local one where seats have shown up
LOOKAHEAD_DAYS = 7              # ticks check today through this many days ahead (seats often open ~3 days out)
NIGHT_MAX_BLOCKS = 3
DIGEST_LATE_LIMIT = timedelta(hours=6)
SAMPLE_EVERY = timedelta(days=7)    # how often to keep a good Frontier page, for parser tests
SNAPSHOT_LIMIT = 3_000_000          # characters of a raw page worth keeping


class Blocked(Exception):
    pass


class App:
    def __init__(self, state, frontier, bot, now_fn=None, sleep=time.sleep, log=print, inbox=None):
        self.state = state
        self.frontier = frontier
        self.bot = bot
        self.inbox = inbox
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self.sleep = sleep
        self.log = log
        self.health_alerted = False   # this run told the user checks are failing; __main__ exits 1

    # ------------------------------------------------------------ basics

    @property
    def tz(self):
        return ZoneInfo(self.state.settings["timezone"])

    def local_now(self):
        return self._now().astimezone(self.tz)

    def route_today(self, route):
        return self._now().astimezone(airport_tz(route["origin"], self.state.settings["timezone"])).date()

    def notify(self, text):
        if self.bot is None:
            self.log("[telegram not configured]\n" + text)
            return
        try:
            self.bot.send(text)
        except Exception as e:  # a failed message shouldn't lose the run's data
            self.log(f"telegram send failed: {e}")

    def process_commands(self):
        """Answer pending commands from the relay's GitHub inbox and from Telegram getUpdates."""
        if self.inbox is not None:
            try:
                pending = self.inbox.pending()
            except Exception as e:
                self.log(f"inbox read failed: {e}")
                return
            for comment_id, text in pending:
                self._answer(text)
                try:
                    self.inbox.done(comment_id)
                except Exception as e:
                    self.log(f"inbox delete failed: {e}")
        if self.bot is None:
            return
        # Without the relay, messages wait in Telegram for getUpdates. With it, Telegram
        # refuses getUpdates (409, webhook active) and the inbox above has them instead.
        rt = self.state.runtime
        try:
            cmds, rt["telegram_offset"] = self.bot.commands_since(rt["telegram_offset"])
        except Exception as e:
            if "409" not in str(e) and "webhook" not in str(e).lower():
                self.log(f"telegram getUpdates failed: {e}")
            return
        for text, _ in cmds:
            self._answer(text)

    def _answer(self, text):
        self.log(f"command: {text}")
        word = text.strip().lower().split("@")[0]
        if word == "/now":
            return self.now_report()
        if word == "/tick":   # the relay's hourly clock (GitHub's own cron drops runs)
            self._tick_requested = True
            return
        reply = commands.handle(self.state, text, self.local_now())
        if reply:
            self.notify(reply)

    def now_report(self):
        """/now: check Frontier right away and report today's and tomorrow's flights."""
        blocks = []
        try:
            for route in self.state.routes():
                today = self.route_today(route)
                for dep, title in ((today, "(today)"), (today + timedelta(days=1), "(tomorrow)")):
                    if not rules.is_blackout(dep):
                        self.poll(route, dep, "now")
                    blocks.append(messages.route_day_block(self.state, route, dep, title))
        except Blocked:
            blocks.append("⚠️ Frontier refused the check, so this may be incomplete.")
        self.notify("🔎 <b>Right now</b>\n\n" + "\n\n".join(blocks))

    # ------------------------------------------------------------ checking

    def poll(self, route, dep, mode):
        """Check one route/date and fire alerts. Raises Blocked if Frontier is refusing us."""
        try:
            result = self.frontier.search(route["origin"], route["dest"], dep)
        except FrontierError as e:
            self.log(f"{route_key(route)} {dep}: {e}")
            if e.blocked:
                self._note_block(route, dep, e)
                raise Blocked(str(e)) from None
            self._check_failed(route, dep, e)
            return
        if not result["flights"] and self._expected_flights(route, dep):
            self.log(f"{route_key(route)} {dep}: no flights listed")
            self._check_failed(route, dep, FrontierError(
                "no flights listed, though the same weekday had flights last week", layout=True))
            return
        self._check_ok(result)
        now = self._now()
        events = tracker.record(self.state, route, dep, result, now, mode)
        self.state.runtime["last_check"] = iso(now)
        nonstop = [f for f in result["flights"] if f["stops"] == 0]
        open_n = sum(f["gowild"] for f in nonstop)
        self.log(f"{route_key(route)} {dep}: {len(nonstop)} nonstop, {open_n} GoWild open"
                 + (f", events {events}" if events else ""))
        self.check_alerts(route, dep)

    def _note_block(self, route, dep, err):
        rt = self.state.runtime
        now = self._now()
        rt["blocks"] = (rt["blocks"] + [iso(now)])[-50:]
        # One block is normal; being blocked run after run means GitHub's servers are shut out,
        # so blocks feed the failure alarm, at most one strike per BLOCK_STRIKE_MINUTES.
        h = rt["health"]
        last = h.get("last_block")
        if not last or now - parse_iso(last) >= timedelta(minutes=BLOCK_STRIKE_MINUTES):
            h["last_block"] = iso(now)
            self._check_failed(route, dep, err)
        today = self.local_now().date().isoformat()
        if rt.get("block_notified") != today:
            rt["block_notified"] = today
            self.notify("⚠️ Frontier's bot protection refused a check. I'll keep trying on the "
                        "normal schedule. If this happens every day, GitHub's servers are probably "
                        "blocked; see the README for running the tracker from home instead.")

    # ------------------------------------------------------------ health

    def _expected_flights(self, route, dep):
        """An empty result is suspicious when the route flew that weekday a week earlier.
        Today is left out: flights that already left drop off the page."""
        if dep <= self.route_today(route):
            return False
        return bool(tracker.flights_for(self.state, route_key(route), dep - timedelta(days=7)))

    def _check_ok(self, result):
        h = self.state.runtime["health"]
        now = self._now()
        if h["notified"]:
            self.notify(messages.health_ok(h, self.local_now()))
        h.update(fail_streak=0, first_fail=None, last_error=None, notified=None, last_ok=iso(now),
                 blocked=False, last_block=None, hard_fails=0)
        page = getattr(self.frontier, "last_page", None)
        due = not h["sample_saved"] or now - parse_iso(h["sample_saved"]) >= SAMPLE_EVERY
        if page and due and any(f["stops"] == 0 for f in result["flights"]):
            self.state.write_debug("sample_ok.html", page[:SNAPSHOT_LIMIT])
            self.state.write_debug("sample_ok.json", json.dumps(
                {"at": iso(now), "url": getattr(self.frontier, "last_url", None)}, indent=1) + "\n")
            h["sample_saved"] = iso(now)

    def _check_failed(self, route, dep, err):
        """A check failed (or a bot block counted as a strike). Keep what Frontier sent, and
        after HEALTH_ALERT_AFTER in a row, tell the user (once a day) and fail the run. A streak of
        nothing but bot blocks needs BLOCK_ALERT_AFTER strikes, since those usually clear up by themselves."""
        h = self.state.runtime["health"]
        now = self._now()
        h["fail_streak"] += 1
        h["first_fail"] = h["first_fail"] or iso(now)
        h["last_error"] = f"{route_key(route)} {dep}: {err}"
        h["blocked"] = bool(err.blocked)
        if not err.blocked:
            h["hard_fails"] = h.get("hard_fails", 0) + 1
        self._save_failure(route, dep, err)
        today = self.local_now().date().isoformat()
        need = HEALTH_ALERT_AFTER if h.get("hard_fails") else BLOCK_ALERT_AFTER
        if h["fail_streak"] >= need and h["notified"] != today:
            h["notified"] = today
            self.health_alerted = True
            self.notify(messages.health_alert(h, self.local_now()))

    def _save_failure(self, route, dep, err):
        page = getattr(self.frontier, "last_page", None)
        self.state.write_debug("last_failure.json", json.dumps({
            "at": iso(self._now()), "route": route_key(route), "date": dep.isoformat(),
            "error": str(err), "status": err.status, "layout": err.layout,
            "url": getattr(self.frontier, "last_url", None), "page_saved": bool(page),
        }, indent=1) + "\n")
        if page:
            self.state.write_debug("last_failure.html", page[:SNAPSHOT_LIMIT])

    def recent_blocks(self):
        cutoff = self._now() - timedelta(hours=24)
        return sum(parse_iso(t) >= cutoff for t in self.state.runtime["blocks"])

    # ------------------------------------------------------------ alerts

    def _alert_routes(self, alert):
        if alert["route"]:
            r = self.state.find_route(alert["route"])
            return [r] if r else []
        return [r for r in self.state.routes() if r["notify"]]

    def check_alerts(self, route, dep):
        rkey = route_key(route)
        for a in self.state.runtime["alerts"]:
            if a["date"] != dep.isoformat() or route not in self._alert_routes(a):
                continue
            recs = tracker.matching(route, tracker.flights_for(self.state, rkey, dep))
            open_recs = [r for r in recs if r["status"] == "open"]
            seen = a.setdefault("open_now", {})
            if open_recs and not seen.get(rkey):
                self.notify(messages.alert_open(self.state, route, dep, open_recs))
                a["fired_at"] = a.get("fired_at") or iso(self._now())
            seen[rkey] = bool(open_recs)

    def expire_alerts(self):
        today = self.local_now().date().isoformat()
        self.state.runtime["alerts"] = [a for a in self.state.runtime["alerts"] if a["date"] >= today]

    def arm_nightly(self, target):
        rt = self.state.runtime
        if any(a["date"] == target.isoformat() and a["route"] is None for a in rt["alerts"]):
            return
        rt["alerts"].append({"id": rt["next_alert_id"], "route": None, "date": target.isoformat(),
                             "created": iso(self._now()), "fired_at": None, "nightly": True})
        rt["next_alert_id"] += 1

    # ------------------------------------------------------------ modes

    def pick_mode(self):
        t = self.local_now()
        if (t.hour, t.minute) >= NIGHT_START or (t.hour == 0 and t.minute < NIGHT_LATE_START):
            return "night"
        return "tick"

    def commands_run(self):
        """Started by a relayed Telegram message, or the relay's hourly `/tick`. Answers it;
        in the night window does the night watch (this run may have taken a queued night
        run's place), and on `/tick` does a normal check."""
        if self.pick_mode() == "night":
            return self.night()
        self._tick_requested = False
        self.process_commands()
        if self._tick_requested:
            return self.tick()
        self.maybe_digest()

    def tick(self):
        self.process_commands()
        self.expire_alerts()
        try:
            for route in self.state.routes():
                today = self.route_today(route)
                for i in range(LOOKAHEAD_DAYS + 1):
                    dep = today + timedelta(days=i)
                    if not rules.is_blackout(dep):
                        self.poll(route, dep, "tick")
        except Blocked:
            pass
        self.maybe_digest()

    def night(self):
        self.process_commands()
        self.expire_alerts()
        now_l = self.local_now()
        day = now_l.date() + timedelta(days=1) if now_l.hour >= 12 else now_l.date()
        midnight = datetime(day.year, day.month, day.day, tzinfo=self.tz)
        target = day + timedelta(days=1)
        end = midnight + timedelta(minutes=NIGHT_END_AFTER_MIDNIGHT)
        if rules.is_blackout(target):
            self.log(f"{target} is a blackout date; nothing opens tonight")
            return self.tick()
        if self.state.settings["nightly_alert"]:
            self.arm_nightly(target)
        self.log(f"night watch for {target} flights, midnight {midnight.isoformat()}, until {end.isoformat()}")

        blocks = 0
        while True:
            self.process_commands()
            try:
                for route in self.state.routes():
                    self.poll(route, target, "night")
            except Blocked:
                blocks += 1
                if blocks >= NIGHT_MAX_BLOCKS:
                    self.log("blocked too many times; ending night watch")
                    break
                self.frontier.reset()
            self.state.save()
            now_l = self.local_now()
            if now_l >= end:
                break
            nxt = self._next_poll(now_l, midnight)
            self.sleep(max(0.0, (nxt - now_l).total_seconds()))

        self._report_no_seats(target)

    def _next_poll(self, now_l, midnight):
        """Every POLL_EVERY minutes, tightening to POLL_HOT from 3 minutes before to 12 after
        each likely release moment (midnight Eastern, midnight local)."""
        day = midnight.date()
        hot = [midnight] + [datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(z)) for z in HOT_ZONES]
        for h in hot:
            if h - timedelta(minutes=3) <= now_l < h + timedelta(minutes=12):
                return now_l + timedelta(minutes=POLL_HOT)
        nxt = now_l + timedelta(minutes=POLL_EVERY)
        for h in hot:
            start = h - timedelta(minutes=3)
            if now_l < start < nxt:
                nxt = start
        return nxt

    def _report_no_seats(self, target):
        until = self._now()
        for a in self.state.runtime["alerts"]:
            if a["date"] != target.isoformat():
                continue
            noted = a.setdefault("no_seats_noted", {})
            for route in self._alert_routes(a):
                rkey = route_key(route)
                if not a.get("open_now", {}).get(rkey) and not noted.get(rkey):
                    if (tracker.day_key(target, rkey)) in self.state.days:
                        self.notify(messages.alert_none(self.state, route, target, until))
                        noted[rkey] = True

    def maybe_digest(self, force=False):
        dg = self.state.settings["digest"]
        now_l = self.local_now()
        today = now_l.date()
        if not force:
            if not dg["enabled"] or self.state.runtime.get("digest_sent") == today.isoformat():
                return
            due = datetime.combine(today, parse_clock(dg["time"]), tzinfo=self.tz)
            if not (due <= now_l <= due + DIGEST_LATE_LIMIT):
                return
        self.notify(messages.digest(self.state, today, self.recent_blocks()))
        self.state.runtime["digest_sent"] = today.isoformat()

    def check(self):
        """Setup test: hit Frontier once per route for tomorrow and report back on Telegram."""
        if self.bot:
            try:
                self.bot.register_commands()
            except Exception as e:
                self.log(f"setMyCommands failed: {e}")
        lines = ["🛠 <b>Setup check</b>"]
        for route in self.state.routes():
            dep = self.route_today(route) + timedelta(days=1)
            rkey = route_key(route)
            try:
                result = self.frontier.search(route["origin"], route["dest"], dep)
            except FrontierError as e:
                lines.append(f"❌ {messages.arrow(rkey)}: {e}")
                if not e.blocked:
                    self._save_failure(route, dep, e)
                continue
            self._check_ok(result)
            tracker.record(self.state, route, dep, result, self._now(), "check")
            nonstop = [f for f in result["flights"] if f["stops"] == 0]
            lines.append(f"✅ {messages.arrow(rkey)} {dep}: {len(result['flights'])} itineraries, "
                         f"{len(nonstop)} nonstop, {sum(f['gowild'] for f in nonstop)} with GoWild open")
            for f in nonstop:
                self.log(f"  {f}")
        lines.append("Send /help to see what I can do.")
        self.notify("\n".join(lines))
