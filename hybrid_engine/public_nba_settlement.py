"""Prospective public rule evidence for BetOnline.ag NBA full-game markets."""

from hashlib import sha256
import json
import time
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
import requests

from core.team_identity import digest
from hybrid_engine.boxes import publish_json
from hybrid_engine.data import local_path
from hybrid_engine.decision_layer import RuleEvidence

HOST = 'https://help.betonline.ag'
BASKETBALL = HOST + '/en/articles/185180-basketball-rules'
TERMS = HOST + '/en/articles/185205-wager-terms'
CATALOG = 'https://the-odds-api.com/sports-odds-data/bookmaker-apis.html'
AGENT = 'ZeynalMarketResearch/1.0'
VALID_SECONDS = 2 * 86400
REFRESH_SECONDS = 86400
FORMAT = 'PUBLIC_BETONLINE_NBA_SETTLEMENT_V1'
BUNDLED_PIN = '9b49268d44bb522e1390a57cec2858937327e7095f84bc751010ae6d57a04c99'
BUNDLED_FILE = 'betonline-nba-public-settlement-20261130.json'
# Normalized official paragraphs covering NBA minimum duration, full-game
# overtime and the final winner. Changes to these clauses require re-review.
GAME_CLAUSES = {
    '8cb92f9cb90ca525855a72891cf8088e02ac2c203e98e63bf3e606dcc601aed6',
    '1d2cdb561bd28f23ef2bd98f99beaa5d8fd5bf3ccf843b8ba8fe192d48763562',
    '4eb346394892814fed4c584d8af1ca7942bb95328d23021fbaec968538c3f91d',
}
PUSH_CLAUSE = '0889d8d7e1e94fe27f49e542f4450f6dd7f13f35b4db651491f3ebe0c825ab4d'


def read(url, deadline, *, robots=False):
    with requests.get(url, headers={'User-Agent': AGENT}, timeout=(2, 3),
                      allow_redirects=False, stream=True) as response:
        mime = response.headers.get('Content-Type', '').split(';')[0].lower()
        if response.status_code != 200 or mime != ('text/plain' if robots else 'text/html'):
            raise ValueError('PUBLIC_RULE_SOURCE_UNAVAILABLE')
        body = bytearray()
        for block in response.iter_content(32768):
            body.extend(block)
            if len(body) > (65536 if robots else 512 * 1024) or time.monotonic() >= deadline:
                raise ValueError('PUBLIC_RULE_SOURCE_LIMIT')
        return bytes(body)


def _paragraphs(body):
    document = BeautifulSoup(body, 'html.parser')
    container = document.find('main') or document.body
    if not container:
        return set()
    return {' '.join(p.get_text(' ', strip=True).replace('\u200b', '').casefold().split())
            for p in container.find_all('p')}


def _verified(basketball, terms):
    game = {sha256(p.encode()).hexdigest() for p in _paragraphs(basketball)}
    return GAME_CLAUSES <= game and any(sha256(p.encode()).hexdigest() == PUSH_CLAUSE for p in _paragraphs(terms))


class PublicNbaSettlement:
    def __init__(self, directory, *, getter=read, clock=time.time):
        self.root = local_path(directory)
        self.getter = getter
        self.clock = clock
        self.retry_at = 0
        self.last_refresh = 'NOT_ATTEMPTED'

    def _store(self, proof):
        self.root.mkdir(parents=True,exist_ok=True)
        stamp=proof.get('adopted_at_utc',proof['observed_at_utc'])
        publish_json(self.root / f'proof-{stamp}-{digest(proof)}.json', proof)

    def adopt_bundled(self, directory):
        """Use the witnessed public copy prospectively on a fresh installation."""
        if next(self.root.glob('proof-*.json'),None) is not None:
            return
        proof=json.loads(local_path(directory/BUNDLED_FILE).read_bytes())
        if digest(proof)!=BUNDLED_PIN or proof['format']!=FORMAT or proof['verified'] is not True:
            raise ValueError('PUBLIC_RULE_BUNDLED_PIN')
        now=int(self.clock())
        if proof['observed_at_utc']<=now<proof['observed_at_utc']+VALID_SECONDS-1:
            self._store(dict(proof,adopted_at_utc=now))
            self.retry_at=max(self.retry_at,now+1)
            self.last_refresh='BUNDLED_RECEIPT_ADOPTED'

    def _evidence(self, asof):
        paths = list(self.root.glob('proof-*.json'))
        if len(paths) > 2048:
            raise ValueError('PUBLIC_RULE_ARCHIVE_LIMIT')
        latest = None
        for path in paths:
            _,stamp,pin = path.stem.split('-',2)
            timestamp = int(stamp)
            if latest is not None and timestamp == latest[0]:
                raise ValueError('PUBLIC_RULE_ARCHIVE_CONFLICT')
            if timestamp < asof and (latest is None or timestamp > latest[0]):
                latest = (timestamp, pin, path)
        if latest is None:
            return None
        stamp,pin,path = latest
        path = local_path(path)
        if path.stat().st_size > 8192:
            raise ValueError('PUBLIC_RULE_FILE_LIMIT')
        proof = json.loads(path.read_bytes())
        observed=proof['observed_at_utc']
        if (digest(proof) != pin or proof['format'] != FORMAT or proof.get('adopted_at_utc',observed) != stamp
                or type(observed) is not int or not 0<observed<=stamp
                or set(proof['body_sha256']) != {BASKETBALL, TERMS}):
            raise ValueError('PUBLIC_RULE_PROOF_PIN')
        return proof if asof<observed+VALID_SECONDS else None

    def refresh(self):
        now = int(self.clock())
        if now < self.retry_at:
            return
        self.retry_at = now+1800
        previous = self._evidence(now)
        if previous and now-previous['observed_at_utc'] < REFRESH_SECONDS:
            return
        deadline = time.monotonic()+10
        robots_url = HOST+'/robots.txt'
        robots = self.getter(robots_url,deadline,robots=True).decode('utf-8-sig')
        policy = RobotFileParser(robots_url)
        policy.parse(robots.splitlines())
        if not any(line.casefold().startswith('user-agent:') for line in robots.splitlines()) or any(
                not policy.can_fetch(AGENT,url) for url in (BASKETBALL, TERMS)):
            self.last_refresh='ROBOTS_NOT_ADMITTED'
            return
        pages = {}
        delay = policy.crawl_delay(AGENT) or 0
        for url in (BASKETBALL, TERMS):
            if time.monotonic()+delay >= deadline:
                self.last_refresh='SOURCE_DEADLINE'
                return
            if delay:
                time.sleep(delay)
            pages[url] = self.getter(url,deadline)
        stamp = int(self.clock())
        proof = dict(format=FORMAT, observed_at_utc=stamp, verified=_verified(pages[BASKETBALL],pages[TERMS]),
                     body_sha256={url:sha256(body).hexdigest() for url,body in pages.items()})
        self._store(proof)
        self.last_refresh='OFFICIAL_CLAUSES_VERIFIED' if proof['verified'] else 'OFFICIAL_CLAUSES_CHANGED'

    def rules(self, asof):
        proof = self._evidence(asof)
        if not proof or proof['verified'] is not True:
            return {}
        observed=proof['observed_at_utc']
        stamp=proof.get('adopted_at_utc',observed)
        result = {}
        for market in ('WINNER', 'TOTAL'):
            # The Odds API's catalogue identifies betonlineag as BetOnline.ag.
            # Its h2h/totals normalization is the only caller of this rule.
            document = dict(format='EXPLICIT_BOOK_SETTLEMENT_V1', bookmaker_id='betonlineag', league='NBA',
                period='FULL', market=market, include_overtime=True, tie_policy='PUSH',
                stake_rule='WHOLE_STAKE_WIN_LOSS_PUSH', effective_from_utc=stamp+1,
                effective_until_utc=observed+VALID_SECONDS, official_source_body_sha256=proof['body_sha256'],
                provider_bookmaker_catalog=CATALOG, settlement_scope='OFFICIAL_COMPLETED_FINAL')
            pin = digest(document)
            receipt = dict(source_url=BASKETBALL, http_status=200, status='DOCUMENT_RECEIVED', document=document,
                           document_sha256=pin, observed_at_utc=observed, ingested_at_utc=stamp)
            result[('betonlineag','NBA','FULL',market)] = RuleEvidence.admit(
                receipt, expected_url=BASKETBALL, trusted_document_sha256=pin)
        return result
