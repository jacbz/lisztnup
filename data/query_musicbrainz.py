"""query_musicbrainz.py

Builds a curated classical-work dataset from a local MusicBrainz PostgreSQL
database and writes it to musicbrainz.json.

Overview
--------

This script:

1) Selects candidate composers and top-level works via SQL.
2) Recursively traverses subworks (work-to-work "parts" links).
3) Collects recordings for each work/subwork.
4) Filters recordings and works to reduce non-classical / low-signal data.
5) Infers missing high-level work types where possible.
6) Emits final JSON plus console statistics.

Main output
-----------

- musicbrainz.json
    Array of composer objects, each with curated works, recordings, and nested
    subworks.
- query_musicbrainz.log
    Detailed execution log recording filtering decisions, dropped works, and inferences.

Data model highlights
---------------------

- Composer entries contain: gid, name, gender, country, birth/death years, works[].
- Work entries contain: gid, name, type, begin/end year, recordings[], subworks[].
    Top-level works also carry version_family: the smallest MB work id reachable through
    'other version' (not translated), 'revision of' and 'adaptation' links (<= 3 hops).
    Processing uses it to merge version duplicates.
- Recording entries contain: gid, name, isrc, label, deezerId.

Core filtering behavior
-----------------------

- Composer selection focuses on classical composers using comment/tag-based
    heuristics in SQL: forbidden comment words (unless there is classical evidence),
    a genre veto from tag votes (non-classical > 2 x classical, unless IMSLP/CPDL),
    persons only, and a GID allow-list (composer_exceptions).
- Works are restricted by relationship and metadata constraints (no disallowed
    parent/arrangement patterns, no third-party arranger/transcriber, no pop adaptation
    credits, allowed tags, co-composers only when all are classical contemporaries, etc.).
- Duplicates of a work that reaches the output are dropped in a second pass:
    translated versions, third-party orchestrations/arrangements and catch-all works.
- Recordings are excluded when they look likely non-classical/cover/band-like,
    including:
    - forbidden artist comments (whole words),
    - single-token artist credit names (except choirs, orchestras and classical-tagged artists),
    - disallowed attributes (medley/cover/karaoke).
- Recordings linked only as 'partial' are used only when a tree has nothing else.
- Top-level works with <= 1 total recordings (including subtree, distinct recordings) are dropped.

Work type inference
-------------------

When a work has no MusicBrainz work type:

1) Try mapping tags with TAG_TO_WORK_TYPE.
2) If no mapping is possible, infer by majority type among descendant works.

Composer post-filter
--------------------

Composers born after 1900 are removed unless their retained works contain at
least two distinct work types (ignoring "Song").

Operational notes
-----------------

- Requires a local PostgreSQL MusicBrainz database and psycopg2.
- Uses server-side SQL plus Python recursion; runtime depends on DB size and
    indexing.
- Intended to run from data/ so relative paths and output location are
    predictable.
"""

import argparse
import logging
import psycopg2
import psycopg2.extras
import json
import re
from collections import defaultdict, Counter
from itertools import combinations
import traceback

# Module-level logger – writes to query_musicbrainz.log (configured in main)
log = logging.getLogger("query_mb")

# --- Database Configuration ---
DB_CONFIG = {
    "host": "localhost",
    "database": "musicbrainz_db",
    "user": "musicbrainz",
    "password": "musicbrainz",
}

# --- Data Mappings ---
WORK_TYPES = {
    1: "Aria",
    2: "Ballet",
    3: "Cantata",
    4: "Concerto",
    5: "Sonata",
    6: "Suite",
    7: "Madrigal",
    8: "Mass",
    9: "Motet",
    10: "Opera",
    11: "Oratorio",
    12: "Overture",
    13: "Partita",
    14: "Quartet",
    15: "Song-cycle",
    16: "Symphony",
    17: "Song",
    18: "Symphonic poem",
    24: "Operetta",
    30: "Incidental music",
}

# Map selected MusicBrainz tags to higher-level work type categories.
TAG_TO_WORK_TYPE = {
    'ballet': 'Ballet',
    'cantata': 'Vocal',
    'chamber music': 'Chamber',
    'choir': 'Vocal',
    'choral': 'Vocal',
    'choral music': 'Vocal',
    'church cantata': 'Vocal',
    'concerto': 'Concerto',
    'concerto grosso': 'Concerto',
    'divertimento': 'Chamber',
    'french opera': 'Opera',
    'incidental music': 'Orchestral',
    'opera': 'Opera',
    'opéra comique': 'Opera',
    'operatta': 'Opera',
    'operetta': 'Opera',
    'orchestral': 'Orchestral',
    'piano': 'Piano',
    'piano 4 hands': 'Chamber',
    'piano concerto': 'Concerto',
    'piano solo': 'Piano',
    'piano sonata': 'Piano',
    'piano suite': 'Piano',
    'piano trio': 'Chamber',
    'piano variations': 'Piano',
    'requiem': 'Vocal',
    'singspiel': 'Opera',
    'song cycle': 'Vocal',
    'suite': 'Orchestral',
    'symphony': 'Orchestral',
    'two pianos': 'Piano',
    'violin concerto': 'Concerto',
    'vocal': 'Vocal',
    'vocal music': 'Vocal',
}


# A tree with no usable full recordings falls back to its partial recordings when it has at least this many
# with Deezer IDs (one-movement works recorded as section tracks, e.g. Glazunov's Violin Concerto)
MIN_PARTIAL_FALLBACK_RECORDINGS = 3

# Same-name grouping of top-level works
MIN_GROUPING_KEY_LENGTH = 4  # shorter normalised keys are not used ("" for non-Latin names)
# A catalogue number or "no. N" in a title identifies the piece, so same-name works can be merged
CATALOGUE_NUMBER_RE = re.compile(
    r"\b(?:op(?:us)?|bwv|kv?|d|hob|rv|hwv|woo|buxwv|twv|wq|sz|bb|fwv|zwv|cd|lwv|trv|jw|js|bv|tn|av|fs|"
    r"wab|mwv|w|s|l|m|b|h|no|nr|nos)"
    r"\.?\s*(?:anh\.?\s*)?[:\-]?\s*(?:[ivxlc]+\s*[:.]?\s*)?\d",
    re.IGNORECASE,
)
# Generic titles ("6 Lieder", "Sonata in D", "Lullaby") are only merged when MB-linked or catalogued
GENERIC_TITLE_RE = re.compile(
    r"^\W*(?:(?:\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"zwei|drei|vier|fünf|sechs|sieben|acht|neun|zehn|zwölf|deux|trois|quatre|cinq|six|sept|huit|douze)\s"
    r"|(?:sonata|sonatina|sonatine|lullaby|wiegenlied|berceuse|pastorale|siciliano|sicilienne|menuet|menuetto|"
    r"minuet|waltz|valse|walzer|prelude|prélude|präludium|fugue|fuge|toccata|fantasia|fantasie|fantaisie|"
    r"romance|romanze|lied|song|march|marche|marsch|nocturne|impromptu|rondo|variations|ave maria|polka|"
    r"mazurka|gavotte|gigue|sarabande|allemande|courante|scherzo|aria|canon|kanon|chorale?|trio|duet|duo|"
    r"quartet|quintet|suite|concerto|symphony|sinfonia|serenade|overture|étude|etude|élégie|elegy|"
    r"intermezzo|caprice|capriccio|humoresque|barcarolle|ballade|bagatelle|dance|tanz|danse|psalm|"
    r"magnificat|motet|mass|messe|missa|requiem|cantata|kantate|salve regina|te deum|stabat mater)\b"
    r"(?:\s+(?:in|en|in\s+the|for|für|pour)\b.*)?\W*$)",
    re.IGNORECASE,
)


# --- Helper Function ---
def normalize_name(name):
    """Lowercase and remove all non-alphanumeric characters for merging."""
    if not name:
        return ""
    return re.sub(r"[^a-z0-9]", "", name.lower())

FORBIDDEN_ARTIST_COMMENT = [
    'band', 'score composer', 'producer', 'songwriter', 'film', 'soundtrack', 'TV',
    'pop', 'rock', 'jazz', 'hip hop', 'rap', 'metal', 'punk', 'electronic', 'folk',
    'country', 'dj', 'dance', 'reggae', 'new age', 'fusion', 'crossover', 'blues',
    'r&b', 'soul', 'schlager'
]
# Extra terms for composer comments only. Checked against all kept composers: these only hit
# non-classical artists. They are not used for recording performers ('saxophonist', 'military' would
# drop classical soloists and bands). Do NOT add singer, arranger, guitarist, musician, musical,
# bandleader, lyricist or ragtime (they hit Dowland, Rutter, Tárrega, J. S. Bach, Lloyd Webber,
# Rosas, Theodorakis, Joplin).
FORBIDDEN_COMPOSER_COMMENT_EXTRA = [
    'light music', 'hymn', 'military', 'saxophonist', 'production music', 'remixer',
    'record producer', 'multi-instrumentalist', 'video game', 'game', 'anime', 'television',
    'entertainer',
]
# One PostgreSQL word-boundary regex (\m, \M), used with ~* in SQL. A single regex instead of
# ~* ANY(array): PostgreSQL caches only 32 compiled regexes, so a longer array recompiles them per row.
COMMENT_PATTERN = r"\m(?:" + "|".join(
    re.escape(x) for x in FORBIDDEN_ARTIST_COMMENT + FORBIDDEN_COMPOSER_COMMENT_EXTRA) + r")\M"
# The base terms as a Python word-boundary regex, for the recording-performer filter
FORBIDDEN_ARTIST_COMMENT_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(x) for x in FORBIDDEN_ARTIST_COMMENT) + r")\b", re.IGNORECASE
)

# --- SQL Queries ---
# Works kept by stage 3 although MusicBrainz marks them as a translation, orchestration or catch-all
# of another work in the output (the other entry goes to excluded_works in processing instead)
DUPLICATE_EXCEPTIONS = {
    12634144: "Verdi - Don Carlo (the Italian version is the one mostly performed and recorded)",
    12466632: "Albéniz - Rapsodia española (orch. Enescu): the piano original dies at the WSS floor",
    12483840: "Bach - Kantate BWV 18 umbrella (catch-all for 18.1/18.2, which are skipped)",
    12732952: "Bach - Kantate BWV 21 umbrella (catch-all for 21.1-21.3)",
    12747447: "Bach - Kantate BWV 58 umbrella (catch-all for 58.2)",
    6841833: "Bach - Musical Offering: Ricercar a 6 (orch. Webern), standard concert version",
    12561392: "Bizet - Carmen Suite no. 1 (Guiraud), based-on suite",
    12561393: "Bizet - Carmen Suite no. 2 (Guiraud), based-on suite",
    13588357: "Borodin - Petite Suite (orch. Glazunov)",
    12620844: "Brahms - Hungarian Dances 17-21 (orch. Dvořák)",
    12620843: "Brahms - Hungarian Dances (orch. Parlow)",
    12573551: "Brahms - Piano Quartet no. 1 (orch. Schoenberg)",
    7936334: "Debussy - Pour le piano: Sarabande (orch. Ravel)",
    13341025: "Donizetti - Il duca d'Alba (Le duc d'Albe has no recordings)",
    12661963: "Flotow - Martha: 'T'ho raggiunta' (translation partner has 0 recordings)",
    12735386: "Gluck - Alceste Wq. 44 (French version)",
    504191: "Grieg - Lyric Suite op. 54 (orch. Seidl/Grieg)",
    12696863: "Shostakovich - Chamber Symphony op. 110a (orch. Barshai)",
    12819073: "Tchaikovsky - Souvenir d'un lieu cher, op. 42 (orch. Glazunov): violin-and-orchestra version in the violin concerto tracklist",
}

GET_TOP_LEVEL_WORKS_SQL = r"""
WITH
-- Composers that bypass the comment filter and the genre veto (MusicBrainz artist GIDs)
composer_exceptions AS (
    SELECT * FROM (VALUES
        ('dae79976-8ee3-494b-b233-d22fd14d6f2d'::uuid, 'Robert Stolz (Viennese operetta; comment says "songwriter")'),
        ('d6f85c05-93a6-4c1a-bcd9-84d712bf0cff'::uuid, 'Remo Giazotto (Adagio in G minor, formerly attributed to Albinoni)')
    ) AS t(gid, comment)
),
-- 1. Get candidates via TAGS
tagged_candidates AS (
    SELECT artist AS id
    FROM musicbrainz.artist_tag
    WHERE tag IN (15, 670) -- classical, composer
      AND count > 0 -- ignore net-zero and down-voted tags
),
-- 2. Get candidates via COMMENT TEXT
comment_candidates AS (
    SELECT id
    FROM musicbrainz.artist
    WHERE comment ~* 'composer'
),
candidates AS (
    SELECT id FROM tagged_candidates
    UNION
    SELECT id FROM comment_candidates
    UNION
    SELECT a.id FROM musicbrainz.artist a JOIN composer_exceptions ce ON ce.gid = a.gid -- untagged allow-listed composers
),
-- Genre balance from positively voted artist tags:
-- nc = votes on non-classical genre tags, cl = votes on classical-family tags
tag_class AS (
    -- Classify each tag once (cheaper than matching the regexes on every artist_tag row)
    SELECT t.id,
        (t.name ~* '(jazz|bebop|\ybop\y|swing|big band|bossa nova|samba|choro|\ympb\y|blues|\yrock\y|rock and|\ypop\y|singer-songwriter|singer|songwriter|lyricist|parolier|chanson|chanteur|schlager|\yfolk\y|country|electronic|electronica|ambient|techno|\yhouse\y|trance|disco|hip hop|\yrap\y|r&b|\ysoul\y|funk|new age|easy listening|lounge|exotica|soundtrack|film score|film composer|film music|original score|video game|\yvgm\y|^game$|game music|television|\ytv\y|anime|filmi|bollywood|musical theatre|broadway|tin pan alley|cabaret|light music|library music|metal|punk|reggae|dance|fusion|indie|progressive)'
         AND t.name <> 'production music') AS is_nc,
        (t.name ~* '(classical|baroque|renaissance|medieval|\yopera\y|composer$|organist|romantic|symphon|concerto|chamber music|choral|sacred|lieder|minimalis|serialism|twelve-tone|impressionis|avant-garde$|contemporary$|^modern$|early music|polyphony|motet|madrigal|cantata|oratorio|harpsichord|ars nova|gregorian|ragtime|string quartet|art music|neue musik|zeitgenössische)'
         AND t.name !~* '(jazz|bebop|\ybop\y|swing|big band|bossa nova|samba|choro|\ympb\y|blues|\yrock\y|rock and|\ypop\y|singer|songwriter|electronic|ambient|soundtrack|film|video game|\yvgm\y|game|television|\ytv\y|anime|metal|punk|dance|fusion|indie|progressive|folk|new age)'
         AND t.name NOT IN ('composer', 'score composer', 'cinematic classical', 'classical crossover',
                            'neoclassical darkwave', 'neo-classical metal', 'neoclassical metal', 'neoclassical new age')) AS is_cl
    FROM musicbrainz.tag t
    WHERE t.id IN (SELECT tag FROM musicbrainz.artist_tag WHERE count > 0)
),
-- Genre balance from positively voted artist tags:
-- nc = votes on non-classical genre tags, cl = votes on classical-family tags
tag_balance AS (
    SELECT at.artist AS id,
        COALESCE(SUM(at.count) FILTER (WHERE tc.is_nc), 0) AS nc,
        COALESCE(SUM(at.count) FILTER (WHERE tc.is_cl), 0) AS cl
    FROM musicbrainz.artist_tag at
    JOIN tag_class tc ON tc.id = at.tag
    WHERE at.count > 0 AND (tc.is_nc OR tc.is_cl)
      AND at.artist IN (SELECT id FROM candidates)
    GROUP BY at.artist
),
-- Artists with an IMSLP or CPDL page: strong evidence of concert music
score_library AS (
    SELECT DISTINCT lau.entity0 AS id
    FROM musicbrainz.l_artist_url lau
    JOIN musicbrainz.url u ON u.id = lau.entity1
    WHERE lau.entity0 IN (SELECT id FROM candidates)
      -- prefix LIKEs use the url index; the regex keeps the match exact
      AND (u.url LIKE 'https://imslp.org/%%' OR u.url LIKE 'http://imslp.org/%%'
           OR u.url LIKE 'https://www.imslp.org/%%' OR u.url LIKE 'http://www.imslp.org/%%'
           OR u.url LIKE 'https://cpdl.org/%%' OR u.url LIKE 'http://cpdl.org/%%'
           OR u.url LIKE 'https://www.cpdl.org/%%' OR u.url LIKE 'http://www.cpdl.org/%%')
      AND u.url ~ '^https?://(www\.)?(imslp\.org|cpdl\.org)/'
),
-- 3. Combine them and apply Safety/Metadata Filters
classical_composers AS (
  SELECT
      a.id,
      a.gid,
      COALESCE(
        (SELECT sort_name
           FROM musicbrainz.artist_alias AS aa
          WHERE aa.artist = a.id
            AND aa.locale = 'en'
            AND aa.primary_for_locale = true
          ORDER BY CASE WHEN aa.type = 1 THEN 0 ELSE 1 END
          LIMIT 1),
        a.sort_name
      ) AS sort_name,
      a.begin_date_year,
      a.end_date_year,
      a.comment,
      CASE WHEN a.gender = 1 THEN 'male' WHEN a.gender = 2 THEN 'female' ELSE 'other' END AS gender_str,
      ar.name AS area_name,
      -- Strongly classical: no non-classical genre votes, or more classical than non-classical votes
      (COALESCE(tb.nc, 0) = 0 OR COALESCE(tb.cl, 0) > COALESCE(tb.nc, 0)) AS strongly_classical
    FROM musicbrainz.artist AS a
    JOIN candidates AS c ON a.id = c.id
    LEFT JOIN musicbrainz.area AS ar ON a.area = ar.id
    LEFT JOIN tag_balance AS tb ON tb.id = a.id
    WHERE
      a.begin_date_year IS NOT NULL
      AND a.sort_name ~ '^[A-Za-z]'
      AND a.type = 1 -- persons only
      AND (
        a.gid IN (SELECT gid FROM composer_exceptions)
        OR (
          -- Forbidden comment terms exclude the artist unless there is classical evidence
          -- (classical-family tag votes, "classical" in the comment, or an IMSLP/CPDL page)
          NOT (COALESCE(a.comment, '') ~* %(comment_pattern)s
               AND COALESCE(tb.cl, 0) = 0
               AND COALESCE(a.comment, '') !~* 'classical'
               AND a.id NOT IN (SELECT id FROM score_library))
          -- Genre veto: non-classical tag votes outweigh classical ones more than 2:1
          -- (strict: Rota sits exactly at 6 vs 3 and must stay)
          AND NOT (COALESCE(tb.nc, 0) >= 1
                   AND COALESCE(tb.nc, 0) > 2 * COALESCE(tb.cl, 0)
                   AND a.id NOT IN (SELECT id FROM score_library))
        )
      )
),
-- Composer candidates rejected by the comment filter or the genre veto (pop, jazz, film...).
-- A work they co-composed is a collaboration with a non-classical artist and is excluded.
rejected_composers AS (
    SELECT a.id
    FROM musicbrainz.artist AS a
    JOIN candidates AS c ON a.id = c.id
    WHERE a.begin_date_year IS NOT NULL
      AND a.sort_name ~ '^[A-Za-z]'
      AND a.id NOT IN (SELECT id FROM classical_composers)
),
rejected_composer_works AS (
    SELECT DISTINCT law.entity1 AS work_id
    FROM musicbrainz.l_artist_work AS law
    JOIN musicbrainz.link AS l ON law.link = l.id
    WHERE l.link_type = 168 AND l.attribute_count = 0
      AND law.entity0 IN (SELECT id FROM rejected_composers)
),
work_exceptions AS (
    SELECT * FROM (VALUES
        -- These works are technically arrangements, but keep them anyway
        (13112400, 'Albeniz - Asturias (guitar version)'),
        (8558675, 'Barber - Adagio for Strings'),
        (9641726, 'Fauré - Pavane'),
        (12611605, 'Glinka - The Lark'),
        (9268731, 'V Williams - The Lark Ascending'),
        (6370216, 'V. Williams - Fantasia on Greensleeves'),
        (687026, 'Mozart - 12 Variations on "Ah, vous dirai-je, Maman", K. 265 (arrangement link from the traditional tune)'),
        (14024731, 'Gounod - Marche funèbre d''une marionnette (own orchestration; the piano original has too few recordings)'),

        -- These are erroneously classified as arrangements and may be removed with the next MusicBrainz update
        (12426464, 'Mozart - Don Giovanni'),
        (14487371, 'Tchaikovsky - Piano Concerto No.1'),
        (10380841, 'Verdi - Nabucco'),

        -- Orchestrations that became the standard concert version (kept despite the orchestration rule)
        (12429550, 'Mussorgsky - Pictures at an Exhibition (orch. Ravel)'),
        (180425, 'Gershwin - Rhapsody in Blue (orch. Grofé)'),
        (11089165, 'Mussorgsky - Night on Bald Mountain (orch. Rimsky-Korsakov)'),
        (11218589, 'Albéniz - Iberia: Evocación (orch. Arbós)'),
        (11218592, 'Albéniz - Iberia: El puerto (orch. Arbós)'),
        (11218590, 'Albéniz - Iberia: El Corpus en Sevilla (orch. Arbós)'),
        (11218591, 'Albéniz - Iberia: Triana (orch. Arbós)'),
        (11218593, 'Albéniz - Iberia: El Albaicín (orch. Arbós)'),
        (11218594, 'Albéniz - Navarra (orch. Arbós)'),
        (12496565, 'Debussy - Petite Suite CD 71b (orch. Büsser)'),
        (12490332, 'Debussy - Printemps CD 68b (orch. Büsser)'),
        (12496566, 'Debussy - Ariettes oubliées CD 63b (orch. Caplet)'),
        (7936333, 'Debussy - Tarantelle styrienne CD 77b (orch. Ravel)'),
        (12484037, 'Debussy - La Boîte à joujoux CD 136b (orch. Caplet)'),
        (10678492, 'Debussy - Khamma (orch. Koechlin)'),
        (12327035, 'Debussy - Rhapsodie pour saxophone (orch. Roger-Ducasse)'),
        (12813664, 'Debussy - Children''s Corner (orch. Caplet)'),
        (12891391, 'Debussy - Six épigraphes antiques (orch. Ansermet)'),
        (1586318, 'Gershwin - Strike Up the Band: Overture (orch. Rose)'),
        (11969629, 'Gershwin - Porgy and Bess: A Symphonic Picture (Bennett)'),

        -- Arranger/transcriber credits that are part of the composer's own work
        (13934306, 'Forqueray - Suite no. 2 (arr. J.-B. Forqueray)'),
        (13184639, 'Forqueray - Cinquième suite (arr. J.-B. Forqueray)'),
        (13173774, 'Rameau - 6 Concerts transcrits en sextuor'),
        (12436734, 'Stravinsky - Divertimento (with Dushkin)'),

        -- Choral carol typed Song in MusicBrainz (post-1900 Song rule)
        (8805184, 'Poston - Jesus Christ the Apple Tree'),

        -- Standalone works whose only parent link can never reach the output
        (11838444, 'J. Strauss II - Annen-Polka, op. 117 (part of a "Polka Medley")'),
        (12548330, 'Stravinsky - Le Chant du rossignol (arrangement of a piano reduction with no composer)')
    ) AS t(id, comment)
),
-- Primary composer links to classical composers, one row per (work, composer).
-- When a composer has several links to a work (with different dates), pick one deterministically:
-- a plausible date range first, then a single date, then the latest end year and the widest range.
composer_links_base AS (
  SELECT DISTINCT ON (law.entity1, law.entity0)
    law.entity1 AS work_id,
    law.entity0 AS composer_id,
    law.link_order,
    law.id AS link_id,
    l.begin_date_year,
    l.end_date_year
  FROM musicbrainz.l_artist_work AS law
  JOIN musicbrainz.link AS l ON law.link = l.id
  WHERE l.link_type = 168 -- 'composer' relationship
    AND l.attribute_count = 0 -- Primary composer
    AND law.entity0 IN (SELECT id FROM classical_composers)
  ORDER BY law.entity1, law.entity0,
    CASE
      WHEN l.begin_date_year IS NOT NULL AND l.end_date_year IS NOT NULL
           AND l.end_date_year - l.begin_date_year BETWEEN 0 AND 40 THEN 0
      WHEN (l.begin_date_year IS NULL) <> (l.end_date_year IS NULL) THEN 1
      WHEN l.begin_date_year IS NOT NULL THEN 2 -- implausible range (MB typo or begin > end)
      ELSE 3
    END,
    l.end_date_year DESC NULLS LAST,
    l.end_date_year - l.begin_date_year DESC NULLS LAST,
    law.id
),
-- Works credited in MusicBrainz to [traditional] or another non-composer, listed under the arranger who made
-- the concert work (MB work id, MB artist GID)
composer_overrides AS (
    SELECT * FROM (VALUES
        (12579162, 'fb144a8f-99fc-4227-9ed1-5bbb54013484'::uuid, 'Canteloube - Chants d''Auvergne (MB: [traditional], arr. Canteloube)')
    ) AS t(work_id, composer_gid, comment)
),
composer_links AS (
  SELECT * FROM composer_links_base
  UNION ALL
  SELECT co.work_id, a.id, 0, 0, NULL::int, NULL::int
  FROM composer_overrides AS co JOIN musicbrainz.artist AS a ON a.gid = co.composer_gid
  WHERE a.id IN (SELECT id FROM classical_composers)
),
composer_work_counts AS (
  SELECT composer_id, COUNT(*) AS work_count FROM composer_links GROUP BY composer_id
),
eligible_works AS (
  -- Apply all work-level filters and pick the composer the work is listed under
  SELECT
    w.id AS work_id,
    -- Co-composed works go to the composer with the most works (Joplin over his co-authors),
    -- then the first credited one (link order, then the oldest link)
    (ARRAY_AGG(cc.id ORDER BY cwc.work_count DESC, cl.link_order, cl.link_id))[1] AS composer_id
  FROM
    musicbrainz.work AS w
    JOIN composer_links AS cl ON cl.work_id = w.id
    JOIN classical_composers AS cc ON cl.composer_id = cc.id
    JOIN composer_work_counts AS cwc ON cwc.composer_id = cc.id
  WHERE
    -- Subset runs (--composers): only works by the given composers
    (%(composer_gids)s::uuid[] IS NULL OR w.id IN (
        SELECT cl_s.work_id FROM composer_links AS cl_s
        JOIN classical_composers AS cc_s ON cc_s.id = cl_s.composer_id
        WHERE cc_s.gid = ANY(%(composer_gids)s::uuid[])))

    -- Work-level filters
    AND COALESCE(
      (SELECT wa.name 
       FROM musicbrainz.work_alias AS wa
       WHERE wa.work = w.id 
         AND wa.locale = 'en' 
         AND wa.primary_for_locale = true
       ORDER BY 
         CASE WHEN wa.type = 1 THEN 0 ELSE 1 END,
         wa.id
       LIMIT 1),
      w.name
    ) ~* '^[A-Za-zÀ-ÿŒ0-9"“„‘'']' -- Work name must start with letter, number, or quote
    AND COALESCE(w.type, 17) NOT IN(21, 22, 23, 25, 26, 28, 29) -- Zarzuela (19) and Étude (20) are kept
    AND w.name NOT LIKE '[%%'
    
    -- Exclusions
    AND NOT EXISTS (
      -- Parts (281) and arrangements (350) of another work are excluded
      SELECT 1 FROM musicbrainz.l_work_work lww 
      JOIN musicbrainz.link lww_link ON lww.link = lww_link.id
      JOIN musicbrainz.work AS parent ON parent.id = lww.entity0
      WHERE lww.entity1 = w.id 
        AND lww_link.link_type IN (281, 350) -- parts, arrangement
        -- Exceptions for errors in the MusicBrainz database (can be removed with next dump update)
        AND lww.entity0 != 13641795 -- "Fantasia"
        AND lww.entity0 != 13046429 -- "An American in Paris" (2015 musical)
        AND lww.entity0 != 13067200 -- "Crazy for You" (1992 musical) lists the Piano Concerto in F as a part
        AND lww.entity0 != 13892679 -- "Beethoven Op. 131"
        AND w.id NOT IN (SELECT id FROM work_exceptions)
        -- Arrangement links from a "catch-all for arrangements" work point the wrong way: the real work is entity1
        AND NOT (lww_link.link_type = 350 AND COALESCE(parent.comment, '') ~* 'catch.all for arrangements')
        -- A composer's own arrangement (arranger/orchestrator credit by one of its composers) of a
        -- whole work is kept (not of an excerpt: the parent must not itself be a part)
        AND NOT (
          lww_link.link_type = 350
          AND NOT EXISTS (
            SELECT 1 FROM musicbrainz.l_work_work AS gp
            JOIN musicbrainz.link AS gp_link ON gp.link = gp_link.id
            WHERE gp.entity1 = parent.id AND gp_link.link_type = 281)
          AND EXISTS (
            SELECT 1 FROM musicbrainz.l_artist_work AS law_self
            JOIN musicbrainz.link AS l_self ON law_self.link = l_self.id
            WHERE law_self.entity1 = w.id
              AND l_self.link_type IN (164, 293) -- orchestrator, arranger
              AND law_self.entity0 IN (
                SELECT law_sc.entity0 FROM musicbrainz.l_artist_work AS law_sc
                JOIN musicbrainz.link AS l_sc ON law_sc.link = l_sc.id
                WHERE law_sc.entity1 = w.id AND l_sc.link_type = 168))
        )
    )
    AND NOT EXISTS (
      -- Exclude works that have an arranger relationship
      SELECT 1 FROM musicbrainz.l_artist_work law_arr
      JOIN musicbrainz.link l_arr ON law_arr.link = l_arr.id
      WHERE law_arr.entity1 = w.id
        AND l_arr.link_type = 293  -- 'arranger' relationship
        -- Exclude when the arranger is NOT a classical composer and NOT in our allow-list
        AND law_arr.entity0 NOT IN (SELECT id FROM classical_composers)
        AND w.id NOT IN (SELECT id FROM work_exceptions)
    )
    AND NOT EXISTS (
      -- Exclude transcriptions: an instrument (282) or vocal (294) arranger who is not one of the work's composers
      SELECT 1 FROM musicbrainz.l_artist_work law_ia
      JOIN musicbrainz.link l_ia ON law_ia.link = l_ia.id
      WHERE law_ia.entity1 = w.id
        AND l_ia.link_type IN (282, 294) -- instrument arranger, vocal arranger
        AND law_ia.entity0 NOT IN (
          SELECT law_c.entity0 FROM musicbrainz.l_artist_work law_c
          JOIN musicbrainz.link l_c ON law_c.link = l_c.id
          WHERE law_c.entity1 = w.id AND l_c.link_type = 168)
        AND w.id NOT IN (SELECT id FROM work_exceptions)
    )
  GROUP BY w.id
  -- Co-composed works only when all classical co-composers were alive at the same time (rejects later
  -- harmonisations and arrangements credited as co-composition, e.g. Bach/Gounod) and all are strongly
  -- classical (rejects film-score team credits)
  HAVING (COUNT(*) = 1
      OR (MAX(cc.begin_date_year) <= MIN(COALESCE(cc.end_date_year, 9999)) AND BOOL_AND(cc.strongly_classical)))
    -- Adaptation guard: pop/schlager versions of classical themes credit a lyricist, writer or
    -- co-composer born after the classical composer died (and in 1880 or later).
    -- Writer/composer credits by classical composers and "additional" composer credits
    -- (completions) are exempt; composers still alive are skipped.
    -- Checked for every classical composer of the work (in HAVING, not WHERE: a hit for one co-composer
    -- must drop the whole work, not leave it listed under the other one).
    AND NOT BOOL_OR(EXISTS (
      SELECT 1 FROM musicbrainz.l_artist_work law_ad
      JOIN musicbrainz.link l_ad ON law_ad.link = l_ad.id
      JOIN musicbrainz.artist a_ad ON a_ad.id = law_ad.entity0
      WHERE law_ad.entity1 = w.id
        AND a_ad.id <> cc.id
        AND l_ad.link_type IN (165, 167, 168) -- lyricist, writer, composer
        AND cc.end_date_year IS NOT NULL
        AND a_ad.begin_date_year >= GREATEST(cc.end_date_year, 1880)
        AND (l_ad.link_type = 165
             OR (l_ad.link_type = 167 AND a_ad.id NOT IN (SELECT id FROM classical_composers))
             OR (l_ad.link_type = 168 AND l_ad.attribute_count = 0
                 AND a_ad.id NOT IN (SELECT id FROM classical_composers)))
    ))
),
allowed_tags AS (
  SELECT id FROM musicbrainz.tag
  WHERE name IN (
    'ballet', 'baroque', 'baroque era', 'bbc proms', 'cantata', 'catalog:primary', 
    'contemporary classical', 'minimalism', 'minimalist',
    'chamber music', 'choir', 'choral', 'choral music', 'choral partitia', 
    'choral symphony', 'choralbearbeitung', 'chorale partita', 'chorale prelude', 
    'chorale variations', 'church cantata', 'classical', 'classical music', 
    'classical period', 'concerto', 'concerto grosso', 'divertimento', 'french opera', 
    'fugue', 'incidental music', 'keyboard', 'opera', 'opéra comique', 'operatta', 
    'operetta', 'orchestral', 'organ', 'piano', 'piano 4 hands', 'piano concerto', 
    'piano solo', 'piano sonata', 'piano suite', 'piano trio', 'piano variations', 
    'ragtime', 'renaissance', 'requiem', 'romantic', 'romantic classical', 'score', 'singspiel', 
    'sixth-tone', 'solo', 'solo collection', 'solo harpsichord', 'solo keyboard', 
    'solo organ', 'sonata', 'song cycle', 'suite', 'symphony', 'theme and variations', 
    'twelve-tone', 'two pianos', 'violin', 'violin concerto', 'vocal', 'vocal music', 
    'waltz', 'western classical', 'work', 'young classicism',
    -- forms and genres
    'madrigal', 'polonaise', 'mazurka', 'nocturne', 'motet', 'mass', 'lied', 'chanson',
    'polka', 'carol', 'christmas', 'instrumental'
  )
)
SELECT
  c.id AS composer_id, 
  c.gid AS composer_gid, 
  c.sort_name AS composer_sort_name,
  c.begin_date_year AS composer_birth_year, 
  c.end_date_year AS composer_death_year,
  c.gender_str AS composer_gender,
  c.area_name AS composer_country,
  w.id AS work_id, 
  w.gid AS work_gid, 
  w.name AS mb_work_name,
  COALESCE(
    (SELECT wa.name 
     FROM musicbrainz.work_alias AS wa
     WHERE wa.work = w.id 
       AND wa.locale = 'en' 
       AND wa.primary_for_locale = true
     ORDER BY 
       CASE WHEN wa.type = 1 THEN 0 ELSE 1 END,
       wa.id
     LIMIT 1),
    w.name
  ) AS work_name,
  w.type AS work_type, 
  cl.begin_date_year AS work_begin_year, 
  cl.end_date_year AS work_end_year,
  (SELECT STRING_AGG(DISTINCT t.name, ',' ORDER BY t.name)
     FROM musicbrainz.work_tag AS wt JOIN musicbrainz.tag AS t ON wt.tag = t.id
    WHERE wt.work = w.id) AS tag_names,
  (SELECT STRING_AGG(DISTINCT arr.sort_name, '; ' ORDER BY arr.sort_name)
     FROM musicbrainz.l_artist_work AS law_arr
     JOIN musicbrainz.link AS l_arr ON law_arr.link = l_arr.id
     JOIN musicbrainz.artist AS arr ON law_arr.entity0 = arr.id
    WHERE law_arr.entity1 = w.id AND l_arr.link_type = 293 -- 'arranger' relationship
      AND arr.id != c.id) AS arrangers,
  (SELECT STRING_AGG(DISTINCT orc.sort_name, '; ' ORDER BY orc.sort_name)
     FROM musicbrainz.l_artist_work AS law_orc
     JOIN musicbrainz.link AS l_orc ON law_orc.link = l_orc.id
     JOIN musicbrainz.artist AS orc ON law_orc.entity0 = orc.id
    WHERE law_orc.entity1 = w.id AND l_orc.link_type = 164 -- 'orchestrator' relationship
      AND orc.id != c.id) AS orchestrators,
  -- Works this one is a translated version of (241 'other version' + 'translated')
  ARRAY(
    SELECT lww.entity0 FROM musicbrainz.l_work_work AS lww
    JOIN musicbrainz.link AS l_tr ON lww.link = l_tr.id
    JOIN musicbrainz.link_attribute AS la_tr ON la_tr.link = l_tr.id
    WHERE lww.entity1 = w.id AND l_tr.link_type = 241 AND la_tr.attribute_type = 517 -- translated
  ) AS translation_of,
  -- Works this one is a third-party orchestration/arrangement of: entity1 of an orchestration (316),
  -- arrangement (350), based on (314) or other version (241) link, with an orchestrator or arranger
  -- credit by someone who is not one of its composers
  ARRAY(
    SELECT lww.entity0 FROM musicbrainz.l_work_work AS lww
    JOIN musicbrainz.link AS l_or ON lww.link = l_or.id
    WHERE lww.entity1 = w.id AND l_or.link_type IN (316, 350, 314, 241)
      AND w.id NOT IN (SELECT id FROM work_exceptions)
      AND EXISTS (
        SELECT 1 FROM musicbrainz.l_artist_work AS law_o
        JOIN musicbrainz.link AS l_o ON law_o.link = l_o.id
        WHERE law_o.entity1 = w.id AND l_o.link_type IN (164, 293)
          AND law_o.entity0 NOT IN (
            SELECT law_c.entity0 FROM musicbrainz.l_artist_work law_c
            JOIN musicbrainz.link l_c ON law_c.link = l_c.id
            WHERE law_c.entity1 = w.id AND l_c.link_type = 168))
  ) AS orchestration_of,
  -- For a MusicBrainz "catch-all" work (for arrangements, unknown versions, ...): the real works it
  -- stands for (same name and composer, or linked to it other than as a part)
  CASE WHEN COALESCE(w.comment, '') ~* 'catch.all'
            AND w.id NOT IN (SELECT id FROM work_exceptions) THEN
    ARRAY(
      SELECT w2.id FROM musicbrainz.l_artist_work AS law2
      JOIN musicbrainz.link AS l2 ON law2.link = l2.id
      JOIN musicbrainz.work AS w2 ON w2.id = law2.entity1
      WHERE law2.entity0 = c.id AND l2.link_type = 168
        AND w2.id <> w.id AND lower(w2.name) = lower(w.name)
        AND COALESCE(w2.comment, '') !~* 'catch.all'
      UNION
      SELECT CASE WHEN lww.entity0 = w.id THEN lww.entity1 ELSE lww.entity0 END
      FROM musicbrainz.l_work_work AS lww
      JOIN musicbrainz.link AS l_ca ON lww.link = l_ca.id
      WHERE (lww.entity0 = w.id OR lww.entity1 = w.id) AND l_ca.link_type <> 281
    )
  END AS catch_all_of,
  -- Works directly linked as versions (for same-name grouping)
  ARRAY(
    SELECT CASE WHEN lww.entity0 = w.id THEN lww.entity1 ELSE lww.entity0 END
    FROM musicbrainz.l_work_work AS lww
    JOIN musicbrainz.link AS l_v ON lww.link = l_v.id
    WHERE (lww.entity0 = w.id OR lww.entity1 = w.id) AND l_v.link_type IN (241, 314, 315, 316, 350, 1284)
  ) AS linked_works
FROM
  eligible_works AS ew
  JOIN musicbrainz.work AS w ON ew.work_id = w.id
  JOIN composer_links AS cl ON cl.work_id = w.id AND cl.composer_id = ew.composer_id
  JOIN classical_composers AS c ON cl.composer_id = c.id
WHERE
  -- Exclude works co-composed with a rejected (non-classical) composer
  w.id NOT IN (SELECT work_id FROM rejected_composer_works)
  -- Composer-specific filters
  AND (
    -- Include if not a song (type 17), or if a song but composer died before 1900,
    -- or if the composer has classical evidence (an IMSLP/CPDL page, or classical genre tags that
    -- no other genre outweighs: Duparc, Debussy, Tavener; pop adaptations are left to the
    -- adaptation guard and curation),
    -- or if the "song" is instrumental: no lyricist/librettist linked and language "no linguistic
    -- content" by a composer born before 1900 (pieces typed Song by mistake, e.g. Joplin's piano rag
    -- Euphonic Sounds; later "songs" without words are mostly pop instrumentals)
    w.type IS DISTINCT FROM 17 OR c.end_date_year < 1900
    OR c.id IN (SELECT id FROM score_library)
    OR (c.strongly_classical AND c.id IN (SELECT id FROM tag_balance WHERE cl > 0))
    OR w.id IN (SELECT id FROM work_exceptions)
    OR (
      c.begin_date_year < 1900
      AND NOT EXISTS (
        SELECT 1 FROM musicbrainz.l_artist_work AS law_ly
        JOIN musicbrainz.link AS l_ly ON law_ly.link = l_ly.id
        WHERE law_ly.entity1 = w.id AND l_ly.link_type IN (165, 169)) -- lyricist, librettist
      AND EXISTS (
        SELECT 1 FROM musicbrainz.work_language AS wl
        JOIN musicbrainz.language AS lang ON wl.language = lang.id
        WHERE wl.work = w.id AND lang.iso_code_3 = 'zxx') -- no linguistic content
    )
  )
  -- Tag filter: either no tags OR at least one allowed tag.
  -- For a strongly classical composer, a single stray vote on another tag does not veto the work.
  AND (
    NOT EXISTS (
      SELECT 1 FROM musicbrainz.work_tag wt3
      WHERE wt3.work = w.id
        AND (wt3.count >= 2 OR NOT c.strongly_classical)
    )
    OR EXISTS (
      SELECT 1 FROM musicbrainz.work_tag wt2
      JOIN allowed_tags at ON wt2.tag = at.id
      WHERE wt2.work = w.id
    )
  )
ORDER BY c.sort_name, work_name, w.id; -- w.id: same-name duplicates with equal counts resolve the same way every run
"""

# SQL to get recordings for a given work ID, one row per recording
# Advanced checks to filter out non-classical covers etc.
GET_RECORDINGS_FOR_WORK_SQL = r"""
-- This CTE recursively finds all link_type IDs that are descendants of
-- the main 'artist-recording' relationship type (ID 122). This ensures
-- we only consider valid artist relationships (e.g., performer, instrument, vocals)
-- and exclude other types of relationships a recording might have.
WITH RECURSIVE artist_link_types AS (
    -- Anchor member: The root 'artist-recording' link type ID
    SELECT id
    FROM musicbrainz.link_type
    WHERE id = 122

    UNION ALL

    -- Recursive member: Find all child link types
    SELECT lt.id
    FROM musicbrainz.link_type AS lt
    JOIN artist_link_types AS alt ON lt.parent = alt.id
),
-- One row per recording linked to the work. A recording counts as partial only when
-- every one of its links to this work is partial.
work_recordings AS (
    SELECT lrw.entity0 AS recording_id,
           BOOL_AND(EXISTS (
               SELECT 1 FROM musicbrainz.link_attribute AS la_p
               WHERE la_p.link = lrw.link AND la_p.attribute_type = 579 -- partial
           )) AS is_partial,
           STRING_AGG(DISTINCT at.name, ', ') AS attributes
    FROM musicbrainz.l_recording_work AS lrw
    -- Get link attributes (e.g., "partial", "medley" recordings)
    LEFT JOIN musicbrainz.link_attribute AS la ON lrw.link = la.link
    LEFT JOIN musicbrainz.link_attribute_type AS at ON la.attribute_type = at.id
    WHERE lrw.entity1 = %(work_id)s
    GROUP BY lrw.entity0
)
SELECT r.gid AS recording_gid, 
       r.name AS recording_name, 
       isrc_deezer.isrc,
       (SELECT STRING_AGG(DISTINCT label.name, ', ')
          FROM musicbrainz.l_label_recording AS llr
          JOIN musicbrainz.label AS label ON llr.entity0 = label.id
         WHERE llr.entity1 = r.id) AS recording_labels, 
       -- Primary: Deezer ID from direct recording-URL link
       -- Fallback: Deezer ID via ISRC lookup
       COALESCE(deezer_url.deezer_url_id, isrc_deezer.track_id) AS deezer_id,
       wr.attributes,
       wr.is_partial,
       artists.artist_name,
       artists.artist_comment,
       artists.artist_credit_name,
       COALESCE(artists.classical_performer, false) AS classical_performer
FROM work_recordings AS wr
JOIN musicbrainz.recording AS r ON r.id = wr.recording_id
-- ISRC of the recording, preferring one with a Deezer track (deterministic pick)
LEFT JOIN LATERAL (
    SELECT i.isrc, d.track_id
    FROM musicbrainz.isrc AS i
    LEFT JOIN musicbrainz.deezer AS d ON i.isrc = d.isrc
    WHERE i.recording = r.id
    ORDER BY d.track_id IS NULL, i.isrc, d.track_id
    LIMIT 1
) isrc_deezer ON true
-- Get Deezer track ID via direct URL link (primary source)
LEFT JOIN LATERAL (
    SELECT (regexp_match(u.url, 'https://www.deezer.com/track/(\d+)'))[1]::bigint AS deezer_url_id
    FROM musicbrainz.l_recording_url lru
    JOIN musicbrainz.url u ON lru.entity1 = u.id
    WHERE lru.entity0 = r.id
      AND u.url LIKE 'https://www.deezer.com/track/%%'
    ORDER BY lru.id
    LIMIT 1
) deezer_url ON true
-- Get artists from two sources:
-- 1. Artists from the recording's artist credit
-- 2. Artists linked via l_artist_recording relation (performer link types only)
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT artist.name, '; ') AS artist_name,
           STRING_AGG(DISTINCT artist.comment, '; ') AS artist_comment,
           STRING_AGG(DISTINCT ra.credit_name, '; ') AS artist_credit_name,
           -- Choirs, orchestras and classical-tagged performers (credited or linked: ensembles typed
           -- Group, e.g. L'Archibudelli, are recognised through their classical-tagged members)
           BOOL_OR(artist.type IN (5, 6) OR EXISTS (
               SELECT 1 FROM musicbrainz.artist_tag AS atg
               WHERE atg.artist = artist.id AND atg.tag = 15 AND atg.count > 0 -- classical
           )) AS classical_performer
    FROM (
        SELECT acn.artist, acn.name AS credit_name
        FROM musicbrainz.artist_credit_name AS acn
        WHERE acn.artist_credit = r.artist_credit
        UNION ALL
        SELECT lar.entity0, NULL
        FROM musicbrainz.l_artist_recording AS lar
        JOIN musicbrainz.link AS l_ar ON lar.link = l_ar.id
        WHERE lar.entity1 = r.id AND l_ar.link_type IN (SELECT id FROM artist_link_types)
    ) AS ra
    JOIN musicbrainz.artist AS artist ON artist.id = ra.artist
) artists ON true
ORDER BY r.name, r.gid;
"""

GET_SUBWORKS_FOR_WORK_SQL = """
SELECT * FROM (
  SELECT DISTINCT ON (lww.link_order, child_work.id, work_name)
    lww.link_order,
    child_work.id AS work_id,
    child_work.gid AS work_gid,
    COALESCE(
      (SELECT wa.name
       FROM musicbrainz.work_alias AS wa
       WHERE wa.work = child_work.id 
         AND wa.locale = 'en' 
         AND wa.primary_for_locale = true
       ORDER BY 
         CASE WHEN wa.type = 1 THEN 0 ELSE 1 END,
         wa.id
       LIMIT 1),
      child_work.name
    ) AS work_name,
    child_work.type AS work_type,
    -- Composition dates live on the composer relationship (link_type 168),
    -- not on the parent-child "parts" relationship.
    composer_link.begin_date_year AS work_begin_year,
    composer_link.end_date_year AS work_end_year
  FROM musicbrainz.l_work_work AS lww
  JOIN musicbrainz.link AS l ON lww.link = l.id
  JOIN musicbrainz.work AS child_work ON lww.entity1 = child_work.id
  LEFT JOIN musicbrainz.l_artist_work AS law
    JOIN musicbrainz.link AS composer_link
      ON law.link = composer_link.id AND composer_link.link_type = 168
    ON child_work.id = law.entity1
  WHERE lww.entity0 = %(work_id)s AND l.link_type = 281
  -- Several composer links: pick the dates deterministically (same ranking as the top-level query)
  ORDER BY lww.link_order, child_work.id, work_name,
    CASE
      WHEN composer_link.begin_date_year IS NOT NULL AND composer_link.end_date_year IS NOT NULL
           AND composer_link.end_date_year - composer_link.begin_date_year BETWEEN 0 AND 40 THEN 0
      WHEN (composer_link.begin_date_year IS NULL) <> (composer_link.end_date_year IS NULL) THEN 1
      WHEN composer_link.begin_date_year IS NOT NULL THEN 2
      ELSE 3
    END,
    composer_link.end_date_year DESC NULLS LAST,
    composer_link.end_date_year - composer_link.begin_date_year DESC NULLS LAST,
    law.id
) AS subworks
ORDER BY link_order, work_name, work_id;
"""

# Version families (241 'other version' without 'translated', 315 'revision of', 1284 'adaptation'),
# followed in both directions for up to 3 hops, also through works that are not in the output.
# Each work's family key is the smallest work id it reaches; processing decides which members merge.
GET_VERSION_FAMILIES_SQL = """
WITH RECURSIVE version_links AS (
    SELECT lww.entity0 AS a, lww.entity1 AS b
    FROM musicbrainz.l_work_work AS lww
    JOIN musicbrainz.link AS l ON lww.link = l.id
    WHERE l.link_type IN (241, 315, 1284)
      AND NOT EXISTS (
        SELECT 1 FROM musicbrainz.link_attribute AS la
        WHERE la.link = l.id AND la.attribute_type = 517) -- translated (handled as a duplicate)
),
reach (seed, node, depth) AS (
    SELECT id, id, 0 FROM unnest(%(work_ids)s::int[]) AS id
    UNION
    SELECT r.seed, e.other, r.depth + 1
    FROM reach AS r
    JOIN (
        SELECT a AS node, b AS other FROM version_links
        UNION ALL
        SELECT b, a FROM version_links
    ) AS e ON e.node = r.node
    WHERE r.depth < 3
)
SELECT seed AS work_id, MIN(node) AS version_family, COUNT(DISTINCT node) AS family_size
FROM reach
GROUP BY seed;
"""

def new_tree_info(include_partial=False):
    """State shared by one traversal of a work tree.

    ids: every work id visited (used to check whether a work reaches the output)
    include_partial: also use recordings linked only as 'partial'
    partial_deezer: number of skipped partial recordings that have a Deezer ID
    """
    return {"ids": set(), "include_partial": include_partial, "partial_deezer": 0}


def get_work_details_recursive(cursor, work_id, work_gid, work_name, label_counter, tree_info=None):
    # Returns: subworks, recordings, total_recordings, descendant_types, descendant_begin_years, descendant_end_years
    if tree_info is None:
        tree_info = new_tree_info()
    tree_info["ids"].add(work_id)
    log.debug("PROCESSING WORK | %s | %s", work_gid, work_name)
    cursor.execute(GET_RECORDINGS_FOR_WORK_SQL, {"work_id": work_id})
    recordings_data = cursor.fetchall()
    recordings = []
    deezer_count = 0
    for rec in recordings_data:
        deezer_id = rec.get("deezer_id")

        # Partial recordings (only an excerpt of the work) are used only as a fallback
        if rec["is_partial"] and not tree_info["include_partial"]:
            if deezer_id is not None:
                tree_info["partial_deezer"] += 1
            continue

        if deezer_id is not None:
            artist_comment = rec.get("artist_comment") or ""
            artist_credit = rec.get("artist_credit_name") or ""
            attrs = rec.get("attributes") or ""
            attr_list = [a.strip().lower() for a in attrs.split(",") if a and a.strip()]
            
            dropped_reason = None

            # Exclude recordings where the artist comment contains forbidden terms (whole words only:
            # 'band' must not hit "bandoneón", 'rap' must not hit "vibraphonist")
            if FORBIDDEN_ARTIST_COMMENT_RE.search(artist_comment):
                dropped_reason = f"forbidden artist comment: '{artist_comment}'"
            # Exclude recordings where the artist credit name does not contain a space, most often a band name.
            # Choirs, orchestras and classical-tagged performers are exempt (e.g. Chanticleer).
            elif ' ' not in artist_credit and not rec["classical_performer"]:
                dropped_reason = f"no space in artist credit: '{artist_credit}'"
            # The SQL returns an `attributes` column which is a comma-separated string 
            # (e.g. 'live, partial'). When any of the excluded attributes are present, exclude
            elif any(a in ("medley", "cover", "karaoke") for a in attr_list):
                dropped_reason = f"forbidden attribute: '{attrs}'"

            if dropped_reason:
                log.debug("RECORDING DEEZER ID DROPPED (%s) | rec: %s | deezer: %s | work: %s (%s)", dropped_reason, rec["recording_gid"], deezer_id, work_gid, work_name)
                deezer_id = None
            else:
                deezer_count += 1

        recordings.append(
            {
                "gid": rec["recording_gid"],
                "name": rec["recording_name"],
                "isrc": rec["isrc"],
                "label": rec["recording_labels"],
                "deezerId": deezer_id
            }
        )

    log.debug("RECORDINGS FOUND | %d total, %d with Deezer IDs | work: %s (%s)", len(recordings), deezer_count, work_gid, work_name)

    # if not a single recording has a deezerId, skip this work
    if recordings and all(rec["deezerId"] is None for rec in recordings):
        log.debug("WORK/PART RECORDINGS CLEARED (all %d recs lack Deezer IDs) | %s (%s)", len(recordings), work_gid, work_name)
        recordings = []

    for rec in recordings:
        if rec["label"]:
            label_counter.update([rec["label"]])

    total_recordings_in_tree = len(recordings)
    all_descendant_types = []
    all_descendant_begin_years = []
    all_descendant_end_years = []

    cursor.execute(GET_SUBWORKS_FOR_WORK_SQL, {"work_id": work_id})
    subworks_data = cursor.fetchall()

    if subworks_data:
        log.debug("SUBWORKS FOUND | %d subworks for work: %s (%s) | %s",
                  len(subworks_data), work_gid, work_name,
                  ", ".join(f"{sw['work_gid']} ({sw['work_name']})" for sw in subworks_data))
    else:
        log.debug("NO SUBWORKS | work: %s (%s)", work_gid, work_name)

    grouped_subworks = defaultdict(list)
    for sw in subworks_data:
        grouped_subworks[normalize_name(sw["work_name"])].append(sw)

    valid_subworks = []
    for normalized_name, duplicates in grouped_subworks.items():
        winner_row = duplicates[0]
        # Recursively find the winner if there are duplicates
        if len(duplicates) > 1:
            log.debug("SUBWORK DUPLICATES RESOLVED | %s | selected 1 out of %d", normalized_name, len(duplicates))
            best_subwork_details = None
            max_recs = -1
            for subwork_row in duplicates:
                sub, recs, count, types, byears, eyears = get_work_details_recursive(
                    cursor, subwork_row["work_id"], subwork_row["work_gid"], subwork_row["work_name"], label_counter, tree_info
                )
                if count > max_recs:
                    max_recs = count
                    winner_row = subwork_row
                    best_subwork_details = (sub, recs, count, types, byears, eyears)
            (
                child_subworks,
                child_recordings,
                child_rec_count,
                child_descendant_types,
                child_descendant_begin_years,
                child_descendant_end_years,
            ) = best_subwork_details
        else:
            (
                child_subworks,
                child_recordings,
                child_rec_count,
                child_descendant_types,
                child_descendant_begin_years,
                child_descendant_end_years,
            ) = get_work_details_recursive(cursor, winner_row["work_id"], winner_row["work_gid"], winner_row["work_name"], label_counter, tree_info)

        # Add the winner's direct type to the list
        if winner_row["work_type"]:
            all_descendant_types.append(winner_row["work_type"])
        # Add all types from its children
        all_descendant_types.extend(child_descendant_types)

        # Collect composition dates from descendants
        if winner_row["work_begin_year"] is not None:
            all_descendant_begin_years.append(winner_row["work_begin_year"])
        if winner_row["work_end_year"] is not None:
            all_descendant_end_years.append(winner_row["work_end_year"])
        all_descendant_begin_years.extend(child_descendant_begin_years)
        all_descendant_end_years.extend(child_descendant_end_years)

        if child_rec_count > 0:
            total_recordings_in_tree += child_rec_count
            valid_subworks.append(
                {
                    "gid": winner_row["work_gid"],
                    "name": winner_row["work_name"],
                    "begin_year": winner_row["work_begin_year"],
                    "end_year": winner_row["work_end_year"],
                    "recordings": child_recordings,
                    "subworks": child_subworks,
                }
            )
            log.debug("SUBWORK KEPT | %s (%s) | %d recordings in subtree | parent: %s (%s)",
                      winner_row["work_gid"], winner_row["work_name"], child_rec_count, work_gid, work_name)
        else:
            log.debug("SUBWORK SKIPPED (0 recordings in subtree) | %s (%s) | parent: %s (%s)",
                      winner_row["work_gid"], winner_row["work_name"], work_gid, work_name)

    log.debug("WORK RESULT | %s (%s) | %d own recordings, %d subworks kept, %d total in tree",
              work_gid, work_name, len(recordings), len(valid_subworks), total_recordings_in_tree)
    return valid_subworks, recordings, total_recordings_in_tree, all_descendant_types, all_descendant_begin_years, all_descendant_end_years


def get_top_level_work_details(cursor, work_row, label_counter):
    """Processes one top-level work tree.

    Falls back to partial recordings when the tree would otherwise be dropped (<= 1 recordings) and
    partial recordings with Deezer IDs exist, e.g. a one-movement concerto recorded as section tracks.
    Returns the get_work_details_recursive tuple and the set of work ids in the tree.
    """
    tree_info = new_tree_info()
    labels = Counter()
    details = get_work_details_recursive(
        cursor, work_row["work_id"], work_row["work_gid"], work_row["work_name"], labels, tree_info
    )
    if details[2] <= 1 and tree_info["partial_deezer"] >= MIN_PARTIAL_FALLBACK_RECORDINGS:
        log.info("PARTIAL RECORDINGS FALLBACK | %s | %s | %d partial recordings with Deezer IDs",
                 work_row["work_gid"], work_row["work_name"], tree_info["partial_deezer"])
        tree_info = new_tree_info(include_partial=True)
        labels = Counter()
        details = get_work_details_recursive(
            cursor, work_row["work_id"], work_row["work_gid"], work_row["work_name"], labels, tree_info
        )
    label_counter.update(labels)
    return details, tree_info["ids"]


def print_statistics(final_data, stats):
    print("\n" + "=" * 80)
    print(" " * 30 + "FINAL DATA STATISTICS")
    print("=" * 80)

    total_top_level_works = sum(len(c["works"]) for c in final_data)

    print("\n--- Overall Summary ---")
    print(f"{'Total Composers Found:':<35} {len(final_data)}")
    print(f"{'Total Top-Level Works Found:':<35} {total_top_level_works}")
    print(f"{'Total Recordings Found:':<35} {stats['total_recordings']}")

    print("\n--- Top 200 Composers by Number of Works ---")
    top_composers = sorted(final_data, key=lambda c: len(c["works"]), reverse=True)[
        :200
    ]
    for i, composer in enumerate(top_composers):
        print(f"{i+1:3}. {composer['name']:<40} ({len(composer['works'])} works)")

    print("\n--- Top 20 Works by Total Recordings (incl. sub-works) ---")
    top_works = sorted(
        stats["works_by_recording_count"], key=lambda x: x[2], reverse=True
    )[:20]
    for i, (work_name, composer_name, count) in enumerate(top_works):
        print(f"{i+1:2}. {count:<5} recordings - {work_name} ({composer_name})")

    print("\n--- Composer Distribution by Century of Birth ---")
    century_counts = defaultdict(int)
    for composer in final_data:
        if composer["birth_year"]:
            century = composer["birth_year"] // 100 + 1
            century_counts[century] += 1
    for century in sorted(century_counts.keys()):
        print(f"{century}th Century: {century_counts[century]} composers")

    print("\n--- Work Type Distribution ---")
    work_type_counts = sorted(
        stats["work_type_counts"].items(), key=lambda x: x[1], reverse=True
    )
    for work_type, count in work_type_counts:
        print(f"{work_type:<20} : {count} works")

    print("\n--- Average Recordings per Work Type ---")
    avg_rec_per_type = []
    for work_type, total_recs in stats["work_type_recording_sum"].items():
        work_count = stats["work_type_counts"][work_type]
        avg = total_recs / work_count if work_count else 0
        avg_rec_per_type.append((work_type, avg, work_count))
    avg_rec_per_type.sort(key=lambda x: x[1], reverse=True)
    for work_type, avg, count in avg_rec_per_type:
        print(f"{work_type:<20}: {avg:6.2f} avg recordings (from {count} works)")

    print("\n--- Top 20 Labels by Recording Count ---")
    for i, (label, count) in enumerate(stats["label_counter"].most_common(20)):
        print(f"{i+1:2}. {label:<40} ({count} recordings)")

    print("\n--- Distribution of Recordings per Top-Level Work ---")
    buckets = [
        (1, 1),
        (2, 5),
        (6, 10),
        (11, 25),
        (26, 50),
        (51, 100),
        (101, 250),
        (251, float("inf")),
    ]
    bucket_counts = defaultdict(int)
    for count in stats["recordings_per_work_dist"]:
        for lower, upper in buckets:
            if lower <= count <= upper:
                bucket_counts[(lower, upper)] += 1
                break
    for lower, upper in buckets:
        label = f"{lower}-{upper if upper != float('inf') else 'inf'}"
        count = bucket_counts.get((lower, upper), 0)
        print(f"Works with {label:<12} recordings: {count}")
    print("\n" + "=" * 80 + "\n")


# Every alias of the given artists or works. Order: localized aliases by locale, then those without one;
# within a locale the primary alias first, then typed aliases before untyped, "Artist name"/"Work name" (type 1) first.
GET_ALIASES_SQL = """
SELECT e.gid::text, e.name AS mb_name, a.name, a.locale, t.name AS type, a.primary_for_locale
FROM musicbrainz.{entity} AS e
LEFT JOIN musicbrainz.{entity}_alias AS a ON a.{entity} = e.id
LEFT JOIN musicbrainz.{entity}_alias_type AS t ON t.id = a.type
WHERE e.gid = ANY(%s::uuid[])
ORDER BY e.gid, a.locale IS NULL, a.locale, a.primary_for_locale DESC, a.type IS NULL, a.type = 1 DESC, a.id
"""


def attach_names(cursor, final_data):
    """Adds the MusicBrainz name, localized names and all aliases to every composer and work (with subworks).

    mb_name: the entity's own MusicBrainz name. names: locale (as ja-JP, not ja_JP) -> its preferred alias (primary first).
    aliases: every alias as {name, locale, type, primary}.
    """
    works = []

    def collect(work_list):
        for w in work_list:
            works.append(w)
            collect(w["subworks"])

    for c in final_data:
        collect(c["works"])

    for entity, items in (("artist", final_data), ("work", works)):
        found = {}
        cursor.execute(GET_ALIASES_SQL.format(entity=entity), (sorted({i["gid"] for i in items}),))
        for gid, mb_name, name, locale, alias_type, primary in cursor.fetchall():
            locale = locale.replace("_", "-") if locale else locale  # BCP 47 style: ja_JP -> ja-JP
            entry = found.setdefault(gid, {"mb_name": mb_name, "names": {}, "aliases": []})
            alias_key = (name, locale, alias_type, primary)
            if name is None or alias_key in entry.setdefault("seen", set()):
                continue
            entry["seen"].add(alias_key)
            entry["aliases"].append({"name": name, "locale": locale, "type": alias_type, "primary": bool(primary)})
            if locale:
                entry["names"].setdefault(locale, name)
        for item in items:
            entry = found.get(item["gid"], {"mb_name": None, "names": {}, "aliases": []})
            item.update(mb_name=entry["mb_name"], names=dict(entry["names"]), aliases=list(entry["aliases"]))
        log.info("NAMES | %d %ss, %d with localized names", len(items), entity, sum(1 for i in items if i["names"]))


def main(composer_gids=None, output_filename="musicbrainz.json"):
    # Configure logging
    log.setLevel(logging.DEBUG)
    log_filename = "query_musicbrainz.log" if output_filename == "musicbrainz.json" else output_filename + ".log"
    _fh = logging.FileHandler(log_filename, mode="w", encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_fh)

    conn = None
    composers = {}
    stats = {
        "total_recordings": 0,
        "work_type_counts": defaultdict(int),
        "work_type_recording_sum": defaultdict(int),
        "recordings_per_work_dist": [],
        "works_by_recording_count": [],
        "label_counter": Counter(),
    }

    try:
        log.info("=" * 60)
        log.info("STAGE 1: Query database for top-level work candidates")
        log.info("=" * 60)
        
        conn = psycopg2.connect(**DB_CONFIG)
        cursor = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        print("Fetching and grouping top-level works...")
        cursor.execute(GET_TOP_LEVEL_WORKS_SQL, {
            "comment_pattern": COMMENT_PATTERN,
            "composer_gids": sorted(composer_gids) if composer_gids else None,
        })
        top_level_works_raw = cursor.fetchall()
        if composer_gids:
            print(f"Restricted to {len(composer_gids)} composer(s) via --composers.")
        
        log.info("Found %d candidate top-level works via SQL.", len(top_level_works_raw))

        # Group duplicates of the same composer. Two works are grouped when their displayed name or their
        # MusicBrainz name (each with the orch./arr. suffix) normalises to the same key. Generic titles
        # ("6 Lieder", "Sonata in D") are merged only when the works are linked as versions in MusicBrainz
        # or the names carry a catalogue number.
        name_buckets = defaultdict(list)
        for i, work in enumerate(top_level_works_raw):
            orchestrators = [o.split(", ")[0] for o in work["orchestrators"].split("; ") if not o.startswith("[")] if work["orchestrators"] else []
            arrangers = [a.split(", ")[0] for a in work["arrangers"].split("; ") if not a.startswith("[")] if work["arrangers"] else []

            suffix = ""
            if orchestrators:
                suffix = " (orch. " + ", ".join(orchestrators) + ")"
            elif arrangers:
                suffix = " (arr. " + ", ".join(arrangers) + ")"

            work["work_name"] = work["work_name"] + suffix
            for name in {work["work_name"], work["mb_work_name"] + suffix}:
                key = normalize_name(name)
                if len(key) >= MIN_GROUPING_KEY_LENGTH:  # normalize_name maps non-Latin names to ""
                    name_buckets[(work["composer_id"], key)].append((i, name))

        group_of = list(range(len(top_level_works_raw)))

        def find_group(i):
            while group_of[i] != i:
                group_of[i] = group_of[group_of[i]]
                i = group_of[i]
            return i

        for members in name_buckets.values():
            for (i, name_i), (j, name_j) in combinations(members, 2):
                if i == j or find_group(i) == find_group(j):
                    continue
                work_i, work_j = top_level_works_raw[i], top_level_works_raw[j]
                linked = work_j["work_id"] in work_i["linked_works"] or work_i["work_id"] in work_j["linked_works"]
                generic = GENERIC_TITLE_RE.search(name_i) or GENERIC_TITLE_RE.search(name_j)
                catalogued = CATALOGUE_NUMBER_RE.search(name_i) and CATALOGUE_NUMBER_RE.search(name_j)
                if linked or catalogued or not generic:
                    group_of[find_group(j)] = find_group(i)
                else:
                    log.debug("SAME NAME NOT GROUPED (generic title, no MB link, no catalogue number) | %s (%s) | %s (%s)",
                              work_i["work_gid"], work_i["work_name"], work_j["work_gid"], work_j["work_name"])

        grouped_works = defaultdict(list)
        for i, work in enumerate(top_level_works_raw):
            grouped_works[find_group(i)].append(work)

        print(
            f"Found {len(top_level_works_raw)} candidate works, grouped into {len(grouped_works)} unique top-level works."
        )
        log.info("Grouped into %d unique top-level works.", len(grouped_works))

        print(f"\n{'COMPOSER':<30}\t{'WORK':<60}\t{'RECORDINGS'}")
        print(f"{'-'*30}\t{'-'*60}\t{'-'*10}")
        
        log.info("\n" + "=" * 60)
        log.info("STAGE 2: Process work trees, resolve duplicates, and fetch recordings")
        log.info("=" * 60)

        accepted_works = []
        for duplicates in grouped_works.values():
            winner_row = duplicates[0]
            if len(duplicates) > 1:
                log.debug("TOP-LEVEL WORK DUPLICATES RESOLVED | %s | %s (%s) | selected 1 out of %d | %s", 
                          winner_row["work_gid"], winner_row["work_name"], winner_row["composer_sort_name"], len(duplicates),
                          ", ".join(f"{w['work_gid']} ({w['work_name']})" for w in duplicates))
                best_work_details = None
                max_recs = -1
                for work_row in duplicates:
                    details, ids = get_top_level_work_details(cursor, work_row, stats["label_counter"])
                    if details[2] > max_recs:
                        max_recs = details[2]
                        winner_row = work_row
                        best_work_details = (details, ids)
                details, tree_ids = best_work_details
            else:
                details, tree_ids = get_top_level_work_details(cursor, winner_row, stats["label_counter"])
            subworks, recordings, total_recordings, descendant_types, descendant_begin_years, descendant_end_years = details

            if total_recordings > 1:
                accepted_works.append({"row": winner_row, "details": details, "tree_ids": tree_ids})
                truncated_name = (
                    (winner_row["work_name"][:57] + "...")
                    if len(winner_row["work_name"]) > 60
                    else winner_row["work_name"]
                )
                print(f"{winner_row['composer_sort_name']:<30}\t{truncated_name:<60}\t{total_recordings}")
            else:
                log.info("WORK DROPPED (<= 1 total recordings) | %s | %s (%s) | recordings: %d", 
                         winner_row["work_gid"], winner_row["work_name"], winner_row["composer_sort_name"], total_recordings)

        log.info("\n" + "=" * 60)
        log.info("STAGE 3: Drop duplicates of works that reach the output (translations, orchestrations, catch-alls)")
        log.info("=" * 60)

        # How many accepted trees contain each work id, overall and per composer
        trees_with_id = Counter()
        composer_trees_with_id = defaultdict(Counter)
        for entry in accepted_works:
            trees_with_id.update(entry["tree_ids"])
            composer_trees_with_id[entry["row"]["composer_id"]].update(entry["tree_ids"])

        def reached_elsewhere(ids, counter, own_ids):
            """Ids from `ids` that are in an accepted tree other than the work's own tree."""
            return [i for i in ids or [] if counter[i] - (1 if i in own_ids else 0) > 0]

        kept_works = []
        for entry in sorted(accepted_works, key=lambda e: e["row"]["work_id"]):
            row, own_ids = entry["row"], entry["tree_ids"]
            if row["work_id"] in DUPLICATE_EXCEPTIONS:
                kept_works.append(entry)
                continue
            reasons = []
            # Translated version of a work (or part of a work) by the same composer that is in the output
            hits = reached_elsewhere(row["translation_of"], composer_trees_with_id[row["composer_id"]], own_ids)
            if hits:
                reasons.append(f"translation of {hits}")
            # Third-party orchestration/arrangement of a work (or part of a work) that is in the output
            hits = reached_elsewhere(row["orchestration_of"], trees_with_id, own_ids)
            if hits:
                reasons.append(f"orchestration/arrangement by another artist of {hits}")
            # MusicBrainz "catch-all" work whose real work is in the output
            hits = reached_elsewhere(row["catch_all_of"], trees_with_id, own_ids)
            if hits:
                reasons.append(f"catch-all for {hits}")

            if reasons:
                log.info("WORK DROPPED (duplicate of a work in the output: %s) | %s | %s (%s)",
                         "; ".join(reasons), row["work_gid"], row["work_name"], row["composer_sort_name"])
                trees_with_id.subtract(own_ids)
                composer_trees_with_id[row["composer_id"]].subtract(own_ids)
            else:
                kept_works.append(entry)
        kept_works.sort(key=lambda e: (e["row"]["composer_sort_name"], e["row"]["work_name"]))

        # Version families for processing (D3: it decides which members of a family are duplicates)
        version_families = {}
        if kept_works:
            cursor.execute(GET_VERSION_FAMILIES_SQL, {"work_ids": [e["row"]["work_id"] for e in kept_works]})
            version_families = {r["work_id"]: r["version_family"] for r in cursor.fetchall()}

        for entry in kept_works:
            winner_row = entry["row"]
            composer_id = winner_row["composer_id"]
            subworks, recordings, total_recordings, descendant_types, descendant_begin_years, descendant_end_years = entry["details"]

            composer_name = winner_row["composer_sort_name"]
            final_work_name = (
                winner_row["work_name"]
            )
            work_type_str = WORK_TYPES.get(winner_row["work_type"], "Unknown")

            # Infer work type from tags first if the work's own type is NULL.
            # If no useful tag mapping exists, fall back to inferring from child types.
            if winner_row["work_type"] is None:
                mapped_from_tag = None
                tag_names = winner_row.get("tag_names")
                if tag_names:
                    # tag_names is a comma-separated string from the SQL query
                    tag_list = [t.strip().lower() for t in tag_names.split(",") if t and t.strip()]
                    mapped_types = [TAG_TO_WORK_TYPE[t] for t in tag_list if t in TAG_TO_WORK_TYPE]
                    if mapped_types:
                        # pick the most common mapped high-level type among tags
                        mapped_from_tag = Counter(mapped_types).most_common(1)[0][0]
                        work_type_str = mapped_from_tag
                        log.info("WORK TYPE INFERRED (from tag) | %s -> %s | tags: %s", final_work_name, work_type_str, tag_names)

                # If tags didn't yield a mapping, fall back to child-type majority
                if mapped_from_tag is None:
                    non_null_types = [t for t in descendant_types if t is not None]
                    if non_null_types:
                        majority_type_int = Counter(non_null_types).most_common(1)[0][0]
                        work_type_str = WORK_TYPES.get(majority_type_int, "Unknown")
                        log.info("WORK TYPE INFERRED (from descendants) | %s -> %s", final_work_name, work_type_str)
                    else:
                        log.info("WORK TYPE UNKNOWN | %s", final_work_name)

            if composer_id not in composers:
                composers[composer_id] = {
                    "gid": winner_row["composer_gid"],
                    "name": composer_name,
                    "birth_year": winner_row["composer_birth_year"],
                    "death_year": winner_row["composer_death_year"],
                    "gender": winner_row["composer_gender"],
                    "country": winner_row["composer_country"],
                    "works": [],
                }

            # Inherit composition dates from descendants by majority vote
            work_begin_year = winner_row["work_begin_year"]
            begin_inherited = work_begin_year is None and bool(descendant_begin_years)
            if begin_inherited:
                work_begin_year = Counter(descendant_begin_years).most_common(1)[0][0]
            work_end_year = winner_row["work_end_year"]
            end_inherited = work_end_year is None and bool(descendant_end_years)
            if end_inherited:
                work_end_year = Counter(descendant_end_years).most_common(1)[0][0]
            # Never emit begin > end: drop the inherited year, or the begin year if both are the work's own
            if work_begin_year is not None and work_end_year is not None and work_begin_year > work_end_year:
                log.info("WORK YEARS INCONSISTENT | %s | %s | begin %s > end %s", winner_row["work_gid"], final_work_name, work_begin_year, work_end_year)
                if end_inherited and not begin_inherited:
                    work_end_year = None
                else:
                    work_begin_year = None

            work_obj = {
                "gid": winner_row["work_gid"],
                "name": final_work_name,
                "type": work_type_str,
                "begin_year": work_begin_year,
                "end_year": work_end_year,
                "version_family": version_families.get(winner_row["work_id"]),
                "recordings": recordings,
                "subworks": subworks,
            }
            composers[composer_id]["works"].append(work_obj)
            log.info("WORK ACCEPTED | %s | %s | composer: %s | type: %s | %d recordings in tree",
                     winner_row["work_gid"], final_work_name, composer_name, work_type_str, total_recordings)

            # Update statistics
            stats["total_recordings"] += total_recordings
            stats["work_type_counts"][work_type_str] += 1
            stats["work_type_recording_sum"][work_type_str] += total_recordings
            stats["recordings_per_work_dist"].append(total_recordings)
            stats["works_by_recording_count"].append(
                (final_work_name, composer_name, total_recordings)
            )

        final_data = sorted(
            [c for c in composers.values() if c["works"]], key=lambda c: c["name"]
        )
        print("Attaching MusicBrainz names and aliases...")
        attach_names(cursor, final_data)

        
        log.info("\n" + "=" * 60)
        log.info("STAGE 4: Writing output")
        log.info("=" * 60)
        log.info("Writing %d composers to %s.", len(final_data), output_filename)
        print(
            f"\nWriting {len(final_data)} composers with valid works to {output_filename}..."
        )
        
        with open(output_filename, "w", encoding="utf-8") as f:
            json.dump(final_data, f, ensure_ascii=False, indent=2)

        print("Done.")
        print("Processing log written to 'query_musicbrainz.log'.")
        print_statistics(final_data, stats)

    except (Exception, psycopg2.DatabaseError) as error:
        print("An error occurred while processing MusicBrainz data.")
        log.error("An error occurred: %s - %s", type(error).__name__, error)
        print(f"Error type   : {type(error).__name__}")
        print(f"Error message: {error!s}")

        # If this is a psycopg2 DatabaseError, print available DB-specific info
        if isinstance(error, psycopg2.DatabaseError):
            try:
                print(f"pgcode  : {getattr(error, 'pgcode', None)}")
                print(f"pgerror : {getattr(error, 'pgerror', None)}")
                diag = getattr(error, "diag", None)
                if diag:
                    print("Diagnostics:")
                    for attr in (
                        "severity",
                        "message_primary",
                        "context",
                        "detail",
                        "hint",
                        "schema_name",
                        "table_name",
                        "column_name",
                        "data_type_name",
                        "constraint_name",
                        "statement_position",
                    ):
                        val = getattr(diag, attr, None)
                        if val:
                            print(f"  {attr}: {val}")
            except Exception:
                # Avoid raising while trying to print diagnostic info
                pass

        print("Traceback (most recent call last):")
        traceback.print_exc()
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Query MusicBrainz for classical works.")
    parser.add_argument("--composers", help="Comma-separated composer GIDs to restrict to (for testing).")
    parser.add_argument("--output", default="musicbrainz.json", help="Output file (default: musicbrainz.json).")
    args = parser.parse_args()
    main(set(args.composers.split(",")) if args.composers else None, args.output)