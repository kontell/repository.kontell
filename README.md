# Kontell Kodi Repository

Kodi addon repository for:

- [Kofin](https://github.com/kontell/plugin.video.kofin) - Jellyfin client for movies, shows & music with seamless Kodi integration (0.29, the SQL build);
- [Kofin Lyrics](https://github.com/kontell/script.kofin.lyrics) - Jellyfin lyrics via Kofin (Kodi 21 Omega);
- [Kofin PVR](https://github.com/kontell/pvr.kofin) - PVR client for Jellyfin Live TV;
- [Kotome](https://github.com/kontell/plugin.audio.kotome) - Client for AudioBookShelf;
- [InputStream.Tempo](https://github.com/kontell/inputstream.tempo) - Fork of inputstream.ffmpegdirect with playback speed adjustment;
- [Contuary](https://github.com/kontell/skin.contuary) - Light mod of default Estuary skin with icons-only main menu;
- [script.skin.contuary](https://github.com/kontell/script.skin.contuary/) - Helper script for skin.contuary to adjust the res (scales the UI for bigger screens);
- [Restore Music Queue](https://github.com/kontell/script.music.restore) - A program add-on to restore music to previous play states;
- [script.embuary.info](https://github.com/kontell/script.embuary.info/) - TMDB information provider integrated with estuary/ contuary.

## Installation

### Option 1: Add as a file source

1.  In Kodi, go to: Settings → File Manager → Add source
2.  Enter the URL: `https://kontell.github.io/repository.kontell/`
3.  Name it (e.g. `Kontell`) and click OK
4.  Go to: Add-ons → Install from zip file → Kontell
5.  Select `repository.kontell-1.0.3.zip` and install it
6.  Go to: Add-ons → Install from repository → Kontell Repository

### Option 2: Manual download

1.  Download the repository installer: [repository.kontell-1.0.3.zip](https://kontell.github.io/repository.kontell/repository.kontell-1.0.3.zip)
2.  In Kodi, go to: Add-ons → Install from zip file
3.  Browse to the downloaded zip and install it
4.  Go to: Add-ons → Install from repository → Kontell Repository

The repository provides the correct build for your platform and Kodi version automatically. On Kodi 23, install version 1.0.3 or later of the repository; earlier versions list nothing there.

Kofin 1.x and Kofin Lyrics for Kodi 22 Piers are in the official Kodi add-on repository; install them from there.

### Development repository

[repository.kontell.dev-1.0.2.zip](https://kontell.github.io/repository.kontell/repository.kontell.dev-1.0.2.zip). On Kodi 23, use 1.0.1 or later.

It serves pre-releases, and Kofin 1.x and Kofin Lyrics for Kodi 22 and later, releases included.

## Jellyfin server plugins

This site also hosts a **Jellyfin plugin repository**:

- [Kofin Sync Queue](https://github.com/kontell/jellyfin-plugin-kofinsyncqueue) - a typed change queue that lets offline Kodi boxes catch up with minimal traffic;
- [Jellyfin SyncPlay v2](https://github.com/kontell/jellyfin-plugin-syncplayv2) - backwards compatible SyncPlay enhancement plugin;
- [Comseg](https://github.com/kontell/jellyfin-plugin-comseg) - commercial breaks in DVR recordings as media segments, found with Comskip while they record and once they finish.

To install:

1.  In Jellyfin, go to: Dashboard → Plugins → Repositories → **+**
2.  Add a repository with the URL: `https://repository.kontell.workers.dev/jellyfin/manifest.json`
3.  Go to: Dashboard → Plugins → Catalog, install **Kofin Sync Queue**, and restart the server.
