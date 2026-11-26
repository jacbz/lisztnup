# Dataset Curation Rules

Rules for deciding what goes into `static/lisztnup.json`. Written for agents and humans who review composers, works,
types and Deezer tracks. The pipeline itself is described in [PRODUCT.md](PRODUCT.md) (Data Pipeline).

## 1. Scope

The game is about **Western art music**: medieval to contemporary concert music, including opera, operetta, sacred
music, art song and ragtime. One question decides borderline cases:

> **Would this piece plausibly appear on a classical concert programme or a classical album, performed by classical
> musicians?**

A good proxy is the recordings: a piece recorded many times by classical performers, on classical labels, is in.
A piece recorded mostly by pop, jazz or film-music artists is out, whoever wrote it.

## 2. Composers

Every composer falls into one of three tiers.

| Tier | Rule | Examples |
| ---- | ---- | -------- |
| **Classical** | All their works are eligible; individual works can still be excluded (sections 3 and 4). | Bach, Lehár, Joplin, Pärt |
| **Crossover** | Known mainly outside classical music, but wrote concert works that classical musicians perform. Only those concert works stay. | Gershwin, Bernstein, Piazzolla, Weill, John Williams, Nyman, Rota |
| **Excluded** | No concert works in the classical repertoire. | Leroy Anderson, Cole Porter, Burt Bacharach |

**Excluded by default:**
- jazz, swing, big band and blues;
- pop, rock and folk-pop, and singer-songwriters;
- musical-theatre and Tin Pan Alley songwriters (Kern, Arlen, Romberg, Friml);
- composers known mainly for film, TV or games;
- British and American light music (Anderson, Coates, Ketèlbey, Binge);
- hymn-tune writers, novelty pieces (*Chopsticks*), and Latin-American popular genres (samba, choro, MPB).

**Crossover keep test.** For a crossover composer, a work stays only if it meets all of the following:
1. It was written or arranged by the composer as a **standalone concert piece** (concerto, suite, chamber or piano
   work, mass, art song cycle) or is a stage work performed in opera houses.
2. It is **recorded by classical performers** (orchestras, string quartets, classical soloists), not only by the
   composer's own band or film soundtrack.
3. It is not a single film cue, a pop song or a jazz standard.

Under this test, Piazzolla's *Libertango*, *Oblivion* and *Las cuatro estaciones porteñas* stay, as do John Williams'
Violin Concerto, Ramírez's *Misa criolla*, Rota's *La Strada* ballet suite and Waxman's *Carmen Fantasie*. Nyman's
single film cues go; *The Piano* concerto stays.

**Stage genres.**
- European operetta is classical: Offenbach, Johann Strauss II, Sullivan, Lehár, Kálmán and Stolz.
- American operetta and musicals are not: Herbert, Romberg, Friml, Kern.
- Exception: a concert work by those composers (e.g. Herbert's Cello Concerto no. 2) can stay under the crossover
  test.

**Marches.**
- A march stays when it is **concert repertoire**: played by symphony or pops orchestras, or written by a composer of
  other concert music (Elgar's *Pomp and Circumstance*, Johann Strauss I's *Radetzky*, Sousa, Fučík's *Entry of the
  Gladiators*).
- Composers whose output is military or band marches only are excluded (Teike, Fillmore, Blankenburg).

**Popular song.**
- Art song (Lied, mélodie, romance) is in.
- Popular song repertoire is out: Neapolitan canzoni, parlour ballads, Schlager. This applies even to famous
  pieces that classical tenors sing as encores, unless the composer is otherwise classical (Tosti stays).

## 3. Works

- **Pop adaptations of classical themes are out**, even under the classical composer's name: "No Other Love" (Chopin),
  "Let's Dance" (Weber), schlager versions of *La paloma*. In MusicBrainz, a lyricist or co-writer credit by someone
  born after the composer died is the tell.
- **Third-party arrangements are out**, because the game asks for the composer's own work. The exception is an
  orchestration that became the standard concert version, which goes into `work_exceptions`: Ravel's *Pictures*,
  Grofé's *Rhapsody in Blue*, Arbós' *Iberia*, the Debussy "b" orchestrations.
- **A composer's own later version** stays only when it is recorded and known separately (Ravel's orchestral
  *Ma mère l'Oye*). Otherwise it is a duplicate.
- **Film and incidental music** stays when the composer made a concert suite from it that orchestras play
  (Prokofiev's *Lieutenant Kijé*, Grieg's *Peer Gynt* suites). Single cues stay out.

## 4. Duplicates

One entry per musical work. These are duplicates:
- version entries (BWV 1080 and BWV 1080.1);
- translated titles (*L'Enlèvement du sérail* and *Die Entführung aus dem Serail*);
- renamed copies;
- an excerpt listed both on its own and as a part of the full work.

Keep the canonical entry, preferring in this order:
1. the umbrella work over a version-specific one;
2. the original-language or standard title;
3. the entry with more parts and recordings.

Not duplicates:
- distinct pieces that share a number (op. 10 no. 1 and no. 2);
- separately known versions (section 3).

Fix a duplicate in the query when a MusicBrainz relationship identifies it: translation, other version, revision
or orchestration. Otherwise add it to `excluded_works`.

## 5. Types

- Every work needs a type other than `other`. Type rules in `WORK_TYPE_MATCHING_RULES.yaml` describe **typing only**:
  a type rule for a composer is not a decision to include that composer.
- Composer keys must survive renames in MusicBrainz: match on GID or on the NFKC-normalised name, never on raw display
  strings.
- Regexes must be anchored on catalogue numbers (`\bBuxWV\s?15\b`, not `BuxWV\s?15`). A new rule must not change the
  type of any work it was not written for; check the type transitions with the diff tool before committing.
- Classify by the performing forces of the version in the dataset, so the orchestral *Vocalise* is orchestral even
  though the original is a song.

## 6. Deezer tracks

A Deezer track is accepted for a part only if it is **that part, complete or as a standard excerpt, in the version the
work entry represents**. Reject:
- arrangements for other forces (unless the entry is that arrangement);
- medleys, remixes, pop and jazz covers, karaoke, ringtones and "relaxing" compilations with edited audio;
- wrong movements or numbers, and wrong works with similar titles;
- historical recordings whose preview is unusable.

Different performers, period instruments, live recordings and standard cuts are fine.

## 7. Process

- **Prior human decisions are binding.** These are the entries in `WORK_PROCESSING_CONFIG.yaml`, the type rules, and the
  Deezer ban and exclude lists. An agent may flag one with evidence, but never reverses it without the maintainer's
  approval.
- **Content that was committed earlier was only partially checked.** It needs a high-confidence verdict to remove.
- **Put each fix where it generalises.**
  - In the query (`query_musicbrainz.py`): rules decidable from MusicBrainz structure (tags, comments, links, credits).
    These also clean the raw export.
  - In processing (`process_musicbrainz.py` and the YAML files): heuristics and one-off curation.
  - Name the systematic signal when you see one, e.g. "all 12 jazz composers carry tag `jazz` ≥ 2 and no `classical`".
- **Evidence.**
  - Check the MusicBrainz DB first, then the web, and cite the URL you relied on.
  - State a confidence: high, medium or low.
  - Low-confidence calls go to a stronger reviewer or to the maintainer, not into the lists.
- **Measure every change.** Run `diff_lisztnup.py` against the previous file. Explain each dropped work and each type
  or year change before committing.
