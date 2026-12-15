# Wavelength

Wavelength builds playlists from a vibe. Describe one in plain words ("rainy sunday morning coffee"), swipe right
or left on songs whose sound matches, and the playlist keeps learning from your swipes. It can also put a
playlist's songs in a smooth DJ-style order, share and blend playlists with friends, sum up your taste in a
Wrapped-style profile, and import from and save to Spotify.

Built with Flask + MySQL. The music catalog is the Kaggle
[Spotify Tracks Dataset](https://www.kaggle.com/datasets/maharshipandya/-spotify-tracks-dataset)
(~114k rows, ~89k unique tracks, 114 genres). Users and their activity (friends, playlists, swipes,
listening history) are synthetic, generated on top of those real tracks.

## Setup

1. **MySQL** — any MySQL 5.7+/8.x server (local install or the course server). Put its host, user,
   password and database name in a git-ignored `.env` file next to [config.py](config.py), one per line
   (`DB_HOST=…`, `DB_PORT=…`, `DB_USER=…`, `DB_PASSWORD=…`, `DB_NAME=…`), or set them as environment variables.
   Never put them in `config.py`: it is committed to git.
   The loader creates the database if your account is allowed to; otherwise create it first.
2. **Data** — download the dataset from Kaggle and unzip `dataset.csv` into `data/`.
3. **Install, load, run:**

```
pip install -r requirements.txt
python scripts/load_data.py    # drops + recreates all tables, loads the CSV, generates users
python app.py                  # http://127.0.0.1:5043
```

`FLASK_DEBUG=1 python app.py` turns on the auto-reloader and the in-browser debugger. Only use it on your own
machine: the debugger runs any Python code it is sent, and the app listens on every network interface.

`python scripts/load_data.py path\to\dataset.csv --users 1000` to use another path or more synthetic users.
Every synthetic user's password is `password123`; the loader prints a few usernames to log in with.

## Project layout

```
app.py        creates the Flask app and registers the blueprints in routes/
routes/       the pages, one blueprint each: auth, playlists (home, playlist pages, swiping), spotify,
              profile, social (collaborators, search, friends)
core/         the logic the pages share: sql (query helpers, shared SQL), catalog, playlists, taste
              (profiles, Blends), spotify_account, spotify_api, spotify_import, vibes, flow
config.py     settings, read from .env          db.py   database connections for the scripts
scripts/      load_data.py, fetch_release_years.py
database/     schema.sql and migrations/
templates/    static/    tests/
```

Endpoints are named after their blueprint: `url_for('playlists.playlist', playlist_id=...)`.

## Running on the course server (db8.cse.nd.edu)

On db8 (on campus or the ND VPN: `ssh NETID@db8.cse.nd.edu`), clone the repository into the course web folder,
where the Spotify redirect URI below expects it:

```
cd /var/www/html/cse30246/wavelength
git clone git@github.com:JDub323/wavelength.git Databases_Project
cd Databases_Project
python3 -m pip install --user -r requirements.txt
nano .env                            # DB_HOST/DB_USER/DB_PASSWORD/DB_NAME from the professor
```

The dataset isn't in git (`data/` is ignored); copy it up from your laptop:

```
scp data/dataset.csv NETID@db8.cse.nd.edu:/var/www/html/cse30246/wavelength/Databases_Project/data/
```

Then, back on db8:

```
python3 scripts/load_data.py         # reads data/dataset.csv (first time only: it replaces all data)
HOST=0.0.0.0 PORT=YOURPORT nohup python3 app.py > app.log 2>&1 &
```

Then browse to `http://db8.cse.nd.edu:YOURPORT`. Use the port the course assigned you (ports are shared
with other students). Stop it later with `pkill -f "python3 app.py"`.

To update later: `git pull`, run any new script in `database/migrations/` (see "Upgrading the db8 database"),
restart the app.

## Vibe playlists (advanced function 1)

When creating a playlist, describe the vibe in plain words ("a nighttime drive", "rainy sunday morning coffee").
The app picks songs whose *sound* matches, and the swipe feed keeps learning from your swipes.

1. **Splitting the prompt.** "study jazz" is two requests: a genre (jazz) and a mood (studying). Genres the prompt
   names ("jazz", "hip hop", "r&b", ...) are pulled out and become a hard filter (`playlist_genres.required`).
   Kaggle "genres" that are really moods (study, sleep, party, sad, chill, ...) stay in the text as mood words.
   Era words ("90s") are pulled out too (item 8).
2. **Mood → target.** [core/vibes.py](core/vibes.py) holds 28 hand-written reference vibes, each with target audio features
   (energy, valence, danceability, acousticness, instrumentalness, tempo) and genre weights. The mood text and every
   reference description are turned into vectors by a small sentence-embedding model (fastembed,
   `BAAI/bge-small-en-v1.5`, CPU only). The closest references by cosine similarity are blended into one target point.
   The target is stored on the playlist (`playlists.target_*`) and the genre weights in `playlist_genres`.
3. **Genre-relative target.** A calm jazz song is calm *for jazz*. With a required genre, the target keeps its z-score
   on each feature but moves onto that genre's mean and spread (one `AVG`/`STDDEV_POP` query per genre, cached).
   "Workout metal" asks for the most energetic metal, not "workout-level" energy, and "study jazz" asks for the quietest jazz.
   **Modifier words** ("intense", "mellow", "upbeat", "fast", "slow", "instrumental", "danceable", "unplugged";
   "very"/"super" = 1.5×) are read separately, because embedding the whole prompt drowns them out: "intense workout"
   embedded as a whole is the same as "workout". Each shifts the target a set number of std-devs on the same
   (genre or catalog) scale, and "intense" also adds weight to hard-rock/metal/punk. "Intense workout" went from
   EDM and dance-pop to Van Halen, AC/DC, Megadeth and Slipknot (avg energy 0.87 → 0.95).
4. **Ranking in SQL.** Each track's score is a weighted squared distance between its audio features and the target,
   z-scored on the genre's spread (or the catalog's), minus a genre bonus and a small popularity bonus.
   Feature weights are **adaptive**: the further the target is from average on a feature, the more that feature
   counts. A study vibe is extreme on energy and instrumentalness, so those dominate, and its average danceability barely matters.
   Songs already in the playlist or already swiped are skipped. With a genre filter the query takes ~0.05 s.

   | "study jazz" | top 12: avg energy | avg bpm | what came up |
   |---|---|---|---|
   | before | 0.31 | 99 | half lo-fi beats (the "study" genre), plus vocal swing (Aretha Franklin, Dean Martin) |
   | after | 0.16 | 96 | Bill Evans, Lester Young, Tommy Flanagan, Billie Holiday: only jazz, the quiet end of it |
5. **Swipe refinement.** A right swipe moves the target 20% of the way toward that song and raises its genres'
   weights. A left swipe moves the target 5% away and lowers them. Each is one `UPDATE … JOIN` statement.
6. **Exploration.** With probability `users.exploration` (a slider on the swipe page, saved as soon as it moves),
   the next card is picked at random from the top 300 matches instead of the top 20.
7. **Manual tuning.** The playlist page's Vibe sliders (energy, mood, dance, acoustic, instrumental, tempo) can be
   dragged by hand; *Update matches* saves them as the new target.
8. **Era.** A decade or year in the prompt ("90s", "early 2000s", "classic", "2015") sets `playlists.era_start/era_end`,
   which limit matches to that release-year range. Editable next to the sliders. Needs release years (below).
9. **Languages.** Pick any number of languages from the dropdown when creating a playlist (or next to the sliders).
   The dataset has no language field, so `tracks.language` is inferred: the title's alphabet (Hangul, kana, Han,
   Cyrillic, Arabic, Indic), then language-specific genres (k-pop, sertanejo, french, ...), then instrumentalness.
   Everything else counts as English, so non-English songs filed under general genres (pop, rock) are mislabeled.

Playlists made without a vibe start from the average sound of their genre, or of the whole catalog.
Limitation: only vibes that show up in the audio features work well. "Songs about the ocean" can't be measured.

The model (~65 MB) downloads to `~/.cache/fastembed` on the first vibe prompt, so the first one takes several seconds.
Without fastembed installed, the app falls back to keyword matching against the reference vibes.

Set `SHOW_SQL=1` when starting the app to show the SQL each page ran at the bottom of the page.

## Smooth transitions (advanced function 2)

A playlist built by swiping comes out in the order songs were liked, so a quiet acoustic song can land right before
a 170 bpm banger in a clashing key. **Smooth transitions** on the playlist page reorders it so each song flows into
the next, the way a DJ plans a set. Code: [core/flow.py](core/flow.py).

**The problem** is the Traveling Salesman Problem (open path): visit every song once while keeping the total
"distance" between neighbours as small as possible. It is NP-hard. 20 songs have ~10^18 possible orders.

1. **Transition cost, in SQL.** One self-join of `playlist_tracks` × `tracks` scores every pair of songs
   (each pair once, `a < b`, since the cost is symmetric). The cost adds up:
   - **key**: distance on the *Camelot wheel* DJs use for harmonic mixing. Spotify's key (0–11) and mode
     (major/minor) are turned into a wheel position with modular arithmetic in SQL. Same key = 0; one step
     (a fifth) or the relative major/minor = 1; further apart costs more.
   - **tempo**: relative bpm change (log ratio, in 8% steps). Half/double time (90 → 180 bpm) counts as close.
   - jumps in **energy**, **mood** (valence) and **loudness**.
2. **Ordering, in Python.**
   - Up to 12 songs: the exact best order, by Held-Karp dynamic programming, O(n²·2ⁿ). Checked against brute force.
   - Bigger playlists: nearest-neighbour paths from up to 12 starting songs. Each is improved with **2-opt**
     (reverse a stretch) and **or-opt** (move a run of 1–3 songs) until no move helps, with each move's
     effect worked out in O(1). The best path wins.
   - On 15 random 12-song playlists, the heuristic matched the exact answer 14 times (worst case 1.4% off).
     80 songs take ~0.6 s.
3. **Saved order.** The new order goes into `playlist_tracks.position` (one `UPDATE … CASE`). The playlist page shows
   each song's Camelot key and bpm and a green / amber / red dot for how smoothly it follows the song above.

On random 20–80 song playlists of popular tracks, smoothing cut the average transition cost by 45–60%.

## Profile: Your Vibe (a Wrapped-style summary)

Click your **@username** in the top bar (or a friend's name on the home page: only friends can see each other's
profiles). The page summarizes "your songs": every song you added to a playlist, swiped right on, or played
(`UNION` of `playlist_tracks`, `swipes` and `listening_history`). It shows:

- **Listening personality**: where your songs' average energy and mood fall among all songs (*Bright & Bold*,
  *Moody & Mellow*, ...), the reference vibe closest to your average sound, and a headline from your most unusual
  feature ("Your music is calmer than 81% of songs").
- **Your sound**: your average energy, mood, danceability, acousticness, instrumentalness and tempo, with each one's
  percentile among all ~89k songs. One query, `AVG(feature < your value)` for every feature at once.
- **Top genres and artists**, how many of the 114 genres you've explored, and your **favorite era** (needs release years).
- **Listening**: minutes, plays, most played song, and when you listen most (night owl / early bird ...).
- **Swiping**: share of songs kept (picky / balanced / an easy crowd), most skipped genre, latest find.

The home page's **Your Vibe** card is a preview of this (personality, top genres and artists).

## Shared playlists and Blends

- **Share a playlist**: on a playlist you own, pick a friend under "Shared with" to add them. Collaborators can swipe,
  add and remove songs, and smooth the playlist; every person's swipes shape the same vibe target. The owner can remove
  people, and a collaborator can leave (✕ next to their name). Only the owner can delete the playlist (✕ next to
  it on the home page, or on the playlist's page).
- **Blend with a friend**: when creating a playlist, choose "Blend with @friend". The playlist is shared with them and
  starts from both your tastes (from each person's songs, as on the profile page):
  - the starting sound is the midpoint of your two average sounds (each person counts equally);
  - genre weights are `sqrt(your share × their share)` plus a little of the plain average, so genres you *both*
    like count most;
  - if you also type a vibe, the vibe sets the sound instead and the Blend just shares the playlist.
- **Taste match** (on a friend's profile and in a Blend's header): 0-100%, half genre overlap (cosine similarity of the
  two genre-share vectors) and half how close your average sounds are (weighted distance in standard deviations).

## Spotify account linking

The **Spotify** page (top bar) links a Wavelength account to a Spotify account. Once linked:

- **Import**: the Spotify page lists your Spotify playlists, and *Import* turns one into a Wavelength playlist.
  Songs are matched to the catalog through a temporary table, in one query. First by Spotify track ID, then
  (another release of the same song) by base title ("Song - Remastered 2011" → "Song") plus artist, preferring
  the exact title, then the most popular version. The new playlist's vibe is learned from the matched songs: the
  target is their average sound, and genre weights come from how many of them have each genre. Swiping then keeps
  adding songs in that style.
  Songs that aren't in the dataset are still imported: they're added to `tracks` from Spotify's data (title,
  artists, album, length, release year) with `source = 'spotify'` and **no audio features**. They stay in the
  playlist and save back to Spotify, marked "no audio data" on the playlist page. Every ranking and averaging query
  requires `tempo > 0`, so they never shape the vibe, never show up as swipe cards, and go to the end when smoothing.
- **Save to Spotify** (playlist page): creates a private Spotify playlist in the Wavelength order (smoothed, if you
  smoothed it). *Update on Spotify* syncs it again: the same songs in the same order, with songs that are only on
  the Spotify playlist kept at the end, so nothing is deleted there. `playlist_exports` remembers which Spotify
  playlist it went to; if that one was deleted on Spotify, a new one is made. *Open in Spotify* links to it.
- **Full songs while swiping** (Spotify Premium): *▶ Full song on my Spotify* plays the card's whole song on your
  phone, desktop app or the web player (Spotify Connect). Tick *every card* to have each new card play there.
  The in-page Spotify player only plays the whole song if you're logged into Spotify in that browser.
  The browser SDK can't be used here because the app runs on plain http.

How the login works: OAuth Authorization Code with PKCE, so the app only needs the Client ID (no secret). Spotify
only redirects to `https://` addresses, and the app runs on `http://…:5043`. So Spotify sends the user to
[static/spotify-callback.html](static/spotify-callback.html), served over https by the course web server, and that
page forwards the code to the app's `/spotify/callback`. Tokens are stored in `spotify_accounts` and refreshed when
they expire. Code: [core/spotify_api.py](core/spotify_api.py) (API calls), [core/spotify_import.py](core/spotify_import.py)
(matching imported songs to the catalog) and [routes/spotify.py](routes/spotify.py).

### Setting up Spotify (once)

1. The app owner logs in at https://developer.spotify.com/dashboard with a **Spotify Premium** account (required
   for new apps since February 2026) and clicks *Create app*:
   - Redirect URI: `https://db8.cse.nd.edu/cse30246/wavelength/Databases_Project/static/spotify-callback.html`
   - APIs used: **Web API**
2. Copy the app's **Client ID** into `config.py` (`SPOTIFY["client_id"]`), or start the app with
   `SPOTIFY_CLIENT_ID=...`. The Client ID isn't secret.
3. **User Management** (app settings): add the Spotify name and email of everyone who will link an account.
   Apps in Spotify's Personal tier allow the owner plus **5 users**, and anyone not on the list gets an error.
4. Run `python3 database/migrations/004_spotify_accounts.py` on db8 and restart the app.

For testing on a laptop, add a second redirect URI `http://127.0.0.1:5043/spotify/callback` and start the app with
`SPOTIFY_REDIRECT_URI=http://127.0.0.1:5043/spotify/callback`, then open http://127.0.0.1:5043 (not `localhost`).

### Release years from Spotify

The dataset has no release dates. [scripts/fetch_release_years.py](scripts/fetch_release_years.py) looks them up with the Spotify
Web API and stores them in `tracks.release_year`.

Run it once on db8 from the project folder, using any Wavelength account that has linked Spotify (no client secret
needed). It runs in the background, so you can log out:
```
nohup python3 -u scripts/fetch_release_years.py --user YOUR_WAVELENGTH_USERNAME > years.log 2>&1 &
tail -f years.log
```
It asks Spotify about one track per album (new Spotify apps can only look up one track at a time) and copies the
year to the rest of the album, most popular albums first: about 46,000 lookups, roughly 3-4 hours at 4 per second.
It sits out rate-limit pauses of up to an hour. Stop it any time (`kill`), and run the same command again to continue
where it left off. Options: `--limit N` (stop after N lookups), `--min-popularity N`, `--rate N`; or use the app's
client ID and secret instead of `--user` (`SPOTIFY_CLIENT_ID=... SPOTIFY_CLIENT_SECRET=... python3 scripts/fetch_release_years.py`).
Remastered albums carry the reissue year, not the original one.

Playlist pages also fill in missing years on their own: when a playlist shows songs without a year, the page asks
`POST /years`, which looks the songs up on Spotify with the viewer's linked account (one lookup per album, 25 per
request, repeated until done) and saves the year for the whole album. Without a linked account those songs show "—".

### Upgrading the db8 database

For a database loaded by an older version: keeps existing accounts and playlists. Run each one your database
hasn't had yet, in order, from the project folder (the scripts use the login in `.env`). A database loaded by the
current `scripts/load_data.py` already has all of them. The Python ones are safe to run twice; `001_vibes.sql` is not.

```
python3 -m pip install --user -r requirements.txt
mysql -u USER -p DB_NAME < database/migrations/001_vibes.sql   # vibe columns
python3 database/migrations/002_eras_languages.py             # era, release year, language columns + languages
python3 database/migrations/003_smooth_transitions.py         # required genres + saved playlist order (smooth transitions)
python3 database/migrations/004_spotify_accounts.py           # Spotify account linking
python3 database/migrations/005_spotify_source.py             # tracks.source (imported songs not in the dataset)
```

## Tests

Run everything from the project folder. Spotify is faked in every test, so no Spotify account is needed.

On db8 the Makefile does it all: `make unit` runs the tests that need no database; `make tests` backs up the
database in `.env` (`DB_NAME`), runs every test in it and restores it afterwards, even if a test fails or you press
Ctrl+C. `make compare` does the same around the version comparison (`make compare OLD=<commit>` picks the old
version; the default, `origin/main`, is only as current as your last `git fetch`). Both ask before wiping anything; backups
stay in `~/wavelength-backups`.

By hand:

```
python -m unittest discover tests                                      # unit tests, no database needed
TEST_DB_NAME=wavelength_test python -m unittest discover tests -v      # + end-to-end tests on a real database
python tests/compare_versions.py --db-a wl_compare_a --db-b wl_compare_b   # origin/main vs your working tree
```

- **Unit tests** (`tests/test_units.py`) cover `db.py`, the Spotify helpers, the release-year script's retry
  logic, the SQL helpers, that every `url_for` in the templates and routes names a real page, and debug mode. The database tests are skipped unless `TEST_DB_NAME` is set.
- **Database tests** (`tests/test_database.py`) load the dataset into `TEST_DB_NAME`, then drive the app through
  pages, playlists, fill / swipe / smooth, sharing, Blends, Spotify import and export, release years, the
  release-year script and the migrations. `TEST_DB_REUSE=1` skips reloading the data on later runs.
- **Version comparison** (`tests/compare_versions.py`) runs two versions (`--old`, `--new`; default `origin/main`
  and the working tree) through the same ~50 steps and diffs every page and the rows they leave behind.
  Use it to check that a refactor changed nothing.

**The database tests and the comparison drop and recreate every table in the databases you give them.** Use
scratch databases, never your real one (they refuse to run on `DB_NAME`). The server and login come from `.env`
as usual. On a shared server without `CREATE DATABASE` rights you can test in the app's own database if
you back it up first and restore it afterwards (this deletes accounts, playlists and Spotify links until the restore):

```
mysqldump --no-tablespaces -u USER -p DB_NAME > backup.sql
TEST_DB_NAME=DB_NAME TEST_ALLOW_APP_DB=1 python3 -m unittest discover tests -v
python3 tests/compare_versions.py --db-a DB_NAME --db-b DB_NAME --allow-app-db
mysql -u USER -p DB_NAME < backup.sql
```

## Schema (17 relations)

| Relation | Source | What it holds |
|---|---|---|
| `tracks` | dataset + Spotify API | Spotify track ID, name, popularity, duration, audio features, release year, inferred language; `source = 'spotify'` rows come from playlist imports and have no audio features |
| `artists`, `albums`, `genres` | dataset | normalized out of the CSV |
| `track_artists` | dataset | many-to-many track ↔ artist (the CSV's `artists` column is `;`-separated) |
| `track_genres` | dataset | many-to-many track ↔ genre (the CSV repeats a track once per genre) |
| `users` | app / synthetic | username, salted password hash, exploration setting |
| `playlists` | app / synthetic | name, owner, genre, vibe prompt, its target point in audio-feature space, era |
| `playlist_tracks`, `playlist_collaborators` | app / synthetic | playlists' songs (with their smoothed order) and shared editors |
| `playlist_genres` | app | per-playlist genre weights used in ranking, refined by swipes; `required` = only this genre |
| `playlist_languages` | app | languages a playlist is limited to |
| `spotify_accounts` | app | each user's linked Spotify account and its OAuth tokens |
| `playlist_exports` | app | which Spotify playlist each user saved each Wavelength playlist to |
| `swipes` | app / synthetic | every left/right swipe |
| `friendships` | app / synthetic | pending/accepted friend requests |
| `listening_history` | synthetic | plays with `ms_played` (the listening stats on the profile) |

## Demo script

Start the app with `SHOW_SQL=1` so each page shows the SQL it ran at the bottom.

1. **Insert** — **Sign up** a new account → `INSERT INTO users …` (password shown as `<password hash>`).
2. **Query** — **Log out**, **Log in** → `SELECT … FROM users WHERE username = %s` + hash check.
3. **Search** — Songs tab: search an artist and filter by genre. People tab: search users. My playlists tab: search inside your playlists.
4. **Vibe playlist** — create a playlist with the vibe "study jazz" (shows the "only jazz" filter), or "a 90s nighttime drive" with a language or two. The playlist
   page shows the sliders, era and closest songs, with the ranking query in the SQL panel.
5. **Tune it** — drag a slider (say, Energy up), click *Update matches*, and the closest songs change.
6. **Swipe** — *Start swiping*, swipe a few times, go back to the playlist, and the sliders have moved.
   Raise *Exploration* to see "exploring" cards.
7. **Smooth transitions** — on a playlist with 10+ songs, note the red dots, click *Smooth transitions*, and the
   flash shows the average transition cost and rough-transition count before → after.
8. **Spotify** — on the Spotify page, link an account (must be on the app's user list), import a playlist and show
   the message saying how many songs matched the catalog (exactly, or by title and artist). Then *Save to Spotify* a smoothed playlist and *Open in Spotify*.
9. **Update / delete** — rename the playlist or change its vibe, remove a song, delete the playlist.
10. Log in as a seeded user to show **Your Vibe** (with listening stats) on the home page and their profile.

All queries are parameterized (`%s` placeholders), so input like `' OR 1=1 --` is harmless.

## Still planned

1. **In-browser full-song playback** — the Web Playback SDK needs the app served over https.
2. **Real listening stats** — import recently-played from Spotify into `listening_history`.
