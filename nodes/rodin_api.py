"""Single-image Rodin Gen-2.5 client. Never replay a generation submission."""
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import requests

BASE = "https://api.hyper3d.com/api/v2"
PUBLIC_KEY = "vibecoding"
TRIAL = "Upload with public trial"
PERSONAL = "Upload with personal key (may spend credits)"


class RodinError(Exception):
    """Only local, safe messages may reach the manifest."""


class RodinInputError(RodinError):
    """Changing credentials cannot fix these errors."""


class RodinDownloadError(RodinError):
    """The generation completed. Never ask the user to generate it again."""


class _RetryDownload(Exception):
    def __init__(self, delay=0):
        self.delay = delay


_INPUT_ERRORS = {
    "INVALID_REQUEST": "check the image and generation settings",
    "IMAGE_CONTENT_VIOLATION": "image rejected by content checks",
    "API_OBJECT_NOT_FOUND_ON_IMAGE": "no object detected in the image",
}


def _retry_after(response):
    value = response.headers.get("Retry-After", "").strip()
    return int(value) if value.isdecimal() else 0


def _post(session, endpoint, key, **kwargs):
    response = session.post(
        f"{BASE}/{endpoint}", headers={"Authorization": f"Bearer {key}"},
        allow_redirects=False, timeout=(10, 90), **kwargs
    )
    if response.status_code == 429 and endpoint == "status":
        return None, _retry_after(response)
    if endpoint == "download" and response.status_code in (429, 500, 502, 503, 504):
        raise _RetryDownload(_retry_after(response))
    if endpoint == "rodin" and response.status_code == 400:
        raise RodinInputError("invalid image or generation settings")
    if not 200 <= response.status_code < 300:
        raise RodinError(f"{endpoint} returned HTTP {response.status_code}")
    data = response.json()
    error = data.get("error")
    if error:
        if endpoint == "rodin" and error in _INPUT_ERRORS:
            raise RodinInputError(_INPUT_ERRORS[error])
        if error == "API_INSUFFICIENT_FUNDS":
            raise RodinError("insufficient credits")
        if error in ("API_NO_ACTIVE_SUBSCRIPTION", "API_SUBSCRIPTION_PLAN_TOO_LOW"):
            raise RodinError("API access unavailable")
        if error == "API_PARALLELISM_LIMIT_REACHED":
            raise RodinError("too many active jobs")
        raise RodinError(f"{endpoint} was rejected")
    return data, 0


def _wait(session, key, subscription, expected):
    deadline = time.monotonic() + 1200
    delay = 5
    while time.monotonic() + delay < deadline:
        time.sleep(delay)
        data, retry = _post(session, "status", key, json={"subscription_key": subscription})
        delay = max(retry, min(30, delay * 2))
        if data is None:
            continue
        jobs = data["jobs"]
        if any(job["status"] == "Failed" for job in jobs):
            raise RodinError("generation failed")
        # The number of steps depends on material and fast export settings.
        if (len(jobs) == len(expected) and {job["uuid"] for job in jobs} == expected
                and all(job["status"] == "Done" for job in jobs)):
            return
    raise RodinError("polling timed out")


def _save_glb(url, destination):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username is not None:
        raise RodinError("invalid GLB link")

    # A separate session keeps API credentials and cookies off the storage host.
    with requests.Session() as storage:
        storage.trust_env = False
        with storage.get(url, stream=True, allow_redirects=False, timeout=(10, 90)) as response:
            if response.status_code in (401, 403, 429, 500, 502, 503, 504):
                # The signed link may have expired. Request a fresh one.
                raise _RetryDownload(_retry_after(response))
            if response.status_code != 200:
                raise RodinError("GLB download failed")
            with tempfile.TemporaryDirectory(dir=os.path.dirname(destination)) as staging:
                path = Path(staging) / "model.glb"
                with path.open("wb") as tmp:
                    for chunk in response.iter_content(1024 * 1024):
                        tmp.write(chunk)
                with path.open("rb") as tmp:
                    header = tmp.read(12)
                size = path.stat().st_size
                if (size <= 12 or header[:8] != b"glTF\x02\x00\x00\x00"
                        or int.from_bytes(header[8:], "little") != size):
                    raise RodinError("invalid or incomplete GLB")
                os.replace(path, destination)


def download_rodin_glb(key, task_id, destination):
    """Retry only result retrieval, always with the original account."""
    with requests.Session() as session:
        session.trust_env = False
        for attempt in range(3):
            try:
                result, _ = _post(session, "download", key, json={"task_uuid": task_id})
                for entry in result["list"]:
                    if entry.get("name", "").lower().endswith(".glb"):
                        _save_glb(entry["url"], destination)
                        return
                raise _RetryDownload()
            except (_RetryDownload, requests.RequestException) as exc:
                delay = max(5 * (2 ** attempt), getattr(exc, "delay", 0))
                if attempt == 2 or delay > 60:
                    break
                time.sleep(delay)
    raise RodinDownloadError("download retries exhausted")


def generate_rodin_glb(key, image_path, gallery_dir, destination, topology, faces, texture):
    """Send only the approved Gallery PNG. Never include a prompt or local path."""
    image = Path(image_path).resolve()
    if (image.parent != Path(gallery_dir).resolve() or not image.match("concept_*.png")
            or not image.is_file()):
        raise RodinInputError("expected an approved Gallery PNG")
    with requests.Session() as session:
        session.trust_env = False
        with image.open("rb") as source:
            task, _ = _post(session, "rodin", key,
                            files={"images": ("concept.png", source, "image/png")},
                            data={"tier": "Gen-2.5-Low", "geometry_file_format": "glb",
                                  "mesh_mode": "Quad" if topology == "quad" else "Raw",
                                  "quality_override": str(faces),
                                  "material": "PBR" if texture else "None"})
        task_id = str(UUID(task["uuid"]))
        subscription = task["jobs"]["subscription_key"]
        ids = task["jobs"]["uuids"]
        if (not subscription or not isinstance(ids, list) or not ids
                or not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids)):
            raise RodinError("missing or invalid task identifiers")
        _wait(session, key, subscription, set(ids))

    try:
        download_rodin_glb(key, task_id, destination)
    except Exception:
        # Keep the validated task ID in the local console, out of engine manifests.
        mode = "trial" if key == PUBLIC_KEY else "personal"
        print(f"[Rodin] Recover this completed task from the plugin directory: "
              f"python nodes/rodin_api.py {mode} {task_id}")
        raise RodinDownloadError(
            "generation completed but download failed. Use the recovery command "
            "in the ComfyUI console with the same account. Do not resubmit."
        ) from None


def _recover(mode, task_id):
    from keystore import get_key

    key = get_key("rodin").strip() or PUBLIC_KEY
    if (mode == "trial") != (key == PUBLIC_KEY):
        raise RodinError("Restore the original key configuration before recovery.")
    destination = Path.cwd() / f"rodin-{task_id}.glb"
    if destination.exists():
        raise RodinError("Recovery output already exists.")
    download_rodin_glb(key, str(task_id), destination)
    return destination


if __name__ == "__main__":
    import argparse
    import sys

    # ComfyUI's embedded Windows Python may omit the script directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

    parser = argparse.ArgumentParser(description="Download a completed Rodin task without generating again.")
    parser.add_argument("mode", choices=("trial", "personal"))
    parser.add_argument("task_id", type=UUID)
    args = parser.parse_args()
    try:
        print(_recover(args.mode, args.task_id))
    except RodinError as exc:
        parser.exit(1, f"{exc}\n")
    except Exception:
        parser.exit(1, "Recovery failed. Check the account, output folder and connection.\n")
