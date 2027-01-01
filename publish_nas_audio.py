"""Upload published SciencePodcast MP3s to the Tailscale NAS, verify HTTP 200/206, and optionally prune local audio."""

import argparse
import json
import subprocess
import urllib.request
from datetime import date as calendar_date
from pathlib import Path


ROOT = Path(__file__).resolve().parent
PODCASTS_DIR = ROOT / "podcasts"
PARTS_DIR = ROOT / "parts"
CATALOG_PATH = ROOT / "episodes_catalog.json"
SSH_HOST = "chanlaze-nas"
REMOTE_DIR = "/volume1/NAS/SciencePodcast"
LOCAL_HTTP_BASE = "http://127.0.0.1:8099"
TAILSCALE_AUDIO_BASE = "https://chanlazenewnas.tail024a28.ts.net/sciencepodcast"
TAILSCALE_BIN = "/var/packages/Tailscale/target/bin/tailscale"
RAW_AUDIO_EXTS = (".webm", ".m4a", ".opus", ".mp3", ".mp4")


def load_catalog() -> dict[str, dict]:
    if CATALOG_PATH.is_file():
        return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    return {}


def local_published_audio_files(catalog: dict[str, dict]) -> list[Path]:
    combined_dates = {
        p.stem.removeprefix("science-combined-")
        for p in PODCASTS_DIR.glob("science-combined-*.mp3")
    } | {d for d, e in catalog.items() if e.get("series") == "combined"}
    files: list[Path] = []
    for p in sorted(PODCASTS_DIR.glob("science-*.mp3")):
        if p.stem.startswith("science-combined-"):
            files.append(p)
        else:
            ep_date = p.stem.removeprefix("science-frontier-").removeprefix("science-memoir-")
            if ep_date not in combined_dates:
                files.append(p)
    return files


def remote_file_sizes() -> dict[str, int]:
    script = (
        f"import json, os\n"
        f"d = {REMOTE_DIR!r}\n"
        "print(json.dumps({f: os.path.getsize(os.path.join(d, f)) "
        "for f in os.listdir(d) if f.endswith('.mp3')} if os.path.isdir(d) else {}))\n"
    )
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", SSH_HOST, "python3", "-"],
        input=script,
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )
    return json.loads(res.stdout.strip() or "{}")


def upload_mp3(local_path: Path) -> None:
    name = local_path.name
    remote_tmp = f"{REMOTE_DIR}/.uploading-{name}"
    remote_final = f"{REMOTE_DIR}/{name}"
    with local_path.open("rb") as fh:
        res = subprocess.run(
            [
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", SSH_HOST,
                f"mkdir -p {REMOTE_DIR} && cat > {remote_tmp} && chmod 644 {remote_tmp} && mv -f {remote_tmp} {remote_final}",
            ],
            stdin=fh,
            capture_output=True,
        )
    if res.returncode != 0:
        raise RuntimeError(f"SSH upload failed for {name}: {res.stderr.decode('utf-8', errors='replace')}")
    print(f"Uploaded {name} ({local_path.stat().st_size} bytes)")


def verify_on_nas(expected: dict[str, int]) -> None:
    verify_py = f"""
import subprocess, urllib.error, urllib.request

serve_out = subprocess.run([{TAILSCALE_BIN!r}, "serve", "status"], capture_output=True, text=True, check=True).stdout
assert "/sciencepodcast" in serve_out and "127.0.0.1:8099" in serve_out, f"Unexpected tailscale serve status: {{serve_out}}"

try:
    urllib.request.urlopen({LOCAL_HTTP_BASE + "/"!r}, timeout=10)
    raise AssertionError("Expected HTTP 403 on directory root")
except urllib.error.HTTPError as exc:
    assert exc.code == 403, f"Expected HTTP 403 on root, got {{exc.code}}"

expected = {expected!r}
for name, size in sorted(expected.items()):
    url = f"{LOCAL_HTTP_BASE}/{{name}}"
    head_req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(head_req, timeout=15) as resp:
        cl = int(resp.headers.get("Content-Length", "0"))
        assert resp.status == 200 and cl == size, f"{{name}}: status={{resp.status}} len={{cl}} != {{size}}"
    range_req = urllib.request.Request(url, headers={{"Range": "bytes=0-1023"}})
    with urllib.request.urlopen(range_req, timeout=15) as resp:
        chunk = resp.read()
        assert resp.status == 206 and len(chunk) == 1024 and chunk[:3] == b"ID3", (
            f"{{name}}: range status={{resp.status}} len={{len(chunk)}} magic={{chunk[:4]!r}}"
        )
print(f"NAS_VERIFIED_OK count={{len(expected)}}")
"""
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", SSH_HOST, "python3", "-"],
        input=verify_py.encode("utf-8"),
        capture_output=True,
    )
    out = res.stdout.decode("utf-8", errors="replace").strip()
    err = res.stderr.decode("utf-8", errors="replace").strip()
    if out:
        print(out)
    if res.returncode != 0:
        raise RuntimeError(f"NAS verification failed: {err or out}")


def prune_local_audio(catalog: dict[str, dict], verified_names: set[str]) -> None:
    """Remove local MP3s, ffmetadata/concat temp files, and raw parts audio for NAS-verified episodes.

    Keeps local files for recent (<14 days) single-series episodes so build_combined.py can still
    combine them if the matching series arrives later. Always preserves parts/*.info.json.
    """
    today = calendar_date.today()
    safe_dates: set[str] = set()
    for ep_date, entry in catalog.items():
        if entry.get("filename") not in verified_names:
            continue
        age_days = (today - calendar_date.fromisoformat(ep_date)).days
        if entry.get("series") == "combined" or age_days >= 14:
            safe_dates.add(ep_date)

    removed_bytes = 0
    removed_files = 0
    for ep_date in sorted(safe_dates):
        for pattern in (
            f"science-combined-{ep_date}.mp3",
            f"science-frontier-{ep_date}.mp3",
            f"science-memoir-{ep_date}.mp3",
            f"combined-{ep_date}.ffmetadata",
            f"memoir-{ep_date}.ffmetadata",
            f"{ep_date}.ffmetadata",
            f"{ep_date}.concat.txt",
        ):
            target = PODCASTS_DIR / pattern
            if target.is_file():
                removed_bytes += target.stat().st_size
                target.unlink()
                removed_files += 1
        for path in list(PARTS_DIR.glob(f"*{ep_date}*")):
            if path.is_file() and path.suffix.lower() in RAW_AUDIO_EXTS:
                removed_bytes += path.stat().st_size
                path.unlink()
                removed_files += 1
    print(f"PRUNED_LOCAL_AUDIO files={removed_files} freed={removed_bytes / 1024**2:.1f} MiB safe_dates={len(safe_dates)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload and verify SciencePodcast MP3s on Tailscale NAS.")
    parser.add_argument("--prune-local", action="store_true", help="Remove local duplicate MP3s and raw parts audio after NAS verification.")
    args = parser.parse_args()

    catalog = load_catalog()
    local_files = local_published_audio_files(catalog)
    existing = remote_file_sizes()
    uploaded = 0
    for path in local_files:
        size = path.stat().st_size
        if existing.get(path.name) == size:
            continue
        upload_mp3(path)
        uploaded += 1

    expected: dict[str, int] = {entry["filename"]: int(entry["size"]) for entry in catalog.values()}
    for path in local_files:
        expected[path.name] = path.stat().st_size
    if not expected:
        raise RuntimeError("No published episodes found in episodes_catalog.json or podcasts/")

    verify_on_nas(expected)
    if args.prune_local:
        prune_local_audio(catalog, set(expected))
    print(f"SYNC_COMPLETE total={len(expected)} uploaded={uploaded}")


if __name__ == "__main__":
    main()
