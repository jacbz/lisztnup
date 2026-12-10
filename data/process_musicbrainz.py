"""process_musicbrainz.py

Transforms a hierarchical Musicbrainz JSON data extract into a flat, curated
dataset of classical works suitable for applications.

This script executes a multi-stage data processing pipeline:
1.  Loads composer and work data from 'musicbrainz.json'.
2.  Parses the raw data into structured Python classes.
3.  Filters out composers born before a configurable year.
4.  Generates a list of "Work Candidates" (Root Works).
5.  Calculates a "Work Significance Score" (WSS) for every candidate.
6.  Applies manual exclusions (works/composers) immediately to prune the dataset.
7.  Resolves musical overlaps (The "Vivaldi" Logic):
    - If a specific MusicBrainz sub-work (e.g., "Spring") is contained in multiple
      root works (e.g., "The Four Seasons" and "Op. 8"), it is assigned strictly
      to the root work with the highest WSS. It is removed from lower-scoring parents.
8.  Resolves metadata overlaps (The "Bad Tagging" Logic):
    - A specific Deezer ID must map to exactly ONE part in the entire dataset.
    - If a Deezer ID appears in multiple parts within the SAME work (e.g., mapped to
      both "Mov 1" and "Mov 2"), it is banned.
    - If a Deezer ID appears in parts of DIFFERENT works, it is banned.
9.  Renormalization: If the top-scoring part (100.0) was removed in steps 7 or 8,
    the remaining parts are re-scaled so the new best part becomes 100.0.
10. Filters works by the global WSS threshold.
11. Applies dynamic part filtering (higher WSS works allow lower-scoring parts).
12. Formats part names by stripping redundant work-name prefixes.
13. Finalizes the composer list and calculates composer scores.
14. Saves data to 'lisztnup.json' and generates markdown reports.
"""

import json
import logging
import math
import os
import re
import unicodedata
from copy import deepcopy
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
import subprocess
from typing import Dict, List, Optional, Set, Any, Tuple
import yaml
import pycountry
import urllib.parse

# Module-level logger – writes to process_musicbrainz.log
log = logging.getLogger("lisztnup")

# ==============================================================================
# --- Configuration Constants ---
# ==============================================================================

# --- Data Filtering Thresholds ---
MIN_WORKS_PER_COMPOSER = 1      # Composers with fewer final works than this will be dropped.
MIN_BIRTH_YEAR = 1400           # Composers born before this year will be dropped.
MIN_RECORDINGS_PER_PART = 3     # Leaf works (parts) with fewer recordings will be dropped at the start.
MINIMUM_WSS = 1.4               # The absolute minimum Work Significance Score for a work to be considered.

# --- Popularity Scoring Parameters ---
POPULARITY_ALPHA = 0.5          # Balances peak vs. average part popularity in the WSS formula.
                                # 0.0 = pure average; 1.0 = pure peak.

# --- Output GID Compression ---
SHORT_GID_LENGTH = 8

# Remove date-anomaly GIDs from add_year_numbers/checked_gids.txt so they can be retried.
REMOVE_DATE_ANOMALIES_FROM_CHECKED_GIDS = False

# --- Dynamic Part Score Filter Configuration ---
# This creates a sliding scale for the minimum part score. A work with a low WSS
# requires its parts to be highly significant (closer to 100), while a work with a
# very high WSS can include parts that are less significant relative to its main hit.
DYNAMIC_PART_SCORE_FILTER = {
    "WSS_LOWER_BOUND": MINIMUM_WSS, # WSS at which the part score requirement is highest.
    "WSS_UPPER_BOUND": 6.5,         # WSS at which the part score requirement is lowest.
    "PART_SCORE_AT_LOWER_WSS": 90,  # Required part score (0-100) for a work with WSS <= LOWER_BOUND.
    "PART_SCORE_AT_UPPER_WSS": 75,  # Required part score (0-100) for a work with WSS >= UPPER_BOUND.
}
MIN_PARTS_KEPT = 3              # The top N parts of a work always pass the dynamic filter...
MIN_PARTS_KEPT_FLOOR = 50.0     # ...as long as their part score is at least this.

# --- Part Name Formatting ---
# Work-name prefixes are stripped from part names all-or-nothing per work, except that parts
# that don't carry the prefix (up to PART_RENAME_MAX_BLOCKER_SHARE of the parts, at least one) may
# keep their name in a work with at least PART_RENAME_MIN_PARTS_FOR_EXCEPTION parts.
PART_RENAME_MAX_BLOCKER_SHARE = 0.3
PART_RENAME_MIN_PARTS_FOR_EXCEPTION = 3

# --- Work Type Transformation Rules ---
TYPE_MAPPING = {
    "Aria": "vocal", "Song": "vocal", "Song-cycle": "vocal", "Madrigal": "vocal",
    "Mass": "vocal", "Cantata": "vocal", "Oratorio": "vocal", "Motet": "vocal", "Vocal": "vocal",
    "Opera": "opera", "Operetta": "opera", "Zarzuela": "opera",
    "Ballet": "ballet",
    "Incidental music": "orchestral", "Symphony": "orchestral", "Symphonic poem": "orchestral",
    "Overture": "orchestral", "Suite": "other", "Orchestral": "orchestral",
    "Concerto": "concerto",
    "Chamber": "chamber",
    "Quartet": "chamber",
    "Sonata": "other", "Partita": "other"
}

# --- Recording Selection Preferences ---
LABEL_PREFERENCE = [
    "Deutsche Grammophon", "EMI", "Decca", "Hyperion", "Chandos", "Universal", "Philips"
]

# --- Country Normalization ---
# Maps MusicBrainz area names to ISO 3166-1 alpha-2 codes.
# Historical/regional names that don't appear in COUNTRY_TO_ALPHA2 are
# resolved here first, then everything is converted to alpha-2.
COUNTRY_REGION_MAP: Dict[str, str] = {
    # Sub-country areas in the 2026-11 dump
    "Fort Collins": "US",
    "Washington, D.C.": "US",
    "New York": "US",
    "Ohio": "US",
    "Brooklyn": "US",
    "Los Angeles": "US",
    "Philadelphia": "US",
    "Tulsa": "US",
    "Brighton and Hove": "GB",
    "West Midlands": "GB",
    "London": "GB",
    "Canberra": "AU",
    "País Vasco": "ES",
    "Cape Verde": "CV",
    "Verona": "IT",
    "Berlin": "DE",
    "Stockholm": "SE",
    "Tehran": "IR",
    "England": "GB",
    "Scotland": "GB",
    "Wales": "GB",
    "Flanders": "BE",
    "Napoli": "IT",
    "Czechoslovakia": "CZ",
    "South Korea": "KR",
    "Russia": "RU",
    "Québec": "CA",
    "East Germany": "DE",
    "Hertfordshire": "GB",
    "Sittard-Geleen": "NL",
}

# Per-composer country overrides by full GID (alpha-2).
# Used for dissolved states (Soviet Union), composers with null MusicBrainz area,
# and expatriates whose MusicBrainz area is where they settled, not their nationality.
COUNTRY_COMPOSER_MAP: Dict[str, str] = {
    # Soviet Union / 'Europe' areas (2026-11 dump)
    "6d433650-e73c-4fd7-a201-4ab41c623219": "RU",  # Jurowski, Vladimir
    "2c07fce9-7a26-4516-93a2-af5f28774621": "RU",  # Khachaturian, Karen
    "ee0e4459-130e-47f5-86b3-ebe0175c0862": "AM",  # Kushnaryov, Khristofor
    "9ba6db8c-9385-4eae-bcb2-ac5f3dae733f": "RU",  # Lourié, Arthur Vincent
    "3b37ac19-18bc-4a8e-9087-2d1f72fbd481": "RU",  # Polovinkin, Leonid
    "c79358f3-246d-4606-b3d0-6e9aa83bc7c9": "RU",  # Protopopov, Sergei
    "e7eb6e3d-540a-48cf-8e45-e853f77ae85a": "RU",  # Shaporin, Yuri
    "a4966aba-9075-466e-94c7-2470f6cdd9d0": "RU",  # Shebalin, Vissarion
    "78cb49b3-b465-4372-b8a5-c1179fde2edf": "GE",  # Tsintsadze, Sulkhan
    "d26d92a1-1402-45bc-8e9e-ddab1e207c51": "RU",  # Volkonsky, Andrei
    "75ee71db-71c0-42fd-a814-c5c9e3eab5cf": "CH",  # Du Puy, Édouard (area 'Europe')
    "f59726f4-a4e0-4667-98ca-db40a242ebc3": "SE",  # Maros, Miklós (area 'Europe')
    "92eb2552-7e5c-4dd5-99d3-22a8a92084d2": "US",  # Ming Tsao (area 'Europe')
    # No area in MusicBrainz (2026-11 dump)
    "4c8a01d4-73a8-4b43-be37-8367b830e438": "IR",  # Babaiee, Pedram
    "b0622caf-9ff1-46f9-8118-dc18338acdd8": "RU",  # Bagri, Yuri (unverified)
    "fdddf412-1cab-40f9-9779-f88cce70f5d6": "CU",  # Castellanos, Tania
    "391ae460-914c-4dd1-b6e1-060597540d0a": "US",  # Chajes, Julius
    "e25b645d-f192-4a10-b18d-80d739fdbc3d": "GB",  # Clements, John (unverified)
    "4f64ef6d-cfab-49b2-882b-f0b25d626f17": "AT",  # Dubez, Johann
    "6c9de565-ed48-4960-8780-1340a8ccd84d": "US",  # Freeman, Alex
    "8bfca7e7-3421-4285-9efb-d682fc27a429": "US",  # Goodman, Todd (unverified)
    "751ad8e1-6fca-4218-ab46-300b4dd04139": "RU",  # Isserlis, Julius
    "172aff28-8814-46e7-9316-a36c47f94449": "IT",  # Lenzi, Carlo
    "52f19bc1-3944-4351-9bf0-7a477c67e59d": "GB",  # Matteis, Nicola Jr
    "96bcce53-41c3-4067-9572-a2bb293550d5": "US",  # Morse, Robert Gorham (unverified)
    "3d1e7ad7-08d7-489d-b042-5027ed4d81b7": "RU",  # Obukhov, Nikolai
    "e4fb7213-500a-4cde-b850-9a1f507973a8": "RU",  # Pavlistcheff, Nicolas
    "52a54a1c-814f-4ccf-891d-4b3a88b04436": "UA",  # Polupayenko, Mikhail
    "5afd66e1-7ae5-449a-890a-ed9054013ba8": "IR",  # Safaian, Arash
    "408a175e-c646-4bbb-bfeb-dc02315fafde": "IT",  # Sales, Pietro Pompeo
    "7e6ccf5f-6e51-4a9a-81cc-a48fe5c08b52": "DE",  # Simrock, Heinrich
    "195e6543-9c23-4deb-a959-7c14dbd0dac7": "DE",  # Tod, Eduard Adolf
    "e9929b03-fab0-47a9-b2c9-66e7f209c1a4": "US",  # Worrall, Henry
    "a12bfe28-8700-42ff-a6d2-5a24f99bf019": "DK",  # Zielche, Hans Hinrich
    "14879f33-ca30-400a-9ca6-053fe43a4d77": "MK",  # Zografski, Tomislav
    # Soviet Union
    "c74a60bb-7f8b-4d73-90d0-c993861b8779": "AM",  # Babajanian, Arno
    "9654ff1f-1d6d-4673-973e-a4b42c1e8469": "RU",  # Blumenfeld, Felix
    "96c39679-7de4-48d1-a9ea-d8840296bb73": "RU",  # Kabalevsky, Dmitri
    "fa25cd1f-beeb-4718-b4bb-d3da4f53539f": "AM",  # Khachaturian, Aram
    "5486f401-0f75-4e65-ae02-d54bdb25c83e": "RU",  # Mosolov, Alexander
    "2382cbc9-dd4e-4fc8-a92e-5391f70bd3b2": "RU",  # Schnittke, Alfred
    "58db9420-92fe-4921-b89f-53d1fe65cefd": "RS",  # Tajčević, Marko
    "554fbabf-54f4-4640-8eb6-88693b6085c7": "PL",  # Weinberg, Mieczysław
    # Null area
    "0e3cc8e1-7bfe-4110-830e-dca6e8e6a999": "SI",  # Gallus, Jacobus
    "9a99004f-87b1-4598-b049-ff79d9993357": "GB",  # Richards, David
    # Expatriates (MusicBrainz area records residence, not nationality)
    "456596a9-1d4f-4b47-b4e0-ac402ca672b0": "FI",  # Saariaho, Kaija
}

# Deezer IDs excluded via external configuration files (loaded in main)
EXCLUDED_DEEZER_IDS: Set[int] = set([])
BANNED_DEEZER_IDS: Set[int] = set([])


# ==============================================================================
# --- Title Similarity Helpers (for part-name formatting) ---
# ==============================================================================

def _normalize_punctuation(text: str) -> str:
    """Replace smart quotes and apostrophes with their ASCII equivalents.

    Each replacement is a single-char-to-single-char mapping, so the
    string length is preserved.  This allows index arithmetic on the
    original string to remain valid after matching against the
    normalized version.
    """
    return (
        text
        .replace("\u2018", "'")   # \u2018 LEFT SINGLE QUOTATION MARK
        .replace("\u2019", "'")   # \u2019 RIGHT SINGLE QUOTATION MARK
        .replace("\u201A", "'")   # \u201a SINGLE LOW-9 QUOTATION MARK
        .replace("\u201C", '"')   # \u201c LEFT DOUBLE QUOTATION MARK
        .replace("\u201D", '"')   # \u201d RIGHT DOUBLE QUOTATION MARK
        .replace("\u201E", '"')   # \u201e DOUBLE LOW-9 QUOTATION MARK
        .replace("\u2010", "-")   # \u2010 HYPHEN
        .replace("\u2011", "-")   # \u2011 NON-BREAKING HYPHEN
    )


_BWV_VERSION_TAIL_RE = re.compile(r"BWV\s?\d+\.\d+/{1,2}(\d+[a-z]?)\b")

# Catalogue numbers: system + number + optional letter (+ ":N" for Hob./TWV-style keys).
# Single-letter systems need the dot so "D major" or "K 2" noise doesn't match.
_CATALOGUE_RE = re.compile(
    r"\b(op|BWV|KV|K\.|D\.|Hob\.?|HWV|RV|WoO|TWV|BuxWV|Wq|S\.|Sz|FP|Z\.|SWV|L\.|B\.|JW|Op)\.?\s*"
    r"((?:[IVX]+[a-z]?:)?\d+[a-zA-Z]?(?::[A-Za-z]?\d+)?)(\.\d+)?",
)


def _catalogue_keys(text: str) -> Set[Tuple[str, str]]:
    """Extracts (system, number) catalogue keys, e.g. {('op', '124')}."""
    return {
        (_catalogue_system(m.group(1)), m.group(2))
        for m in _CATALOGUE_RE.finditer(text or "")
    }


def _catalogue_system(raw: str) -> str:
    system = raw.rstrip(".").casefold()
    return "k" if system == "kv" else system


_ARRANGER_SUFFIX_RE = re.compile(r"\s*\((?:orch|arr)\.[^)]*\)", re.IGNORECASE)

_FULL_GID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def normalize_name_for_matching(text: str) -> str:
    """Normalizes a composer or work name for config lookups.

    MusicBrainz renames and re-hyphenates artists (U+2010 vs ASCII hyphen),
    so config keys are compared after NFKC, hyphen and quote normalization,
    case folding, and stripping the trailing ", " of mononym sort names.
    """
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = normalized.replace("\u2010", "-").replace("\u2011", "-")
    normalized = _normalize_punctuation(normalized)
    return normalized.casefold().strip().rstrip(",").strip()


def _tokenize_title(text: str) -> Set[str]:
    """Splits a string into a set of normalized word tokens for similarity comparison."""
    normalized = unicodedata.normalize("NFD", text.lower())
    stripped = re.sub(r"[\u0300-\u036f]", "", normalized)  # remove combining marks
    return set(token for token in re.split(r"[^a-z0-9]+", stripped) if token)


def _are_titles_similar(title_a: str, title_b: str) -> bool:
    """
    Checks whether two title strings are semantically similar
    using a token-based Jaccard Index (threshold > 0.5).
    """
    tokens_a = _tokenize_title(title_a)
    tokens_b = _tokenize_title(title_b)
    union = tokens_a | tokens_b
    if not union:
        return False
    score = len(tokens_a & tokens_b) / len(union)
    return score > 0.5


# Pattern for qualifier phrases (e.g. "for cello and piano", "op. 12")
# that can appear between the work name and the movement identifier.
_QUALIFIER_PREFIX_RE = re.compile(
    r"^(?:for\b|pour\b|für\b|op\.?\s*|in\s+[A-G]).*?\s?:\s+", re.IGNORECASE
)


_PREFIX_CATALOGUE_RE = re.compile(
    r"\b(BWV|HWV|RV|KV|K|D|Hob\.?\s*[IVXL]+:|op|WoO|S|L|FP|TWV|BuxWV|SWV|M|B|Sz|BB|JW|WWV|WD|TrV|R|H)\.?\s*(\d+)",
    re.IGNORECASE,
)
_PREFIX_NUMBER_RE = re.compile(r"\b(?:no|nr|n[º°o])\.?\s*\d+|\b[IVX]+a?\b", re.IGNORECASE)


def _shared_translated_prefix(part_names: List[str], work_name: str) -> Optional[str]:
    """The "X: " prefix shared by all parts when X names the same work as work_name in another language.

    MusicBrainz parts keep the original-language title ("Toccata und Fuge d-Moll, BWV 565: I. Toccata")
    while the work may use an English alias. X counts as the same work when both carry the same catalogue
    numbers and X names no number within a set ("no. 6", "IIa") that the work name lacks.
    """
    if len(part_names) < 2 or not all(": " in p for p in part_names):
        return None
    prefixes = {p.split(": ", 1)[0] for p in part_names}
    if len(prefixes) != 1:
        return None
    prefix = prefixes.pop()

    def catalogue(t: str) -> set:
        return {(m.group(1).lower(), m.group(2)) for m in _PREFIX_CATALOGUE_RE.finditer(t)}

    def numbers(t: str) -> set:
        return {re.sub(r"\W", "", x).lower() for x in _PREFIX_NUMBER_RE.findall(t)}

    if not catalogue(prefix) or catalogue(prefix) != catalogue(work_name):
        return None
    if not numbers(prefix) <= numbers(work_name):
        return None
    return prefix


def _strip_qualifier_prefix(text: str) -> str:
    """Strip a leading qualifier phrase ending with ': ' from *text*.

    After the work-name prefix has been removed, the remainder may still
    start with a qualifier like "for cello and piano: " or "op. 12: ".
    This function strips that qualifier so only the movement content
    remains.  If the text doesn't start with a recognised qualifier, it
    is returned unchanged.
    """
    m = _QUALIFIER_PREFIX_RE.match(text)
    if m:
        rest = text[m.end():].strip()
        if rest:
            return rest
    return text


# ==============================================================================
# --- Version Family Helpers (stage 3.2) ---
# ==============================================================================

# Köchel alternates follow the first number: "K. 385f / 396", "K. 386b / 412 / KV 514".
_KOECHEL_ALTERNATE_RE = re.compile(r"\s*/\s*(?:KV|K\.?\d?)?\s*(\d+[a-zA-Z]?)\b")
# Keys ('in D major', 'Es-Dur') are left out of the title comparison.
_KEY_PHRASE_RE = re.compile(
    r"\b(?:in\s+)?[A-Ha-h](?:[\s-]?(?:flat|sharp|b|is|es|s))?[\s-](?:major|minor|dur|moll)\b", re.IGNORECASE
)
_TITLE_STOP_WORDS = {
    "a", "an", "and", "the", "of", "for", "in", "on", "no", "nr", "op", "de", "du", "des", "la", "le", "les",
    "il", "lo", "di", "del", "der", "die", "das", "und", "fur", "et", "e", "with", "major", "minor", "dur", "moll",
}
_LEADING_INDEX_RE = re.compile(r"^\s*(?:no\.?|nr\.?|n[°º])?\s*(\d+|[IVXLC]+)\b[.:)]?\s", re.IGNORECASE)


def _version_catalogue_numbers(name: str) -> Dict[str, Set[str]]:
    """Base catalogue numbers per system: 'BWV 245.1' -> {'bwv': {'245'}}.

    The '.n' version and the letter suffix are dropped (BWV 815a, HWV 7a, Hob. XX:1C),
    except for Köchel numbers, whose letters are K6 numbers of other works (K. 385f).
    Köchel alternates after a slash count as the same work (K. 396/385f = K. 385f/396).
    """
    numbers: Dict[str, Set[str]] = defaultdict(set)
    for m in _CATALOGUE_RE.finditer(name or ""):
        system = _catalogue_system(m.group(1))
        number = m.group(2)
        if system == "k":
            numbers[system].add(number.lower())
            rest = name[m.end():]
            while True:
                alt = _KOECHEL_ALTERNATE_RE.match(rest)
                if not alt:
                    break
                numbers[system].add(alt.group(1).lower())
                rest = rest[alt.end():]
        else:
            numbers[system].add(re.sub(r"(?<=\d)[a-zA-Z]$", "", number).upper())
    return numbers


def _is_version_specific(name: str) -> bool:
    """True for a version entry: a ".n" or letter suffix on its catalogue number (BWV 245.1,
    BWV 815a, HWV 7a). Umbrella works have neither. Köchel letters are K6 numbers, not versions."""
    for m in _CATALOGUE_RE.finditer(name or ""):
        letter_suffix = re.search(r"\d[a-zA-Z]$", m.group(2)) and not name[m.end():m.end() + 1].isalpha()
        if m.group(3) or (_catalogue_system(m.group(1)) != "k" and letter_suffix):
            return True
    return False


def _version_title_tokens(name: str) -> Set[str]:
    """Title tokens without catalogue numbers, '(orch./arr. X)', keys and stop-words."""
    text = _ARRANGER_SUFFIX_RE.sub(" ", name or "")
    text = _CATALOGUE_RE.sub(" ", text)
    text = _KEY_PHRASE_RE.sub(" ", text)
    return {t for t in _tokenize_title(text) if t not in _TITLE_STOP_WORDS}


def _jaccard(tokens_a: Set[str], tokens_b: Set[str]) -> float:
    union = tokens_a | tokens_b
    return len(tokens_a & tokens_b) / len(union) if union else 0.0


def _version_identity(name_a: str, name_b: str) -> Tuple[bool, str]:
    """Identity test for two works of one version family.

    Same piece if they share a base catalogue number or have a title Jaccard >= 0.5,
    and no catalogue system present in both disagrees (BWV 608 vs 729, op. 72b vs op. 138).
    """
    numbers_a, numbers_b = _version_catalogue_numbers(name_a), _version_catalogue_numbers(name_b)
    shared_systems = set(numbers_a) & set(numbers_b)
    conflicts = [s for s in shared_systems if not numbers_a[s] & numbers_b[s]]
    if conflicts:
        return False, "conflicting " + ", ".join(sorted(conflicts))
    shared = [f"{s} {sorted(numbers_a[s] & numbers_b[s])[0]}" for s in sorted(shared_systems)]
    if shared:
        return True, "same number " + ", ".join(shared)
    score = _jaccard(_version_title_tokens(name_a), _version_title_tokens(name_b))
    if score >= 0.5:
        return True, f"title jaccard {score:.2f}"
    return False, f"title jaccard {score:.2f}"


# ==============================================================================
# --- Data Class Definitions ---
# ==============================================================================

# --- Input Data Classes (matching 'musicbrainz.json') ---
@dataclass
class MBRecording:
    """Represents a single recording from the Musicbrainz data."""
    gid: str
    name: str
    isrc: str
    label: Optional[str]
    deezerId: int

@dataclass
class MBWork:
    """Represents a single work (which can have sub-works) from the Musicbrainz data."""
    gid: str
    name: str
    type: str
    begin_year: Optional[int]
    end_year: Optional[int]
    recordings: List[MBRecording]
    subworks: List["MBWork"]
    total_recordings_count: int = 0
    total_subworks_count: int = 0
    # Smallest MB work id reachable through version links (top-level works only, from the query).
    version_family: Optional[int] = None

@dataclass
class MBComposer:
    """Represents a single composer and their top-level works from the Musicbrainz data."""
    gid: str
    name: str
    birth_year: int
    death_year: Optional[int]
    gender: str
    country: str
    works: List[MBWork]


# --- Output Data Classes (for 'lisztnup.json') ---
@dataclass
class FinalPart:
    """
    Represents a single, curated part of a work in the final dataset.
    Holds the MB GID for internal deduplication, and outputs a short GID.
    """
    gid: str  # Internal use: MusicBrainz GID for deduplication
    name: str
    deezer: List[int]
    score: float  # Relative score (0-100) compared to the work's most popular part.

    def to_dict(self) -> Dict[str, Any]:
        """Returns dictionary representation for output."""
        return {
            "gid": short_gid(self.gid),
            "name": self.name,
            "deezer": self.deezer,
            "score": self.score
        }

@dataclass
class FinalWork:
    """Represents a single, curated root work in the final dataset."""
    gid: str
    composer: str
    name: str
    type: str
    begin_year: Optional[int]
    end_year: Optional[int]
    score: float  # The absolute Work Significance Score (WSS).
    parts: List[FinalPart]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "gid": short_gid(self.gid),
            "composer_gid": self.composer,
            "name": self.name,
            "type": self.type,
            "begin_year": self.begin_year,
            "end_year": self.end_year,
            "score": self.score,
            "parts": [p.to_dict() for p in self.parts]
        }

@dataclass
class FinalComposer:
    """Represents a composer present in the final dataset."""
    gid: str
    name: str
    birth_year: int
    death_year: Optional[int]
    gender: str
    country: str
    score: float

    def to_dict(self) -> Dict[str, Any]:
        return self.__dict__

@dataclass
class FinalOutput:
    """Top-level container for the final JSON output."""
    composers: List[FinalComposer]
    works: List[FinalWork]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "composers": [c.to_dict() for c in self.composers],
            "works": [w.to_dict() for w in self.works],
        }

# ==============================================================================
# --- Main Processing Class ---
# ==============================================================================

class MusicbrainzProcessor:
    """
    Orchestrates the transformation of hierarchical Musicbrainz data into a
    flat, curated dataset.
    """

    def __init__(
        self,
        composers_data: List[Dict[str, Any]],
        previous_top_level_gids: Optional[Set[str]] = None,
    ):
        """
        Initializes the processor.
        :param composers_data: A list of composer dictionaries from the raw JSON file.
        :param previous_top_level_gids: Short GIDs of the works in the committed
            lisztnup.json, for the new-umbrella report.
        """
        self.stats: Counter = Counter()
        self.previous_top_level_gids: Set[str] = previous_top_level_gids or set()
        
        # Load work processing configuration before parsing so raw hierarchy
        # overrides can reshape MusicBrainz parent/child mistakes early.
        with open("WORK_PROCESSING_CONFIG.yaml", "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
        # Entries are a sort name ('Last, First') or a {gid, name} mapping.
        # GIDs survive MusicBrainz renames; names are compared normalized.
        self.excluded_composer_gids: Set[str] = set()
        self.excluded_composer_names: Set[str] = set()
        for entry in config.get("excluded_composers") or []:
            if isinstance(entry, dict):
                if entry.get("gid"):
                    self.excluded_composer_gids.add(entry["gid"])
                if entry.get("name"):
                    self.excluded_composer_names.add(normalize_name_for_matching(entry["name"]))
            else:
                self.excluded_composer_names.add(normalize_name_for_matching(entry))
        self.excluded_works = set((config.get("excluded_works") or {}).keys())
        self.title_overrides: Dict[str, str] = config.get("title_overrides") or {}
        self.orphan_merge_exceptions: Set[str] = set(config.get("orphan_merge_exceptions") or [])
        version_merge = config.get("version_merge") or {}
        # Groups of works in one version family that are distinct pieces: never merged with each other.
        self.version_merge_kept_apart: List[Set[str]] = [
            set(group) for group in (version_merge.get("kept_apart") or [])
        ]
        # Works that win their version family whatever the recordings say (canonical concert version).
        self.version_merge_winners: Set[str] = set(version_merge.get("winners") or [])
        self.wss_overrides = config.get("wss_overrides") or {}
        self.pss_overrides = config.get("pss_overrides") or {}
        self.manual_classification_overrides = config.get("manual_classification_overrides") or {}
        self.deezer_overrides: Dict[str, List[int]] = config.get("deezer_overrides") or {}
        hierarchy_overrides = config.get("work_hierarchy_overrides") or {}
        self.promote_subworks_to_top_level: Set[str] = set(
            hierarchy_overrides.get("promote_subworks_to_top_level") or []
        )
        self.promoted_root_gids: Set[str] = set()

        # Load year numbers from add_year_numbers pipeline
        self.year_numbers_path = Path("add_year_numbers/WORK_YEAR_NUMBERS.yml")
        self.checked_gids_path = Path("add_year_numbers/checked_gids.txt")
        if self.year_numbers_path.exists():
            with open(self.year_numbers_path, "r", encoding="utf-8") as f:
                self.year_overrides = yaml.safe_load(f) or {}
            log.info("Loaded %d year numbers from %s", len(self.year_overrides), self.year_numbers_path)
        else:
            self.year_overrides = {}
            log.warning("Year numbers file not found: %s", self.year_numbers_path)

        # Load work type matching rules before hierarchy overrides so dissolved
        # children can inherit parent classifications from rules/overrides.
        with open("WORK_TYPE_MATCHING_RULES.yaml", "r", encoding="utf-8") as f:
            rules = yaml.safe_load(f)
        # Work names are matched with U+2010 hyphens normalized to ASCII, so
        # patterns get the same treatment.
        def normalize_rule_block(block: Dict[str, Any]) -> Dict[str, Any]:
            normalized: Dict[str, Any] = {}
            for rule_type, patterns in (block or {}).items():
                if isinstance(patterns, list):
                    patterns = [p.replace("\u2010", "-") if isinstance(p, str) else p for p in patterns]
                elif isinstance(patterns, dict):
                    patterns = normalize_rule_block(patterns)
                normalized[rule_type] = patterns
            return normalized

        self.general_rules = normalize_rule_block(rules.get("general_rules", {}))
        # Evaluated before composer-specific rules: forms whose medium is
        # unambiguous whoever wrote them (e.g. chorale preludes are organ works).
        self.priority_rules = normalize_rule_block(rules.get("priority_rules", {}))
        self.composer_specific_rules = {
            key: normalize_rule_block(block)
            for key, block in (rules.get("composer_specific_rules", {}) or {}).items()
        }
        # Composer rule blocks are keyed by GID or by sort name. Names are
        # matched normalized so MB renames and hyphen changes don't silently
        # disable a block.
        self._composer_rules_lookup: Dict[str, Dict[str, Any]] = {}
        for key, composer_rules in self.composer_specific_rules.items():
            lookup_key = key if _FULL_GID_RE.match(key) else normalize_name_for_matching(key)
            if lookup_key in self._composer_rules_lookup:
                log.warning("DUPLICATE COMPOSER RULE KEY | %s (normalized: %s)", key, lookup_key)
            self._composer_rules_lookup[lookup_key] = composer_rules or {}
        self.final_work_types = set(self.general_rules.keys()) | {
            work_type for work_type in TYPE_MAPPING.values() if work_type != "other"
        }

        composers_data = self._apply_work_hierarchy_overrides(composers_data)
        self.composers = self._parse_input_data(composers_data)
        self._composer_map = {c.gid: c for c in self.composers}
        self._composer_names: Dict[str, str] = {c.gid: c.name for c in self.composers}
        self._root_work_map: Dict[str, MBWork] = {
            work.gid: work
            for composer in self.composers
            for work in composer.works
        }
        self.unresolved_work_candidates: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
        
    def _parse_input_data(self, raw_data: List[Dict[str, Any]]) -> List[MBComposer]:
        """Parses the raw list of dictionaries into a list of MBComposer objects."""
        return [
            MBComposer(
                gid=c["gid"],
                name=c["name"] if "," in c["name"] else f"{c['name'].split()[-1]}, {' '.join(c['name'].split()[:-1])}",
                birth_year=c["birth_year"],
                death_year=c["death_year"],
                gender=c["gender"],
                country=c["country"],
                works=[self._parse_work_tree(w) for w in c["works"]],
            )
            for c in raw_data
        ]

    def _apply_year_override(
        self,
        work_gid: str,
        begin_year: Optional[int],
        end_year: Optional[int],
    ) -> Tuple[Optional[int], Optional[int]]:
        """Returns work years after applying add_year_numbers overrides."""
        if work_gid not in self.year_overrides:
            return begin_year, end_year

        override = self.year_overrides[work_gid]
        if isinstance(override, list) and len(override) >= 2:
            return override[0], override[1]
        if isinstance(override, int):
            return None, override
        if override is None:
            return None, None
        return begin_year, end_year

    def _apply_work_hierarchy_overrides(
        self, raw_data: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Applies raw MusicBrainz hierarchy overrides before parsing.

        Some MusicBrainz parent works are catalog containers rather than real
        top-level works. For configured parent GIDs, promote all child works
        to composer-level roots and drop the container.
        """
        if not self.promote_subworks_to_top_level:
            return raw_data

        def rewrite_works(
            works: List[Dict[str, Any]],
            composer_name: str,
            inherited_type: Optional[str] = None,
            promoted_roots: Optional[List[Dict[str, Any]]] = None,
        ) -> List[Dict[str, Any]]:
            if promoted_roots is None:
                promoted_roots = []

            rewritten: List[Dict[str, Any]] = []

            for work in works:
                work_gid = work.get("gid")

                if work_gid in self.promote_subworks_to_top_level:
                    children = work.get("subworks", []) or []
                    if not children:
                        log.warning(
                            "WORK HIERARCHY OVERRIDE EMPTY PARENT | %s (%s) | Composer: %s",
                            work.get("name"),
                            work_gid,
                            composer_name,
                        )
                        self.stats["work_hierarchy_override_empty_parents"] += 1

                    parent_source_type = work.get("type") or inherited_type or "Unknown"
                    parent_type = self._resolve_work_type(
                        work_gid,
                        self.title_overrides.get(work_gid, work.get("name", "")),
                        parent_source_type,
                        composer_name,
                        current_composer["gid"],
                        record_unresolved=False,
                    )
                    parent_begin_year, parent_end_year = self._apply_year_override(
                        work_gid,
                        work.get("begin_year"),
                        work.get("end_year"),
                    )
                    for child_source in children:
                        child = deepcopy(child_source)
                        if child.get("type") in (None, "Unknown") and parent_type != "other":
                            child["type"] = parent_type
                        if child.get("begin_year") is None:
                            child["begin_year"] = parent_begin_year
                        if child.get("end_year") is None:
                            child["end_year"] = parent_end_year
                        child["subworks"] = rewrite_works(
                            child.get("subworks", []) or [],
                            composer_name,
                            child.get("type") or parent_type,
                            promoted_roots,
                        )
                        promoted_roots.append(child)
                        self.promoted_root_gids.add(child.get("gid"))

                    self.stats["work_hierarchy_parents_removed"] += 1
                    self.stats["work_hierarchy_subworks_promoted"] += len(children)
                    log.info(
                        "WORK HIERARCHY OVERRIDE | Promoted %d subworks from %s (%s) | Composer: %s",
                        len(children),
                        work.get("name"),
                        work_gid,
                        composer_name,
                    )
                    continue

                work_copy = deepcopy(work)
                current_type = work_copy.get("type") or inherited_type
                work_copy["subworks"] = rewrite_works(
                    work_copy.get("subworks", []) or [],
                    composer_name,
                    current_type,
                    promoted_roots,
                )
                rewritten.append(work_copy)

            return rewritten

        current_composer: Dict[str, Optional[str]] = {"gid": None}
        normalized_data: List[Dict[str, Any]] = []
        for composer in raw_data:
            current_composer["gid"] = composer.get("gid")
            composer_copy = dict(composer)
            promoted_roots: List[Dict[str, Any]] = []
            composer_copy["works"] = rewrite_works(
                composer.get("works", []) or [],
                composer.get("name", composer.get("gid", "unknown composer")),
                promoted_roots=promoted_roots,
            ) + promoted_roots
            normalized_data.append(composer_copy)

        return normalized_data

    @staticmethod
    def _normalize_countries(composers: List[FinalComposer]) -> None:
        """Normalizes all composer countries to ISO 3166-1 alpha-2 codes.

        Resolution order:
        1. Per-composer GID override (dissolved states, null areas, expatriates)
        2. Historical region mapping (England → GB, etc.)
        3. pycountry lookup for standard country names
        """
        for c in composers:
            original = c.country

            if c.gid in COUNTRY_COMPOSER_MAP:
                c.country = COUNTRY_COMPOSER_MAP[c.gid]
            elif original in COUNTRY_REGION_MAP:
                c.country = COUNTRY_REGION_MAP[original]
            else:
                c.country = MusicbrainzProcessor._lookup_alpha2(original, c.name, c.gid)

            if c.country != original:
                log.info("COUNTRY α2 | %s | %s → %s", c.name, original, c.country)

    @staticmethod
    def _lookup_alpha2(country: Optional[str], composer_name: str, composer_gid: str) -> str:
        """Resolves a country name to its ISO 3166-1 alpha-2 code via pycountry."""
        if not country or country == "None":
            raise ValueError(
                f"Composer {composer_name} ({composer_gid}) has no country. "
                f"Add their GID to COUNTRY_COMPOSER_MAP."
            )
        try:
            return pycountry.countries.lookup(country).alpha_2
        except LookupError:
            raise ValueError(
                f"Unknown country '{country}' for {composer_name} ({composer_gid}). "
                f"Add to COUNTRY_REGION_MAP or COUNTRY_COMPOSER_MAP."
            ) from None

    def _clean_title(self, work_gid: str, name: str) -> str:
        """Applies title overrides and strips MusicBrainz BWV version tails.

        MB's new BWV numbering shows as 'BWV 545.3/545' or 'BWV 855.1//855a';
        the traditional number after the slash is the one players know.
        A bare version number (BWV 30.1 vs 30.2) names distinct works and stays.
        """
        if work_gid in self.title_overrides:
            log.info("TITLE OVERRIDE | %s -> %s (%s)", name, self.title_overrides[work_gid], work_gid)
            return self.title_overrides[work_gid]
        cleaned = _BWV_VERSION_TAIL_RE.sub(r"BWV \1", name)
        if cleaned != name:
            log.debug("TITLE CLEANED (BWV version tail) | %s -> %s (%s)", name, cleaned, work_gid)
        return cleaned

    def _parse_work_tree(
        self, work_dict: Dict[str, Any], parent_type: Optional[str] = None
    ) -> MBWork:
        """Recursively parses a work and its sub-works."""
        current_type = work_dict.get("type", parent_type or "Unknown")
        subworks = [
            self._parse_work_tree(sub, current_type)
            for sub in work_dict.get("subworks", [])
        ]
        recordings = [MBRecording(**rec) for rec in work_dict.get("recordings", [])]
        return MBWork(
            gid=work_dict["gid"],
            name=self._clean_title(work_dict["gid"], work_dict["name"]),
            type=current_type,
            begin_year=work_dict["begin_year"],
            end_year=work_dict["end_year"],
            recordings=recordings,
            subworks=subworks,
            version_family=work_dict.get("version_family"),
        )

    def process(self) -> FinalOutput:
        """
        Runs the main data processing and filtering pipeline.
        """
        self.stats["initial_composers"] = len(self.composers)

        # Stage 1: Filter composers by birth year
        log.info("=" * 60)
        log.info("STAGE 1: Filter composers by birth year")
        composers_active = self._filter_composers_by_birth_year(self.composers)

        # Stage 1.5: Merge orphan movements ("<root name>: ...") into their root
        log.info("=" * 60)
        log.info("STAGE 1.5: Merge orphan movements into their root work")
        self._merge_orphan_movements(composers_active)

        # Stage 2: Generate Work Candidates (Initial Scoring)
        # We calculate scores now for deduplication prioritization.
        log.info("=" * 60)
        log.info("STAGE 2: Generate work candidates")
        work_candidates = self._generate_work_candidates(composers_active)

        # Stage 3: Apply Manual Exclusions (Early Pruning)
        # Removes works/composers defined in WORK_PROCESSING_CONFIG.yaml BEFORE complex logic
        log.info("=" * 60)
        log.info("STAGE 3: Apply manual exclusions")
        work_candidates = self._apply_manual_exclusions(work_candidates)

        # Stage 3.2: Merge version duplicates (BWV 245 / 245.1 / 245.2)
        log.info("=" * 60)
        log.info("STAGE 3.2: Merge version duplicates within a version family")
        work_candidates = self._merge_version_families(work_candidates)

        # Stage 3.5: Check Work Dates
        # Output works that fall outside composer living dates.
        log.info("=" * 60)
        log.info("STAGE 3.5: Check work dates vs composer life")
        self._check_work_dates(work_candidates)

        # Stage 4: Resolve MB Part Collisions
        # Ensure a specific MusicBrainz sub-work GID belongs to only ONE root work.
        # It is assigned to the root work with the highest WSS.
        log.info("=" * 60)
        log.info("STAGE 4: Resolve cross-work MB part duplications")
        work_candidates = self._resolve_mb_part_collisions(work_candidates)

        # Stage 5: Resolve Deezer ID Collisions (The "Metadata" Fix)
        # STRICT 1:1 RULE: A Deezer ID must point to exactly ONE part in the universe.
        log.info("=" * 60)
        log.info("STAGE 5: Ban ambiguous/duplicate Deezer IDs")
        work_candidates = self._resolve_deezer_collisions(work_candidates)

        # Stage 6: Re-normalize Part Scores (The "Il Pirata" Fix)
        # If the top part (100.0) was removed in previous steps, rescale remaining parts.
        log.info("=" * 60)
        log.info("STAGE 6: Re-normalize part scores")
        self._renormalize_part_scores(work_candidates)

        # Stage 7: Filter by WSS, Dynamic Thresholds, and Type Grouping
        log.info("=" * 60)
        log.info("STAGE 7: Final WSS filtering & Type grouping")
        works_by_type = self._group_works_by_type(work_candidates)
        works_after_wss = self._filter_works_by_wss(works_by_type)

        # Stage 8: Format part names (strip work-name prefixes)
        # Runs after all filtering so the common-prefix / all-or-nothing logic
        # operates on the final set of parts per work.
        log.info("=" * 60)
        log.info("STAGE 8: Format part names")
        all_final_works = [w for works in works_after_wss.values() for w in works]
        self._format_part_names(all_final_works)

        # Stage 9: Finalize Composer List
        log.info("=" * 60)
        log.info("STAGE 9: Finalize composer list")
        final_composers = self._filter_final_composers(composers_active, all_final_works)
        self.stats["final_composers"] = len(final_composers)

        # Stage 10: Normalize country names to ISO 3166-1
        log.info("=" * 60)
        log.info("STAGE 10: Normalize country names")
        self._normalize_countries(final_composers)

        # Stage 11: Sync lists and sort
        final_composer_gids = {c.gid for c in final_composers}
        final_work_list = []
        for w in all_final_works:
            if w.composer in final_composer_gids:
                final_work_list.append(w)
        
        # Sort: Composer Name -> Work Name
        composer_map = {c.gid: c.name for c in final_composers}
        final_work_list.sort(key=lambda w: (composer_map.get(w.composer, ""), w.name))

        # Apply specific patches
        self._apply_special_patches(final_work_list)
        self._report_potential_work_hierarchy_dissolves(final_work_list)
        self._report_new_umbrella_works(final_work_list)
        self._report_catalogue_duplicates(final_work_list)

        final_output = FinalOutput(composers=final_composers, works=final_work_list)
        self._write_unresolved_log(final_output)
        self._gather_missing_year_numbers(final_work_list)
        return final_output

    def _filter_composers_by_birth_year(
        self, composers: List[MBComposer]
    ) -> List[MBComposer]:
        """Filters out composers born before the configured MIN_BIRTH_YEAR."""
        filtered = []
        for c in composers:
            if c.birth_year and c.birth_year >= MIN_BIRTH_YEAR:
                filtered.append(c)
            else:
                log.info("COMPOSER DROPPED (birth year) | %s (%s) | born %s < %d",
                         c.name, c.gid, c.birth_year or "unknown", MIN_BIRTH_YEAR)
                self.stats["composers_dropped_birth_year"] += 1
        return filtered


    def _merge_orphan_movements(self, composers: List[MBComposer]) -> None:
        """
        Merges top-level works named "<name of another root>: ..." into that root.

        MusicBrainz sometimes lacks the parts link for a movement, so it shows up
        as its own work next to its parent. The orphan becomes a part of the root,
        or its recordings join the root's existing part of the same name. Merging
        (not dropping) keeps orphans that out-score their parent. Left alone:
        suites drawn from the root ("Sylvia: Ballet Suite"), third-party
        arrangements of an unarranged root ("... (orch. X)": a different version,
        handled by the query and work_exceptions), promoted subworks, excluded
        works, works with a manual_classification_overrides entry (curated as a
        standalone work, e.g. the orchestral "Miroirs: Une barque sur l'océan")
        and orphan_merge_exceptions.
        """
        for composer in composers:
            roots_by_key: Dict[str, List[MBWork]] = defaultdict(list)
            for work in composer.works:
                roots_by_key[normalize_name_for_matching(work.name)].append(work)

            merged_gids: Set[str] = set()
            for orphan in composer.works:
                if (
                    orphan.gid in self.orphan_merge_exceptions
                    or orphan.gid in self.promoted_root_gids
                    or orphan.gid in self.excluded_works
                    or orphan.gid in self.manual_classification_overrides
                ):
                    continue
                orphan_key = normalize_name_for_matching(orphan.name)
                # Longest root name that the orphan's name starts with, followed by ":".
                root = None
                for idx in [i for i, ch in enumerate(orphan_key) if ch == ":"][::-1]:
                    candidates = [
                        w for w in roots_by_key.get(orphan_key[:idx].strip(), [])
                        if w is not orphan and w.gid not in merged_gids and w.gid not in self.excluded_works
                    ]
                    if candidates:
                        root = max(candidates, key=lambda w: (len(w.subworks), w.gid))
                        break
                if root is None:
                    continue
                if "suite" in orphan_key[idx:]:
                    continue
                if _ARRANGER_SUFFIX_RE.search(orphan.name) and not _ARRANGER_SUFFIX_RE.search(root.name):
                    continue
                if not root.subworks:
                    log.info("ORPHAN NOT MERGED (root has no parts) | %s (%s) | root: %s (%s) | Composer: %s",
                             orphan.name, orphan.gid, root.name, root.gid, composer.name)
                    continue

                same_part = next(
                    (leaf for leaf in self._iter_leaves(root)
                     if normalize_name_for_matching(leaf.name) == orphan_key),
                    None,
                )
                if same_part is not None and not orphan.subworks:
                    known = {r.gid for r in same_part.recordings}
                    same_part.recordings.extend(r for r in orphan.recordings if r.gid not in known)
                    action = f"recordings joined part {same_part.gid}"
                else:
                    root.subworks.append(orphan)
                    action = "added as part"
                merged_gids.add(orphan.gid)
                self.stats["orphan_movements_merged"] += 1
                log.info("ORPHAN MOVEMENT MERGED | %s (%s) -> %s (%s) | %s | Composer: %s",
                         orphan.name, orphan.gid, root.name, root.gid, action, composer.name)

            if merged_gids:
                composer.works = [w for w in composer.works if w.gid not in merged_gids]

    @staticmethod
    def _iter_leaves(work: MBWork):
        """Yields the leaf works of a work tree."""
        if not work.subworks:
            yield work
            return
        for sub in work.subworks:
            yield from MusicbrainzProcessor._iter_leaves(sub)

    def _generate_work_candidates(self, composers: List[MBComposer]) -> List[FinalWork]:
        """
        Generates a flat list of FinalWork candidates with calculated WSS scores.
        Does NOT apply threshold filtering yet.
        """
        candidates: List[FinalWork] = []
        for composer in composers:
            for root_work in composer.works:
                self.stats["total_root_works_considered"] += 1
                self._calculate_recursive_counts(root_work)
                leaf_parts = self._filter_and_flatten_tree(root_work)
                
                if not leaf_parts:
                    log.debug("WORK SKIPPED (no leaf parts) | %s (%s) | Composer: %s | Source type: %s",
                              root_work.name, root_work.gid, composer.name, root_work.type)
                    continue

                # Root shared recordings boost: Recordings attached to the parent work
                # contribute to the popularity of its parts.
                root_shared_recs = (len(root_work.recordings) / len(leaf_parts)) if root_work.subworks else 0.0
                
                parts_with_pss = []
                for part in leaf_parts:
                    # Calculate PSS (Part Significance Score)
                    raw_score = math.log(1 + len(part.recordings) + root_shared_recs)
                    parts_with_pss.append((part, raw_score))
                
                if not parts_with_pss:
                    continue

                pss_values = [pss for _, pss in parts_with_pss]
                avg_pss = sum(pss_values) / len(pss_values)
                max_pss = max(pss_values)
                wss = (1 - POPULARITY_ALPHA) * avg_pss + POPULARITY_ALPHA * max_pss

                # Apply PSS Overrides (Manual boosts for specific parts)
                if any(p.gid in self.pss_overrides for p, _ in parts_with_pss):
                    log.debug("PSS OVERRIDE APPLIED | %s (%s) | Composer: %s | Source type: %s | Original max PSS: %.2f",
                              root_work.name, root_work.gid, composer.name, root_work.type, max_pss)
                    max_pss = max_pss * 1.03
                    parts_with_pss = [
                        (part, max_pss if part.gid in self.pss_overrides else pss) 
                        for part, pss in parts_with_pss
                    ]

                # Convert to FinalPart objects
                potential_parts = []
                for part, pss in parts_with_pss:
                    if part.gid in self.deezer_overrides:
                        deezer_ids = self.deezer_overrides[part.gid]
                        log.debug("DEEZER OVERRIDE | %s (%s) | IDs: %s", part.name, part.gid, deezer_ids)
                    else:
                        deezer_ids = self._select_deezer_ids(part.recordings)
                    if deezer_ids:
                        part_score = (pss / max_pss) * 100 if max_pss > 0 else 0
                        potential_parts.append(
                            FinalPart(
                                gid=part.gid,
                                name=part.name,
                                deezer=deezer_ids,
                                score=round(part_score, 2),
                            )
                        )
                    else:
                        self.stats["parts_dropped_no_deezerid"] += 1

                # Root as single part: the leaves yield no Deezer IDs but the root's
                # own recordings do (mirrors WORK PROMOTED TO LEAF).
                if not potential_parts and root_work.subworks and len(root_work.recordings) >= MIN_RECORDINGS_PER_PART:
                    root_deezer_ids = self.deezer_overrides.get(root_work.gid) or self._select_deezer_ids(root_work.recordings)
                    if root_deezer_ids:
                        log.info("WORK ROOT USED AS PART (no leaf has Deezer IDs) | %s (%s) | Composer: %s | IDs: %s",
                                 root_work.name, root_work.gid, composer.name, root_deezer_ids)
                        self.stats["works_root_used_as_part"] += 1
                        potential_parts.append(
                            FinalPart(gid=root_work.gid, name=root_work.name, deezer=root_deezer_ids, score=100.0)
                        )

                if not potential_parts:
                    self.stats["works_dropped_became_empty"] += 1
                    log.debug("WORK SKIPPED (no parts with Deezer IDs) | %s (%s) | Composer: %s | Source type: %s",
                              root_work.name, root_work.gid, composer.name, root_work.type)
                    continue

                # Apply WSS Overrides
                if root_work.gid in self.wss_overrides:
                    log.debug("WSS OVERRIDE | %s (%s) | %.2f -> %.2f", root_work.name, root_work.gid, wss, self.wss_overrides[root_work.gid])
                    wss = self.wss_overrides[root_work.gid]
                
                # Apply Year Overrides
                begin_year, end_year = root_work.begin_year, root_work.end_year
                if root_work.gid in self.year_overrides:
                    override = self.year_overrides[root_work.gid]
                    log.debug("YEAR OVERRIDE | %s (%s) | %s/%s -> %s", root_work.name, root_work.gid, begin_year, end_year, override)
                    begin_year, end_year = self._apply_year_override(root_work.gid, begin_year, end_year)
                if begin_year is not None and end_year is not None and begin_year > end_year:
                    log.info("YEAR CLAMPED (begin > end) | %s (%s) | %s/%s -> None/%s",
                             root_work.name, root_work.gid, begin_year, end_year, end_year)
                    self.stats["years_clamped_begin_after_end"] += 1
                    begin_year = None

                work_type = self._transform_type(root_work, composer)
                log.info("WORK CANDIDATE | %s (%s) | Composer: %s | Source type: %s | Final type: %s | WSS: %.2f | Parts: %d",
                         root_work.name, root_work.gid, composer.name, root_work.type, work_type, round(wss, 2), len(potential_parts))
                candidates.append(FinalWork(
                    gid=root_work.gid,
                    composer=composer.gid,
                    name=root_work.name,
                    type=work_type,
                    begin_year=begin_year,
                    end_year=end_year,
                    score=round(wss, 2),
                    parts=potential_parts
                ))
        return candidates

    def _delete_year_number_lines(self, gids: Set[str]) -> int:
        """Deletes matching top-level GID lines from WORK_YEAR_NUMBERS.yml without parsing it."""
        if not gids or not self.year_numbers_path.exists():
            return 0

        lines = self.year_numbers_path.read_text(encoding="utf-8").splitlines(keepends=True)
        prefixes = {f"{gid}:" for gid in gids}
        kept_lines = [line for line in lines if not any(line.startswith(prefix) for prefix in prefixes)]
        deleted_count = len(lines) - len(kept_lines)

        if deleted_count:
            self.year_numbers_path.write_text("".join(kept_lines), encoding="utf-8")
            for gid in gids:
                self.year_overrides.pop(gid, None)

        return deleted_count

    def _delete_checked_gid_lines(self, gids: Set[str]) -> int:
        """Deletes matching GID lines from add_year_numbers/checked_gids.txt."""
        if not gids or not REMOVE_DATE_ANOMALIES_FROM_CHECKED_GIDS or not self.checked_gids_path.exists():
            return 0

        lines = self.checked_gids_path.read_text(encoding="utf-8").splitlines(keepends=True)
        kept_lines = [line for line in lines if line.strip() not in gids]
        deleted_count = len(lines) - len(kept_lines)

        if deleted_count:
            self.checked_gids_path.write_text("".join(kept_lines), encoding="utf-8")

        return deleted_count

    def _check_work_dates(self, works: List[FinalWork]) -> None:
        """
        Checks that every work falls between composer living dates.
        Sets years to null for works with date anomalies and deletes matching
        add_year_numbers overrides.
        Outputs findings to 'date_anomalies.txt' and a summary to the console.
        """
        anomalies_for_file = []
        anomalous_gids = set()
        for work in works:
            work_title = work.name.lower()
            if "arr." in work_title or "orch." in work_title:
                continue

            composer = self._composer_map.get(work.composer)
            if not composer or not (composer.birth_year or composer.death_year):
                continue

            birth = composer.birth_year
            death = composer.death_year
            
            issue = None
            # A scalar year override lands in end_year with begin_year null, so fall
            # back to it — otherwise a work dated before its composer was born slips through.
            start_year = work.begin_year if work.begin_year is not None else work.end_year
            if birth and start_year is not None and start_year < birth:
                issue = f"Work start {start_year} < Composer birth {birth}"
                self.stats["date_anomaly_before_birth"] += 1

            comp_year = work.end_year if work.end_year is not None else work.begin_year
            if death and comp_year is not None and comp_year > death:
                issue = f"Work completion {comp_year} > Composer death {death}"
                self.stats["date_anomaly_after_death"] += 1
            
            if issue:
                last_name = composer.name.split(",")[0].strip()
                query = f"{last_name} {work.name}"
                search_url = f"https://www.google.com/search?q={urllib.parse.quote_plus(query)}"
                mb_url = f"https://musicbrainz.org/work/{work.gid}"

                file_entry = (
                    f"{'='*80}\n"
                    f"WORK:     {work.name}\n"
                    f"GID:      {work.gid}\n"
                    f"COMPOSER: {composer.name}\n"
                    f"ISSUE:    {issue}\n"
                    f"GOOGLE:   {search_url}\n"
                    f"MB LINK:  {mb_url}\n"
                    f"{'='*80}"
                )
                anomalies_for_file.append(file_entry)
                anomalous_gids.add(work.gid)
                log.warning("DATE ANOMALY | %s | %s | %s | Setting years to null", work.name, issue, composer.name)
                
                # Set years to null for this work
                work.begin_year = None
                work.end_year = None
        
        if anomalies_for_file:
            deleted_count = self._delete_year_number_lines(anomalous_gids)
            if deleted_count:
                log.warning(
                    "Deleted %d date anomaly line(s) from %s",
                    deleted_count,
                    self.year_numbers_path,
                )
            checked_gids_deleted_count = self._delete_checked_gid_lines(anomalous_gids)
            if checked_gids_deleted_count:
                log.warning(
                    "Deleted %d date anomaly line(s) from %s",
                    checked_gids_deleted_count,
                    self.checked_gids_path,
                )
            with open("date_anomalies.txt", "w", encoding="utf-8") as f:
                f.write("\n\n".join(anomalies_for_file))
            log.warning("Found %d date anomalies. Years set to null. See 'date_anomalies.txt'", len(anomalies_for_file))

    def print_date_anomaly_summary(self) -> None:
        """Prints a prominent warning if date anomalies were found."""
        total = self.stats.get("date_anomaly_before_birth", 0) + self.stats.get("date_anomaly_after_death", 0)
        if total > 0:
            summary = (f"\n" + "!" * 80 + "\n"
                       f"!!! WARNING: {total} works have dates outside composer life range.\n"
                       f"!!! Years have been set to null and matching add_year_numbers lines deleted.\n"
                       f"!!! Detailed report generated: 'date_anomalies.txt'\n" +
                       "!" * 80 + "\n")
            print(summary)

    def _gather_missing_year_numbers(self, works: List[FinalWork]) -> None:
        """
        Gathers all top-level works without year numbers and writes their full UUIDs
        to 'missing_year_numbers.txt'.
        """
        missing_year_gids = [
            work.gid for work in works
            if work.begin_year is None and work.end_year is None
        ]
        if missing_year_gids:
            with open("missing_year_numbers.txt", "w", encoding="utf-8") as f:
                f.write("\n".join(missing_year_gids))
            print(f"Found {len(missing_year_gids)} works without year numbers. See 'missing_year_numbers.txt'")

    def _report_potential_work_hierarchy_dissolves(self, works: List[FinalWork]) -> None:
        """
        Reports surviving root works that look like catalog containers.

        Heuristic: the root has 2-9 direct subworks; every direct subwork has
        a "no." marker and at least two children; those children are all leaves;
        and at least two direct subworks still have surviving final parts. This
        avoids flagging a collection when filtering only retained one numbered
        work inside it.
        """
        candidates = []
        no_marker = re.compile(r"\bno\.\s+\S+", re.IGNORECASE)

        for final_work in works:
            root_work = self._root_work_map.get(final_work.gid)
            if not root_work or root_work.gid in self.promote_subworks_to_top_level:
                continue
            if len(root_work.subworks) < 2 or len(root_work.subworks) > 9:
                continue

            final_part_gids = {part.gid for part in final_work.parts}
            represented_subworks = []
            should_dissolve = True
            for subwork in root_work.subworks:
                if not no_marker.search(subwork.name):
                    should_dissolve = False
                    break
                if len(subwork.subworks) < 2:
                    should_dissolve = False
                    break
                if any(child.subworks for child in subwork.subworks):
                    should_dissolve = False
                    break
                child_gids = {child.gid for child in subwork.subworks}
                if child_gids & final_part_gids:
                    represented_subworks.append(subwork)

            if should_dissolve and len(represented_subworks) >= 2:
                composer_name = self._composer_names.get(final_work.composer, final_work.composer)
                candidates.append((composer_name, final_work, root_work, represented_subworks))

        print(f"Potential work hierarchy dissolves: {len(candidates)}")

        if not candidates:
            log.info("Potential work hierarchy dissolves: 0")
            return

        log.warning("=" * 60)
        log.warning("POTENTIAL WORK HIERARCHY DISSOLVES: %d", len(candidates))
        log.warning(
            "Copy these lines under work_hierarchy_overrides.promote_subworks_to_top_level:"
        )
        for composer_name, final_work, _, _ in candidates:
            log.warning("    - '%s' # %s - %s", final_work.gid, composer_name, final_work.name)

        for composer_name, final_work, root_work, represented_subworks in candidates:
            log.warning(
                "DISSOLVE CANDIDATE | %s (%s) | Composer: %s | Subworks: %d | Represented after filtering: %d",
                final_work.name,
                final_work.gid,
                composer_name,
                len(root_work.subworks),
                len(represented_subworks),
            )
            for subwork in root_work.subworks:
                log.warning(
                    "  CHILD | %s (%s) | Leaf movements: %d",
                    subwork.name,
                    subwork.gid,
                    len(subwork.subworks),
                )

    def _report_new_umbrella_works(self, works: List[FinalWork]) -> None:
        """
        Reports roots whose direct subworks were top-level works in the committed
        lisztnup.json: MusicBrainz editors added a collection parent above
        standalone works, which then collapse into one entry. Candidates for
        promote_subworks_to_top_level.
        """
        if not self.previous_top_level_gids:
            log.info("New umbrella works: skipped (no previous lisztnup.json)")
            return

        candidates = []
        for final_work in works:
            root_work = self._root_work_map.get(final_work.gid)
            if not root_work or short_gid(root_work.gid) in self.previous_top_level_gids:
                continue
            previous_children = [
                sub for sub in root_work.subworks if short_gid(sub.gid) in self.previous_top_level_gids
            ]
            if previous_children:
                composer_name = self._composer_names.get(final_work.composer, final_work.composer)
                candidates.append((composer_name, final_work, previous_children))

        print(f"New umbrella works over previously top-level works: {len(candidates)}")
        if not candidates:
            return
        log.warning("=" * 60)
        log.warning("NEW UMBRELLA WORKS OVER PREVIOUSLY TOP-LEVEL WORKS: %d", len(candidates))
        log.warning("Review; if the subworks are standalone works, copy under promote_subworks_to_top_level:")
        for composer_name, final_work, previous_children in candidates:
            log.warning("    - '%s' # %s - %s (%d of %d subworks were top-level: %s)",
                        final_work.gid, composer_name, final_work.name, len(previous_children),
                        len(self._root_work_map[final_work.gid].subworks),
                        "; ".join(sub.name for sub in previous_children[:3]))

    def _report_catalogue_duplicates(self, works: List[FinalWork]) -> None:
        """
        Reports pairs of works by one composer that share a full catalogue key
        (system + number + case-sensitive letter + sub-number, e.g. 'op. 10 no. 3').
        A review aid for excluded_works, not an automatic merge. 'op.' keys
        also need similar titles, since opus numbers are reused across catalogues.
        """
        def full_keys(name: str) -> Set[Tuple[str, str]]:
            keys = set()
            for m in _CATALOGUE_RE.finditer(name):
                system = _catalogue_system(m.group(1))
                number = m.group(2) + (m.group(3) or "")
                # A member of a set ("op. 10 no. 3", "B. 47: Book I: I. ...") keeps
                # what follows the number in its key, so it never pairs with the
                # set or with a sibling.
                rest = name[m.end():]
                if re.search(r"^/\d|\b(no|nr|book|buch|livre)\b\.?\s*\w|[n°º]\s*\d|:", rest, re.IGNORECASE):
                    number += "/" + " ".join(_tokenize_title(rest))
                number += "".join(f"/no{n}" for n in re.findall(r"\bno\.?\s*(\d+)", name[:m.start()], re.IGNORECASE))
                keys.add((system, number))
            return keys

        by_composer: Dict[str, List[Tuple[FinalWork, Set[Tuple[str, str]]]]] = defaultdict(list)
        for work in works:
            keys = full_keys(work.name)
            if keys:
                by_composer[work.composer].append((work, keys))

        pairs = []
        for composer_gid, entries in by_composer.items():
            for i, (work_a, keys_a) in enumerate(entries):
                for work_b, keys_b in entries[i + 1:]:
                    shared = keys_a & keys_b
                    if not shared:
                        continue
                    if all(system == "op" for system, _ in shared):
                        tokens_a, tokens_b = _tokenize_title(work_a.name), _tokenize_title(work_b.name)
                        if len(tokens_a & tokens_b) / len(tokens_a | tokens_b) < 0.4:
                            continue
                    pairs.append((self._composer_names.get(composer_gid, composer_gid), work_a, work_b, shared))

        print(f"Potential catalogue-number duplicates: {len(pairs)}")
        if not pairs:
            return
        log.warning("=" * 60)
        log.warning("POTENTIAL CATALOGUE-NUMBER DUPLICATES: %d (review; add the weaker entry to excluded_works)", len(pairs))
        for composer_name, work_a, work_b, shared in pairs:
            log.warning("DUPLICATE CANDIDATE | %s | %s | %s (%s, %.2f) <-> %s (%s, %.2f)",
                        composer_name, ", ".join(f"{s} {n}" for s, n in sorted(shared)),
                        work_a.name, work_a.gid, work_a.score, work_b.name, work_b.gid, work_b.score)

    def _format_part_names(self, works: List[FinalWork]) -> None:
        """
        Strips redundant work-name prefixes from part names in-place.

        Strategy per part:
        1. Try to strip the exact work name as a prefix (with colon/dash/comma separator).
        2. Fallback: Look for a colon followed by a movement identifier pattern,
           but ONLY if there is no text between the common prefix of all parts
           in the work and the matched colon (safety check), AND the text before
           the colon is semantically similar to the work name (Jaccard Index).
        """
        renamed_count = 0
        for work in works:
            if not work.parts:
                continue

            # Collect candidate renames: either ALL parts rename, or NONE do.
            candidates: List[Tuple[FinalPart, str]] = []
            for part in work.parts:
                new_name = self._format_single_part_name(
                    part.name, work.name
                )
                candidates.append((part, new_name))

            all_renamed = all(new != p.name for p, new in candidates)
            if not all_renamed:
                # Parts titled in the original language under an English work name
                prefix = _shared_translated_prefix([p.name for p in work.parts], work.name)
                if prefix:
                    candidates = [(p, p.name[len(prefix) + 2:].strip()) for p in work.parts]
                    all_renamed = all(new_name for _, new_name in candidates)
            if not all_renamed and any(new_name != p.name for p, new_name in candidates):
                # Parts blocking an otherwise working rename may carry a short form of the work name
                candidates = [
                    (p, new_name if new_name != p.name else self._strip_short_form_prefix(p.name, work.name))
                    for p, new_name in candidates
                ]
                all_renamed = all(new_name != p.name for p, new_name in candidates)
            blockers = [p for p, new_name in candidates if new_name == p.name]
            max_blockers = max(1, int(len(work.parts) * PART_RENAME_MAX_BLOCKER_SHARE))
            if (not all_renamed and len(blockers) <= max_blockers
                    and len(work.parts) >= PART_RENAME_MIN_PARTS_FOR_EXCEPTION):
                # A few differently titled parts (another language, a nickname like "Easter Hymn")
                # keep their names instead of blocking the rename of all their siblings
                for part in blockers:
                    log.debug("PART RENAME SKIPPED (lone exception) | %s (%s) | part '%s' unchanged",
                              work.name, work.gid, part.name)
                candidates = [(p, new_name) for p, new_name in candidates if new_name != p.name]
                all_renamed = True
            if not all_renamed:
                # Log which parts blocked the rename
                for part, new_name in candidates:
                    if new_name == part.name:
                        log.debug(
                            "PART RENAME BLOCKED (all-or-nothing) | %s (%s) | part '%s' unchanged",
                            work.name, work.gid, part.name,
                        )
                continue

            # Apply all renames
            for part, new_name in candidates:
                log.debug(
                    "PART RENAMED | %s (%s) | '%s' -> '%s'",
                    work.name, work.gid, part.name, new_name,
                )
                part.name = new_name
                renamed_count += 1

        log.info("Part names formatted: %d parts renamed across all works", renamed_count)
        self.stats["parts_renamed"] = renamed_count

    @staticmethod
    def _strip_short_form_prefix(part_name: str, work_name: str) -> str:
        """Strips a shortened or variant form of the work name before the first colon.

        Only for parts that blocked an otherwise working rename: "Fidelio: ..." under
        "Fidelio, op. 72", "Orfeo ed Euridice, Wq.30: ..." under "Orfeo ed Euridice, Wq. 30",
        "Semele, oratorio, HWV 58: ..." under "Semele, HWV 58".
        """
        head, sep, rest = part_name.partition(": ")
        if not sep or not rest.strip():
            return part_name
        compact_head = re.sub(r"\s+", "", _normalize_punctuation(head)).lower()
        compact_work = re.sub(r"\s+", "", _normalize_punctuation(work_name)).lower()
        is_short_form = (
            len(compact_head) >= 4
            and compact_work.startswith(compact_head)
            and (len(compact_work) == len(compact_head) or compact_work[len(compact_head)] in ",:(")
        )
        if is_short_form or _are_titles_similar(work_name, head):
            return rest.strip()
        return part_name

    @staticmethod
    def _format_single_part_name(
        part_name: str, work_name: str
    ) -> str:
        """
        Formats a single part name by removing the work title prefix.

        1. Strip exact work name as prefix (with separator).
        2. Fallback: colon + movement pattern, guarded by a common-prefix safety
           check and Jaccard title similarity.
        """
        # 1. Try stripping the exact work name as a prefix.
        #    Normalize smart quotes / apostrophes so that typographic
        #    inconsistencies between work and part names don't prevent
        #    matching.  Length is preserved so we can index the original.
        norm_part = _normalize_punctuation(part_name)
        norm_work = _normalize_punctuation(work_name)
        # Parts of an arrangement entry carry the title without its "(orch. X)" qualifier
        base_work = re.sub(r"\s*\((?:orch|arr|transcr)\.[^)]*\)$", "", norm_work)
        m = None
        for title in dict.fromkeys((norm_work, base_work)):
            m = re.match(r"^" + re.escape(title) + r" ?[:\-,]\s*", norm_part, re.IGNORECASE)
            if m:
                break
        if m:
            stripped = part_name[m.end():].strip()
            if stripped:
                # If stripping left a qualifier (e.g. "for cello and piano: 1. Allegro"),
                # extend through the qualifier up to the colon before movement content.
                stripped = _strip_qualifier_prefix(stripped)
                return stripped

        # 2. Fallback: colon followed by a movement identifier
        movement_pattern = re.compile(
            r"^(.+?):\s+"
            r"((?:[IVXLCDM]+\b\.?|(?:(?:No|Nº|Nr|Op)\.?\s*)?\d+\.?)\s*.*)",
            re.IGNORECASE,
        )
        match = movement_pattern.match(part_name)
        if match:
            potential_prefix = match.group(1)
            movement_part = match.group(2)

            # Verify the prefix is similar to the work name
            if _are_titles_similar(work_name, potential_prefix):
                return movement_part.strip()

        # 3. No valid pattern found
        return part_name

    def _is_excluded_composer(self, composer_gid: str, composer_name: str) -> bool:
        """True if the composer is in excluded_composers, by GID or normalized name."""
        return (
            composer_gid in self.excluded_composer_gids
            or normalize_name_for_matching(composer_name) in self.excluded_composer_names
        )

    def _apply_manual_exclusions(self, works: List[FinalWork]) -> List[FinalWork]:
        """
        Filters out composers and works defined in config files *before* heavy processing.
        """
        filtered = []
        for w in works:
            # Check Excluded Composer
            if w.composer in self._composer_names:
                c_name = self._composer_names[w.composer]
                if self._is_excluded_composer(w.composer, c_name):
                    self.stats["works_dropped_excluded_composer"] += 1
                    log.info("WORK DROPPED (excluded composer) | %s (%s) | Composer: %s", w.name, w.gid, c_name)
                    continue
            
            # Check Excluded Work
            if w.gid in self.excluded_works:
                self.stats["works_dropped_manual_exclusion"] += 1
                log.info("WORK DROPPED (manual exclusion) | %s (%s) | Composer: %s", w.name, w.gid, w.composer)
                continue
            
            filtered.append(w)
        return filtered

    def _merge_version_families(self, works: List[FinalWork]) -> List[FinalWork]:
        """
        Merges version duplicates: works of one composer in the same MB version family
        ('other version', 'revision of', 'adaptation', <= 3 hops; exported by the query)
        that pass the identity test (_version_identity).

        Winner: version_merge.winners, then the umbrella (no version suffix or qualifier),
        then the most recordings, then the highest WSS. A loser's Deezer IDs move to the
        winner part they match (same movement, same final type); other parts are dropped.
        version_merge.kept_apart lists family members that are distinct pieces.
        """
        families: Dict[Tuple[str, int], List[FinalWork]] = defaultdict(list)
        for work in works:
            root = self._root_work_map.get(work.gid)
            if root is not None and root.version_family is not None:
                families[(work.composer, root.version_family)].append(work)

        def winner_key(work: FinalWork):
            root = self._root_work_map[work.gid]
            return (
                work.gid in self.version_merge_winners,
                not _is_version_specific(work.name),
                root.total_recordings_count,
                work.score,
                work.gid,
            )

        def kept_apart(gid_a: str, gid_b: str) -> bool:
            return any(gid_a in group and gid_b in group for group in self.version_merge_kept_apart)

        losers: Set[str] = set()
        for (_, family), members in families.items():
            if len(members) < 2:
                continue
            kept: List[FinalWork] = []
            for work in sorted(members, key=winner_key, reverse=True):
                target, reason = None, ""
                for candidate in kept:
                    if kept_apart(work.gid, candidate.gid):
                        log.info("VERSION FAMILY KEPT APART (version_merge.kept_apart) | %s (%s) | %s (%s)",
                                 work.name, work.gid, candidate.name, candidate.gid)
                        continue
                    same, why = _version_identity(work.name, candidate.name)
                    if same:
                        target, reason = candidate, why
                        break
                    log.info("VERSION FAMILY NOT MERGED (%s) | %s (%s) | %s (%s)",
                             why, work.name, work.gid, candidate.name, candidate.gid)
                if target is None:
                    kept.append(work)
                    continue
                moved, dropped = self._move_version_tracks(work, target)
                losers.add(work.gid)
                self.stats["works_merged_version_family"] += 1
                log.info("VERSION DUPLICATE MERGED (%s) | %s (%s, %.2f) -> %s (%s, %.2f) | "
                         "Deezer IDs moved: %d | parts dropped: %d | Composer: %s",
                         reason, work.name, work.gid, work.score, target.name, target.gid, target.score,
                         moved, dropped, self._composer_names.get(work.composer, work.composer))
        return [w for w in works if w.gid not in losers]

    def _move_version_tracks(self, loser: FinalWork, winner: FinalWork) -> Tuple[int, int]:
        """
        Moves the loser's Deezer IDs to the matching winner part, up to 5 per part,
        when both entries have the same final type (same performing forces).
        A part matches when both works are single pieces, when the movement names
        (work-name prefix stripped) are equal, or when they are the only pair with a
        title Jaccard >= 0.6 and no conflicting leading movement number.
        Returns (IDs moved, loser parts without a match).
        """
        def movement(part: FinalPart, work: FinalWork) -> str:
            # Part names repeat their work's title, which differs between versions
            # ("Missa in c-Moll ...: Kyrie" vs "Great Mass ...: Kyrie").
            text = self._format_single_part_name(part.name, work.name)
            if text == part.name and ": " in text:
                text = _strip_qualifier_prefix(text.split(": ", 1)[1])
            return text

        def index(text: str) -> Optional[str]:
            m = _LEADING_INDEX_RE.match(text)
            return m.group(1).upper() if m else None

        # Tracks of a version for other forces (piano version of an orchestral work)
        # don't fit the winner's entry (CURATION: Deezer tracks), so they are dropped.
        if loser.type != winner.type:
            return 0, len(loser.parts)
        winner_parts = [p for p in winner.parts if p.gid not in self.deezer_overrides]
        winner_moves = {p.gid: movement(p, winner) for p in winner_parts}
        moved = dropped = 0
        for part in loser.parts:
            match: Optional[FinalPart] = None
            single_conflict = False
            if len(loser.parts) == 1 and len(winner.parts) == 1 and winner_parts:
                # Two single-part entries are usually the same piece, unless the surviving
                # parts are different numbered movements (S. 292b no. 1 vs S. 292a no. 3).
                idx_a, idx_b = index(movement(part, loser)), index(winner_moves[winner_parts[0].gid])
                single_conflict = bool(idx_a and idx_b and idx_a != idx_b)
            if len(loser.parts) == 1 and len(winner.parts) == 1 and not single_conflict:
                match = winner_parts[0] if winner_parts else None
            elif single_conflict:
                match = None
            else:
                loser_move = movement(part, loser)
                exact = [p for p in winner_parts
                         if normalize_name_for_matching(winner_moves[p.gid]) == normalize_name_for_matching(loser_move)]
                if len(exact) == 1:
                    match = exact[0]
                else:
                    tokens = _version_title_tokens(_LEADING_INDEX_RE.sub("", loser_move))
                    scored = []
                    for p in winner_parts:
                        idx_a, idx_b = index(loser_move), index(winner_moves[p.gid])
                        if idx_a and idx_b and idx_a != idx_b:
                            continue
                        other = _version_title_tokens(_LEADING_INDEX_RE.sub("", winner_moves[p.gid]))
                        scored.append((_jaccard(tokens, other), p))
                    scored.sort(key=lambda sp: -sp[0])
                    if scored and scored[0][0] >= 0.6 and (len(scored) == 1 or scored[1][0] < scored[0][0]):
                        match = scored[0][1]
            if match is None:
                dropped += 1
                log.debug("VERSION PART DROPPED (no matching part) | %s (%s) | from %s (%s)",
                          part.name, part.gid, loser.name, loser.gid)
                continue
            new_ids = [d for d in part.deezer if d not in match.deezer][:max(0, 5 - len(match.deezer))]
            match.deezer.extend(new_ids)
            moved += len(new_ids)
            log.debug("VERSION PART MATCHED | %s (%s) -> %s (%s) | IDs moved: %s",
                      part.name, part.gid, match.name, match.gid, new_ids)
        return moved, dropped

    def _resolve_mb_part_collisions(self, works: List[FinalWork]) -> List[FinalWork]:
        """
        Ensures that a specific MusicBrainz Part GID belongs to only ONE root work.
        
        Scenario: 'Spring' (MB GID 123) is in 'The Four Seasons' (Score 10) 
        and 'Op. 8' (Score 5).
        Resolution: 'Spring' remains in 'The Four Seasons'. It is removed from 'Op. 8'.
        """
        # Sort works by score descending. The highest-scoring work gets "dibs" on parts,
        # unless the part name carries the catalogue number of exactly one of its
        # parents (the op. 124 overture belongs to op. 124, not to op. 114).
        sorted_works = sorted(works, key=lambda w: w.score, reverse=True)

        parents_by_part: Dict[str, List[FinalWork]] = defaultdict(list)
        for work in sorted_works:
            for part in work.parts:
                parents_by_part[part.gid].append(work)

        part_owner: Dict[str, str] = {}
        for part_gid, parents in parents_by_part.items():
            if len(parents) < 2:
                continue
            part_name = next(p.name for p in parents[0].parts if p.gid == part_gid)
            part_keys = _catalogue_keys(part_name)
            named_parents = [w for w in parents if _catalogue_keys(w.name) & part_keys]
            if len(named_parents) == 1 and named_parents[0] is not parents[0]:
                part_owner[part_gid] = named_parents[0].gid
                log.info("PART ASSIGNED BY CATALOGUE NUMBER | %s (%s) | to %s (%s) instead of %s (%s)",
                         part_name, part_gid, named_parents[0].name, named_parents[0].gid,
                         parents[0].name, parents[0].gid)
                self.stats["parts_assigned_by_catalogue_number"] += 1

        claimed_part_gids: Set[str] = set()
        cleaned_works = []

        for work in sorted_works:
            unique_parts = []
            for part in work.parts:
                owner = part_owner.get(part.gid)
                if part.gid not in claimed_part_gids and (owner is None or owner == work.gid):
                    claimed_part_gids.add(part.gid)
                    unique_parts.append(part)
                else:
                    self.stats["parts_dropped_duplicate_mb_gid"] += 1
                    log.debug("PART DROPPED (duplicate content) | %s (%s) | work: %s (%s)", part.name, part.gid, work.name, work.gid)
            
            work.parts = unique_parts
            if work.parts:
                cleaned_works.append(work)
            else:
                self.stats["works_dropped_empty_after_part_dedup"] += 1
                log.info("WORK DROPPED (empty after content dedup) | %s (%s)", work.name, work.gid)
        
        return cleaned_works

    def _resolve_deezer_collisions(self, works: List[FinalWork]) -> List[FinalWork]:
        """
        Scans all works for Deezer ID collisions.
        STRICT RULE: A Deezer ID must map to exactly ONE part GID in the dataset.
        
        1. Intra-work: If 'Mov 1' and 'Mov 2' of the same work share a Deezer ID, it's banned.
        2. Cross-work: If 'Work A' and 'Work B' share a Deezer ID, it's banned.
        """
        # Collect part GIDs with Deezer overrides (exempt from collision checks)
        overridden_part_gids = set(self.deezer_overrides.keys())

        # Pass 1: Map Deezer ID -> Set of Unique Part GIDs that use it
        deezer_to_parts: Dict[int, Set[str]] = defaultdict(set)
        
        for work in works:
            for part in work.parts:
                if part.gid in overridden_part_gids:
                    continue  # Overridden parts are exempt from collision detection
                for did in part.deezer:
                    deezer_to_parts[did].add(part.gid)
        
        # Pass 2: Identify IDs used in > 1 distinct part
        runtime_banned_ids = set()
        for did, part_gids in deezer_to_parts.items():
            if len(part_gids) > 1:
                runtime_banned_ids.add(did)
                self.stats["deezer_ids_banned_collisions"] += 1

        if runtime_banned_ids:
            log.warning(f"Banned {len(runtime_banned_ids)} Deezer IDs due to part collisions.")

        # Pass 2b: A cross-work collision must not silently empty a piece. If the
        # colliding parts have similar titles (duplicate MB works for one piece),
        # or the part of the highest-WSS work would lose its last ID, the ID stays
        # on that part instead of being banned everywhere.
        part_locations: Dict[str, Tuple[FinalWork, FinalPart]] = {
            part.gid: (work, part) for work in works for part in work.parts
        }
        kept_id_owner: Dict[int, str] = {}
        for did in sorted(runtime_banned_ids):
            holders = [part_locations[g] for g in deezer_to_parts[did]]
            if len({work.gid for work, _ in holders}) < len(holders):
                continue  # Intra-work collision (one track on two movements): stays banned.
            holders.sort(key=lambda wp: (-wp[0].score, -wp[1].score, wp[1].gid))
            top_work, top_part = holders[0]
            if all(_are_titles_similar(top_part.name, part.name) for _, part in holders[1:]):
                reason = "similar titles"
            elif not [x for x in top_part.deezer if x not in runtime_banned_ids]:
                reason = "last ID"
            else:
                continue
            winner = top_part
            kept_id_owner[did] = winner.gid
            self.stats["deezer_ids_kept_on_one_part"] += 1
            log.info("DEEZER COLLISION RESOLVED (%s) | ID %s kept on %s (%s) | removed from: %s",
                     reason, did, winner.name, winner.gid,
                     "; ".join(f"{part.name} ({part.gid}) in {work.name}" for work, part in holders if part is not winner))

        # Pass 3: Purge banned IDs from all works
        cleaned_works = []
        for work in works:
            cleaned_parts = []
            for part in work.parts:
                if part.gid in overridden_part_gids:
                    cleaned_parts.append(part)  # Overridden parts skip collision filtering
                    continue
                # Filter IDs
                original_ids = set(part.deezer)
                valid_ids = [
                    did for did in part.deezer
                    if did not in runtime_banned_ids or kept_id_owner.get(did) == part.gid
                ]
                part.deezer = valid_ids

                if part.deezer:
                    cleaned_parts.append(part)
                else:
                    self.stats["parts_dropped_all_deezer_banned"] += 1
                    banned_in_part = original_ids.intersection(runtime_banned_ids)
                    log.info("PART DROPPED (No Deezer remaining after ban) | %s (%s) | Work: %s (%s) | Offending IDs: %s",
                              part.name, part.gid, work.name, work.gid, banned_in_part)
            
            work.parts = cleaned_parts
            if work.parts:
                cleaned_works.append(work)
            else:
                self.stats["works_dropped_empty_after_deezer_ban"] += 1
                log.info("WORK DROPPED (empty after Deezer ban) | %s (%s)", work.name, work.gid)

        return cleaned_works

    def _renormalize_part_scores(self, works: List[FinalWork]) -> None:
        """
        If parts were removed (e.g., due to Deezer bans), the work might lack a 100.0 score part.
        This function rescales the remaining parts so the highest scoring one becomes 100.0.
        """
        for work in works:
            if not work.parts:
                continue
            
            # Find current max score
            max_score = max(p.score for p in work.parts)
            
            # If max is less than 100 (and greater than 0), scale up
            if 0 < max_score < 99.9:
                factor = 100.0 / max_score
                log.debug("RENORMALIZING | %s (%s) | Max was %.2f, factor %.2f", work.name, work.gid, max_score, factor)
                for p in work.parts:
                    p.score = min(100.0, round(p.score * factor, 2))

    def _group_works_by_type(
        self, works: List[FinalWork]
    ) -> Dict[str, List[FinalWork]]:
        """Groups a list of FinalWork objects into a dictionary keyed by work type."""
        grouped: Dict[str, List[FinalWork]] = defaultdict(list)
        for work in works:
            grouped[work.type].append(work)
        return grouped

    def _filter_works_by_wss(
        self, works_by_type: Dict[str, List[FinalWork]]
    ) -> Dict[str, List[FinalWork]]:
        """
        Filters works in each type category by MINIMUM_WSS.
        Also applies the DYNAMIC PART SCORE FILTER here:
        - If a work survives WSS check, its parts are checked against the dynamic threshold.
        """
        filtered_map: Dict[str, List[FinalWork]] = {}
        for work_type, works in works_by_type.items():
            valid_works = []
            for work in works:
                # 1. Check Global Work Score
                if work.score < MINIMUM_WSS:
                    # If work is by a female composer, keep it anyway
                    composer_gender = next((c.gender for c in self.composers if c.gid == work.composer), "unknown")
                    if composer_gender == "female":
                        log.info("WORK RETAINED (WSS < %.2f but composer is female) | %s (%s) | %.2f", MINIMUM_WSS, work.name, work.gid, work.score)
                        work.score = MINIMUM_WSS  # Boost to threshold to keep it in the dataset
                    else:
                        self.stats["works_dropped_by_min_wss"] += 1
                        log.info("WORK DROPPED (WSS < %.2f) | %s (%s) | %.2f", MINIMUM_WSS, work.name, work.gid, work.score)
                        continue

                # 2. Check Dynamic Part Score Threshold. The top MIN_PARTS_KEPT parts
                #    always stay (above a floor), so one movement gaining recordings
                #    can't push all its siblings out.
                dynamic_threshold = self._get_dynamic_part_score_threshold(work.score)
                top_part_gids = {
                    p.gid for p in sorted(work.parts, key=lambda p: (-p.score, p.gid))[:MIN_PARTS_KEPT]
                    if p.score >= MIN_PARTS_KEPT_FLOOR
                }
                valid_parts = []
                for p in work.parts:
                    if p.score >= dynamic_threshold:
                        valid_parts.append(p)
                    elif p.gid in top_part_gids:
                        valid_parts.append(p)
                        self.stats["parts_kept_as_top_parts"] += 1
                        log.debug("PART KEPT (top %d) | %s (%s) | Work: %s (%s) | score %.2f < threshold %.2f",
                                  MIN_PARTS_KEPT, p.name, p.gid, work.name, work.gid, p.score, dynamic_threshold)
                    else:
                        self.stats["parts_dropped_by_dynamic_score"] += 1
                        log.debug("PART DROPPED (threshold) | %s (%s) | Work: %s (%s) | score %.2f < threshold %.2f",
                                  p.name, p.gid, work.name, work.gid, p.score, dynamic_threshold)

                work.parts = valid_parts
                
                if work.parts:
                    valid_works.append(work)
                else:
                    self.stats["works_dropped_became_empty"] += 1
                    log.info("WORK DROPPED (all parts below dynamic threshold) | %s (%s) | WSS: %.2f", work.name, work.gid, work.score)

            valid_works.sort(key=lambda w: w.score, reverse=True)
            if valid_works:
                filtered_map[work_type] = valid_works
        return filtered_map

    def _filter_final_composers(
        self,
        original_composers: List[MBComposer],
        all_works: List[FinalWork],
    ) -> List[FinalComposer]:
        """
        Determines the final list of composers based on who has enough works
        surviving in the final dataset. Calculates composer scores.
        """
        composer_work_counts = Counter(w.composer for w in all_works)
        final_composers: List[FinalComposer] = []
        
        # Calculate dataset-wide stats for scoring normalization
        if not all_works:
            return []
        
        max_work_count = max(composer_work_counts.values()) if composer_work_counts else 0
        max_wss = max((w.score for w in all_works), default=MINIMUM_WSS)

        # 1. Select Valid Composers
        for composer in original_composers:
            count = composer_work_counts[composer.gid]
            if count >= MIN_WORKS_PER_COMPOSER and not self._is_excluded_composer(composer.gid, composer.name):
                final_composers.append(
                    FinalComposer(
                        gid=composer.gid,
                        name=composer.name,
                        birth_year=composer.birth_year,
                        death_year=composer.death_year,
                        gender=composer.gender,
                        country=composer.country,
                        score=0.0,  # Will be calculated later
                    )
                )
            elif count > 0:
                self.stats["composers_dropped_min_works"] += 1
                log.info("COMPOSER DROPPED (< %d works) | %s (%s) | %d works",
                         MIN_WORKS_PER_COMPOSER, composer.name, composer.gid, count)
        
        # 2. Calculate and Assign Scores
        raw_scores = [
            self._calculate_composer_score(c.gid, all_works, max_work_count, max_wss)
            for c in final_composers
        ]

        if raw_scores:
            min_score = min(raw_scores)
            max_score = max(raw_scores)
            for idx, final_composer in enumerate(final_composers):
                if max_score > min_score:
                    normalized = (raw_scores[idx] - min_score) / (max_score - min_score) * 100
                else:
                    normalized = 0.0
                final_composer.score = round(normalized, 2)
        
        return sorted(final_composers, key=lambda c: c.name)

    def _calculate_composer_score(self, composer_gid: str, all_works: List[FinalWork], max_work_count: int, max_wss: float) -> float:
        """
        Calculates the composer score using a balanced formula that considers three key aspects:
        peak performance, overall depth, and volume of works. The score is designed to reward
        composers who have both standout works and a consistent body of significant compositions,
        while also accounting for the sheer quantity of their output.
        
        Formula: Composer Score = Peak Component + Depth Component ü Volume Component
        
        Components:
        1. Peak Component (0-1 scale):
           - Measures the composer's highest achievements by averaging the top works' WSS scores.
           - Rationale: Highlights composers with exceptional masterpieces, capturing the "peak" impact
             that can define a composer's legacy. Using the top provides robustness against outliers
             while still emphasizing standout works.
           - Normalization: (avg_top_3 - MINIMUM_WSS) / (max_wss - MINIMUM_WSS)
             - Uses the dataset's actual maximum WSS as the upper bound for fair comparison across composers.
             - MINIMUM_WSS is the threshold below which works are filtered out.
        
        2. Depth Component (0-1 scale):
           - Measures the average quality across all of the composer's works.
           - Rationale: Rewards consistency and breadth in quality output. A composer with many
             moderately successful works should score higher than one with only a few hits, promoting
             depth over narrow specialization.
           - Normalization: Same as Peak Component, using dataset min/max WSS.
        
        3. Volume Component (0-1 scale):
           - Measures the logarithm of the number of works, providing diminishing returns.
           - Rationale: Accounts for prolificacy without over-rewarding sheer quantity. The log scale
             ensures that doubling from 10 to 20 works is more impactful than from 100 to 200.
             Adding 1 prevents log(0) issues.
           - Formula: log10(work_count + 1) / log10(max_work_count + 1)
             - Normalized against the most prolific composer in the dataset.
        
        Weights Rationale:
        - Peak: Recognizes exceptional achievements, which contribute to a composer's legacy.
        - Depth: Prioritizes consistent quality across works, rewarding breadth and reliability.
        - Volumee Accounts for prolificacy, valuing the quantity of output alongside quality.
        
        Overall Rationale:
        - The formula balances recognition of genius (peaks), reliability (depth), and productivity (volume).
        - Normalization ensures fairness across different eras and datasets by using relative scales.
        - Scores are clamped to 0-1 per component and combined to produce a final 0-100 score.
        
        :param composer_gid: The unique GID of the composer.
        :param all_works: List of all final works in the dataset.
        :param max_work_count: The maximum number of works any composer has in the dataset.
        :param max_wss: The maximum WSS score of any work in the dataset.
        :return: The composer score as a float between 0 and 100.
        """
        composer_works = [w for w in all_works if w.composer == composer_gid]
        if not composer_works:
            return 0.0
        
        wss_scores = [w.score for w in composer_works]
        
        # Peak Component
        top_scores = sorted(wss_scores, reverse=True)[:5]
        avg_top = sum(top_scores) / len(top_scores) if top_scores else 0
        denom = max_wss - MINIMUM_WSS
        peak_component = (avg_top - MINIMUM_WSS) / denom if denom > 0 else 0.0
        peak_component = max(0, min(1, peak_component))

        # Depth Component
        avg_all = sum(wss_scores) / len(wss_scores)
        depth_component = (avg_all - MINIMUM_WSS) / denom if denom > 0 else 0.0
        depth_component = max(0, min(1, depth_component))
        
        # Volume Component
        if max_work_count > 0:
            volume_component = math.log10(len(composer_works) + 1) / math.log10(max_work_count + 1)
        else:
            volume_component = 0.0
        
        # Final score
        score = (peak_component * 15) + (depth_component * 35) + (volume_component * 50)
        return score

    def _get_dynamic_part_score_threshold(self, work_wss: float) -> float:
        """Interpolates the minimum part score based on parent work WSS."""
        conf = DYNAMIC_PART_SCORE_FILTER
        lower_wss = conf["WSS_LOWER_BOUND"]
        upper_wss = conf["WSS_UPPER_BOUND"]
        lower_score = conf["PART_SCORE_AT_LOWER_WSS"]
        upper_score = conf["PART_SCORE_AT_UPPER_WSS"]

        if work_wss <= lower_wss:
            return lower_score
        if work_wss >= upper_wss:
            return upper_score

        wss_range = upper_wss - lower_wss
        wss_progress = (work_wss - lower_wss) / wss_range
        score_range = upper_score - lower_score
        return lower_score + (wss_progress * score_range)

    def _calculate_recursive_counts(self, work: MBWork) -> None:
        """Recursively sums recordings and sub-works. Updates MBWork in place."""
        if not work.subworks:
            work.total_recordings_count = len(work.recordings)
            work.total_subworks_count = 0
            return

        rec_count, sub_count = 0, 0
        for sub in work.subworks:
            self._calculate_recursive_counts(sub)
            rec_count += sub.total_recordings_count
            sub_count += 1 + sub.total_subworks_count
        
        work.total_recordings_count = len(work.recordings) + rec_count
        work.total_subworks_count = len(work.subworks) + sub_count

    def _filter_and_flatten_tree(self, work: MBWork) -> List[MBWork]:
        """Flattens tree to leaf nodes (parts). Drops parts with too few recordings."""
        if not work.subworks:
            if len(work.recordings) >= MIN_RECORDINGS_PER_PART:
                return [work]
            log.debug("PART DROPPED (too few recordings) | %s (%s) | Recordings: %d < %d",
                      work.name, work.gid, len(work.recordings), MIN_RECORDINGS_PER_PART)
            return []

        filtered_leafs = [
            leaf for sub in work.subworks for leaf in self._filter_and_flatten_tree(sub)
        ]
        if not filtered_leafs and len(work.recordings) >= MIN_RECORDINGS_PER_PART:
            log.debug("WORK PROMOTED TO LEAF (no subwork leaves survived) | %s (%s) | Recordings: %d",
                      work.name, work.gid, len(work.recordings))
            return [work]
        return filtered_leafs

    def _resolve_work_type(
        self,
        work_gid: str,
        work_name: str,
        source_type: Optional[str],
        composer_name: str,
        composer_gid: Optional[str] = None,
        record_unresolved: bool = True,
    ) -> str:
        """Determines the simplified work type based on rules."""
        work_type = source_type or "Unknown"
        work_name_normalized = (
            work_name.replace("’", "'").replace("“", '"').replace("”", '"')
            .replace("\u2010", "-").replace("\u2011", "-")
        )

        if work_gid in self.manual_classification_overrides:
            result = self.manual_classification_overrides[work_gid]
            log.debug("TYPE RESOLVED (manual override) | %s (%s) | %s -> %s | Composer: %s",
                      work_name, work_gid, work_type, result, composer_name)
            return result

        if work_type in self.final_work_types:
            log.debug("TYPE RESOLVED (inherited final type) | %s (%s) | %s | Composer: %s",
                      work_name, work_gid, work_type, composer_name)
            return work_type

        if "Piano Sonata" in work_name_normalized and work_type == "Sonata":
            log.debug("TYPE RESOLVED (Piano Sonata special case) | %s (%s) | %s -> piano | Composer: %s",
                      work_name, work_gid, work_type, composer_name)
            return "piano"

        # match only the whole word "ballet", not variants like "ballett"
        if re.search(r"\bballet\b", work_name_normalized, re.IGNORECASE):
            log.debug("TYPE RESOLVED (ballet keyword) | %s (%s) | %s -> ballet | Composer: %s",
                      work_name, work_gid, work_type, composer_name)
            return "ballet"

        # Priority rules (medium-defining forms, before any composer rule)
        for rule_type, patterns in self.priority_rules.items():
            if isinstance(patterns, list):
                for pattern in patterns:
                    if isinstance(pattern, str) and re.search(pattern, work_name_normalized, re.IGNORECASE):
                        log.debug("TYPE RESOLVED (priority rule) | %s (%s) | %s -> %s | Composer: %s | Pattern: %s",
                                  work_name, work_gid, work_type, rule_type, composer_name, pattern)
                        return rule_type

        # Composer specific rules (looked up by GID, then by normalized name).
        # An optional 'priority' block is evaluated before the composer's other rules.
        composer_rules = self._composer_rules_lookup.get(composer_gid or "") \
            or self._composer_rules_lookup.get(normalize_name_for_matching(composer_name)) \
            or {}
        ordered_rules = list((composer_rules.get("priority") or {}).items()) + [
            (rule_type, patterns) for rule_type, patterns in composer_rules.items() if rule_type != "priority"
        ]
        for rule_type, patterns in ordered_rules:
            if isinstance(patterns, list):
                for pattern in patterns:
                    if isinstance(pattern, str) and re.search(pattern, work_name_normalized, re.IGNORECASE):
                        log.debug("TYPE RESOLVED (composer-specific rule) | %s (%s) | %s -> %s | Composer: %s | Pattern: %s",
                                  work_name, work_gid, work_type, rule_type, composer_name, pattern)
                        return rule_type

        if work_type in TYPE_MAPPING and TYPE_MAPPING[work_type] != "other":
            result = TYPE_MAPPING[work_type]
            log.debug("TYPE RESOLVED (TYPE_MAPPING) | %s (%s) | %s -> %s | Composer: %s",
                      work_name, work_gid, work_type, result, composer_name)
            return result

        # Composer default type (single-medium composers), after the MB type
        # so works MusicBrainz types explicitly keep that type.
        default_type = composer_rules.get("default")
        if isinstance(default_type, str):
            log.debug("TYPE RESOLVED (composer default) | %s (%s) | %s -> %s | Composer: %s",
                      work_name, work_gid, work_type, default_type, composer_name)
            return default_type

        # General rules
        for rule_type, patterns in self.general_rules.items():
            if isinstance(patterns, list):
                for pattern in patterns:
                    if isinstance(pattern, str) and re.search(pattern, work_name_normalized, re.IGNORECASE):
                        log.debug("TYPE RESOLVED (general rule) | %s (%s) | %s -> %s | Composer: %s | Pattern: %s",
                                  work_name, work_gid, work_type, rule_type, composer_name, pattern)
                        return rule_type

        log.debug("TYPE UNRESOLVED (no rule matched) | %s (%s) | Source type: %s -> other | Composer: %s",
                  work_name, work_gid, work_type, composer_name)
        if composer_gid is not None and record_unresolved:
            self.unresolved_work_candidates[composer_gid].append((work_name, work_type))
        return "other"

    def _transform_type(self, work: MBWork, composer: MBComposer) -> str:
        """Determines the simplified work type based on rules."""
        return self._resolve_work_type(
            work.gid,
            work.name,
            work.type,
            composer.name,
            composer.gid,
        )

    def _select_deezer_ids(self, recordings: List[MBRecording], max_ids: int = 5) -> List[int]:
        """
        Selects optimal Deezer IDs based on label preference and availability.
        Excludes explicit excludes and bans.
        """
        if not recordings:
            return []
        
        # Filter valid candidates
        candidates = [
            r for r in recordings 
            if r.deezerId is not None 
            and r.deezerId not in EXCLUDED_DEEZER_IDS 
            and r.deezerId not in BANNED_DEEZER_IDS
        ]
        if not candidates:
            return []
        
        max_to_select = min(max_ids, math.ceil(len(candidates) / 2))
        
        # Heuristic: Sort by name length descending (usually better matches)
        candidates.sort(key=lambda r: len(r.name), reverse=True)

        selected_ids = []
        with_labels = [r for r in candidates if r.label]
        
        # 1. Preferred Labels
        for pref in LABEL_PREFERENCE:
            for rec in with_labels:
                if rec.label and pref.lower() in rec.label.lower() and rec.deezerId not in selected_ids:
                    selected_ids.append(rec.deezerId)
                    if len(selected_ids) >= max_to_select:
                        return selected_ids
        
        # 2. Remaining with labels
        for rec in with_labels:
            if rec.deezerId not in selected_ids:
                selected_ids.append(rec.deezerId)
                if len(selected_ids) >= max_to_select:
                    return selected_ids
                
        # 3. Any remaining (non-live)
        for rec in candidates:
            if rec.deezerId not in selected_ids and "live" not in rec.name.lower():
                selected_ids.append(rec.deezerId)
                if len(selected_ids) >= max_to_select:
                    return selected_ids
        
        # 4. Any remaining
        for rec in candidates:
            if rec.deezerId not in selected_ids:
                selected_ids.append(rec.deezerId)
                if len(selected_ids) >= max_to_select:
                    return selected_ids
        
        return selected_ids

    def _apply_special_patches(self, works: List[FinalWork]) -> None:
        """Applies hardcoded content patches."""
        for w in works:
            if w.gid == "812b5cc4-a7a0-3809-aa6c-290c9ebd79be": # Peter and the Wolf
                # Replace parts with a specific manually selected recording
                log.info("SPECIAL PATCH | %s (%s) | Replacing parts with manual selection", w.name, w.gid)
                w.parts = [
                    FinalPart(
                        gid="d3fed3fd",
                        name="Peter and the Wolf, op. 67: 1. Introduction (no narration)",
                        deezer=[2803098022],
                        score=100.0
                    )
                ]

    def _write_unresolved_log(self, final_output: FinalOutput) -> None:
        """Writes 'unresolved_types.txt' for debugging classification."""
        composer_map = {c.gid: c.name for c in final_output.composers}
        final_unresolved = {(w.composer, w.name) for w in final_output.works if w.type == "other"}
        
        grouped = defaultdict(list)
        for composer_gid, works in self.unresolved_work_candidates.items():
            composer_name = composer_map.get(composer_gid, composer_gid)
            for work_name, orig_type in works:
                if (composer_gid, work_name) in final_unresolved:
                    grouped[composer_name].append((work_name, orig_type))

        with open("unresolved_types.txt", "w", encoding="utf-8") as f:
            for composer_name in sorted(grouped.keys()):
                f.write(f"# {composer_name}\n")
                for work_name, orig_type in sorted(grouped[composer_name]):
                    f.write(f"{work_name}\n")
                f.write("\n")

    def print_summary(self, final_output: FinalOutput) -> None:
        """Prints a statistical summary to console."""
        print("\n" + "=" * 80)
        print(" " * 28 + "TRANSFORMATION SUMMARY")
        print("=" * 80)
        
        # Print stats from self.stats
        sorted_stats = sorted(self.stats.items())
        for k, v in sorted_stats:
            label = k.replace("_", " ").title()
            print(f"{label:<50} {v}")

        print("-" * 80)
        print(f"{'Final Composers':<50} {len(final_output.composers)}")
        print(f"{'Final Works':<50} {len(final_output.works)}")
        

        composer_map = {c.gid: c.name for c in final_output.composers}
        composer_stats = []
        for gid, name in composer_map.items():
            works_for_composer = [w for w in final_output.works if w.composer == gid]
            work_count = len(works_for_composer)
            part_count = sum(len(w.parts) for w in works_for_composer)
            avg_parts = part_count / work_count if work_count > 0 else 0
            composer_stats.append((name, work_count, part_count, avg_parts))

        composer_stats.sort(key=lambda x: x[1], reverse=True)
        print("\n--- Composers by Final Work Count ---")
        print(f"{'#':>3} {'Composer':<35} {'Works':>7} {'Parts':>7} {'Avg Parts':>10}")
        print(f"{'-'*3} {'-'*35} {'-'*7} {'-'*7} {'-'*10}")
        for i, (name, wc, pc, ap) in enumerate(composer_stats[:20]):
            print(f"{i+1:3}. {name:<35} {wc:>7} {pc:>7} {ap:>10.1f}")

        print("\n--- Top 50 Works by Score (All Types) ---")
        final_output.works.sort(key=lambda w: w.score, reverse=True)
        for i, work in enumerate(final_output.works[:50]):
            print(
                f"{i+1:3}. {work.name:<50} ({composer_map.get(work.composer, 'N/A')}) -> Score: {work.score:.2f}"
            )

        print("\n--- Final Data Distribution by Type ---")
        type_counts = Counter(w.type for w in final_output.works)
        for type_name, count in sorted(
            type_counts.items(), key=lambda item: item[1], reverse=True
        ):
            print(f"  - {type_name:<12}: {count} works")

        other_works = [w for w in final_output.works if w.type == "other"]
        if other_works:
            print(
                f"\nWrote {len(other_works)} unresolved work types to 'unresolved_types.txt'."
            )
        print("=" * 80)


# ==============================================================================
# --- Utilities & Main ---
# ==============================================================================

def compact_json_dumps(data, indent=2):
    """Pretty print JSON but keep number arrays on one line."""
    pretty = json.dumps(data, indent=indent, ensure_ascii=False)
    # Regex to compress multi-line number arrays
    pattern = r'\[\s*\n\s*(-?\d+\.?\d*\s*,?\s*\n?\s*)+\]'
    return re.sub(
        pattern, 
        lambda m: re.sub(r'\s+', ' ', m.group(0)).replace('[ ', '[').replace(' ]', ']'), 
        pretty
    )

def short_gid(gid: str, length: int = SHORT_GID_LENGTH) -> str:
    return gid[:length]

def load_id_set(filename: str) -> Set[int]:
    """Loads a set of integers from a newline-delimited file."""
    path = Path(filename)
    if path.exists():
        return set(int(line.strip()) for line in path.read_text().splitlines() if line.strip())
    return set()

def load_committed_top_level_gids() -> Set[str]:
    """Short GIDs of the works in the git-committed static/lisztnup.json (empty if unavailable)."""
    try:
        committed = subprocess.run(
            ["git", "show", "HEAD:static/lisztnup.json"],
            capture_output=True, check=True, text=True, cwd="..",
        ).stdout
        return {w["gid"] for w in json.loads(committed)["works"]}
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as e:
        print(f"Could not read the committed lisztnup.json for the umbrella report: {e}")
        return set()

def generate_markdown_report(final_output: FinalOutput) -> None:
    """Generates LIBRARY.md."""
    composer_map = {c.gid: c.name for c in final_output.composers}
    all_works = final_output.works

    with open("../out/LIBRARY.md", "w", encoding="utf-8") as f:
        f.write("# Liszt'n Up! Curated Works\n\n")
        f.write("| Composer | Work | Score | Parts (Score) |\n")
        f.write("| :--- | :--- | :---: | :--- |\n")

        for work in all_works:
            c_name = composer_map.get(work.composer, "N/A")
            parts_str = "<br>".join([f"* {p.name} ({p.score:.1f})" for p in sorted(work.parts, key=lambda x: x.name)])
            f.write(f"| {c_name} | {work.name} | {work.score:.2f} | {parts_str} |\n")
    print("Generated markdown report 'LIBRARY.md'.")

def check_short_uuid_collisions(final_output: FinalOutput, short_length: int = 8) -> None:
    """Checks for potential UUID collisions if frontend uses short IDs."""
    short_map = defaultdict(list)

    for work in final_output.works:
        short = work.gid[:short_length]
        short_map[short].append(("work", work.name, work.gid))
        for part in work.parts:
            pshort = part.gid[:short_length]
            short_map[pshort].append(("part", f"{part.name} (in {work.name})", part.gid))

    # Find any short IDs that map to more than one distinct full-GID (work or part)
    collisions = {}
    for short, entries in short_map.items():
        if len(entries) <= 1:
            continue
        full_gids = {gid for (_kind, _name, gid) in entries}
        # If all entries share the same full-GID, it's not a real collision
        if len(full_gids) <= 1:
            continue
        collisions[short] = entries

    if collisions:
        print(f"\nWARNING: Found {len(collisions)} short-UUID ({short_length}) collisions!")
        for k, entries in collisions.items():
            display = [f"{kind}:{name} [{gid}]" for kind, name, gid in entries]
            print(f"  {k}: {display}")
    else:
        print(f"\n✓ No short-UUID collisions detected ({short_length} chars).")

def main() -> None:
    try:
        with open("musicbrainz.json", "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        print("Error: 'musicbrainz.json' not found.")
        return

    # Load Exclusion Lists
    global EXCLUDED_DEEZER_IDS, BANNED_DEEZER_IDS
    EXCLUDED_DEEZER_IDS = load_id_set("process_deezer/DEEZER_EXCLUDED_IDS")
    BANNED_DEEZER_IDS = load_id_set("process_deezer/DEEZER_BANNED_IDS")
    print(f"Loaded {len(EXCLUDED_DEEZER_IDS)} excluded and {len(BANNED_DEEZER_IDS)} banned Deezer IDs.")

    # Configure Logging
    log.setLevel(logging.DEBUG)
    fh = logging.FileHandler("process_musicbrainz.log", mode="w", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(fh)

    # Run Pipeline
    processor = MusicbrainzProcessor(data, load_committed_top_level_gids())
    final_output = processor.process()

    # Save Output
    with open("../static/lisztnup.json", "w", encoding="utf-8") as f:
        f.write(compact_json_dumps(final_output.to_dict()))
    print("Saved 'lisztnup.json'.")

    # Reports
    generate_markdown_report(final_output)
    processor.print_summary(final_output)
    processor.print_date_anomaly_summary()
    check_short_uuid_collisions(final_output)
    print("Processing log written to 'process_musicbrainz.log'.")

if __name__ == "__main__":
    main()
    subprocess.run(["pnpm", "sync:tracklist"], check=True)
