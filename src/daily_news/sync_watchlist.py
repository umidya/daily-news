"""Build config/watchlist.yaml from the Notion CRM + local client folders.

Run locally when the roster changes:

    python -m daily_news.sync_watchlist

Notion is the authority on WHO is on the roster and in what state: the
📁 Clients table supplies clients + posture, the 🎯 Leads "Pipeline" table
supplies prospects + stage. The client folders (~/Desktop/Clients/*/CLAUDE.md)
only enrich a Notion row with aliases and an industry tag. A folder that has
no Notion row is NOT on the roster — folders outlive the relationship (a dead
lead's folder stays on disk), the CRM does not.

The Notion fetches are the only network calls. If the clients fetch fails the
script falls back to the folders; if the leads fetch fails prospects are left
empty. Both failures log loudly, and the monthly sync job refuses to push a
roster built on either.
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib import request as urlreq, error as urlerror

import yaml

from .config import (
    DEFAULT_CONFIG_DIR,
    PROJECT_ROOT,
    SelfEntity,
    Watchlist,
    WatchlistOrg,
)

log = logging.getLogger(__name__)

DEFAULT_CLIENTS_DIR = Path.home() / "Desktop" / "Clients"
DEFAULT_PEERS_PATH = DEFAULT_CONFIG_DIR / "peer_orgs.yaml"
DEFAULT_THEMES_PATH = DEFAULT_CONFIG_DIR / "thought_leadership_themes.yaml"
DEFAULT_SELF_PATH = DEFAULT_CONFIG_DIR / "self.yaml"
DEFAULT_WATCHLIST_PATH = DEFAULT_CONFIG_DIR / "watchlist.yaml"

NOTION_TOKEN_PATH = Path.home() / ".claude" / ".notion-token"
NOTION_VERSION = "2022-06-28"

# Optional local file pinning the two CRM tables by ID:
#
#     leads_database_id: <uuid>
#     clients_database_id: <uuid>
#
# Gitignored — this repo is public and workspace IDs do not belong in it.
# Without the file the tables are found by exact title. The leads table is
# titled "Pipeline" (it sits on a PAGE called 🎯 Leads), which is why the
# original search for a database with "Leads" in its title never found it.
NOTION_SOURCES_PATH = DEFAULT_CONFIG_DIR / "notion_sources.yaml"


def _pinned_database_id(key: str) -> Optional[str]:
    if not NOTION_SOURCES_PATH.exists():
        return None
    try:
        raw = yaml.safe_load(NOTION_SOURCES_PATH.read_text()) or {}
    except yaml.YAMLError as e:
        log.warning("YAML parse failed for %s: %s", NOTION_SOURCES_PATH, e)
        return None
    value = raw.get(key) if isinstance(raw, dict) else None
    return str(value).strip() or None if value else None


# Folders under ~/Desktop/Clients that are containers, not clients. Without
# this, "Lost Leads" (which holds archived prospect folders and has no
# CLAUDE.md of its own) gets picked up by the nested-folder branch below and
# lands on the watchlist as an org literally named "Lost Leads" — while the
# dead prospect inside it supplies the industry classification.
EXCLUDED_CLIENT_FOLDERS = {
    "lost leads",
    "archive",
    "archived",
    "_archive",
    "templates",
}


# --- Industry classification --------------------------------------------

# Keyword signal sets. The classifier counts hits per bucket; highest wins
# (with ties broken by declaration order below). Keywords are matched
# case-insensitively against the full body of a client CLAUDE.md.
_INDUSTRY_KEYWORDS: dict[str, list[str]] = {
    "higher_ed_canada": [
        "university", "post-secondary", "enrolment", "enrollment",
        "sem ", "irc c", "ircc", "pgwp", "college", "polytechnic", "faculty",
        "dean", "avp ", "academic", "registrar", "student recruitment",
        "international student",
    ],
    "canadian_real_estate": [
        "real estate", "brokerage", "realtor", "realty", "listing",
        "mls", "multifamily", "commercial real estate", "investment sales",
        "capital markets", "residential", "buyer", "seller", "mortgage",
        "agent recruitment", "cushman", "wakefield",
    ],
}


def classify_industry_from_text(text: str) -> str:
    """Pick the best-matching industry tag for a free-form text body.

    Returns one of the topic_keys (currently `higher_ed_canada` or
    `canadian_real_estate`) or "" when no signal is detected. Future-proof:
    add buckets to `_INDUSTRY_KEYWORDS` to extend.
    """
    if not text:
        return ""
    lower = text.lower()
    scores: dict[str, int] = {}
    for industry, kws in _INDUSTRY_KEYWORDS.items():
        scores[industry] = sum(1 for kw in kws if kw in lower)
    best = max(scores.items(), key=lambda kv: kv[1])
    return best[0] if best[1] > 0 else ""


# --- Client folder parsing ----------------------------------------------

_H1_RE = re.compile(r"^#\s+(?P<rest>.+?)\s*$", re.MULTILINE)
_ALIAS_PAREN_RE = re.compile(r"\(([^)]+)\)")
_TRAILING_QUALIFIER_RE = re.compile(r"\s*[—–\-]\s*.*$")  # — or – or -


def _parse_h1_org_and_aliases(h1_line: str) -> tuple[str, list[str]]:
    """Pull primary org name + aliases out of an H1 like:

      'Capilano University — Client File'
      'Mogul Realty Group (Mogul RG) — Client File'
      'Cushman & Wakefield Edmonton'
    """
    # First strip the trailing "— Client File" / "- Notes" qualifier.
    stripped = _TRAILING_QUALIFIER_RE.sub("", h1_line).strip()

    aliases: list[str] = []
    alias_match = _ALIAS_PAREN_RE.search(stripped)
    if alias_match:
        alias_text = alias_match.group(1)
        aliases = [a.strip() for a in alias_text.split(",") if a.strip()]
        stripped = _ALIAS_PAREN_RE.sub("", stripped).strip()

    return stripped, aliases


def _find_nested_claude_md(folder: Path) -> Optional[Path]:
    """Look one level deep for a CLAUDE.md (e.g., company/contact/CLAUDE.md)."""
    for child in folder.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        nested = child / "CLAUDE.md"
        if nested.is_file():
            return nested
    return None


# --- Posture detection --------------------------------------------------

_STATUS_BLOCK_RE = re.compile(r"##\s+Status\b(.+?)(?=\n##\s|\Z)", re.DOTALL | re.IGNORECASE)
_BULLET_RE = re.compile(r"^\s*[-*]\s+(.*)$", re.MULTILINE)
_H2_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
# Explicit escape hatch: put `<!-- watchlist: posture=active -->` anywhere in a
# client CLAUDE.md and the heuristic below is skipped entirely.
_POSTURE_OVERRIDE_RE = re.compile(
    r"<!--\s*watchlist:\s*posture\s*=\s*(active|wrapping|past|prospect)\s*-->",
    re.IGNORECASE,
)

VALID_POSTURES = ("active", "wrapping", "past", "prospect")


def detect_posture(text: str) -> str:
    """Classify a client's current posture from their CLAUDE.md.

    Reads ONLY the first bullet of the Status block, not the whole thing.
    Client files are written newest-first, so the block is a reverse-
    chronological history and scanning all of it means the oldest state can
    win. Columbia College is the case that proved it: the Status block opens
    with "PHASE 2 — IN PREP" and, four bullets down, still carries "PHASE 1
    COMPLETE — PAST CLIENT" from July. The old whole-block scan tagged the
    most active client on the roster `past`.

    An explicit `<!-- watchlist: posture=... -->` marker always wins.
    """
    override = _POSTURE_OVERRIDE_RE.search(text or "")
    if override:
        return override.group(1).lower()

    # Headings carry the verdict on some files. Capilano's opens with
    # "## ✅ ENGAGEMENT COMPLETE — 2026-07-15" and its only Status block is
    # "## Status (historical)", whose first bullet still describes the live
    # engagement — so bullet-reading alone called a finished engagement active.
    for heading in _H2_RE.findall(text or ""):
        h = heading.lower()
        if "engagement complete" in h or "past client" in h or "engagement closed" in h:
            return "past"

    status_match = _STATUS_BLOCK_RE.search(text or "")
    if not status_match:
        return "active"

    bullets = [b.strip() for b in _BULLET_RE.findall(status_match.group(1)) if b.strip()]
    if not bullets:
        return "active"
    current = bullets[0].lower()

    # Order matters: an unsigned proposal is a prospect even if the line also
    # says "active discussion", and "complete" beats "wrapping".
    if any(k in current for k in ("lead —", "lead -", "proposal sent", "prospect", "unsigned")):
        return "prospect"
    if "past client" in current or "complete —" in current or "engagement closed" in current:
        return "past"
    if "wrapped" in current or "completed engagement" in current or "wrapping" in current:
        return "wrapping"
    return "active"


def extract_client_from_folder(folder: Path) -> Optional[WatchlistOrg]:
    """Read folder/CLAUDE.md (or a one-level-nested CLAUDE.md) and turn it
    into a WatchlistOrg.

    Two folder shapes are supported:

      1. Flat (Capilano, Mogul): `<org>/CLAUDE.md`. H1 supplies the org name.
      2. Nested (Cushman & Wakefield Edmonton/Ian Newman/CLAUDE.md). The
         H1 typically names the person; the top folder is the company. We
         use the top folder name as the canonical org and still classify
         industry from the nested CLAUDE.md content.

    Returns None when no CLAUDE.md can be found at either depth, or when
    the flat-style CLAUDE.md lacks an H1 (we won't guess).
    """
    claude_path = folder / "CLAUDE.md"
    nested = False
    if not claude_path.is_file():
        found = _find_nested_claude_md(folder)
        if found is None:
            return None
        claude_path = found
        nested = True

    try:
        text = claude_path.read_text(encoding="utf-8")
    except OSError as e:
        log.warning("failed to read %s: %s", claude_path, e)
        return None

    if nested:
        # Top folder is authoritative — H1 is about an individual contact.
        org_name = folder.name
        aliases: list[str] = []
    else:
        h1_match = _H1_RE.search(text)
        if not h1_match:
            log.warning("%s has no H1 — skipping", claude_path)
            return None
        org_name, aliases = _parse_h1_org_and_aliases(h1_match.group("rest"))

    industry = classify_industry_from_text(text)

    posture = detect_posture(text)

    return WatchlistOrg(
        org=org_name,
        aliases=aliases,
        industry=industry,
        posture=posture,
    )


def iter_client_folders(clients_dir: Path) -> Iterable[Path]:
    """Yield each immediate subdirectory of clients_dir.

    Silently returns empty when clients_dir doesn't exist (e.g., running in
    CI where ~/Desktop/Clients isn't present)."""
    if not clients_dir.is_dir():
        return []
    return [
        p for p in clients_dir.iterdir()
        if p.is_dir()
        and not p.name.startswith(".")
        and p.name.strip().lower() not in EXCLUDED_CLIENT_FOLDERS
    ]


# --- Notion Leads fetch -------------------------------------------------

def _read_notion_token() -> Optional[str]:
    if not NOTION_TOKEN_PATH.exists():
        return None
    try:
        return NOTION_TOKEN_PATH.read_text().strip() or None
    except OSError:
        return None


def _notion_request(token: str, method: str, path: str, body: dict | None = None) -> dict:
    url = f"https://api.notion.com{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    data = json.dumps(body).encode() if body is not None else None
    req = urlreq.Request(url, data=data, headers=headers, method=method)
    with urlreq.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def _database_title(db: dict) -> str:
    return "".join(t.get("plain_text", "") for t in (db.get("title") or []))


def _resolve_database_id(token: str, pinned_id: Optional[str], titles: tuple[str, ...]) -> Optional[str]:
    """Return a queryable database ID: the pinned one if there is one and the
    integration can open it, otherwise the first accessible database whose
    title is exactly one of `titles` (case-insensitive). None when neither
    works."""
    if pinned_id:
        try:
            _notion_request(token, "GET", f"/v1/databases/{pinned_id}")
            return pinned_id
        except urlerror.HTTPError as e:
            if e.code in (401, 403):
                raise  # bad token — a title search would fail the same way
            log.warning("pinned Notion database not reachable (%s); searching by title", e)
    wanted = {t.lower() for t in titles}
    resp = _notion_request(token, "POST", "/v1/search", {
        "filter": {"property": "object", "value": "database"},
    })
    for result in resp.get("results", []):
        if _database_title(result).strip().lower() in wanted:
            return result.get("id")
    return None


def _query_all_rows(token: str, db_id: str) -> list[dict]:
    rows: list[dict] = []
    cursor: Optional[str] = None
    while True:
        body: dict = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        resp = _notion_request(token, "POST", f"/v1/databases/{db_id}/query", body)
        rows.extend(resp.get("results", []))
        if not resp.get("has_more"):
            return rows
        cursor = resp.get("next_cursor")


def _prop_text(prop: dict | None) -> str:
    """Plain text of a title / rich_text / select / status property."""
    if not prop:
        return ""
    ptype = prop.get("type")
    if ptype in ("title", "rich_text"):
        return "".join(t.get("plain_text", "") for t in (prop.get(ptype) or [])).strip()
    if ptype in ("select", "status"):
        val = prop.get(ptype)
        return (val.get("name") or "").strip() if val else ""
    return ""


def _prop_named(props: dict, *names: str) -> dict | None:
    """Case-insensitive property lookup by exact name, first match wins."""
    lowered = {k.lower(): v for k, v in props.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


_SPACED_DASH_RE = re.compile(r"\s+[—–-]\s+.*$")
_PAREN_RE = re.compile(r"\s*\(([^)]*)\)")


def clean_org_name(raw: str) -> tuple[str, list[str]]:
    """Reduce a CRM company cell to a searchable org name + aliases.

      'Example University (West campus)'         -> ('Example University', [])
      'Example Polytechnic University (EPU)'     -> ('Example Polytechnic University', ['EPU'])
      'Acme College — rebrand RFP (via partner)' -> ('Acme College', [])

    A parenthetical is kept as an alias only when it is a bare acronym;
    anything else is a note about the row, and a note inside a quoted Google
    News query matches nothing. Only a dash WITH spaces around it starts a
    qualifier, so hyphenated names survive.
    """
    text = _SPACED_DASH_RE.sub("", (raw or "").strip())
    aliases = [
        m.strip() for m in _PAREN_RE.findall(text)
        if m.strip() and len(m.strip()) <= 6 and m.strip().isupper()
    ]
    return _PAREN_RE.sub("", text).strip(), aliases


def _extract_lead_org(page: dict) -> Optional[WatchlistOrg]:
    """Turn one Pipeline row into a prospect.

    The org is the `Company` column. The row TITLE is the contact's name,
    which is useless as a news query — it is only the
    fallback for a row with no company filled in.
    """
    props = page.get("properties", {})
    title_text = ""
    for prop in props.values():
        if prop.get("type") == "title":
            title_text = _prop_text(prop)
    company = _prop_text(_prop_named(props, "Company", "Organization", "Organisation"))
    stage = _prop_text(_prop_named(props, "Stage", "Status")) or None

    org, aliases = clean_org_name(company or title_text)
    if not org:
        return None
    if stage and stage.lower() == "lost":
        return None  # filter out lost leads per spec
    notes = _prop_text(_prop_named(props, "Notes"))
    return WatchlistOrg(
        org=org,
        aliases=aliases,
        industry=classify_industry_from_text(f"{org} {notes}"),
        stage=stage,
    )


def _extract_client_org(page: dict) -> Optional[WatchlistOrg]:
    """Turn one 📁 Clients row into a client. Posture is the Status column
    lower-cased (active | wrapping | paused | past); blank means active."""
    props = page.get("properties", {})
    title_text = ""
    for prop in props.values():
        if prop.get("type") == "title":
            title_text = _prop_text(prop)
    org, aliases = clean_org_name(title_text)
    if not org:
        return None
    status = _prop_text(_prop_named(props, "Status")).lower()
    context = " ".join(
        _prop_text(_prop_named(props, name)) for name in ("Engagement", "Notes")
    )
    return WatchlistOrg(
        org=org,
        aliases=aliases,
        industry=classify_industry_from_text(f"{org} {context}"),
        posture=status or "active",
    )


def _require_token() -> str:
    token = _read_notion_token()
    if not token:
        raise RuntimeError(
            f"Notion token not found at {NOTION_TOKEN_PATH}. "
            f"See ~/.claude/bin/notion --help for setup."
        )
    return token


def _fetch_table(pinned_id: Optional[str], titles: tuple[str, ...], label: str,
                 extract: Callable[[dict], Optional[WatchlistOrg]]) -> list[WatchlistOrg]:
    token = _require_token()
    db_id = _resolve_database_id(token, pinned_id, titles)
    if not db_id:
        raise RuntimeError(
            f"Could not find an accessible {label} database in Notion. "
            f"Share it with the integration this token belongs to: open the "
            f"database in Notion → '...' → 'Connections' → add the integration."
        )
    out: list[WatchlistOrg] = []
    for page in _query_all_rows(token, db_id):
        org = extract(page)
        if org is not None:
            out.append(org)
    return out


def fetch_notion_leads() -> list[WatchlistOrg]:
    """Fetch every live lead from the 🎯 Leads "Pipeline" table.

    Raises with an actionable message when access fails so the caller can
    decide whether to swallow (sync script) or bubble (other use).
    """
    return _fetch_table(_pinned_database_id("leads_database_id"), ("Pipeline", "Leads"), "🎯 Leads (Pipeline)", _extract_lead_org)


def fetch_notion_clients() -> list[WatchlistOrg]:
    """Fetch every row of the 📁 Clients table. Raises like fetch_notion_leads."""
    return _fetch_table(_pinned_database_id("clients_database_id"), ("Clients",), "📁 Clients", _extract_client_org)


# --- Curated YAML files -------------------------------------------------

def _load_yaml_list(path: Path) -> list:
    if not path.exists():
        return []
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        log.warning("YAML parse failed for %s: %s", path, e)
        return []
    return list(raw or [])


def _load_peer_orgs(path: Path) -> list[WatchlistOrg]:
    out: list[WatchlistOrg] = []
    for item in _load_yaml_list(path):
        if not isinstance(item, dict) or "org" not in item:
            continue
        out.append(WatchlistOrg(
            org=str(item["org"]),
            industry=str(item.get("industry", "") or ""),
            relationship=item.get("relationship"),
        ))
    return out


def _load_self(path: Path) -> SelfEntity | None:
    """Read the curated config/self.yaml into a SelfEntity.

    Curated, not derived: there is no folder or Notion row that describes
    Midya to the pipeline, and guessing her identity from a client file would
    be worse than asking her to keep four lines of YAML current.
    """
    if not path.exists():
        log.warning(
            "%s not found — the briefing will not flag Midya's own coverage. "
            "Create it with org/aliases/bylines/domains.", path,
        )
        return None
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        log.warning("YAML parse failed for %s: %s", path, e)
        return None
    if not isinstance(raw, dict):
        log.warning("%s did not parse to a mapping", path)
        return None
    ent = SelfEntity(
        org=str(raw.get("org", "") or ""),
        aliases=[str(a) for a in (raw.get("aliases") or [])],
        bylines=[str(b) for b in (raw.get("bylines") or [])],
        domains=[str(d).lower() for d in (raw.get("domains") or [])],
        byline_outlets=[str(o).lower() for o in (raw.get("byline_outlets") or [])],
    )
    if not ent.is_configured():
        log.warning("%s is empty — no self-coverage detection will run.", path)
        return None
    return ent


def _load_themes(path: Path) -> list[str]:
    return [str(x) for x in _load_yaml_list(path)]


# --- Orchestration ------------------------------------------------------

def _org_keys(org: WatchlistOrg) -> set[str]:
    return {k.strip().lower() for k in [org.org, *org.aliases] if k and k.strip()}


def _enrich_from_folders(org: WatchlistOrg, folder_orgs: dict[str, WatchlistOrg]) -> WatchlistOrg:
    """Add what only the client file knows: aliases, and an industry tag read
    from the whole file rather than one CRM cell. Never touches posture/stage
    — Notion owns those."""
    match = None
    for key in _org_keys(org):
        if key in folder_orgs:
            match = folder_orgs[key]
            break
    if match is None:
        return org
    aliases = list(org.aliases)
    for a in [match.org, *match.aliases]:
        if a.strip().lower() not in _org_keys(org) | {x.lower() for x in aliases}:
            aliases.append(a)
    org.aliases = aliases
    org.industry = match.industry or org.industry
    return org


def build_watchlist_from_sources(
    *,
    clients_dir: Path,
    peers_path: Path,
    themes_path: Path,
    self_path: Path = DEFAULT_SELF_PATH,
    notion_fetcher: Callable[[], list[WatchlistOrg]] = fetch_notion_leads,
    notion_clients_fetcher: Optional[Callable[[], list[WatchlistOrg]]] = None,
) -> Watchlist:
    """Read every source and assemble a Watchlist.

    `notion_clients_fetcher=None` means "folders only" (the pre-Notion
    behaviour, and what the tests use); the CLI passes the real fetcher.
    Notion failures are caught here and logged — a watchlist still gets
    produced, and the log line is what the sync job keys its refusal on.
    """
    folder_list: list[WatchlistOrg] = []
    folder_orgs: dict[str, WatchlistOrg] = {}
    for folder in iter_client_folders(clients_dir):
        org = extract_client_from_folder(folder)
        if org is None:
            continue
        folder_list.append(org)
        for key in _org_keys(org) | {folder.name.strip().lower()}:
            folder_orgs.setdefault(key, org)

    clients: Optional[list[WatchlistOrg]] = None
    if notion_clients_fetcher is not None:
        try:
            fetched = list(notion_clients_fetcher())
            if not fetched:
                raise RuntimeError("the Clients table returned no rows")
            clients = [_enrich_from_folders(c, folder_orgs) for c in fetched]
        except Exception as e:
            log.warning(
                "Notion clients fetch failed (%s); falling back to the client "
                "folders, which may list orgs that are not clients. Resolve the "
                "cause and re-run the sync.",
                e,
            )
    if clients is None:
        clients = folder_list

    prospects: list[WatchlistOrg] = []
    try:
        prospects = [_enrich_from_folders(p, folder_orgs) for p in notion_fetcher()]
    except Exception as e:
        log.warning(
            "Notion leads fetch failed (%s); watchlist will have no prospects. "
            "Resolve the cause and re-run the sync.",
            e,
        )

    # An org is a client OR a prospect, never both; the client row wins.
    client_keys: set[str] = set()
    for c in clients:
        client_keys |= _org_keys(c)
    prospects = [p for p in prospects if not (_org_keys(p) & client_keys)]

    return Watchlist(
        clients=clients,
        prospects=prospects,
        peer_orgs=_load_peer_orgs(peers_path),
        thought_leadership_themes=_load_themes(themes_path),
        self_entity=_load_self(self_path),
        generated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
    )


# --- Serialization ------------------------------------------------------

def _org_to_dict(org: WatchlistOrg) -> dict:
    out: dict = {"org": org.org}
    if org.aliases:
        out["aliases"] = list(org.aliases)
    if org.industry:
        out["industry"] = org.industry
    if org.posture:
        out["posture"] = org.posture
    if org.stage:
        out["stage"] = org.stage
    if org.relationship:
        out["relationship"] = org.relationship
    if org.notes:
        out["notes"] = org.notes
    return out


def write_watchlist_yaml(wl: Watchlist, path: Path) -> None:
    """Serialize a Watchlist to YAML with a clear auto-generated header."""
    body: dict = {
        "generated_at": wl.generated_at,
    }
    if wl.self_entity is not None:
        body["self"] = {
            "org": wl.self_entity.org,
            "aliases": list(wl.self_entity.aliases),
            "bylines": list(wl.self_entity.bylines),
            "domains": list(wl.self_entity.domains),
            "byline_outlets": list(wl.self_entity.byline_outlets),
        }
    body.update({
        "clients": [_org_to_dict(c) for c in wl.clients],
        "prospects": [_org_to_dict(p) for p in wl.prospects],
        "peer_orgs": [_org_to_dict(o) for o in wl.peer_orgs],
        "thought_leadership_themes": list(wl.thought_leadership_themes),
    })
    header = (
        "# AUTO-GENERATED by daily_news.sync_watchlist — do not hand-edit.\n"
        "# Re-run `python -m daily_news.sync_watchlist` after roster changes.\n"
        "# Sources: Notion 📁 Clients + 🎯 Leads, ~/Desktop/Clients/*/CLAUDE.md, peer_orgs.yaml,\n"
        "# thought_leadership_themes.yaml, self.yaml.\n"
        "# Refreshed monthly by the com.midyau.daily-news-watchlist-sync launchd job.\n\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + yaml.safe_dump(body, sort_keys=False, allow_unicode=True))


# --- CLI ----------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync the daily-news watchlist.")
    parser.add_argument(
        "--clients-dir",
        type=Path,
        default=DEFAULT_CLIENTS_DIR,
        help="Directory of client subfolders (default: ~/Desktop/Clients).",
    )
    parser.add_argument(
        "--peers",
        type=Path,
        default=DEFAULT_PEERS_PATH,
        help="Path to peer_orgs.yaml (curated).",
    )
    parser.add_argument(
        "--themes",
        type=Path,
        default=DEFAULT_THEMES_PATH,
        help="Path to thought_leadership_themes.yaml (curated).",
    )
    parser.add_argument(
        "--self",
        dest="self_path",
        type=Path,
        default=DEFAULT_SELF_PATH,
        help="Path to self.yaml (curated — Midya's own identity).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_WATCHLIST_PATH,
        help="Output path for watchlist.yaml.",
    )
    parser.add_argument(
        "--no-notion",
        action="store_true",
        help="Skip Notion entirely: clients come from the folders, prospects are empty.",
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    fetcher: Callable[[], list[WatchlistOrg]] = (
        (lambda: []) if args.no_notion else fetch_notion_leads
    )

    wl = build_watchlist_from_sources(
        clients_dir=args.clients_dir,
        peers_path=args.peers,
        themes_path=args.themes,
        self_path=args.self_path,
        notion_fetcher=fetcher,
        notion_clients_fetcher=None if args.no_notion else fetch_notion_clients,
    )
    write_watchlist_yaml(wl, args.out)
    log.info(
        "Wrote %s: %d clients, %d prospects, %d peer orgs, %d themes",
        args.out, len(wl.clients), len(wl.prospects),
        len(wl.peer_orgs), len(wl.thought_leadership_themes),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
