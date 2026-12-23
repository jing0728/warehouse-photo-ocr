from __future__ import annotations

import base64
import csv
import io
import json
import mimetypes
import os
import re
import threading
from http.cookies import SimpleCookie
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from core import KEEP_GROUP, Store
from master_data import extract_skus_from_xlsx, load_master_skus
from netsuite_readonly import fetch_so_candidates
from barcode_tool import decode_barcodes
from photo_library import download_image, fetch_packages, store_photo_bytes


ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("WAREHOUSE_OCR_DATA", ROOT / "data"))
MODEL_HOME = Path(os.environ.get(
    "WAREHOUSE_OCR_MODEL_HOME",
    Path(os.environ.get("USERPROFILE", str(ROOT))) / ".warehouse-ocr-models",
))
os.environ.setdefault("PADDLE_HOME", str(MODEL_HOME / "paddle"))
os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(MODEL_HOME / "paddlex"))
os.environ.setdefault("HF_HOME", str(DATA / "models" / "huggingface"))
os.environ.setdefault("MODELSCOPE_CACHE", str(DATA / "models" / "modelscope"))
os.environ.setdefault("WAREHOUSE_OCR_MODEL_HOME", str(MODEL_HOME))
from ocr_engine import ENGINE

UPLOADS = DATA / "uploads"
UPLOADS.mkdir(parents=True, exist_ok=True)
STORE = Store(DATA / "warehouse_ocr.sqlite3")

# Uploads are served back from this origin, so scriptable containers such as
# .svg and .html must never be accepted as a "photo".
ALLOWED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".heic", ".heif"}
MAX_REQUEST_BYTES = 40 * 1024 * 1024


def load_skus() -> set[str]:
    return load_master_skus(DATA / "skus.txt")


# A NetSuite fetch drives a Node script and can take minutes, so a new SO's
# first sync runs in a background thread instead of blocking job creation.
# Keyed by the bare SO digits so "SO123" and "123" cannot fetch twice.
_AUTO_SYNC_LOCK = threading.Lock()
_AUTO_SYNC_RUNNING: set[str] = set()
_AUTO_SYNC_ERRORS: dict[str, str] = {}


def _auto_sync_key(so_number: str) -> str:
    return so_number.strip().upper().removeprefix("SO")


def auto_sync_state(so_number: str) -> dict:
    key = _auto_sync_key(so_number)
    with _AUTO_SYNC_LOCK:
        return {"running": key in _AUTO_SYNC_RUNNING, "error": _AUTO_SYNC_ERRORS.get(key)}


def attach_auto_sync(job: dict) -> dict:
    job["netsuite_auto_sync"] = auto_sync_state(job["so_number"])
    return job


def run_so_sync(so_number: str, user: dict | None, ip_address: str | None) -> None:
    key = _auto_sync_key(so_number)
    try:
        candidates, report = fetch_so_candidates(so_number)
        STORE.set_so_candidates(so_number, candidates)
        STORE.apply_so_quantity_guard(so_number)
        report["trigger"] = "auto"
        STORE.record_activity(user, "netsuite_candidates_synced_read_only", "so", report["so_number"], report, ip_address)
        with _AUTO_SYNC_LOCK:
            _AUTO_SYNC_ERRORS.pop(key, None)
    except Exception as exc:
        with _AUTO_SYNC_LOCK:
            _AUTO_SYNC_ERRORS[key] = str(exc)[:500]
        STORE.record_activity(user, "netsuite_auto_sync_failed", "so", so_number, {"error": str(exc)[:500]}, ip_address)
    finally:
        with _AUTO_SYNC_LOCK:
            _AUTO_SYNC_RUNNING.discard(key)


def start_so_auto_sync(so_number: str, user: dict | None, ip_address: str | None) -> bool:
    key = _auto_sync_key(so_number)
    with _AUTO_SYNC_LOCK:
        if key in _AUTO_SYNC_RUNNING:
            return False
        _AUTO_SYNC_RUNNING.add(key)
    threading.Thread(target=run_so_sync, args=(so_number, user, ip_address), daemon=True).start()
    return True


def job_vocabulary(job_id: str) -> set[str]:
    """Recognition vocabulary for a job: global master plus this SO's NetSuite
    items. Once a NetSuite sync has run, the SO's own item list vouches for
    numbers the master is missing (e.g. the 86xxx families), so they can be
    read and confirmed. Before a sync it is just the master.
    """
    return load_skus() | STORE.job_candidate_skus(job_id)


class Handler(BaseHTTPRequestHandler):
    server_version = "WarehouseOCR/0.1"

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/auth/status":
                user = self.current_user()
                return self.json({"setup_required": not STORE.has_users(), "authenticated": bool(user), "user": user})
            if path == "/api/ocr/status":
                return self.json({"available": ENGINE.available, "error": ENGINE.error})
            if not path.startswith("/api/"):
                relative = self.safe_relative_path(path)
                if relative is None:
                    return self.error_json(HTTPStatus.NOT_FOUND, "not_found")
                if path.startswith("/uploads/"):
                    if not self.current_user():
                        return self.error_json(HTTPStatus.UNAUTHORIZED, "authentication_required")
                    return self.file(DATA / relative, DATA)
                return self.file(ROOT / "app" / (relative or "index.html"), ROOT / "app")
            user = self.require_user()
            if not user:
                return
            if path == "/api/jobs":
                jobs = STORE.list_jobs()
                groups = []
                by_so = {}
                for job in jobs:
                    key = job["so_number"].strip().upper()
                    if key not in by_so:
                        group = {"so_number": job["so_number"], "packages": []}
                        by_so[key] = group
                        groups.append(group)
                    by_so[key]["packages"].append(job)
                return self.json(groups)
            if path == "/api/users":
                if not self.require_role(user, {"admin"}): return
                return self.json(STORE.list_users())
            if path == "/api/activity":
                return self.json(STORE.activity(user))
            if path.startswith("/api/jobs/"):
                parts = path.strip("/").split("/")
                job_id = parts[2]
                if len(parts) == 4 and parts[3] == "audit":
                    return self.json(STORE.audit_log(job_id))
                if len(parts) == 4 and parts[3] == "export.csv":
                    STORE.record_activity(user, "package_exported", "job", job_id, ip_address=self.client_address[0])
                    return self.export_csv(job_id)
                return self.json(attach_auto_sync(STORE.get_job(job_id)))
            return self.error_json(HTTPStatus.NOT_FOUND, "not_found")
        except KeyError:
            self.error_json(HTTPStatus.NOT_FOUND, "not_found")
        except Exception as exc:
            self.error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self.read_json()
            if path == "/api/auth/bootstrap":
                if STORE.has_users():
                    return self.error_json(HTTPStatus.CONFLICT, "setup_already_completed")
                user = STORE.create_user(body["username"], body["password"], "admin")
                token = STORE.create_session(user["id"])
                STORE.record_activity(user, "account_bootstrapped", "user", user["id"], ip_address=self.client_address[0])
                return self.auth_json(user, token, HTTPStatus.CREATED)
            if path == "/api/auth/login":
                user = STORE.authenticate(body["username"], body["password"])
                if not user:
                    STORE.record_activity(None, "login_failed", payload={"username": body.get("username", "")}, ip_address=self.client_address[0])
                    return self.error_json(HTTPStatus.UNAUTHORIZED, "invalid_credentials")
                token = STORE.create_session(user["id"])
                STORE.record_activity(user, "login", "user", user["id"], ip_address=self.client_address[0])
                return self.auth_json(user, token)
            user = self.require_user()
            if not user:
                return
            if path == "/api/auth/logout":
                STORE.record_activity(user, "logout", "user", user["id"], ip_address=self.client_address[0])
                STORE.delete_session(self.session_token())
                return self.auth_json({}, "", clear=True)
            if path == "/api/users":
                if not self.require_role(user, {"admin"}): return
                created_user = STORE.create_user(body["username"], body["password"], body["role"])
                STORE.record_activity(user, "user_created", "user", created_user["id"], {"username": created_user["username"], "role": created_user["role"]}, self.client_address[0])
                return self.json(created_user, HTTPStatus.CREATED)
            if path == "/api/master/import":
                if not self.require_role(user, {"admin"}): return
                raw = base64.b64decode(body["content_base64"], validate=True)
                skus, report = extract_skus_from_xlsx(raw)
                master_path = DATA / "skus.txt"
                if master_path.exists():
                    (DATA / "skus.previous.txt").write_bytes(master_path.read_bytes())
                temporary = DATA / "skus.importing.txt"
                temporary.write_text("# Imported item master\n" + "\n".join(sorted(skus)) + "\n", encoding="utf-8")
                temporary.replace(master_path)
                STORE.record_activity(user, "master_data_imported", "master_data", None, report, self.client_address[0])
                return self.json(report)
            if path == "/api/jobs":
                if not self.require_role(user, {"admin", "operator"}): return
                so_number = body["so_number"].strip()
                if body.get("add_package"):
                    job = STORE.create_job(so_number)
                    created = True
                else:
                    job, created = STORE.create_or_get_so(so_number)
                action = "job_created" if created else "existing_so_opened"
                STORE.record_activity(user, action, "job", job["id"], {"so_number": job["so_number"], "package_number": job["package_number"]}, self.client_address[0])
                if not job.get("netsuite_synced_at"):
                    start_so_auto_sync(job["so_number"], user, self.client_address[0])
                return self.json(attach_auto_sync(job), HTTPStatus.CREATED if created else HTTPStatus.OK)
            if path == "/api/photo-library/import":
                if not self.require_role(user, {"admin", "operator"}): return
                so_number = body["so_number"].strip().upper().removeprefix("SO")
                remote_packages = fetch_packages(so_number)
                existing = STORE.jobs_for_so(so_number)
                imported = skipped = 0
                jobs = []
                for index, remote in enumerate(remote_packages):
                    job = STORE.get_job(existing[index]["id"]) if index < len(existing) else STORE.create_job(so_number)
                    known = {image["filename"] for image in job["images"]}
                    for image in remote["images"]:
                        filename = f"library-{image['id'] or Path(image['key']).name}.jpg"
                        if filename in known:
                            skipped += 1
                            continue
                        image_id = os.urandom(8).hex()
                        target = UPLOADS / f"{job['id']}_{image_id}.jpg"
                        download_image(image["key"], target)
                        STORE.add_image(job["id"], image["side"], filename, f"uploads/{target.name}")
                        imported += 1
                    jobs.append(STORE.get_job(job["id"]))
                if jobs and not jobs[0].get("netsuite_synced_at"):
                    start_so_auto_sync(so_number, user, self.client_address[0])
                STORE.record_activity(user, "photo_library_synced", "so", so_number, {"packages": len(jobs), "imported": imported, "skipped": skipped}, self.client_address[0])
                return self.json({"so_number": so_number, "packages": len(jobs), "imported": imported, "skipped": skipped, "jobs": jobs})
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[0:2] == ["api", "images"] and parts[3] == "delete":
                if not self.require_role(user, {"admin", "operator"}): return
                image = STORE.delete_image(parts[2])
                stored = DATA / image["stored_path"].removeprefix("uploads/")
                if stored.exists():
                    stored.unlink()
                STORE.auto_deduplicate_side(image["job_id"], image["side"])
                STORE.apply_so_quantity_guard(STORE.get_job(image["job_id"])["so_number"])
                STORE.record_activity(user, "image_deleted", "image", image["id"], {"job_id": image["job_id"], "filename": image["filename"]}, self.client_address[0])
                return self.json(STORE.get_job(image["job_id"]))
            if len(parts) >= 4 and parts[0:2] == ["api", "jobs"]:
                job_id, action = parts[2], parts[3]
                if action == "images":
                    if not self.require_role(user, {"admin", "operator"}): return
                    return self.add_image(job_id, body, user)
                if action == "observations":
                    if not self.require_role(user, {"admin", "operator", "reviewer"}): return
                    item = STORE.add_observation(job_id, body.get("image_id"), body["raw_text"], float(body.get("confidence", 1)), job_vocabulary(job_id))
                    STORE.apply_job_candidates(job_id)
                    STORE.apply_so_quantity_guard(STORE.get_job(job_id)["so_number"])
                    item = STORE.get_observation(item["id"])
                    STORE.record_activity(user, "observation_added", "observation", item["id"], {"job_id": job_id, "sku": item["normalized_sku"]}, self.client_address[0])
                    return self.json(item, HTTPStatus.CREATED)
                if action == "revalidate":
                    if not self.require_role(user, {"admin", "operator"}): return
                    vocab = job_vocabulary(job_id)
                    job = STORE.revalidate_job(job_id, vocab)
                    job = STORE.apply_job_candidates(job_id)
                    STORE.apply_so_quantity_guard(job["so_number"])
                    job = STORE.get_job(job_id)
                    STORE.record_activity(user, "job_revalidated_against_master", "job", job_id, {"master_skus": len(vocab)}, self.client_address[0])
                    return self.json(job)
                if action == "netsuite-sync":
                    if not self.require_role(user, {"admin", "operator"}): return
                    job = STORE.get_job(job_id)
                    candidates, report = fetch_so_candidates(job["so_number"])
                    STORE.set_so_candidates(job["so_number"], candidates)
                    quantity_guard = STORE.apply_so_quantity_guard(job["so_number"])
                    jobs = [STORE.get_job(item["id"]) for item in STORE.jobs_for_so(job["so_number"])]
                    report["quantity_guard"] = quantity_guard
                    # An expected item missing from the master can never
                    # auto-confirm, even when OCR reads it perfectly. Surface
                    # the gap at sync time instead of as unexplained misses.
                    master = load_skus()
                    missing = sorted(sku for sku in candidates if sku not in master)
                    report["master_coverage"] = {
                        "candidate_skus": len(candidates),
                        "missing_from_master": missing,
                        "missing_count": len(missing),
                    }
                    STORE.record_activity(user, "netsuite_candidates_synced_read_only", "so", job["so_number"], report, self.client_address[0])
                    selected = next(item for item in jobs if item["id"] == job_id)
                    return self.json({"job": selected, "report": report})
                if action == "rerun-ocr":
                    if not self.require_role(user, {"admin", "operator"}): return
                    job = STORE.get_job(job_id)
                    # "unprocessed" (the default) recognizes only photos that
                    # carry no results yet, so photos added by a second photo
                    # library sync can be read without touching -- or being
                    # blocked by -- work already reviewed on the earlier photos.
                    # "all" is the full re-run the UI offers after a late
                    # NetSuite sync extends the recognition vocabulary; it
                    # clears prior machine results first and still refuses to
                    # discard anything a person confirmed.
                    scope = body.get("scope", "unprocessed")
                    if scope not in {"unprocessed", "all"}:
                        raise ValueError("scope_must_be_unprocessed_or_all")
                    if scope == "all":
                        STORE.clear_job_machine_results(job_id)
                        targets = job["images"]
                    else:
                        done = STORE.images_with_results(job_id)
                        targets = [image for image in job["images"] if image["id"] not in done]
                    STORE.set_job_status(job_id, "processing")
                    recognized = 0
                    try:
                        vocab = job_vocabulary(job_id)
                        for image in targets:
                            target = DATA / image["stored_path"]
                            for line in ENGINE.recognize(target, image.get("roi"), valid_skus=vocab):
                                STORE.add_observation(
                                    job_id, image["id"], line["text"], line["confidence"],
                                    vocab, line.get("context"), line.get("polygon"),
                                )
                                recognized += 1
                        STORE.set_job_status(job_id, "collecting")
                        STORE.apply_job_candidates(job_id)
                        STORE.auto_deduplicate_job(job_id)
                        STORE.apply_so_quantity_guard(job["so_number"])
                    except Exception:
                        STORE.set_job_status(job_id, "ocr_error")
                        raise
                    STORE.record_activity(user, "job_ocr_rerun", "job", job_id, {"scope": scope, "images": len(targets), "recognized": recognized}, self.client_address[0])
                    return self.json(STORE.get_job(job_id))
            if len(parts) == 4 and parts[0:2] == ["api", "observations"] and parts[3] == "barcode-verify":
                if not self.require_role(user, {"admin", "operator", "reviewer"}): return
                item = STORE.get_observation(parts[2])
                raw = base64.b64decode(body["content_base64"], validate=True)
                decoded = decode_barcodes(raw)
                if not decoded:
                    return self.error_json(HTTPStatus.UNPROCESSABLE_ENTITY, "no_barcode_found: move closer and retake so the barcode fills about a third of the frame")
                resolved = {}
                for code in decoded:
                    match = STORE.resolve_upc(code["text"])
                    if match:
                        resolved[match["sku"]] = code
                if not resolved:
                    values = ", ".join(sorted({code["text"] for code in decoded}))
                    return self.error_json(HTTPStatus.UNPROCESSABLE_ENTITY, f"unknown_upc: {values} not in the known UPC map (synced orders add mappings automatically)")
                if len(resolved) > 1:
                    return self.error_json(HTTPStatus.UNPROCESSABLE_ENTITY, f"ambiguous_barcodes: several barcodes for different SKUs in view ({', '.join(sorted(resolved))}) - photograph one box only")
                sku, code = next(iter(resolved.items()))
                # Keep the evidence photo: it changed a count decision.
                evidence_dir = UPLOADS / "verify"
                evidence_dir.mkdir(exist_ok=True)
                evidence, _suffix = store_photo_bytes(raw, evidence_dir, f"{item['id']}_{os.urandom(4).hex()}", Path(body.get("filename", "verify.jpg")).suffix.lower() or ".jpg")
                agreed = sku == item["normalized_sku"]
                # A decoded barcode is deterministic: it wins over the OCR
                # reading, including correcting the SKU on the way to confirmed.
                updated = STORE.review(item["id"], "confirmed", normalized_sku=sku)
                STORE.apply_so_quantity_guard(STORE.get_job(item["job_id"])["so_number"])
                updated = STORE.get_observation(item["id"])
                STORE.record_activity(user, "observation_barcode_verified", "observation", item["id"], {
                    "upc": code["text"], "format": code["format"], "sku": sku,
                    "ocr_sku": item["normalized_sku"], "agreed": agreed,
                    "evidence": f"uploads/verify/{evidence.name}",
                }, self.client_address[0])
                return self.json({"observation": updated, "sku": sku, "upc": code["text"],
                                  "agreed": agreed, "ocr_sku": item["normalized_sku"]})
            if len(parts) == 4 and parts[0:2] == ["api", "observations"] and parts[3] == "review":
                if not self.require_role(user, {"admin", "operator", "reviewer"}): return
                item = STORE.review(parts[2], body["status"], body.get("normalized_sku"), body.get("label_type"), body.get("duplicate_group", KEEP_GROUP))
                STORE.apply_so_quantity_guard(STORE.get_job(item["job_id"])["so_number"])
                item = STORE.get_observation(item["id"])
                STORE.record_activity(user, "observation_reviewed", "observation", item["id"], {"status": item["status"], "sku": item["normalized_sku"]}, self.client_address[0])
                return self.json(item)
            if len(parts) == 4 and parts[0:2] == ["api", "images"] and parts[3] == "roi":
                if not self.require_role(user, {"admin", "operator"}): return
                if not ENGINE.available:
                    return self.error_json(HTTPStatus.SERVICE_UNAVAILABLE, f"ocr_unavailable: {ENGINE.error}")
                image = STORE.get_image(parts[2])
                roi = STORE.set_image_roi(parts[2], body["roi"])
                vocab = job_vocabulary(image["job_id"])
                # Recognize first: a failed OCR pass must not leave the photo
                # with its previous results deleted and nothing to replace them.
                lines = ENGINE.recognize(DATA / image["stored_path"], roi, valid_skus=vocab)
                STORE.clear_image_machine_results(parts[2])
                for line in lines:
                    STORE.add_observation(image["job_id"], image["id"], line["text"], line["confidence"], vocab, line.get("context"), line.get("polygon"))
                recognized = len(lines)
                STORE.apply_job_candidates(image["job_id"])
                STORE.auto_deduplicate_side(image["job_id"], image["side"])
                STORE.apply_so_quantity_guard(STORE.get_job(image["job_id"])["so_number"])
                STORE.record_activity(user, "image_roi_saved_and_ocr_rerun", "image", image["id"], {"roi": roi, "recognized": recognized}, self.client_address[0])
                return self.json(STORE.get_job(image["job_id"]))
            self.error_json(HTTPStatus.NOT_FOUND, "not_found")
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            self.error_json(HTTPStatus.BAD_REQUEST, f"invalid_request: {exc}")
        except Exception as exc:
            self.error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def add_image(self, job_id: str, body: dict, user: dict) -> None:
        # No foreign keys back the images table, so an unknown job would only
        # surface later as an orphan row plus an unrelated error.
        if not STORE.job_exists(job_id):
            return self.error_json(HTTPStatus.NOT_FOUND, "job_not_found")
        side = int(body["side"])
        # get_job numbers photos per side; anything else would make the job
        # unreadable afterwards.
        if side not in (1, 2, 3, 4):
            return self.error_json(HTTPStatus.BAD_REQUEST, "side_must_be_1_to_4")
        filename = Path(body["filename"]).name
        suffix = Path(filename).suffix.lower()
        if suffix not in ALLOWED_IMAGE_SUFFIXES:
            return self.error_json(HTTPStatus.BAD_REQUEST, f"unsupported_image_type: {suffix or 'none'}")
        image_id = os.urandom(8).hex()
        raw = base64.b64decode(body["content_base64"], validate=True)
        try:
            target, suffix = store_photo_bytes(raw, UPLOADS, f"{job_id}_{image_id}", suffix)
        except ValueError as exc:
            return self.error_json(HTTPStatus.BAD_REQUEST, str(exc))
        item = STORE.add_image(job_id, side, filename, f"uploads/{target.name}")
        recognized = []
        if body.get("run_ocr", True) and ENGINE.available:
            STORE.set_job_status(job_id, "processing")
            try:
                vocab = job_vocabulary(job_id)
                for line in ENGINE.recognize(target, valid_skus=vocab):
                    recognized.append(STORE.add_observation(
                        job_id, item["id"], line["text"], line["confidence"],
                        vocab, line.get("context"), line.get("polygon"),
                    ))
                STORE.set_job_status(job_id, "collecting")
                STORE.apply_job_candidates(job_id)
                STORE.auto_deduplicate_side(job_id, item["side"])
                STORE.apply_so_quantity_guard(STORE.get_job(job_id)["so_number"])
            except Exception as exc:
                STORE.set_job_status(job_id, "ocr_error")
                return self.error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"ocr_failed: {exc}")
        STORE.record_activity(user, "image_uploaded_and_ocr_completed", "image", item["id"], {"job_id": job_id, "side": item["side"], "filename": filename, "recognized": len(recognized)}, self.client_address[0])
        self.json({**item, "ocr_observations": recognized}, HTTPStatus.CREATED)

    def session_token(self) -> str | None:
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        return cookie["warehouse_session"].value if "warehouse_session" in cookie else None

    def current_user(self) -> dict | None:
        return STORE.session_user(self.session_token())

    def require_user(self) -> dict | None:
        user = self.current_user()
        if not user:
            self.error_json(HTTPStatus.UNAUTHORIZED, "authentication_required")
        return user

    def require_role(self, user: dict, roles: set[str]) -> bool:
        if user["role"] not in roles:
            self.error_json(HTTPStatus.FORBIDDEN, "permission_denied")
            return False
        return True

    def auth_json(self, user: dict, token: str, status=HTTPStatus.OK, clear: bool = False) -> None:
        raw = json.dumps({"user": user}, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        cookie = f"warehouse_session={token}; Path=/; HttpOnly; SameSite=Strict"
        if clear:
            cookie += "; Max-Age=0"
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def export_csv(self, job_id: str) -> None:
        job = STORE.get_job(job_id)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["SO", "Package", "SKU", "Box Number"])
        for sku, count in job["summary"]["counts"].items():
            for number in range(1, count + 1):
                writer.writerow([job["so_number"], job["package_number"], sku, number])
        raw = output.getvalue().encode("utf-8-sig")
        self.send_response(HTTPStatus.OK)
        # Never interpolate stored text straight into a header: a CR/LF in an
        # older, unvalidated so_number would inject response headers.
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", f'{job["so_number"]}_{job["package_number"]}')
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{name}.csv"')
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > MAX_REQUEST_BYTES:
            raise ValueError("request_body_too_large")
        return json.loads(self.rfile.read(length) or b"{}")

    def json(self, payload, status=HTTPStatus.OK) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def error_json(self, status, message: str) -> None:
        self.json({"error": message}, status)

    @staticmethod
    def safe_relative_path(url_path: str) -> str | None:
        """Reject traversal before a URL path is ever joined onto a served root.

        ``urlparse`` does not decode escapes and does not normalize ``..``, and
        on Windows a joined ``C:/...`` component silently replaces the root, so
        both are refused here rather than relied on downstream.
        """
        relative = unquote(url_path).replace("\\", "/").lstrip("/")
        candidate = Path(relative)
        if candidate.is_absolute() or candidate.drive or ".." in candidate.parts:
            return None
        return relative

    def file(self, path: Path, root: Path) -> None:
        path, root = path.resolve(), root.resolve()
        # Anchor on the specific root being served. Accepting anything under
        # ROOT exposed the SQLite database and every other project file, and
        # broke uploads whenever WAREHOUSE_OCR_DATA pointed outside ROOT.
        if root not in path.parents or not path.is_file():
            return self.error_json(HTTPStatus.NOT_FOUND, "not_found")
        raw = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        # No validators are sent (no ETag/Last-Modified), so browsers fall back
        # to heuristic caching and keep serving a stale app page after an
        # update -- a plain F5 did not pick up UI changes. The app shell must
        # always revalidate; uploaded photos are immutable and may cache.
        if path.suffix.lower() in {".html", ".htm"}:
            self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt: str, *args) -> None:
        print(f"[{self.log_date_time_string()}] {fmt % args}")


if __name__ == "__main__":
    host = os.environ.get("WAREHOUSE_OCR_HOST", "127.0.0.1")
    port = int(os.environ.get("WAREHOUSE_OCR_PORT", "8080"))
    print(f"Warehouse OCR MVP: http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
