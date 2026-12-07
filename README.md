# Meridian Watch data

Public data for the Meridian Watch app.

- **Live event feed:** `events.json` on the `data` branch, rebuilt every 15 minutes by the *Update live event feed* workflow from the [GDELT Project](https://www.gdeltproject.org) 2.0 Event Database.
  App URL: `https://raw.githubusercontent.com/atplaydin-web/meridian-watch-data/data/events.json`
- **Privacy policy:** `privacy.html`, published with GitHub Pages at `https://atplaydin-web.github.io/meridian-watch-data/privacy.html`

## How the feed is built

`scripts/gdelt_pipeline.py` (Python standard library only):

1. Downloads each 15-minute GDELT export file published since the last run (the first run backfills 72 hours).
2. Keeps violent-conflict events only (CAMEO root codes 18, 19 and 20, QuadClass 4) located at city or province level in Ukraine and western Russia, the Middle East, Yemen and the Red Sea, East Africa, and Myanmar.
3. Maps CAMEO codes to the app's categories, sharpened by keywords in the article URL (missile, drone, shelling and so on), and builds a headline from the article URL.
4. Merges reports of the same type, within about 10 km and 6 hours, into one event, and scores confidence by the number of distinct news outlets.
5. Keeps 30 days of multi-source events and 48 hours of single-source events, capped at 6,000.

GDELT is machine-coded from worldwide news, so individual events can be misplaced or misread. The app shows each event's sources so readers can check.

## Feed format

```json
{
  "updated": "2026-12-07T08:30:00Z",
  "count": 1234,
  "events": [
    {
      "id": "g1234567890",
      "theatre": "ukraine",
      "category": "missile",
      "title": "Russian Missile Strike Hits Kharkiv Apartment Block",
      "place": "Kharkiv",
      "lat": 49.9935, "lon": 36.2304,
      "precision": "exact",
      "time": "2026-12-07T07:00:00Z",
      "confidence": 0.74,
      "sources": [{ "name": "reuters.com", "url": "https://..." }],
      "summary": "..."
    }
  ]
}
```

Run it manually from **Actions → Update live event feed → Run workflow**.
