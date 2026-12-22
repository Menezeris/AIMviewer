"""Document upload - manifest -> Supabase Storage + graph (D-032 / D-036, E3).

Reads the manifest `podklady/docs.csv` (legacy PDF -> CDE name + link target), uploads the
files to the public bucket `documents/` and writes them to the graph as first-class nodes:

    objects(object_type='document', object_ref=<CDE name>)
      └─ documents (identification, description, revision, status, location,
                    storage_type='supabase')
    rel_associates_document(from=target_ref -> to=document, role=<from TypSouboru>)

Document identity = **CDE name of the container** (`object_ref`, D-010 layer 2),
metadata is parsed via `doc_scheme.py` (D-036). The link comes from the manifest (`target_ref`),
not from the name - CDE has no field for the floor (D-036).

Idempotent: nodes via `object_ref`, edges via deterministic UUIDs (`ids.py`),
upload `x-upsert`. `--dry-run` = parsing + validation only (no upload/write).

Env (`.env.local`): `DATABASE_URL`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import psycopg
from psycopg.types.json import Json

from . import ids
from . import project as project_mod
from .config import database_url, project_code
from .doc_scheme import DocumentMeta, parse_container_name
from .ifc_upload import put_object

BUCKET = "documents"
# A PDF under the same name (CDE name) is overwritten by a new version, hence an hour, not a year.
CACHE_SECONDS = 3600
_REPO_ROOT = Path(__file__).resolve().parent.parent
_SOURCE_ROOT = _REPO_ROOT / "podklady" / "FINAL"
_MANIFEST = _REPO_ROOT / "podklady" / "docs.csv"


@dataclass(frozen=True)
class ManifestRow:
    source_path: str
    container_name: str
    target_ref: str
    status: Optional[str]
    revision: Optional[str]

    @property
    def meta(self) -> DocumentMeta:
        return parse_container_name(self.container_name)

    @property
    def object_key(self) -> str:
        """Key in the bucket = CDE name + .pdf (no diacritics -> safe URL)."""
        return f"{self.container_name}.pdf"


# ── Manifest ──────────────────────────────────────────────────────────────────


def read_manifest() -> list[ManifestRow]:
    if not _MANIFEST.exists():
        raise SystemExit(f"Chýba manifest {_MANIFEST}")
    rows: list[ManifestRow] = []
    with _MANIFEST.open(encoding="utf-8-sig") as fh:
        # utf-8-sig: Excel adds a BOM when saving CSV - without it the first header
        # column would be '﻿source_path' and the parser would fail with a KeyError.
        reader = csv.DictReader(line for line in fh if not line.startswith("#"))
        for r in reader:
            rows.append(
                ManifestRow(
                    source_path=r["source_path"].strip(),
                    container_name=r["container_name"].strip(),
                    target_ref=r["target_ref"].strip(),
                    status=(r.get("status") or "").strip() or None,
                    revision=(r.get("revision") or "").strip() or None,
                )
            )
    return rows


def validate(rows: list[ManifestRow]) -> list[str]:
    """Pre-flight check: files exist, names are unique, codes are in the dictionary."""
    problems: list[str] = []
    seen: set[str] = set()
    for r in rows:
        if not (_SOURCE_ROOT / r.source_path).exists():
            problems.append(f"súbor chýba: {r.source_path}")
        if r.container_name in seen:
            problems.append(f"duplicitný container_name: {r.container_name}")
        seen.add(r.container_name)
        bad = r.meta.unknown_codes()
        if bad:
            problems.append(f"{r.container_name}: kódy mimo slovníka {bad}")
    return problems


# ── Supabase Storage (REST via stdlib urllib) ─────────────────────────────────


def _storage_env() -> tuple[str, str]:
    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not url or not key:
        raise SystemExit(
            "Chýba SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY v .env.local "
            "(Supabase → Project Settings → API)."
        )
    return url, key


def _request(method: str, url: str, key: str, *, data: bytes | None = None,
             content_type: str | None = None, extra_headers: dict | None = None) -> tuple[int, bytes]:
    headers = {"Authorization": f"Bearer {key}", "apikey": key}
    if content_type:
        headers["Content-Type"] = content_type
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def ensure_bucket(base: str, key: str) -> None:
    """Create the private bucket (AIMforked D-304) `documents` (idempotent - an existing one is ignored)."""
    status, body = _request(
        "POST", f"{base}/storage/v1/bucket", key,
        data=json.dumps({"id": BUCKET, "name": BUCKET, "public": False}).encode(),
        content_type="application/json",
    )
    if status in (200, 201):
        print(f"  bucket '{BUCKET}' vytvorený (súkromný)")
    elif status == 409 or b"already exists" in body or b"Duplicate" in body:
        print(f"  bucket '{BUCKET}' už existuje")
    else:
        raise SystemExit(f"Bucket zlyhal ({status}): {body.decode(errors='replace')}")


def upload_file(base: str, key: str, object_key: str, content: bytes) -> str:
    """Upload a file (upsert) and return the public URL."""
    encoded = urllib.parse.quote(object_key)
    status, body = put_object(
        base, key, BUCKET, object_key, content,
        content_type="application/pdf", upsert=True, cache_seconds=CACHE_SECONDS,
    )
    if status not in (200, 201):
        raise SystemExit(f"Upload {object_key} zlyhal ({status}): {body.decode(errors='replace')}")
    return f"{base}/storage/v1/object/public/{BUCKET}/{encoded}"


# ── Writing to the graph ──────────────────────────────────────────────────────


def _document_properties(meta: DocumentMeta) -> dict:
    """Custom pset `CDE` with diagnostic labels (not a `_` key - it is a pset, D-022)."""
    fields = {
        "Stupeň PD": meta.stage_label,
        "Profese": meta.discipline_label,
        "Typ súboru": meta.type_label,
        "Číslo": meta.number,
    }
    cde = {k: v for k, v in fields.items() if v}
    return {"CDE": cde} if cde else {}


def _write_document(cur, row: ManifestRow, location: str, storage_type: str,
                    project_id: str = project_mod.OCB_ID, code: str = project_mod.OCB_CODE) -> None:
    """D-189: the document belongs to `project_id`; outside OCB its ref and the target ref carry `<code>:`."""
    meta = row.meta
    target_ref = project_mod.qualify(row.target_ref, code)
    doc_ref = project_mod.qualify(row.container_name, code)
    # 1) the target node must exist (in the same project)
    target = cur.execute(
        "select id from objects where object_ref = %s and project_id = %s", (target_ref, project_id)
    ).fetchone()
    if not target:
        raise SystemExit(f"target_ref '{target_ref}' neexistuje v objects projektu {code} "
                         f"(dokument {row.container_name})")
    target_id = target[0]

    # 2) objects(document) - upsert via object_ref (= CDE name)
    name = meta.human_description() or row.container_name
    doc_id = cur.execute(
        """
        insert into objects (object_type, object_ref, name, properties, project_id, ifc_type)
        values ('document', %s, %s, %s, %s, 'IfcDocumentInformation')
        on conflict (object_ref) do update set
          object_type = 'document', name = excluded.name,
          -- D-196: a document node is IfcDocumentInformation (R10 checks the ends by ifc_type)
          ifc_type = coalesce(objects.ifc_type, excluded.ifc_type),
          -- nahradí LEN pset CDE; ostatné kľúče (_drawing_links z pdf_link, E4)
          -- musia re-upload prežiť (D-031: opakovaný E3 nesmie degradovať E4)
          properties = (coalesce(objects.properties, '{}'::jsonb) - 'CDE')
                       || excluded.properties, updated_at = now()
        where objects.project_id = excluded.project_id
        returning id
        """,
        (doc_ref, name, Json(_document_properties(meta)), project_id),
    ).fetchone()
    if doc_id is None:
        raise SystemExit(f"Dokument '{doc_ref}' patrí inému projektu (D-189).")
    doc_id = doc_id[0]

    # 3) documents extension (D-014 + storage_type D-032)
    cur.execute(
        """
        insert into documents
          (id, identification, description, location, revision, status, storage_type)
        values (%s, %s, %s, %s, %s, %s, %s)
        on conflict (id) do update set
          identification = excluded.identification, description = excluded.description,
          location = excluded.location, revision = excluded.revision,
          status = excluded.status, storage_type = excluded.storage_type
        """,
        (doc_id, row.container_name, name, location, row.revision, row.status, storage_type),
    )

    # 4) rel_associates_document(target -> document, role from TypSouboru)
    # D-051: the generic `relationships` (rel_type), not the canonical view.
    eid = ids.edge_id(target_ref, doc_ref, "has_document")
    cur.execute(
        """
        insert into relationships
          (id, rel_type, from_id, to_id, role, valid_from, valid_until, source)
        values (%s, 'rel_associates_document', %s, %s, %s, now(), null, %s)
        on conflict (id) do update set
          role = excluded.role, source = excluded.source
        """,
        (eid, target_id, doc_id, meta.role, "doc_upload (D-036)"),
    )


def _index_pdf(cur, row: ManifestRow, pdf_path: Path, ocr: bool = True,
               code: str = project_mod.OCB_CODE) -> None:
    """Drawing text, lines and strokes into `document_pages` (D-063, D-133, OCR D-169); a PDF error does not fail the upload."""
    from .pdf_text import _doc_id, index_pdf

    try:
        doc_id = _doc_id(cur, project_mod.qualify(row.container_name, code))
        if doc_id is None:
            return
        cur.execute("savepoint pdf_text")
        pages = index_pdf(cur, doc_id, pdf_path, ocr=ocr)
        cur.execute("release savepoint pdf_text")
        print(f"      text a čiary: {pages} strán")
    except Exception as exc:  # noqa: BLE001 - one bad PDF file does not fail the upload
        cur.execute("rollback to savepoint pdf_text")
        print(f"      ! text a čiary PDF sa nenačítali ({exc}); doplň: python -m etl.pdf_text --from-db --only {row.container_name}")


# ── CLI ───────────────────────────────────────────────────────────────────────


def main(argv: Optional[list[str]] = None) -> int:
    # The Windows console is often cp1250 - diacritics/arrows would otherwise fail with UnicodeEncodeError.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(description="Upload dokumentov z manifestu (E3, D-036).")
    ap.add_argument("--dry-run", action="store_true",
                    help="iba parsovanie + validácia (žiadny upload ani zápis).")
    ap.add_argument("--no-pdf-text", action="store_true",
                    help="nenačítať text a čiary PDF do document_pages (inak ich načíta hneď po uploade, #283).")
    ap.add_argument("--no-ocr", action="store_true",
                    help="D-169: strany PDF bez textovej vrstvy (obrázok, krivky) nečítať OCR.")
    ap.add_argument("--project", metavar="CODE", help="project code (D-189); default env AIM_PROJECT or OCB")
    args = ap.parse_args(argv)
    code = project_code(args.project)

    rows = read_manifest()
    print(f"Manifest: {len(rows)} dokumentov ({_MANIFEST.name})")

    problems = validate(rows)
    if problems:
        print("\nVALIDÁCIA ZLYHALA:")
        for p in problems:
            print("  ✗", p)
        return 1
    print("Validácia OK (súbory existujú, názvy unikátne, kódy v slovníku).")

    if args.dry_run:
        print("\n--dry-run — náhľad väzieb:")
        for r in rows:
            m = r.meta
            print(f"  {r.container_name:46s} [{m.role:11s}] → {r.target_ref}")
        return 0

    base, key = _storage_env()
    print(f"\nStorage: {base}/storage/v1  bucket '{BUCKET}'")
    ensure_bucket(base, key)

    url = database_url()
    uploaded = 0
    with psycopg.connect(url) as conn:
        with conn.cursor() as cur:
            pid = project_mod.require(cur, code)
            for r in rows:
                content = (_SOURCE_ROOT / r.source_path).read_bytes()
                location = upload_file(base, key, r.object_key, content)
                _write_document(cur, r, location, storage_type="supabase", project_id=pid, code=code)
                uploaded += 1
                print(f"  ✓ {r.container_name} → {r.target_ref}  ({len(content)//1024} kB)")
                if not args.no_pdf_text and r.source_path.lower().endswith(".pdf"):
                    _index_pdf(cur, r, _SOURCE_ROOT / r.source_path, ocr=not args.no_ocr, code=code)
        conn.commit()

    print(f"\nHotovo: {uploaded} dokumentov nahraných + zapísaných do grafu.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
