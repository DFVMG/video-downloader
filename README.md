# #1 Video App (Mac)

*(formerly Video Downloader)*

A standalone Mac app: paste links, pick video or MP3, and they download one after another from a queue.

- **Download queue**: several downloads at once ("Download at once", default 3, up to 8); keep pasting links (Return adds each one) while others download; each keeps the settings it was added with; Remove, Clear finished, Retry failed
- YouTube, Vimeo, Twitch VODs, Dailymotion, news/sports sites, and 1,000+ more
- Finds the video stream on pages it doesn't recognise (.m3u8 / .mpd / embedded players)
- "Use sign-in from" your browser for sites you're logged in to
- Search by name and automatically pick the highest-quality upload
- Up to 4K/8K/HDR; ffmpeg built in
- **Video file** toggle: **MP4** (plays in QuickTime, Photos, iPhone, TVs; converts with the Mac's hardware encoder only when needed) or **MKV** (keeps the original streams untouched; play in VLC or IINA)
- The download engine (yt-dlp) updates itself; there's also an **Update engine** button
- **Clips tab**: browse your downloads with thumbnails and show/hide columns (length, size, file size, date); clips play right in the viewer (any format, MKV and WebM included) with play/pause, ±10 s, a seek slider and full screen; drag the divider to resize; stereo audio meter beside the picture; Open in QuickTime, Show in Finder, Convert, Rename, Move to Trash; search and sort
- **Convert tab**: batch-convert files between 28 formats (MP4, MOV, MKV, WebM, AVI, MPEG-TS, WMV, GIF, MP3, FLAC, WAV…) with 34 video and 17 audio codecs (H.264, HEVC, AV1, VP9, ProRes, DNxHR, CineForm, lossless FFV1, AAC, Opus, FLAC, ALAC, AC-3, DTS…); quality, size and frame-rate options; Mac hardware encoding. Every combination is test-encoded during the build and only working ones are offered (see `codec-test-results.txt` on each release)
- **Torrents tab**: several downloads at once (you choose how many); paste many magnet links in one go or pick several .torrent files; live progress, speed, peers and time left; pause/resume/remove; picks up where it left off after reopening; optional "stop sharing when finished" (built on libtorrent)

## Get the app
Open the **Releases** page of this repo and download `Video-Downloader-Mac.zip`.
Unzip it and drag **#1 Video App** to Applications.

First launch: macOS will block it because it isn't signed with a paid Apple certificate.
Go to System Settings → Privacy & Security → **Open Anyway**. You only need to do this once.

## How it's built
Every push to `main` builds the app on a GitHub Mac runner (`.github/workflows/build.yml`)
and publishes a new release. You can also start a build from the **Actions** tab → *Build Mac app* → *Run workflow*.

Not supported: DRM-protected services (Netflix, Hulu, Disney+, Max, Prime Video…).
Only download videos and files you own or have permission to share.
