"""reelmint-local-mcp — a LOCAL (stdio) MCP server that DOWNLOADS a video on the
CLIENT machine, so you can hand the file to your model.

WHY LOCAL. A server/cloud MCP runs on a datacenter IP, which platforms (Instagram,
YouTube, TikTok, …) block hard. Downloading *here* uses your home/residential IP
and, optionally, your logged-in browser's cookies — so it just works where a cloud
service gets blocked. Private/followed content unlocks via the cookies.

One job: get the video onto your disk and hand back the saved PATH (plus a few
preview keyframes for a quick look). Wraps yt-dlp (download) + ffmpeg (frames).

Config via env:
    IG_COOKIES_FROM_BROWSER  browser to read cookies from (chrome|safari|firefox|
                             edge|brave). Default "chrome"; set "" to disable.
    IG_SAVE_DIR              where downloads are saved. Default ~/Downloads/reelmint-reels.
    IG_MAX_FRAMES           hard cap on returned preview keyframes. Default 8.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp.server.fastmcp import FastMCP, Image

mcp = FastMCP("reelmint-local")


class _QuietLogger:
    """yt-dlp logger that keeps ALL output off stdout — critical for a stdio MCP
    server, whose stdout carries the JSON-RPC channel. Errors go to stderr only."""

    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass

    def error(self, msg):
        print(msg, file=sys.stderr)


_COOKIES_BROWSER = (os.environ.get("IG_COOKIES_FROM_BROWSER", "chrome") or "").strip()
_MAX_FRAMES = max(1, int(os.environ.get("IG_MAX_FRAMES", "8") or "8"))
_SAVE_DIR = os.path.expanduser(os.environ.get("IG_SAVE_DIR", "~/Downloads/reelmint-reels"))


def _have(bin_name: str) -> bool:
    return shutil.which(bin_name) is not None


def _ydl_opts(out_dir: Path, use_cookies: bool) -> dict:
    """yt-dlp options: single MP4 under out_dir, quiet, optional browser cookies."""
    opts: dict = {
        "outtmpl": str(out_dir / "video.%(ext)s"),
        # Robust selector: best progressive mp4 if present, else merge best
        # video+audio (ffmpeg), else best single file.
        "format": "b[ext=mp4]/bv*+ba/b",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "restrictfilenames": True,
        "logger": _QuietLogger(),
    }
    if use_cookies and _COOKIES_BROWSER:
        # yt-dlp expects a tuple: (browser, profile?, keyring?, container?)
        opts["cookiesfrombrowser"] = (_COOKIES_BROWSER,)
    return opts


def _download(url: str, out_dir: Path) -> tuple[Path, dict]:
    """Download `url` with yt-dlp → (video_path, info_dict). Public first, then WITH
    browser cookies (to unlock private/followed content) only if that failed."""
    import yt_dlp  # type: ignore

    strategies = [False] + ([True] if _COOKIES_BROWSER else [])
    last_err: Exception | None = None
    for use_cookies in strategies:
        try:
            # Force any stray Python-level stdout writes to stderr so they can never
            # corrupt the MCP stdio JSON-RPC channel.
            with contextlib.redirect_stdout(sys.stderr):
                with yt_dlp.YoutubeDL(_ydl_opts(out_dir, use_cookies)) as ydl:
                    info = ydl.extract_info(url, download=True)
                    path = Path(ydl.prepare_filename(info))
            if not path.exists():
                # yt-dlp may have remuxed to another container.
                cands = sorted(out_dir.glob("video.*"))
                if not cands:
                    raise FileNotFoundError("yt-dlp produced no file")
                path = cands[0]
            return path, info
        except Exception as exc:  # noqa: BLE001 — fall through to the next strategy
            last_err = exc
    raise RuntimeError(f"download failed: {last_err}")


def _keyframes(video: Path, out_dir: Path, n: int) -> list[Path]:
    """Extract up to `n` evenly spaced JPEG preview keyframes with ffmpeg."""
    if not _have("ffmpeg"):
        return []
    n = max(1, min(n, _MAX_FRAMES))
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(exist_ok=True)
    # Sample 1 frame/sec, then keep n evenly spaced — robust without duration math.
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(video),
         "-vf", "fps=1", "-q:v", "3", str(frames_dir / "f_%04d.jpg")],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    got = sorted(frames_dir.glob("f_*.jpg"))
    if len(got) <= n:
        return got
    step = len(got) / n
    return [got[int(i * step)] for i in range(n)]


def _url_slug(url: str) -> str:
    """A safe filename stem from a url's last path segment (e.g. a shortcode)."""
    from urllib.parse import urlparse

    parts = [p for p in (urlparse(url).path or "").split("/") if p]
    stem = parts[-1] if parts else "video"
    return re.sub(r"[^A-Za-z0-9_-]", "_", stem)[:40] or "video"


def _summary(url: str, info: dict, dest: Path, n_frames: int) -> str:
    up = (info.get("uploader") or info.get("channel") or "").strip()
    dur = info.get("duration")
    lines = [
        f"Downloaded: {url}",
        f"By: @{up}" if up else "",
        f"Duration: {dur}s" if dur else "",
        "",
        f"SAVED FILE: {dest}",
        "→ Drag this .mp4 into your MCP client to process it.",
        "",
        f"KEYFRAMES: {n_frames} attached below for a quick look.",
    ]
    return "\n".join(l for l in lines if l)


@mcp.tool()
def download_video(url: str, frames: int = 6) -> list:
    """DOWNLOAD a video (Instagram / YouTube / TikTok / any yt-dlp url) to a local
    FILE on THIS machine and return its saved PATH — plus a few keyframe images for
    a quick look. Runs from your residential IP with optional logged-in browser
    cookies, so it reaches content a cloud service can't. `frames` = preview count."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("pass a full http(s) URL")
    os.makedirs(_SAVE_DIR, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="dl-") as tmp:
        tmpdir = Path(tmp)
        video, info = _download(url, tmpdir)
        ext = video.suffix or ".mp4"
        dest = Path(_SAVE_DIR) / f"{_url_slug(url)}{ext}"
        i = 1
        while dest.exists():  # never clobber a previous download
            dest = Path(_SAVE_DIR) / f"{_url_slug(url)}_{i}{ext}"
            i += 1
        shutil.move(str(video), str(dest))
        frame_paths = _keyframes(dest, tmpdir, frames)  # best-effort; [] if no ffmpeg
        out: list = [_summary(url, info, dest, len(frame_paths))]
        for fp in frame_paths:
            try:
                out.append(Image(data=fp.read_bytes(), format="jpeg"))
            except Exception:
                pass
        return out


@mcp.tool()
def status() -> dict:
    """Report whether the toolchain is ready — yt-dlp + ffmpeg installed — and the
    active cookie/save config. Call this first if a download fails."""
    try:
        import yt_dlp  # type: ignore
        ydl_ver = getattr(yt_dlp.version, "__version__", "installed")
    except Exception:
        ydl_ver = None
    return {
        "yt_dlp": ydl_ver,
        "ffmpeg": _have("ffmpeg"),
        "cookies_from_browser": _COOKIES_BROWSER or "(disabled)",
        "save_dir": _SAVE_DIR,
        "ready": bool(ydl_ver) and _have("ffmpeg"),
    }


if __name__ == "__main__":
    mcp.run()
