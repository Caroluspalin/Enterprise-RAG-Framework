"""
api.py

FastAPI backend that exposes the RAG pipeline over HTTP.

All public endpoints are versioned under /api/v1/ via an APIRouter.
This allows breaking changes to be introduced in a future /api/v2/ prefix
without disrupting existing integrations.

Endpoints (v1):
  POST   /api/v1/chat                      — streaming chat via SSE
  POST   /api/v1/upload                    — upload PDF + incremental ingest
  GET    /api/v1/documents                 — list filenames in the vector store
  DELETE /api/v1/documents/{filename}      — remove embeddings for a file
  POST   /api/v1/chat/sessions             — create a new chat session
  GET    /api/v1/chat/sessions             — list sessions for a user
  GET    /api/v1/chat/sessions/{id}        — get messages for a session
  DELETE /api/v1/chat/sessions/{id}        — delete a session
  POST   /api/v1/auth/login                — verify credentials
  POST   /api/v1/auth/register             — create account (admin)
  GET    /api/v1/analytics                 — aggregated chat stats (admin)
  GET    /api/v1/admin/users               — list users (admin)
  DELETE /api/v1/admin/users/{id}          — delete user (admin)
  POST   /api/v1/admin/users/{id}/change-password
  POST   /api/v1/admin/api-keys            — create API key (admin)
  GET    /api/v1/admin/api-keys            — list API keys (admin)
  DELETE /api/v1/admin/api-keys/{id}       — revoke API key (admin)
  GET    /api/v1/admin/audit-logs          — audit log (admin)
  GET    /api/v1/health                    — health check
  POST   /api/v1/webhooks/stripe           — Stripe webhook receiver
"""

import asyncio
import hashlib
import hmac
import json
import os
import shutil
from pathlib import Path
from typing import AsyncIterator, Literal

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from pydantic import BaseModel, Field

load_dotenv()

from db import (
    add_message,
    auto_title_from_question,
    change_password,
    create_api_key,
    create_crawled_url,
    create_session,
    create_user,
    delete_crawled_url,
    delete_session,
    delete_user,
    get_analytics,
    get_crawled_url,
    get_messages,
    get_session,
    get_sessions,
    get_user_by_username,
    init_db,
    list_api_keys,
    list_crawled_urls,
    list_users,
    revoke_api_key,
    update_session_title,
    verify_user,
)

# Default tenant for requests that don't carry an organisation context
# (users and API keys that are not assigned to an organisation).
DEFAULT_TENANT = "default"
from audit import get_audit_logs, log_event
from billing import UsageLimitExceeded, check_and_track_usage
from chain import SYSTEM_PROMPT, load_llm
from limiter import rate_limiter
from logger import get_logger
from retriever import get_retriever
from rbac import Identity, require_role, require_user, secrets_match
from safe_fetch import check_public_url
from security import SecurityHeadersMiddleware
from vectorstore import get_vector_store

log = get_logger("api")

DOCS_PATH = Path(os.getenv("DOCS_PATH", "./docs"))

# CORS — read allowed origins from env, fall back to localhost for development.
_allowed_origins_raw = os.getenv("ALLOWED_ORIGINS", "")
ALLOWED_ORIGINS: list[str] = (
    [o.strip() for o in _allowed_origins_raw.split(",") if o.strip()]
    if _allowed_origins_raw
    else ["http://localhost:3000", "http://127.0.0.1:3000"]
)

# Server-to-server secret for admin endpoints.  Next.js sends this in the
# Authorization header when calling /api/admin/* routes.  Without it, no
# one can access admin functionality even if they hit the backend directly.
INTERNAL_ADMIN_SECRET = os.getenv("INTERNAL_ADMIN_SECRET", "")

# Stripe webhook signing secret — used to validate that webhook events
# genuinely originate from Stripe and have not been tampered with.
# Leave empty in development; events are passed through unvalidated.
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------


from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Initialise the database (tables + first admin seed) at startup."""
    init_db()
    yield


app = FastAPI(title="B2B RAG API", version="1.0.0", lifespan=lifespan)

# CORS — origins are read from the ALLOWED_ORIGINS env var (comma-separated).
# In development the default includes localhost:3000.
log.info("CORS allowed origins: %s", ALLOWED_ORIGINS)
if "*" in ALLOWED_ORIGINS:
    log.warning(
        "ALLOWED_ORIGINS contains '*' — this disables CORS protection. "
        "Never use wildcard origins in production."
    )
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    # Explicitly list X-Widget-Key so CORS preflight accepts it from any origin.
    allow_headers=["*"],
    expose_headers=["X-Widget-Key", "X-RateLimit-Limit", "X-RateLimit-Remaining"],
)

# Security headers (X-Content-Type-Options, X-Frame-Options, CSP, HSTS).
# Must be added AFTER CORSMiddleware so both layers run on every response.
app.add_middleware(SecurityHeadersMiddleware)

# ---------------------------------------------------------------------------
# Versioned API router — all endpoints live under /api/v1/.
# Using an APIRouter lets us add /api/v2/ in the future without touching
# existing route functions and without breaking existing integrations.
# ---------------------------------------------------------------------------

v1_router = APIRouter(prefix="/api/v1")


# ---------------------------------------------------------------------------
# Lazy-initialised singletons — ChromaDB and LLM clients are expensive to spin
# up on every request, so we create them once and reuse.
# ---------------------------------------------------------------------------

_llm = None
_prompt = None


def _build_prompt() -> ChatPromptTemplate:
    return ChatPromptTemplate.from_messages([
        ("system", SYSTEM_PROMPT),
        # MessagesPlaceholder injects the conversation history as-is so the LLM
        # can interpret follow-up questions without a separate condensation step.
        MessagesPlaceholder(variable_name="chat_history"),
        ("human", "{question}"),
    ])


def _get_components(tenant_id: str = DEFAULT_TENANT):
    """Return (retriever, llm, prompt), building LLM/prompt on first call.

    The retriever is created fresh for each tenant_id to ensure data isolation.
    LLM and prompt are tenant-agnostic and can be shared.
    """
    global _llm, _prompt
    if _llm is None:
        log.info("Initialising LLM and prompt (first request)")
        _llm = load_llm()
        _prompt = _build_prompt()
    # Always build a tenant-scoped retriever — never cache across tenants.
    retriever = get_retriever(tenant_id=tenant_id)
    return retriever, _llm, _prompt


def _invalidate_components():
    """Drop cached LLM/prompt so they are rebuilt on next request."""
    global _llm, _prompt
    _llm = None
    _prompt = None


# ---------------------------------------------------------------------------
# Tenant resolution — determines which organisation a request belongs to
# ---------------------------------------------------------------------------

def _resolve_tenant_id(identity: Identity) -> str:
    """Return the caller's organisation, or DEFAULT_TENANT if they have none."""
    return identity.organization_id or DEFAULT_TENANT


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

# Upper bounds on what one request can send to the LLM.  The widget key is
# public, so the size of a request must not be the caller's decision.
MAX_QUESTION_CHARS = 4_000
MAX_HISTORY_MESSAGES = 20
MAX_MESSAGE_CHARS = 20_000


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=MAX_MESSAGE_CHARS)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    history: list[ChatMessage] = []
    session_id: str | None = Field(
        default=None,
        description="Optional session ID. When provided, the question and answer "
        "are persisted to the database under this session.",
    )


# ---------------------------------------------------------------------------
# Streaming SSE generator
# ---------------------------------------------------------------------------

async def _stream_sse(
    question: str,
    history: list[ChatMessage],
    session_id: str | None = None,
    user_id: str = "anonymous",
    tenant_id: str = DEFAULT_TENANT,
) -> AsyncIterator[str]:
    """Yield Server-Sent Event strings for each token, then sources, then done.

    Retrieval runs first (synchronously in a thread, because ChromaDB is sync).
    The retrieved context is then injected directly into the prompt so the LLM
    generation step can stream without waiting for a second async retrieval call.

    tenant_id scopes retrieval to the caller's organisation so that documents
    belonging to other tenants are never surfaced.

    When session_id is provided, the user question and the completed assistant
    answer are persisted to the SQLite database.  If session_id is given but
    does not exist yet, a new session is created automatically.
    """
    retriever, llm, prompt = _get_components(tenant_id=tenant_id)

    # -- Persist the user message and auto-create session if needed -----------
    if session_id:
        session = await asyncio.to_thread(get_session, session_id)
        if not session:
            # The widget picks its own session ID, so the row is created here
            # with that ID instead of a generated one.
            session = await asyncio.to_thread(
                _ensure_session, session_id, user_id, question
            )

        await asyncio.to_thread(add_message, session_id, "user", question)

        # Auto-title: if this is the first question in the session, derive
        # a title from the question text.
        if session and session["title"] == "New chat":
            title = auto_title_from_question(question)
            await asyncio.to_thread(update_session_title, session_id, title)

    # -- Retrieval -----------------------------------------------------------
    source_docs = await asyncio.to_thread(retriever.invoke, question)
    context = "\n\n".join(doc.page_content for doc in source_docs)

    # Convert the client-supplied history to LangChain message objects.
    lc_history = []
    for msg in history[-MAX_HISTORY_MESSAGES:]:
        if msg.role == "user":
            lc_history.append(HumanMessage(content=msg.content))
        else:
            lc_history.append(AIMessage(content=msg.content))

    # -- Stream the answer token by token ------------------------------------
    chain = prompt | llm | StrOutputParser()
    full_answer: list[str] = []

    async for token in chain.astream({
        "context": context,
        "question": question,
        "chat_history": lc_history,
    }):
        if token:
            full_answer.append(token)
            yield f"data: {json.dumps({'type': 'token', 'content': token})}\n\n"

    # -- Source citations ----------------------------------------------------
    seen: set[tuple] = set()
    sources = []
    for doc in source_docs:
        filename = doc.metadata.get("source_file", "unknown")
        page = doc.metadata.get("page", "?")
        key = (filename, page)
        if key not in seen:
            seen.add(key)
            sources.append({"filename": filename, "page": page})

    yield f"data: {json.dumps({'type': 'sources', 'sources': sources})}\n\n"

    # -- Persist the assistant message ---------------------------------------
    if session_id:
        await asyncio.to_thread(
            add_message, session_id, "assistant", "".join(full_answer), sources or None
        )

    yield f"data: {json.dumps({'type': 'done'})}\n\n"


def _ensure_session(session_id: str, user_id: str, question: str) -> dict:
    """Create a session row with an explicit ID (used when the caller provides one).

    This is a workaround because create_session() generates its own UUID.
    We insert directly so the frontend-supplied session_id is honoured.
    """
    import sqlite3 as _sqlite3
    from datetime import datetime, timezone
    from db import _connect

    now = datetime.now(timezone.utc).isoformat()
    title = auto_title_from_question(question)
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO sessions (id, user_id, title, created_at) VALUES (?, ?, ?, ?)",
                (session_id, user_id, title, now),
            )
    except _sqlite3.IntegrityError:
        # Session already exists (race condition) — that's fine.
        pass
    return {"id": session_id, "user_id": user_id, "title": title, "created_at": now}


# ---------------------------------------------------------------------------
# Tier-aware rate limiting helper
# ---------------------------------------------------------------------------

# One widget key is shared by every visitor of a site.  Each visitor gets the
# normal per-minute limit, and this caps what the key can use in total.
WIDGET_KEY_LIMIT_PER_MINUTE = int(os.getenv("WIDGET_KEY_LIMIT_PER_MINUTE", "60"))

# How many reverse proxies sit in front of this server.  With 0, the
# X-Forwarded-For header is ignored, because anyone can send it.
TRUSTED_PROXY_COUNT = int(os.getenv("TRUSTED_PROXY_COUNT", "0"))


def _client_ip(request: Request) -> str:
    """Return the caller's IP address.

    Each proxy appends the address it received the request from, so with N
    trusted proxies the Nth entry from the end is the last one that was not
    written by the caller.
    """
    if TRUSTED_PROXY_COUNT > 0:
        header = request.headers.get("X-Forwarded-For", "")
        hops = [hop.strip() for hop in header.split(",") if hop.strip()]
        if len(hops) >= TRUSTED_PROXY_COUNT:
            return hops[-TRUSTED_PROXY_COUNT]
    return request.client.host if request.client else "unknown"


def _limit_chat(request: Request, identity: Identity) -> dict[str, str]:
    """Apply the chat rate limit to a verified caller.

    The key comes from the identity and the IP, never from the request body:
    a caller who could choose the key could reset the limit at will.
    """
    if identity.kind == "user":
        tier = "ADMIN" if identity.role == "admin" else identity.tier
        return _apply_rate_limit(f"user:{identity.id}", tier)
    headers = _apply_rate_limit(f"key:{identity.id}:{_client_ip(request)}", identity.tier)
    _apply_rate_limit(f"key:{identity.id}", "WIDGET_KEY", WIDGET_KEY_LIMIT_PER_MINUTE)
    return headers


def _apply_rate_limit(
    key: str, tier: str, max_requests: int | None = None,
) -> dict[str, str]:
    """Check the rate limiter and raise HTTP 429 if exceeded.

    Returns a dict of rate-limit headers to include in the response.
    """
    allowed, limit, remaining = rate_limiter.check(key, tier, max_requests=max_requests)
    headers = {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(remaining),
    }
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. Please try again later.",
            headers=headers,
        )
    return headers


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@v1_router.post("/chat")
async def chat(
    request: Request,
    req: ChatRequest,
    identity: Identity = Depends(require_role(["owner", "admin", "member"])),
):
    # Rate limit first, so that refused requests do not use up the quota.
    rl_headers = _limit_chat(request, identity)

    # Writing into someone else's conversation looks the same as writing into
    # one that does not exist.
    if req.session_id:
        session = await asyncio.to_thread(get_session, req.session_id)
        if session and session["user_id"] != identity.owner_id:
            raise HTTPException(status_code=404, detail="Session not found.")

    # The tenant decides which documents the retriever can see.
    tenant_id = _resolve_tenant_id(identity)

    # Billing gate — block the request before any LLM or retriever work
    # if the organisation has exhausted its monthly quota.
    try:
        await asyncio.to_thread(
            check_and_track_usage, tenant_id, "/api/v1/chat",
        )
    except UsageLimitExceeded as exc:
        raise HTTPException(
            status_code=402,
            detail=f"Monthly API call limit reached for your plan ('{exc.plan}'). "
            f"Limit: {exc.limit}, used: {exc.current}. Please upgrade.",
        )

    log.info(
        "Chat | question=%r history_len=%d session_id=%s tenant=%s",
        req.question, len(req.history), req.session_id, tenant_id,
    )
    return StreamingResponse(
        _stream_sse(
            req.question, req.history, req.session_id, identity.owner_id, tenant_id,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **rl_headers,
        },
    )


def _safe_pdf_name(name: str) -> str:
    """Return name if it is a plain PDF filename, otherwise raise HTTP 400.

    The name becomes part of a path on disk, so it must not be able to point
    outside DOCS_PATH ("../../etc/x.pdf") or to a hidden file.
    """
    if not name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are accepted.")
    if name.startswith(".") or any(c in "/\\" or not c.isprintable() for c in name):
        raise HTTPException(status_code=400, detail="Invalid filename.")
    return name


@v1_router.post("/upload")
async def upload(
    request: Request,
    file: UploadFile = File(...),
    identity: Identity = Depends(require_role(["owner", "admin"])),
):
    """Save an uploaded PDF to DOCS_PATH and ingest it into ChromaDB.

    The document is tagged with the uploader's organization so it is only
    visible to users in the same tenant.
    """
    tenant_id = _resolve_tenant_id(identity)

    # Billing gate — reject upload before writing to disk if quota exhausted.
    try:
        await asyncio.to_thread(
            check_and_track_usage, tenant_id, "/api/v1/upload",
        )
    except UsageLimitExceeded as exc:
        raise HTTPException(
            status_code=402,
            detail=f"Monthly API call limit reached for your plan ('{exc.plan}'). "
            f"Limit: {exc.limit}, used: {exc.current}. Please upgrade.",
        )

    _apply_rate_limit(f"upload:{identity.owner_id}", "FREE_USER")

    filename = _safe_pdf_name(file.filename or "")

    DOCS_PATH.mkdir(parents=True, exist_ok=True)
    dest = DOCS_PATH / filename

    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)

    size_kb = round(dest.stat().st_size / 1024, 1)
    log.info("PDF received: %s (%.1f KB) tenant=%s", filename, size_kb, tenant_id)

    # Ingestion is CPU/IO-bound — run it in a thread so we don't block the loop.
    try:
        await asyncio.to_thread(_ingest_pdf, dest, tenant_id)
    except Exception as exc:
        log.exception("Ingestion failed for %s", filename)
        raise HTTPException(status_code=500, detail=f"Ingestion failed: {exc}") from exc

    # No need to invalidate components — retrievers are created per-tenant
    # on each request, so new documents are picked up automatically.

    ip = _client_ip(request)
    org_id = tenant_id if tenant_id != DEFAULT_TENANT else None
    await asyncio.to_thread(
        log_event, None, "DOC_UPLOADED", ip,
        {"filename": filename, "size_kb": size_kb, "tenant_id": tenant_id},
        organization_id=org_id,
    )

    return {"message": f"'{filename}' ingested successfully."}


def _ingest_pdf(pdf_path: Path, tenant_id: str = DEFAULT_TENANT) -> None:
    """Ingest a single PDF into the vector store (called from a thread pool).

    Reuses load_and_split() and compute_file_hash() from ingest.py to keep
    chunking behaviour identical between the CLI and the web upload path.
    tenant_id is stamped on every chunk so retrieval is tenant-scoped.
    """
    from ingest import compute_file_hash, load_and_split
    from langchain_openai import OpenAIEmbeddings

    store = get_vector_store()
    embeddings_model = OpenAIEmbeddings(model="text-embedding-3-small")

    file_hash = compute_file_hash(pdf_path)

    # Skip re-ingestion if the file content has not changed within this tenant.
    existing_hashes = {m.get("file_hash") for m in store.get_all_metadata(tenant_id=tenant_id)}
    if file_hash in existing_hashes:
        log.info("Skipping unchanged file: %s (tenant=%s)", pdf_path.name, tenant_id)
        return

    chunks = load_and_split(pdf_path)
    if not chunks:
        log.warning("No extractable text in %s", pdf_path.name)
        return

    ids = [f"{file_hash}_{i}" for i in range(len(chunks))]
    documents = [c.page_content for c in chunks]
    metadatas = [
        {**c.metadata, "file_hash": file_hash, "page": c.metadata.get("page", 0) + 1}
        for c in chunks
    ]
    vectors = embeddings_model.embed_documents(documents)

    store.add_documents(
        ids=ids, documents=documents, metadatas=metadatas,
        embeddings=vectors, tenant_id=tenant_id,
    )
    log.info("Ingested %s | chunks=%d tenant=%s", pdf_path.name, len(chunks), tenant_id)


@v1_router.get("/documents")
async def list_documents(
    identity: Identity = Depends(require_role(["owner", "admin", "member", "viewer"])),
):
    """Return unique filenames currently in the vector store for the caller's tenant.

    Reading from the vector store (not just DOCS_PATH) ensures the list
    accurately reflects what the RAG pipeline can actually retrieve from.
    Only documents belonging to the caller's organisation are returned.
    """
    tenant_id = _resolve_tenant_id(identity)

    def _query_store():
        try:
            store = get_vector_store()
            metadatas = store.get_all_metadata(tenant_id=tenant_id)
        except Exception:
            return []

        seen: dict[str, bool] = {}
        for meta in metadatas:
            name = meta.get("source_file")
            if name:
                seen[name] = True

        documents = []
        for name in seen:
            disk_path = DOCS_PATH / name
            size_kb = round(disk_path.stat().st_size / 1024, 1) if disk_path.exists() else None
            documents.append({"name": name, "size_kb": size_kb})

        return documents

    documents = await asyncio.to_thread(_query_store)
    return {"documents": documents}


@v1_router.delete("/documents/{filename}")
async def delete_document(
    request: Request,
    filename: str,
    identity: Identity = Depends(require_role(["owner", "admin"])),
):
    """Remove all vector store embeddings for filename within the caller's tenant.

    Only deletes chunks that belong to the caller's organisation — other
    tenants' data with the same filename is never touched.
    """
    tenant_id = _resolve_tenant_id(identity)

    def _delete_from_store():
        try:
            store = get_vector_store()
        except Exception:
            raise HTTPException(status_code=404, detail="No documents have been ingested yet.")

        deleted = store.delete_by_metadata("source_file", filename, tenant_id=tenant_id)

        if deleted == 0:
            raise HTTPException(
                status_code=404,
                detail=f"'{filename}' was not found in the vector store.",
            )

        log.info("Deleted %d chunks for '%s' (tenant=%s)", deleted, filename, tenant_id)
        return deleted

    chunks_deleted = await asyncio.to_thread(_delete_from_store)

    # Also remove the physical file so it cannot be re-ingested accidentally.
    disk_path = DOCS_PATH / filename
    if disk_path.parent == DOCS_PATH and disk_path.is_file():
        disk_path.unlink()
        log.info("Deleted file from disk: %s", disk_path)

    ip = _client_ip(request)
    org_id = tenant_id if tenant_id != DEFAULT_TENANT else None
    await asyncio.to_thread(
        log_event, None, "DOC_DELETED", ip,
        {"filename": filename, "chunks_removed": chunks_deleted, "tenant_id": tenant_id},
        organization_id=org_id,
    )

    return {
        "message": f"'{filename}' deleted successfully.",
        "chunks_removed": chunks_deleted,
    }


# ---------------------------------------------------------------------------
# URL crawling endpoints
# ---------------------------------------------------------------------------

class CrawlRequest(BaseModel):
    url: str = Field(..., description="The starting URL to crawl.")
    max_depth: int = Field(default=3, ge=0, le=5, description="Maximum link depth from the start URL.")
    max_pages: int = Field(default=50, ge=1, le=200, description="Maximum number of pages to crawl.")


@v1_router.post("/crawl")
async def crawl_url(
    request: Request,
    req: CrawlRequest,
    identity: Identity = Depends(require_role(["owner", "admin"])),
):
    """Crawl a website, extract text, and index it into the vector store.

    The crawl runs synchronously in a thread pool worker.  The response
    is returned only after the crawl completes (or fails).  For very large
    sites, the caller should set max_pages to a reasonable limit.
    """
    try:
        await asyncio.to_thread(check_public_url, req.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    tenant_id = _resolve_tenant_id(identity)

    # Billing gate.
    try:
        await asyncio.to_thread(
            check_and_track_usage, tenant_id, "/api/v1/crawl",
        )
    except UsageLimitExceeded as exc:
        raise HTTPException(
            status_code=402,
            detail=f"Monthly API call limit reached for your plan ('{exc.plan}'). "
            f"Limit: {exc.limit}, used: {exc.current}. Please upgrade.",
        )

    # Crawling is expensive, so it has its own limit.
    _apply_rate_limit(f"crawl:{identity.owner_id}", "FREE_USER")

    # Create a DB record to track the crawl status.
    record = await asyncio.to_thread(create_crawled_url, req.url, tenant_id)

    log.info(
        "Crawl started | url=%s depth=%d max_pages=%d tenant=%s",
        req.url, req.max_depth, req.max_pages, tenant_id,
    )

    from crawl import execute_crawl

    try:
        result = await asyncio.to_thread(
            execute_crawl,
            record["id"], req.url, tenant_id,
            max_depth=req.max_depth, max_pages=req.max_pages,
        )
    except Exception as exc:
        log.exception("Crawl failed for %s", req.url)
        raise HTTPException(
            status_code=500,
            detail=f"Crawl failed: {exc}",
        ) from exc

    ip = _client_ip(request)
    org_id = tenant_id if tenant_id != DEFAULT_TENANT else None
    await asyncio.to_thread(
        log_event, None, "URL_CRAWLED", ip,
        {
            "url": req.url, "tenant_id": tenant_id,
            "pages_crawled": result["pages_crawled"],
            "chunks_indexed": result["chunks_indexed"],
        },
        organization_id=org_id,
    )

    return {
        "message": f"Crawl complete for '{req.url}'.",
        "crawl_id": record["id"],
        **result,
    }


@v1_router.get("/crawled-urls")
async def list_crawled(
    identity: Identity = Depends(require_role(["owner", "admin", "member", "viewer"])),
):
    """Return all crawled URL records for the caller's tenant."""
    tenant_id = _resolve_tenant_id(identity)
    records = await asyncio.to_thread(list_crawled_urls, tenant_id)
    return {"crawled_urls": records}


@v1_router.delete("/crawled-urls/{crawl_id}")
async def delete_crawled(
    request: Request,
    crawl_id: str,
    identity: Identity = Depends(require_role(["owner", "admin"])),
):
    """Delete a crawled URL record and its indexed chunks from the vector store."""
    tenant_id = _resolve_tenant_id(identity)

    record = await asyncio.to_thread(get_crawled_url, crawl_id)
    if not record:
        raise HTTPException(status_code=404, detail="Crawled URL record not found.")

    # Tenant isolation: only allow deleting records that belong to the caller's org.
    if record["tenant_id"] != tenant_id:
        raise HTTPException(status_code=404, detail="Crawled URL record not found.")

    # Remove indexed chunks from the vector store.
    def _delete_chunks():
        try:
            store = get_vector_store()
            return store.delete_by_metadata(
                "crawl_record_id", crawl_id, tenant_id=tenant_id,
            )
        except Exception:
            return 0

    chunks_removed = await asyncio.to_thread(_delete_chunks)
    await asyncio.to_thread(delete_crawled_url, crawl_id)

    ip = _client_ip(request)
    org_id = tenant_id if tenant_id != DEFAULT_TENANT else None
    await asyncio.to_thread(
        log_event, None, "URL_CRAWL_DELETED", ip,
        {"crawl_id": crawl_id, "url": record["url"], "chunks_removed": chunks_removed},
        organization_id=org_id,
    )

    log.info("Crawl deleted | id=%s url=%s chunks=%d", crawl_id, record["url"], chunks_removed)
    return {
        "message": f"Crawled URL '{record['url']}' deleted.",
        "chunks_removed": chunks_removed,
    }


# ---------------------------------------------------------------------------
# Chat session / history endpoints
# ---------------------------------------------------------------------------

class CreateSessionRequest(BaseModel):
    title: str = Field(default="New chat", max_length=200)


async def _get_own_session(session_id: str, identity: Identity) -> dict:
    """Return the session if it belongs to the caller, otherwise raise 404.

    The answer is the same for a missing session and for someone else's, so
    the endpoint does not reveal which IDs exist.
    """
    session = await asyncio.to_thread(get_session, session_id)
    if not session or session["user_id"] != identity.owner_id:
        raise HTTPException(status_code=404, detail="Session not found.")
    return session


@v1_router.post("/chat/sessions")
async def create_chat_session(
    req: CreateSessionRequest, identity: Identity = Depends(require_user),
):
    """Create a new chat session for the caller and return it."""
    session = await asyncio.to_thread(create_session, identity.owner_id, req.title)
    log.info("Session created | id=%s user=%s", session["id"], identity.id)
    return session


@v1_router.get("/chat/sessions")
async def list_chat_sessions(identity: Identity = Depends(require_user)):
    """Return the caller's sessions, most recent first."""
    sessions = await asyncio.to_thread(get_sessions, identity.owner_id)
    return {"sessions": sessions}


@v1_router.get("/chat/sessions/{session_id}")
async def get_chat_session(
    session_id: str, identity: Identity = Depends(require_user),
):
    """Return a session's metadata and all its messages."""
    session = await _get_own_session(session_id, identity)
    messages = await asyncio.to_thread(get_messages, session_id)
    return {"session": session, "messages": messages}


@v1_router.delete("/chat/sessions/{session_id}")
async def delete_chat_session(
    session_id: str, identity: Identity = Depends(require_user),
):
    """Delete a session and all its messages."""
    await _get_own_session(session_id, identity)
    await asyncio.to_thread(delete_session, session_id)
    log.info("Session deleted | id=%s", session_id)
    return {"message": "Session deleted."}


# ---------------------------------------------------------------------------
# Authentication endpoints
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    username: str
    password: str


MIN_PASSWORD_LENGTH = 8


class RegisterRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=MIN_PASSWORD_LENGTH)
    name: str = Field(min_length=1, max_length=100)
    role: Literal["owner", "admin", "member", "viewer"] = "member"


# Login attempts are rate-limited much more aggressively than chat:
# 5 attempts per 5 minutes per IP to mitigate brute-force attacks.
_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_WINDOW_SECONDS = 300


@v1_router.post("/auth/login")
async def login(request: Request, req: LoginRequest):
    """Verify credentials and return user info (without password hash).

    The actual session/token management lives in NextAuth on the frontend;
    this endpoint just validates username + bcrypt hash in SQLite.
    """
    ip = _client_ip(request)

    # Tight rate limit on login attempts to slow down brute-force attacks.
    login_key = f"login:{ip}"
    allowed, limit, remaining = rate_limiter.check(
        login_key, "LOGIN",
        max_requests=_LOGIN_MAX_ATTEMPTS,
        window=_LOGIN_WINDOW_SECONDS,
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts. Please try again later.",
            headers={
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": "0",
            },
        )

    user = await asyncio.to_thread(verify_user, req.username, req.password)
    if not user:
        await asyncio.to_thread(
            log_event, None, "LOGIN_FAILED", ip,
            {"username": req.username},
        )
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    await asyncio.to_thread(
        log_event, user["id"], "LOGIN_SUCCESS", ip,
        {"username": user["username"]},
        organization_id=user.get("organization_id"),
    )
    log.info("Login successful | user=%s role=%s", user["username"], user["role"])
    return user


@v1_router.post("/auth/register")
async def register(request: Request, req: RegisterRequest):
    """Create a new user account with a bcrypt-hashed password (admin only).

    Admin only because the caller chooses the role of the new account.
    """
    _require_admin(request)
    existing = await asyncio.to_thread(get_user_by_username, req.username)
    if existing:
        raise HTTPException(status_code=409, detail="Username already taken.")
    user = await asyncio.to_thread(create_user, req.username, req.password, req.name, req.role)
    ip = _client_ip(request)
    await asyncio.to_thread(
        log_event, user["id"], "USER_CREATED", ip,
        {"username": user["username"], "role": user["role"]},
        organization_id=user.get("organization_id"),
    )
    log.info("User registered | user=%s role=%s", user["username"], user["role"])
    return user


# ---------------------------------------------------------------------------
# Analytics endpoint
# ---------------------------------------------------------------------------

@v1_router.get("/analytics")
async def analytics(request: Request, days: int = 30):
    """Return aggregated chat analytics for the admin dashboard (admin only).

    The response includes users' recent questions, so it is not public.
    """
    _require_admin(request)
    data = await asyncio.to_thread(get_analytics, days)
    return data


# ---------------------------------------------------------------------------
# Admin authentication — server-to-server via INTERNAL_ADMIN_SECRET.
#
# Next.js calls these endpoints from server-side API routes (not from the
# browser).  The shared secret proves the request came from our own frontend,
# not from an attacker hitting the backend directly.
# ---------------------------------------------------------------------------

def _require_admin(request: Request) -> None:
    """Validate the Authorization: Bearer <secret> header on admin routes.

    Raises 401 if INTERNAL_ADMIN_SECRET is not configured (misconfiguration
    safeguard) or if the provided token does not match.
    """
    if not INTERNAL_ADMIN_SECRET:
        raise HTTPException(
            status_code=500,
            detail="INTERNAL_ADMIN_SECRET is not configured on the server.",
        )
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing admin authorization.")
    token = auth_header[7:]
    if not secrets_match(token, INTERNAL_ADMIN_SECRET):
        raise HTTPException(status_code=401, detail="Invalid admin authorization.")


# ---------------------------------------------------------------------------
# Admin — User management
# ---------------------------------------------------------------------------

@v1_router.get("/admin/users")
async def admin_list_users(request: Request):
    """List all registered users (admin only)."""
    _require_admin(request)
    users = await asyncio.to_thread(list_users)
    return {"users": users}


@v1_router.delete("/admin/users/{user_id}")
async def admin_delete_user(request: Request, user_id: str):
    """Delete a user and all their API keys (admin only)."""
    _require_admin(request)
    deleted = await asyncio.to_thread(delete_user, user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="User not found.")
    ip = _client_ip(request)
    await asyncio.to_thread(
        log_event, None, "USER_DELETED", ip,
        {"target_user_id": user_id},
    )
    log.info("Admin deleted user | id=%s", user_id)
    return {"message": "User deleted."}


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


@v1_router.post("/admin/users/{user_id}/change-password")
async def admin_change_password(request: Request, user_id: str, req: ChangePasswordRequest):
    """Change a user's password (admin only, requires old password)."""
    _require_admin(request)
    if len(req.new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters.",
        )
    success = await asyncio.to_thread(change_password, user_id, req.old_password, req.new_password)
    if not success:
        raise HTTPException(status_code=400, detail="Incorrect current password.")
    ip = _client_ip(request)
    await asyncio.to_thread(
        log_event, user_id, "PASSWORD_CHANGED", ip, None,
    )
    log.info("Password changed | user_id=%s", user_id)
    return {"message": "Password changed."}


# ---------------------------------------------------------------------------
# Admin — API key management
# ---------------------------------------------------------------------------

class CreateApiKeyRequest(BaseModel):
    user_id: str
    label: str


@v1_router.post("/admin/api-keys")
async def admin_create_api_key(request: Request, req: CreateApiKeyRequest):
    """Generate a new API key for a user (admin only).

    The raw key is returned ONCE in this response.  It cannot be retrieved
    again later — only the prefix is stored for display purposes.
    """
    _require_admin(request)
    result = await asyncio.to_thread(create_api_key, req.user_id, req.label)
    ip = _client_ip(request)
    await asyncio.to_thread(
        log_event, req.user_id, "API_KEY_CREATED", ip,
        {"label": req.label, "prefix": result["prefix"]},
    )
    log.info("API key created | user_id=%s label=%s prefix=%s", req.user_id, req.label, result["prefix"])
    return result


@v1_router.get("/admin/api-keys")
async def admin_list_api_keys(request: Request, user_id: str):
    """List all API keys for a user (admin only).  No secrets returned."""
    _require_admin(request)
    keys = await asyncio.to_thread(list_api_keys, user_id)
    return {"api_keys": keys}


@v1_router.delete("/admin/api-keys/{key_id}")
async def admin_revoke_api_key(request: Request, key_id: str):
    """Revoke (deactivate) an API key (admin only)."""
    _require_admin(request)
    revoked = await asyncio.to_thread(revoke_api_key, key_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="API key not found or already revoked.")
    ip = _client_ip(request)
    await asyncio.to_thread(
        log_event, None, "API_KEY_REVOKED", ip,
        {"key_id": key_id},
    )
    log.info("API key revoked | key_id=%s", key_id)
    return {"message": "API key revoked."}


# ---------------------------------------------------------------------------
# Admin — Audit log
# ---------------------------------------------------------------------------

@v1_router.get("/admin/audit-logs")
async def admin_get_audit_logs(request: Request, limit: int = 100):
    """Return the most recent audit log entries (admin only)."""
    _require_admin(request)
    logs = await asyncio.to_thread(get_audit_logs, limit)
    return {"audit_logs": logs}


@v1_router.get("/health")
async def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------

@v1_router.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    """Validate a Stripe webhook event and return HTTP 200.

    Stripe signs every webhook request with HMAC-SHA256 using the
    STRIPE_WEBHOOK_SECRET.  The Stripe-Signature header format is:

        t=<unix_timestamp>,v1=<hex_digest>[,v0=<legacy_digest>]

    We recompute the expected signature and compare using a constant-time
    function to prevent timing attacks.

    Full event processing (subscription changes, payment confirmations) will
    be wired in a future phase.  For now we only verify and acknowledge.
    """
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    if not STRIPE_WEBHOOK_SECRET:
        log.warning(
            "STRIPE_WEBHOOK_SECRET not configured — skipping signature validation"
        )
        return {"received": True}

    # Parse t= and v1= values from the comma-delimited header.
    sig_parts: dict[str, str] = {}
    for part in sig_header.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            sig_parts[k.strip()] = v.strip()

    timestamp = sig_parts.get("t", "")
    v1_sig = sig_parts.get("v1", "")

    if not timestamp or not v1_sig:
        raise HTTPException(
            status_code=400,
            detail="Missing or malformed Stripe-Signature header.",
        )

    # Stripe signs the raw payload bytes as UTF-8.
    try:
        payload_str = payload.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Non-UTF-8 webhook payload.")

    signed_payload = f"{timestamp}.{payload_str}"
    expected = hmac.new(
        STRIPE_WEBHOOK_SECRET.encode("utf-8"),
        signed_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, v1_sig):
        log.warning("Stripe webhook signature mismatch — possible spoofed request")
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")

    log.info("Stripe webhook received and validated (t=%s)", timestamp)
    return {"received": True}


# ---------------------------------------------------------------------------
# Mount the versioned router on the app — must come after all route definitions.
# ---------------------------------------------------------------------------

app.include_router(v1_router)
