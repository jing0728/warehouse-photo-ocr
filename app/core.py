from __future__ import annotations

import json
import hashlib
import hmac
import secrets
import re
import sqlite3
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from label_templates import DISPLAY_BRANDS, product_template_reason


OUTER_FIELDS = ("PART NO", "LOCATION", "DATE", "QTY")
NON_SKU_MARKS = ("IATF 16949", "IATF16949", "LATF 16949", "LATF16949")
SPACE_RE = re.compile(r"[\s_-]+")
SKU_RE = re.compile(r"^[A-Z]{2,5}[0-9]{4,10}[A-Z]{0,2}$")
# SO numbers reach filenames and response headers, so they may never carry
# separators, quotes or CR/LF.
SO_NUMBER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")

# Distinguishes "caller did not mention duplicate_group" from an explicit
# request to clear it. Without this, every plain confirm would dissolve the
# auto-dedup group the observation belongs to.
KEEP_GROUP = object()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_sku(raw_text: str, valid_skus: set[str]) -> tuple[str, str]:
    """Return normalized SKU and match reason.

    Exact master-data matches win. Ambiguous OCR substitutions are only applied
    when they produce exactly one valid master-data candidate.
    """
    upper = raw_text.upper()
    fragments = re.findall(r"[A-Z]{2,5}[\s_-]*[0-9OIBS]{4,10}[A-Z]{0,2}", upper)
    source = fragments[0] if fragments else upper
    compact = SPACE_RE.sub("", source)
    compact = re.sub(r"[^A-Z0-9]", "", compact)
    variants = [compact]
    for brand in DISPLAY_BRANDS:
        if compact.startswith(brand) and len(compact) > len(brand):
            variants.append(compact[len(brand):])
    for variant in variants:
        if variant in valid_skus:
            return variant, "master_exact"

    candidates: list[str] = []
    translations = str.maketrans({"O": "0", "I": "1", "B": "8", "S": "5"})
    for variant in variants:
        suffix = variant[-1] if variant.endswith(("L", "R")) else ""
        core = variant[:-1] if suffix else variant
        match = re.match(r"^([A-Z]*)(.*)$", core)
        prefix, body = match.group(1), match.group(2)
        corrected = prefix + body.translate(translations) + suffix
        for candidate in (corrected, corrected[3:] if corrected.startswith("XXX") else corrected):
            if candidate in valid_skus:
                candidates.append(candidate)

    unique = sorted(set(candidates))
    if len(unique) == 1:
        return unique[0], "master_unique_correction"

    fuzzy: list[str] = []
    for variant in variants:
        for master_sku in valid_skus:
            if abs(len(master_sku) - len(variant)) <= 1 and master_sku[-1:] == variant[-1:] and edit_distance(master_sku, variant) == 1:
                fuzzy.append(master_sku)
    fuzzy_unique = sorted(set(fuzzy))
    if len(fuzzy_unique) == 1:
        return fuzzy_unique[0], "master_unique_fuzzy_review"
    display = variants[-1]
    return display, "not_in_master" if SKU_RE.fullmatch(compact) or re.fullmatch(r"[0-9]{4,10}[A-Z]{0,2}", display) else "invalid_format"


def edit_distance(left: str, right: str) -> int:
    previous = list(range(len(right) + 1))
    for i, char_left in enumerate(left, 1):
        current = [i]
        for j, char_right in enumerate(right, 1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j - 1] + (char_left != char_right)))
        previous = current
    return previous[-1]


CERT_MARK = "IATF16949"


def looks_like_certification_mark(raw_text: str) -> bool:
    """Fuzzy-match OCR variants of the IATF 16949 certification mark.

    The mark is printed on many product boxes, and OCR yields variants such as
    'ATF 16949', 'JATF 16949', '1ATF16949' or 'LATF16549 260110 048'. Exact
    matching let every variant through as a needs_review row of its own. A
    window within edit distance 2 of IATF16949 cannot collide with a real item
    number: item numbers are digits with at most a short letter prefix/suffix,
    which sits at least 3 substitutions away from the ATF letter run.
    """
    compact = re.sub(r"[^A-Z0-9]", "", raw_text.upper())
    if not 7 <= len(compact) <= 40:
        return False
    for size in (8, 9, 10):
        for start in range(max(len(compact) - size, 0) + 1):
            window = compact[start:start + size]
            if len(window) >= size - 1 and edit_distance(window, CERT_MARK) <= 2:
                return True
    return False


def classify_label(raw_text: str) -> tuple[str, str]:
    upper = raw_text.upper()
    compact = SPACE_RE.sub("", upper)
    # Outer-carton fields win over the certification mark: a carton bearing an
    # IATF 16949 stamp still has PART NO/QTY and must be excluded as a carton,
    # not mislabelled a packaging mark (which would let it slip through as a
    # product box). The cert match is a substring/window match, so it would
    # otherwise fire on any multi-field context that merely contains the mark.
    hits = [field for field in OUTER_FIELDS if field in upper]
    if len(hits) >= 2 or ("PART NO" in hits and "QTY" in hits):
        return "outer_carton_label", "outer_template_fields:" + ",".join(hits)
    if any(SPACE_RE.sub("", mark) in compact for mark in NON_SKU_MARKS) or looks_like_certification_mark(upper):
        return "non_sku_packaging_mark", "certification_mark"
    return "product_label", "no_outer_template_fields"


def so_candidate_review(sku: str, candidates: set[str]) -> tuple[str, str] | None:
    """Cross-check a recognised item number against this SO's NetSuite lines.

    Returns ``None`` when the reading is on the order and may stand as-is.
    Otherwise returns the (possibly corrected) item number and the reason to
    record; the caller must route that observation to manual review.

    Matching the item master is almost no evidence on its own here: 99.4% of
    the 5336 master items have another master item within edit distance 1, so
    one dropped character lands on a *different real* item number and sails
    past every confidence and master check. Observed on SO-scale data:
    '3335576' read as the equally valid '335576', which simultaneously lost a
    box and invented one, and no guard fired. An SO's own line list is ~20
    items, which is sparse enough for the same edit-distance-1 rule to be a
    safe auto-correction instead of a coin flip.
    """
    if not candidates:
        return None
    restored = repeat_digit_restorations(sku) & candidates
    if sku in candidates:
        # Both '233365R' and '2333365R' on one order: a read of the shorter
        # one may be the longer label with a dropped repeat, so it cannot
        # stand unreviewed.
        if restored:
            return sku, "netsuite_repeat_digit_ambiguous"
        return None
    possible = [
        candidate for candidate in candidates
        if abs(len(candidate) - len(sku)) <= 1
        and candidate[-1:] == sku[-1:]
        and edit_distance(candidate, sku) == 1
    ]
    if len(possible) == 1:
        return possible[0], "netsuite_unique_fuzzy_review"
    if len(restored) == 1:
        # Several ordered items are one edit away, but the dominant OCR error
        # on these labels is a dropped digit inside a run ('1333926R' read as
        # '133926R', 68 of 80 such misreads in the 20-SO resolution sweep), so
        # prefer the candidate that restores one.
        return next(iter(restored)), "netsuite_repeat_digit_review"
    return sku, "not_in_netsuite_so"


def repeat_digit_restorations(sku: str) -> set[str]:
    """Item numbers that read as ``sku`` if one digit of a run was dropped."""
    return {sku[:i] + sku[i] + sku[i:] for i, char in enumerate(sku) if char.isdigit()}


@dataclass(frozen=True)
class ObservationResult:
    normalized_sku: str
    match_reason: str
    label_type: str
    label_reason: str
    status: str


def evaluate_observation(raw_text: str, confidence: float, valid_skus: set[str], label_context: str | None = None) -> ObservationResult:
    # Certification marks only exclude themselves. IATF text printed near a
    # valid product label must not cause that product label to be discarded.
    sku, match_reason = normalize_sku(raw_text, valid_skus)
    # A text that resolves to a real item is a product label, never a packaging
    # mark -- mirror the master-item immunity extract_label_candidates applies,
    # so the two stages agree on the same rule (a master SKU that happens to sit
    # within fuzzy range of the cert mark is not excluded here after surviving
    # extraction there).
    is_master_item = match_reason in {"master_exact", "master_unique_correction", "master_unique_fuzzy_review"}
    raw_type, raw_reason = classify_label(raw_text)
    if raw_type == "non_sku_packaging_mark" and not is_master_item:
        label_type, label_reason = raw_type, raw_reason
    else:
        context_type, context_reason = classify_label(label_context or raw_text)
        if context_type == "outer_carton_label":
            label_type, label_reason = context_type, context_reason
        else:
            label_type, label_reason = "product_label", product_template_reason(raw_text, label_context)
    if label_type in {"outer_carton_label", "non_sku_packaging_mark"}:
        status = "excluded"
    elif match_reason in {"master_exact", "master_unique_correction"} and confidence >= 0.90:
        status = "auto_confirmed"
    else:
        status = "needs_review"
    return ObservationResult(sku, match_reason, label_type, label_reason, status)


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self._init()

    @contextmanager
    def connect(self):
        # The server is threaded and several methods hold multi-statement write
        # transactions, so a writer must be allowed to wait rather than fail the
        # request with "database is locked".
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _init(self) -> None:
        with self.connect() as db:
            # WAL lets photo uploads read the job while another thread writes.
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                  id TEXT PRIMARY KEY, so_number TEXT NOT NULL,
                  package_number TEXT NOT NULL, status TEXT NOT NULL,
                  created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS images (
                  id TEXT PRIMARY KEY, job_id TEXT NOT NULL, side INTEGER NOT NULL,
                  filename TEXT NOT NULL, stored_path TEXT NOT NULL,
                  created_at TEXT NOT NULL, roi_json TEXT
                );
                CREATE TABLE IF NOT EXISTS observations (
                  id TEXT PRIMARY KEY, job_id TEXT NOT NULL, image_id TEXT,
                  raw_text TEXT NOT NULL, normalized_sku TEXT NOT NULL,
                  confidence REAL NOT NULL, label_type TEXT NOT NULL,
                  match_reason TEXT NOT NULL, label_reason TEXT NOT NULL,
                  status TEXT NOT NULL, duplicate_group TEXT,
                  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                  polygon_json TEXT
                );
                CREATE TABLE IF NOT EXISTS audit (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
                  action TEXT NOT NULL, payload TEXT NOT NULL,
                  created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS users (
                  id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE,
                  password_hash TEXT NOT NULL, salt TEXT NOT NULL,
                  role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                  created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                  expires_at TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS activity_log (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT,
                  username TEXT, action TEXT NOT NULL, entity_type TEXT,
                  entity_id TEXT, payload TEXT NOT NULL,
                  ip_address TEXT, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS job_candidates (
                  job_id TEXT NOT NULL, sku TEXT NOT NULL,
                  expected_quantity INTEGER NOT NULL DEFAULT 0,
                  fulfillment_count INTEGER NOT NULL DEFAULT 0,
                  synced_at TEXT NOT NULL,
                  PRIMARY KEY(job_id, sku)
                );
                CREATE TABLE IF NOT EXISTS item_upc (
                  upc TEXT PRIMARY KEY, sku TEXT NOT NULL,
                  source TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                """
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(observations)")}
            if "polygon_json" not in columns:
                db.execute("ALTER TABLE observations ADD COLUMN polygon_json TEXT")
            if "cross_side_review" not in columns:
                db.execute("ALTER TABLE observations ADD COLUMN cross_side_review INTEGER NOT NULL DEFAULT 0")
            candidate_columns = {row["name"] for row in db.execute("PRAGMA table_info(job_candidates)")}
            if "upc" not in candidate_columns:
                db.execute("ALTER TABLE job_candidates ADD COLUMN upc TEXT NOT NULL DEFAULT ''")
            if "photo_exempt" not in candidate_columns:
                db.execute("ALTER TABLE job_candidates ADD COLUMN photo_exempt INTEGER NOT NULL DEFAULT 0")
            image_columns = {row["name"] for row in db.execute("PRAGMA table_info(images)")}
            if "roi_json" not in image_columns:
                db.execute("ALTER TABLE images ADD COLUMN roi_json TEXT")

    @staticmethod
    def _password_hash(password: str, salt: str) -> str:
        return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 310_000).hex()

    def has_users(self) -> bool:
        with self.connect() as db:
            return bool(db.execute("SELECT 1 FROM users LIMIT 1").fetchone())

    def create_user(self, username: str, password: str, role: str) -> dict:
        username = username.strip().lower()
        if not re.fullmatch(r"[a-z0-9._-]{3,40}", username):
            raise ValueError("username must be 3-40 characters: letters, numbers, dot, underscore or dash")
        if len(password) < 8:
            raise ValueError("password must contain at least 8 characters")
        if role not in {"admin", "operator"}:
            raise ValueError("invalid role")
        user_id, salt, created = uuid.uuid4().hex, secrets.token_hex(16), now_iso()
        password_hash = self._password_hash(password, salt)
        with self.connect() as db:
            db.execute("INSERT INTO users VALUES (?,?,?,?,?,?,?)", (user_id, username, password_hash, salt, role, 1, created))
        return {"id": user_id, "username": username, "role": role, "active": True, "created_at": created}

    def list_users(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT id,username,role,active,created_at FROM users ORDER BY username").fetchall()
        return [{**dict(row), "active": bool(row["active"])} for row in rows]

    def authenticate(self, username: str, password: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE username=? AND active=1", (username.strip().lower(),)).fetchone()
        if not row or not hmac.compare_digest(row["password_hash"], self._password_hash(password, row["salt"])):
            return None
        return {"id": row["id"], "username": row["username"], "role": row["role"]}

    def set_password(self, username: str, password: str) -> dict:
        """Replace a user's password and drop every session they hold.

        A fresh salt is generated rather than reusing the stored one, so the
        new hash shares no material with the old. Sessions are invalidated
        because the usual reason to reset is that the old secret is no longer
        trusted, and a live cookie would otherwise outlive the reset by up to
        its full 12 hours.
        """
        if len(password) < 8:
            raise ValueError("password must contain at least 8 characters")
        username = username.strip().lower()
        salt = secrets.token_hex(16)
        password_hash = self._password_hash(password, salt)
        with self.connect() as db:
            row = db.execute("SELECT id,username,role,active FROM users WHERE username=?", (username,)).fetchone()
            if not row:
                raise KeyError(username)
            user = dict(row)
            db.execute("UPDATE users SET password_hash=?,salt=? WHERE id=?", (password_hash, salt, user["id"]))
            sessions = db.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],)).rowcount
        self.record_activity(
            {"id": user["id"], "username": user["username"]}, "password_reset",
            "user", user["id"], {"sessions_invalidated": sessions},
        )
        return {"username": user["username"], "role": user["role"],
                "active": bool(user["active"]), "sessions_invalidated": sessions}

    def create_session(self, user_id: str, hours: int = 12) -> str:
        from datetime import timedelta
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        created = datetime.now(timezone.utc)
        expires = created + timedelta(hours=hours)
        with self.connect() as db:
            db.execute("INSERT INTO sessions VALUES (?,?,?,?)", (token_hash, user_id, expires.isoformat(), created.isoformat()))
        return token

    def session_user(self, token: str | None) -> dict | None:
        if not token:
            return None
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with self.connect() as db:
            row = db.execute(
                "SELECT u.id,u.username,u.role FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires_at>? AND u.active=1",
                (token_hash, now_iso()),
            ).fetchone()
        return dict(row) if row else None

    def delete_session(self, token: str | None) -> None:
        if not token:
            return
        with self.connect() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))

    def record_activity(self, user: dict | None, action: str, entity_type: str | None = None, entity_id: str | None = None, payload: dict | None = None, ip_address: str | None = None) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO activity_log(user_id,username,action,entity_type,entity_id,payload,ip_address,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (user.get("id") if user else None, user.get("username") if user else None, action, entity_type, entity_id, json.dumps(payload or {}, ensure_ascii=False), ip_address, now_iso()),
            )

    def activity(self, user: dict, limit: int = 200) -> list[dict]:
        with self.connect() as db:
            if user["role"] == "admin":
                rows = db.execute("SELECT * FROM activity_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM activity_log WHERE user_id=? ORDER BY id DESC LIMIT ?", (user["id"], limit)).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    def create_job(self, so_number: str, package_number: str | None = None) -> dict:
        so_number = so_number.strip()
        if not SO_NUMBER_RE.fullmatch(so_number):
            raise ValueError("so_number must be 1-32 characters: letters, numbers, dot, underscore or dash")
        job_id = uuid.uuid4().hex
        created = now_iso()
        with self.connect() as db:
            if not package_number:
                # Must match jobs_for_so's case-insensitive grouping, otherwise
                # "so123" and "SO123" both number their first package as 1.
                existing = db.execute("SELECT package_number FROM jobs WHERE UPPER(so_number)=UPPER(?)", (so_number,)).fetchall()
                numbers = []
                for row in existing:
                    match = re.search(r"(\d+)$", row["package_number"])
                    if match:
                        numbers.append(int(match.group(1)))
                package_number = f"Package {max(numbers, default=0) + 1}"
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,?)", (job_id, so_number, package_number, "collecting", created))
            source_job = db.execute(
                "SELECT id FROM jobs WHERE UPPER(so_number)=UPPER(?) AND id<>? "
                "AND EXISTS(SELECT 1 FROM job_candidates c WHERE c.job_id=jobs.id) "
                "ORDER BY created_at DESC LIMIT 1",
                (so_number, job_id),
            ).fetchone()
            if source_job:
                db.execute(
                    "INSERT INTO job_candidates(job_id,sku,expected_quantity,fulfillment_count,synced_at,upc) "
                    "SELECT ?,sku,expected_quantity,fulfillment_count,synced_at,upc FROM job_candidates WHERE job_id=?",
                    (job_id, source_job["id"]),
                )
            self._audit(db, job_id, "job_created", {"so_number": so_number, "package_number": package_number})
        return self.get_job(job_id)

    def jobs_for_so(self, so_number: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM jobs WHERE UPPER(so_number)=UPPER(?) ORDER BY created_at, package_number",
                (so_number.strip(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def create_or_get_so(self, so_number: str) -> tuple[dict, bool]:
        existing = self.jobs_for_so(so_number)
        if existing:
            return self.get_job(existing[0]["id"]), False
        return self.create_job(so_number.strip()), True

    def set_job_status(self, job_id: str, status: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE jobs SET status=? WHERE id=?", (status, job_id))
            self._audit(db, job_id, "job_status_changed", {"status": status})

    def job_exists(self, job_id: str) -> bool:
        with self.connect() as db:
            return bool(db.execute("SELECT 1 FROM jobs WHERE id=? LIMIT 1", (job_id,)).fetchone())

    def list_jobs(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM jobs ORDER BY created_at DESC").fetchall()
        return [dict(row) for row in rows]

    def delete_image(self, image_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
            if not row:
                raise KeyError(image_id)
            image = dict(row)
            db.execute("DELETE FROM observations WHERE image_id=?", (image_id,))
            db.execute("DELETE FROM images WHERE id=?", (image_id,))
            self._audit(db, image["job_id"], "image_deleted", {"image_id": image_id, "filename": image["filename"]})
        return image

    def get_job(self, job_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            images = [dict(r) for r in db.execute("SELECT * FROM images WHERE job_id=? ORDER BY side, created_at", (job_id,))]
            observations = [dict(r) for r in db.execute("SELECT * FROM observations WHERE job_id=? ORDER BY created_at", (job_id,))]
            candidates = [dict(r) for r in db.execute(
                "SELECT sku,expected_quantity,fulfillment_count,synced_at,upc,photo_exempt "
                "FROM job_candidates WHERE job_id=? ORDER BY sku",
                (job_id,),
            )]
        for image in images:
            image["roi"] = json.loads(image.get("roi_json") or "null")
        observations = self._attach_locations(observations, images)
        job = dict(row)
        job["images"] = images
        # Keep certification detections in SQLite/audit history, but they are
        # operational noise and must not appear in the review queue.
        job["observations"] = [item for item in observations if item["label_type"] != "non_sku_packaging_mark"]
        job["summary"] = self.summary(observations)
        job["netsuite_candidates"] = candidates
        job["netsuite_synced_at"] = candidates[0]["synced_at"] if candidates else None
        # Outside the connection above on purpose: so_progress opens its own.
        job["so_progress"] = self.so_progress(job["so_number"]) if candidates else []
        # Split deliberately: a shortfall on a photo-exempt item is not a defect
        # to chase, it is the barcode scanner's half of the count.
        job["missing_boxes"] = sum(
            -row["delta"] for row in job["so_progress"] if row["delta"] < 0 and not row["photo_exempt"]
        )
        job["scanner_only_boxes"] = sum(
            -row["delta"] for row in job["so_progress"] if row["delta"] < 0 and row["photo_exempt"]
        )
        return job

    def set_so_candidates(self, so_number: str, candidates: dict[str, dict]) -> list[dict]:
        """Store read-only NetSuite candidates and re-check machine decisions."""
        jobs = self.jobs_for_so(so_number)
        synced = now_iso()
        with self.connect() as db:
            for job in jobs:
                job_id = job["id"]
                db.execute("DELETE FROM job_candidates WHERE job_id=?", (job_id,))
                db.executemany(
                    "INSERT INTO job_candidates(job_id,sku,expected_quantity,fulfillment_count,synced_at,upc,photo_exempt) "
                    "VALUES (?,?,?,?,?,?,?)",
                    [
                        (job_id, sku, int(info.get("quantity", 0)), int(info.get("fulfillment_count", 0)),
                         synced, str(info.get("upc", "") or ""), int(bool(info.get("photo_exempt"))))
                        for sku, info in sorted(candidates.items())
                    ],
                )
                self._apply_candidates(db, job_id, set(candidates))
                self._upsert_upcs(db, {
                    str(info["upc"]): sku for sku, info in candidates.items()
                    if str(info.get("upc", "") or "").isdigit()
                }, source=f"so:{so_number}", synced=synced)
                self._audit(db, job_id, "netsuite_candidates_synced", {
                    "so_number": so_number, "candidate_skus": len(candidates),
                    "expected_quantity": sum(int(info.get("quantity", 0)) for info in candidates.values()),
                })
        return [self.get_job(job["id"]) for job in jobs]

    @staticmethod
    def _upsert_upcs(db: sqlite3.Connection, upc_to_sku: dict[str, str], source: str, synced: str) -> None:
        """Grow the global UPC -> item map; a later sync overwrites an entry.

        The map is deliberately append-only across SOs (entries are never
        deleted): the printed barcode on a box does not change, so every pair
        ever observed stays usable for close-up verification.
        """
        db.executemany(
            "INSERT INTO item_upc(upc,sku,source,updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(upc) DO UPDATE SET sku=excluded.sku,source=excluded.source,updated_at=excluded.updated_at",
            [(upc, sku, source, synced) for upc, sku in sorted(upc_to_sku.items())],
        )

    def upsert_upcs(self, upc_to_sku: dict[str, str], source: str) -> int:
        with self.connect() as db:
            self._upsert_upcs(db, upc_to_sku, source, now_iso())
        return len(upc_to_sku)

    def resolve_upc(self, upc: str) -> dict | None:
        """Item number for a decoded barcode value, or None if never seen.

        UPC-A scanners and some decoders report EAN-13 (a leading zero); both
        forms are tried so the caller does not need to know which one the
        decoder emitted.
        """
        digits = re.sub(r"\D", "", upc or "")
        if not digits:
            return None
        variants = {digits, digits.lstrip("0"), digits.zfill(12)}
        if len(digits) == 13 and digits.startswith("0"):
            variants.add(digits[1:])
        with self.connect() as db:
            for candidate in sorted(variants, key=len, reverse=True):
                if not candidate:
                    continue
                row = db.execute("SELECT upc,sku,source,updated_at FROM item_upc WHERE upc=?", (candidate,)).fetchone()
                if row:
                    return dict(row)
        return None

    @staticmethod
    def _apply_candidates(db: sqlite3.Connection, job_id: str, candidates: set[str]) -> None:
        if not candidates:
            return
        rows = db.execute("SELECT * FROM observations WHERE job_id=?", (job_id,)).fetchall()
        for row in rows:
            if row["label_type"] != "product_label" or row["status"] in {"excluded", "confirmed"}:
                continue
            verdict = so_candidate_review(row["normalized_sku"], candidates)
            if verdict is None:
                continue
            normalized, reason = verdict
            db.execute(
                "UPDATE observations SET normalized_sku=?,match_reason=?,status='needs_review',updated_at=? WHERE id=?",
                (normalized, reason, now_iso(), row["id"]),
            )

    def apply_job_candidates(self, job_id: str) -> dict:
        with self.connect() as db:
            candidates = {row["sku"] for row in db.execute("SELECT sku FROM job_candidates WHERE job_id=?", (job_id,))}
            self._apply_candidates(db, job_id, candidates)
        return self.get_job(job_id)

    def job_candidate_skus(self, job_id: str) -> set[str]:
        """The item numbers NetSuite says this SO should contain.

        Used to extend the recognition vocabulary for the job: an SO item that
        is missing from the global master (e.g. the 86xxx families) can still be
        read and confirmed, because the SO itself vouches for it.
        """
        with self.connect() as db:
            return {row["sku"] for row in db.execute(
                "SELECT sku FROM job_candidates WHERE job_id=?", (job_id,))}

    def apply_so_quantity_guard(self, so_number: str) -> dict:
        """Route cross-package/SIDE quantity overflow to manual review."""
        jobs = self.jobs_for_so(so_number)
        if not jobs:
            return {"so_number": so_number, "overflow_skus": {}}
        job_ids = [job["id"] for job in jobs]
        placeholders = ",".join("?" for _ in job_ids)
        with self.connect() as db:
            candidate_rows = [dict(row) for row in db.execute(
                "SELECT sku,expected_quantity,photo_exempt FROM job_candidates WHERE job_id=?",
                (job_ids[0],),
            )]
            expected = {row["sku"]: int(row["expected_quantity"]) for row in candidate_rows}
            exempt = {row["sku"] for row in candidate_rows if row["photo_exempt"]}
            if not expected:
                return {"so_number": so_number, "overflow_skus": {}, "shortfall_skus": {},
                        "scanner_only_skus": {}, "missing_boxes": 0}
            guarded = db.execute(
                f"SELECT * FROM observations WHERE job_id IN ({placeholders}) AND cross_side_review=1",
                job_ids,
            ).fetchall()
            for row in guarded:
                restored = "auto_confirmed" if row["match_reason"] in {"master_exact", "master_unique_correction"} and row["confidence"] >= .90 else "needs_review"
                db.execute(
                    "UPDATE observations SET cross_side_review=0,status=?,updated_at=? WHERE id=? AND status<>'confirmed'",
                    (restored, now_iso(), row["id"]),
                )
            actual = self._counted_boxes(db, job_ids)
            overflow = {
                sku: {"observed": count, "expected": expected[sku]}
                for sku, count in actual.items()
                if sku in expected and count > expected[sku]
            }
            # The mirror image of overflow, and the one that was never wired up:
            # an item the order says is on this SO but that the photos have not
            # produced enough boxes for. 62 of the 79 boxes missed across the
            # 16-SO regression were never read at all, so nothing else in the
            # pipeline can notice them -- silence looked identical to success.
            short = {
                sku: {"observed": actual.get(sku, 0), "expected": quantity}
                for sku, quantity in sorted(expected.items())
                if actual.get(sku, 0) < quantity
            }
            # Items too small to carry a pallet label are the scanner's job.
            # Reporting them as a photo shortfall on every SO that contains
            # them would train operators to ignore the shortfall list.
            scanner_only = {sku: row for sku, row in short.items() if sku in exempt}
            shortfall = {sku: row for sku, row in short.items() if sku not in exempt}
            for sku in overflow:
                db.execute(
                    f"UPDATE observations SET cross_side_review=1,status='needs_review',updated_at=? "
                    f"WHERE job_id IN ({placeholders}) AND normalized_sku=? "
                    "AND label_type='product_label' AND status='auto_confirmed'",
                    (now_iso(), *job_ids, sku),
                )
            result = {
                "so_number": so_number, "overflow_skus": overflow, "shortfall_skus": shortfall,
                "scanner_only_skus": scanner_only,
                "missing_boxes": sum(row["expected"] - row["observed"] for row in shortfall.values()),
                "scanner_only_boxes": sum(row["expected"] - row["observed"] for row in scanner_only.values()),
            }
            for job_id in job_ids:
                self._audit(db, job_id, "netsuite_quantity_guard_applied", result)
        return result

    @staticmethod
    def _counted_boxes(db: sqlite3.Connection, job_ids: list[str]) -> Counter[str]:
        """Boxes currently counted across an SO, one per deduplicated label."""
        placeholders = ",".join("?" for _ in job_ids)
        rows = [dict(row) for row in db.execute(
            f"SELECT * FROM observations WHERE job_id IN ({placeholders}) "
            "AND label_type='product_label' AND status IN ('auto_confirmed','confirmed')",
            job_ids,
        )]
        counted: Counter[str] = Counter()
        seen: set[tuple[str, str]] = set()
        for item in rows:
            key = (item["job_id"], item.get("duplicate_group") or item["id"])
            if key in seen:
                continue
            seen.add(key)
            counted[item["normalized_sku"]] += 1
        return counted

    def so_progress(self, so_number: str) -> list[dict]:
        """Ordered quantity vs boxes counted so far, for every item on the SO.

        Read-only and safe to call mid-scan: before all four sides are shot
        every item is short, which is exactly the checklist an operator wants.
        """
        jobs = self.jobs_for_so(so_number)
        if not jobs:
            return []
        job_ids = [job["id"] for job in jobs]
        with self.connect() as db:
            rows = {
                row["sku"]: (int(row["expected_quantity"]), bool(row["photo_exempt"]))
                for row in db.execute(
                    "SELECT sku,expected_quantity,photo_exempt FROM job_candidates WHERE job_id=?",
                    (job_ids[0],),
                )
            }
            if not rows:
                return []
            counted = self._counted_boxes(db, job_ids)
        return [
            {"sku": sku, "expected": quantity, "observed": counted.get(sku, 0),
             "delta": counted.get(sku, 0) - quantity, "photo_exempt": exempt}
            for sku, (quantity, exempt) in sorted(rows.items())
        ]

    @staticmethod
    def _attach_locations(observations: list[dict], images: list[dict]) -> list[dict]:
        """Attach an approximate Side/photo/row/column locator for review."""
        image_map = {image["id"]: image for image in images}
        photo_numbers: dict[str, int] = {}
        # Number every side actually present. Hard-coding 1..4 left images
        # stored with any other side unnumbered, and the lookup below then
        # raised KeyError for the whole job.
        for side in sorted({image["side"] for image in images}):
            side_images = [image for image in images if image["side"] == side]
            for number, image in enumerate(side_images, 1):
                photo_numbers[image["id"]] = number

        by_image: dict[str, list[tuple[dict, float, float, float]]] = {}
        for item in observations:
            item["source_location"] = None
            try:
                polygon = json.loads(item.get("polygon_json") or "null")
                xs = [float(point[0]) for point in polygon]
                ys = [float(point[1]) for point in polygon]
                center_x, center_y = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
                height = max(ys) - min(ys)
            except (TypeError, ValueError, IndexError, json.JSONDecodeError):
                continue
            if item.get("image_id") in image_map:
                by_image.setdefault(item["image_id"], []).append((item, center_x, center_y, max(height, 1)))

        for image_id, positioned in by_image.items():
            ordered = sorted(positioned, key=lambda entry: entry[2])
            rows: list[list[tuple[dict, float, float, float]]] = []
            for entry in ordered:
                if not rows:
                    rows.append([entry])
                    continue
                row_y = sum(value[2] for value in rows[-1]) / len(rows[-1])
                tolerance = max(value[3] for value in rows[-1] + [entry]) * 1.5
                if abs(entry[2] - row_y) <= tolerance:
                    rows[-1].append(entry)
                else:
                    rows.append([entry])
            image = image_map[image_id]
            for row_number, row_items in enumerate(rows, 1):
                for column_number, (item, *_rest) in enumerate(sorted(row_items, key=lambda entry: entry[1]), 1):
                    item["source_location"] = {
                        "side": image["side"], "photo": photo_numbers[image_id],
                        "row": row_number, "column": column_number,
                    }
        return observations

    @staticmethod
    def summary(observations: list[dict]) -> dict:
        counted = []
        seen_groups: set[str] = set()
        for item in observations:
            if item["status"] not in {"auto_confirmed", "confirmed"} or item["label_type"] != "product_label":
                continue
            group = item.get("duplicate_group") or item["id"]
            if group in seen_groups:
                continue
            seen_groups.add(group)
            counted.append(item["normalized_sku"])
        return {
            "counts": dict(sorted(Counter(counted).items())),
            "box_count": len(counted),
            "needs_review": sum(1 for item in observations if item["status"] == "needs_review"),
            "excluded": sum(1 for item in observations if item["status"] == "excluded" and item["label_type"] != "non_sku_packaging_mark"),
            "auto_duplicate_observations": sum(
                1 for item in observations
                if str(item.get("duplicate_group") or "").startswith("auto-side-")
            ),
            "cross_side_review": sum(1 for item in observations if item.get("cross_side_review")),
        }

    @staticmethod
    def _polygon_sort_key(item: dict) -> tuple[float, float, str, str]:
        # Tiebreak on raw_text (deterministic content) before id (a random
        # uuid4 assigned fresh on every insert). Two labels can land at
        # near-identical coordinates, and breaking that tie on id made the
        # cross-photo pairing in auto_deduplicate_side non-reproducible
        # between runs of the same photos.
        try:
            polygon = json.loads(item.get("polygon_json") or "null")
            xs = [float(point[0]) for point in polygon]
            ys = [float(point[1]) for point in polygon]
            return ((min(ys) + max(ys)) / 2, (min(xs) + max(xs)) / 2, item.get("raw_text") or "", item["id"])
        except (TypeError, ValueError, IndexError, json.JSONDecodeError):
            return (float("inf"), float("inf"), item.get("raw_text") or "", item["id"])

    def auto_deduplicate_side(self, job_id: str, side: int) -> dict:
        """Pair equal-SKU label instances across repeat photos of one side.

        Multiple boxes with the same SKU in one photo remain independent. For
        each SKU, repeat photos are matched in visual order, so the resulting
        quantity is the maximum instance count seen in any one photo.
        """
        with self.connect() as db:
            image_ids = [row["id"] for row in db.execute(
                "SELECT id FROM images WHERE job_id=? AND side=? ORDER BY created_at,id",
                (job_id, side),
            ).fetchall()]
            if not image_ids:
                return {"side": side, "photos": 0, "groups": 0, "linked": 0}
            placeholders = ",".join("?" for _ in image_ids)
            rows = [dict(row) for row in db.execute(
                f"SELECT * FROM observations WHERE job_id=? AND image_id IN ({placeholders}) "
                "AND label_type='product_label'",
                (job_id, *image_ids),
            ).fetchall()]
            db.execute(
                f"UPDATE observations SET duplicate_group=NULL WHERE job_id=? "
                f"AND image_id IN ({placeholders}) AND duplicate_group LIKE 'auto-side-%'",
                (job_id, *image_ids),
            )
            by_sku_image: dict[str, dict[str, list[dict]]] = {}
            for row in rows:
                group = str(row.get("duplicate_group") or "")
                if group and not group.startswith("auto-side-"):
                    continue
                by_sku_image.setdefault(row["normalized_sku"], {}).setdefault(row["image_id"], []).append(row)
            group_count = linked = 0
            for sku, by_image in by_sku_image.items():
                if len(by_image) < 2:
                    continue
                ordered = {image_id: sorted(items, key=self._polygon_sort_key) for image_id, items in by_image.items()}
                for index in range(max(len(items) for items in ordered.values())):
                    members = [items[index] for items in ordered.values() if index < len(items)]
                    if len(members) < 2:
                        continue
                    group = f"auto-side-{side}-{sku}-{index + 1}"
                    timestamp = now_iso()
                    db.executemany(
                        "UPDATE observations SET duplicate_group=?,updated_at=? WHERE id=?",
                        [(group, timestamp, member["id"]) for member in members],
                    )
                    group_count += 1
                    linked += len(members)
            result = {"side": side, "photos": len(image_ids), "groups": group_count, "linked": linked}
            self._audit(db, job_id, "side_auto_deduplicated", result)
        return result

    def auto_deduplicate_job(self, job_id: str) -> list[dict]:
        return [self.auto_deduplicate_side(job_id, side) for side in range(1, 5)]

    def add_image(self, job_id: str, side: int, filename: str, stored_path: str) -> dict:
        image_id = uuid.uuid4().hex
        created = now_iso()
        with self.connect() as db:
            db.execute("INSERT INTO images(id,job_id,side,filename,stored_path,created_at,roi_json) VALUES (?,?,?,?,?,?,NULL)", (image_id, job_id, side, filename, stored_path, created))
            self._audit(db, job_id, "image_added", {"image_id": image_id, "side": side, "filename": filename})
        return {"id": image_id, "job_id": job_id, "side": side, "filename": filename, "stored_path": stored_path, "created_at": created, "roi_json": None}

    def set_image_roi(self, image_id: str, roi: dict) -> dict:
        values = {key: float(roi[key]) for key in ("x", "y", "width", "height")}
        if any(value < 0 or value > 1 for value in values.values()):
            raise ValueError("roi_values_must_be_between_0_and_1")
        if values["width"] <= .05 or values["height"] <= .05 or values["x"] + values["width"] > 1.001 or values["y"] + values["height"] > 1.001:
            raise ValueError("invalid_roi")
        with self.connect() as db:
            row = db.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
            if not row:
                raise KeyError(image_id)
            db.execute("UPDATE images SET roi_json=? WHERE id=?", (json.dumps(values), image_id))
            self._audit(db, row["job_id"], "image_roi_changed", {"image_id": image_id, "roi": values})
        return values

    def get_image(self, image_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
        if not row:
            raise KeyError(image_id)
        image = dict(row)
        image["roi"] = json.loads(image.get("roi_json") or "null")
        return image

    def clear_image_machine_results(self, image_id: str) -> int:
        with self.connect() as db:
            image = db.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
            if not image:
                raise KeyError(image_id)
            confirmed = db.execute("SELECT 1 FROM observations WHERE image_id=? AND status='confirmed' LIMIT 1", (image_id,)).fetchone()
            if confirmed:
                raise ValueError("image_has_confirmed_results")
            count = db.execute("SELECT COUNT(*) FROM observations WHERE image_id=?", (image_id,)).fetchone()[0]
            db.execute("DELETE FROM observations WHERE image_id=?", (image_id,))
            self._audit(db, image["job_id"], "image_machine_results_cleared", {"image_id": image_id, "count": count})
        return count

    def clear_job_machine_results(self, job_id: str) -> int:
        """Delete a job's machine observations so OCR can be re-run.

        Refuses if any observation is human-confirmed, so a re-run never
        discards reviewed work; otherwise clears everything the recognizer
        produced (auto_confirmed / needs_review / excluded), which a re-run
        regenerates from the same images.
        """
        with self.connect() as db:
            confirmed = db.execute("SELECT 1 FROM observations WHERE job_id=? AND status='confirmed' LIMIT 1", (job_id,)).fetchone()
            if confirmed:
                raise ValueError("job_has_confirmed_results")
            count = db.execute("SELECT COUNT(*) FROM observations WHERE job_id=?", (job_id,)).fetchone()[0]
            db.execute("DELETE FROM observations WHERE job_id=?", (job_id,))
            self._audit(db, job_id, "job_machine_results_cleared", {"count": count})
        return count

    def images_with_results(self, job_id: str) -> set[str]:
        """Image ids that already carry at least one observation.

        Counts every observation, including the ``non_sku_packaging_mark`` rows
        ``get_job`` hides from the review queue. Judging "already processed"
        from the filtered list would treat a photo whose only reading was a
        certification mark as untouched, and recognizing it again would append
        a second copy of that row.
        """
        with self.connect() as db:
            return {row["image_id"] for row in db.execute(
                "SELECT DISTINCT image_id FROM observations WHERE job_id=? AND image_id IS NOT NULL",
                (job_id,),
            )}

    def add_observation(self, job_id: str, image_id: str | None, raw_text: str, confidence: float, valid_skus: set[str], label_context: str | None = None, polygon=None) -> dict:
        result = evaluate_observation(raw_text, confidence, valid_skus, label_context)
        obs_id, created = uuid.uuid4().hex, now_iso()
        values = (obs_id, job_id, image_id, raw_text, result.normalized_sku, confidence,
                  result.label_type, result.match_reason, result.label_reason, result.status,
                  None, created, created, json.dumps(polygon) if polygon else None)
        with self.connect() as db:
            db.execute("""INSERT INTO observations
                (id,job_id,image_id,raw_text,normalized_sku,confidence,label_type,match_reason,label_reason,status,duplicate_group,created_at,updated_at,polygon_json)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", values)
            self._audit(db, job_id, "observation_added", {"observation_id": obs_id, **asdict(result)})
        return self.get_observation(obs_id)

    def get_observation(self, obs_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM observations WHERE id=?", (obs_id,)).fetchone()
        if not row:
            raise KeyError(obs_id)
        return dict(row)

    def review(self, obs_id: str, status: str, normalized_sku: str | None = None, label_type: str | None = None, duplicate_group=KEEP_GROUP) -> dict:
        """Review one observation, or its whole duplicate group if it has one.

        ``duplicate_group`` is only written when the caller actually supplies it
        (``None`` dissolves the group); omitting it leaves the existing grouping
        alone, so a plain confirm cannot silently un-pair auto-deduped labels.
        """
        current = self.get_observation(obs_id)
        regroup = duplicate_group is not KEEP_GROUP
        update = {
            "normalized_sku": normalized_sku or current["normalized_sku"],
            "label_type": label_type or current["label_type"],
            "status": status,
            "updated_at": now_iso(),
        }
        if regroup:
            update["duplicate_group"] = duplicate_group
        values = [update["normalized_sku"], update["label_type"], update["status"]]
        if regroup:
            values.append(duplicate_group)
        values.append(update["updated_at"])
        group_assignment = ",duplicate_group=?" if regroup else ""
        with self.connect() as db:
            existing_group = current.get("duplicate_group")
            if existing_group:
                members = [row["id"] for row in db.execute(
                    "SELECT id FROM observations WHERE job_id=? AND duplicate_group=?",
                    (current["job_id"], existing_group),
                )]
                db.execute(
                    f"UPDATE observations SET normalized_sku=?,label_type=?,status=?{group_assignment},updated_at=?,cross_side_review=0 "
                    "WHERE job_id=? AND duplicate_group=?",
                    (*values, current["job_id"], existing_group),
                )
            else:
                members = [obs_id]
                db.execute(
                    f"UPDATE observations SET normalized_sku=?,label_type=?,status=?{group_assignment},updated_at=?,cross_side_review=0 WHERE id=?",
                    (*values, obs_id),
                )
            self._audit(db, current["job_id"], "observation_reviewed", {"observation_id": obs_id, "group_members": members, "before": current, "after": update})
        return self.get_observation(obs_id)

    def revalidate_job(self, job_id: str, valid_skus: set[str]) -> dict:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM observations WHERE job_id=?", (job_id,)).fetchall()
            changed = 0
            for row in rows:
                if row["status"] == "confirmed":
                    continue
                result = evaluate_observation(row["raw_text"], row["confidence"], valid_skus)
                # Spatial context is only available during OCR. Preserve a
                # previously proven outer-carton classification on revalidate.
                if row["label_type"] == "outer_carton_label" and result.label_type == "product_label":
                    result = ObservationResult(
                        result.normalized_sku, result.match_reason,
                        "outer_carton_label", row["label_reason"], "excluded",
                    )
                db.execute(
                    "UPDATE observations SET normalized_sku=?,label_type=?,match_reason=?,label_reason=?,status=?,updated_at=? WHERE id=?",
                    (result.normalized_sku, result.label_type, result.match_reason, result.label_reason, result.status, now_iso(), row["id"]),
                )
                changed += 1
            self._audit(db, job_id, "job_revalidated", {"observations": changed, "master_skus": len(valid_skus)})
        return self.get_job(job_id)

    def audit_log(self, job_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM audit WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    @staticmethod
    def _audit(db: sqlite3.Connection, job_id: str, action: str, payload: dict) -> None:
        db.execute("INSERT INTO audit(job_id,action,payload,created_at) VALUES (?,?,?,?)", (job_id, action, json.dumps(payload, ensure_ascii=False), now_iso()))
