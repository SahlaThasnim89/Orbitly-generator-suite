"""API routes for the Voice Agent Studio (companies, FDE onboarding, test calls, logs)."""

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

import agent_store
import fde_agent
import llm_service
import tts_service
import voice_agent

router = APIRouter(prefix="/api")


class CompanyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    industry: str | None = Field(default="", max_length=120)


class CompanyUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    industry: str | None = Field(default=None, max_length=120)
    config: dict | None = None


class FDEChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)


class AgentChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    session_id: str | None = None


class AgentResetRequest(BaseModel):
    session_id: str


def _company_or_404(company_id):
    company = agent_store.get_company(company_id)
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
    return company


@router.get("/status")
def get_status():
    status = llm_service.status()
    status["tts"] = {"providers": tts_service.available_providers()}
    return status


@router.get("/companies")
def get_companies():
    return agent_store.list_companies()


@router.post("/companies", status_code=201)
def post_company(payload: CompanyCreate):
    try:
        return agent_store.create_company(payload.name, payload.industry or "")
    except agent_store.ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/companies/{company_id}")
def get_company(company_id: str):
    return _company_or_404(company_id)


@router.put("/companies/{company_id}")
def put_company(company_id: str, payload: CompanyUpdate):
    _company_or_404(company_id)
    try:
        updated = agent_store.update_company(
            company_id,
            name=payload.name,
            industry=payload.industry,
            config=payload.config,
        )
    except agent_store.ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Company not found.")
    return updated


@router.delete("/companies/{company_id}")
def remove_company(company_id: str):
    _company_or_404(company_id)
    agent_store.delete_company(company_id)
    return {"deleted": True}


@router.get("/companies/{company_id}/fde/messages")
def get_fde_messages(company_id: str):
    _company_or_404(company_id)
    return agent_store.list_fde_messages(company_id, limit=100)


@router.delete("/companies/{company_id}/fde/messages")
def delete_fde_messages(company_id: str):
    _company_or_404(company_id)
    agent_store.clear_fde_messages(company_id)
    return {"cleared": True}


@router.post("/companies/{company_id}/fde/chat")
async def post_fde_chat(company_id: str, payload: FDEChatRequest):
    _company_or_404(company_id)
    try:
        return await fde_agent.run_fde_turn(company_id, payload.message)
    except llm_service.AgentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/companies/{company_id}/agent/chat")
async def post_agent_chat(company_id: str, payload: AgentChatRequest):
    _company_or_404(company_id)
    try:
        return await voice_agent.run_turn(
            company_id,
            session_id=payload.session_id,
            user_text=payload.message,
            channel="text",
        )
    except llm_service.AgentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/companies/{company_id}/agent/voice")
async def post_agent_voice(
    company_id: str,
    audio: UploadFile = File(...),
    session_id: str | None = Form(None),
):
    _company_or_404(company_id)
    data = await audio.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty audio upload.")
    try:
        return await voice_agent.run_voice_turn(
            company_id,
            session_id=session_id or None,
            audio_bytes=data,
            filename=audio.filename or "audio.webm",
        )
    except llm_service.AgentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/companies/{company_id}/agent/reset")
def post_agent_reset(company_id: str, payload: AgentResetRequest):
    _company_or_404(company_id)
    return {"reset": voice_agent.reset_session(payload.session_id)}


@router.get("/companies/{company_id}/calls")
def get_calls(company_id: str):
    _company_or_404(company_id)
    return agent_store.list_calls(company_id)


@router.get("/calls/{call_id}")
def get_call(call_id: str):
    call = agent_store.get_call(call_id)
    if not call:
        raise HTTPException(status_code=404, detail="Call not found.")
    return call
