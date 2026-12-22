"""
api/app.py
==========
FastAPI Backend Application for CAFRE.
Provides RESTful APIs for dataset uploading, pipeline orchestration,
real-time status polling, fairness metrics inspection, and report downloads.
Serves static frontend files seamlessly.
"""

import os
import re
import sys
import uuid
import logging
from contextlib import asynccontextmanager
from typing import Optional
import pandas as pd
from fastapi import FastAPI, UploadFile, File, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from api.pipeline_runner import PipelineRunner, sanitize_for_json
from CAFRE.BLOCK_4_CONTEXT_KNOWLEDGE_ENGINE.leco_generator import get_ollama_status

# Setup logging
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format='%(asctime)s | %(name)s | %(levelname)s | %(message)s'
)
logger = logging.getLogger("cafre.api")

# Configurable paths (supports Render Persistent Disk via environment variables)
UPLOAD_DIR = os.path.abspath(os.environ.get("UPLOAD_DIR", os.path.join(PROJECT_ROOT, "uploads")))
DATA_DIR = os.path.abspath(os.environ.get("DATA_DIR", os.path.join(PROJECT_ROOT, "data")))
OUTPUT_DIR = os.path.abspath(os.environ.get("OUTPUT_DIR", os.path.join(PROJECT_ROOT, "output")))
FRONTEND_DIR = os.path.abspath(os.path.join(PROJECT_ROOT, "frontend"))

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(FRONTEND_DIR, exist_ok=True)

# Upload limit & security settings
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "50"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{8}$")

runner = PipelineRunner()


def _sanitize_filename(filename: str) -> str:
    """Strips directory components and unsafe characters from uploaded filenames."""
    base = os.path.basename(filename or "dataset.csv")
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip("._")
    if not cleaned:
        cleaned = "dataset.csv"
    return cleaned


def _resolve_safe_path(base_dir: str, filename: str) -> str:
    """Resolves a filename inside base_dir, rejecting path traversal attempts."""
    if not filename or filename != os.path.basename(filename) or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid file identifier.")
    base_real = os.path.realpath(base_dir)
    target_real = os.path.realpath(os.path.join(base_real, filename))
    if os.path.commonpath([base_real, target_real]) != base_real:
        raise HTTPException(status_code=400, detail="Invalid file path.")
    return target_real


def _validate_job_id(job_id: str) -> None:
    if not JOB_ID_PATTERN.match(job_id or ""):
        raise HTTPException(status_code=400, detail="Invalid job identifier.")


def _parse_cors_origins() -> tuple:
    raw = os.environ.get("CORS_ORIGINS", "*").strip()
    if not raw or raw == "*":
        return ["*"], False
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    if not origins:
        return ["*"], False
    return origins, True


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"CAFRE starting — UPLOAD_DIR={UPLOAD_DIR}, OUTPUT_DIR={OUTPUT_DIR}, DATA_DIR={DATA_DIR}")
    logger.info(f"Ollama config: {get_ollama_status()}")
    if os.environ.get("PRELOAD_MODELS", "false").strip().lower() in ("1", "true", "yes"):
        logger.info("PRELOAD_MODELS=true — warming up ContextDetector embedding model...")
        try:
            runner.preload_models()
            logger.info("Embedding model warm-up complete.")
        except Exception as exc:
            logger.warning(f"Model warm-up failed (will retry lazily on first job): {exc}")
    yield


app = FastAPI(
    title="CAFRE API",
    description="Context-Aware Fairness Reasoning Engine REST API",
    version="1.0.0",
    lifespan=lifespan,
)

# Configure CORS from environment variable (never pair allow_origins=["*"] with allow_credentials=True)
cors_origins, cors_allow_credentials = _parse_cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=cors_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


class PipelineRunRequest(BaseModel):
    dataset_source: str  # "sample" or "upload"
    dataset_id: str      # filename or upload ID
    target_column: Optional[str] = None
    domain_override: Optional[str] = None


@app.get("/api/health")
async def health_check():
    """Health check endpoint confirming API status and system readiness."""
    sample_count = 0
    if os.path.isdir(DATA_DIR):
        sample_count = sum(
            1 for f in os.listdir(DATA_DIR)
            if f.lower().endswith((".csv", ".xlsx", ".xls"))
        )
    return {
        "status": "healthy",
        "service": "CAFRE (Context-Aware Fairness Reasoning Engine)",
        "version": "1.0.0",
        "sample_datasets_available": sample_count,
        "context_detector_mode": os.environ.get("CONTEXT_DETECTOR_MODE", "embedding").strip().lower(),
        "ollama": get_ollama_status(),
    }


@app.get("/api/datasets")
async def list_datasets():
    """Lists all available benchmark sample datasets in data/."""
    datasets = []
    if os.path.isdir(DATA_DIR):
        for f in sorted(os.listdir(DATA_DIR)):
            lower_f = f.lower()
            if lower_f.endswith(".csv") or lower_f.endswith(".xlsx") or lower_f.endswith(".xls"):
                file_path = os.path.join(DATA_DIR, f)
                try:
                    if lower_f.endswith(".xlsx") or lower_f.endswith(".xls"):
                        full_df = pd.read_excel(file_path)
                    else:
                        full_df = pd.read_csv(file_path)
                    size_bytes = os.path.getsize(file_path)
                    datasets.append({
                        "id": f,
                        "name": f,
                        "size_bytes": size_bytes,
                        "size_formatted": f"{size_bytes / 1024:.1f} KB" if size_bytes < 1024 * 1024 else f"{size_bytes / (1024 * 1024):.2f} MB",
                        "rows": len(full_df),
                        "columns_count": len(full_df.columns),
                        "columns": [str(c) for c in full_df.columns.tolist()]
                    })
                except Exception as e:
                    logger.warning(f"Could not read dataset {f}: {e}")
    return {"datasets": datasets}


@app.post("/api/upload")
async def upload_dataset(file: UploadFile = File(...)):
    """Receives a CSV or Excel file upload, computes summary statistics, and provides an instant preview."""
    original_filename = _sanitize_filename(file.filename or "dataset.csv")
    lower_name = original_filename.lower()
    is_csv = lower_name.endswith(".csv")
    is_excel = lower_name.endswith(".xlsx") or lower_name.endswith(".xls")

    if not (is_csv or is_excel):
        raise HTTPException(status_code=400, detail="Only CSV (.csv) and Excel (.xlsx, .xls) files are supported.")

    file_id = f"{uuid.uuid4().hex[:8]}_{original_filename}"
    file_path = _resolve_safe_path(UPLOAD_DIR, file_id)
    csv_path = None

    try:
        # Read in chunks to enforce MAX_UPLOAD_BYTES without buffering unbounded data
        total_bytes = 0
        chunks = []
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"File exceeds maximum allowed size of {MAX_UPLOAD_MB} MB."
                )
            chunks.append(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")

        with open(file_path, "wb") as f:
            for chunk in chunks:
                f.write(chunk)

        # Parse CSV or Excel for preview
        if is_excel:
            df = pd.read_excel(file_path)
            csv_file_id = os.path.splitext(file_id)[0] + ".csv"
            csv_path = _resolve_safe_path(UPLOAD_DIR, csv_file_id)
            df.to_csv(csv_path, index=False)
        else:
            df = pd.read_csv(file_path)

        if df.empty or len(df.columns) == 0:
            raise HTTPException(status_code=400, detail="Dataset contains no rows or columns.")

        rows, cols = df.shape
        preview_rows = df.head(15).replace({pd.NA: None, float("nan"): None}).to_dict(orient="records")
        preview_rows = sanitize_for_json(preview_rows)

        column_details = []
        for col in df.columns:
            missing = int(df[col].isna().sum())
            missing_pct = round((missing / rows) * 100, 1) if rows > 0 else 0
            nunique = int(df[col].nunique())
            column_details.append({
                "name": str(col),
                "dtype": str(df[col].dtype),
                "unique_values": nunique,
                "missing_count": missing,
                "missing_percentage": missing_pct,
                "sample_values": [str(x) for x in df[col].dropna().unique()[:3]]
            })

        size_bytes = os.path.getsize(file_path)
        return {
            "status": "success",
            "file_id": file_id,
            "filename": original_filename,
            "size_bytes": size_bytes,
            "size_formatted": f"{size_bytes / 1024:.1f} KB" if size_bytes < 1024 * 1024 else f"{size_bytes / (1024 * 1024):.2f} MB",
            "rows": rows,
            "columns_count": cols,
            "columns": [str(c) for c in df.columns.tolist()],
            "column_details": column_details,
            "preview": preview_rows
        }
    except HTTPException:
        # Remove partial/invalid files on validation errors
        for p in (file_path, csv_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        raise
    except (ValueError, pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeDecodeError) as e:
        for p in (file_path, csv_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        logger.warning(f"Invalid dataset upload '{original_filename}': {e}")
        raise HTTPException(status_code=400, detail="Could not parse the uploaded file. Please verify it is a valid CSV or Excel dataset.")
    except Exception:
        for p in (file_path, csv_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        logger.exception("Upload processing error")
        raise HTTPException(status_code=500, detail="Failed to process uploaded dataset.")


@app.get("/api/dataset/preview")
async def get_dataset_preview(source: str = Query("sample"), dataset_id: str = Query(...)):
    """Returns detailed structure and row preview for any dataset (CSV or Excel)."""
    if source not in ("sample", "upload"):
        raise HTTPException(status_code=400, detail="Invalid dataset source. Must be 'sample' or 'upload'.")

    base_dir = UPLOAD_DIR if source == "upload" else DATA_DIR
    file_path = _resolve_safe_path(base_dir, dataset_id)

    if not os.path.isfile(file_path):
        alt_name = os.path.splitext(dataset_id)[0] + ".csv"
        alt_path = _resolve_safe_path(base_dir, alt_name)
        if os.path.isfile(alt_path):
            file_path = alt_path
        else:
            raise HTTPException(status_code=404, detail=f"Dataset '{dataset_id}' not found.")

    try:
        lower_p = file_path.lower()
        if lower_p.endswith(".xlsx") or lower_p.endswith(".xls"):
            df = pd.read_excel(file_path)
        else:
            df = pd.read_csv(file_path)

        rows, cols = df.shape
        preview_rows = df.head(15).replace({pd.NA: None, float("nan"): None}).to_dict(orient="records")
        preview_rows = sanitize_for_json(preview_rows)

        column_details = []
        for col in df.columns:
            missing = int(df[col].isna().sum())
            missing_pct = round((missing / rows) * 100, 1) if rows > 0 else 0
            nunique = int(df[col].nunique())
            column_details.append({
                "name": str(col),
                "dtype": str(df[col].dtype),
                "unique_values": nunique,
                "missing_count": missing,
                "missing_percentage": missing_pct,
                "sample_values": [str(x) for x in df[col].dropna().unique()[:3]]
            })

        size_bytes = os.path.getsize(file_path)
        return {
            "dataset_id": dataset_id,
            "filename": os.path.basename(file_path),
            "size_bytes": size_bytes,
            "size_formatted": f"{size_bytes / 1024:.1f} KB" if size_bytes < 1024 * 1024 else f"{size_bytes / (1024 * 1024):.2f} MB",
            "rows": rows,
            "columns_count": cols,
            "columns": [str(c) for c in df.columns.tolist()],
            "column_details": column_details,
            "preview": preview_rows
        }
    except Exception:
        logger.exception(f"Preview error for dataset '{dataset_id}'")
        raise HTTPException(status_code=500, detail="Failed to preview dataset.")


@app.post("/api/pipeline/run")
async def run_pipeline(req: PipelineRunRequest):
    """Triggers the full 11-step CAFRE pipeline on a selected dataset."""
    if req.dataset_source not in ("sample", "upload"):
        raise HTTPException(status_code=400, detail="Invalid dataset_source. Must be 'sample' or 'upload'.")

    base_dir = UPLOAD_DIR if req.dataset_source == "upload" else DATA_DIR
    file_path = _resolve_safe_path(base_dir, req.dataset_id)

    if not os.path.isfile(file_path):
        alt_name = os.path.splitext(req.dataset_id)[0] + ".csv"
        alt_path = _resolve_safe_path(base_dir, alt_name)
        if os.path.isfile(alt_path):
            file_path = alt_path
        else:
            raise HTTPException(status_code=404, detail=f"Dataset file '{req.dataset_id}' not found.")

    lower_path = file_path.lower()
    pipeline_file_path = file_path
    if lower_path.endswith(".xlsx") or lower_path.endswith(".xls"):
        csv_file_path = os.path.splitext(file_path)[0] + ".csv"
        if not os.path.isfile(csv_file_path):
            try:
                excel_df = pd.read_excel(file_path)
                excel_df.to_csv(csv_file_path, index=False)
            except Exception:
                logger.exception(f"Failed converting Excel dataset '{req.dataset_id}' to CSV")
                raise HTTPException(status_code=500, detail="Failed to prepare Excel dataset for analysis.")
        pipeline_file_path = csv_file_path

    job_id = runner.start_job(
        dataset_path=pipeline_file_path,
        dataset_name=os.path.basename(file_path),
        target_col=req.target_column,
        domain_override=req.domain_override
    )

    return {
        "job_id": job_id,
        "status": "running",
        "dataset_name": os.path.basename(file_path)
    }


@app.get("/api/pipeline/status/{job_id}")
async def get_pipeline_status(job_id: str):
    """Returns the live status, current step, logs, and progress percentage of a job."""
    _validate_job_id(job_id)
    job = runner.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    return job.to_dict()


@app.get("/api/pipeline/results/{job_id}")
async def get_pipeline_results(job_id: str):
    """Returns the full compiled CAFRE results, metrics, reasoning trace, and mitigations."""
    _validate_job_id(job_id)
    job = runner.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    if job.status == "failed":
        logger.error(f"Client requested failed job '{job_id}': {job.error}")
        raise HTTPException(status_code=500, detail="Pipeline execution failed. Check job logs for details.")
    if job.status != "completed" or job.results is None:
        return {
            "status": job.status,
            "percent": job.percent,
            "current_step_name": job.current_step_name,
            "message": "Job is still processing. Please continue polling."
        }
    return job.results


@app.get("/api/reports/{job_id}/download")
async def download_report(job_id: str, format: str = Query("markdown", pattern="^(markdown|json)$")):
    """Streams the generated markdown or JSON audit report file for direct browser download."""
    _validate_job_id(job_id)
    job = runner.get_job(job_id)
    if not job or not job.results:
        raise HTTPException(status_code=404, detail=f"Job or report for '{job_id}' not found.")

    reports = job.results.get("reports", {})
    if format == "json":
        file_path = reports.get("json_path")
        fallback_name = "cafre_fairness_report.json"
        filename = f"cafre_report_{job_id}.json"
        media_type = "application/json"
    else:
        file_path = reports.get("md_path")
        fallback_name = "cafre_fairness_report.md"
        filename = f"cafre_report_{job_id}.md"
        media_type = "text/markdown"

    # Resolve strictly inside OUTPUT_DIR to prevent arbitrary file read
    out_real = os.path.realpath(OUTPUT_DIR)
    candidate_paths = []
    if file_path:
        candidate_paths.append(os.path.realpath(file_path))
    candidate_paths.append(os.path.realpath(os.path.join(out_real, job_id, fallback_name)))

    resolved_path = None
    for cand in candidate_paths:
        if os.path.commonpath([out_real, cand]) == out_real and os.path.isfile(cand):
            resolved_path = cand
            break

    if not resolved_path:
        raise HTTPException(status_code=404, detail="Report file not found on server disk.")

    return FileResponse(
        path=resolved_path,
        filename=filename,
        media_type=media_type
    )


# Mount static frontend files (must remain last so /api/* routes take precedence)
if os.path.isdir(FRONTEND_DIR):
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("api.app:app", host="0.0.0.0", port=port, reload=False)
