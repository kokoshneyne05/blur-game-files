from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest
from pathlib import Path
import base64, json, os, re, subprocess

prefix = "https://github.com/kokoshneyne05/blur-game-files/releases/download/game-v2/"
root = Path("game-v2")
root.mkdir(exist_ok=True)
entries = []
for line in Path(".github/blur-game-v2.tsv").read_text().splitlines():
    name, size, digest = line.split("\t")
    assert re.fullmatch(r"manifest[.]json|part-[0-9]{4}[.]z", name)
    assert re.fullmatch(r"[a-f0-9]{64}", digest)
    assert 0 < int(size) <= 33619968
    entries.append((name, int(size), digest))
assert [r[0] for r in entries] == ["manifest.json", *(f"part-{i:04d}.z" for i in range(143))]
assert sum(size for name, size, _ in entries if name.endswith(".z")) == 3185130474

def valid(path, size, digest):
    if not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest() == digest

def materialize(row):
    name, size, digest = row
    target = root / name
    if valid(target, size, digest):
        return
    temp = target.with_suffix(target.suffix + ".partial")
    try:
        subprocess.run(["curl", "-fLsS", "--proto", "=https", "--proto-redir", "=https",
            "--max-redirs", "3", "--connect-timeout", "12", "--max-time", "90",
            "--retry", "2", "--retry-delay", "2", "--max-filesize", str(size),
            "-o", str(temp), prefix + name], check=True)
        assert valid(temp, size, digest), "checksum or size error: " + name
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)

token = os.environ.pop("GITHUB_TOKEN")
auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
print("::add-mask::" + auth, flush=True)
pushenv = {**os.environ, "GIT_CONFIG_COUNT": "1",
           "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
           "GIT_CONFIG_VALUE_0": "AUTHORIZATION: basic " + auth}

def git(*args):
    subprocess.run(["git", *args], check=True)

def push():
    subprocess.run(["git", "push", "-q", "origin", "HEAD:refs/heads/browser-assets-v1"],
                   check=True, env=pushenv)

with ThreadPoolExecutor(max_workers=4) as pool:
    for offset in range(0, len(entries), 12):
        batch = entries[offset:offset+12]
        list(pool.map(materialize, batch))
        git("add", "--", *(str(root / row[0]) for row in batch))
        if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 1:
            git("commit", "-q", "-m", f"Publish verified BLUR release files {offset+1}–{offset+len(batch)} of 144")
            push()
        print(f"Verified files: {offset+len(batch)}/144", flush=True)

for name,size,digest in entries:
    assert valid(root / name,size,digest), name
(root / "ready.json").write_text(json.dumps({"tag":"game-v2","parts":143,
    "compressedBytes":3185130474,"manifestSha256":entries[0][2]}, separators=(",",":")) + "\n")
git("add", "--", str(root / "ready.json"))
if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 1:
    git("commit", "-q", "-m", "BLUR GitHub Raw browser release verified and ready")
    push()
git("rev-parse","HEAD")
