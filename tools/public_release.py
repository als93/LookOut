#!/usr/bin/env python3
"""LookOut public release: one check for everything that goes public, and an export that builds the public site from an
explicit list of approved files and approved camera sources.

  worksheet  list every camera source the Studio page carries, for the owner to approve or leave out
  export     build a fresh public LookOut folder from the release candidate (nothing is pushed, no repository is made)
  check      the public-release check: run it on the export, on any folder (the old repository too) or in CI

The check fails on:
  - a file that is not on the public file list (or, in a built export, not in its PUBLIC_MANIFEST.json, or changed since)
  - a file whose name says it is private: env files, keys, credentials, evidence and permission files, IA state
  - credentials, tokens and signed URLs in any file
  - personal identifiers: e-mail addresses (GitHub noreply and example domains are fine), home-folder paths, ISP and
    home-network host names, private IP addresses, computer names, and any term in release/personal_terms.txt
  - private infrastructure the public site would need: localhost, *.workers.dev, *.r2.dev, R2 storage endpoints
  - camera entries in the Studio page's embedded catalogs that are not in release/approved_sources.csv, and the
    research catalog (SOURCE_REFERENCE_CATALOG), which is never public
  - in a git repository: any author or committer e-mail that is not a GitHub noreply address, and any name or e-mail
    that looks like a host name or matches a personal term

release/personal_terms.txt is the owner's own list (real name, user names, ISP host names, computer names). It stays on
the owner's computer: it is in .gitignore and is never copied into an export.

Usage:
  python3 tools/public_release.py worksheet [--out release/approval_worksheet.csv]
  python3 tools/public_release.py export --out ../LookOut-public [--approved release/approved_sources.csv]
  python3 tools/public_release.py check DIR [--approved FILE] [--files FILE] [--terms FILE]
Exit code 0 = clean, 1 = findings (each printed with file and line), 2 = usage or input error."""
import argparse, csv, datetime as dt, fnmatch, hashlib, html, json, os, re, shutil, subprocess, sys
from urllib.parse import urlsplit
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
RELEASE = HERE / 'release'
STUDIO_SRC = 'studio/index.html'
MANIFEST = 'PUBLIC_MANIFEST.json'

# ---------------------------------------------------------------- the Studio page's embedded catalogs
NETWORKS_TAG = '  <script src="lookout-data/networks.js"></script>'
NETWORKS_FALLBACK = "  const list=nets.length?nets:[{key:'*',name:'All map-approved cameras',count:null,page:null}];"
LOOKOUT_CATALOG = 'lookout-catalog'   # LookOut's own map catalog: lookout-data/pins.json and networks.js, loaded at run time
LOOKOUT_FILES = ('lookout-data/pins.json', 'lookout-data/networks.js')
ASHCAM = 'usgs-ashcam'
MAP_LINK = 'lookout-link-'  # map locations and official pages, no embedded media
MAP_LIVE = 'map-live:'       # catalog row id, explicitly approved current imagery
MAP_HISTORY = 'map-history:' # catalog row id, explicitly approved provider history
MAP_PREFIX = 'lookout-'   # provider id lookout-<key>: one network of the map catalog, all of its cameras
# Public build: every approved network starts on, roads included, so a visitor sees all of its cameras with no setup.
# (The private Studio keeps its wilderness focus: road networks and the road tag start off there.)
PUBLIC_DEFAULTS = (("enabled:!n.road});})();", "enabled:true});})();"),
                   ("return new Set(LOOKOUT_TAGS.filter(t=>t!=='road'));", "return new Set(LOOKOUT_TAGS);"))
# Ownership rule (NPS and USGS): some cameras in these networks belong to partners or concessionaires and may be
# copyrighted. A camera in a network matched by OWNED_NETS is public only when its credit or operator names the agency
# and nothing in it suggests another owner. Everything else in the network is left out of the public build.
OWNED_NETS = re.compile(r'^(?:lookout-)?(?:nps|usgs|volcano-stills|western-parks-direct)\b', re.I)
GOV_OWNER = re.compile(r'National Park Service|\bNPS\b|U\.?\s?S\.? Geological Survey|\bUSGS\b|Volcano Observatory', re.I)
NOT_GOV = re.compile(r'©|\(c\)|copyright|courtesy|concession|partner|\binc\b|\bllc\b|university|hotel|lodge|resort|association', re.I)


def gov_owned(*texts):
    t = ' '.join(x for x in texts if x)
    return bool(GOV_OWNER.search(t)) and not NOT_GOV.search(t)


def map_networks(approved):
    """Map-catalog networks approved one by one (provider lookout-<key>); '*' when the whole catalog is approved."""
    if LOOKOUT_CATALOG in approved['provider']: return {'*'}
    return {p[len(MAP_LINK):] if p.startswith(MAP_LINK) else p[len(MAP_PREFIX):]
            for p in approved['provider'] if p.startswith(MAP_PREFIX)}


# Networks whose every camera may show its current still on a whole-network approval (an allowlist: a network that is
# not named here shows links only, unless a camera has its own map-live approval). Edit only after a source review.
# Each entry is bound to the operator and image host found in the reviewed catalog (5 Dec build: all 2,894 stills match).
BLANKET_LIVE = {'wsdot-travel-information': ('wsdot', 'images.wsdot.wa.gov'),
                'alertcalifornia': ('alertcalifornia', 'cameras.alertcalifornia.org'),
                'ndbc-buoycams': ('noaa', 'www.ndbc.noaa.gov')}


def blanket_ok(k, op_id, url):
    want = BLANKET_LIVE.get(k)
    return bool(want) and (op_id or '') == want[0] and url_host(url) == want[1]


def map_media_approvals(approved, prefix):
    """{camera id: binding} for map-live:<id>@<image host>#<operator id> and map-history:<id>@<provider key>#<operator id>.
    The binding ties the approval to the source and the operator that were reviewed (a shared host alone does not show
    ownership): a catalog refresh that moves the camera to another host, key or operator does not inherit it. The
    image URL's path and query may change (timestamped pictures). A binding missing either part maps to '' and never
    matches (fail closed)."""
    out = {}
    for c in sorted(approved['catalog']):
        if c.startswith(prefix):
            cid, at, bind = c[len(prefix):].rpartition('@')
            if not at: cid, bind = c[len(prefix):], ''
            target, _, op = bind.partition('#')
            b = bound(target, op, host=(prefix == MAP_LIVE)) or ''
            if cid in out and out[cid] != b:
                raise ValueError(f'{prefix}{cid}: two approvals with different bindings; keep one')
            out[cid] = b
    return out
    return out


def url_host(url):
    try: return (urlsplit(url).hostname or '').casefold()
    except ValueError: return ''


def bound(target, op_id, host=True):
    """'target#operator': a host is compared without case; a provider history key exactly (S3 paths are case-sensitive)."""
    if not target or not op_id: return None
    return f'{target.casefold() if host else target}#{op_id}'


def media_allowed(k, row, op_id, link_groups, live_ids, history_ids):
    """(live ok, history ok) for one public map row: the rule the checker applies to a built folder."""
    cid = row[0]
    img = https_public_url(row[9]) if row[9] else ''
    live = bool(img) and ((k not in link_groups and blanket_ok(k, op_id, img)) or
                          (cid in live_ids and live_ids[cid] == bound(url_host(img), op_id)))
    key = row[12] if len(row) > 12 else ''
    hist = (bool(key) and key == provider_archive_key(k, row) and cid in history_ids
            and history_ids[cid] == bound(str(key), op_id, host=False))
    return live, hist


def is_map_camera(cid):
    return cid.startswith((MAP_LIVE, MAP_HISTORY))


_SECRET_QUERY = re.compile(r'(?:^|&)(?:[a-z_]*(?:token|key|secret|sig|signature|password|passwd|auth|session|credential)[a-z_]*)=', re.I)


def https_public_url(url):
    """The URL if it is a plain public https address, else ''. Refused: other schemes, user info, fragments, ports
    other than 443, localhost and private, loopback or link-local addresses, .local/.internal/.lan names, and query
    parameters that look like credentials."""
    if not isinstance(url, str) or not url: return ''
    import ipaddress
    try:
        u = urlsplit(url)
        if u.scheme != 'https' or not u.hostname or u.username or u.password or u.fragment: return ''
        if u.port not in (None, 443): return ''
        h = u.hostname.casefold().rstrip('.')
        if h == 'localhost' or h.endswith(('.localhost', '.local', '.internal', '.lan', '.home', '.corp')) or '.' not in h: return ''
        try:
            ip = ipaddress.ip_address(h)
            if not ip.is_global: return ''
        except ValueError: pass
        if _SECRET_QUERY.search(u.query or ''): return ''
    except ValueError: return ''
    return url


def provider_archive_key(group, row):
    # A positively approved camera can reference only its own public provider key. Never export k:, i:,
    # local archive ids, arbitrary URLs, or a key belonging to another camera.
    prefix = {'usgs-nims':'n:', 'usgs-ashcam':'a:', 'phenocam':'p:'}.get(group)
    if not prefix or len(row) < 13: return ''
    ident = row[0].split(':', 1)[-1]
    return next((v for v in str(row[12]).split('|') if v.startswith(prefix) and
                 re.fullmatch(r'[a-zA-Z0-9_-]+', v[2:]) and v[2:].casefold() == ident.casefold()), '')


def read_required(path):
    """release/required_credits.csv: id,credit,link,condition. A row means the provider asks for this wording; an empty
    credit means it asks for wording nobody has written yet, so approving that provider fails the check."""
    out = {}
    if not path or not Path(path).exists(): return out
    with open(path, newline='', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            row = {k: (v or '').strip() for k, v in row.items() if k}
            if not row.get('id') or row['id'].startswith('#'): continue
            out[row['id']] = row
    return out


def with_required(label, credit):
    """The operator's own label kept, with the provider's required wording beside it (Review note:
    keep the operator, add the required credit). Either alone when the other is empty or already contains it."""
    label, credit = (label or '').strip(), (credit or '').strip()
    if not credit: return label
    if not label or credit in label: return label or credit
    return f'{label} · {credit}'


def required_for(required, *ids):
    for i in ids:
        if i in required: return required[i]
    return None


IA_HISTORY_ON, IA_HISTORY_OFF = 'IA_HISTORY_ON=true,', 'IA_HISTORY_ON=false,'
JSON_CONSTS = ('EXPANSION_CONFIG', 'BUNDLED_CAMERAS', 'CURATED_CAMERAS', 'AVO_HISTORY', 'SOURCE_REFERENCE_CATALOG', 'PROVIDER_CREDITS')
KINDS = ('catalog', 'scenic', 'provider')


class Page:
    """The Studio page split into its embedded catalogs. Each JSON catalog is one line `const NAME=<json>;`; the scenic
    list and the provider list are JavaScript, one entry per line."""

    def __init__(self, text):
        self.lines = text.split('\n')
        self.json = {}
        for i, line in enumerate(self.lines):
            m = re.match(r'const ([A-Z_]+)=(.*);\s*$', line)
            if m and m.group(1) in JSON_CONSTS:
                self.json[m.group(1)] = (i, json.loads(m.group(2)))
        missing = [c for c in JSON_CONSTS if c not in self.json]
        if missing: raise ValueError(f'Studio page has no {", ".join(missing)} line (the page layout changed: update this tool)')
        self.scenic = self._block(r'const SCENIC_CAMERAS=Object\.freeze\(\[\s*$', r'\]\);\s*$')
        self.providers = self._block(r'const PROVIDERS = Object\.freeze\(\[\s*$', r'\]\.filter\(')

    def _block(self, start, end):
        a = next((i for i, l in enumerate(self.lines) if re.match(start, l)), None)
        if a is None: raise ValueError(f'Studio page has no block matching {start!r} (update this tool)')
        b = next(i for i in range(a + 1, len(self.lines)) if re.match(end, self.lines[i]))
        out = []
        for i in range(a + 1, b):
            m = re.match(r"\s*\{id:'([^']+)'", self.lines[i])
            if m: out.append((i, m.group(1)))
            elif self.lines[i].strip(): raise ValueError(f'unexpected line {i + 1} in an entry list (update this tool)')
        return out

    @staticmethod
    def _field(line, name):
        m = re.search(name + r":'((?:[^'\\]|\\.)*)'", line)
        return m.group(1) if m else ''

    def entries(self):
        """Every camera source the page can show: (kind, id, name, credit, page, note)."""
        _, cfg = self.json['EXPANSION_CONFIG']; _, cur = self.json['CURATED_CAMERAS']; _, avo = self.json['AVO_HISTORY']
        _, ref = self.json['SOURCE_REFERENCE_CATALOG']
        refs = {r['id']: r for r in ref}
        seen = {}
        def add(cid, name, credit, page, note):
            r = refs.get(cid, {})
            hint = '; '.join(x for x in (r.get('status'), r.get('license')) if x)
            e = ('catalog', cid, name, credit, page, '; '.join(x for x in (note, hint) if x))
            if cid not in seen or (not seen[cid][3] and credit): seen[cid] = e   # a camera's own credit beats its network's empty one
        net_credit = {}   # a curated network with no credit of its own is credited with its cameras' operators
        for c in cur:
            if c.get('credit'): net_credit.setdefault(c['providerId'], set()).add(c['credit'])
        net_credit = {k: '; '.join(sorted(v)) for k, v in net_credit.items()}
        for c in cfg:
            for cid in c.get('catalogIds') or []: add(cid, c['name'], c.get('credit') or net_credit.get(c['id'], ''), c.get('page', ''), f"{c['kind']} provider {c['id']}")
        for c in cur: add(c['id'], c['name'], c.get('credit', ''), c.get('cameraURL', ''), f"curated ({c['providerId']})")
        for code, a in avo.items(): add(a['catalogId'], a['name'], 'USGS / Alaska Volcano Observatory', a.get('page', ''), f'history {code}')
        out = [('provider', c['id'], c['name'], c.get('credit') or net_credit.get(c['id'], ''), c.get('page', ''),
                f"network of {len(c.get('catalogIds') or [])} catalog id(s); approving it approves all of them")
               for c in cfg]
        out += sorted(seen.values(), key=lambda e: e[1])
        out.append(('provider', LOOKOUT_CATALOG, "LookOut map catalog", "Each camera's own operator", '',
                    'lookout-data/pins.json from lookout/publish/sync_lookout_map.py; approving it means the export copies '
                    'that file and networks.js (export --lookout-data DIR)'))
        for i, sid in self.scenic:
            l = self.lines[i]
            out.append(('scenic', sid, self._field(l, 'name'), self._field(l, 'source'), self._field(l, 'page') or self._field(l, 'embed'), self._field(l, 'area')))
        cfg_ids = {c['id'] for c in cfg}
        for i, pid in self.providers:
            l = self.lines[i]
            if 'ready:true' in l and pid not in cfg_ids:   # a network also in EXPANSION_CONFIG is listed once, above
                out.append(('provider', pid, self._field(l, 'name'), self._field(l, 'access'), '', self._field(l, 'coverage')))
        return out

    def findings(self, approved, where):
        """Entries the page would show that are not approved, and a research catalog that is not empty."""
        out = []
        _, ref = self.json['SOURCE_REFERENCE_CATALOG']
        if ref: out.append((where, self.json['SOURCE_REFERENCE_CATALOG'][0] + 1, 'uncleared',
                            f'research catalog SOURCE_REFERENCE_CATALOG has {len(ref)} entries (never public)'))
        i, cfg = self.json['EXPANSION_CONFIG']
        nets = _curated_nets(self, approved)
        for c in cfg:
            if not _cfg_ok(c, approved, nets): out.append((where, i + 1, 'uncleared', f"EXPANSION_CONFIG {c['id']} ({', '.join(c.get('catalogIds') or []) or 'no catalog id'}) not approved"))
        kept = {c['id'] for c in cfg if _cfg_ok(c, approved, nets)}
        i, bun = self.json['BUNDLED_CAMERAS']
        for k, rows in bun.items():
            if k not in kept: out.append((where, i + 1, 'uncleared', f'BUNDLED_CAMERAS {k} ({len(rows)} cameras) not approved'))
        ids = _covered(self, approved)
        i, cur = self.json['CURATED_CAMERAS']
        bad = [c['id'] for c in cur if not _curated_ok(c, approved, ids)]
        if bad: out.append((where, i + 1, 'uncleared', f"CURATED_CAMERAS: {len(bad)} entries not approved ({', '.join(bad[:5])}{'…' if len(bad) > 5 else ''})"))
        i, avo = self.json['AVO_HISTORY']
        bad = [k for k, a in avo.items() if a['catalogId'] not in ids]
        if bad: out.append((where, i + 1, 'uncleared', f"AVO_HISTORY: {len(bad)} histories not approved ({', '.join(bad[:5])}{'…' if len(bad) > 5 else ''})"))
        for i, sid in self.scenic:
            if sid not in approved['scenic']: out.append((where, i + 1, 'uncleared', f'SCENIC_CAMERAS {sid} not approved'))
        cfg_ids = {c['id'] for c in cfg}   # the page itself drops these lines in favour of the EXPANSION_CONFIG entry
        if not map_networks(approved):
            for n, l in enumerate(self.lines):
                if l in (NETWORKS_TAG, NETWORKS_FALLBACK):
                    out.append((where, n + 1, 'uncleared', 'LookOut map catalog (lookout-data/pins.json) is loaded but not approved'))
        for i, pid in self.providers:
            if 'ready:true' in self.lines[i] and pid not in approved['provider'] and pid not in cfg_ids:
                out.append((where, i + 1, 'uncleared', f'PROVIDERS {pid} is ready but not approved'))
        return out

    def public(self, approved, required=None, ia_history=True):
        """The page with only approved entries: unapproved catalog rows removed, unapproved providers switched off and
        not ready, the research catalog emptied."""
        lines = list(self.lines)
        def put(name, value):
            i, _ = self.json[name]; lines[i] = f'const {name}=' + json.dumps(value, ensure_ascii=False, separators=(',', ':')) + ';'
        nets, ids = _curated_nets(self, approved), _covered(self, approved)
        cfg = [c for c in self.json['EXPANSION_CONFIG'][1] if _cfg_ok(c, approved, nets)]
        # a curated network kept for some of its cameras lists only approved catalog ids
        cfg = [dict(c, catalogIds=[x for x in c.get('catalogIds') or [] if x in ids]) if c['id'] not in approved['provider'] else c for c in cfg]
        kept = {c['id'] for c in cfg}
        put('EXPANSION_CONFIG', cfg)
        put('BUNDLED_CAMERAS', {k: v for k, v in self.json['BUNDLED_CAMERAS'][1].items() if k in kept})
        ids = _covered(self, approved)
        required = required or {}
        def credited(c, *ids):
            r = required_for(required, *ids)
            return dict(c, credit=with_required(c.get('credit'), r['credit'])) if r and r.get('credit') else c
        cur = [c for c in self.json['CURATED_CAMERAS'][1] if _curated_ok(c, approved, ids)
               and not (OWNED_NETS.match(c.get('providerId') or '') and not gov_owned(c.get('credit'), c.get('name')))]
        put('CURATED_CAMERAS', [credited(c, c['id'], c.get('providerId') or '') for c in cur])
        put('EXPANSION_CONFIG', [credited(c, c['id']) for c in cfg])
        put('AVO_HISTORY', {k: a for k, a in self.json['AVO_HISTORY'][1].items() if a['catalogId'] in ids})
        put('SOURCE_REFERENCE_CATALOG', [])
        drop = {i for i, sid in self.scenic if sid not in approved['scenic']}
        pcredit = {}
        for i, pid in self.providers:
            if pid not in approved['provider']:   # (a line the page drops for its EXPANSION_CONFIG entry is switched off too)
                lines[i] = lines[i].replace('ready:true', 'ready:false').replace('enabled:true', 'enabled:false')
            else:   # an approved network starts switched on, and its pictures carry its required credit (approved networks start enabled with required credit)
                lines[i] = lines[i].replace('enabled:false', 'enabled:true')
                r = required_for(required, pid)
                if r and r.get('credit'): pcredit[pid] = r['credit']
        for pid in approved['provider']:   # curated networks too (CalOES): a camera's own label never replaces the wording
            r = required_for(required, pid)
            if r and r.get('credit'): pcredit[pid] = r['credit']
        put('PROVIDER_CREDITS', dict(sorted(pcredit.items())))
        if not map_networks(approved):   # no map catalog: no networks file, and no 'all cameras' fallback
            for n, l in enumerate(lines):
                if l == NETWORKS_TAG: drop.add(n)
                elif l == NETWORKS_FALLBACK: lines[n] = '  const list=[];   // public build: the LookOut map catalog is not approved'
        text = '\n'.join(l for n, l in enumerate(lines) if n not in drop)
        if not ia_history:   # live-viewer-only release: IA history discovery switched off in the page itself
            if text.count(IA_HISTORY_ON) != 1: raise ValueError('Studio page layout changed: expected one IA_HISTORY_ON=true')
            text = text.replace(IA_HISTORY_ON, IA_HISTORY_OFF)
            text = text.replace('const LOOKOUT_PUBLIC_STATIC=false;', 'const LOOKOUT_PUBLIC_STATIC=true;')
        for a, b in PUBLIC_DEFAULTS:
            if text.count(b) == 1 and a not in text: continue   # already a public page
            if text.count(a) != 1: raise ValueError(f'Studio page layout changed: expected one {a!r} (update PUBLIC_DEFAULTS)')
            text = text.replace(a, b)
        return text


def _covered(page, approved):
    """Catalog ids approved one by one, or through an approved provider (network) that carries them."""
    ids = {c for c in approved['catalog'] if not is_map_camera(c)}
    for c in page.json['EXPANSION_CONFIG'][1]:
        if c['id'] in approved['provider']: ids |= set(c.get('catalogIds') or [])
    if ASHCAM in approved['provider']:   # AVO histories only add a video link to that provider's own cameras
        ids |= {a['catalogId'] for a in page.json['AVO_HISTORY'][1].values()}
    return ids


def _curated_ok(c, approved, ids):
    return c['id'] in ids or c.get('providerId') in approved['provider']


def _cfg_ok(c, approved, curated_nets=frozenset()):
    """An EXPANSION_CONFIG network stays when it is approved, when all its catalog ids are, or (curated networks) when
    at least one of its cameras is approved: the page shows a curated camera only through its network's entry, which
    then lists only the approved cameras."""
    ids = c.get('catalogIds') or []
    return (c['id'] in approved['provider'] or (bool(ids) and all(x in approved['catalog'] for x in ids))
            or (c.get('kind') == 'curated' and c['id'] in curated_nets))


def _curated_nets(page, approved):
    ids = _covered(page, approved)
    return frozenset(c['providerId'] for c in page.json['CURATED_CAMERAS'][1] if _curated_ok(c, approved, ids))


def hidden_approvals(page, approved):
    """Approved catalog ids the public page still cannot show, and why (export prints them; nothing is hidden silently)."""
    out = []
    nets = _curated_nets(page, approved)
    shown = set()
    for c in page.json['EXPANSION_CONFIG'][1]:
        if _cfg_ok(c, approved, nets): shown |= set(c.get('catalogIds') or [])
    shown |= {c['id'] for c in page.json['CURATED_CAMERAS'][1] if c['providerId'] in nets}
    if ASHCAM in approved['provider']: shown |= {a['catalogId'] for a in page.json['AVO_HISTORY'][1].values()}
    for c in page.json['EXPANSION_CONFIG'][1]:
        if c['id'] in approved['provider'] and c.get('enabled') is False and not c.get('kind') == 'curated':
            out.append((c['id'], f"its cameras are shown through the LookOut map catalog: approve its map network "
                                 f"(provider {MAP_PREFIX}<key> from the worksheet) as well"))
    for cid in sorted(approved['catalog'] - shown):
        if is_map_camera(cid): continue
        nets_of = [c['id'] for c in page.json['EXPANSION_CONFIG'][1] if cid in (c.get('catalogIds') or [])]
        avo = any(a['catalogId'] == cid for a in page.json['AVO_HISTORY'][1].values())
        why = (f'shown only with provider {ASHCAM} approved' if avo else
               f'part of network {", ".join(nets_of)}: approve the whole network as a provider, or all its catalog ids' if nets_of else 'not in the page')
        out.append((cid, why))
    return out


def read_approved(path, preview=False):
    """release/approved_sources.csv: kind,id,approved_by,approved_at,basis. Every row needs all five; a kind outside
    catalog/scenic/provider or a duplicate is an input error, so a typo never approves or hides anything silently."""
    out = {k: set() for k in KINDS}
    if not Path(path).exists(): raise ValueError(f'{path} not found')
    with open(path, newline='', encoding='utf-8') as f:
        r = csv.DictReader(f)
        need = ['kind', 'id', 'approved_by', 'approved_at', 'basis']
        if r.fieldnames is None or [x.strip() for x in r.fieldnames[:5]] != need: raise ValueError(f'{path}: header must start {",".join(need)}')
        for n, row in enumerate(r, 2):
            row = {k: (v or '').strip() for k, v in row.items() if k}
            if not any(row.values()) or row['kind'].startswith('#'): continue
            if row['kind'] not in KINDS: raise ValueError(f'{path}:{n}: kind must be one of {", ".join(KINDS)}')
            if preview:
                if not all(row[k] for k in ('kind', 'id', 'basis')): raise ValueError(f'{path}:{n}: draft requires kind, id and basis')
            else:
                if not all(row[k] for k in need): raise ValueError(f'{path}:{n}: every column needs a value')
                if row['approved_by'].casefold() in {'proposed', 'preview', 'draft', 'unsigned'}:
                    raise ValueError(f'{path}:{n}: draft is not an owner approval; use --preview for local review')
            if row['id'] in out[row['kind']]: raise ValueError(f'{path}:{n}: {row["kind"]} {row["id"]} listed twice')
            out[row['kind']].add(row['id'])
    return out


# ---------------------------------------------------------------- what may never appear in a public file
PRIVATE_NAMES = ['.env', '.env.*', '*.pem', '*.key', '*.p12', 'id_rsa*', 'id_ed25519*', '*credentials*', '*secret*',
                 'keys.json', '*.keys', 'ia_keys*', '.dev.vars', 'wrangler.toml', 'personal_terms.txt', '*publish_evidence*',
                 '*publish_blocks*', '*permission*', '*correspondence*', 'uploads.json', 'ledger.jsonl', '*.sqlite', '*.db']
PRIVATE_DIRS = {'ia_archive', 'frames', 'outbox', 'state', 'catalog', 'node_modules', '.wrangler', '__pycache__'}
CREDENTIALS = [
    (r'AKIA[0-9A-Z]{16}', 'AWS access key'),
    (r'\bgh[pousr]_[A-Za-z0-9]{30,}', 'GitHub token'),
    (r'github_pat_[A-Za-z0-9_]{30,}', 'GitHub token'),
    (r'\bxox[abprs]-[A-Za-z0-9-]{10,}', 'Slack token'),
    (r'-----BEGIN [A-Z ]*PRIVATE KEY-----', 'private key'),
    (r'\bLOW [A-Za-z0-9]{12,}:[A-Za-z0-9]{12,}', 'Internet Archive S3 key pair'),
    (r'(?i)\b(?:access|secret|api)[_-]?key\b\s*[:=]\s*["\'][A-Za-z0-9/+_-]{12,}["\']', 'key in a setting'),
    (r'(?i)\bcf_api_token\b|\bCLOUDFLARE_API_TOKEN\s*=\s*\S{10,}', 'Cloudflare token'),
    (r'(?i)[?&](?:X-Amz-Signature|X-Amz-Credential|sig)=[A-Za-z0-9%/+]{16,}', 'signed URL'),
    (r'(?i)\bBearer\s+[A-Za-z0-9._-]{20,}', 'bearer token'),
]
ISP = (r'comcast\.net|res\.rr\.com|rr\.com|verizon\.net|fios\.verizon\.net|att\.net|sbcglobal\.net|cox\.net|charter\.com|'
       r'spectrum\.com|frontiernet\.net|centurylink\.net|qwest\.net|optonline\.net|earthlink\.net|windstream\.net|'
       r'mediacom\.net|suddenlink\.net|bellsouth\.net|shawcable\.net|rogers\.com|telus\.net|btcentralplus\.com|'
       r'virginm\.net|t-ipconnect\.de|starlinkisp\.net|xfinity\.com|wowway\.net|tds\.net|consolidated\.net|ziply\.com')
PERSONAL = [
    (r'(?<![\w.:/-])(?:/Users|/home)/[A-Za-z][\w.-]*', 'home-folder path'),
    (r'(?i)\b[A-Z]:\\Users\\[^\\\s"\']+', 'home-folder path'),
    (r'(?i)\b[\w.-]+\.(?:' + ISP + r')\b', 'ISP or home-network host name'),
    (r'\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b', 'private IP address'),
    (r'\b[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+\.(?:local|lan|home|localdomain)\b', 'computer host name'),
    (r'\b(?:DESKTOP|LAPTOP)-[A-Z0-9]{5,}\b', 'computer name'),
    (r"(?i)\b[\w-]+[-'](?:s-)?(?:MacBook|iMac|Mac-mini|Mac-Studio|MBP)(?:-[\w-]+)?\b", 'computer name'),
]
INFRA = [
    (r'(?i)https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?::\d+)?', 'local server address'),
    (r'(?i)\b[\w-]+(?:\.[\w-]+)*\.workers\.dev\b', 'Cloudflare Worker address'),
    (r'(?i)\b[\w-]+\.r2\.dev\b|\br2\.cloudflarestorage\.com\b', 'R2 storage address'),
]
EMAIL = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}')
EMAIL_OK = re.compile(r'(?i)@(?:users\.noreply\.github\.com|example\.(?:com|org|net)|[\w.-]+\.invalid)$')
TEXT = {'.html', '.htm', '.js', '.mjs', '.cjs', '.css', '.json', '.md', '.txt', '.csv', '.yml', '.yaml', '.py', '.sh',
        '.toml', '.xml', '.svg', '.webmanifest', ''}


def read_terms(path):
    if not path or not Path(path).exists(): return []
    return [t.strip() for t in Path(path).read_text(encoding='utf-8').splitlines() if t.strip() and not t.startswith('#')]


def scan_text(rel, text, terms):
    out = []
    compiled = [(re.compile(p), 'credential', w) for p, w in CREDENTIALS] + [(re.compile(p), 'personal', w) for p, w in PERSONAL] + \
               [(re.compile(p), 'infrastructure', w) for p, w in INFRA] + \
               [(re.compile(re.escape(t), re.I), 'personal', 'personal term') for t in terms]
    for n, line in enumerate(text.split('\n'), 1):
        for rx, cat, what in compiled:
            m = rx.search(line)
            if m: out.append((rel, n, cat, f'{what}: {_redact(m.group(0), cat)}'))
        for m in EMAIL.finditer(line):
            if EMAIL_OK.search(m.group(0)) or _in_url_path(line, m.start()): continue
            out.append((rel, n, 'personal', f'e-mail address: {_redact(m.group(0), "personal")}'))
    return out


_PICTURE_EXT = ('.jpg', '.jpeg', '.png', '.gif', '.webp')


def _in_url_path(line, at):
    """True only when position `at` lies in the file name of a picture URL: the last path segment, ending in a picture
    extension, before any '?' or '#' (some WSDOT picture names contain an at sign before a highway number).
    URL safety check: an address in user info, in a directory, in a query
    string or in a fragment is still reported."""
    start = max(line.rfind(c, 0, at) for c in ' "\'(<,') + 1
    tok = re.match(r'[^\s"\'<>]*', line[start:]).group(0)
    m = re.match(r'https?://[^/?#@]*/', tok)
    if not m or start + m.end() > at: return False
    path_end = len(tok)
    for c in '?#':
        i = tok.find(c, m.end())
        if i != -1: path_end = min(path_end, i)
    rel = at - start
    if rel >= path_end: return False                       # in the query string or the fragment
    seg_start = tok.rfind('/', 0, path_end) + 1
    if rel < seg_start: return False                       # in a directory, not the picture's file name
    return tok[seg_start:path_end].lower().endswith(_PICTURE_EXT)


def _redact(s, cat):
    """Findings name what was found without repeating a secret or a full identifier in logs."""
    if cat == 'credential' or len(s) > 12: return s[:4] + '…' + s[-3:] if len(s) > 10 else s[:2] + '…'
    return s


def private_name(rel):
    parts = Path(rel).parts
    if any(p in PRIVATE_DIRS for p in parts[:-1]): return 'private folder ' + next(p for p in parts[:-1] if p in PRIVATE_DIRS)
    name = parts[-1].lower()
    for pat in PRIVATE_NAMES:
        if fnmatch.fnmatch(name, pat): return f'private file name ({pat})'
    return ''


def git_findings(root, terms):
    if not (Path(root) / '.git').exists(): return []
    try:
        log = subprocess.run(['git', '-C', str(root), 'log', '--all', '--format=%H%x00%an%x00%ae%x00%cn%x00%ce'],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        return [('.git', 0, 'personal', f'git history unreadable ({type(e).__name__}): cannot show commit identities are clean')]
    out, seen = [], set()
    host = re.compile(r'(?i)(?:' + ISP + r')|\.(?:local|lan|home|localdomain)\b|(?:MacBook|iMac|DESKTOP-|LAPTOP-)')
    for line in log.splitlines():
        h, an, ae, cn, ce = line.split('\x00')
        for role, name, mail in (('author', an, ae), ('committer', cn, ce)):
            key = (role, name, mail)
            if key in seen: continue
            seen.add(key)
            why = []
            if not re.search(r'(?i)@users\.noreply\.github\.com$', mail): why.append('e-mail is not a GitHub noreply address')
            if host.search(mail) or host.search(name): why.append('looks like a computer or ISP host name')
            if any(t.lower() in (name + ' ' + mail).lower() for t in terms): why.append('matches a personal term')
            if why: out.append(('.git', 0, 'personal', f'commit {h[:9]} {role} {_redact(mail, "personal")}: {"; ".join(why)}'))
    return out


def walk(root):
    root = Path(root)
    for p in sorted(root.rglob('*')):
        rel = p.relative_to(root).as_posix()
        if rel == '.git' or rel.startswith('.git/'): continue
        if p.is_file() or p.is_symlink(): yield rel, p


def check(root, approved=None, files=None, terms=(), allow_extra=(), allow_preview=False):
    """All findings for a folder. files: the allowed relative paths (None: take them from PUBLIC_MANIFEST.json if there
    is one, else every file is judged on its name and content only)."""
    root = Path(root); out = []
    manifest = None
    if (root / MANIFEST).exists():
        try: manifest = json.loads((root / MANIFEST).read_text(encoding='utf-8'))
        except ValueError: out.append((MANIFEST, 0, 'private', 'manifest unreadable'))
        if isinstance(manifest, dict) and manifest.get('preview_only') and not allow_preview:
            out.append((MANIFEST, 0, 'uncleared', 'unsigned local preview; build again with owner approvals'))
    if files is None:
        if manifest is None:   # a public folder only ever comes from export: without its manifest nothing is known to be listed
            out.append((MANIFEST, 0, 'private', 'missing: a public folder must be built by export (or give --files)'))
            files = {}
        else:
            bad = manifest_problems(manifest)
            if bad: out.append((MANIFEST, 0, 'private', 'invalid: ' + bad)); files = {}
            else: files = {f['path']: f['sha256'] for f in manifest['files']}
    seen = set()
    for rel, p in walk(root):
        seen.add(rel)
        if p.is_symlink(): out.append((rel, 0, 'private', 'symbolic link (could point outside the public folder)')); continue
        why = private_name(rel)
        if why: out.append((rel, 0, 'private', why))
        if files is not None and rel not in files and rel not in allow_extra and rel != MANIFEST:
            out.append((rel, 0, 'private', 'not on the public file list'))
        elif isinstance(files, dict) and rel in files and files[rel] and _sha(p) != files[rel]:
            out.append((rel, 0, 'private', 'changed since the export (hash differs from the manifest)'))
        if p.suffix.lower() in TEXT or p.stat().st_size < 2_000_000:
            try: text = p.read_text(encoding='utf-8')
            except UnicodeDecodeError: text = None
            if text is not None:
                out += scan_text(rel, text, terms)
                if approved is not None and p.suffix.lower() in ('.html', '.htm') and re.search(r'const CURATED_CAMERAS=', text):
                    try: out += Page(text).findings(approved, rel)
                    except ValueError as e: out.append((rel, 0, 'uncleared', f'embedded catalogs unreadable: {e}'))
    if isinstance(files, dict):
        for rel in sorted(set(files) - seen): out.append((rel, 0, 'private', 'listed in the manifest but missing'))
    pins = root / 'lookout-data' / 'pins.json'
    if approved is not None and pins.is_file() and not pins.is_symlink():   # every map network in a public build is approved
        want = map_networks(approved)
        try: groups = [g['key'] for g in json.loads(pins.read_text(encoding='utf-8')).get('groups', [])]
        except (ValueError, TypeError, KeyError): groups = None; out.append(('lookout-data/pins.json', 0, 'uncleared', 'unreadable'))
        if groups is not None and '*' not in want:
            bad = [k for k in groups if k not in want]
            if bad: out.append(('lookout-data/pins.json', 0, 'uncleared', f"{len(bad)} map network(s) not approved ({', '.join(bad[:5])})"))
        if groups is not None and isinstance(manifest, dict) :
            out += map_media_findings(json.loads(pins.read_text(encoding='utf-8')), approved)
    if approved is None and pins.is_file() and isinstance(manifest, dict) :
        snap = manifest.get('map_approvals')   # the Pages workflow: no approvals file, use the build's own snapshot
        if not (isinstance(snap, dict) and isinstance(snap.get('provider'), list) and isinstance(snap.get('catalog'), list)):
            out.append((MANIFEST, 0, 'uncleared', 'IA-off build without its map approval snapshot: export again'))
        else:
            sa = {'provider': set(snap['provider']), 'catalog': {f'{a}:{b}@{c}' if b else f'{a}:{c}' for a, b, c in snap['catalog']}}
            want = map_networks(sa)
            gk = [g.get('key') for g in json.loads(pins.read_text(encoding='utf-8')).get('groups', [])]
            bad = [k for k in gk if '*' not in want and k not in want]
            if bad: out.append(('lookout-data/pins.json', 0, 'uncleared', f"{len(bad)} map network(s) not in the build's approvals ({', '.join(bad[:5])})"))
            try: out += map_media_findings(json.loads(pins.read_text(encoding='utf-8')), sa)
            except ValueError as e: out.append(('lookout-data/pins.json', 0, 'uncleared', str(e)))
    out += git_findings(root, terms)
    return out


def map_media_findings(pins, approved):
    """The exporter's per-camera rule, checked again on a built IA-off folder against the approvals given now: a
    revoked or rebound map-live / map-history approval makes the old build fail, whatever its hashes say."""
    link_groups = {p[len(MAP_LINK):] for p in approved['provider'] if p.startswith(MAP_LINK)}
    live_ids, history_ids = map_media_approvals(approved, MAP_LIVE), map_media_approvals(approved, MAP_HISTORY)
    keys = [g.get('key') for g in pins.get('groups', [])]; ops = pins.get('ops', []); bad_live, bad_hist = [], []
    for r in pins.get('rows', []):
        k = keys[r[5]] if isinstance(r[5], int) and r[5] < len(keys) else None
        op = ops[r[4]].get('id') if isinstance(r[4], int) and r[4] < len(ops) and isinstance(ops[r[4]], dict) else None
        live_ok, hist_ok = media_allowed(k, r, op, link_groups, live_ids, history_ids)
        if r[9] and not live_ok: bad_live.append(r[0])
        if ((len(r) > 7 and r[7]) or (len(r) > 12 and r[12])) and not hist_ok: bad_hist.append(r[0])
    out = []
    if bad_live: out.append(('lookout-data/pins.json', 0, 'uncleared', f'{len(bad_live)} camera image(s) not approved now ({", ".join(bad_live[:5])})'))
    if bad_hist: out.append(('lookout-data/pins.json', 0, 'uncleared', f'{len(bad_hist)} camera history link(s) not approved now ({", ".join(bad_hist[:5])})'))
    return out


SITE_SKIP = ('README.md', MANIFEST)   # repository files that are not part of the published site
SITE_SKIP_DIRS = ('.github/', 'tools/')


def manifest_problems(m):
    if not isinstance(m, dict) or not isinstance(m.get('files'), list) or not m['files']: return 'no file list'
    paths = []
    for f in m['files']:
        if not isinstance(f, dict) or not isinstance(f.get('path'), str) or not re.fullmatch(r'[0-9a-f]{64}', str(f.get('sha256', ''))):
            return 'an entry without a path and SHA-256'
        if f['path'].startswith('/') or '..' in Path(f['path']).parts: return f'unsafe path {f["path"]!r}'
        paths.append(f['path'])
    if len(set(paths)) != len(paths): return 'a path listed twice'
    if 'index.html' not in paths: return 'no index.html'
    return ''


def build_site(root, out):
    """The folder GitHub Pages publishes: exactly the site files of a checked export (the manifest's files minus the
    repository-only ones), the map catalog included when it was exported. Refuses unless the check passes."""
    root, out = Path(root), Path(out)
    findings = check(root)
    if findings: return findings, []
    m = json.loads((root / MANIFEST).read_text(encoding='utf-8'))
    if out.exists() and any(out.iterdir()): raise ValueError(f'{out} is not empty')
    copied = []
    for f in m['files']:
        rel = f['path']
        if rel in SITE_SKIP or rel.startswith(SITE_SKIP_DIRS): continue
        (out / rel).parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(root / rel, out / rel); copied.append(rel)
    (out / '.nojekyll').touch()
    return [], copied


def _sha(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''): h.update(b)
    return h.hexdigest()


# ---------------------------------------------------------------- export
def read_file_list(path):
    """release/public_files.txt: `source -> destination` (or one path for both); # comments. Sources are relative to the
    release candidate; a source under release/public/ is a file written for the public repository only."""
    out = []
    for n, line in enumerate(Path(path).read_text(encoding='utf-8').splitlines(), 1):
        line = line.split('#', 1)[0].strip()
        if not line: continue
        src, _, dst = line.partition('->')
        src, dst = src.strip(), (dst.strip() or src.strip())
        if dst.startswith('/') or '..' in Path(dst).parts or src.startswith('/') or '..' in Path(src).parts:
            raise ValueError(f'{path}:{n}: paths must stay inside the folders')
        out.append((src, dst))
    return out


def _map_credit(pins, key):
    gi = [g['key'] for g in pins['groups']].index(key)
    names = sorted({pins['ops'][r[4]].get('attr') or pins['ops'][r[4]].get('name') or '' for r in pins['rows'] if r[5] == gi} - {''})
    return '; '.join(names[:12]) + (f' and {len(names) - 12} more operators' if len(names) > 12 else '')


def _credit_of(e, required):
    """The credit shown for an approved entry: the provider's required wording when there is one, else its own."""
    net = re.search(r'provider ([\w.-]+)', str(e[5]) if len(e) > 5 else '')
    r = required_for(required, e[1], *([net.group(1)] if net and e[0] == 'catalog' else []))
    own = e[3]
    if e[0] == 'provider' and not str(e[5]).startswith('network of'): own = e[2]   # a PROVIDERS line's 4th field is access, not credit
    return (r or {}).get('credit') or own, (r or {}).get('link', '')


def _link(url):
    return f'<a href="{html.escape(url)}" rel="noopener">{html.escape(url)}</a>' if url.startswith('https://') else ''


def attribution_findings(entries, required, out=None):
    """Release requirement: every approved source has a credit; a provider that asks for specific wording has it, and
    that wording is on the built credits page."""
    found = []
    page = ''
    if out is not None and (Path(out) / 'credits.html').exists(): page = (Path(out) / 'credits.html').read_text(encoding='utf-8')
    for e in entries:
        r = required_for(required, e[1])
        if r is not None and not r.get('credit'):
            found.append(('credits.html', 0, 'uncleared', f'{e[0]} {e[1]}: the provider asks for attribution wording that is not written yet (release/required_credits.csv: {r.get("condition", "")})'))
            continue
        credit, _ = _credit_of(e, required)
        if not credit.strip(): found.append(('credits.html', 0, 'uncleared', f'{e[0]} {e[1]} ({e[2]}): no credit'))
        elif page and html.escape(credit) not in page: found.append(('credits.html', 0, 'uncleared', f'{e[0]} {e[1]}: required credit missing from the page'))
    return found


def credits_page(entries, required=None):
    required = required or {}
    def row(e):
        credit, link = _credit_of(e, required)
        return (f'<tr><td>{html.escape(e[2])}</td><td>{html.escape(credit)}' + (f' · {_link(link)}' if link else '')
                + f'</td><td>{_link(e[4])}</td></tr>')
    rows = ''.join(row(e) for e in entries if e[0] != 'provider')
    provs = ''.join(f'<li>{html.escape(e[2])}: {html.escape(_credit_of(e, required)[0])}'
                    + (f' · {_link(_credit_of(e, required)[1])}' if _credit_of(e, required)[1] else '') + '</li>'
                    for e in entries if e[0] == 'provider')
    return f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LookOut · credits</title>
<style>body{{font:15px/1.55 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;color:#dfe8ec;background:#0f1a20}}a{{color:#7fd6c2}}table{{border-collapse:collapse;margin:1rem 0}}th,td{{border:1px solid #33454f;padding:.45rem .6rem;vertical-align:top;text-align:left}}th{{background:#18262e}}</style>
</head><body><p><a href="./">← Back to LookOut</a></p>
<h1>Credits</h1>
<p>LookOut shows pictures and readings that belong to the organizations below. LookOut does not own them, and showing
them here grants no right to reuse them. Each picture's own credit is shown next to it in the viewer.</p>
<h2>Cameras and camera networks</h2>
<table><tr><th>Camera or network</th><th>Credit</th><th>Source</th></tr>{rows or '<tr><td colspan="3">None yet.</td></tr>'}</table>
<h2>Base maps</h2>
<ul><li>USGS The National Map (basemap.nationalmap.gov), U.S. Geological Survey</li><li>OpenStreetMap: © OpenStreetMap contributors, data under the Open Database License</li></ul>
<h2>Services read in your browser</h2>
<ul>{provs or '<li>None.</li>'}</ul>
</body></html>
'''


def read_networks_js(path):
    t = Path(path).read_text(encoding='utf-8')
    m = re.search(r'window\.LOOKOUT_NETWORKS=(.*);\s*$', t, re.S)
    if not m: raise ValueError(f'{path}: not a networks.js written by sync_lookout_map.py')
    return json.loads(m.group(1))


def public_map(lookout_data, approved, required=None, ia_history=True):
    """pins.json and networks.js with only the approved map networks (all of them for lookout-catalog). Every kept
    network starts on, roads included; NPS and USGS networks keep only cameras the agency owns; an operator gets the
    provider's required credit when its own attribution is empty. Returns (pins, networks, report)."""
    required = required or {}
    d = Path(lookout_data)
    pins = json.loads((d / 'pins.json').read_text(encoding='utf-8')); nets = read_networks_js(d / 'networks.js')
    want = map_networks(approved)
    pins.setdefault('groups', []); pins.setdefault('ops', []); pins.setdefault('rows', [])
    keys = [g['key'] for g in pins['groups']]
    keep = [k for k in keys if '*' in want or k in want]
    gi = {k: i for i, k in enumerate(keep)}
    ops, opi, rows, left_out = [], {}, [], {}
    live_ids = map_media_approvals(approved, MAP_LIVE)
    history_ids = map_media_approvals(approved, MAP_HISTORY)
    found = set()
    mode_counts = {}
    groups = [dict(pins['groups'][keys.index(k)]) for k in keep]
    if not ia_history:
        groups = [{'key': g['key'], 'page': https_public_url(g.get('page'))} for g in groups]
    link_groups = {p[len(MAP_LINK):] for p in approved['provider'] if p.startswith(MAP_LINK)}
    if ia_history and (link_groups or live_ids or history_ids):
        raise ValueError('capability approvals currently supported only for IA-off exports (--live-only)')
    for r in pins['rows']:
        k = keys[r[5]]
        if k not in gi: continue
        o = pins['ops'][r[4]]
        if ia_history and OWNED_NETS.match(k) and not gov_owned(o.get('attr'), o.get('name'), o.get('id')):
            left_out[k] = left_out.get(k, 0) + 1; continue
        r = list(r)
        if not ia_history:
            # A link approval never implies display or playback. Mixed-ownership networks require per-view media approval.
            # Whole-network approvals for other sources grant live display only. History is a separate positive decision.
            found.add(r[0])
            img = https_public_url(r[9]) if r[6] == 0 else ''
            if r[0] in live_ids and live_ids[r[0]] != bound(url_host(img), o.get('id')):  # host: no case
                raise ValueError(f'{r[0]}: map-live approval is for {live_ids[r[0]] or "(no host#operator)"!r}, the catalog now has '
                                 f'{url_host(img) or "no image"}#{o.get("id") or "no operator"}; review the camera again')
            live = bool(img) and ((k not in link_groups and blanket_ok(k, o.get('id'), img)) or r[0] in live_ids)
            hist = r[0] in history_ids
            if hist:
                got = provider_archive_key(k, r) if len(r) > 12 else ''
                if history_ids[r[0]] != bound(got, o.get('id'), host=False):
                    raise ValueError(f'{r[0]}: map-history approval is for {history_ids[r[0]] or "(no key#operator)"!r}, the catalog '
                                     f'now has {got or "no supported key"}#{o.get("id") or "no operator"}; review the camera again')
            if k == 'phenocam' and (live or hist) and not (required.get(r[0]) or {}).get('credit'):
                raise ValueError(f'{r[0]}: PhenoCam requires site-specific acknowledgement in required credits')
            if k == 'hpwren' and live:
                raise ValueError('HPWREN live display requires separate license; hold until policy implementation is reviewed')
            page = https_public_url(r[8]) or https_public_url(groups[gi[k]].get('page'))
            # No private identifiers or hidden media in page-only rows. Only stills supported in this static map path.
            r[8] = page
            r[9] = https_public_url(r[9]) if live and r[6] == 0 else ''
            r[6] = 0 if r[9] else 3
            if len(r) > 12: r[12] = provider_archive_key(k, r) if hist else ''
            if hist and not (len(r) > 12 and r[12]):
                raise ValueError(f'{r[0]}: no matching supported provider history key')
            r[7] = 1 if hist else 0
            if not page:
                if r[0] in live_ids or hist: raise ValueError(f'{r[0]}: approved media has no public source page')
                continue
            if r[0] in live_ids and not r[9]: raise ValueError(f'{r[0]}: approved live still has no public image URL')
            r = r[:15]
            r[10] = 0  # do not export internal operator/capture approval provenance
            mode = 'live_and_history' if hist and r[9] else 'history_only' if hist else 'live' if r[9] else 'link_only'
            counts = mode_counts.setdefault(k, {})
            counts[mode] = counts.get(mode, 0) + 1
            # Site-specific credits must not share a network-wide operator slot.
            if k == 'phenocam' and (live or hist):
                o = dict(o, attr=with_required(o.get('attr') or o.get('name'), required[r[0]]['credit']))
            # Labels in the original catalog are not ownership evidence.
            if not live and not hist: o = dict(o, attr=o.get('name') or o.get('id') or '')
        opkey = (r[4], k, o.get('attr')) if not ia_history else r[4]
        if opkey not in opi:
            # The provider's required wording wins over the catalog's own label (a populated label
            # replaced it); looked up by network key and by operator id (the real WSDOT network is
            # 'wsdot-travel-information', operated by 'wsdot').
            req = required_for(required, MAP_PREFIX + k, k, o.get('id') or '')
            o = dict(o, attr=with_required(o.get('attr'), (req or {}).get('credit')) or o.get('name') or '')
            if not ia_history: o = {k: str(o.get(k) or '') for k in ('id', 'name', 'attr')}
            opi[opkey] = len(ops); ops.append(o)
        rows.append(r[:4] + [opi[opkey], gi[k]] + r[6:])
    if not ia_history and (set(live_ids) | set(history_ids)) - found:
        raise ValueError('map media approvals not present in an approved network: ' + ', '.join(sorted((set(live_ids) | set(history_ids)) - found)))
    counts = {k: 0 for k in keep}
    for r in rows: counts[keep[r[5]]] += 1
    out_nets = [dict(n, road=False, count=counts.get(n['key'], 0)) for n in nets if n['key'] in gi]
    report = {'networks': counts, 'left_out_not_agency_owned': left_out,
              'approved_but_not_in_catalog': sorted(want - set(keys) - {'*'})}
    if not ia_history:
        report['capabilities'] = mode_counts
        # Do not carry unknown top-level fields, operational annotations, or unused group/operator entries.
        return ({'generated_at': pins.get('generated_at',''), 'about':'Public camera source catalog', 'ops':ops, 'groups':groups,
                 'bases':['public source catalog'], 'tags':pins.get('tags',[]), 'rows':rows},
                [{'key': n['key'], 'name': n.get('name') or n['key'], 'count': n['count'],
                  'page': https_public_url(n.get('page')), 'road': False} for n in out_nets], report)
    return (dict(pins, ops=ops, groups=groups, rows=rows), out_nets, report)


def export(src_root, out, approved_path, list_path, terms_path, replace=False, lookout_data=None, required_path=None,
           ia_history=True, preview=False):
    src_root, out = Path(src_root), Path(out)
    if preview and ia_history: raise ValueError("unsigned preview requires --live-only")
    approved = read_approved(approved_path, preview=preview)
    if out.exists() and any(out.iterdir()):
        if not (replace and (out / MANIFEST).exists()):
            raise ValueError(f'{out} is not empty (use --replace only on a folder this tool built)')
        for p in list(out.iterdir()):
            if p.name == '.git': continue   # keep a repository the owner made there; only its files are rebuilt
            shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
    terms = read_terms(terms_path)
    required = read_required(required_path if required_path is not None else RELEASE / 'required_credits.csv')
    page = Page((src_root / STUDIO_SRC).read_text(encoding='utf-8'))
    if not ia_history and approved['provider'] & {'western-parks-direct','volcano-stills','phenocam','hakai-science','usgs-nims','usgs-ashcam','nims-media','nps','faa-weathercams','lookout-catalog'}:
        raise ValueError('IA-off: mixed ownership or unfiltered provider; use map link and explicit per-camera approvals instead')
    ids = _covered(page, approved)
    entries = [e for e in page.entries() if e[1] in approved[e[0]] or (e[0] == 'catalog' and e[1] in ids)]
    # map catalog networks (lookout-<key>, lookout-catalog) are shown through lookout-data, not the Studio page
    unknown = {k: sorted(x for x in approved[k] - {e[1] for e in page.entries() if e[0] == k}
                         if not (k == 'provider' and (x == LOOKOUT_CATALOG or x.startswith(MAP_PREFIX)))
                         and not (k == 'catalog' and is_map_camera(x))) for k in KINDS}
    files = []
    plan = read_file_list(list_path)
    if preview: plan = [(src, dst) for src, dst in plan if dst not in SITE_SKIP and not dst.startswith(SITE_SKIP_DIRS)]
    map_report = None
    if not ia_history and LOOKOUT_CATALOG in approved['provider']: raise ValueError('IA-off: approve individual map networks, not the entire catalog')
    if (map_media_approvals(approved, MAP_LIVE) or map_media_approvals(approved, MAP_HISTORY)) and not map_networks(approved):
        raise ValueError('map media approvals require their map network')
    if map_networks(approved):   # map networks are approved: the two synced files go with the page, filtered to them
        if not lookout_data: raise ValueError('map catalog networks are approved: give --lookout-data, the folder with pins.json and networks.js')
        for name in LOOKOUT_FILES:
            if not (Path(lookout_data) / Path(name).name).is_file(): raise ValueError(f'{Path(lookout_data) / Path(name).name}: not found (run lookout/publish/sync_lookout_map.py)')
        m_pins, m_nets, map_report = public_map(lookout_data, approved, required, ia_history=ia_history)
        for k in map_report['networks']:
            link = not ia_history and MAP_LINK+k in approved['provider']
            rid = (MAP_LINK if link else MAP_PREFIX) + k
            r = required_for(required, rid)
            entries.append(('map', rid, next((n['name'] for n in m_nets if n['key'] == k), k),
                            (r or {}).get('credit') or _map_credit(m_pins, k),
                            next((n.get('page') or '' for n in m_nets if n['key'] == k), ''), (r or {}).get('link', '')))
        for name in LOOKOUT_FILES: plan.append(('lookout-data:' + name, name))
    for src, dst in plan:
        target = out / dst; target.parent.mkdir(parents=True, exist_ok=True)
        if src == STUDIO_SRC:
            text = page.public(approved, required, ia_history)
            if preview: text = text.replace('<title>', '<title>UNSIGNED LOCAL PREVIEW | ', 1)
            target.write_text(text, encoding='utf-8')
        elif src == 'generated:credits': target.write_text(credits_page(entries, required), encoding='utf-8')
        elif src == 'lookout-data:lookout-data/pins.json': target.write_text(json.dumps(m_pins, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        elif src == 'lookout-data:lookout-data/networks.js':
            js = json.dumps(m_nets, ensure_ascii=True, separators=(',', ':')).replace('</', '<\\/')
            target.write_text(f'// Written by tools/public_release.py export from sync_lookout_map.py output.\nwindow.LOOKOUT_NETWORKS={js};\n', encoding='utf-8')
        else:
            s = src_root / src
            if not s.is_file() or s.is_symlink(): raise ValueError(f'{src}: not a regular file in the release candidate')
            shutil.copyfile(s, target)
        files.append({'path': dst, 'from': src, 'sha256': _sha(target), 'bytes': target.stat().st_size})
    commit = ''
    try: commit = subprocess.run(['git', '-C', str(src_root), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    except OSError: pass
    (out / MANIFEST).write_text(json.dumps({
        'ia_history': bool(ia_history), 'preview_only': bool(preview),
        # The approvals this build's map relies on (identifiers only: no signer, date or basis), so the Pages workflow's
        # plain `check .` enforces the per-camera rule too. Revocation is caught by `check --approved` before publishing.
        'map_approvals': {'provider': sorted(x for x in approved['provider'] if x.startswith(MAP_PREFIX)),
                          'catalog': [[x.partition(':')[0], *x.partition(':')[2].rpartition('@')[::2]] for x in sorted(approved['catalog']) if is_map_camera(x)]},
        'built_at': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'source_commit': commit,
        'approved': {k: len(approved[k]) for k in KINDS}, 'shown': {k: sum(1 for e in entries if e[0] == k) for k in KINDS},
        'approved_but_not_in_page': {k: v for k, v in unknown.items() if v},
        'approved_but_hidden': dict(hidden_approvals(page, approved)), 'map_catalog': map_report,
        'files': files}, indent=1) + '\n', encoding='utf-8')
    extra = []
    page_out = next((out / dst for src, dst in plan if src == STUDIO_SRC), None)
    if not ia_history and (page_out is None or IA_HISTORY_OFF not in page_out.read_text(encoding='utf-8')):
        extra.append((str(page_out), 0, 'ia-history', 'live-only build but IA history discovery is not switched off'))
    return check(out, approved, None, terms, allow_preview=preview) + attribution_findings(entries, required, out) + extra, unknown


# ---------------------------------------------------------------- command line
def report(findings, label):
    if not findings: print(f'PUBLIC RELEASE CHECK: PASS ({label})'); return 0
    by = {}
    for f in findings: by.setdefault(f[2], []).append(f)
    print(f'PUBLIC RELEASE CHECK: FAIL ({label}): {len(findings)} finding(s)')
    for cat in ('credential', 'personal', 'private', 'infrastructure', 'uncleared', *sorted(set(by)-{'credential','personal','private','infrastructure','uncleared'})):
        for rel, n, _, msg in by.get(cat, []):
            print(f'  [{cat}] {rel}{":" + str(n) if n else ""}  {msg}')
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    w = sub.add_parser('worksheet'); w.add_argument('--out', default=str(RELEASE / 'approval_worksheet.csv'))
    w.add_argument('--lookout-data', help='folder with networks.js: also list each map catalog network (provider lookout-<key>)')
    e = sub.add_parser('export'); e.add_argument('--out', required=True); e.add_argument('--replace', action='store_true')
    e.add_argument('--lookout-data', help='folder with pins.json and networks.js, needed when lookout-catalog or any lookout-<key> network is approved')
    e.add_argument('--required', default=str(RELEASE / 'required_credits.csv'), help='provider attribution wording (release requirement)')
    e.add_argument('--live-only', action='store_true', help='IA-off release: keep separately approved provider history')
    e.add_argument('--preview', action='store_true', help='unsigned local-only preview; requires --live-only; normal check and site refuse it')
    for p in (e,):
        p.add_argument('--approved', default=str(RELEASE / 'approved_sources.csv'))
        p.add_argument('--files', default=str(RELEASE / 'public_files.txt'))
        p.add_argument('--terms', default=str(RELEASE / 'personal_terms.txt'))
    si = sub.add_parser('site', help='build the GitHub Pages folder from a checked export'); si.add_argument('dir'); si.add_argument('out')
    c = sub.add_parser('check'); c.add_argument('dir')
    c.add_argument('--approved', help='approved_sources.csv (default: the release one when it exists)')
    c.add_argument('--files', help='a public file list; default: the folder\'s PUBLIC_MANIFEST.json if it has one')
    c.add_argument('--terms', default=str(RELEASE / 'personal_terms.txt'))
    a = ap.parse_args(argv)
    try:
        if a.cmd == 'worksheet':
            page = Page((HERE / STUDIO_SRC).read_text(encoding='utf-8'))
            with open(a.out, 'w', newline='', encoding='utf-8') as f:
                wr = csv.writer(f); wr.writerow(['kind', 'id', 'name', 'credit_or_access', 'page', 'notes'])
                rows = page.entries()
                if a.lookout_data:
                    for nt in read_networks_js(Path(a.lookout_data) / 'networks.js'):
                        rows.append(('provider', MAP_PREFIX + nt['key'], nt['name'], "Each camera's own operator", nt.get('page') or '',
                                     f"map catalog network of {nt.get('count')} cameras{' (roads)' if nt.get('road') else ''}; approving it shows all of them"
                                     + ('; NPS/USGS: only agency-owned cameras are public' if OWNED_NETS.match(nt['key']) else '')))
                for row in rows: wr.writerow(row)
            n = len(rows); print(f'{n} camera sources listed in {a.out}. Copy the rows you approve into '
                                           f'release/approved_sources.csv with approved_by, approved_at and basis.')
            return 0
        if a.cmd == 'export':
            findings, unknown = export(HERE, a.out, a.approved, a.files, a.terms, a.replace, a.lookout_data, a.required, not a.live_only, a.preview)
            mp = json.loads((Path(a.out) / MANIFEST).read_text(encoding='utf-8')).get('map_catalog')
            if mp:
                print(f"map catalog: {sum(mp['networks'].values())} cameras in {len(mp['networks'])} network(s), all on by default")
                for k, v in mp['left_out_not_agency_owned'].items(): print(f'note: {v} camera(s) of {k} left out: not shown as agency-owned')
                for k in mp['approved_but_not_in_catalog']: print(f'note: approved map network {k} is not in the synced catalog')
            for k, v in unknown.items():
                if v: print(f'note: {len(v)} approved {k} id(s) are not in the Studio page: {", ".join(v[:10])}')
            hid = json.loads((Path(a.out) / MANIFEST).read_text(encoding='utf-8')).get('approved_but_hidden') or {}
            for cid, why in hid.items(): print(f'note: approved {cid} will not show: {why}')
            return report(findings, f'export {a.out}')
        if a.cmd == 'site':
            findings, copied = build_site(a.dir, a.out)
            if findings: return report(findings, a.dir)
            print(f'site: {len(copied)} file(s) -> {a.out}: ' + ', '.join(copied)); return 0
        approved = read_approved(a.approved) if a.approved else (read_approved(RELEASE / 'approved_sources.csv') if (RELEASE / 'approved_sources.csv').exists() else None)
        files = None
        if a.files: files = {dst: '' for _, dst in read_file_list(a.files)}
        return report(check(a.dir, approved, files, read_terms(a.terms)), a.dir)
    except (ValueError, OSError) as ex:
        print(f'public_release: {ex}', file=sys.stderr); return 2


if __name__ == '__main__':
    sys.exit(main())
