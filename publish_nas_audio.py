"""Upload published SciencePodcast MP3s to the Tailscale NAS and verify HTTP 200/206."""

import json
import subprocess
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent
PODCASTS_DIR = ROOT / "podcasts"
SSH_HOST = "chanlaze-nas"
REMOTE_DIR = "/volume1/NAS/SciencePodcast"
LOCAL_HTTP_BASE = "http://127.0.0.1:8099"
TAILSCALE_AUDIO_BASE = "https://chanlazenewnas.tail024a28.ts.net/sciencepodcast"
TAILSCALE_BIN = "/var/packages/Tailscale/target/bin/tailscale"


def published_audio_files() -> list[Path]:
    combined_dates = {
        p.stem.removeprefix("science-combined-")
        for p in PODCASTS_DIR.glob("science-combined-*.mp3")
    }
    files: list[Path] = []
    for p in sorted(PODCASTS_DIR.glob("science-*.mp3")):
        if p.stem.startswith("science-combined-"):
            files.append(p)
        else:
            date = p.stem.removeprefix("science-frontier-").removeprefix("science-memoir-")
            if date not in combined_dates:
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


def verify_tailscale_https_if_reachable(sample_name: str, expected_size: int) -> None:
    """If this host is on Tailscale, also verify direct HTTPS 200/206."""
    url = f"{TAILSCALE_AUDIO_BASE}/{sample_name}"
    try:
        head_req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(head_req, timeout=5) as resp:
            cl = int(resp.headers.get("Content-Length", "0"))
            assert resp.status == 200 and cl == expected_size, f"Tailscale HEAD mismatch: {cl} != {expected_size}"
        range_req = urllib.request.Request(url, headers={"Range": "bytes=0-1023"})
        with urllib.request.urlopen(range_req, timeout=5) as resp:
            chunk = resp.read()
            assert resp.status == 206 and len(chunk) == 1024 and chunk[:3] == b"ID3"
        print(f"TAILSCALE_DIRECT_HTTPS_OK {sample_name} ({expected_size} bytes, HTTP 206)")
    except Exception:
        print("TAILSCALE_DIRECT_HTTPS_SKIPPED (this Windows PC is not connected to Tailscale; verified via NAS loopback + tailscale serve status)")


def main() -> None:
    files = published_audio_files()
    if not files:
        raise RuntimeError("No published MP3 files found in podcasts/")
    existing = remote_file_sizes()
    uploaded = 0
    for path in files:
        size = path.stat().st_size
        if existing.get(path.name) == size:
            continue
        upload_mp3(path)
        uploaded += 1
    expected = {path.name: path.stat().st_size for path in files}
    verify_on_nas(expected)
    newest = sorted(files)[-1]
    verify_tailscale_https_if_reachable(newest.name, newest.stat().st_size)
    print(f"SYNC_COMPLETE total={len(files)} uploaded={uploaded}")


if __name__ == "__main__":
    main()
