# Video Downloader (Mac)

A standalone Mac app: paste a link, pick video or MP3, click Download.

- YouTube, Vimeo, Twitch VODs, Dailymotion, news/sports sites, and 1,000+ more
- Finds the video stream on pages it doesn't recognise (.m3u8 / .mpd / embedded players)
- "Use sign-in from" your browser for sites you're logged in to
- Search by name and automatically pick the highest-quality upload
- Up to 4K/8K/HDR; ffmpeg built in
- **Video file** toggle: **MP4** (plays in QuickTime, Photos, iPhone, TVs; converts with the Mac's hardware encoder only when needed) or **MKV** (keeps the original streams untouched; play in VLC or IINA)
- The download engine (yt-dlp) updates itself; there's also an **Update engine** button
- **Torrents tab**: add a magnet link, a .torrent file or a link to one; live progress, speed, peers and time left; pause/resume/remove; picks up where it left off after reopening; optional "stop sharing when finished" (built on libtorrent)

## Get the app
Open the **Releases** page of this repo and download `Video-Downloader-Mac.zip`.
Unzip it and drag **Video Downloader** to Applications.

First launch: macOS will block it because it isn't signed with a paid Apple certificate.
Go to System Settings → Privacy & Security → **Open Anyway**. You only need to do this once.

## How it's built
Every push to `main` builds the app on a GitHub Mac runner (`.github/workflows/build.yml`)
and publishes a new release. You can also start a build from the **Actions** tab → *Build Mac app* → *Run workflow*.

Not supported: DRM-protected services (Netflix, Hulu, Disney+, Max, Prime Video…).
Only download videos and files you own or have permission to share.
