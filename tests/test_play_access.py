"""PR-4 (matrix 0.5): no production path can produce or deliver a PLAY decision. Tests only.

Three layers; the "PLAY DEĞİL" wording alone is never taken as proof:
1. Static: the only code that produces status PLAY, selected=True or Kelly/bankroll values is
   decision_layer.evaluate_quote, and its call sites are pinned.
2. Runtime: evaluate_quote is replaced everywhere it is bound by a tripwire that records any call.
   /analyze runs through main.analyze_command with the real analysis service and the real market
   collector (verified İddaa quotes for the fixture), then every summary/section page is opened
   through the production callback. The tripwire must never fire.
3. Delivery boundary: no report, cache entry or sent text carries a PLAY / selected decision or a
   Kelly / bankroll / stake field.

The same checks through a real python-telegram-bot Application, with the full production handler
inventory, are in tests/test_play_access_ptb.py (runs where python-telegram-bot is installed).
"""
import ast
import asyncio
import importlib
import inspect
import os
import re
import socket
import sys
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RISK_WORD = re.compile(r"kelly|bankroll|stake", re.I)
CALLER_MODULES = ("hybrid_engine.decision_audit", "hybrid_engine.decision_integration",
                  "hybrid_engine.joint_market_audit", "hybrid_engine.market_views")

# Every place in non-test code that produces a PLAY-capable value (line numbers left out on purpose).
EXPECTED_PRODUCERS = {
    ("hybrid_engine/decision_layer.py", "evaluate_quote", "var:full_kelly"),
    ("hybrid_engine/decision_layer.py", "evaluate_quote", "var:quarter_kelly"),
    ("hybrid_engine/decision_layer.py", "evaluate_quote", "status=PLAY"),
    ("hybrid_engine/decision_layer.py", "evaluate_quote", "selected=True"),
    ("hybrid_engine/decision_layer.py", "evaluate_quote", "kw:fractional_kelly"),
    ("hybrid_engine/decision_layer.py", "evaluate_quote", "kw:stake_fraction_of_bankroll"),
    # A rejection-code label ("split stake quarter line unsupported"), not a stake value.
    ("hybrid_engine/market_turkish.py", "<module>", "key:SPLIT_STAKE_ASIAN_QUARTER_LINE_UNSUPPORTED"),
}
EXPECTED_EVALUATE_QUOTE_CALLERS = {
    ("hybrid_engine/decision_audit.py", "main"),            # offline audit CLI
    ("hybrid_engine/decision_integration.py", "record"),    # isolated test-bot decision batches
    ("hybrid_engine/joint_market_audit.py", "audit"),       # offline joint audit
    ("hybrid_engine/market_views.py", "assess"),            # isolated test-bot market panels
}


def source_files():
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in ("tests", ".git") or "site-packages" in rel.parts:
            continue
        yield rel.as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def play_producers():
    hits = set()
    for rel, tree in source_files():
        stack = []

        class Visitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()
            visit_AsyncFunctionDef = visit_FunctionDef

            def add(self, what):
                hits.add((rel, ".".join(stack) or "<module>", what))

            def visit_keyword(self, node):
                value = node.value
                if node.arg == "status" and isinstance(value, ast.Constant) and value.value == "PLAY":
                    self.add("status=PLAY")
                if node.arg == "selected" and isinstance(value, ast.Constant) and value.value is True:
                    self.add("selected=True")
                if node.arg and RISK_WORD.search(node.arg):
                    self.add("kw:" + node.arg)
                self.generic_visit(node)

            def visit_Dict(self, node):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        if key.value == "status" and isinstance(value, ast.Constant) and value.value == "PLAY":
                            self.add("dict:status=PLAY")
                        if key.value == "selected" and isinstance(value, ast.Constant) and value.value is True:
                            self.add("dict:selected=True")
                        if RISK_WORD.search(key.value):
                            self.add("key:" + key.value)
                self.generic_visit(node)

            def visit_Assign(self, node):
                for target in node.targets:
                    if isinstance(target, ast.Name) and RISK_WORD.search(target.id):
                        self.add("var:" + target.id)
                    if (isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant)
                            and isinstance(target.slice.value, str)):
                        key = target.slice.value
                        if key == "status" and isinstance(node.value, ast.Constant) and node.value.value == "PLAY":
                            self.add("item:status=PLAY")
                        if key == "selected" and isinstance(node.value, ast.Constant) and node.value.value is True:
                            self.add("item:selected=True")
                        if RISK_WORD.search(key):
                            self.add("item:" + key)
                self.generic_visit(node)
        Visitor().visit(tree)
    return hits


def evaluate_quote_callers():
    callers = set()
    for rel, tree in source_files():
        for func in ast.walk(tree):
            if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(func):
                    if (isinstance(node, ast.Call)
                            and getattr(node.func, "id", getattr(node.func, "attr", None)) == "evaluate_quote"):
                        callers.add((rel, func.name))
    return callers


class StaticPlayProducerTests(TestCase):
    def test_play_capable_values_are_produced_only_inside_evaluate_quote(self):
        self.assertEqual(play_producers(), EXPECTED_PRODUCERS)

    def test_evaluate_quote_call_sites_are_pinned(self):
        # A new call site must be reviewed here before it can merge.
        self.assertEqual(evaluate_quote_callers(), EXPECTED_EVALUATE_QUOTE_CALLERS)


# --------------------------------------------------------------------------- runtime helpers

class Tripwire:
    """Replaces evaluate_quote in decision_layer and in every module that bound it by name."""

    def __init__(self):
        self.calls = []

    def install(self, stack):
        import hybrid_engine.decision_layer as decision_layer
        for name in CALLER_MODULES:
            importlib.import_module(name)
        original = decision_layer.evaluate_quote

        def tripwire(*args, **kwargs):
            frame = inspect.stack()[1]
            self.calls.append(f"{frame.filename}:{frame.lineno}")
            raise AssertionError("PLAY_CAPABLE_EVALUATE_QUOTE_REACHED")
        bound = [module for module in list(sys.modules.values())
                 if module is not None and getattr(module, "evaluate_quote", None) is original]
        for module in bound:
            stack.enter_context(patch.object(module, "evaluate_quote", tripwire))
        return bound


class NetworkBlock:
    """No outbound connection is possible; attempts are recorded, never sent."""

    def __init__(self):
        self.attempts = []

    def install(self, stack):
        def refuse(*args, **kwargs):
            import traceback
            caller = [f"{f.filename.rsplit('/', 2)[-2:]}:{f.lineno}" for f in traceback.extract_stack(limit=12)[:-1]]
            self.attempts.append((repr(args[:1])[:120], caller))
            raise OSError("NETWORK_BLOCKED_IN_TEST")
        stack.enter_context(patch.object(socket, "getaddrinfo", refuse))
        stack.enter_context(patch.object(socket, "create_connection", refuse))
        stack.enter_context(patch.object(socket.socket, "connect", lambda self, *a, **k: refuse(*a)))


ALLOWED_PLAY_PHRASES = ("PLAY DEĞİL", "PLAY sinyali değildir")


def text_violations(text):
    """Return what in a delivered text could read as a PLAY decision or a stake instruction."""
    found = []
    stripped = text
    for phrase in ALLOWED_PLAY_PHRASES:
        stripped = stripped.replace(phrase, "")
    if re.search(r"\bPLAY\b", stripped):
        found.append("PLAY")
    if RISK_WORD.search(text):
        found.append(RISK_WORD.search(text).group(0))
    return found


def object_violations(value, path="$"):
    """Recursively find PLAY/selected decisions and Kelly/bankroll/stake fields in a report object."""
    found = []
    if isinstance(value, dict):
        if value.get("status") == "PLAY":
            found.append(path + ".status=PLAY")
        if value.get("selected") is True:
            found.append(path + ".selected=True")
        for key, item in value.items():
            if isinstance(key, str) and RISK_WORD.search(key):
                found.append(f"{path}.{key}")
            found.extend(object_violations(item, f"{path}.{key}"))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found.extend(object_violations(item, f"{path}[{index}]"))
    elif isinstance(value, str):
        found.extend(f"{path}:{word}" for word in text_violations(value) if word != "PLAY")
    return found


class BoundaryTests(TestCase):
    """The boundary checks themselves must catch what they are meant to catch."""

    def test_text_check(self):
        self.assertEqual(text_violations("LEAN — PLAY DEĞİL · NOT_CALIBRATED"), [])
        self.assertEqual(text_violations("Bu farklar kalibre bahis olasılığı veya PLAY sinyali değildir."), [])
        self.assertEqual(text_violations("Karar: PLAY"), ["PLAY"])
        self.assertEqual(text_violations("PLAY · ÜST 220.5"), ["PLAY"])
        self.assertEqual(text_violations("Çeyrek Kelly %2.1"), ["Kelly"])
        self.assertEqual(text_violations("Ham model EV (birim stake): 0.04"), ["stake"])
        self.assertEqual(text_violations("Oyuncu PLAYER_SOURCE_UNAVAILABLE"), [])

    def test_object_check(self):
        self.assertEqual(object_violations({"decision": "LEAN — PLAY DEĞİL", "selected": False}), [])
        self.assertEqual(object_violations({"a": [{"status": "PLAY"}]}), ["$.a[0].status=PLAY"])
        self.assertEqual(object_violations({"a": {"selected": True}}), ["$.a.selected=True"])
        self.assertEqual(object_violations({"stake_fraction_of_bankroll": 0.01}), ["$.stake_fraction_of_bankroll"])
        self.assertEqual(object_violations({"x": "quarter_kelly 0.1"}), ["$.x:kelly"])

    def test_tripwire_catches_every_bound_name(self):
        from hybrid_engine import decision_layer
        tripwire = Tripwire()
        with ExitStack() as stack:
            bound = tripwire.install(stack)
            names = {module.__name__ for module in bound}
            self.assertTrue({"hybrid_engine.decision_layer", *CALLER_MODULES} <= names, names)
            for module in bound:
                with self.assertRaises(AssertionError):
                    module.evaluate_quote(None, asof_utc=0)
        self.assertEqual(len(tripwire.calls), len(bound))
        self.assertFalse(getattr(decision_layer.evaluate_quote, "__name__", "") == "tripwire")


# --------------------------------------------------------------------------- runtime /analyze

def market_quotes(target, now):
    """Verified İddaa full-game total and handicap quotes for the analysed fixture."""
    from core.team_identity import digest
    quotes = []
    for market, line, prices in (("TOTAL", 205.5, {"over": 1.85, "under": 1.95}),
                                 ("HOME_HANDICAP", -3.5, {"home": 1.90, "away": 1.90})):
        payload = dict(league=target["league"], season=target.get("season"), fixture_id=target["fixture_id"],
                       fixture_start_utc=target["fixture_start_utc"], home_team_id=target["home_team_id"],
                       away_team_id=target["away_team_id"], source_provider="IDDAA", bookmaker="İddaa",
                       period="FULL", market=market, line=line, prices=prices, include_overtime=True,
                       observed_at_utc=now - 30, ingested_at_utc=now - 20)
        if market == "HOME_HANDICAP":
            payload["handicap_orientation_verified"] = True
        quotes.append(dict(payload=payload, sha256=digest(payload)))
    return quotes


def production_like_service(stack, tmp, transform=None):
    """The real VerifiedAnalyzeService on a temporary ledger with the synthetic NBA source.

    Market evidence goes through the real collector; only the İddaa parser is replaced so that it
    returns verified full-game total and handicap quotes (with prices) for the analysed fixture.
    The provider bridge reports no key, as in production when The Odds API is unavailable.
    """
    import verified_analysis
    from live_analysis_ledger import LiveAnalysisLedger
    from tests.test_release_integration import nba_fetcher
    base = nba_fetcher()

    def fetch(provider, url):
        receipt = base(provider, url)
        return transform(url, receipt) if transform else receipt
    real_collect = verified_analysis._collect_market_evidence

    class Bulletin:
        def review(self, league, context, return_observation=False):
            return {"platform": "İddaa", "fixture_id": context["fixture_id"]}

    class UnavailableBridge:
        def __init__(self, *args, **kwargs):
            pass

        def collect(self, *args, **kwargs):
            return {"status": "PROVIDER_KEY_UNAVAILABLE", "source_pin": None}

    def collect_market(target, bulletin=None, espn_receipts=()):
        import time as clock
        with patch("hybrid_engine.provider_access.shared_provider_access", return_value=object()), \
                patch("hybrid_engine.provider_bridge.ProviderBridge", UnavailableBridge), \
                patch("hybrid_engine.production_markets.iddaa_quotes",
                      lambda record, context, target_, now: market_quotes(target_, int(clock.time()))):
            return real_collect(target, Bulletin(), espn_receipts)
    stack.enter_context(patch.object(verified_analysis, "_collect_market_evidence", collect_market))
    return verified_analysis.VerifiedAnalyzeService(LiveAnalysisLedger(Path(tmp) / "ledger.sqlite"), fetch)


class FakeMessage:
    def __init__(self, text, sent):
        self.text, self.sent = text, sent

    async def reply_text(self, text, **kwargs):
        self.sent.append(("reply", text, kwargs.get("reply_markup")))
        return SimpleNamespace(message_id=len(self.sent))

    reply_html = reply_text


class FakeQuery:
    def __init__(self, data, sent):
        self.data, self.sent = data, sent

    async def answer(self, text=None, **kwargs):
        self.sent.append(("answer", text or "", None))

    async def edit_message_text(self, text, **kwargs):
        self.sent.append(("edit", text, kwargs.get("reply_markup")))


class RuntimePlayAccessTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = ExitStack()
        self.tmp = Path(self.stack.enter_context(TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:SYNTHETIC_ONLY",
                                                         "PREDICTION_LEDGER_DB": str(self.tmp / "unused.sqlite")}))
        self.main = importlib.import_module("main")
        self.tripwire = Tripwire()
        self.tripwire.install(self.stack)
        self.network = NetworkBlock()
        self.network.install(self.stack)
        self.reports = []
        real_reply = self.main.reply_analysis

        async def spy(update, context, report, service):
            self.reports.append(deepcopy(report))
            return await real_reply(update, context, report, service)
        self.stack.enter_context(patch.object(self.main, "reply_analysis", spy))
        self.bot_data = {"production_premium_ui_enabled": True}
        self.application = SimpleNamespace(bot_data=self.bot_data)

    async def asyncTearDown(self):
        self.stack.close()

    def service(self, transform=None):
        service = production_like_service(self.stack, self.tmp, transform)
        self.bot_data["verified_analysis_service"] = service
        from hybrid_engine.runtime_identity import install as observe_analysis
        observe_analysis(self.bot_data)          # as build_app()
        return service

    async def analyze(self, text):
        sent = []
        update = SimpleNamespace(message=FakeMessage(text, sent), effective_message=None,
                                 effective_chat=SimpleNamespace(id=7), effective_user=SimpleNamespace(id=7))
        update.effective_message = update.message
        await self.main.analyze_command(update, SimpleNamespace(application=self.application, args=text.split()[1:]))
        return sent

    async def open_every_page(self):
        """Every cached report, every section and page, through the production zui callback."""
        from hybrid_engine import universal_premium_ui
        added = []
        universal_premium_ui.install(SimpleNamespace(add_handler=lambda handler, group=0: added.append(handler)))
        callback = getattr(added[0], "callback", None)
        if not inspect.iscoroutinefunction(callback):           # telegram stubbed locally
            callback = sys.modules["telegram.ext"].CallbackQueryHandler.call_args.args[0]
        sent = []
        for token, entry in self.bot_data.get("premium_reports", {}).items():
            sections = ["summary", *[s for s in entry.get("sections", {}) if s != "summary"]]
            for section in sections:
                from hybrid_engine.telegram_premium_ui import page_view
                _, pages = page_view(entry, section, 0, now=0)
                for page in range(pages):
                    query = FakeQuery(f"zui:{token}:{section}:{page}", sent)
                    await callback(SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=7)),
                                   SimpleNamespace(application=self.application))
        return sent

    def assert_clean(self, sent):
        self.assertEqual(self.tripwire.calls, [])
        for kind, text, _ in sent:
            self.assertEqual(text_violations(text), [], (kind, text[:300]))
        for report in self.reports:
            self.assertEqual(object_violations(report), [])
        self.assertEqual(object_violations(self.bot_data.get("premium_reports", {})), [])

    async def test_new_and_repeated_analysis_with_verified_quotes_never_reach_play(self):
        from tests.test_season_archive_audit import NOW
        self.service()
        command = "/analyze NBA 2026-11-11 SH vs Synthetic Bears"
        with patch("time.time", return_value=NOW):
            first = await self.analyze(command)
            second = await self.analyze(command)
            pages = await self.open_every_page()            # before tip-off: full sections
        statuses = [(r["status"], r.get("new_record")) for r in self.reports]
        self.assertEqual(statuses, [("ANALYSIS_OK", True), ("ANALYSIS_OK", False)])
        market = self.reports[0]["snapshot"]["market_snapshot"]
        self.assertEqual(sorted(q["payload"]["market"] for q in market), ["HOME_HANDICAP", "TOTAL"])
        decision = self.reports[0]["snapshot"]["prediction"]["multilayer"]["market_decision"]
        self.assertEqual(decision["decision"], "LEAN — PLAY DEĞİL")
        self.assertTrue(decision["market_verified"])
        self.assertIn("LEAN — PLAY DEĞİL", first[0][1])
        opened = {text.split("\n")[0] for kind, text, _ in pages if kind == "edit"}
        for heading in ("📈 <b>PİYASA</b>", "🏥 <b>KADRO / SAKATLIK / ROTASYON</b>", "🛡 <b>MODEL / KAYNAK</b>",
                        "🎯 <b>DAĞILIM ARALIKLARI</b>", "🗃 <b>İLK TAHMİN — ARŞİV</b>"):
            self.assertTrue(any(line.startswith(heading) for line in opened), (heading, opened))
        self.assert_clean(first + second + pages)
        # The only outbound attempt is the real roster review's official injury-index request; it was
        # refused before anything was sent, like the production HTTP 403 path.
        self.assertTrue(all(caller[0].startswith("['hybrid_engine', 'current_roster.py']")
                            for _, caller in self.network.attempts), self.network.attempts)

    async def test_abstain_error_and_parameter_paths_never_reach_play(self):
        from tests.test_season_archive_audit import NOW
        from tests.test_card_labels_pr3 import ServiceBehaviourTests

        def playoff(event):
            event["id"] = event["competitions"][0]["id"] = "401999999"
            event["season"] = {"year": 2027, "type": 3}
            return event
        self.service(ServiceBehaviourTests.scoreboard_with(None, playoff))
        with patch("time.time", return_value=NOW):
            abstain = await self.analyze("/analyze NBA 2026-11-11 SH vs Synthetic Bears")
        self.assertEqual(self.reports[-1]["status"], "ABSTAIN")
        bad = await self.analyze("/analyze")
        self.assertIn("Parametre hatasi", bad[0][1])

        async def boom(*args, **kwargs):
            raise RuntimeError("SERVICE_DOWN")
        self.bot_data["verified_analysis_service"] = SimpleNamespace(analyze=boom)
        error = await self.analyze("/analyze NBA 2026-11-11 SH vs Synthetic Bears")
        self.assertIn("dahili bir hata", error[0][1])
        pages = await self.open_every_page()
        self.assert_clean(abstain + bad + error + pages)
