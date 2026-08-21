# komga-arcs

Keep [Komga](https://komga.org) reading lists in sync with community story-arc
reading orders, automatically, as new comics land in your library.

Point it at your Komga server and a repository of CBL reading-list files
(default: [DieselTech/CBL-ReadingLists](https://github.com/DieselTech/CBL-ReadingLists),
hundreds of curated Marvel/DC event and character reading orders). Each `sync`:

1. pulls the CBL repo,
2. inventories your library through the Komga API,
3. finds books added since the last run,
4. **updates every tracked reading list** whose source list now matches more
   (or fewer) of your books,
5. refreshes your custom series-range lists,
6. optionally **auto-imports** brand-new lists that match your policy, and
7. prints other well-covered lists as candidates for manual review.

It is a single stdlib-only Python package — no dependencies beyond `git` on
your PATH. It only talks to Komga's REST API (never its database) and only
touches reading lists it created or was told to track.

## Install

```console
pip install git+https://github.com/jhaycr/komga-arcs
# or: clone and `pip install .`
```

## Quickstart

```console
komga-arcs init                 # writes ~/.config/komga-arcs/config.json
$EDITOR ~/.config/komga-arcs/config.json   # set komga_url, api_key, library_name
komga-arcs sync --dry-run       # first look: nothing is written
komga-arcs add "Dark Phoenix Saga"          # import one arc and track it
komga-arcs sync                 # from now on: incremental updates
komga-arcs status               # what's tracked, from where
```

Generate the API key in Komga under **Account settings → API keys**.

`sync` is idempotent and safe to re-run; schedule it (cron, systemd timer)
if you want lists to follow your library hands-free.

## Configuration

`~/.config/komga-arcs/config.json` (see `config.example.json`; override the
path with `--config` or `$KOMGA_ARCS_CONFIG`):

| key | meaning |
|---|---|
| `komga_url` | base URL of your Komga server, e.g. `http://komga.lan:25600` |
| `api_key` | a Komga API key |
| `library_name` | which Komga library to match against |
| `cbl_repo` | git URL of the CBL collection to clone/pull (any repo of `.cbl` files works) |
| `ssh_host` | optional: run API calls as `curl` on this ssh host instead of direct HTTP — for Komga servers that only listen on localhost |
| `data_dir` | where the CBL clone and `state.json` live (default `~/.local/share/komga-arcs`) |
| `auto_import` | policy for importing lists nobody asked for (below) |

### Auto-import policy

Off by default — new lists only ever show up as *candidates* in the sync
report, and you promote them with `add`. To let `sync` import matching lists
by itself:

```json
"auto_import": {
  "enabled": true,
  "name_regex": "x.?men|wolverine|mutant|krakoa|phoenix|cable\\b|apocalypse",
  "path_contains": "/Events/",
  "min_coverage": 0.65,
  "min_books": 3
}
```

A list is auto-imported when its repo path contains `path_contains`, its
cleaned name matches `name_regex` (null = any name), and at least
`min_coverage` of its entries — and at least `min_books` — exist in your
library. The example regex is the X-Men-centric policy this tool grew up
with; tune it to the corner of the universe you collect.

### Custom series-range lists

Some arcs have no CBL file (or you want your own cut). Add a `custom` entry
to `state.json` in your data dir and `sync` maintains it forever:

```json
"Sabretooth War": {
  "type": "custom",
  "rules": [ { "series": ["Wolverine (2020)"], "lo": 41, "hi": 50 } ]
}
```

Each rule names library **series folder names** (in reading order) and an
optional issue range; matched books are concatenated rule by rule.

### Arc variants

Variants of the same arc coexist deliberately: keep the tight cut under the
event name and import the expansive one under a suffixed name, e.g.
`komga-arcs add "Dark Phoenix Saga" --name "Dark Phoenix Saga (Full Run)"`.
`sync` updates both. When a directory of the repo contains several tracked
lists (a numbered reading-order sequence), `sync` lists its untracked
siblings so you can complete the sequence with `add`.

## Matching rules

Learned the hard way against a ~9,000-book library; all baked into
[`komga_arcs/matcher.py`](komga_arcs/matcher.py):

- **Series are keyed by folder name**, never Komga's metadata title —
  ComicInfo.xml titles use forms like `(2020-)` or drop years entirely.
- **Issue numbers are parsed from file names**, with Komga's number metadata
  only as a fallback — imported metadata numbers can be positional garbage.
- **Volume years are strict (±1)**: a CBL entry for `X-Terminators` vol. 1988
  will never match an `X-Terminators (2022)` series, even when the 2022
  series is the only candidate. (The lenient fallback once quietly poisoned
  31 reading lists.)
- Leading `The`, punctuation, and `&`/`and` differences are normalized;
  `(YYYY)`, `(YYYY-)` and `(YYYY-YYYY)` folder forms are all understood;
  `½` issues match `0.5`.

This assumes a broadly conventional naming layout: one series per folder,
folder names like `Series Name (Year)`, files like `Series Name 12 (1993).cbz`.

## What it will not do

- It never writes to Komga's database — REST API only.
- It never deletes or modifies reading lists it isn't tracking.
- It doesn't download comics. Pair it with your fetcher of choice; the sync
  report's "missing" output tells you exactly which issues an arc still needs.

## License

MIT.
