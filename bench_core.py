"""Local project, kit and result handling for Benchmark Studio."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

APP_VERSION = "0.1.2"
APP_REPO = "ScikuVRC/luna-benchmark-studio"
APP = Path(__file__).resolve().parent
BUNDLE = APP / "assets" / "activity-bench-kit.zip"
WINDOWS = sys.platform == "win32"
PLATFORM = "windows" if WINDOWS else "linux" if sys.platform.startswith("linux") else sys.platform
XDG_DATA = Path(os.environ.get("XDG_DATA_HOME", ""))
DEFAULT_DATA = (Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Benchmark Studio" if WINDOWS else
                (XDG_DATA if XDG_DATA.is_absolute() else Path.home() / ".local" / "share") / "benchmark-studio")
DATA = Path(os.environ.get("BENCHMARK_STUDIO_HOME") or DEFAULT_DATA)
CREATE_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
POWERSHELL = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) /
                 r"System32\WindowsPowerShell\v1.0\powershell.exe")
ACTIVITY_REVIEW_URL = "https://activity.wtf/review"
ACTIVITY_REVIEW_API = "https://activity.wtf/api/review"
ACTIVITY_BUILDS_API = "https://activity.wtf/api/builds"
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
GITHUB_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
HASH_CHUNK_BYTES = 65536
MAX_REVIEW_BYTES = 2 * 1024 * 1024
MAX_REVIEW_REPOS = 500
MAX_SLUG_ATTEMPTS = 64
MAX_DEFENDER_TARGETS = 64
MAX_SCAN_ITEMS = 512
MAX_README_BYTES = 8192
MAX_GPU_PROBE_REPOS = 50
MAX_BATCH_BUILDS = 50
GPU_VENDORS = ("NVIDIA", "AMD", "Intel")
SHA_STATUSES = frozenset({"verified", "mismatch", "modified", "unpinned", "missing"})
DEFENDER_STATUSES = frozenset({"clean", "threat", "unavailable", "error"})
METRICS = {
    "Frame capture average FPS": ("capture", "FPS"),
    "Game-reported average FPS": ("game", "FPS"),
    "99th-percentile frame time": ("p99", "ms"),
    "Process memory peak": ("ram", "MiB"),
}


def read_text(path):
    raw = Path(path).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def read_json(path, default=None):
    try:
        return json.loads(read_text(path))
    except FileNotFoundError:
        return default


def atomic_text(path, text, encoding="utf-8"):
    path = Path(path)
    with tempfile.NamedTemporaryFile("w", encoding=encoding, newline="", delete=False,
                                     dir=path.parent) as stream:
        stream.write(text)
        temporary = Path(stream.name)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path, data):
    atomic_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def import_kit(source, name, *, keep_activity=WINDOWS):
    source = Path(source).resolve()
    store = DATA / "kits"
    store.mkdir(parents=True, exist_ok=True)
    target = store / uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=store) as temp:
        extracted = Path(temp) / "payload"
        if source.is_dir():
            candidates = [source]
            if not any((source / marker).is_file() for marker in ("Start-Bench.ps1", "benchkit.json")):
                candidates.extend(p for p in source.iterdir() if p.is_dir())
            kit, mode = locate_kit(candidates)
            if kit == DATA or DATA.is_relative_to(kit):
                raise ValueError("Pick the kit folder itself.")
            shutil.copytree(kit, extracted)
            kit = extracted
        elif source.name.lower() == "benchkit.json":
            kit, mode = locate_kit([source.parent])
            if DATA.is_relative_to(kit):
                raise ValueError("Pick a dedicated folder for the kit.")
            shutil.copytree(kit, extracted)
            kit = extracted
        else:
            extracted.mkdir()
            with zipfile.ZipFile(source) as archive:
                for entry in archive.infolist():
                    path = PurePosixPath(entry.filename.replace("\\", "/"))
                    if (not path.parts or path.is_absolute() or ".." in path.parts
                            or any(re.search(r'[:<>"|?*]', part) or part.rstrip(" .") != part
                                   or Path(part.split(".")[0]).is_reserved() for part in path.parts)
                            or stat.S_ISLNK(entry.external_attr >> 16)):
                        raise ValueError("The ZIP contains an unsupported path.")
                    output = extracted.joinpath(*path.parts)
                    if not output.resolve().is_relative_to(extracted.resolve()):
                        raise ValueError("The ZIP contains an unsupported path.")
                    if entry.is_dir():
                        output.mkdir(parents=True, exist_ok=True)
                    else:
                        output.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(entry) as data, output.open("wb") as destination:
                            shutil.copyfileobj(data, destination)
            kit, mode = locate_kit([extracted, *(p for p in extracted.iterdir() if p.is_dir())])
        shutil.move(str(kit), str(target))
    if mode == "activity" and not keep_activity:
        write_json(target / "benchkit.json", starter_manifest())
        mode = "custom"
    return {"name": name, "root": str(target), "mode": mode, "build_dir": "",
            "game": "", "presentmon": "", "source": "", "ref": "", "code": "",
            "only": "", "catalog_builds": [], "imports": []}


def starter_manifest():
    return {
        "version": 1,
        "sample_interval_seconds": 1,
        "build": {"cwd": "{build}", "command": []},
        "run": {"cwd": "{game_dir}", "command": ["{game}"], "duration_seconds": 60,
                "frame_csv": "", "capture_tool": "Frame CSV", "gpu_vendor": "auto",
                "gpu_index": 0, "input_backend": "none", "screenshot_interval_seconds": 0,
                "input_events": [], "environment": {}},
    }


def create_custom_kit(name):
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        write_json(folder / "benchkit.json", starter_manifest())
        return import_kit(folder, name)


def locate_kit(candidates):
    for kit in candidates:
        if (kit / "benchkit.json").is_file():
            manifest = read_json(kit / "benchkit.json")
            if not isinstance(manifest, dict) or manifest.get("version") != 1:
                raise ValueError("benchkit.json must be a JSON object with version 1.")
            return kit, "custom"
        if all((kit / item).is_file() for item in (
                "Start-Bench.ps1", "scripts/setup.ps1", "config.ps1", "builds/catalog.txt", "queue.txt")):
            return kit, "activity"
    raise ValueError("No actiVIty kit or benchkit.json was found at the top of the import.")


def initial_state():
    DATA.mkdir(parents=True, exist_ok=True)
    path = DATA / "projects.json"
    stored = read_json(path)
    if stored is not None:
        return stored
    bundled = import_kit(BUNDLE, "actiVIty FAIRkit", keep_activity=True)
    example = bundled if WINDOWS else create_custom_kit("Linux benchmark")
    state = {"active": 0, "projects": [example], "collector_root": bundled["root"]}
    write_json(path, state)
    return state


def bundled_runner(state):
    root = state.get("collector_root") or state["projects"][0]["root"]
    return Path(root) / "universal" / "universal_fairkit.py"


def catalog(root):
    return [row.strip().split("|") for row in read_text(root / "builds" / "catalog.txt").splitlines()
            if row.strip() and not row.lstrip().startswith("#") and len(row.split("|")) == 6]


def queue(root):
    return [row.split("|")[0].strip() for row in read_text(root / "queue.txt").splitlines()
            if row.strip() and not row.lstrip().startswith("#") and len(row.split("|")) >= 6]


def batch_catalog_rows(root, slugs):
    """Catalog rows for the given slugs, in slug order, de-duplicated and batch-bounded."""
    wanted = []
    for slug in (slugs or [])[:MAX_BATCH_BUILDS]:
        text = str(slug or "").strip()
        if text and text not in wanted:
            wanted.append(text)
    by_slug = {row[0]: row for row in catalog(root)[:MAX_REVIEW_REPOS]}
    rows = [by_slug[slug] for slug in wanted if slug in by_slug]
    assert len(rows) <= MAX_BATCH_BUILDS
    return rows


def validate_paths(project, game_required=True, check_game=True):
    work = Path(project["build_dir"])
    if not work.is_absolute():
        raise ValueError("Pick an absolute build folder.")
    if not check_game:
        return work
    if project["game"]:
        game = Path(project["game"])
        if not game.is_absolute() or not game.is_file() or (WINDOWS and game.suffix.lower() != ".exe"):
            raise ValueError("Pick an existing game .exe." if WINDOWS else "Pick an existing game executable or script.")
    elif game_required:
        raise ValueError("Pick the game executable.")
    return work


def native_environment(overrides=None):
    env = dict(os.environ)
    if WINDOWS:
        # A PSModulePath inherited from PowerShell 7 makes powershell.exe (5.1) fail to
        # autoload inbox cmdlets such as Get-FileHash; put the 5.1 module dir first.
        # (dict(os.environ) keys keep their original case, e.g. PSMODULEPATH, so match any case.)
        inbox = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "Modules")
        entries = []
        for key in [k for k in env if k.upper() == "PSMODULEPATH"]:
            entries.extend(p for p in env.pop(key).split(os.pathsep)
                           if p and p.rstrip("\\").lower() != inbox.rstrip("\\").lower())
        env["PSModulePath"] = os.pathsep.join([inbox, *entries])
    if PLATFORM == "linux" and getattr(sys, "frozen", False):
        previous = env.pop("LD_LIBRARY_PATH_ORIG", None)
        env.pop("LD_LIBRARY_PATH", None)
        if previous is not None:
            env["LD_LIBRARY_PATH"] = previous
    env.update(overrides or {})
    return env


def open_path(path):
    if WINDOWS:
        os.startfile(path)
        return
    opener = shutil.which("xdg-open")
    if not opener:
        raise ValueError(f"Open this location in your file manager: {path}")
    subprocess.Popen([opener, str(path)], env=native_environment())


def linux_hardware():
    def proc_fields(name):
        try:
            return dict(line.split(":", 1) for line in (Path("/proc") / name).read_text().splitlines() if ":" in line)
        except OSError:
            return {}

    cpu_fields = {key.strip(): value.strip() for key, value in proc_fields("cpuinfo").items()}
    ram = proc_fields("meminfo").get("MemTotal", "").strip().split()
    adapters = []
    for name, arguments in (("nvidia-smi", ["--query-gpu=name", "--format=csv,noheader"]),
                            ("lspci", [])):
        if not shutil.which(name):
            continue
        try:
            output = subprocess.check_output([name, *arguments], text=True, timeout=4,
                                             stderr=subprocess.DEVNULL, env=native_environment())
        except (OSError, subprocess.SubprocessError):
            continue
        adapters = ([line.split(": ", 1)[-1].strip() for line in output.splitlines()
                     if re.search(r"VGA compatible controller|3D controller|Display controller", line, re.I)]
                    if name == "lspci" else [line.strip() for line in output.splitlines() if line.strip()])
        if adapters:
            break
    try:
        system = platform.freedesktop_os_release().get("PRETTY_NAME", "Linux")
    except OSError:
        system = "Linux"
    return {"Processor": cpu_fields.get("model name") or cpu_fields.get("Hardware") or platform.machine(),
            "Graphics": ", ".join(dict.fromkeys(adapters)) or "Unavailable",
            "Memory": f"{round(int(ram[0]) / 1024 ** 2)} GB" if ram and ram[0].isdigit() else "Unavailable",
            "OS": system}


def source_revision(source, ref):
    source, ref = source.strip().rstrip("/"), ref.strip()
    if ref.startswith("https://"):
        repo, tag = release_link(ref)
        if not tag:
            raise ValueError("Use a tag, a commit, or a GitHub release link for the revision.")
        if source:
            given_repo, _ = release_link(source)
            if repo.removesuffix(".git").casefold() != given_repo.removesuffix(".git").casefold():
                raise ValueError("The release link belongs to a different repository.")
        return repo, tag
    repo, tag = release_link(source)
    return repo, ref or tag


def release_link(source):
    parsed = urlsplit(source)
    if parsed.netloc.lower() == "github.com" and parsed.scheme == "https":
        path = parsed.path.rstrip("/")
        match = re.fullmatch(r"/([^/]+)/([^/]+)/releases/tag/(.+)", path)
        if match:
            owner, repo, tag = match.groups()
            return f"https://github.com/{owner}/{repo}", unquote(tag)
        match = re.fullmatch(r"/([^/]+)/([^/]+)/(?:tree|commit)/([^/]+)", path)
        if match:
            owner, repo, ref = match.groups()
            return f"https://github.com/{owner}/{repo}", unquote(ref)
        match = re.fullmatch(r"/([^/]+)/([^/]+)/(?:releases(?:/latest)?|tags|commits(?:/.*)?)", path)
        if match:
            owner, repo = match.groups()
            return f"https://github.com/{owner}/{repo}", ""
    return source, ""


def is_activity_review_url(value):
    text = (value or "").strip()
    if not text:
        return False
    if text.lower().startswith("activity.wtf/review"):
        text = "https://" + text
    parsed = urlsplit(text)
    return (parsed.scheme in ("http", "https")
            and (parsed.hostname or "").lower() == "activity.wtf"
            and parsed.path.rstrip("/") == "/review")


_DISCRETE_GPU_RE = re.compile(
    r"\b(geforce|rtx|gtx|quadro|rx\s*[56789]\d{2,3}|arc\s+[ab]\d{3})\b"
    r"|\bradeon(?!\s*\(?tm\)?\s+graphics|\s+graphics)\b", re.I)
_VIRTUAL_GPU_RE = re.compile(
    r"\b(microsoft\s+basic|virtual|parsec|citrix|vnc|rdp|oculus|spacedesk|iddsample)\b", re.I)
# CPU model tokens after a CPU name; never swallow a following GPU vendor word.
_CPU_TAIL = r"(?:\s+(?!amd\b|nvidia\b|radeon\b|geforce\b|intel\b)[a-z0-9-]+){0,2}"
# CPU names, cross-vendor upscalers, driver DLLs and legal boilerplate say nothing about GPU support.
_GPU_NOISE_RES = tuple(re.compile(pattern, re.I) for pattern in (
    r"\bamd\s+(ryzen|epyc|threadripper|athlon)" + _CPU_TAIL,
    r"\bryzen\s+\d" + _CPU_TAIL,
    r"\bintel\s+(core|xeon|celeron|pentium|ultra)" + _CPU_TAIL,
    r"\bcore\s+(i[3579]|ultra)[ -]?[a-z0-9-]*",
    r"\b(amd|intel|nvidia)\s+(cpu|processor|machine|chipset|platform)\b",
    r"\b(amd64|x86\s?64)\b",
    r"\bamd\s+(fsr|fidelityfx|anti-lag)(\s*[\d.]+)?",
    r"\bnvidia\s+(dlss|reflex|streamline)(\s+(frame\s+gen\w*|super\s+resolution|ray\s+reconstruction|[\d.]+))?",
    r"\bintel\s+(xess|xefg)(\s*[\d.]+)?",
    r"\b(pnpm|pw)\s+intel\b|\bintel\.json\b|\bintelligence\b",
    r"\brdna\s*[0-9]\s*(?:/\s*gfx\w*|instructions?|architecture)?",
    r"[^.\n]*\btrademarks?\b[^.\n]*",
    r"\b(not\s+affiliated\s+with|endorsed\s+by)[^\n.]*",
))


def strip_gpu_noise(text):
    cleaned = re.sub(r"!?\[([^\]]*)\]\([^)]+\)", r"\1", text or "")
    cleaned = re.sub(r"<[^>]+>|[*_`~]+", " ", cleaned)
    cleaned = re.sub(r"[-_]+", " ", cleaned)
    for pattern in _GPU_NOISE_RES:
        cleaned = pattern.sub(" ", cleaned)
    return cleaned


def is_virtual_gpu_adapter(name):
    """True for remote/virtual display adapters that say nothing about the real GPU."""
    return bool(_VIRTUAL_GPU_RE.search(str(name or "")))


def detect_gpu_vendors(graphics_text):
    """Vendors of the PC's graphics adapters, discrete cards first, CPU graphics last."""
    adapters = [part.strip() for part in (graphics_text or "").split(",") if part.strip()][:32]
    real = [a for a in adapters if not is_virtual_gpu_adapter(a)] or adapters
    ordered = sorted(real, key=lambda a: 0 if _DISCRETE_GPU_RE.search(a) else 1)
    vendors = []
    for adapter in ordered:
        text = adapter.lower()
        if re.search(r"\b(nvidia|geforce|rtx|gtx|quadro)\b", text):
            vendor = "NVIDIA"
        elif re.search(r"\b(amd|radeon|rdna|rx\s*\d{3,4})\b", text):
            vendor = "AMD"
        elif re.search(r"\b(intel|arc\s+[ab]\d{3})\b", text):
            vendor = "Intel"
        else:
            continue
        if vendor not in vendors:
            vendors.append(vendor)
    assert all(v in GPU_VENDORS for v in vendors)
    return vendors


def infer_gpu_support(text):
    sample = strip_gpu_noise((text or "")[:MAX_README_BYTES]).lower()
    if not sample.strip():
        return "?"
    if re.search(r"\bamd[- ]only\b|\btested\s+only\s+on\s+(an\s+)?amd\b", sample):
        return "AMD"
    if re.search(r"\bnvidia[- ]only\b|\btested\s+only\s+on\s+(an\s+)?nvidia\b", sample):
        return "NVIDIA"
    if re.search(r"\bintel[- ]only\b|\btested\s+only\s+on\s+(an\s+)?intel\b", sample):
        return "Intel"
    has_amd = bool(re.search(r"\b(amd|radeon|rx\s*\d{3,4})\b", sample))
    has_nv = bool(re.search(r"\b(nvidia|geforce|quadro|rtx\s*\d{3,4}|gtx\s*\d{3,4}|cuda)\b", sample))
    has_intel = bool(re.search(
        r"\bintel\s+arc\b|\bintel\s+(?:uhd|iris|graphics)\b|\barc\s+[ab]\d{3}\b", sample))
    vendors = [name for name, found in (("NVIDIA", has_nv), ("AMD", has_amd), ("Intel", has_intel)) if found]
    return ", ".join(vendors) if vendors else "?"


def gpu_matches_filter(gpu_field, vendor, include_unknown=False):
    target = (vendor or "").strip().upper()
    if not target or target == "ALL":
        return True
    raw = (gpu_field or "").strip()
    if raw.lower() == "unavailable":
        return False
    if not raw or raw == "?":
        return bool(include_unknown)
    tokens = {part.strip().upper() for part in re.split(r"[,/]", raw) if part.strip()}
    return target in tokens


def fetch_activity_builds_vendors(timeout=10):
    if timeout <= 0:
        raise ValueError("Timeout must be positive.")
    request = urllib.request.Request(
        ACTIVITY_BUILDS_API,
        headers={"User-Agent": "LUNA-Benchmark-Studio", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_REVIEW_BYTES + 1)
        if len(raw) > MAX_REVIEW_BYTES:
            return {}
        payload = json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeError, ValueError):
        return {}
    builds = payload.get("builds") if isinstance(payload, dict) else None
    if not isinstance(builds, list):
        return {}
    vendors_map = {}
    for entry in builds[:MAX_REVIEW_REPOS]:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("repoUrl") or "").strip().rstrip("/").removesuffix(".git").casefold()
        raw_vendors = entry.get("vendors") or []
        names = [v.upper() if v.lower() == "amd" else "NVIDIA" if v.lower() == "nvidia" else v.title()
                 for v in raw_vendors if isinstance(v, str) and v.strip()]
        if url and names:
            vendors_map[url] = ", ".join(dict.fromkeys(names))
    return vendors_map


def probe_github_readme_gpu(owner, repo, timeout=5):
    if timeout <= 0:
        raise ValueError("Timeout must be positive.")
    owner_s, repo_s = (owner or "").strip(), (repo or "").strip()
    if (not owner_s or not repo_s or owner_s in (".", "..") or repo_s in (".", "..")
            or not GITHUB_SEGMENT_RE.fullmatch(owner_s) or not GITHUB_SEGMENT_RE.fullmatch(repo_s)):
        raise ValueError("Invalid GitHub repository name.")
    fallback = infer_gpu_support(f"{owner_s}/{repo_s}")
    url = f"https://raw.githubusercontent.com/{owner_s}/{repo_s}/HEAD/README.md"
    request = urllib.request.Request(url, headers={"User-Agent": "LUNA-Benchmark-Studio"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            readme = response.read(MAX_README_BYTES).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        return "Unavailable" if error.code == 404 else fallback
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeError):
        return fallback
    return infer_gpu_support(f"{owner_s}/{repo_s}\n{readme}")


def _parse_review_repo(item, vendor_map):
    if isinstance(item, str):
        item = {"url": item}
    if not isinstance(item, dict):
        return None
    owner = str(item.get("owner") or "").strip()
    repo = str(item.get("repo") or "").strip()
    if not (owner and repo):
        link_text = str(item.get("url") or item.get("repoUrl") or item.get("html_url") or "").strip()
        link = re.fullmatch(r"(?:https?://github\.com/)?([^/\s]+)/([^/\s]+?)(?:\.git)?/?", link_text)
        owner, repo = link.groups() if link else ("", "")
    if (not owner or not repo or owner in (".", "..") or repo in (".", "..")
            or not GITHUB_SEGMENT_RE.fullmatch(owner) or not GITHUB_SEGMENT_RE.fullmatch(repo)):
        return None
    url = f"https://github.com/{owner}/{repo}"
    gpu = vendor_map.get(url.casefold()) or infer_gpu_support(f"{owner}/{repo}")
    return {
        "name": f"{owner}/{repo}",
        "owner": owner,
        "repo": repo,
        "url": url,
        "gpu": gpu,
        "position": item.get("position"),
        "opened_at": str(item.get("openedAt") or item.get("firstSeenAt") or ""),
    }


def validate_review_api_url(api_url):
    """Return a review API URL stripped, or raise ValueError if it is not a usable HTTPS URL.

    A pasted activity.wtf/review page link is normalised to its JSON API URL;
    no API is assumed when the user has not entered one.
    """
    text = (api_url or "").strip()
    if is_activity_review_url(text):
        return ACTIVITY_REVIEW_API
    parsed = urlsplit(text)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username:
        raise ValueError("Enter an HTTPS review API URL.")
    return text


def fetch_activity_review(timeout=10, api_url=None):
    """Load a review list from an HTTPS JSON API the caller opted into: {"repos": [...]} or a bare array.

    Entries may be {"owner", "repo"}, {"url"} / {"repoUrl"}, or "owner/repo" strings.
    There is no default API: api_url is required, so nothing is fetched until the
    user enters a link (the activity.wtf list is only one possible API).
    """
    if timeout <= 0:
        raise ValueError("Timeout must be positive.")
    api_url = validate_review_api_url(api_url)
    request = urllib.request.Request(
        api_url,
        headers={"User-Agent": "LUNA-Benchmark-Studio", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_REVIEW_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"Could not load the review list: {error}") from error
    if len(raw) > MAX_REVIEW_BYTES:
        raise RuntimeError("The review list exceeded the size limit.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise RuntimeError(f"Could not parse the review list: {error}") from error
    items = payload.get("repos") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise RuntimeError("Unexpected review list format; expected a repos array.")
    # Vendor tags from activity.wtf's scored builds only apply to its own review list.
    vendor_map = (fetch_activity_builds_vendors(timeout=min(timeout, 6))
                  if api_url == ACTIVITY_REVIEW_API else {})
    repos = []
    for item in items[:MAX_REVIEW_REPOS]:
        parsed = _parse_review_repo(item, vendor_map)
        if parsed:
            repos.append(parsed)
    assert isinstance(repos, list)
    synced = payload.get("syncedAt") if isinstance(payload, dict) else ""
    return {"synced_at": str(synced or ""), "repos": repos}


def normalize_sha256(value):
    text = (value or "").strip()
    if not text:
        return ""
    if not SHA256_RE.fullmatch(text):
        raise ValueError("Expected SHA-256 must be 64 hexadecimal characters.")
    return text.upper()


def file_sha256(path):
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"File not found for SHA-256 hashing: {target}")
    size = target.stat().st_size
    max_chunks = (size // HASH_CHUNK_BYTES) + 2
    digest = hashlib.sha256()
    reached_eof = False
    with target.open("rb") as stream:
        for _ in range(max_chunks):
            chunk = stream.read(HASH_CHUNK_BYTES)
            if not chunk:
                reached_eof = True
                break
            digest.update(chunk)
    if not reached_eof:
        raise RuntimeError(f"File grew unexpectedly during hashing: {target}")
    result = digest.hexdigest().upper()
    assert len(result) == 64
    return result


def virustotal_hash_url(sha256):
    normalized = normalize_sha256(sha256)
    if not normalized:
        raise ValueError("Select an item with a computed SHA-256 first.")
    return f"https://www.virustotal.com/gui/file/{normalized.lower()}"


def activity_sha_manifest(root):
    setup_path = Path(root) / "scripts" / "setup.ps1"
    if not setup_path.is_file():
        return {"runtime_files": {}, "archives": {}, "presentmon": ""}
    text = read_text(setup_path)
    runtime_files = {}
    block = re.search(r"\$RuntimeFiles\s*=\s*\[ordered\]@\{(.*?)\}", text, re.S)
    if block:
        for rel, sha in re.findall(r"'([^']+)'\s*=\s*'([0-9A-Fa-f]{64})'", block.group(1)):
            runtime_files[rel] = sha.upper()
    presentmon = ""
    pm_block = re.search(r"\$PresentMon\s*=\s*@\{(.*?)\}", text, re.S)
    if pm_block:
        match = re.search(r"Sha\s*=\s*'([0-9A-Fa-f]{64})'", pm_block.group(1))
        if match:
            presentmon = match.group(1).upper()
    archives = {}
    for var in ("Streamline", "Agility", "Sdl"):
        var_block = re.search(rf"\${var}\s*=\s*@\{{\s*(.*?)\}}", text, re.S)
        if not var_block:
            continue
        sha_match = re.search(r"Sha\s*=\s*'([0-9A-Fa-f]{64})'", var_block.group(1))
        file_match = re.search(r"File\s*=\s*'([^']+)'", var_block.group(1))
        if sha_match and file_match:
            archives[file_match.group(1)] = sha_match.group(1).upper()
    return {"runtime_files": runtime_files, "archives": archives, "presentmon": presentmon}


def update_catalog_gpu(root, slug, gpu):
    clean = re.sub(r"[\r\n|]+", " ", (gpu or "")).strip()
    if not clean or clean == "?":
        return False
    path = Path(root) / "builds" / "catalog.txt"
    raw = read_text(path)
    lines = raw.splitlines(keepends=True)
    changed = False
    for index, line in enumerate(lines[:MAX_SCAN_ITEMS]):
        if line.lstrip().startswith("#"):
            continue
        row = line.rstrip("\r\n").split("|")
        if len(row) == 6 and row[0].strip() == slug and row[4].strip() != clean:
            row[4] = clean
            ending = line[len(line.rstrip("\r\n")):]
            lines[index] = "|".join(row) + ending
            changed = True
            break
    if changed:
        atomic_text(path, "".join(lines))
    return changed


def detect_local_source_gpu(work, slug):
    src_dir = Path(work) / f"{slug}-src"
    for filename in ("README.md", "readme.md"):
        readme = src_dir / filename
        if readme.is_file():
            try:
                with readme.open("rb") as stream:
                    text = stream.read(MAX_README_BYTES).decode("utf-8", errors="replace")
                return infer_gpu_support(f"{slug}\n{text}")
            except OSError:
                break
    return infer_gpu_support(slug)


def github_repository(source):
    url, _ = release_link(source)
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        return None
    path = parsed.path.rstrip("/").removesuffix(".git")
    match = re.fullmatch(r"/([a-zA-Z0-9][a-zA-Z0-9-]*)/([a-zA-Z0-9_.-]+)", path)
    if match and match[2] not in {".", ".."}:
        return f"{match[1]}/{match[2]}".lower()
    return None


def repository_visibility(source):
    repo = github_repository(source)
    if not repo:
        return "Unverified"
    choices = {"public": "Public", "private": "Private", "internal": "Internal"}
    gh = shutil.which("gh")
    if gh:
        env = native_environment({"GH_PROMPT_DISABLED": "1", "GH_DEBUG": ""})
        try:
            checked = subprocess.run([gh, "api", "--hostname", "github.com", f"repos/{repo}", "--jq", ".visibility"],
                                     env=env, capture_output=True, text=True, timeout=6, creationflags=HIDDEN)
        except (OSError, subprocess.TimeoutExpired):
            pass
        else:
            value = choices.get(checked.stdout.strip()) if checked.returncode == 0 else None
            if value:
                return value
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "LUNA-Benchmark-Studio"},
    )
    try:
        with urllib.request.urlopen(request, timeout=6) as response:
            value = json.loads(response.read(256 * 1024)).get("visibility")
    except urllib.error.HTTPError as error:
        if error.code == 429 or (error.code == 403 and error.headers
                                 and error.headers.get("X-RateLimit-Remaining") == "0"):
            return "Rate limited"
        return "Not accessible" if error.code in (401, 403, 404, 451) else "Check failed"
    except (OSError, ValueError, AttributeError):
        return "Check failed"
    return choices.get(value, "Check failed") if isinstance(value, str) else "Check failed"


def add_catalog_source(project, source, ref="", display_name="", expected_sha="", gpu="?"):
    if not isinstance(project, dict) or not project.get("root"):
        raise ValueError("Invalid project configuration.")
    root = Path(project["root"])
    expected = normalize_sha256(expected_sha)
    gpu_val = re.sub(r"[\r\n|]+", " ", (gpu or "?")).strip() or "?"
    if is_activity_review_url(source):
        raise ValueError("Pick a repository from the review list instead.")
    source, ref = source_revision(source, ref)
    parsed = urlsplit(source)
    if (parsed.scheme != "https" or not parsed.hostname or not parsed.path.strip("/")
            or parsed.username or re.search(r"[|\s]", source)
            or re.search(r"[|\s]", ref) or ref.startswith("-") or "://" in ref):
        raise ValueError("Enter an HTTPS Git URL and an optional tag or commit.")
    rows = catalog(root)
    for name, _, url, version, *_ in rows:
        if url.rstrip("/").removesuffix(".git") == source.removesuffix(".git") and version == ref:
            if expected:
                project.setdefault("expected_sha256", {})[f"build:{name}"] = expected
            if gpu_val != "?":
                update_catalog_gpu(root, name, gpu_val)
            return name
    raw_label = re.sub(r"[\r\n|]+", " ", (display_name or "")).strip()
    label = raw_label or parsed.path.rsplit("/", 1)[-1].removesuffix(".git")
    base = re.sub(r"[^a-z0-9-]+", "-", label.lower()).strip("-")[:55] or "build"
    used = {row[0].lower() for row in rows}
    name = ""
    for attempt in range(MAX_SLUG_ATTEMPTS):
        candidate = base if attempt == 0 else f"{base}-{uuid.uuid4().hex[:6]}"
        if candidate not in used and not (root / "builds" / candidate).exists():
            name = candidate
            break
    if not name:
        raise RuntimeError("Could not allocate a unique build ID.")
    file = root / "builds" / "catalog.txt"
    atomic_text(file, read_text(file).rstrip("\r\n") + f"\n{name}|{label}|{source}|{ref}|{gpu_val}|auto\n")
    if expected:
        project.setdefault("expected_sha256", {})[f"build:{name}"] = expected
    return name


def add_source(project):
    source, ref = source_revision(project["source"], project["ref"])
    name = add_catalog_source(project, source, ref)
    project.update(source=source, ref=ref)
    return name


def repair_release_revisions(root, selected):
    path = root / "builds" / "catalog.txt"
    raw = read_text(path)
    lines = raw.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        row = line.rstrip("\r\n").split("|")
        if len(row) != 6 or row[0].strip() not in selected:
            continue
        source, ref = source_revision(row[2], row[3])
        if (source, ref) != (row[2].strip(), row[3].strip()):
            row[2:4] = source, ref
            lines[index] = "|".join(row) + line[len(line.rstrip("\r\n")):]
    repaired = "".join(lines)
    if repaired != raw:
        atomic_text(path, repaired)


def configure_activity(project, game_required=True):
    work = validate_paths(project, game_required, check_game=game_required)
    if not work.drive or work.drive.startswith("\\\\"):
        raise ValueError("actiVIty Setup requires a local drive letter for its build folder.")
    root = Path(project["root"])
    pm = project["presentmon"]
    if pm and (not Path(pm).is_absolute() or not Path(pm).is_file()):
        raise ValueError("Pick an existing PresentMon executable.")
    config = root / "config.ps1"
    updated = read_text(config)
    for key, value in {"GameExe": project["game"], "BuildsDir": str(work), "BenchPresentMon": pm}.items():
        # Single-quoted PowerShell strings are literal (no variable expansion) and avoid base64 AV heuristics.
        literal = "'" + value.replace("'", "''") + "'"
        assignment = f"${key} = {literal}"
        updated, count = re.subn(rf"(?m)^\${key}\s*=.*$", lambda _: assignment, updated, count=1)
        if not count:
            raise ValueError(f"config.ps1 is missing the {key} assignment.")
    atomic_text(config, updated, "utf-8-sig")
    return root, work


def build_executable(work, slug, info):
    return (work / f"{slug}-run" / info["runExe"] if info.get("runExe") else
            work / f"{slug}-src" / str(info.get("exe", "")))


def installed_build(work, slug):
    if not work or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
        return None
    try:
        info = read_json(work / "build-info" / f"{slug}.json", {})
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or not info.get("ready"):
        return None
    return info if build_executable(work, slug, info).is_file() else None


def record_build_sha(work, slug, expected_sha=""):
    if not work or not slug:
        raise ValueError("Build folder and slug are required for SHA verification.")
    work = Path(work)
    info_path = work / "build-info" / f"{slug}.json"
    info = read_json(info_path, {})
    if not isinstance(info, dict) or not info.get("ready"):
        raise RuntimeError("Build metadata could not be read for SHA verification.")
    exe_path = build_executable(work, slug, info)
    if not exe_path.is_file():
        raise RuntimeError("Compiled build executable could not be found for SHA verification.")
    actual = file_sha256(exe_path)
    assert len(actual) == 64
    expected = normalize_sha256(expected_sha)
    if expected and actual != expected:
        raise RuntimeError(f"SHA-256 mismatch for {slug}: expected {expected}, got {actual}.")
    info["exeSha256"] = actual
    info["exeSha256RecordedAt"] = datetime.now().isoformat(timespec="seconds")
    write_json(info_path, info)
    return actual


def managed_build_paths(root, work, row):
    slug = row[0]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug) or Path(slug).is_reserved():
        raise ValueError("This catalog entry has an unsupported build ID.")
    paths = [(work, Path(f"{slug}-src")), (work, Path(f"{slug}-run")),
             (work, Path("build-info") / f"{slug}.json")]
    if row[-1] == "auto":
        paths.extend((root, Path("builds") / slug / script) for script in ("play.ps1", "prep.ps1"))
    for base, relative in paths:
        base = base.resolve()
        path = base / relative
        if path.resolve() != path:
            raise ValueError(f"The managed build path is redirected: {path}")
        yield path


def _retry_fs(operation, *args, attempts=6, delay=0.4):
    for attempt in range(attempts):
        try:
            return operation(*args)
        except PermissionError:
            if attempt == attempts - 1:
                raise RuntimeError("Could not move or delete build files because another process is using them. "
                                   "Close any running build executable and try again.")
            time.sleep(delay * (attempt + 1))


def remove_path(path):
    if path.is_dir() and not path.is_symlink():
        def clear_readonly(operation, name, _error):
            if Path(name).is_symlink():
                raise OSError(f"Unable to remove {name}")
            os.chmod(name, stat.S_IWRITE)
            operation(name)
        _retry_fs(lambda: shutil.rmtree(path, onerror=clear_readonly))
    else:
        _retry_fs(lambda: path.unlink(missing_ok=True))


@contextmanager
def replace_build_files(paths, *, keep_new):
    """Park each managed path on its own volume so a failed update can restore it."""
    token = uuid.uuid4().hex[:8]
    moved = {}
    started = False
    try:
        for path in paths:
            if path.exists():
                backup = path.with_name(f".luna-{token}-{path.name}")
                _retry_fs(path.rename, backup)
                moved[path] = backup
        started = True
        yield
    except BaseException:
        failed = []
        if started and keep_new:
            for path in paths:
                if path.exists():
                    failed.append(_retry_fs(path.rename, path.with_name(f".luna-{token}-failed-{path.name}")))
        for path, backup in moved.items():
            _retry_fs(backup.rename, path)
        for path in failed:
            remove_path(path)
        raise
    else:
        for backup in moved.values():
            remove_path(backup)


def write_queue_entry(root, slug, new_line=""):
    path = root / "queue.txt"
    lines = read_text(path).splitlines()
    original = next((index for index, line in enumerate(lines) if line.split("|")[0].strip() == slug), len(lines))
    if new_line and original < len(lines):
        fields, prior = new_line.split("|"), lines[original].split("|")
        if len(fields) >= 6 and len(prior) >= 6:
            fields[4:6] = prior[4:6]
            new_line = "|".join(fields)
    lines = [line for line in lines if line.split("|")[0].strip() != slug]
    if new_line:
        lines.insert(original, new_line)
    atomic_text(path, "\n".join(lines) + "\n")


def add_libdeflate_retry(source):
    signature = 'function Invoke-Cargo([string]$src, [string]$pkg, [string]$blog, [bool]$locked)'
    anchor = "# 1. This PC"
    if signature not in source or anchor not in source:
        return source
    source = source.replace(signature, signature.replace("Invoke-Cargo", "Invoke-KitCargo"), 1)
    # MSVC 14.44 can expose stdatomic.h to this crate in its default C mode.
    # Apply C11 only to a failed Rust build with the specific native compiler error.
    retry = r"""
function Invoke-Cargo([string]$src, [string]$pkg, [string]$blog, [bool]$locked) {
    $exitCode = Invoke-KitCargo $src $pkg $blog $locked
    if ($exitCode -eq 0 -or -not (Test-Path -LiteralPath $blog)) { return $exitCode }
    if (-not (Select-String -LiteralPath $blog -Pattern 'failed to run custom build command for .*libdeflate-sys' -Quiet)) {
        return $exitCode
    }
    if (-not (Select-String -LiteralPath $blog -Pattern 'fatal error C1189:.*C atomics require C11 or later' -Quiet)) {
        return $exitCode
    }
    $variable = 'CFLAGS_x86_64-pc-windows-msvc'
    $previous = [Environment]::GetEnvironmentVariable($variable)
    if ($previous -match '(?:^|\s)[-/]std:c(?:11|17|latest)(?:\s|$)') { return $exitCode }
    Copy-Item -LiteralPath $blog -Destination "$blog.before-c11" -Force
    Write-Host '       Retrying libdeflate-sys with MSVC C11 mode...'
    try {
        [Environment]::SetEnvironmentVariable($variable, "$previous /std:c11".Trim())
        return (Invoke-KitCargo $src $pkg $blog $locked)
    } finally {
        [Environment]::SetEnvironmentVariable($variable, $previous)
    }
}
"""
    return source.replace(anchor, retry + "\n" + anchor, 1)


def add_resilient_network(source):
    # Make runtime downloads resumable/retried (handles dropped 276 MB downloads and HTTP 429/5xx)
    # and make git fetches retry transient errors and fall back when shallow SHA fetch is unsupported.
    anchor = "# 1. This PC"
    if anchor not in source:
        return source
    has_get_verified = "function Get-Verified([string]$url, [string]$file, [string]$sha, [string]$what)" in source
    has_get_source = "function Get-Source($b)" in source
    if has_get_verified:
        source = source.replace(
            "function Get-Verified([string]$url, [string]$file, [string]$sha, [string]$what)",
            "function Get-KitVerified([string]$url, [string]$file, [string]$sha, [string]$what)",
            1,
        )
    if has_get_source:
        source = source.replace("function Get-Source($b)", "function Get-KitSource($b)", 1)
    helpers = []
    if has_get_verified:
        helpers.append(r"""
function Invoke-ResilientDownload([string]$url, [string]$part) {
    $curl = Join-Path $env:SystemRoot 'System32\curl.exe'
    $ua = 'LUNA-Benchmark-Studio/""" + APP_VERSION + r"""'
    if (Test-Path -LiteralPath $curl) {
        for ($try = 1; $try -le 2; $try++) {
            $args = @('-fsSL', '--retry', '5', '--retry-delay', '3', '--retry-max-time', '180',
                      '--connect-timeout', '30', '-A', $ua)
            if ($try -eq 1 -and (Test-Path -LiteralPath $part)) { $args += @('--continue-at', '-') }
            elseif (Test-Path -LiteralPath $part) { Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue }
            $args += @('-o', $part, $url)
            # PS 5.1 turns native-command stderr into a terminating error under Stop; curl errors must not abort the retry loop.
            $prevEap = $ErrorActionPreference
            try {
                $ErrorActionPreference = 'Continue'
                & $curl @args 2>$null
            } finally {
                $ErrorActionPreference = $prevEap
            }
            if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $part)) { return }
        }
    }
    $lastErr = $null
    for ($attempt = 1; $attempt -le 4; $attempt++) {
        try {
            if (Test-Path -LiteralPath $part) { Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue }
            Invoke-WebRequest -UseBasicParsing -Headers @{ 'User-Agent' = $ua } -Uri $url -OutFile $part
            return
        } catch {
            $lastErr = $_.Exception.Message
            if ($attempt -lt 4) {
                $wait = [int]([math]::Pow(2, $attempt) * 2)
                if ($lastErr -match '429|Too Many Requests|rate limit') {
                    Warn "Rate-limited downloading $url; waiting ${wait}s before retry ($attempt/4)..."
                } else {
                    Warn "Download interrupted; retrying in ${wait}s ($attempt/4)..."
                }
                Start-Sleep -Seconds $wait
            }
        }
    }
    Fail "The download failed: $url`n       $lastErr`n       Check your internet connection or try again later if rate-limited."
}

function Get-Verified([string]$url, [string]$file, [string]$sha, [string]$what) {
    if (Test-Hash $file $sha) { Ok "$what (already downloaded)"; return }
    Info "Downloading $what ..."
    $part = "$file.part"
    $hadPart = Test-Path -LiteralPath $part
    Invoke-ResilientDownload $url $part
    $h = (Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash
    if ($h -ne $sha -and $hadPart) {
        Warn "Resumed partial download did not match expected checksum; re-downloading cleanly..."
        Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue
        Invoke-ResilientDownload $url $part
        $h = (Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash
    }
    if ($h -ne $sha) {
        Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue
        Fail "The file from $url is not the expected one (its SHA-256 is $h). Nothing from it was used. Tell the actiVIty team."
    }
    Move-Item -LiteralPath $part -Destination $file -Force
    Ok $what
}
""")
    if has_get_source:
        helpers.append(r"""
function Invoke-GitRetry([string[]]$argv, [string]$glog, [int]$maxAttempts = 3) {
    $rc = 1
    for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
        $rc = Invoke-Quiet $git $argv $glog
        if ($rc -eq 0) { return 0 }
        $err = if (Test-Path -LiteralPath "$glog.err") { Get-Content -LiteralPath "$glog.err" -Raw -ErrorAction SilentlyContinue } else { '' }
        if ($err -match 'DMCA|Repository not found|Authentication failed|403') { return $rc }
        if ($attempt -lt $maxAttempts) {
            $wait = $attempt * 3
            if ($err -match '429|rate limit|Too Many Requests') {
                Warn "Git host rate-limited request; waiting ${wait}s before retry ($attempt/$maxAttempts)..."
            } else {
                Warn "Git network step failed; retrying in ${wait}s ($attempt/$maxAttempts)..."
            }
            Start-Sleep -Seconds $wait
        }
    }
    return $rc
}

function Get-Source($b) {
    $src = Join-Path $BuildsDir "$($b.Name)-src"
    $glog = Join-Path $BuildsDir "logs\git-$($b.Name).log"
    $ref = $b.Version
    $gitUrl = if ($b.Url -match '\.git$') { $b.Url } else { "$($b.Url).git" }
    if (-not $ref) {
        $rc = Invoke-GitRetry @('ls-remote', '--tags', '--refs', '--sort=-v:refname', $gitUrl) $glog
        if ($rc -ne 0) { throw "its git page could not be reached ($($b.Url))." }
        $first = Get-Content $glog | Select-Object -First 1
        $ref = if ($first -match 'refs/tags/(.+)$') { $Matches[1] } else { 'HEAD' }
    }
    $marker = Join-Path $src '.git\bench-ref'
    if ($ref -ne 'HEAD' -and (Test-Path $marker) -and ((Get-Content $marker -Raw).Trim() -eq "$($b.Url) $ref")) {
        return @{ Ref = $ref; Commit = (& $git -C $src rev-parse HEAD).Trim() }
    }
    if (-not (Test-Path (Join-Path $src '.git'))) {
        if (Test-Path $src) {
            Warn "Removing incomplete source folder $src ..."
            Remove-Item -LiteralPath $src -Recurse -Force
        }
        $null = Invoke-Quiet $git @('init', '--quiet', "`"$src`"") $glog
    }
    $null = Invoke-Quiet $git @('-C', "`"$src`"", 'remote', 'remove', 'origin') $glog
    $null = Invoke-Quiet $git @('-C', "`"$src`"", 'remote', 'add', 'origin', $gitUrl) $glog
    Info "downloading $ref from $($b.Url) ..."
    $checkoutTarget = 'FETCH_HEAD'
    $rc = Invoke-GitRetry @('-C', "`"$src`"", 'fetch', '--quiet', '--depth', '1', 'origin', $ref) $glog
    if ($rc -ne 0) {
        Warn "Shallow fetch of $ref failed; trying full repository fetch..."
        $rc = Invoke-GitRetry @('-C', "`"$src`"", 'fetch', '--quiet', '--tags', 'origin') $glog
        if ($rc -ne 0) { throw "git could not download version $ref from $($b.Url) (details in $glog.err)." }
        $checkoutTarget = if ($ref -eq 'HEAD') { 'origin/HEAD' } else { $ref }
    }
    $rc = Invoke-Quiet $git @('-C', "`"$src`"", '-c', 'advice.detachedHead=false', 'checkout', '--quiet', '--force', '--detach', $checkoutTarget) $glog
    if ($rc -ne 0) { throw "git could not check out $ref (details in $glog.err)." }
    $commit = (& $git -C $src rev-parse HEAD).Trim()
    if ($ref -match '^[0-9a-f]{40}$' -and $commit -ne $ref) { throw "it came out as $commit instead of $ref." }
    Set-Content $marker "$($b.Url) $ref" -Encoding ascii
    @{ Ref = $ref; Commit = $commit }
}
""")
    if not helpers:
        return source
    return source.replace(anchor, "\n".join(helpers) + "\n" + anchor, 1)


def studio_setup_script(source):
    # Reuse the kit's tooling, downloads and launchers while taking selections and output from Studio.
    selection = r"""
# Selection supplied by Benchmark Studio
$chosen = @(Read-Catalog | Where-Object { $_.Name -eq $env:LUNA_BUILD_ID })
if ($chosen.Count -ne 1) { Fail 'The selected catalog build could not be resolved.' }
if ($env:LUNA_BUILD_REF) { $chosen[0].Version = $env:LUNA_BUILD_REF }

"""
    source, count = re.subn(r"(?ms)^# 5\. Pick the builds\b.*?(?=^# 6\. Runtime files\b)",
                            lambda _: selection, source, count=1)
    source, game_step = re.subn(r"(?ms)^# 2\. The game\b.*?(?=^# 3\. Work folder\b)", "", source, count=1)
    target = "Set-Content (Join-Path $Kit 'queue.txt')"
    prompt = "function Read-Line([string]$p)"
    if count != 1 or game_step != 1 or source.count(target) != 1 or source.count(prompt) != 1:
        raise ValueError("This actiVIty setup script does not support Studio's download controls.")
    source = source.replace(target, "Set-Content -LiteralPath $env:LUNA_BUILD_QUEUE")
    source = re.sub(
        r"(?m)^function Read-Line\([^\n]*\n",
        lambda _: (
            'function Read-Line([string]$p) { '
            r'if ($p -match "Continue anyway\?") { return "y" }; '
            'throw "Setup needs attention: $p. Review the prerequisite above and retry." }\n'
        ),
        source,
        count=1,
    )
    # The original banner's next steps apply to its interactive menu.
    source = source.split("Write-Host '  Next:'", 1)[0]
    source = add_resilient_network(add_libdeflate_retry(source))
    return "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n" + source


def install_activity_build(project, row, revision, log):
    slug = row[0]
    root, work = configure_activity(project, game_required=False)
    paths = list(managed_build_paths(root, work, row))
    repair_release_revisions(root, [slug])
    work.mkdir(parents=True, exist_ok=True)
    scaffold = root / "scripts" / f".luna-setup-{uuid.uuid4().hex}.ps1"
    setup = studio_setup_script(read_text(root / "scripts" / "setup.ps1"))
    with tempfile.TemporaryDirectory(prefix="luna-build-") as temporary:
        entry_file = Path(temporary) / "queue.txt"
        try:
            atomic_text(scaffold, setup, "utf-8-sig")
            updating = bool(revision and installed_build(work, slug))

            def install():
                run_logged([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-File", str(scaffold)], root,
                           {"LUNA_BUILD_ID": slug, "LUNA_BUILD_REF": revision,
                            "LUNA_BUILD_QUEUE": str(entry_file), "GIT_TERMINAL_PROMPT": "0",
                            "GCM_INTERACTIVE": "never"}, log)
                rows = read_text(entry_file).splitlines()
                entry = next((line for line in rows if line.startswith(slug + "|")), "")
                if not entry or not installed_build(work, slug):
                    raise RuntimeError("Setup ended before the build was ready. See the build log.")
                expected = (project.get("expected_sha256") or {}).get(f"build:{slug}", "")
                sha = record_build_sha(work, slug, expected)
                log.write(f"> Verified build executable SHA-256: {sha}\n".encode("utf-8"))
                if len(row) > 4 and row[4].strip() == "?":
                    detected_gpu = detect_local_source_gpu(work, slug)
                    if detected_gpu != "?":
                        update_catalog_gpu(root, slug, detected_gpu)
                write_queue_entry(root, slug, entry)

            if updating:
                with replace_build_files(paths, keep_new=True):
                    install()
            else:
                install()
        finally:
            scaffold.unlink(missing_ok=True)


def delete_activity_build(project, row):
    root = Path(project["root"])
    work = validate_paths(project, game_required=False, check_game=False)
    slug = row[0]
    paths = list(managed_build_paths(root, work, row))
    if not (installed_build(work, slug) or any(path.exists() for path in paths)):
        raise ValueError("There is no managed download to delete for this build.")
    with replace_build_files(paths, keep_new=False):
        write_queue_entry(root, slug)


def check_build_update(row, info):
    url = row[2]
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username:
        return None
    git = shutil.which("git")
    if not git:
        raise RuntimeError("Git is needed to check for build updates.")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    result = None
    last_stderr = ""
    for attempt in range(3):
        try:
            proc = subprocess.run([git, "ls-remote", "--symref", "--", url], timeout=18, check=False,
                                  env=env, capture_output=True, text=True, creationflags=HIDDEN)
        except subprocess.TimeoutExpired:
            last_stderr = "Connection timed out"
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"Timed out checking updates for {row[1]}.")
        if proc.returncode == 0:
            result = proc
            break
        last_stderr = (proc.stderr or "").strip()
        lower = last_stderr.lower()
        if any(token in lower for token in ("429", "too many requests", "rate limit")):
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(f"Rate-limited by {parsed.hostname} while checking updates.")
        if any(token in lower for token in ("dmca", "403", "not found", "authentication")):
            raise RuntimeError(last_stderr.splitlines()[0] if last_stderr else f"Could not reach {url}.")
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    if result is None:
        raise RuntimeError(last_stderr.splitlines()[0] if last_stderr else f"Could not reach {url}.")
    refs = {ref: sha for line in result.stdout.splitlines() if "\t" in line
            for sha, ref in [line.split("\t", 1)] if re.fullmatch("[0-9a-f]{40,64}", sha)}
    current, commit = str(info.get("version") or "HEAD"), info.get("commit")
    if not commit:
        return None
    tag = f"refs/tags/{current}"
    current_ref = tag if tag in refs else current

    def version(name):
        match = re.fullmatch(r"v?(\d+(?:\.\d+){0,3})(?:-([0-9a-zA-Z.-]+))?", name)
        if not match:
            return None
        parts = tuple(map(int, match[1].split(".")))
        suffix = tuple((0, int(token)) if token.isdecimal() else (1, token.lower())
                       for token in (match[2] or "").split("."))
        return (parts + (0,) * (4 - len(parts)), match[2] is None, suffix)

    baseline = version(current) if current_ref == tag else None
    if baseline:
        candidates = []
        for ref in refs:
            if ref.startswith("refs/tags/") and not ref.endswith("^{}"):
                name = ref.removeprefix("refs/tags/")
                candidate = version(name)
                if candidate and candidate > baseline and (not baseline[1] or candidate[1]):
                    candidates.append((candidate, name, refs.get(ref + "^{}", refs[ref])))
        if candidates:
            _, name, head = max(candidates)
            return name if head != commit else None
    # Commit-pinned builds (40/64 hex SHA): offer update to HEAD (or a versioned tag on HEAD) when newer commits exist.
    if current_ref == current and re.fullmatch(r"[0-9a-fA-F]{40,64}", current):
        head = refs.get("HEAD")
        if head and head != commit:
            head_tags = []
            for ref in refs:
                if ref.startswith("refs/tags/") and not ref.endswith("^{}"):
                    target = refs.get(ref + "^{}", refs[ref])
                    if target == head:
                        name = ref.removeprefix("refs/tags/")
                        parsed_ver = version(name)
                        if parsed_ver:
                            head_tags.append((parsed_ver, name))
            if head_tags:
                return max(head_tags)[1]
            return "HEAD"
        return None
    if not current_ref.startswith("refs/") and current_ref != "HEAD":
        current_ref = f"refs/heads/{current_ref}"
    head = refs.get(current_ref + "^{}", refs.get(current_ref))
    return current if head and head != commit else None


def prepare_activity_run(project, fresh):
    root, work = configure_activity(project)
    names = queue(root)
    only = project["only"]
    if not names or (only and only not in names):
        raise ValueError("Build the selected source before running the benchmark.")
    catalog_ids = {row[0] for row in catalog(root)}
    unavailable = [slug for slug in ([only] if only else names)
                   if slug in catalog_ids and not installed_build(work, slug)]
    if unavailable:
        raise ValueError("Download the missing build(s) at the selected destination: " + ", ".join(unavailable))
    code = project["code"].strip().upper()
    info = read_json(root / "results" / "run-info.json", {}) if not fresh else {}
    if info and not code:
        code = info.get("code") or ""
    if info and code != (info.get("code") or ""):
        raise ValueError("Resume with the previous run code or start a fresh run.")
    if code and (not re.fullmatch(r"AV-[A-Z0-9]{4}-[A-Z0-9]{4}", code)
                 or code in {"AV-XXXX-XXXX", "AV-7K3Q-9M2P"}):
        raise ValueError("Enter an actiVIty run code or leave it blank for local testing.")
    return root, code, only


def zip_output_folder(project):
    value = project.get("zip_output", "").strip()
    if not value:
        return None
    folder = Path(value)
    if not folder.is_absolute():
        raise ValueError("Choose an absolute ZIP output folder.")
    folder = folder.resolve()
    if project["mode"] == "activity":
        root = Path(project["root"]).resolve()
        if folder == root / "zips":
            return None
        if any(folder.is_relative_to(root / name) for name in ("results", "zips", "gamelogs", "old-results")):
            raise ValueError("Choose a ZIP output folder outside the kit's benchmark data folders.")
    return folder


def check_zip_output(project):
    folder = zip_output_folder(project)
    if folder:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            pass
    return folder


def copy_result_zips(files, folder):
    count = 0
    for source in files:
        if not zipfile.is_zipfile(source):
            continue
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            shutil.copyfile(source, temporary)
            temporary.replace(folder / source.name)
        finally:
            temporary.unlink(missing_ok=True)
        count += 1
    return count


def export_activity_zips(project):
    destination = zip_output_folder(project)
    root = Path(project["root"])
    archives = sorted((root / "zips").glob("*.zip"))
    if not destination or not archives:
        return 0
    # Store the name with the session so resumes and manual exports use the same folder.
    results = root / "results"
    results.mkdir(exist_ok=True)
    marker = results / ".luna-zip-export"
    try:
        session = read_text(marker).strip()
    except FileNotFoundError:
        session = ""
    if not re.fullmatch(r"actiVIty-\d{8}-\d{6}-[0-9a-f]{8}", session):
        session = "actiVIty-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        atomic_text(marker, session)
    return copy_result_zips(archives, destination / session)


def repair_activity_pass_launcher(root):
    path = root / "scripts" / "bench.ps1"
    if not path.is_file():
        return
    source = read_text(path)
    unquoted = "Start-Process powershell -ArgumentList '-ExecutionPolicy', 'Bypass', '-File', $Play"
    if unquoted not in source:
        return
    # Windows PowerShell joins ArgumentList into one string. Quote the nested
    # launcher path too, since the kit lives under "Benchmark Studio" by default.
    repaired = source.replace(unquoted, unquoted[:-len("$Play")] + r'"`"$Play`""', 1)
    repaired = repaired.replace('Remove-Item "Env:$DataEnv"',
                                '$null = $launcher.Handle\nRemove-Item "Env:$DataEnv"', 1)
    wait = "    if (-not $p) { Start-Sleep -Milliseconds 500 }"
    if wait in repaired:
        repaired = repaired.replace(wait, r"""
    if (-not $p -and $launcher.HasExited -and $launcher.ExitCode -ne 0) {
        Write-Output "$Tag : launcher exited with code $($launcher.ExitCode)"
        $launchError = Join-Path $Out "$Tag.stderr.log"
        if (Test-Path -LiteralPath $launchError) { Get-Content -LiteralPath $launchError -Tail 6 }
        break
    }
""".lstrip("\n") + wait, 1)
    atomic_text(path, repaired, "utf-8-sig")


def start_activity(root, code, only, elevated, fresh):
    # Launch via a plain-text script + JSON payload instead of -EncodedCommand to avoid AV false positives.
    repair_activity_pass_launcher(root)
    (root / "STOP").unlink(missing_ok=True)
    scripts_dir = root / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    payload_path = scripts_dir / ".luna-run.json"
    launcher_path = scripts_dir / ".luna-run.ps1"
    write_json(payload_path, {"root": str(root), "code": code, "only": only, "fresh": fresh})
    body = r"""$ErrorActionPreference = 'Stop'
$d = Get-Content -LiteralPath (Join-Path $PSScriptRoot '.luna-run.json') -Raw | ConvertFrom-Json
Set-Location -LiteralPath $d.root
try {
    if ($d.fresh -and (@('results','zips','gamelogs') | Where-Object { Test-Path -LiteralPath $_ })) {
        $archive = Join-Path 'old-results' ((Get-Date -Format 'yyyy-MM-dd_HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0,6))
        New-Item -ItemType Directory -Path $archive -Force | Out-Null
        foreach ($item in 'results','zips','gamelogs') {
            if (Test-Path -LiteralPath $item) { Move-Item -LiteralPath $item -Destination $archive }
        }
    }
    & '.\Start-Bench.ps1' -Code $d.code -Only $d.only
    if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        Write-Host "Benchmark exited with code $LASTEXITCODE." -ForegroundColor Red
        Read-Host 'Press Enter to close'
        exit $LASTEXITCODE
    }
} catch {
    Write-Host $_ -ForegroundColor Red
    Read-Host 'Press Enter to close'
    exit 1
}
"""
    atomic_text(launcher_path, body, "utf-8-sig")
    args = ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(launcher_path)]
    if not elevated:
        return subprocess.Popen([POWERSHELL, *args], cwd=root, creationflags=CREATE_CONSOLE)
    # Windows PowerShell 5.1 Start-Process joins -ArgumentList without quoting spaces, so quote -File explicitly.
    quoted_file = '"' + str(launcher_path).replace('"', '""') + '"'
    escaped = quoted_file.replace("'", "''")
    broker = (
        "try { $p = Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') "
        f"-ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File','{escaped}') "
        "-Verb RunAs -Wait -PassThru -ErrorAction Stop; exit $p.ExitCode } catch { exit 1 }"
    )
    return subprocess.Popen([POWERSHELL, "-NoProfile", "-Command", broker],
                            cwd=root, creationflags=HIDDEN)


def custom_fields(project):
    root = Path(project["root"])
    manifest = read_json(root / "benchkit.json")
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("The custom kit requires benchkit.json with version 1.")
    for key in ("build", "run"):
        values = manifest.get(key, {})
        if not isinstance(values, dict):
            raise ValueError(f"{key} must be a JSON object.")
    return root, manifest


def custom_runs(manifest):
    defaults = manifest.get("run", {})
    entries = manifest.get("runs", [{"id": "capture"}])
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("The benchmark queue must be a JSON array of run objects.")
    runs = {}
    for entry in entries:
        run_id = entry.get("id")
        if (not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", run_id)
                or Path(run_id).is_reserved()):
            raise ValueError("Give every queued run a short ID using letters, numbers, dashes, or underscores.")
        combined = {**defaults, **entry}
        if not combined.get("enabled", True):
            continue
        if any(existing.casefold() == run_id.casefold() for existing in runs):
            raise ValueError(f"The queue contains duplicate run ID {run_id}.")
        runs[run_id] = combined
    return runs


def platform_option(values, field, default):
    options = values.get(field, {})
    if not isinstance(options, dict):
        raise ValueError(f"{field} must be a JSON object keyed by platform.")
    return options.get(PLATFORM, default)


def native_command(values, expand, default):
    command = platform_option(values, "platform_commands", values.get("command", default))
    if not isinstance(command, list) or not all(isinstance(arg, str) for arg in command):
        raise ValueError("Commands must be JSON arrays of strings.")
    args = [expand(arg) for arg in command]
    if not args or not args[0]:
        raise ValueError("Configure a command in benchkit.json or pick the game executable.")
    if not WINDOWS and Path(args[0]).is_absolute() and Path(args[0]).is_file() and not os.access(args[0], os.X_OK):
        raise ValueError(f"This file lacks execute permission: {args[0]}. Pick a launcher or configure a command to run it.")
    cwd = Path(expand(values.get("cwd", "{build}"))).resolve()
    env = values.get("environment", {})
    if not isinstance(env, dict) or not all(isinstance(value, str) for value in env.values()):
        raise ValueError("Environment values must be strings.")
    return args, cwd, {key: expand(value) for key, value in env.items()}


def collector_entries(runs, expand, run_path):
    entries = []
    captures = set()
    for run_id, values in runs.items():
        def for_run(value):
            return expand(value, run_id)

        args, cwd, env = native_command(values, for_run, ["{game}"])
        if not cwd.is_dir():
            raise ValueError(f"The working folder for {run_id} does not exist: {cwd}")
        duration = float(values.get("duration_seconds", 60))
        if not math.isfinite(duration) or duration < 1:
            raise ValueError(f"Use a duration of at least one second for {run_id}.")
        entry = {**values, "id": run_id, "cwd": str(cwd), "platform_commands": {PLATFORM: args},
                 "environment": env, "duration_seconds": duration}
        for key in ("save_source", "save_target"):
            if entry.get(key):
                entry[key] = for_run(entry[key])
        if entry.get("save_target") and not Path(entry["save_target"]).resolve().is_relative_to(run_path.resolve()):
            raise ValueError("Set save_target inside {output} to stage a fresh save copy.")
        frame = platform_option(values, "platform_frame_csv", values.get("frame_csv"))
        if frame:
            frame_path = (cwd / for_run(frame)).resolve()
            if frame_path.exists():
                raise ValueError("The frame CSV already exists. Use a unique path such as {output}/{run}-frames.csv.")
            if frame_path in captures:
                raise ValueError("Queue entries need different frame CSV paths. Include {run} in each path.")
            captures.add(frame_path)
            entry["platform_frame_csv"] = {PLATFORM: str(frame_path)}
            tool = platform_option(values, "platform_capture_tools", values.get("capture_tool", "Frame CSV"))
            entry["platform_capture_tools"] = {PLATFORM: tool}
        entries.append(entry)
    return entries


def custom_operation(project, runner, operation, log):
    root, manifest = custom_fields(project)
    work = validate_paths(project, game_required=False)
    values = manifest.get(operation, {})
    source = project["source"].strip()
    remote = source.startswith("https://")
    if remote:
        url = urlsplit(source)
        if not url.hostname or url.username or any(c.isspace() for c in source):
            raise ValueError("Enter an HTTPS Git URL without credentials.")
    elif source and not (Path(source).is_absolute() and Path(source).is_dir()):
        raise ValueError("Choose a local source folder or enter an HTTPS Git URL.")
    clone = work / ".benchstudio-source" / root.name
    stage = clone if remote else Path(source or root)
    run_path = work / "benchmark-results" / root.name / (
        datetime.now().strftime("%Y-%m-%d_%H%M%S") + "-" + uuid.uuid4().hex[:6])
    locations = {"source": str(stage), "build": str(work), "game": project["game"],
                 "game_dir": str(Path(project["game"]).parent) if project["game"] else str(work),
                 "kit": str(root), "output": str(run_path)}

    def expand(value, run_id="capture"):
        return re.sub(r"\{(source|build|game|game_dir|kit|output|run)\}",
                      lambda m: run_id if m[1] == "run" else locations[m[1]], value)

    if operation == "build":
        args, cwd, env = native_command(values, expand, [])
    work.mkdir(parents=True, exist_ok=True)
    if operation == "build" and remote:
        ref = project["ref"].strip()
        git = ["git", "-C", str(stage)]
        if stage.exists():
            existing = subprocess.check_output([*git, "remote", "get-url", "origin"],
                                               text=True, creationflags=HIDDEN, env=native_environment()).strip()
            if existing != source:
                raise ValueError(f"The source URL changed. Choose a new build folder or move {stage}.")
            run_logged([*git, "fetch", "origin"], work, {}, log)
        else:
            stage.parent.mkdir(parents=True, exist_ok=True)
            run_logged(["git", "clone", "--", source, str(stage)], work, {}, log)
        if ref:
            revision = subprocess.check_output([*git, "rev-parse", "--verify", "--end-of-options",
                                                ref + "^{commit}"], text=True, creationflags=HIDDEN,
                                               env=native_environment()).strip()
            run_logged([*git, "checkout", "--detach", revision], work, {}, log)
        else:
            run_logged([*git, "checkout", "--detach", "origin/HEAD"], work, {}, log)
    if operation == "build":
        if not cwd.is_dir():
            raise ValueError(f"The command working folder does not exist: {cwd}")
        run_logged(args, cwd, env, log)
        return
    zip_destination = check_zip_output(project)
    if not runner.is_file():
        raise ValueError("The bundled UniversalFAIRkit runner is missing.")
    interval = float(manifest.get("sample_interval_seconds", 1))
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("Use a positive sampling interval.")
    runs = custom_runs(manifest)
    only = project.get("only", "")
    if only:
        if only not in runs:
            raise ValueError("Choose an enabled benchmark run from the queue.")
        runs = {only: runs[only]}
    if not runs:
        raise ValueError("Enable at least one benchmark run in benchkit.json.")
    entries = collector_entries(runs, expand, run_path)
    run_path.mkdir(parents=True)
    config = run_path / "config.json"
    write_json(config, {"results_dir": str(run_path), "sample_interval_seconds": interval, "runs": entries})
    if getattr(sys, "frozen", False):
        # The windowed executable has no Python console streams. Its collector mode opens the job log itself.
        log.write(b"> Starting the bundled UniversalFAIRkit collector\n")
        child = subprocess.run([sys.executable, "--collect", str(runner), str(config), str(log.name)],
                               cwd=run_path, check=False)
        if child.returncode:
            raise RuntimeError(f"The collector exited with code {child.returncode}. See the job log.")
    else:
        run_logged([sys.executable, str(runner), "--config", str(config)], run_path, {}, log)
    if zip_destination:
        archives = [run_path / f"{entry['id']}.zip" for entry in entries]
        if copy_result_zips(archives, zip_destination / run_path.name) != len(archives):
            raise RuntimeError("The collector did not produce every ZIP. See the job log.")


def run_logged(args, cwd, env, log):
    log.write(("> " + (subprocess.list2cmdline(args) if WINDOWS else shlex.join(args)) + "\n").encode("utf-8"))
    child = subprocess.run(args, cwd=cwd, env=native_environment(env), stdout=log, stderr=subprocess.STDOUT,
                           creationflags=HIDDEN, check=False)
    if child.returncode:
        raise RuntimeError(f"{Path(args[0]).name} exited with code {child.returncode}. See the job log.")


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (TypeError, ValueError):
        return None


def csv_series(raw, x, y):
    if raw is None:
        return []
    points = []
    for row in csv.DictReader(io.StringIO(raw)):
        t, v = number(row.get(x)), number(row.get(y))
        if t is not None and v is not None:
            points.append((t, v))
    return points


def result_records(file_names, read, group, run):
    records = []
    for name in sorted(set(file_names) & {"openworld.json", "openworld-rtoff.json", "prologue.json", "run.json"}):
        try:
            raw = read(name)
            summary = json.loads(raw) if raw else None
        except (ValueError, UnicodeError, OSError, zipfile.BadZipFile):
            continue
        if not isinstance(summary, dict):
            continue
        tag = name.removesuffix(".json")
        frame = summary.get("frame_times") or {}
        game_trace = [] if tag == "run" else csv_series(read(tag + ".csv"), "t", "fps")
        memory_trace = (csv_series(read("samples.csv"), "elapsed_s", "process_rss_mib") if tag == "run"
                        else csv_series(read(tag + ".mem.csv"), "t", "game_ws_mb"))
        memory = [value for _, value in memory_trace]
        records.append({"label": f"{run} / {tag}", "scope": group, "pass": tag,
                        "capture": number(frame.get("avg_fps", summary.get("frametime_avg_fps"))),
                        "game": number(summary.get("avg_fps")),
                        "p99": number(frame.get("p99_ms", summary.get("p99_ms"))),
                        "ram": number(summary.get("ram_ws_peak_mb", max(memory, default=None))),
                        "game_trace": game_trace, "ram_trace": memory_trace,
                        "status": ("Crashed" if summary.get("crashed") else
                                   "World not reached" if summary.get("reached_world") is False else
                                   f"Exit {summary['exit_code']}" if summary.get("exit_code") else "Recorded")})
    return records


def folder_results(folder, scope, label=""):
    if not folder.is_dir():
        return []
    def load(name):
        try:
            return read_text(folder / name)
        except (UnicodeError, OSError):
            return None
    return result_records((p.name for p in folder.iterdir() if p.is_file()), load, scope, label or folder.name)


def zip_results(path):
    with zipfile.ZipFile(path) as archive:
        parents = {}
        for entry in archive.infolist():
            if not entry.is_dir():
                part = PurePosixPath(entry.filename)
                parents.setdefault(part.parent, {})[part.name] = entry
        output = []
        for parent, names in parents.items():
            def load(name):
                entry = names.get(name)
                if not entry or entry.file_size > 32 * 1024 * 1024:
                    return None
                return archive.read(entry).decode("utf-8-sig", errors="replace")
            suffix = "" if parent == PurePosixPath(".") else f" / {parent.name}"
            output.extend(result_records(names, load, "Imported", path.stem + suffix))
        return output


def results(project):
    root = Path(project["root"])
    all_results = []
    if project["mode"] == "activity":
        sessions = [("Current", root / "results")]
        sessions.extend((folder.name, folder / "results") for folder in sorted((root / "old-results").glob("*")))
        for scope, directory in sessions:
            for folder in sorted(directory.glob("*")):
                all_results.extend(folder_results(folder, scope))
    elif project["build_dir"]:
        work = Path(project["build_dir"]) / "benchmark-results" / root.name
        for folder in sorted(work.glob("*/*")):
            if folder.is_dir():
                label = folder.parent.name if folder.name == "capture" else f"{folder.parent.name} / {folder.name}"
                all_results.extend(folder_results(folder, "Custom runs", label))
    for name in project.get("imports", []):
        try:
            all_results.extend(zip_results(Path(name)))
        except (OSError, ValueError, zipfile.BadZipFile):
            continue
    return all_results


def _sha_record(key, name, category, path, status, actual="", expected="", detail=""):
    assert status in SHA_STATUSES
    return {
        "key": key,
        "name": name,
        "category": category,
        "path": str(path) if path else "",
        "status": status,
        "actual": actual,
        "expected": expected,
        "detail": detail,
    }


def _check_file_sha(key, name, category, path, expected="", recorded="", missing_detail="File not found"):
    target = Path(path) if path else None
    if target is None or not target.is_file():
        return _sha_record(key, name, category, target, "missing", "", expected or recorded, missing_detail)
    actual = file_sha256(target)
    if expected:
        ok = actual == expected
        status = "verified" if ok else "mismatch"
        detail = "Matches expected SHA-256" if ok else f"Expected {expected[:12]}…"
        return _sha_record(key, name, category, target, status, actual, expected, detail)
    if recorded:
        ok = actual == recorded
        status = "verified" if ok else "modified"
        detail = "Matches build-time SHA-256" if ok else "Changed since build completed"
        return _sha_record(key, name, category, target, status, actual, recorded, detail)
    return _sha_record(key, name, category, target, "unpinned", actual, "", "No expected SHA-256 pinned yet")


def _check_presentmon_shas(project, root, manifest, expected_map):
    records = []
    kit_pm = root / "tools" / "PresentMon.exe"
    official_pm = manifest.get("presentmon", "")
    records.append(_check_file_sha(
        "presentmon", "PresentMon.exe (kit)", "Tool", kit_pm,
        expected=expected_map.get("presentmon") or official_pm,
        missing_detail="Not downloaded yet",
    ))
    custom_pm = (project.get("presentmon") or "").strip()
    if custom_pm:
        custom_path = Path(custom_pm)
        try:
            same = custom_path.resolve() == kit_pm.resolve()
        except OSError:
            same = False
        if not same:
            records.append(_check_file_sha(
                "presentmon_custom", f"PresentMon ({custom_path.name})", "Tool", custom_path,
                expected=expected_map.get("presentmon_custom") or official_pm,
            ))
    return records


def _check_runtime_shas(work, manifest, has_installed):
    records = []
    if not work:
        return records
    runtimes_dir = work / "runtimes"
    if runtimes_dir.is_dir() or has_installed:
        for rel, sha in manifest.get("runtime_files", {}).items():
            records.append(_check_file_sha(
                f"runtime:{rel}", rel, "Runtime DLL", runtimes_dir / rel,
                expected=sha, missing_detail="Not downloaded yet",
            ))
    downloads_dir = work / "downloads"
    for fname, sha in manifest.get("archives", {}).items():
        archive_path = downloads_dir / fname
        if archive_path.is_file():
            records.append(_check_file_sha(
                f"archive:{fname}", fname, "Archive", archive_path, expected=sha,
            ))
    return records


def _check_git_commit_sha(work, slug, row, info):
    src_dir = work / f"{slug}-src"
    git = shutil.which("git")
    if not (src_dir / ".git").exists() or not git:
        return None
    expected_commit = str(info.get("commit") or "").strip().lower()
    pinned_ref = row[3].strip().lower() if len(row) > 3 else ""
    if re.fullmatch(r"[0-9a-f]{40,64}", pinned_ref):
        expected_commit = pinned_ref
    try:
        res = subprocess.run([git, "-C", str(src_dir), "rev-parse", "HEAD"], timeout=8, check=False,
                             capture_output=True, text=True, creationflags=HIDDEN)
    except (OSError, subprocess.SubprocessError) as error:
        return _sha_record(f"build_commit:{slug}", f"{row[1]} (git HEAD)", "Build commit", src_dir,
                           "mismatch", "", expected_commit, f"Git check failed: {error}")
    actual_commit = res.stdout.strip().lower() if res.returncode == 0 else ""
    if res.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", actual_commit):
        return _sha_record(f"build_commit:{slug}", f"{row[1]} (git HEAD)", "Build commit", src_dir,
                           "mismatch", actual_commit, expected_commit, "Could not read git HEAD commit")
    if not expected_commit:
        return _sha_record(f"build_commit:{slug}", f"{row[1]} (git HEAD)", "Build commit", src_dir,
                           "unpinned", actual_commit, "", "No recorded commit SHA")
    ok = actual_commit == expected_commit
    detail = "Matches recorded commit" if ok else f"Expected {expected_commit[:12]}…"
    return _sha_record(f"build_commit:{slug}", f"{row[1]} (git HEAD)", "Build commit", src_dir,
                       "verified" if ok else "mismatch", actual_commit, expected_commit, detail)


def _check_build_runtime_dlls(work, slug, display, manifest):
    run_dir = work / f"{slug}-run"
    d3d12_dir = work / f"{slug}-src" / "target" / "release" / "D3D12"
    runtime_map = manifest.get("runtime_files", {})
    if run_dir.is_dir():
        pairs = list(runtime_map.items())
        base_dir = run_dir
    elif d3d12_dir.is_dir():
        pairs = [(rel, sha) for rel, sha in runtime_map.items() if rel.startswith("D3D12\\")]
        base_dir = work / f"{slug}-src" / "target" / "release"
    else:
        return []
    if not pairs:
        return []
    failures = []
    for rel, sha in pairs:
        rec = _check_file_sha(f"build_dll:{slug}:{rel}", f"{display} · {rel}", "Build DLL",
                              base_dir / rel, expected=sha)
        if rec["status"] != "verified":
            failures.append(rec)
    if failures:
        return failures
    return [_sha_record(f"build_dlls:{slug}", f"{display} runtime DLLs ({len(pairs)}/{len(pairs)})",
                        "Build DLL", base_dir, "verified", "", "", "All copied runtime DLLs match SHA-256")]


def _check_build_shas(project, root, work, manifest, expected_map, slugs=None):
    if not work:
        return []
    records = []
    allowed = set(slugs) if slugs is not None else None
    for row in catalog(root)[:MAX_SCAN_ITEMS]:
        slug, display = row[0], row[1]
        if allowed is not None and slug not in allowed:
            continue
        info = installed_build(work, slug)
        if not info:
            continue
        exe_path = build_executable(work, slug, info)
        records.append(_check_file_sha(
            f"build:{slug}", f"{display} ({exe_path.name})", "Build", exe_path,
            expected=expected_map.get(f"build:{slug}", ""),
            recorded=str(info.get("exeSha256") or "").upper(),
        ))
        commit_rec = _check_git_commit_sha(work, slug, row, info)
        if commit_rec:
            records.append(commit_rec)
        records.extend(_check_build_runtime_dlls(work, slug, display, manifest))
    return records


def verify_project_shas(project, slugs=None):
    if not isinstance(project, dict) or not project.get("root"):
        raise ValueError("Invalid project configuration.")
    expected_map = project.get("expected_sha256") or {}
    records = []
    if project.get("mode") == "activity":
        root = Path(project["root"])
        manifest = activity_sha_manifest(root)
        raw_work = (project.get("build_dir") or "").strip()
        work = Path(raw_work) if raw_work and Path(raw_work).is_absolute() else None
        has_installed = bool(work and any(installed_build(work, row[0]) for row in catalog(root)[:MAX_SCAN_ITEMS]))
        records.extend(_check_presentmon_shas(project, root, manifest, expected_map))
        records.extend(_check_runtime_shas(work, manifest, has_installed))
        records.extend(_check_build_shas(project, root, work, manifest, expected_map, slugs))
    game_path = (project.get("game") or "").strip()
    if game_path:
        exe = Path(game_path)
        records.append(_check_file_sha("game", f"Game ({exe.name})", "Game", exe,
                                       expected=expected_map.get("game", "")))
    assert len(records) <= MAX_SCAN_ITEMS
    return records


def find_defender():
    program_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    platform_root = program_data / "Microsoft" / "Windows Defender" / "Platform"
    if platform_root.is_dir():
        versions = sorted((p for p in platform_root.iterdir() if p.is_dir()),
                          key=lambda p: p.name, reverse=True)[:64]
        for folder in versions:
            candidate = folder / "MpCmdRun.exe"
            if candidate.is_file():
                return candidate
    fallback = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Windows Defender" / "MpCmdRun.exe"
    return fallback if fallback.is_file() else None


def _classify_defender_result(returncode, combined):
    if returncode == 0:
        status, detail = "clean", "No threats found (Windows Defender)"
    elif returncode == 2:
        lower = combined.lower()
        is_threat = (bool(re.search(r"found\s+[1-9]\d*\s+threat", lower))
                     or "list of threats" in lower
                     or ("threat" in lower and "no threats" not in lower))
        if is_threat:
            status, detail = "threat", "Threat detected by Windows Defender (remediation disabled)"
        else:
            lines = [line.strip() for line in combined.splitlines() if line.strip()]
            status = "error"
            detail = lines[-1] if lines else "Windows Defender could not complete the scan (exit 2)."
    else:
        status = "error"
        detail = f"Windows Defender exited with code {returncode}."
    assert status in DEFENDER_STATUSES
    return status, detail


def scan_malware_defender(target, timeout=180):
    if timeout <= 0:
        raise ValueError("Defender scan timeout must be positive.")
    target_path = Path(target)
    defender = find_defender()
    if defender is None:
        result = {"path": str(target_path), "status": "unavailable",
                  "detail": "Windows Defender (MpCmdRun.exe) was not found.", "output": ""}
    elif not target_path.exists():
        result = {"path": str(target_path), "status": "error",
                  "detail": "Target path does not exist.", "output": ""}
    else:
        args = [str(defender), "-Scan", "-ScanType", "3", "-File", str(target_path), "-DisableRemediation"]
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                                  check=False, creationflags=HIDDEN)
            combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
            status, detail = _classify_defender_result(proc.returncode, combined)
            result = {"path": str(target_path), "status": status, "detail": detail, "output": combined}
        except (OSError, subprocess.SubprocessError) as error:
            result = {"path": str(target_path), "status": "error",
                      "detail": f"Defender scan failed: {error}", "output": ""}
    assert result["status"] in DEFENDER_STATUSES
    return result


# ---------------------------------------------------------------------------
# App auto-updater (GitHub releases redirect + SHA-256 verification)
# ---------------------------------------------------------------------------

def parse_semver(value):
    match = re.fullmatch(r"v?(\d+(?:\.\d+){1,3})(?:-([0-9A-Za-z][0-9A-Za-z.-]*))?", str(value or "").strip())
    if not match:
        return None
    parts = tuple(int(p) for p in match.group(1).split("."))
    return parts + (0,) * (4 - len(parts))


def version_key(value):
    base = parse_semver(value)
    if base is None:
        return None
    match = re.fullmatch(r"v?(\d+(?:\.\d+){1,3})(?:-([0-9A-Za-z][0-9A-Za-z.-]*))?", str(value or "").strip())
    suffix = match.group(2)
    if not suffix:
        return base + (1, ())
    pre = tuple((0, int(part), "") if part.isdigit() else (1, 0, part)
                for part in re.split(r"[.-]", suffix))
    return base + (0, pre)


def is_prerelease_version(value):
    match = re.fullmatch(r"v?(\d+(?:\.\d+){1,3})(?:-([0-9A-Za-z][0-9A-Za-z.-]*))?", str(value or "").strip())
    return bool(match and match.group(2))


def parse_sha256sums(text):
    hashes = {}
    for line in (text or "").splitlines():
        match = re.match(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if match:
            hashes[match.group(2).strip()] = match.group(1).lower()
    return hashes


def _platform_release_asset(version):
    if WINDOWS:
        return f"Benchmark-Studio-{version}-win-x64.exe"
    if PLATFORM == "linux":
        return f"LUNA-Benchmark-Studio-{version}-linux-x86_64.tar.gz"
    return ""


def _installed_app_sha():
    if getattr(sys, "frozen", False) and WINDOWS:
        exe = Path(sys.executable)
        if exe.is_file():
            return file_sha256(exe).lower()
    marker = DATA / "updates" / "installed-release-sha.txt"
    if marker.is_file():
        return normalize_sha256(read_text(marker)).lower()
    return ""


def _check_git_source_update(repo=APP_REPO, timeout=12):
    if getattr(sys, "frozen", False) or not (APP / ".git").exists():
        return None
    git = shutil.which("git")
    if not git:
        return None
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    local_head = subprocess.check_output([git, "-C", str(APP), "rev-parse", "HEAD"],
                                         text=True, timeout=timeout, creationflags=HIDDEN, env=env).strip()
    remote = subprocess.check_output([git, "-C", str(APP), "ls-remote", "origin", "HEAD"],
                                     text=True, timeout=timeout, creationflags=HIDDEN, env=env).strip()
    remote_head = remote.split()[0] if remote else ""
    if remote_head and re.fullmatch(r"[0-9a-f]{40,64}", remote_head) and remote_head != local_head:
        return {
            "version": f"{APP_VERSION} ({remote_head[:7]})",
            "tag": remote_head[:7],
            "hotfix": True,
            "release_url": f"https://github.com/{repo}/commit/{remote_head}",
            "asset_name": "",
            "asset_url": "",
            "sha256": remote_head,
        }
    return None


def check_app_update(current_version=APP_VERSION, repo=APP_REPO, timeout=12, local_sha=None, channel="stable"):
    headers = {"User-Agent": f"LUNA-Benchmark-Studio/{current_version}"}
    prerelease = str(channel or "").strip().lower() in ("prerelease", "pre-release", "beta", "preview", "all")
    asset_url_override = ""
    if prerelease:
        api_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
        api_headers = {**headers, "Accept": "application/vnd.github+json"}
        req = urllib.request.Request(api_url, headers=api_headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            releases = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(releases, list):
            return None
        item = next((r for r in releases if isinstance(r, dict) and not r.get("draft") and r.get("tag_name")), None)
        if not item:
            return None
        tag = item["tag_name"]
        version = tag.lstrip("vV")
        preferred = _platform_release_asset(version)
        assets = [a for a in (item.get("assets") or []) if isinstance(a, dict) and a.get("name")]
        chosen = next((a for a in assets if a.get("name") == preferred), None)
        if chosen is None and WINDOWS:
            chosen = next((a for a in assets if str(a.get("name")).endswith("-win-x64.exe")), None)
        elif chosen is None and PLATFORM == "linux":
            chosen = next((a for a in assets if str(a.get("name")).endswith(".tar.gz")), None)
        asset_name = chosen["name"] if chosen else preferred
        asset_url_override = (chosen.get("browser_download_url") or "") if chosen else ""
    else:
        latest_url = f"https://github.com/{repo}/releases/latest"
        req = urllib.request.Request(latest_url, method="HEAD", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final_url = resp.geturl()
        except urllib.error.HTTPError as err:
            if err.code == 405:
                req = urllib.request.Request(latest_url, headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    final_url = resp.geturl()
            else:
                raise
        match = re.search(r"/releases/tag/([^/?#]+)$", urlsplit(final_url).path)
        if not match:
            return _check_git_source_update(repo=repo, timeout=timeout)
        tag = unquote(match.group(1))
        version = tag.lstrip("vV")
        asset_name = _platform_release_asset(version)
    remote_ver = parse_semver(tag)
    local_ver = parse_semver(current_version)
    remote_key = version_key(tag)
    local_key = version_key(current_version)
    if not remote_ver or not local_ver or remote_key < local_key:
        return None
    base = f"https://github.com/{repo}/releases/download/{tag}"
    expected_sha = ""
    if asset_name:
        try:
            sums_req = urllib.request.Request(f"{base}/SHA256SUMS.txt", headers=headers)
            with urllib.request.urlopen(sums_req, timeout=timeout) as resp:
                sums_text = resp.read(65536).decode("utf-8", errors="replace")
            sums = parse_sha256sums(sums_text)
            expected_sha = sums.get(asset_name) or sums.get(_platform_release_asset(version)) or ""
        except (OSError, urllib.error.URLError):
            expected_sha = ""
    hotfix = False
    if remote_key == local_key:
        if not getattr(sys, "frozen", False) and local_sha is None:
            return _check_git_source_update(repo=repo, timeout=timeout)
        installed = (local_sha if local_sha is not None else _installed_app_sha()).lower()
        if not expected_sha or not installed or expected_sha == installed:
            return None
        hotfix = True
    return {
        "version": f"{version} (new fix)" if hotfix else version,
        "tag": tag,
        "hotfix": hotfix,
        "release_url": f"https://github.com/{repo}/releases/tag/{tag}",
        "asset_name": asset_name,
        "asset_url": asset_url_override or (f"{base}/{asset_name}" if asset_name else ""),
        "sha256": expected_sha,
    }


def download_app_update(update_info, dest_dir=None, progress=None, timeout=60):
    asset_url = update_info.get("asset_url") or ""
    asset_name = update_info.get("asset_name") or ""
    if not asset_url or not asset_name:
        raise RuntimeError("No downloadable package is available for this platform.")
    folder = Path(dest_dir) if dest_dir else (DATA / "updates")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / asset_name
    expected = (update_info.get("sha256") or "").lower()
    if target.is_file() and expected and file_sha256(target).lower() == expected:
        return target
    req = urllib.request.Request(asset_url, headers={"User-Agent": f"LUNA-Benchmark-Studio/{APP_VERSION}"})
    hasher = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".update-", suffix=".part", delete=False) as stream:
        part = Path(stream.name)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                for _ in range(100000):
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    stream.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if progress:
                        progress(downloaded, total)
        except BaseException:
            stream.close()
            part.unlink(missing_ok=True)
            raise
    digest = hasher.hexdigest().lower()
    if expected and digest != expected:
        part.unlink(missing_ok=True)
        raise RuntimeError("Downloaded update failed SHA-256 verification and was discarded.")
    part.replace(target)
    return target


def _write_windows_updater(staged, target_exe, pid):
    token = uuid.uuid4().hex[:8]
    script = Path(tempfile.gettempdir()) / f"luna-update-{token}.cmd"
    # Plain-text batch script: wait for current PID, replace EXE, relaunch, self-delete.
    body = (
        "@echo off\r\n"
        "setlocal\r\n"
        f"set \"PID={int(pid)}\"\r\n"
        f"set \"SRC={staged}\"\r\n"
        f"set \"DST={target_exe}\"\r\n"
        f"set \"OLD=%DST%.old-{token}\"\r\n"
        f"set \"LOG=%TEMP%\\luna-update-{token}.log\"\r\n"
        "echo [%date% %time%] updater start >> \"%LOG%\"\r\n"
        "for /L %%i in (1,1,30) do (\r\n"
        "  tasklist /FI \"PID eq %PID%\" 2>nul | find \"%PID%\" >nul\r\n"
        "  if errorlevel 1 goto :apply\r\n"
        "  ping -n 2 127.0.0.1 >nul\r\n"
        ")\r\n"
        ":apply\r\n"
        "for %%F in (\"%DST%\") do set \"DSTNAME=%%~nxF\"\r\n"
        "for %%F in (\"%OLD%\") do set \"OLDNAME=%%~nxF\"\r\n"
        "ren \"%DST%\" \"%OLDNAME%\" >> \"%LOG%\" 2>&1\r\n"
        "for /L %%i in (1,1,30) do (\r\n"
        "  move /Y \"%SRC%\" \"%DST%\" >> \"%LOG%\" 2>&1\r\n"
        "  if not errorlevel 1 goto :launch\r\n"
        "  ping -n 2 127.0.0.1 >nul\r\n"
        ")\r\n"
        "echo [%date% %time%] updater FAILED >> \"%LOG%\"\r\n"
        "if exist \"%OLD%\" ren \"%OLD%\" \"%DSTNAME%\"\r\n"
        "del \"%~f0\" >nul 2>&1\r\n"
        "exit /b 1\r\n"
        ":launch\r\n"
        "echo [%date% %time%] updater launch >> \"%LOG%\"\r\n"
        "start \"\" \"%DST%\"\r\n"
        "if not exist \"%OLD%\" goto :done\r\n"
        "for /L %%i in (1,1,10) do (\r\n"
        "  del \"%OLD%\" >> \"%LOG%\" 2>&1\r\n"
        "  if not errorlevel 1 goto :done\r\n"
        "  ping -n 2 127.0.0.1 >nul\r\n"
        ")\r\n"
        ":done\r\n"
        "echo [%date% %time%] updater done >> \"%LOG%\"\r\n"
        "del \"%~f0\" >nul 2>&1\r\n"
    )
    atomic_text(script, body, "ascii")
    return script


def _apply_linux_update(archive_path, target_exe):
    target_exe = Path(target_exe).resolve()
    with tarfile.open(archive_path, "r:gz") as tar:
        member = next((m for m in tar.getmembers()
                       if m.isfile() and Path(m.name).name == "luna-benchmark-studio"), None)
        if member is None:
            raise RuntimeError("Update archive does not contain luna-benchmark-studio.")
        extracted = tar.extractfile(member)
        if extracted is None:
            raise RuntimeError("Could not read binary from update archive.")
        with tempfile.NamedTemporaryFile(dir=target_exe.parent, prefix=".luna-upd-", delete=False) as out:
            staged = Path(out.name)
            shutil.copyfileobj(extracted, out)
    try:
        os.chmod(staged, 0o755)
        os.replace(staged, target_exe)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    marker = DATA / "updates" / "installed-release-sha.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    atomic_text(marker, file_sha256(archive_path).lower() + "\n")
    subprocess.Popen([str(target_exe)], env=native_environment(), start_new_session=True)
    return "restarting"


def apply_app_update(downloaded_path=None, *, target_exe=None, pid=None):
    if getattr(sys, "frozen", False):
        if not downloaded_path or not Path(downloaded_path).is_file():
            raise RuntimeError("Downloaded update file is missing.")
        exe = Path(target_exe or sys.executable).resolve()
        if WINDOWS:
            script = _write_windows_updater(Path(downloaded_path).resolve(), exe, pid or os.getpid())
            subprocess.Popen(["cmd.exe", "/c", str(script)], creationflags=HIDDEN, close_fds=True)
            return "restarting"
        if PLATFORM == "linux":
            return _apply_linux_update(Path(downloaded_path), exe)
        raise RuntimeError("Self-update is supported on Windows and Linux builds.")
    if (APP / ".git").exists() and shutil.which("git"):
        status = subprocess.check_output(["git", "-C", str(APP), "status", "--porcelain"],
                                         text=True, creationflags=HIDDEN, env=native_environment()).strip()
        if status:
            raise RuntimeError("Local Git changes detected; commit or stash them before auto-updating.")
        subprocess.run(["git", "-C", str(APP), "pull", "--ff-only"], check=True,
                       creationflags=HIDDEN, env=native_environment())
        subprocess.Popen([sys.executable, str(APP / "benchdesk.py")], cwd=APP, env=native_environment())
        return "restarting"
    raise RuntimeError("Auto-update requires a standalone build or a Git checkout.")
