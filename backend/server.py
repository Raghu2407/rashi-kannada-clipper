#!/usr/bin/env python3
"""
Kannada Clipper Backend Server (Zero-dependency Python stdlib + ffmpeg + Sarvam AI API)
"""

import json
import mimetypes
import os
import re
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = BASE_DIR / "web"
UPLOADS_DIR = BASE_DIR / "uploads"
CLIPS_DIR = BASE_DIR / "clips"

UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
CLIPS_DIR.mkdir(parents=True, exist_ok=True)

SARVAM_STT_URL = "https://api.sarvam.ai/speech-to-text"
SARVAM_CHAT_URL = "https://api.sarvam.ai/v1/chat/completions"


def get_ssl_context() -> ssl.SSLContext:
    mac_ca = "/etc/ssl/cert.pem"
    if os.path.exists(mac_ca):
        return ssl.create_default_context(cafile=mac_ca)
    return ssl.create_default_context()


SSL_CTX = get_ssl_context()


def get_api_key(provided: str | None = None) -> str:
    if provided and provided.strip():
        return provided.strip()
    return os.environ.get("SARVAM_API_KEY", "").strip()


def probe_duration(media_path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0


def extract_wav(media_path: Path, wav_path: Path) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(media_path),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        "-ac",
        "1",
        str(wav_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg audio extraction failed: {res.stderr[-400:]}")


def download_from_url(url: str, job_id: str) -> Path:
    if not shutil.which("yt-dlp"):
        raise RuntimeError("yt-dlp is not installed. Run `brew install yt-dlp` in Terminal to enable YouTube/Instagram links.")
    out_template = str(UPLOADS_DIR / f"{job_id}_%(title).40s.%(ext)s")
    cmd = [
        "yt-dlp",
        "--extractor-args",
        "youtube:player_client=android,web",
        "-f",
        "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/b",
        "--concurrent-fragments",
        "4",
        "--merge-output-format",
        "mp4",
        "-o",
        out_template,
        url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to download URL: {res.stderr[-400:]}")
    matches = sorted(UPLOADS_DIR.glob(f"{job_id}_*"))
    if not matches:
        raise RuntimeError("Download succeeded but output file was not found.")
    return matches[0]


def call_sarvam_stt(wav_path: Path, api_key: str, language_code: str = "kn-IN", model: str = "saarika:v2.5") -> dict:
    boundary = f"----SarvamBoundary{uuid.uuid4().hex}"
    fields = {
        "model": model,
        "language_code": language_code,
        "with_timestamps": "true",
    }

    body_parts: list[bytes] = []
    for k, v in fields.items():
        body_parts.append(f"--{boundary}\r\n".encode())
        body_parts.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())

    file_bytes = wav_path.read_bytes()
    body_parts.append(f"--{boundary}\r\n".encode())
    body_parts.append(
        f'Content-Disposition: form-data; name="file"; filename="{wav_path.name}"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode()
    )
    body_parts.append(file_bytes)
    body_parts.append(f"\r\n--{boundary}--\r\n".encode())

    body = b"".join(body_parts)
    req = urllib.request.Request(
        SARVAM_STT_URL,
        data=body,
        method="POST",
        headers={
            "api-subscription-key": api_key,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=120, context=SSL_CTX) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Sarvam STT error ({e.code}): {err_body}")


def normalize_segments(stt_data: dict, total_duration: float, offset: float = 0.0) -> list[dict]:
    """Convert Sarvam STT timestamps into [{start, end, text}] segments."""
    timestamps = stt_data.get("timestamps") or {}
    words = timestamps.get("words") or []
    starts = timestamps.get("start_time_seconds") or []
    ends = timestamps.get("end_time_seconds") or []

    if words and starts and ends and len(words) == len(starts) == len(ends):
        segments = []
        cur_words: list[str] = []
        seg_start = starts[0]
        for i, w in enumerate(words):
            cur_words.append(w)
            is_last = i == len(words) - 1
            gap = (starts[i + 1] - ends[i]) if not is_last else 0.0
            if is_last or len(cur_words) >= 8 or gap > 0.6 or w.endswith((".", "?", "!", "।")):
                segments.append(
                    {
                        "start": round(float(seg_start) + offset, 2),
                        "end": round(float(ends[i]) + offset, 2),
                        "text": " ".join(cur_words).strip(),
                    }
                )
                cur_words = []
                if not is_last:
                    seg_start = starts[i + 1]
        return segments

    transcript = (stt_data.get("transcript") or "").strip()
    if not transcript:
        return []
    return [{"start": round(offset, 2), "end": round(offset + (total_duration or 10.0), 2), "text": transcript}]


def transcribe_chunked(
    wav_path: Path,
    duration: float,
    api_key: str,
    language_code: str = "kn-IN",
    model: str = "saarika:v2.5",
) -> tuple[str, list[dict]]:
    """Split audio into <=25s chunks (Sarvam sync STT limit is 30s) and merge transcripts/timestamps."""
    chunk_sec = 25.0
    if duration > 0 and duration <= chunk_sec:
        stt_data = call_sarvam_stt(wav_path, api_key=api_key, language_code=language_code, model=model)
        return (stt_data.get("transcript") or "").strip(), normalize_segments(stt_data, duration, 0.0)

    chunk_pattern = wav_path.parent / f"{wav_path.stem}_chunk_%03d.wav"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(wav_path),
        "-f",
        "segment",
        "-segment_time",
        str(int(chunk_sec)),
        "-c",
        "copy",
        str(chunk_pattern),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg chunking failed: {res.stderr[-400:]}")

    chunks = sorted(wav_path.parent.glob(f"{wav_path.stem}_chunk_*.wav"))

    def process_chunk(args: tuple[int, Path]) -> tuple[str, list[dict]]:
        idx, chunk_path = args
        offset = idx * chunk_sec
        chunk_dur = probe_duration(chunk_path) or chunk_sec
        stt_data = call_sarvam_stt(chunk_path, api_key=api_key, language_code=language_code, model=model)
        t = (stt_data.get("transcript") or "").strip()
        segs = normalize_segments(stt_data, chunk_dur, offset=offset)
        return t, segs

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(process_chunk, enumerate(chunks)))

    all_transcripts = [t for t, _ in results if t]
    all_segments = [s for _, segs in results for s in segs]

    return " ".join(all_transcripts), all_segments


def call_sarvam_highlights(transcript: str, segments: list[dict], api_key: str, max_clips: int = 5) -> list[dict]:
    seg_lines = "\n".join(f"[{s['start']:.2f}s - {s['end']:.2f}s] {s['text']}" for s in segments)
    prompt = (
        "You are an expert Kannada short-form video editor (Reels/Shorts).\n"
        f"Analyze the following timestamped Kannada transcript and suggest up to {max_clips} engaging highlight clips.\n"
        "Return ONLY valid JSON: a list of objects with keys: "
        '"title" (short Kannada/English title), "hook" (why it grabs attention), '
        '"start" (number in seconds), "end" (number in seconds).\n\n'
        f"Transcript:\n{seg_lines or transcript}"
    )

    payload = json.dumps(
        {
            "model": "sarvam-105b",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        SARVAM_CHAT_URL,
        data=payload,
        method="POST",
        headers={
            "api-subscription-key": api_key,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Sarvam Chat error ({e.code}): {err_body}")

    msg = data["choices"][0]["message"]
    content = msg.get("content") or msg.get("reasoning_content") or ""
    if not isinstance(content, str) or not content.strip():
        return []
    match = re.search(r"\[.*\]", content, re.DOTALL)
    if not match:
        return []
    try:
        clips = json.loads(match.group(0))
        return [
            {
                "title": str(c.get("title", "Highlight")),
                "hook": str(c.get("hook", "")),
                "start": float(c.get("start", 0)),
                "end": float(c.get("end", 10)),
            }
            for c in clips
            if float(c.get("end", 0)) > float(c.get("start", 0))
        ]
    except Exception:
        return []


def format_srt_time(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(segments: list[dict], clip_start: float, clip_end: float, srt_path: Path) -> bool:
    lines = []
    idx = 1
    for seg in segments:
        s = max(clip_start, float(seg["start"]))
        e = min(clip_end, float(seg["end"]))
        if e <= s:
            continue
        lines.append(f"{idx}\n{format_srt_time(s - clip_start)} --> {format_srt_time(e - clip_start)}\n{seg['text']}\n")
        idx += 1
    if not lines:
        return False
    srt_path.write_text("\n".join(lines), encoding="utf-8")
    return True


def parse_multipart(headers, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    content_type = headers.get("Content-Type", "")
    m = re.search(r"boundary=([^\s;]+)", content_type)
    if not m:
        raise ValueError("Missing multipart boundary")
    boundary = m.group(1).strip('"').encode()
    parts = body.split(b"--" + boundary)
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in parts[1:]:
        if part.startswith(b"--"):
            break
        part = part.lstrip(b"\r\n")
        if b"\r\n\r\n" not in part:
            continue
        raw_headers, content = part.split(b"\r\n\r\n", 1)
        if content.endswith(b"\r\n"):
            content = content[:-2]
        header_text = raw_headers.decode("utf-8", errors="replace")
        name_m = re.search(r'name="([^"]+)"', header_text)
        if not name_m:
            continue
        name = name_m.group(1)
        file_m = re.search(r'filename="([^"]*)"', header_text)
        if file_m and file_m.group(1):
            files[name] = (Path(file_m.group(1)).name, content)
        else:
            fields[name] = content.decode("utf-8", errors="replace")
    return fields, files


class ClipperHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def _send_json(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve_file(self, file_path: Path):
        if not file_path.exists() or not file_path.is_file():
            self._send_json(404, {"error": "File not found"})
            return
        ctype, _ = mimetypes.guess_type(str(file_path))
        ctype = ctype or "application/octet-stream"
        size = file_path.stat().st_size
        range_header = self.headers.get("Range")

        if range_header and range_header.startswith("bytes="):
            start_s, _, end_s = range_header[6:].partition("-")
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
            end = min(end, size - 1)
            length = end - start + 1
            self.send_response(206)
            self._cors_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(length))
            self.end_headers()
            with file_path.open("rb") as f:
                f.seek(start)
                self.wfile.write(f.read(length))
            return

        data = file_path.read_bytes()
        self.send_response(200)
        self._cors_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path == "/api/health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "ffmpeg": True,
                    "has_env_api_key": bool(os.environ.get("SARVAM_API_KEY")),
                },
            )
            return
        if path.startswith("/media/"):
            self._serve_file(UPLOADS_DIR / Path(path[len("/media/") :]).name)
            return
        if path.startswith("/clips/"):
            self._serve_file(CLIPS_DIR / Path(path[len("/clips/") :]).name)
            return

        rel = "index.html" if path == "/" else path.lstrip("/")
        target = (WEB_DIR / rel).resolve()
        if not str(target).startswith(str(WEB_DIR.resolve())):
            self._send_json(403, {"error": "Forbidden"})
            return
        self._serve_file(target)

    def do_POST(self):
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)

        try:
            if path == "/api/transcribe":
                fields, files = parse_multipart(self.headers, body)
                api_key = get_api_key(fields.get("api_key"))
                if not api_key:
                    self._send_json(400, {"error": "Missing Sarvam API key. Set SARVAM_API_KEY or enter it in the UI."})
                    return
                if "file" not in files:
                    self._send_json(400, {"error": "No media file uploaded."})
                    return

                orig_name, file_bytes = files["file"]
                job_id = uuid.uuid4().hex[:10]
                safe_name = f"{job_id}_{re.sub(r'[^a-zA-Z0-9._-]', '_', orig_name)}"
                media_path = UPLOADS_DIR / safe_name
                media_path.write_bytes(file_bytes)

                duration = probe_duration(media_path)
                wav_path = UPLOADS_DIR / f"{job_id}.wav"
                extract_wav(media_path, wav_path)

                transcript, segments = transcribe_chunked(
                    wav_path,
                    duration=duration,
                    api_key=api_key,
                    language_code=fields.get("language_code", "kn-IN"),
                    model=fields.get("model", "saarika:v2.5"),
                )
                self._send_json(
                    200,
                    {
                        "job_id": job_id,
                        "filename": safe_name,
                        "media_url": f"/media/{safe_name}",
                        "duration": duration,
                        "transcript": transcript,
                        "segments": segments,
                    },
                )
                return

            if path == "/api/transcribe-url":
                data = json.loads(body.decode("utf-8"))
                url = (data.get("url") or "").strip()
                if not url:
                    self._send_json(400, {"error": "Missing YouTube or Instagram URL."})
                    return
                api_key = get_api_key(data.get("api_key"))
                if not api_key:
                    self._send_json(400, {"error": "Missing Sarvam API key. Set SARVAM_API_KEY or enter it in the UI."})
                    return

                job_id = uuid.uuid4().hex[:10]
                media_path = download_from_url(url, job_id)
                duration = probe_duration(media_path)
                wav_path = UPLOADS_DIR / f"{job_id}.wav"
                extract_wav(media_path, wav_path)

                transcript, segments = transcribe_chunked(
                    wav_path,
                    duration=duration,
                    api_key=api_key,
                    language_code=data.get("language_code", "kn-IN"),
                    model=data.get("model", "saarika:v2.5"),
                )
                self._send_json(
                    200,
                    {
                        "job_id": job_id,
                        "filename": media_path.name,
                        "media_url": f"/media/{quote(media_path.name)}",
                        "duration": duration,
                        "transcript": transcript,
                        "segments": segments,
                    },
                )
                return

            if path == "/api/highlights":
                data = json.loads(body.decode("utf-8"))
                api_key = get_api_key(data.get("api_key"))
                if not api_key:
                    self._send_json(400, {"error": "Missing Sarvam API key."})
                    return
                clips = call_sarvam_highlights(
                    data.get("transcript", ""),
                    data.get("segments", []),
                    api_key=api_key,
                    max_clips=int(data.get("max_clips", 5)),
                )
                self._send_json(200, {"highlights": clips})
                return

            if path == "/api/clip":
                data = json.loads(body.decode("utf-8"))
                filename = Path(data["filename"]).name
                media_path = UPLOADS_DIR / filename
                if not media_path.exists():
                    self._send_json(404, {"error": "Source media not found."})
                    return
                start = float(data["start"])
                end = float(data["end"])
                if end <= start:
                    self._send_json(400, {"error": "End time must be greater than start time."})
                    return

                clip_id = uuid.uuid4().hex[:8]
                ext = media_path.suffix or ".mp4"
                out_name = f"clip_{clip_id}{ext}"
                out_path = CLIPS_DIR / out_name
                srt_name = f"clip_{clip_id}.srt"
                srt_path = CLIPS_DIR / srt_name

                burn = bool(data.get("burn_subtitles", False))
                has_srt = write_srt(data.get("segments", []), start, end, srt_path)

                cmd = [
                    "ffmpeg",
                    "-y",
                    "-ss",
                    f"{start:.3f}",
                    "-to",
                    f"{end:.3f}",
                    "-i",
                    str(media_path),
                ]
                if burn and has_srt and ext.lower() in {".mp4", ".mov", ".mkv", ".webm"}:
                    has_libass = " subtitles " in subprocess.run(
                        ["ffmpeg", "-filters"], capture_output=True, text=True
                    ).stdout
                    if has_libass:
                        cmd += [
                            "-vf",
                            f"subtitles={srt_name}",
                            "-c:a",
                            "aac",
                        ]
                    else:
                        cmd += ["-i", srt_name, "-c", "copy", "-c:s", "mov_text"]
                else:
                    cmd += ["-c", "copy"]
                cmd.append(str(out_path))

                res = subprocess.run(cmd, cwd=str(CLIPS_DIR), capture_output=True, text=True)
                if res.returncode != 0:
                    raise RuntimeError(f"ffmpeg clip failed: {res.stderr[-400:]}")

                self._send_json(
                    200,
                    {
                        "clip_url": f"/clips/{out_name}",
                        "srt_url": f"/clips/{srt_name}" if has_srt else None,
                        "filename": out_name,
                    },
                )
                return

            self._send_json(404, {"error": "Unknown endpoint"})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})


def main():
    port = int(os.environ.get("PORT", "8765"))
    host = os.environ.get("HOST", "0.0.0.0")
    server = ThreadingHTTPServer((host, port), ClipperHandler)
    print(f"Kannada Clipper server running at http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
