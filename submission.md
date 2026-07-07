# Mixtape Bug Hunt — Submission

## AI Usage

This project was completed with Claude Code as a pairing partner. AI usage notes are
recorded per-bug below in each root cause analysis entry. At a high level:

- **Codebase orientation**: I had the assistant read every file in `app.py`, `models.py`,
  `routes/`, and `services/` up front and summarize each module's responsibility, before
  any bug investigation started. This is the "file summary" pattern from the project
  brief — asking "what does this module own?" rather than "where's the bug?"
- **Tracing execution**: For each bug, the assistant traced route → service function
  call chains and read the code with me line by line. It did not guess at root causes
  before reading the actual functions.
- **Verifying, not trusting, AI-driven hypotheses**: For Issue #3 specifically, the
  assistant's first hypothesis (SQL join causes duplicate rows) was verified empirically
  by compiling the raw SQL and counting actual DB rows — and this led to a genuinely
  useful discovery: the hypothesis was half right (the SQL does fan out) but the
  user-visible symptom didn't reproduce because of an ORM-level auto-dedup behavior we
  had to test for directly, not infer. This is called out explicitly in that bug's entry
  because it's a case where blindly trusting the "obvious" AI-generated diagnosis would
  have been *wrong* about what a tester would actually observe.
- **Executing standard debugging techniques**: pytest runs, `flask shell`-equivalent
  direct Python calls (`with app.app_context():`), and inspecting compiled SQL/raw DB
  rows were all run and read by me, not just asserted by the assistant.

---

## Codebase Map

### Main files

- **`app.py`** — Flask application factory (`create_app`). Initializes the single
  `SQLAlchemy` `db` instance, configures the database URI (defaults to a local
  `sqlite:///mixtape.db` file, overridable via `DATABASE_URL` env var for tests, which
  use `sqlite:///:memory:`), registers all four blueprints under URL prefixes
  (`/songs`, `/playlists`, `/users`, `/feed`), and calls `db.create_all()`. There is no
  `if __name__` production entrypoint used for running the app — the project explicitly
  requires `flask run` via the app factory to avoid a double-import of the `db` object.

- **`models.py`** — All SQLAlchemy models and association tables:
  - `User` — has `listening_streak` (int) and `last_listened_at` (datetime) columns used
    by the streak feature; a self-referential many-to-many `friends` relationship via the
    `friendships` association table (rows are inserted in both directions manually,
    there's no automatic mirroring at the ORM level).
  - `Song` — has a `tags` many-to-many relationship (via `song_tags`) loaded with
    `lazy="subquery"`, meaning tags are fetched in a second query as soon as any Song is
    loaded, independent of however the Song itself was queried.
  - `ListeningEvent` — one row per "user listened to song" action; the primary drivers of
    both streaks and the friends feed.
  - `Rating` — one row per (user, song) pair, enforced by a `UniqueConstraint`; ratings
    are upserted (see `rate_song`), not accumulated.
  - `Playlist` — has a `songs` many-to-many relationship via `playlist_entries`, which
    (unusually for an association table) carries extra columns: `position` (explicit
    ordering, not insertion order), `added_by`, and `added_at`.
  - `Notification` — generic notification row with a `notification_type` string and a
    pre-rendered `body` string (no templating at read time — the message text is baked
    in at creation time).

- **`routes/`** — one blueprint per resource (`songs`, `playlists`, `users`, `feed`).
  Every route does request parsing (reading `request.args`/`request.get_json()`),
  delegates immediately to a `services/` function, and formats the response
  (`jsonify(...)`, translating a raised `ValueError` into a 400/404). No business logic
  lives in the routes layer — this is a consistent pattern across the whole app.

- **`services/`** — all business logic:
  - `streak_service.py` — `record_listening_event` creates a `ListeningEvent` and calls
    `update_listening_streak`, which compares calendar dates (`.date()`) to decide
    whether to no-op, increment, or reset the streak.
  - `feed_service.py` — `get_friends_listening_now` (recency-windowed, deduplicated to
    one song per friend) and `get_activity_feed` (last N events, no recency filter).
  - `search_service.py` — `search_songs` (ILIKE match on title/artist) and `get_song`.
  - `notification_service.py` — `create_notification` (the shared helper), plus two
    call sites that are supposed to use it: `add_to_playlist` (notifies the original
    sharer when someone else adds their song to a playlist) and `rate_song` (saves/
    upserts a `Rating` — notably does **not** call `create_notification`, see Issue #4).
  - `playlist_service.py` — `create_playlist`, `get_playlist_songs` (ordered by the
    `position` column on `playlist_entries`), `get_playlist`, `get_user_playlists`.

- **`seed_data.py`** — populates 5 users with pre-established friendships, 13 songs
  split deliberately into 0-tag / 1-tag / 3-tag groups (to expose Issue #3), listening
  events split into a "recent" group (10-20 minutes old) and an "older" group (2-58
  hours old, to expose Issue #2), 3 playlists with 5-7 ordered songs each (to expose
  Issue #5), and one pre-existing "song added to playlist" notification (the working
  pattern Issue #4's fix should mirror).

- **`tests/`** — `test_streaks.py`, `test_search.py`, `test_playlists.py` already encode
  the expected (bug-free) behavior for Issues #1, #3, and #5, including comments naming
  the exact wrong value the bug currently produces (e.g. "Bug causes this to return 4").
  There is no `test_feed.py` or notification test — Issues #2 and #4 have no pre-written
  regression coverage.

### Pattern I noticed

Every route is a thin adapter: parse input → call one service function → serialize
output. All business logic and all five bugs live in `services/`, exactly as the README
states. Service functions consistently do a "does this ID exist?" `ValueError` guard at
the top before touching related data, and routes consistently translate `ValueError` into
an HTTP error response with the same message. This makes tracing straightforward: find
the route, find its one service call, read that function top to bottom.

### Data flow — a user adds a friend's song to a playlist (working notification path)

1. `POST /playlists/<playlist_id>/songs` with `{song_id, added_by}` hits
   `add_song()` in `routes/playlists.py`.
2. The route validates presence of `song_id`/`added_by` and calls
   `notification_service.add_to_playlist(playlist_id, song_id, added_by)`.
3. `add_to_playlist` loads the `Song`, the adding `User`, and the `Playlist` (each raises
   `ValueError` → 400 if missing). If the song isn't already in the playlist, it appends
   it to `playlist.songs` (writing a row into the `playlist_entries` association table)
   and commits.
4. If the person who added the song is **not** the same person who originally shared it
   (`song.shared_by != added_by_user_id`), it calls
   `create_notification(user_id=song.shared_by, notification_type="song_added_to_playlist", body=...)`.
5. `create_notification` builds a `Notification` row and commits it. The original
   sharer will see it the next time they call `GET /users/<id>/notifications`.

This "check the actor isn't the same person as the original sharer, then call
`create_notification` with a pre-rendered body string" pattern is the one Issue #4's
fix needs to replicate in `rate_song`, which currently has no equivalent step 4/5 at all.

---

## Root Cause Analysis Entries

### Issue #1: My listening streak keeps resetting

**How I reproduced it**: `tests/test_streaks.py` already contains
`test_streak_increments_on_sunday`, which listens on a Saturday then a Sunday and
asserts the streak goes from 1 to 2. Running `pytest tests/test_streaks.py -v` before
any fix showed this test failing with `assert 1 == 2` — the streak was reset to 1
instead of incrementing. I also reproduced it independently by calling
`update_listening_streak` directly in a Python shell with two consecutive
`datetime`s (a Saturday and the following Sunday, both `tzinfo=timezone.utc`) and
observing `user.listening_streak` end at 1, not 2.

**How I found the root cause**: `routes/users.py`'s `/streak` route calls
`services.streak_service.get_streak`, which just reads `user.listening_streak` — no
logic there. The logic lives in `update_listening_streak`, which I read top to bottom.
The function computes `days_since_last = (today - last_date).days` and branches on it.
The branch for the consecutive-day case reads:
```python
elif days_since_last == 1 and today.weekday() != 6:
    user.listening_streak += 1
else:
    user.listening_streak = 1
```
The moment I saw the `today.weekday() != 6` clause bolted onto an otherwise-simple
"was it exactly one day later" check, it was clearly unrelated to the actual condition
being tested (consecutive days) — there's no reason a same-length gap should be
treated differently depending on which day of the week it lands on. That's what made
me confident this was the exact line, not just a suspicious area.

**The root cause**: Python's `datetime.weekday()` returns `0` for Monday through `6`
for Sunday. The code's condition `today.weekday() != 6` means "and today is not
Sunday." So the increment branch only runs when the gap is exactly one day **and**
today isn't a Sunday. On any Sunday, even though `days_since_last == 1` is true (the
user listened on consecutive days), the `and` clause makes the whole condition `False`,
so execution falls through to the `else` branch and the streak is reset to 1 instead of
incremented. Every week, a user's streak silently resets on Sunday even though they
listened every single day.

**My fix and side-effect check**: I removed the `and today.weekday() != 6` clause
entirely, leaving `elif days_since_last == 1:`. The docstring's own stated rule is "If
the user listened yesterday: streak increments by 1" — no day-of-week exception is
part of the intended behavior, and there's no other code path that relies on this
comparison. After the fix, all 5 tests in `test_streaks.py` pass, including
`test_streak_increments_on_sunday`. I ran the full suite (`pytest tests/`) afterward
to confirm the other two files (`test_search.py`, `test_playlists.py`) were unaffected
by this change, since they don't touch `streak_service.py` at all — they were, as
expected, unaffected (their failures are pre-existing, unrelated bugs #3/#5).

**AI usage**: I asked the assistant to explain what `datetime.weekday()` returns
compared to `isoweekday()` after I had already isolated the suspicious line myself, to
confirm my reading that `6` means Sunday under the `weekday()` convention (Monday=0).
That confirmation, plus the failing test, is what gave me confidence in the diagnosis —
not the AI guessing at the bug from the outset.

---

### Issue #5: The last song in a playlist never shows up

**How I reproduced it**: `tests/test_playlists.py::test_playlist_returns_all_songs`
seeds a playlist with 5 songs and asserts `get_playlist_songs` returns all 5. Before any
fix, `pytest tests/test_playlists.py -v` failed with `assert 4 == 5` — the comment on
that line already says "Bug causes this to return 4." I also reproduced this by calling
`playlist_service.get_playlist_songs()` directly against a real seeded playlist (7 songs
in "Late Night Vibes") and counting 6 results instead of 7.

**How I found the root cause**: `routes/playlists.py`'s `GET /playlists/<id>/songs`
route calls `playlist_service.get_playlist_songs(playlist_id)` with no other logic. I
read that function top to bottom: it loads the `Playlist`, then queries `Song` joined to
`playlist_entries` filtered by `playlist_id`, ordered ascending by `position`. That query
itself is correct — it's exactly the query the docstring describes. The very last line,
though, is `return [song.to_dict() for song in songs[:-1]]`. The `[:-1]` slice stood out
immediately against the docstring three lines above it, which explicitly says "This
function returns all songs in the playlist" — the code directly contradicts its own
documentation, which is what made me confident this one line was the entire bug, not
just a symptom of something upstream in the query.

**The root cause**: The SQL query correctly fetches every song in the playlist in
position order. But the final list comprehension iterates over `songs[:-1]` instead of
`songs` — a Python slice that drops the last element of the list. Since the songs are
already ordered by position (ascending), the dropped element is always the *last* song
in the playlist by position, regardless of how many songs the playlist has. A playlist
with 1 song returns an empty list; a playlist with 7 songs returns 6.

**My fix and side-effect check**: I changed `songs[:-1]` to `songs`, so the full
queried list is returned. I checked `test_playlist_returns_songs_in_order` (verifies
position ordering is preserved) and `test_empty_playlist_returns_empty_list` (verifies
an empty playlist doesn't error) — both pass, confirming the fix doesn't affect ordering
or the empty-playlist edge case, only the count. I also re-ran the full suite
(`pytest tests/`, 13 passed) to confirm this change didn't affect the unrelated
streak/search test files.

**AI usage**: None needed beyond reading the diff between the docstring and the code —
this bug was visible on inspection once I reached the function.

---

### Issue #4: I got notified when a friend added my song to a playlist but not when they rated it

**How I reproduced it**: There was no existing test for this, so I reproduced it
directly: in a Python shell (`with app.app_context():`), I picked a seeded song, noted
its `shared_by` user, called `services.notification_service.rate_song()` as a
*different* user rating that song, and then called `get_notifications(sharer_id)`
before and after. The notification count didn't change — rating a friend's song
produced zero new notifications for the sharer, even though the corresponding
"added to playlist" flow (`add_to_playlist`) does produce one.

**How I found the root cause**: `routes/songs.py`'s `POST /songs/<id>/rate` route calls
`notification_service.rate_song`. I opened `notification_service.py` and read
`rate_song` end to end: it validates the score, loads the `Song` and the rating
`User`, upserts a `Rating` row, commits, and returns. Nothing in that function ever
calls `create_notification`. To be sure this was actually missing and not just named
differently, I compared it line-by-line against `add_to_playlist` in the same file,
which follows the exact same shape (load song, load actor, do the actual write,
commit) but has one extra step at the end:
```python
if song.shared_by != added_by_user_id:
    create_notification(user_id=song.shared_by, notification_type="song_added_to_playlist", body=...)
```
`rate_song` has no equivalent block at all. That's what made me confident the root
cause was a missing step, not a mistyped condition — there was nothing to fix a typo
in, because the whole notify step didn't exist yet.

**The root cause**: `notification_service.py` has one shared helper,
`create_notification()`, and the pattern for using it is "after the real write commits,
check the actor isn't the song's original sharer, then call `create_notification` with a
pre-rendered body string." `add_to_playlist` follows this pattern; `rate_song` never
adopted it. This is an architectural/consistency gap — the notification system exists
and works, but a second call site that should participate in it was never wired up when
`rate_song` was written. Nothing was ever built for the reverse case: a friend rates
your song, and you never hear about it.

**My fix and side-effect check**: I added the same pattern to `rate_song`, after the
`db.session.commit()` that saves the rating: check `song.shared_by != user_id` (so
rating your own shared song doesn't self-notify) and call `create_notification` with
`notification_type="song_rated"` and a body naming the rater, the song, and the score.
I verified this manually against real seeded data (notification count went from 1 to 2,
with the correct body text). I then wrote `tests/test_notifications.py` (no such test
file existed before) covering both the notify case and the don't-notify-yourself case,
and confirmed the notify test fails against the pre-fix code (`git stash` the fix,
re-run — `assert 0 == 1` failure) and passes after. I also re-ran the full suite (15
passed) to confirm `add_to_playlist`'s existing notification behavior and the upsert
logic in `rate_song` (updating an existing rating's score) were unaffected.

**AI usage**: I asked the assistant to place `add_to_playlist` and `rate_song` side by
side and describe the structural difference between them, after I had already noticed
`rate_song` had no notification call. That comparison is what confirmed the "missing
step" framing rather than me just asserting it.

---

### Issue #2: Friends Listening Now shows people from yesterday

**How I reproduced it**: `routes/feed.py`'s `GET /feed/<user_id>/listening-now` calls
`feed_service.get_friends_listening_now`. There's no pre-written test for this, so I
reproduced it directly: I cleared one friend's (`kenji`) listening events down to a
single event, then re-ran `get_friends_listening_now(nova.id)` with that one event set
at increasing ages (20 min, 2 hours, 18 hours ago). Before any fix, kenji showed up in
nova's "Listening Now" feed at **all three** ages, including 18 hours ago — clearly not
"now" by any reasonable reading, and consistent with the seed data's own comment
("Older events (1–14 days ago) — should NOT appear in 'listening now' after fix"),
which implies they currently do.

**How I found the root cause**: I read `get_friends_listening_now` top to bottom. It
computes `cutoff = datetime.now(timezone.utc) - RECENT_THRESHOLD`, filters
`ListeningEvent.listened_at >= cutoff`, orders descending, and dedupes to one (the most
recent) event per friend. I checked the comparison operator and direction carefully —
`>=` against `now - threshold` is the correct inclusive way to express "happened within
the last `threshold`," and I confirmed with a synthetic event placed at exactly 25 hours
old that it was correctly excluded under the *original* 24-hour threshold, and one at 20
minutes old was correctly included. So the comparison logic itself has no bug. That
left exactly one place the defect could be: the value of `RECENT_THRESHOLD` itself,
defined at the top of the file as `timedelta(hours=24)`. A feature called "Listening
Now" showing anyone active within a full rolling day is a mismatch between the constant
chosen and what the feature name promises — and it's exactly the value the seed data's
"older events...should NOT appear" comment is warning about.

**The root cause**: `RECENT_THRESHOLD = timedelta(hours=24)` sets the "recent" window
for the Friends Listening Now feed to a full day. The filter and dedup logic downstream
are both correct *for whatever threshold is configured* — there's no comparison-direction
or off-by-one bug in the query itself. The bug is that 24 hours is simply the wrong
window for a feature meant to show who is listening *right now*: any friend who listened
at any point in the last 24 hours (which, depending on time of day, is very likely to
have been "yesterday" from the viewing user's perspective) is shown as currently
listening, even many hours after they stopped.

**My fix and side-effect check**: I changed `RECENT_THRESHOLD` from `timedelta(hours=24)`
to `timedelta(hours=1)`, which is consistent with the seed data's implied boundary: the
"recent" events it seeds are 10-20 minutes old (should show) and the "older" events start
at 2 hours old (should not show) — any threshold strictly between those two values
satisfies the intended behavior, and 1 hour is a clean, defensible "still an active
listening session" window. I re-verified the boundary explicitly on both sides after the
fix: an event 54 minutes old still shows, one 90 minutes old does not. I checked
`get_activity_feed` (the other function in this file) since it shares the same friend-list
lookup — it deliberately has no recency filter at all (it returns the last N events
regardless of age), so it's unaffected by this constant. Ran the full suite afterward
(15 passed) to confirm nothing else in `streak_service`/`search_service`/
`playlist_service`/`notification_service` regressed.

**AI usage**: I asked the assistant to help me reason through whether `>=` vs `>` at the
cutoff boundary could be the bug before I'd settled on the threshold-value explanation —
confirming the comparison was correct at exact boundaries (24h/25h in the original code)
is what let me rule that out and focus on the constant itself instead.

---

### Issue #3: The same song keeps showing up twice in search

**How I reproduced it — and the surprise I found**: `tests/test_search.py` already has
`test_search_no_duplicates_multi_tag_song`, with a comment saying "Should be 1, bug
causes it to be 3" for a song with 3 tags. Running it *before touching any code*, it
**passed**. I also called `search_songs()` directly against real seeded data (which has
songs with 0, 1, and 3 tags specifically to expose this bug) and hit the actual
`/songs/search` HTTP endpoint via Flask's test client — both returned exactly 1 result
per song, no duplicates, across every query I tried, including broad ones matching most
of the seeded songs at once.

At that point I had two options: conclude there was no bug to fix, or dig into *why* a
join that clearly looks like it should fan out wasn't doing so. I compiled the ORM
query's actual SQL and ran it directly against the raw SQLite connection (bypassing the
ORM's result-mapping step) to see the true row count the database returns, independent
of anything Python does with those rows afterward.

**How I found the root cause**: The raw SQL is:
```sql
SELECT song.* FROM song LEFT OUTER JOIN song_tags ON song.id = song_tags.song_id
WHERE lower(song.title) LIKE lower(?) OR lower(song.artist) LIKE lower(?)
```
Executing this directly against the database for the 3-tag song "Crown Heights Anthem"
returned **3 identical rows** — one per matching `song_tags` row, exactly the fanout
I originally expected. So the bug *is* really there at the SQL level. The reason it
doesn't surface as a symptom through `search_songs()` is that `db.session.query(Song)`
uses SQLAlchemy's legacy `Query` API, which auto-deduplicates full-entity results by
primary key when you call `.all()` — a real, documented but easy-to-miss SQLAlchemy
behavior that's specific to that particular query API (the newer `select()` +
`session.execute()` API does *not* do this automatically). That's why the pre-written
test passes despite the join doing exactly what a "duplicate results" bug report would
describe underneath.

The other thing that confirmed this was the actual, fixable defect (not a red herring):
the `.filter()` clause never references anything from the `song_tags` join — it only
checks `Song.title` and `Song.artist`. The join contributes nothing to filtering or to
the returned columns; it exists for no functional reason and only creates row-multiplication
risk.

**The root cause**: `search_songs()` joins `Song` to the `song_tags` association table
via `.outerjoin(song_tags, Song.id == song_tags.c.song_id)`, but the search filter never
uses that join — tags are separately loaded per-song via the `Song.tags` relationship
(`lazy="subquery"`) inside `to_dict()`. Because the join is on a one-to-many edge from
the join's perspective (one song row joins to N `song_tags` rows for a song with N
tags), the underlying SQL query returns N duplicate copies of any song with N ≥ 2 tags.
Today, this row multiplication is invisible to any caller that goes through
`db.session.query(...).all()`, because that specific SQLAlchemy API happens to collapse
duplicate entities by primary key before returning them — but that's an implementation
detail of one specific ORM query style, not something the code was written to rely on
intentionally (nothing in `search_songs` suggests the author knew about or was counting
on this behavior). If this query were ever rewritten to use the 2.0-style `select()` +
`session.execute()` API — a very plausible future refactor, since it's the API
SQLAlchemy's own docs now lead with — the exact "song appears N times, once per tag"
bug the test was written to guard against would reappear immediately, with the existing
test suite offering no protection because it only asserts on the current code path.

**My fix and side-effect check**: I removed the `.outerjoin(song_tags, ...)` clause
entirely, since it serves no filtering or column-selection purpose in this function —
tags are loaded independently through the `Song.tags` relationship regardless of how
`Song` itself was queried. I also removed the now-unused `song_tags` import. This
eliminates the row multiplication at the SQL level (verified: querying the raw compiled
SQL for the 3-tag song now returns exactly 1 row, not 3), rather than relying on the
ORM's incidental entity deduplication to paper over it. I confirmed `to_dict()`'s
`"tags"` list still populates correctly for the 3-tag song after the join removal
(`['rap', 'hip-hop', 'boom bap']`), since tag loading is independent of this query. I
re-ran the full suite (15 passed) to confirm no other search behavior — matching by
title, by artist, empty-query handling, 0-tag and 1-tag songs — regressed.

**AI usage**: This is the one bug where I want to flag AI usage carefully. My first
instinct (and the assistant's first hypothesis, which matched mine) was "the join causes
duplicates, add `.distinct()`." Reading the pre-written test alone would have supported
that without question. It was only by insisting on an actual HTTP-level reproduction
before writing any fix — the project brief's core discipline — that I found the
hypothesis didn't reproduce as expected, which led to the deeper (and more accurate)
finding about legacy-`Query` auto-dedup. I used the assistant to help interpret *why*
the raw-row and ORM-row counts disagreed (asking it to explain the difference between
SQLAlchemy's legacy `Query` and 2.0-style `select()` result handling), but the
disagreement itself was only found by testing, not by asking the AI to guess at the bug
up front — a good example of why the brief warns that AI is unreliable for diagnosing
bugs without first reproducing them yourself.

---
