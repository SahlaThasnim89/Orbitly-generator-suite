import json
import os
import re
import shutil
import uuid
import subprocess
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import agent_routes
import agent_store
import auth_routes
import make_audio
import tts_service
from auth_routes import get_current_user

load_dotenv()

app = FastAPI(title="Orbitly Generator API")

# Persistent database (SQLite in DATA_DIR or PostgreSQL via DATABASE_URL)
agent_store.init_db()

# CORS stays disabled unless explicit origins are configured (comma-separated).
_cors_origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "Content-Disposition",
        "X-TTS-Provider",
        "X-TTS-Voice",
        "X-Audio-Speakers",
        "X-Audio-Lines",
        "X-Audio-Duration-Sec",
    ],
)

@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "microphone=(self), camera=(), geolocation=()"
    )
    return response


@app.get("/healthz")
def healthz():
    try:
        agent_store.count_users()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {"status": "ok"}


# Define the main project directory
HERE = os.path.dirname(os.path.abspath(__file__))

# Ensure a temp directory exists for processing
os.makedirs(os.path.join(HERE, "temp_uploads"), exist_ok=True)

@app.post("/generate/{doc_type}")
async def generate_document(
    doc_type: str,
    file: UploadFile = File(...),
    voice_map: str | None = Form(None),
    user: dict = Depends(get_current_user),
):
    job_id = str(uuid.uuid4())
    job_dir = os.path.join(HERE, "temp_uploads", job_id)
    os.makedirs(job_dir, exist_ok=True)
    
    # Save uploaded file
    input_path = os.path.join(job_dir, file.filename)
    with open(input_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    script_name = ""
    output_filename = ""
    
    try:
        if doc_type == "audio":
            with open(input_path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            mapping = {}
            if voice_map:
                try:
                    mapping = json.loads(voice_map)
                except json.JSONDecodeError as exc:
                    raise HTTPException(
                        status_code=400, detail="voice_map must be valid JSON."
                    ) from exc
                if not isinstance(mapping, dict):
                    raise HTTPException(
                        status_code=400,
                        detail="voice_map must be a JSON object of speaker -> voice id.",
                    )
            try:
                result = await make_audio.generate_audio_from_transcript(
                    text, voice_map=mapping
                )
            except make_audio.TranscriptError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            base = os.path.splitext(os.path.basename(file.filename or "transcript"))[0]
            safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", base) or "transcript"
            extension = "wav" if result["media_type"] == "audio/wav" else "mp3"
            headers = {
                "Content-Disposition": f'attachment; filename="{safe_base}_audio.{extension}"',
                "X-Audio-Speakers": str(len(result["speakers"])),
                "X-Audio-Lines": str(result["lines"]),
            }
            if result["duration_sec"] is not None:
                headers["X-Audio-Duration-Sec"] = f"{result['duration_sec']:.1f}"
            return Response(
                content=result["audio"],
                media_type=result["media_type"],
                headers=headers,
            )

        if doc_type == "pdf":
            script_name = "make_cases.py"
            cmd = ["python", os.path.join(HERE, script_name)]
            process = subprocess.run(cmd, capture_output=True, text=True, cwd=HERE)
            output_filename = "orbitly_case_studies.pdf"
            
        elif doc_type == "pptx":
            script_name = "make_deck.py"
            cmd = ["python", os.path.join(HERE, script_name)]
            process = subprocess.run(cmd, capture_output=True, text=True, cwd=HERE)
            output_filename = "orbitly_sales_deck_meridian.pptx"
            
        elif doc_type == "docx":
            script_name = "make_specs.py"
            cmd = ["python", os.path.join(HERE, script_name)]
            process = subprocess.run(cmd, capture_output=True, text=True, cwd=HERE)
            output_filename = "orbitly_product_specs.docx"
            
        else:
            raise HTTPException(status_code=400, detail="Invalid document type")

        # Check for script errors
        if process.returncode != 0:
            print(f"Error stdout: {process.stdout}")
            print(f"Error stderr: {process.stderr}")
            raise HTTPException(status_code=500, detail=f"Script failed: {process.stderr}")

        # The scripts save generated files in the assets directory
        assets_dir = os.path.join(HERE, "assets")
        output_path = os.path.join(assets_dir, output_filename)
        
        if not os.path.exists(output_path):
            # Fallback: search for the generated file type in the assets dir
            for f in os.listdir(assets_dir):
                if f.endswith(('.wav', '.pdf', '.pptx', '.docx')) and not f.startswith("temp_"):
                    output_path = os.path.join(assets_dir, f)
                    output_filename = f
                    break

        if not os.path.exists(output_path):
             raise HTTPException(status_code=500, detail="Generated file not found on server.")

        # Send the file back to the user
        return FileResponse(output_path, filename=output_filename)

    except HTTPException:
        raise
    except Exception as e:
        # Clean up temp folder if needed, but leave generated files for download
        raise HTTPException(status_code=500, detail=str(e))

class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=tts_service.MAX_CHARS)
    voice: str | None = None
    provider: str = "auto"
    rate: str | None = None


@app.get("/tts/voices")
def list_tts_voices(user: dict = Depends(get_current_user)):
    return {
        "providers": tts_service.available_providers(),
        "voices": tts_service.voice_catalog(),
    }


@app.post("/tts")
async def synthesize_speech(
    request: TTSRequest, user: dict = Depends(get_current_user)
):
    try:
        result = await tts_service.synthesize(
            request.text,
            voice=request.voice,
            provider=request.provider,
            rate=request.rate,
        )
    except tts_service.TTSError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    extension = "mp3" if result.media_type == "audio/mpeg" else "wav"
    filename = f"tts_{uuid.uuid4().hex[:8]}.{extension}"
    return Response(
        content=result.data,
        media_type=result.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-TTS-Provider": result.provider,
            "X-TTS-Voice": result.voice,
        },
    )


@app.get("/api/privacy")
def privacy_info():
    return {
        "version": agent_store.PRIVACY_VERSION,
        "retention_days": agent_store.retention_days(),
        "notice_url": "/privacy.html",
    }


# Authentication (register / login / logout / me / account deletion)
app.include_router(auth_routes.router)

# Voice Agent Studio API (companies, FDE onboarding, test calls)
app.include_router(agent_routes.router)

# Serve the frontend
app.mount("/", StaticFiles(directory=".", html=True), name="static")