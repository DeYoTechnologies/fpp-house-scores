# fpp-house-scores

FPP plugin: live college scores on a 36x38 window matrix (FPP Pixel Overlay Model) with whole-house
celebrations. Tracks Utah football, Kentucky and Utah State men's basketball via ESPN's public scoreboard feed.

- Starts by itself after fppd starts (`scripts/postStart.sh`), polls ESPN (15 s live, 10 min idle).
- Window score: `PUT /api/overlays/model/<model>/data` (per-pixel fallback for older FPP).
- Celebrations: plays the playlist `Sports - <name>` (e.g. `Sports - utah_fb_td`) via Insert Playlist Immediate
  inside house hours; otherwise a window-only flash.
- Settings + status: FPP UI -> Status -> House Scores. Config: `/home/fpp/media/config/house-scores.json`.
- Log: `/home/fpp/media/logs/house-scores.log`.

Install: FPP -> Content Setup -> Plugin Manager -> "Retrieve Plugin Info" with
`https://raw.githubusercontent.com/deyotay/fpp-house-scores/main/pluginInfo.json`.
