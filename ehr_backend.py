import base64
import io
import json
import os
import re
from collections import Counter
from typing import Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from PIL import Image, ImageEnhance, ImageFilter, ImageOps, UnidentifiedImageError
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(BASE_DIR, "Milestone4", "Data", "ehr_processed.json")
IMAGE_DIR = os.path.join(BASE_DIR, "Milestone4", "Images", "ehr_processedimages")
INDEX_FILE = os.path.join(BASE_DIR, "index.html")
DASHBOARD_FILE = os.path.join(BASE_DIR, "dashboard.html")

ICD_CHAPTER_NAMES = {
    "A": "Infectious & Parasitic",
    "B": "Infectious & Parasitic",
    "C": "Neoplasms",
    "D": "Blood & Immune",
    "E": "Endocrine & Metabolic",
    "F": "Mental & Behavioral",
    "G": "Nervous System",
    "H": "Eye & Ear",
    "I": "Circulatory System",
    "J": "Respiratory System",
    "K": "Digestive System",
    "L": "Skin & Subcutaneous",
    "M": "Musculoskeletal",
    "N": "Genitourinary",
    "O": "Pregnancy & Childbirth",
    "R": "Symptoms & Signs",
    "S": "Injury & Strain",
    "T": "Injury & External",
    "Z": "Health Factors",
}

app = FastAPI(
    title="AI-Enhanced EHR API (Team B)",
    version="2.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _is_lfs_pointer(filepath: str) -> bool:
    """Detect Git LFS text pointer files so Pillow never crashes on them."""
    try:
        if os.path.getsize(filepath) > 1024:
            return False
        with open(filepath, "rb") as f:
            head = f.read(64)
        return head.startswith(b"version https://git-lfs.github.com/spec/v1")
    except OSError:
        return False


def _parse_clinical_note(note: str) -> Dict[str, str]:
    sections: Dict[str, str] = {}
    for block in note.split("\n\n"):
        if ":" in block:
            key, val = block.split(":", 1)
            sections[key.strip()] = val.strip()
    return sections


def _load_records() -> Dict[str, dict]:
    if not os.path.isfile(DATA_PATH):
        return {}
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)

    parsed: Dict[str, dict] = {}
    for pid, record in raw.items():
        note = record.get("clinical_note", "")
        sections = _parse_clinical_note(note)
        icd = record.get("icd10", "N/A")
        chapter_key = icd[0].upper() if icd and icd[0].isalpha() else "R"
        chapter = ICD_CHAPTER_NAMES.get(chapter_key, "Other Clinical")

        # Resolve image status safely
        img_status = "missing"
        img_file = None
        if os.path.isdir(IMAGE_DIR):
            matches = [
                fn for fn in sorted(os.listdir(IMAGE_DIR))
                if fn.lower().startswith(pid.lower() + ".") or fn.lower().startswith(pid.lower() + "_")
            ]
            if matches:
                img_file = matches[0]
                full_path = os.path.join(IMAGE_DIR, img_file)
                img_status = "lfs_pointer" if _is_lfs_pointer(full_path) else "real"

        parsed[pid] = {
            "id": pid,
            "name": record.get("name", f"Patient {pid}"),
            "icd10": icd,
            "chapter": chapter,
            "clinical_note": note,
            "sections": sections,
            "chief_complaint": sections.get("Chief Complaint", "Not recorded"),
            "history": sections.get("History of Present Illness", "Not recorded"),
            "findings": sections.get("Examination Findings", "Not recorded"),
            "diagnosis": sections.get("Diagnosis", "Pending diagnosis"),
            "plan": sections.get("Plan", ""),
            "image_status": img_status,
            "image_file": img_file,
        }
    return parsed


EHR_RECORDS = _load_records()


def _count_lfs_pointers() -> int:
    return sum(1 for r in EHR_RECORDS.values() if r["image_status"] == "lfs_pointer")


def _suggest_icd_from_text(text: str, limit: int = 3) -> List[dict]:
    """Match free-text symptoms/findings against real cohort records using token overlap."""
    tokens = set(re.findall(r"[a-z]{3,}", text.lower()))
    if not tokens:
        return []

    scored = []
    for rec in EHR_RECORDS.values():
        hay = f"{rec['chief_complaint']} {rec['history']} {rec['findings']} {rec['diagnosis']} {rec['icd10']}".lower()
        hay_tokens = set(re.findall(r"[a-z]{3,}", hay))
        overlap = tokens & hay_tokens
        if overlap:
            score = len(overlap) / max(1, min(len(tokens), 8))
            scored.append({
                "icd10": rec["icd10"],
                "diagnosis": rec["diagnosis"],
                "chapter": rec["chapter"],
                "matched_terms": sorted(overlap)[:5],
                "confidence": min(96, int(round(score * 100))),
                "reference_id": rec["id"],
            })

    scored.sort(key=lambda x: (x["confidence"], len(x["matched_terms"])), reverse=True)
    # Deduplicate by ICD-10
    seen = set()
    unique = []
    for item in scored:
        if item["icd10"] in seen:
            continue
        seen.add(item["icd10"])
        unique.append(item)
        if len(unique) >= limit:
            break
    return unique


class NoteRequest(BaseModel):
    symptoms: str
    findings: Optional[str] = ""
    duration: Optional[str] = "several days"


# ---------------------------------------------------------------------------
# Static Pages
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def serve_landing():
    if not os.path.isfile(INDEX_FILE):
        raise HTTPException(status_code=404, detail="Landing page not found.")
    return FileResponse(INDEX_FILE, media_type="text/html")


@app.get("/dashboard", include_in_schema=False)
@app.get("/dashboard.html", include_in_schema=False)
def serve_dashboard():
    if not os.path.isfile(DASHBOARD_FILE):
        raise HTTPException(status_code=404, detail="Dashboard UI not found.")
    return FileResponse(DASHBOARD_FILE, media_type="text/html")


# ---------------------------------------------------------------------------
# Health & Metadata
# ---------------------------------------------------------------------------

@app.get("/health")
def health_check():
    real_imgs = sum(1 for r in EHR_RECORDS.values() if r["image_status"] == "real")
    return {
        "status": "ok",
        "service": "AI-Enhanced EHR API",
        "patient_count": len(EHR_RECORDS),
        "real_images": real_imgs,
        "lfs_pointers": _count_lfs_pointers(),
    }


@app.get("/api/info")
def api_info():
    return {
        "service": "AI-Enhanced EHR API (Team B)",
        "version": "2.0.0",
        "patient_count": len(EHR_RECORDS),
        "endpoints": [
            "/health",
            "/api/patients",
            "/api/patients/{patient_id}",
            "/api/patients/{patient_id}/image",
            "/api/analytics",
            "/api/enhance-image",
            "/api/generate-note",
        ],
    }


# ---------------------------------------------------------------------------
# Patient Records & Search
# ---------------------------------------------------------------------------

@app.get("/api/patients")
def list_patients(
    q: str = Query("", description="Search by ID, complaint, diagnosis, or ICD-10"),
    chapter: str = Query("", description="Filter by ICD-10 chapter"),
):
    query = q.strip().lower()
    chap = chapter.strip().lower()
    results = []
    for pid in sorted(EHR_RECORDS.keys()):
        rec = EHR_RECORDS[pid]
        if chap and chap != "all" and rec["chapter"].lower() != chap:
            continue
        if query:
            blob = f"{pid} {rec['name']} {rec['chief_complaint']} {rec['diagnosis']} {rec['icd10']} {rec['chapter']}".lower()
            if query not in blob:
                continue
        results.append(rec)
    return {
        "total": len(EHR_RECORDS),
        "count": len(results),
        "patients": results,
    }


@app.get("/api/patients/{patient_id}")
def get_patient(patient_id: str):
    rec = EHR_RECORDS.get(patient_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Patient '{patient_id}' not found.")
    return rec


@app.get("/api/patients/{patient_id}/image")
def get_patient_image(patient_id: str):
    rec = EHR_RECORDS.get(patient_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Patient not found.")
    if rec["image_status"] == "lfs_pointer":
        raise HTTPException(
            status_code=422,
            detail="This scan is stored as a Git LFS pointer locally. Run 'git lfs pull' or upload a scan in the Imaging Lab.",
        )
    if rec["image_status"] != "real" or not rec["image_file"]:
        raise HTTPException(status_code=404, detail="No image available for this patient.")
    return FileResponse(os.path.join(IMAGE_DIR, rec["image_file"]))


# ---------------------------------------------------------------------------
# Cohort Analytics
# ---------------------------------------------------------------------------

@app.get("/api/analytics")
def get_analytics():
    chapter_counts = Counter(r["chapter"] for r in EHR_RECORDS.values())
    icd_counts = Counter(r["icd10"] for r in EHR_RECORDS.values())
    real_imgs = sum(1 for r in EHR_RECORDS.values() if r["image_status"] == "real")
    lfs_imgs = _count_lfs_pointers()

    return {
        "total_patients": len(EHR_RECORDS),
        "unique_icd10_codes": len(icd_counts),
        "unique_chapters": len(chapter_counts),
        "real_images": real_imgs,
        "lfs_pointers": lfs_imgs,
        "chapters": [
            {"name": name, "count": count}
            for name, count in chapter_counts.most_common()
        ],
        "top_diagnoses": [
            {"icd10": code, "count": count}
            for code, count in icd_counts.most_common(8)
        ],
    }


# ---------------------------------------------------------------------------
# Medical Image Enhancement (Pillow pipeline)
# ---------------------------------------------------------------------------

@app.post("/api/enhance-image")
async def enhance_image(
    file: UploadFile = File(...),
    contrast: float = Form(1.35),
    sharpness: float = Form(1.6),
    brightness: float = Form(1.05),
    autocontrast: bool = Form(True),
    denoise: bool = Form(False),
):
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded image is empty.")

    try:
        original = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    except UnidentifiedImageError:
        raise HTTPException(status_code=400, detail="Invalid image file. Upload PNG, JPG, or WebP.")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not read image: {exc}")

    # Keep output crisp and lightweight for browser preview
    max_side = 1024
    if max(original.size) > max_side:
        original.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

    enhanced = original.copy()
    if denoise:
        enhanced = enhanced.filter(ImageFilter.MedianFilter(size=3))
    if autocontrast:
        enhanced = ImageOps.autocontrast(enhanced, cutoff=1)
    enhanced = ImageEnhance.Brightness(enhanced).enhance(max(0.5, min(2.0, brightness)))
    enhanced = ImageEnhance.Contrast(enhanced).enhance(max(0.5, min(2.5, contrast)))
    enhanced = ImageEnhance.Sharpness(enhanced).enhance(max(0.5, min(3.0, sharpness)))

    orig_buf = io.BytesIO()
    enh_buf = io.BytesIO()
    original.save(orig_buf, format="PNG")
    enhanced.save(enh_buf, format="PNG")

    orig_b64 = base64.b64encode(orig_buf.getvalue()).decode("ascii")
    enh_b64 = base64.b64encode(enh_buf.getvalue()).decode("ascii")

    return {
        "status": "enhanced",
        "width": original.size[0],
        "height": original.size[1],
        "original_data_url": f"data:image/png;base64,{orig_b64}",
        "enhanced_data_url": f"data:image/png;base64,{enh_b64}",
        "settings": {
            "contrast": contrast,
            "sharpness": sharpness,
            "brightness": brightness,
            "autocontrast": autocontrast,
            "denoise": denoise,
        },
    }


# ---------------------------------------------------------------------------
# Clinical Note & ICD-10 Coding Studio
# ---------------------------------------------------------------------------

@app.post("/api/generate-note")
def generate_clinical_note(payload: NoteRequest):
    symptoms = payload.symptoms.strip()
    if not symptoms:
        raise HTTPException(status_code=400, detail="Please enter patient symptoms or chief complaint.")

    findings = (payload.findings or "").strip() or "Vitals stable; pending full physical examination and diagnostic imaging review."
    duration = (payload.duration or "").strip() or "several days"

    matches = _suggest_icd_from_text(f"{symptoms} {findings}")
    if matches:
        primary = matches[0]
        diagnosis_line = f"{primary['diagnosis']} (Matched via EHR cohort similarity)"
        icd_code = primary["icd10"]
        plan_line = "Confirm diagnosis with clinical exam, initiate targeted therapy per protocol, schedule follow-up review if symptoms persist."
    else:
        diagnosis_line = "Unspecified clinical presentation — requires clinician evaluation"
        icd_code = "R69"
        plan_line = "Obtain baseline vitals and labs, monitor symptom progression, follow up with attending physician."

    structured_note = (
        f"Chief Complaint: {symptoms}\n\n"
        f"History of Present Illness: Patient presents with {symptoms.lower()} persisting for {duration}. "
        f"No acute distress documented at intake.\n\n"
        f"Examination Findings: {findings}\n\n"
        f"Diagnosis: {diagnosis_line}\n\n"
        f"Plan: {plan_line}"
    )

    return {
        "status": "generated",
        "primary_icd10": icd_code,
        "clinical_note": structured_note,
        "suggestions": matches,
        "disclaimer": "Assistive draft only — verify all clinical notes and ICD-10 codes with a qualified clinician.",
    }
