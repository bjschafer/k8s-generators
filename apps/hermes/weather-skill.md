---
name: weather
description: Weather forecasts and alerts for home or anywhere in the US, and the snow notification. Use for "will it rain", "when will it snow next", "how cold tonight", weather alerts, or changing when he's told about snow.
---

# Weather

Use home unless he names a place. Look its location up every time, and never guess it from memory:

```sh
curl -sS "$HOMELAB/hass/api/states/zone.home" |
  jq -r '.attributes | "\(.latitude * 100 | round / 100),\(.longitude * 100 | round / 100)"'
```

Send those rounded coordinates only to the two services below. Give the answer for "home", without the coordinates.

- **The next 7 days, and alerts:** the National Weather Service. Send `-A "hermes (hermes.cmdcentral.xyz)"`. `https://api.weather.gov/points/<lat>,<lon>` returns the URLs for `forecast`, `forecastHourly` and `forecastGridData` under `properties`. Always check `https://api.weather.gov/alerts/active?point=<lat>,<lon>` too, and mention an alert that matters to the question. In `forecastGridData`, `snowfallAmount` is in millimetres per period.
- **Days 8 to 16, or outside the US:** `https://api.open-meteo.com/v1/forecast?latitude=<lat>&longitude=<lon>&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,snowfall_sum&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch&timezone=auto&forecast_days=16`. Past a week, call it a hint and don't give amounts as if they're settled.

If the two disagree within 7 days, go with the National Weather Service. Use Fahrenheit and inches. If one doesn't answer, say which.

## Snow notification

The cron job `Snow watch` runs `snow_watch.py` at 7 AM and 5 PM. It messages the Alerts topic when an inch or more is forecast in the next three days or a winter weather alert is issued, and again only if the forecast changes a lot. You can pause, resume or reschedule it with `cronjob` when he asks. The script comes from git, so a different threshold goes on the wishlist. Don't create a second job for snow.
