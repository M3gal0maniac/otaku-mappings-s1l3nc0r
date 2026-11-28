# otaku-mappings

Weekly rebuilt ID mapping database (`anime_mappings.db`) for the Kodi add-on **Otaku Testing**.
Same format as the original [Otaku-Mappings](https://github.com/Goldenfreddy0703/Otaku-Mappings) database
(MAL ID as key; AniList, Kitsu, AniDB, Simkl, TVDB, TMDB, IMDb, Trakt and more), so the add-on can use it unchanged.

## What is different from the original
* Rebuilt every week by a GitHub Action (`build_mappings.py`).
* Existing filled values are **never overwritten**; only empty fields are filled in.
* Missing TVDB/TMDB IDs are looked up on TMDB by title + year (confident matches only). Doubtful matches are listed in
  [`review.md`](review.md) so a human can check them.
* `overrides.json` holds manual corrections and always wins.
* [`build_report.md`](build_report.md) shows what changed in the last build.

## Use it in Otaku Testing
In `plugin.video.otaku.testing/service.py` change the download URL in `update_mappings_db()` to
`https://github.com/<user>/otaku-mappings-s1l3nc0r/raw/refs/heads/main/anime_mappings.db`
and (optionally) the 30-day interval (`2_592_000`) to 7 days (`604_800`).

## Sources and credits
* Original Otaku-Mappings by Goldenfreddy0703 (starting point)
* [Fribb/anime-lists](https://github.com/Fribb/anime-lists)
* [Anime Offline Database](https://github.com/manami-project/anime-offline-database) (ODbL 1.0 + DbCL 1.0; titles, posters, status)
* [TMDB](https://www.themoviedb.org) - this product uses the TMDB API but is not endorsed or certified by TMDB
* Optional: [Trakt](https://trakt.tv)

The compiled database contains data from the sources above, each under its own terms.
