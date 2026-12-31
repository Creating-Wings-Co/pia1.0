from fastapi import BackgroundTasks, FastAPI, HTTPException, Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel
from typing import List, Optional, Dict
import uuid
import hashlib
import logging
import json
import os
import re
import secrets
from datetime import datetime
import sys

from config import Config

try:
    Config.validate(for_chat_api=True)
except ValueError as e:
    sys.stderr.write(f"Configuration error: {e}\n")
    raise SystemExit(1)

Config.configure_logging()

from database import Database, EmailInUseError
from vector_store import VectorStore
from rag_system import RAGSystem
from web_search import WebSearchService
from risk import LLMExtractor, RiskSession, gemini_complete, Level
from language import understand
from voice import AUDIO_TYPES, MAX_AUDIO_BYTES, VoiceError, forget_reply, forget_transcript, speak, transcribe
from auth0_utils import get_current_user, get_verified_profile, delete_auth0_user

logger = logging.getLogger(__name__)

# Initialize FastAPI app
app = FastAPI(title="Women's Finance Chatbot", version="1.0.0")

# CORS middleware - Allow all origins for Amplify deployment
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, specify exact Amplify URL
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# Initialize services
db = Database(
    mongo_uri=Config.MONGODB_URI,
    db_name=Config.MONGODB_DB,
)

vector_store = VectorStore(
    db_path=Config.VECTOR_DB_PATH,
    embedding_model=Config.EMBEDDING_MODEL
)

rag_system = RAGSystem(
    api_key=Config.GOOGLE_GEMINI_API_KEY,
    vector_store=vector_store,
    model_name=Config.GEMINI_MODEL
)

web_search_service = WebSearchService()

# Deterministic DV/Safety Risk Assessment Extractor & per-user sessions
llm_complete = gemini_complete(
    api_key=Config.GOOGLE_GEMINI_API_KEY,
    model_name=Config.GEMINI_MODEL,
)
risk_extractor = LLMExtractor(llm_complete)
risk_sessions: Dict[str, RiskSession] = {}


def get_or_create_risk_session(user_id: str) -> RiskSession:
    if user_id not in risk_sessions:
        persisted = db.get_risk_state(user_id)
        if persisted:
            risk_sessions[user_id] = RiskSession.from_persisted(persisted, extractor=risk_extractor)
        else:
            risk_sessions[user_id] = RiskSession(extractor=risk_extractor)
    return risk_sessions[user_id]

class ChatRequest(BaseModel):
    user_id: str
    conversation_id: Optional[str] = None
    message: str
    spoken: bool = False  # true on a voice call: the reply is short and has no formatting


class ChatResponse(BaseModel):
    response: str
    conversation_id: str
    escalate: bool = False
    escalation_type: Optional[str] = None
    risk_assessment: Optional[Dict] = None


class Auth0UserInfo(BaseModel):
    sub: str  # Auth0 user ID
    name: str
    email: str
    income_range: Optional[str] = None
    employment_status: Optional[str] = None
    marital_status: Optional[str] = None
    education: Optional[str] = None
    location: Optional[str] = None
    acceptedTerms: bool = True
    is18OrOlder: bool = True


class UserResponse(BaseModel):
    user_id: str
    name: str
    email: str


def build_user_metadata(db_user: Optional[Dict]) -> Optional[Dict]:
    if not db_user:
        return None
    return {
        "income_range": db_user.get("householdIncomeRange"),
        "marital_status": db_user.get("maritalStatus"),
        "employment_status": db_user.get("employmentStatus"),
        "education": db_user.get("educationLevel"),
        "location": db_user.get("location"),
    }


# Dependency to get current user from token
async def get_user_from_token(authorization: Optional[str] = Header(None)):
    """Dependency to extract and verify Auth0 token"""
    if not authorization:
        raise HTTPException(
            status_code=401,
            detail="Authorization header required",
        )
    return get_current_user(authorization)

# Guest ids are random values minted by POST /api/user/anonymous. A guest has no
# Auth0 account, so the id itself is the guest's credential. Every other id
# belongs to a signed-in user and needs that user's token.
GUEST_ID_PREFIX = "anonymous_"
_GUEST_ID_RE = re.compile(r"anonymous_(?:[0-9a-f]{12}|[0-9a-f]{32})")


def is_guest_id(user_id: str) -> bool:
    return bool(_GUEST_ID_RE.fullmatch(user_id or ""))


def load_user_or_404(user_id: str) -> Dict:
    db_user = db.get_user(user_id)
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


def require_user_access(
    user_id: str,
    authorization: Optional[str] = Header(None),
) -> Dict:
    """Dependency for /{user_id} routes: only that user (or that guest) may proceed."""
    if not is_guest_id(user_id):
        token_user = get_current_user(authorization)
        if token_user.get("sub") != user_id:
            raise HTTPException(status_code=403, detail="Access denied")
    return load_user_or_404(user_id)


def resolve_chat_user(user_id: Optional[str], authorization: Optional[str]) -> Dict:
    """The user a chat message belongs to: the token's user, or a guest without a token."""
    if not authorization and is_guest_id(user_id):
        return load_user_or_404(user_id)
    return load_user_or_404(get_current_user(authorization).get("sub"))


# API Endpoints
@app.get("/")
async def root():
    """Serve the chat UI with runtime config injected from environment."""
    html_path = os.path.join(os.path.dirname(__file__), "static", "index.html")
    with open(html_path, "r", encoding="utf-8") as f:
        html = f.read()

    config_script = (
        "<script>window.__PIA_CONFIG__="
        + json.dumps({
            "frontendUrl": Config.FRONTEND_URL,
            "authOptional": Config.skip_auth0_env_requirement(),
            "environment": Config.ENVIRONMENT,
            "voice": bool(Config.ELEVENLABS_API_KEY),
        })
        + ";</script>"
    )
    html = html.replace("</head>", f"{config_script}\n</head>")

    # Version these by content so browsers never pair a new server with old files
    for name in ("script.js", "voice.js", "phone-links.js", "styles.css"):
        with open(os.path.join(os.path.dirname(__file__), "static", name), "rb") as f:
            version = hashlib.sha256(f.read()).hexdigest()[:12]
        html = re.sub(rf"{re.escape(name)}\?v=\w+", f"{name}?v={version}", html)

    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )

# Mount static files AFTER the root route
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/health")
async def health_check():
    """Health check endpoint for ALB"""
    return {"status": "healthy", "service": "chatbot-api"}


@app.get("/api/config")
async def public_config():
    """Public runtime config for the chat UI (edit-profile link, auth redirects)."""
    return {
        "frontendUrl": Config.FRONTEND_URL,
        "authOptional": Config.skip_auth0_env_requirement(),
        "environment": Config.ENVIRONMENT,
        "voice": bool(Config.ELEVENLABS_API_KEY),
    }


@app.post("/api/auth/callback")
def auth_callback(user_info: Auth0UserInfo, authorization: Optional[str] = Header(None)):
    """
    Create or update the signed-in user's profile and return their user_id.

    Identity (sub and email) comes from Auth0, never from the request body.
    """
    auth0_sub = get_current_user(authorization).get("sub")
    if not auth0_sub:
        raise HTTPException(status_code=401, detail="Invalid token")

    existing = db.get_user_by_auth0_sub(auth0_sub)
    if existing:
        email, email_verified = existing["email"], False
    else:
        profile = get_verified_profile(authorization, auth0_sub)
        email, email_verified = profile["email"], profile["email_verified"]

    if not Config.is_production():
        logger.info("Auth callback (POST): user upsert for auth0_sub=%s", auth0_sub)
    try:
        user_id = db.create_or_update_user_from_auth0(
            auth0_sub=auth0_sub,
            name=user_info.name,
            email=email,
            income_range=user_info.income_range,
            employment_status=user_info.employment_status,
            marital_status=user_info.marital_status,
            education=user_info.education,
            location=user_info.location,
            accepted_terms=user_info.acceptedTerms,
            is_18_or_older=user_info.is18OrOlder,
            email_verified=email_verified,
        )
    except EmailInUseError:
        raise HTTPException(
            status_code=409,
            detail="This email could not be used. Verify your email address, then sign in again.",
        )

    if not user_id:
        logger.error(
            "Auth callback (POST): database upsert failed for auth0_sub=%s",
            auth0_sub,
        )
        raise HTTPException(
            status_code=500,
            detail=(
                "Failed to save profile to database. "
                "Often caused by a duplicate email, MongoDB connection, or Atlas collection validation. "
                "Check EC2 server logs for details."
            ),
        )

    user = db.get_user(user_id)
    if not user:
        logger.error("Auth callback (POST): user missing after upsert auth0_sub=%s", user_id)
        raise HTTPException(status_code=500, detail="User saved but could not be loaded")

    if not Config.is_production():
        logger.info("User retrieved auth0_sub=%s", user_id)

    return UserResponse(
        user_id=user_id,
        name=user.get("fullName") or "",
        email=user["email"],
    )

@app.get("/api/user/me")
async def get_current_user_info(user: Dict = Depends(get_user_from_token)):
    auth0_sub = user.get("sub")
    if not auth0_sub:
        raise HTTPException(status_code=400, detail="Invalid user token")

    # Retrieve user from database using Auth0 sub
    db_user = db.get_user_by_auth0_sub(auth0_sub)

    # If user doesn't exist in database, create a new user record
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    return {
        "user_id": db_user["auth0_sub"],
        "name": db_user["fullName"],
        "email": db_user["email"],
        "location": db_user.get("location"),
        "education": db_user.get("educationLevel"),
        "employment_status": db_user.get("employmentStatus"),
        "income_range": db_user.get("householdIncomeRange"),
        "marital_status": db_user.get("maritalStatus"),
    }


@app.delete("/api/user/me")
async def delete_current_user(user: Dict = Depends(get_user_from_token)):
    """Permanently delete the authenticated user's account and conversation data"""
    auth0_sub = user.get("sub")
    if not auth0_sub:
        raise HTTPException(status_code=400, detail="Invalid user token")

    if not db.get_user_by_auth0_sub(auth0_sub):
        raise HTTPException(status_code=404, detail="User not found")

    try:
        db.delete_user(auth0_sub)
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to delete account")
    risk_sessions.pop(auth0_sub, None)

    # Remove the Auth0 (Google-linked) identity too, if Management API credentials are set
    auth0_deleted = delete_auth0_user(auth0_sub)

    return {
        "message": "Account deleted",
        "auth0_deleted": auth0_deleted,
    }


@app.get("/api/user/{user_id}")
async def get_user_by_id(db_user: Dict = Depends(require_user_access)):
    """Get the caller's own user info (for chatbot display)"""
    return {
        "user_id": db_user['auth0_sub'],
        "name": db_user.get('fullName') or "",
        "email": db_user['email'],
    }


@app.post("/api/user/anonymous")
async def create_anonymous_user():
    """Create an anonymous user for direct backend access"""
    # Create anonymous user with default values
    anonymous_sub = f"{GUEST_ID_PREFIX}{secrets.token_hex(16)}"
    user_id = db.create_or_update_user_from_auth0(
        auth0_sub=anonymous_sub,
        name="Guest User",
        email=f"guest_{uuid.uuid4().hex[:8]}@anonymous.local",
        income_range=None,
        employment_status=None,
        marital_status=None,
        education=None,
        location="Unknown, Unknown",
        accepted_terms=True,
        is_18_or_older=True,
    )
    
    if not user_id:
        raise HTTPException(status_code=500, detail="Failed to create anonymous user")
    
    user = db.get_user(user_id)
    return UserResponse(
        user_id=user_id,
        name=user.get('fullName') or "",
        email=user['email'],
    )


@app.post("/api/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    authorization: Optional[str] = Header(None)
):
    """Handle chat messages for the signed-in user or a guest"""
    db_user = resolve_chat_user(request.user_id, authorization)
    user_id = db_user["auth0_sub"]
    
    conversation_id = request.conversation_id or str(uuid.uuid4())
    
    # Get conversation history
    conversation_history = db.get_conversation(user_id, conversation_id) or []
    
    # Get user metadata for personalized responses
    user_metadata = build_user_metadata(db_user)
    
    # Add user message to history
    user_message = {
        "role": "user",
        "content": request.message,
        "timestamp": datetime.utcnow()
    }
    conversation_history.append(user_message)

    # Safety checks and search run on English, whatever language the message is in
    understood = understand(request.message, llm_complete)

    # Run deterministic risk engine on user message
    risk_session = get_or_create_risk_session(user_id)
    risk_turn = risk_session.process_message(understood.english)
    db.store_risk_state(user_id, risk_session.to_persisted())
    risk_payload = risk_session.to_payload(risk_turn)
    
    # Generate response using RAG with user metadata + deterministic risk assessment
    rag_response = rag_system.generate_response(
        query=understood.english,
        conversation_history=conversation_history,
        user_metadata=user_metadata,
        risk_payload=risk_payload,
        language=understood.language,
        spoken=request.spoken,
    )
    
    # If web search is needed
    if rag_response.get("requires_web_search") and not Config.DISABLE_CONSOLE_LOGS:
        logger.info("Performing web search for additional information")
        search_results = web_search_service.search(understood.english)
        if search_results:
            formatted_results = web_search_service.format_search_results(search_results)
            rag_response = rag_system.generate_response(
                query=understood.english,
                conversation_history=conversation_history,
                use_web_search=True,
                web_search_results=formatted_results,
                user_metadata=user_metadata,
                risk_payload=risk_payload,
                language=understood.language,
                spoken=request.spoken,
            )
    
    # Handle escalation (combine keyword detection + deterministic risk level)
    risk_escalate = risk_payload.get("immediate_danger") or risk_payload.get("level") in ("HIGH", "CRITICAL")
    escalate_flag = rag_response.get("escalate", False) or risk_escalate
    escalation_type = rag_response.get("escalation_type")
    if risk_payload.get("immediate_danger"):
        escalation_type = "DANGER"
    elif risk_escalate and not escalation_type:
        escalation_type = "ABUSE"

    if escalate_flag:
        logger.warning("Escalation flagged: type=%s", escalation_type or "SENSITIVE")
    
    # Add assistant response to history
    assistant_message = {
        "role": "assistant",
        "content": rag_response["response"],
        "timestamp": datetime.utcnow()
    }
    conversation_history.append(assistant_message)
    
    # Store updated conversation
    db.store_conversation(user_id, conversation_id, conversation_history)
    
    return ChatResponse(
        response=rag_response["response"],
        conversation_id=conversation_id,
        escalate=escalate_flag,
        escalation_type=escalation_type,
        risk_assessment=risk_payload,
    )


async def generate_streaming_response(user_id: str, conversation_id: str, message: str, spoken: bool = False):
    """Generator function for streaming responses"""
    # Get conversation history
    conversation_history = db.get_conversation(user_id, conversation_id) or []
    
    # Get user metadata for personalized responses
    db_user = db.get_user(user_id)
    user_metadata = build_user_metadata(db_user)
    
    # Add user message to history
    user_message = {
        "role": "user",
        "content": message,
        "timestamp": datetime.utcnow()
    }
    conversation_history.append(user_message)
    
    # Safety checks and search run on English, whatever language the message is in
    understood = understand(message, llm_complete)

    # Check for sensitive content early
    is_sensitive, sensitivity_type = rag_system.detect_sensitive_content(understood.english)

    # Run deterministic risk engine and immediately stream updated risk payload to the top UI bar
    risk_session = get_or_create_risk_session(user_id)
    risk_turn = risk_session.process_message(understood.english)
    db.store_risk_state(user_id, risk_session.to_persisted())
    risk_payload = risk_session.to_payload(risk_turn)
    yield f"data: {json.dumps({'risk_assessment': risk_payload, 'done': False})}\n\n"
    
    full_response = ""
    escalation_detected = False
    stream_error = False

    # Generate streaming response with user metadata + risk assessment
    try:
        for chunk in rag_system.generate_response_stream(
            query=understood.english,
            conversation_history=conversation_history,
            user_metadata=user_metadata,
            risk_payload=risk_payload,
            language=understood.language,
            spoken=spoken,
        ):
            full_response += chunk
            yield f"data: {json.dumps({'chunk': chunk, 'done': False})}\n\n"
        risk_escalate = risk_payload.get("immediate_danger") or risk_payload.get("level") in ("HIGH", "CRITICAL")
        escalation_detected = is_sensitive or risk_escalate
        if risk_payload.get("immediate_danger"):
            sensitivity_type = "DANGER"
        elif risk_escalate and not sensitivity_type:
            sensitivity_type = "ABUSE"
    except Exception as e:
        logger.error("Error in streaming response: %s", type(e).__name__)
        stream_error = True
        full_response = (
            "I apologize, but I encountered an error. Please try again."
        )

    # Persist before any further yields so we don't skip save if the client stops
    # reading after an error event (previously yield-in-exit suspended here).
    assistant_message = {
        "role": "assistant",
        "content": full_response,
        "timestamp": datetime.utcnow()
    }
    conversation_history.append(assistant_message)
    db.store_conversation(user_id, conversation_id, conversation_history)

    if stream_error:
        yield f"data: {json.dumps({'chunk': full_response, 'done': False, 'error': True})}\n\n"

    yield f"data: {json.dumps({'done': True, 'conversation_id': conversation_id, 'escalate': escalation_detected, 'escalation_type': sensitivity_type if escalation_detected else None, 'risk_assessment': risk_payload})}\n\n"


@app.post("/api/chat/stream")
async def chat_stream(
    request: ChatRequest,
    authorization: Optional[str] = Header(None)
):
    """Handle streaming chat for the signed-in user or a guest"""
    user_id = resolve_chat_user(request.user_id, authorization)["auth0_sub"]
    
    conversation_id = request.conversation_id or str(uuid.uuid4())
    
    return StreamingResponse(
        generate_streaming_response(user_id, conversation_id, request.message, request.spoken),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


def require_voice() -> None:
    if not Config.ELEVENLABS_API_KEY:
        raise HTTPException(status_code=404, detail="Voice is turned off")


@app.post("/api/voice/transcribe")
async def transcribe_voice(
    request: Request,
    background: BackgroundTasks,
    x_pia_user: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Turn a recording (the raw request body) into text. Saves nothing and does not message Pia."""
    require_voice()
    await run_in_threadpool(resolve_chat_user, x_pia_user, authorization)

    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in AUDIO_TYPES:
        raise HTTPException(status_code=415, detail="Unsupported recording type")

    # Read by hand: a form upload would spool larger recordings to disk
    audio = bytearray()
    async for chunk in request.stream():
        audio += chunk
        if len(audio) > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="Recording is too long")
    if not audio:
        raise HTTPException(status_code=400, detail="Recording is empty")

    try:
        text, transcript_id = await run_in_threadpool(transcribe, bytes(audio), content_type)
    except VoiceError as e:
        logger.error("Voice transcription failed: %s", e)
        raise HTTPException(status_code=502, detail="Could not transcribe the recording")
    background.add_task(forget_transcript, transcript_id)
    return {"text": text}


@app.post("/api/voice/reply")
def speak_last_reply(
    background: BackgroundTasks,
    x_pia_user: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """
    Pia's latest reply to this person, as MP3. It takes no text, so it can't be
    used to make Pia's voice say anything Pia didn't.
    """
    require_voice()
    user_id = resolve_chat_user(x_pia_user, authorization)["auth0_sub"]
    history = db.get_conversation(user_id, "default") or []
    reply = next((m["content"] for m in reversed(history) if m["role"] == "assistant"), "")
    if not reply.strip():
        raise HTTPException(status_code=404, detail="There is no reply to read out")
    try:
        audio, request_id = speak(reply)
    except VoiceError as e:
        logger.error("Reading a reply out failed: %s", e)
        raise HTTPException(status_code=502, detail="Could not read the reply out")
    background.add_task(forget_reply, request_id)
    return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"}, background=background)


@app.get("/api/conversation/{user_id}/{conversation_id}")
async def get_conversation(user_id: str, conversation_id: str, _: Dict = Depends(require_user_access)):
    """Get conversation history"""
    conversation = db.get_conversation(user_id, conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"conversation": conversation}


@app.delete("/api/conversation/{user_id}/{conversation_id}")
async def delete_conversation(user_id: str, conversation_id: str, _: Dict = Depends(require_user_access)):
    """Delete a conversation"""
    db.clear_conversation(user_id, conversation_id)
    risk_sessions.pop(user_id, None)
    return {"message": "Conversation deleted"}


@app.get("/api/risk/{user_id}")
async def get_user_risk_status(user_id: str, _: Dict = Depends(require_user_access)):
    """Get current deterministic risk assessment state for a user"""
    session = get_or_create_risk_session(user_id)
    return session.to_payload()


@app.post("/api/risk/{user_id}/reset")
async def reset_user_risk_status(user_id: str, _: Dict = Depends(require_user_access)):
    """Reset the deterministic risk assessment state for a user"""
    risk_sessions[user_id] = RiskSession(extractor=risk_extractor)
    db.store_risk_state(user_id, risk_sessions[user_id].to_persisted())
    return risk_sessions[user_id].to_payload()


@app.get("/api/conversation/{user_id}")
async def get_latest_user_conversation(user_id: str, _: Dict = Depends(require_user_access)):
    """Get conversation history for a user to restore chat memory on page load"""
    conversation = db.get_conversation(user_id, "default") or []
    return {"conversation": conversation}


@app.get("/api/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "environment": Config.ENVIRONMENT,
        "auth0_configured": Config.auth0_is_configured(),
        "auth0_required_at_startup": not Config.skip_auth0_env_requirement(),
        "database": "connected",
        "vector_store": "ready",
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
