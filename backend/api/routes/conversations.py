"""Conversation endpoints — /api/conversations/*, /api/upload."""

from fastapi import APIRouter, HTTPException, UploadFile, File, Depends
from fastapi.responses import StreamingResponse, FileResponse, Response
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import List, Dict, Any, Optional, Tuple
import base64
import binascii
import uuid
import json
import asyncio
import time
import logging

import anyio

from ... import attachments as attachment_store
from ... import storage
from ... import config
from ...run_routes import managed_run, scrub_stored_errors, validate_models
from ...usage import get_provider_usage
from ...council import (
    run_full_council, generate_conversation_title,
    stage1_collect_responses_streaming,
    stage2_collect_rankings, stage3_synthesize_final,
    calculate_aggregate_rankings, reset_token_stats, get_token_stats,
    begin_stage1_prompt,
)
from ...file_parser import parse_file, get_supported_extensions, is_image_file, PdfParseBusy, PdfParseLimit
from ..deps import get_current_user, _ownership_username
from .models import _get_models_cache_lock, _models_cache

logger = logging.getLogger(__name__)

router = APIRouter(tags=["conversations"])
STAGE1_HEARTBEAT_INTERVAL = 15
MIB = 1024 * 1024
MAX_FILE_UPLOAD_SIZE = 10 * MIB
MAX_IMAGE_UPLOAD_SIZE = 20 * MIB
MAX_TOTAL_ATTACHMENT_SIZE = 20 * MIB
MAX_TEXT_ATTACHMENT_LENGTH = 5_000_000
# The supported image data-URI prefixes are short, but leave a small bounded
# allowance so validation can report the decoded-byte limit consistently.
MAX_ATTACHMENT_CONTENT_LENGTH = 128 + 4 * ((MAX_IMAGE_UPLOAD_SIZE + 2) // 3)



async def _next_stage1_item(stage1_stream):
    return await stage1_stream.__anext__()


def _kept_prompt(record):
    """Metadata field for the stored message only: responses and SSE events never carry it."""
    return {"stage1_prompt": record} if record else {}


class CreateConversationRequest(BaseModel):
    """Request to create a new conversation."""
    models: Optional[List[str]] = Field(default=None, max_length=20)  # Council models (max 20)
    chairman: Optional[str] = Field(default=None, max_length=100)  # Chairman/judge model
    username: Optional[str] = Field(default=None, max_length=50)  # User who created the conversation
    execution_mode: Optional[str] = Field(default=None, pattern="^(chat_only|chat_ranking|full)$")
    router_type: Optional[str] = Field(default=None, pattern="^(openrouter|trustedrouter|ollama)$")
    system_prompt: Optional[str] = Field(default=None, max_length=10_000)  # Custom per-conversation system prompt


    @field_validator('models')
    @classmethod
    def validate_model_selection(cls, value):
        return validate_models(value)


class FileAttachment(BaseModel):
    """File attachment with parsed content."""
    filename: str = Field(max_length=255, pattern=r'^[^/\\<>:"|?*\x00-\x1f]+$')  # Safe filename
    file_type: str = Field(max_length=20, pattern="^(pdf|txt|text|md|mdx|image)$")  # 'pdf', 'txt', 'md', or 'image'
    content: str = Field(max_length=MAX_ATTACHMENT_CONTENT_LENGTH)
    mime_type: Optional[str] = Field(default=None, max_length=100)
    byte_size: Optional[int] = Field(default=None, ge=0, le=MAX_IMAGE_UPLOAD_SIZE)

    @model_validator(mode='after')
    def validate_content_size(self):
        """Validate image limits in raw bytes, not expanded base64 characters."""
        if self.file_type != 'image':
            if len(self.content) > MAX_TEXT_ATTACHMENT_LENGTH:
                raise ValueError(
                    f"Text attachment content exceeds limit ({MAX_TEXT_ATTACHMENT_LENGTH} characters)"
                )
            return self

        header, separator, encoded = self.content.partition(',')
        if not separator or not header.startswith('data:image/') or not header.endswith(';base64'):
            raise ValueError("Image content must be a base64 data URI")

        if header[5:].split(';')[0] not in attachment_store.IMAGE_MIME_TYPES:
            raise ValueError("Unsupported image MIME type")
        try:
            decoded_size = len(base64.b64decode(encoded, validate=True))
        except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
            raise ValueError("Image content contains invalid base64 data") from exc

        if decoded_size > MAX_IMAGE_UPLOAD_SIZE:
            raise ValueError("Image attachment exceeds limit (20MB)")
        if self.byte_size is not None and self.byte_size != decoded_size:
            raise ValueError("Image byte_size does not match decoded content")

        # Preserve a trustworthy raw size for aggregate validation and response
        # round-trips. The value is derived above rather than trusted from JSON.
        self.byte_size = decoded_size
        return self


class SendMessageRequest(BaseModel):
    """Request to send a message in a conversation."""
    content: str = Field(min_length=1, max_length=100_000)  # 100KB text limit
    request_id: Optional[str] = Field(default=None, max_length=36)
    attachments: Optional[List[FileAttachment]] = Field(default=None, max_length=5)  # Max 5 attachments
    temporary: Optional[bool] = False  # If True, don't save to storage (Feature 5)
    web_search: Optional[bool] = False  # DEPRECATED: use web_search_provider
    web_search_provider: Optional[str] = Field(default=None, pattern="^(duckduckgo|tavily|exa|brave)$")

    @field_validator('attachments')
    @classmethod
    def validate_total_attachment_size(cls, v):
        """Validate total size of all attachments (max 20MB total)."""
        if v is None:
            return v
        total_size = sum(
            (att.byte_size or 0)
            if att.file_type == 'image'
            else len(att.content.encode('utf-8'))
            for att in v
        )
        if total_size > MAX_TOTAL_ATTACHMENT_SIZE:
            raise ValueError(
                f"Total attachment size ({total_size / MIB:.1f}MB) exceeds limit (20MB)"
            )
        return v


class UpdateTitleRequest(BaseModel):
    """Request to update conversation title (Feature 5)."""
    title: str = Field(min_length=1, max_length=200)  # Reasonable title length


class ConversationMetadata(BaseModel):
    """Conversation metadata for list view."""
    id: str
    created_at: str
    title: str
    message_count: int
    username: Optional[str] = None


class Conversation(BaseModel):
    """Full conversation with all messages."""
    id: str
    created_at: str
    title: str
    messages: List[Dict[str, Any]]
    models: Optional[List[str]] = None
    chairman: Optional[str] = None
    username: Optional[str] = None
    execution_mode: Optional[str] = None
    router_type: Optional[str] = None
    system_prompt: Optional[str] = None


def separate_attachments(attachments: Optional[List[FileAttachment]]) -> Tuple[List[FileAttachment], List[Dict[str, str]]]:
    """
    Separate text attachments from image attachments.

    Args:
        attachments: List of file attachments

    Returns:
        Tuple of (text_attachments, image_attachments)
        image_attachments are formatted for multimodal API
    """
    if not attachments:
        return [], []

    text_attachments = []
    image_attachments = []

    for att in attachments:
        if att.file_type == 'image':
            # Format for multimodal API
            image_attachments.append({
                "content": att.content,  # base64 data URI
                "filename": att.filename
            })
        else:
            text_attachments.append(att)

    return text_attachments, image_attachments


def build_query_with_attachments(content: str, attachments: Optional[List[FileAttachment]]) -> str:
    """Build full query including text file attachments (not images)."""
    if not attachments:
        return content

    # Filter out image attachments - they're handled separately
    text_attachments = [att for att in attachments if att.file_type != 'image']

    if not text_attachments:
        return content

    attachment_texts = []
    for att in text_attachments:
        attachment_texts.append(f"--- File: {att.filename} ({att.file_type}) ---\n{att.content}\n--- End of {att.filename} ---")

    attachments_section = "\n\n".join(attachment_texts)

    return f"""{content}

The user has attached the following file(s) for analysis:

{attachments_section}

Please analyze the attached content in the context of the user's question."""


async def resolve_images(conversation, images, router_type):
    if images and router_type == 'ollama':
        raise HTTPException(status_code=400, detail='Ollama images are not supported. Select OpenRouter or remove image attachments.')
    if images or not conversation:
        return images
    try:
        reused = await run_in_threadpool(attachment_store.latest_images, conversation)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail='Saved image unavailable; reattach it before continuing.') from exc
    if reused and router_type == 'ollama':
        raise HTTPException(status_code=400, detail='Ollama images are not supported. Use an OpenRouter conversation for this image history.')
    return reused


@router.get('/api/conversations/{conversation_id}/attachments/{attachment_id}')
async def download_attachment(conversation_id: str, attachment_id: str, current_user: str = Depends(get_current_user)):
    if not storage.validate_conversation_id(conversation_id):
        raise HTTPException(status_code=404, detail='Attachment not found')
    conversation = await run_in_threadpool(storage.get_conversation, conversation_id, username=_ownership_username(current_user))
    attachment = attachment_store.find_attachment(conversation, attachment_id) if conversation else None
    if not attachment:
        raise HTTPException(status_code=404, detail='Attachment not found')
    if attachment['file_type'] == 'image':
        try:
            path = await run_in_threadpool(attachment_store.image_path, conversation_id, attachment_id)
            if not await run_in_threadpool(path.is_file):
                raise ValueError('Missing attachment')
        except ValueError as exc:
            raise HTTPException(status_code=404, detail='Attachment not found') from exc
        return FileResponse(path, media_type=attachment['mime_type'], filename=attachment['filename'])
    # Original PDF bytes are not available; this is explicitly an extracted-text download.
    from urllib.parse import quote
    filename = attachment['filename'] + '.extracted.txt'
    return Response(attachment.get('content', '').encode('utf-8'), media_type='text/plain',
                    headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(filename),
                             'X-Content-Type-Options': 'nosniff'})


@router.get("/api/conversations", response_model=List[ConversationMetadata])
def list_conversations(current_user: str = Depends(get_current_user)):
    """List all conversations (metadata only). Requires authentication.

    Deliberately sync: FastAPI runs sync endpoints in its threadpool, keeping
    the per-file JSON parsing of every conversation off the event loop.
    """
    return storage.list_conversations(username=_ownership_username(current_user))


@router.post("/api/conversations", response_model=Conversation)
async def create_conversation(
    request: CreateConversationRequest,
    current_user: str = Depends(get_current_user)
):
    """Create a new conversation. Requires authentication."""
    # Validate chairman model context length if specified
    router_type = (getattr(request, "router_type", None) or config.ROUTER_TYPE or "openrouter").strip().lower()
    async with _get_models_cache_lock():
        cache_entry = _models_cache.get(router_type)
    if request.chairman and cache_entry and cache_entry.get("data"):
        models = cache_entry["data"].get("models", [])
        chairman_model = next((m for m in models if m["id"] == request.chairman), None)
        if chairman_model:
            context_length = chairman_model.get("contextLength", 0)
            if context_length < config.MIN_CHAIRMAN_CONTEXT:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Chairman model {request.chairman} has insufficient context length "
                        f"({context_length}). Minimum required: {config.MIN_CHAIRMAN_CONTEXT}"
                    ),
                )

    conversation_id = str(uuid.uuid4())
    # Always use the authenticated identity — never trust client-supplied username
    conversation = await run_in_threadpool(storage.create_conversation,
        conversation_id,
        models=request.models,
        chairman=request.chairman,
        username=current_user,
        execution_mode=request.execution_mode or "full",
        router_type=router_type,
        system_prompt=request.system_prompt,
    )
    return conversation


@router.get("/api/conversations/{conversation_id}", response_model=Conversation)
async def get_conversation(
    conversation_id: str,
    current_user: str = Depends(get_current_user)
):
    """Get a specific conversation with all its messages. Requires authentication."""
    conversation = await run_in_threadpool(storage.get_conversation, conversation_id, username=_ownership_username(current_user))
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    for message in conversation["messages"]:
        # The kept Stage 1 prompt is replay data for /retry-model, not for the browser
        if "stage1_prompt" in (message.get("metadata") or {}):
            message["metadata"] = {k: v for k, v in message["metadata"].items() if k != "stage1_prompt"}
        scrub_stored_errors(message)
    return conversation


@router.delete("/api/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    current_user: str = Depends(get_current_user)
):
    """Delete a specific conversation. Requires authentication."""
    if not await run_in_threadpool(storage.delete_conversation, conversation_id, username=_ownership_username(current_user)):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"status": "deleted", "id": conversation_id}


@router.patch("/api/conversations/{conversation_id}/title")
async def update_title(
    conversation_id: str,
    request: UpdateTitleRequest,
    current_user: str = Depends(get_current_user)
):
    """
    Update the title of a conversation (Feature 5). Requires authentication.
    Works with all storage backends: JSON, PostgreSQL, MySQL.
    """
    try:
        await run_in_threadpool(storage.update_conversation_title, conversation_id, request.title, username=_ownership_username(current_user))
    except ValueError:
        raise HTTPException(status_code=404, detail="Conversation not found")

    return {
        "success": True,
        "message": "Title updated",
        "title": request.title
    }


@router.delete("/api/conversations")
async def delete_all_conversations(current_user: str = Depends(get_current_user)):
    """Delete all conversations for the current user. Requires authentication."""
    await run_in_threadpool(storage.delete_all_conversations, username=_ownership_username(current_user))
    return {"status": "deleted", "count": "all"}


@router.post("/api/upload")
async def upload_file(
    file: UploadFile = File(...),
    current_user: str = Depends(get_current_user)
):
    """
    Upload and parse a file (PDF, TXT, MD, or images). Requires authentication.
    Returns the parsed content that can be attached to a message.
    For images, returns base64 data URI.
    """
    # Check file extension
    supported = get_supported_extensions()
    filename = file.filename or "unknown"
    ext = '.' + filename.lower().split('.')[-1] if '.' in filename else ''

    if ext not in supported:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type. Supported: {', '.join(supported)}"
        )

    try:
        # Bound application-level materialization before parsing. Reading one
        # byte beyond the selected cap distinguishes exact-limit files from
        # oversized files without copying the remainder into this bytes object.
        image_upload = is_image_file(filename)
        max_upload_size = MAX_IMAGE_UPLOAD_SIZE if image_upload else MAX_FILE_UPLOAD_SIZE
        file_content = await file.read(max_upload_size + 1)

        # Enforce size limits BEFORE parsing. PDFs especially can be small on
        # disk yet expand to gigabytes of memory while rendering (a "PDF bomb"),
        # so the cap must run before parse_file(), not after.
        if len(file_content) > max_upload_size:
            if image_upload:
                raise HTTPException(
                    status_code=400,
                    detail="Image file too large. Maximum size is 20MB."
                )
            raise HTTPException(
                status_code=400,
                detail="File too large. Maximum size is 10MB."
            )

        # Parse off the event loop: PDF parsing (pymupdf4llm) is CPU-bound and
        # would otherwise stall every concurrent SSE stream.
        parsed_content, file_type = await asyncio.to_thread(parse_file, filename, file_content)

        # Build response
        response = {
            "filename": filename,
            "file_type": file_type,
            "content": parsed_content,
        }

        # For images, add mime_type and byte size instead of char_count
        if file_type == 'image':
            from ...file_parser import get_image_mime_type
            response["mime_type"] = get_image_mime_type(filename)
            response["byte_size"] = len(file_content)
            response["char_count"] = 0  # For compatibility with existing frontend
        else:
            # Truncate text content if too long (to avoid token limits)
            max_chars = 50000  # ~12.5k tokens approximately
            if len(parsed_content) > max_chars:
                parsed_content = parsed_content[:max_chars] + "\n\n... [Content truncated due to length]"
                response["content"] = parsed_content
            response["char_count"] = len(parsed_content)

        return response

    except PdfParseBusy as e:
        raise HTTPException(429, str(e), headers={"Retry-After": "1"}) from e
    except PdfParseLimit as e:
        raise HTTPException(400, str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error parsing file: {str(e)}"
        )


@router.post("/api/conversations/{conversation_id}/message")
@managed_run()
async def send_message(
    conversation_id: str,
    request: SendMessageRequest,
    current_user: str = Depends(get_current_user)
):
    """
    Send a message and run the 3-stage council process. Requires authentication.
    Returns the complete response with all stages.

    Supports temporary mode (Feature 5): if request.temporary=True,
    conversation is not saved to storage.
    """
    # Separate image attachments from text attachments
    _, image_attachments = separate_attachments(request.attachments)

    # Build full query with text attachments only (images handled separately)
    full_query = build_query_with_attachments(request.content, request.attachments)

    # For temporary mode, skip conversation existence check and storage operations
    if request.temporary:
        image_attachments = await resolve_images(None, image_attachments, config.ROUTER_TYPE)
        # Run the 3-stage council process without saving
        try:
            stage1_results, stage2_results, stage3_result, metadata = await run_full_council(
                full_query,
                conversation_history=None,
                images=image_attachments if image_attachments else None,
                conversation_id=None  # No conversation_id for temporary chat
            )
        except ValueError as e:
            # Translate configuration errors (e.g., no council models) to 400
            raise HTTPException(status_code=400, detail=str(e))

        return {
            "stage1": stage1_results,
            "stage2": stage2_results,
            "stage3": stage3_result,
            "metadata": metadata,
            "temporary": True
        }

    # Normal mode: save to storage
    # Check if conversation exists and is owned by current user
    ownership = _ownership_username(current_user)
    conversation = await run_in_threadpool(storage.get_conversation, conversation_id, username=ownership)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    conv_models = conversation.get("models")
    conv_chairman = conversation.get("chairman")
    conv_system_prompt = conversation.get("system_prompt")
    execution_mode = (conversation.get("execution_mode") or "full").strip().lower()
    router_type = (conversation.get("router_type") or config.ROUTER_TYPE or "openrouter").strip().lower()
    if router_type not in {"openrouter", "trustedrouter", "ollama"}:
        router_type = config.ROUTER_TYPE
    if execution_mode not in {"chat_only", "chat_ranking", "full"}:
        execution_mode = "full"

    image_attachments = await resolve_images(conversation, image_attachments, router_type)

    # Check if this is the first message
    is_first_message = len(conversation["messages"]) == 0

    # Add user message (store original content, not with attachments)
    await run_in_threadpool(storage.add_user_message, conversation_id, request.content,
                                    attachments=[a.model_dump() for a in request.attachments] if request.attachments else None)

    # If this is the first message, generate a title
    if is_first_message:
        title = await generate_conversation_title(request.content, router_type=router_type)
        await run_in_threadpool(storage.update_conversation_title, conversation_id, title, username=ownership)

    # Get conversation history for context (exclude the just-added user message)
    conversation_history = conversation["messages"]  # History before current question

    # Run the 3-stage council process with full query including attachments
    images_for_council = image_attachments if image_attachments else None
    stage1_prompt = begin_stage1_prompt()
    try:
        stage1_results, stage2_results, stage3_result, metadata = await run_full_council(
            full_query,
            conversation_history,
            images=images_for_council,
            conversation_id=conversation_id,  # For memory system
            models=conv_models,
            chairman=conv_chairman,
            router_type=router_type,
            system_prompt=conv_system_prompt,
            execution_mode=execution_mode,
        )
    except ValueError as e:
        # Translate configuration errors (e.g., no council models) to 400
        raise HTTPException(status_code=400, detail=str(e))

    # The title call ran before the council, so the usage summary is final here
    metadata = {**metadata, "provider_usage": get_provider_usage()}

    # Add assistant message with all stages and metadata
    await run_in_threadpool(storage.add_assistant_message,
        conversation_id,
        stage1_results,
        stage2_results,
        stage3_result,
        {**metadata, **_kept_prompt(stage1_prompt)}
    )

    # Return the complete response with metadata
    return {
        "stage1": stage1_results,
        "stage2": stage2_results,
        "stage3": stage3_result,
        "metadata": metadata
    }


@router.post("/api/conversations/{conversation_id}/message/stream")
@managed_run(streaming=True)
async def send_message_stream(
    conversation_id: str,
    request: SendMessageRequest,
    current_user: str = Depends(get_current_user)
):
    """
    Send a message and stream the 3-stage council process. Requires authentication.
    Returns Server-Sent Events as each stage completes.
    Supports multimodal queries with image attachments.
    """
    # Check if conversation exists and is owned by current user
    ownership = _ownership_username(current_user)
    conversation = await run_in_threadpool(storage.get_conversation, conversation_id, username=ownership)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    # Check if this is the first message
    is_first_message = len(conversation["messages"]) == 0

    # Separate image attachments from text attachments
    _, image_attachments = separate_attachments(request.attachments)

    # Build full query with text attachments only (images handled separately)
    full_query = build_query_with_attachments(request.content, request.attachments)

    # Get conversation history for context (before adding new message)
    conversation_history = conversation["messages"]

    # Get custom models and chairman from conversation (if set)
    conv_models = conversation.get("models")
    conv_chairman = conversation.get("chairman")
    conv_system_prompt = conversation.get("system_prompt")
    execution_mode = (conversation.get("execution_mode") or "full").strip().lower()
    router_type = (conversation.get("router_type") or config.ROUTER_TYPE or "openrouter").strip().lower()
    if router_type not in {"openrouter", "trustedrouter", "ollama"}:
        router_type = config.ROUTER_TYPE
    if execution_mode not in {"chat_only", "chat_ranking", "full"}:
        execution_mode = "full"

    image_attachments = await resolve_images(conversation, image_attachments, router_type)

    async def event_generator():
        # Initialize state variables OUTSIDE try block so finally can access them
        stage1_results = []
        stage2_results = []
        stage3_result = None
        tool_outputs = []
        label_to_model = {}
        aggregate_rankings = []
        message_saved = False  # Track if message was saved in normal flow
        title_task = None
        stage1_stream = None
        stage1_item_task = None
        stage2_task = None
        stage3_task = None
        stage1_prompt = begin_stage1_prompt()  # filled by Stage 1, saved but never streamed

        def usage_if_final():
            # A title call still running adds usage after the save; it is stored once that call ends
            return {} if title_task else {"provider_usage": get_provider_usage()}

        async def save_usage_after_title():
            await run_in_threadpool(storage.update_last_assistant_metadata, conversation_id,
                                    {"provider_usage": get_provider_usage()})

        try:
            # Reset token stats for this request
            reset_token_stats()

            # Add user message (store original content, not with attachments)
            await run_in_threadpool(storage.add_user_message, conversation_id, request.content,
                                    attachments=[a.model_dump() for a in request.attachments] if request.attachments else None)

            # Start title generation in parallel (don't await yet)
            if is_first_message:
                title_task = asyncio.create_task(generate_conversation_title(request.content, router_type=router_type))

            # Stage 1: Collect responses with streaming - send each model's response as it completes
            # Pass images for multimodal queries
            stage1_start_time = time.time()
            yield f"data: {json.dumps({'type': 'stage1_start', 'timestamp': stage1_start_time})}\n\n"

            images_for_council = image_attachments if image_attachments else None
            # Determine web search provider (prefer explicit provider, fallback to legacy boolean)
            web_search_provider = (
                getattr(request, "web_search_provider", None)
                or ("tavily" if getattr(request, "web_search", False) else None)
            )

            try:
                stage1_stream = stage1_collect_responses_streaming(
                    full_query,
                    conversation_history,
                    conv_models,
                    images_for_council,
                    conversation_id,
                    web_search_provider=web_search_provider,
                    chairman=conv_chairman,
                    router_type=router_type,
                    system_prompt=conv_system_prompt,
                )
                while True:
                    if stage1_item_task is None:
                        stage1_item_task = asyncio.ensure_future(_next_stage1_item(stage1_stream))

                    # Do not use wait_for() here: timeout would cancel __anext__()
                    # and permanently close the Stage 1 async generator.
                    done, _ = await asyncio.wait(
                        {stage1_item_task},
                        timeout=STAGE1_HEARTBEAT_INTERVAL,
                    )
                    if not done:
                        elapsed = time.time() - stage1_start_time
                        if elapsed > config.STAGE1_TIMEOUT and stage1_results:
                            stage1_item_task.cancel()
                            await asyncio.gather(stage1_item_task, return_exceptions=True)
                            stage1_item_task = None
                            await stage1_stream.aclose()
                            stage1_stream = None

                            expected_models = len(conv_models or config.COUNCIL_MODELS)
                            dropped_count = max(expected_models - len(stage1_results), 0)
                            logger.warning(
                                "[STREAMING] Stage 1 timeout after %.1fs for conversation %s: "
                                "collected %d results, dropped %d pending models",
                                elapsed,
                                conversation_id,
                                len(stage1_results),
                                dropped_count,
                            )
                            yield f"data: {json.dumps({'type': 'stage1_timeout', 'collected': len(stage1_results), 'timestamp': time.time()})}\n\n"
                            break

                        yield f"data: {json.dumps({'type': 'heartbeat', 'stage': 'stage1', 'timestamp': time.time()})}\n\n"
                        continue

                    try:
                        item = stage1_item_task.result()
                    except StopAsyncIteration:
                        stage1_item_task = None
                        break
                    finally:
                        if stage1_item_task is not None and stage1_item_task.done():
                            stage1_item_task = None

                    # Handle tool_outputs message (first yield if tools were used)
                    if item.get("type") == "tool_outputs":
                        tool_outputs = item.get("tool_outputs", [])
                        yield f"data: {json.dumps({'type': 'tool_outputs', 'data': tool_outputs, 'timestamp': time.time()})}\n\n"
                    else:
                        # Send individual model response event
                        model_time = time.time()
                        # Record before sending: a disconnect mid-send must not drop it from the partial save
                        stage1_results.append(item)
                        yield f"data: {json.dumps({'type': 'stage1_model_response', 'data': item, 'timestamp': model_time})}\n\n"
            except ValueError as e:
                # Configuration errors (e.g., no council models) - send error event and stop
                yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
                return

            stage1_end_time = time.time()
            stage1_duration = stage1_end_time - stage1_start_time
            yield f"data: {json.dumps({'type': 'stage1_complete', 'data': stage1_results, 'timestamp': stage1_end_time, 'duration': stage1_duration})}\n\n"

            # Execution mode: chat_only stops after Stage 1
            if execution_mode == "chat_only":
                token_stats = get_token_stats()
                metadata = {
                    "execution_mode": execution_mode,
                    "tool_outputs": tool_outputs,
                    "token_stats": token_stats,
                    **usage_if_final(),
                    **_kept_prompt(stage1_prompt),
                }
                await run_in_threadpool(storage.add_assistant_message,
                    conversation_id,
                    stage1_results,
                    None,
                    None,
                    metadata
                )
                message_saved = True

                if token_stats.get('total'):
                    yield f"data: {json.dumps({'type': 'token_stats', 'data': token_stats})}\n\n"

                if title_task:
                    title = await title_task
                    await save_usage_after_title()
                    await run_in_threadpool(storage.update_conversation_title, conversation_id, title, username=ownership)
                    yield f"data: {json.dumps({'type': 'title_complete', 'data': {'title': title}})}\n\n"

                yield f"data: {json.dumps({'type': 'complete'})}\n\n"
                return

            # Stage 2: Collect rankings with heartbeat to prevent CloudFront timeout
            stage2_start_time = time.time()
            yield f"data: {json.dumps({'type': 'stage2_start', 'timestamp': stage2_start_time})}\n\n"

            # Run Stage 2 with periodic heartbeats (CloudFront times out after ~30s without data)
            stage2_task = asyncio.create_task(
                stage2_collect_rankings(full_query, stage1_results, conv_models, router_type=router_type)
            )
            heartbeat_interval = 15  # Send heartbeat every 15 seconds
            heartbeat_count = 0
            while not stage2_task.done():
                try:
                    # Wait for task to complete OR timeout for heartbeat
                    await asyncio.wait_for(asyncio.shield(stage2_task), timeout=heartbeat_interval)
                except asyncio.TimeoutError:
                    # Task still running, send heartbeat to keep connection alive
                    heartbeat_count += 1
                    logger.info("[STREAMING] Sending Stage 2 heartbeat #%d", heartbeat_count)
                    yield f"data: {json.dumps({'type': 'heartbeat', 'stage': 'stage2', 'timestamp': time.time()})}\n\n"

            logger.info("[STREAMING] Stage 2 task finished, getting result...")
            try:
                stage2_results, label_to_model = stage2_task.result()
                logger.info("[STREAMING] Stage 2 got %d results", len(stage2_results))
            except Exception as task_error:
                logger.error("[STREAMING] Stage 2 task.result() raised: %s: %s", type(task_error).__name__, task_error)
                raise

            aggregate_rankings = calculate_aggregate_rankings(stage2_results, label_to_model)
            logger.info("[STREAMING] Rankings calculated: %d entries", len(aggregate_rankings))
            stage2_end_time = time.time()
            stage2_duration = stage2_end_time - stage2_start_time

            logger.info("[STREAMING] About to yield stage2_complete (%d results)", len(stage2_results))
            yield f"data: {json.dumps({'type': 'stage2_complete', 'data': stage2_results, 'metadata': {'label_to_model': label_to_model, 'aggregate_rankings': aggregate_rankings}, 'timestamp': stage2_end_time, 'duration': stage2_duration})}\n\n"
            logger.info("[STREAMING] Stage 2 complete yielded successfully, proceeding to Stage 3")

            # Execution mode: chat_ranking stops after Stage 2
            if execution_mode == "chat_ranking":
                token_stats = get_token_stats()
                metadata = {
                    "execution_mode": execution_mode,
                    "label_to_model": label_to_model,
                    "aggregate_rankings": aggregate_rankings,
                    "tool_outputs": tool_outputs,
                    "token_stats": token_stats,
                    **usage_if_final(),
                    **_kept_prompt(stage1_prompt),
                }
                await run_in_threadpool(storage.add_assistant_message,
                    conversation_id,
                    stage1_results,
                    stage2_results,
                    None,
                    metadata
                )
                message_saved = True

                if token_stats.get('total'):
                    yield f"data: {json.dumps({'type': 'token_stats', 'data': token_stats})}\n\n"

                if title_task:
                    title = await title_task
                    await save_usage_after_title()
                    await run_in_threadpool(storage.update_conversation_title, conversation_id, title, username=ownership)
                    yield f"data: {json.dumps({'type': 'title_complete', 'data': {'title': title}})}\n\n"

                yield f"data: {json.dumps({'type': 'complete'})}\n\n"
                return

            # Stage 3: Synthesize final answer with heartbeat
            stage3_start_time = time.time()
            logger.info("[STREAMING] Starting Stage 3")
            yield f"data: {json.dumps({'type': 'stage3_start', 'timestamp': stage3_start_time})}\n\n"

            # Run Stage 3 with periodic heartbeats
            stage3_task = asyncio.create_task(
                stage3_synthesize_final(
                    full_query,
                    stage1_results,
                    stage2_results,
                    conv_chairman,
                    tool_outputs=tool_outputs,
                    router_type=router_type,
                )
            )
            heartbeat_count = 0
            while not stage3_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(stage3_task), timeout=heartbeat_interval)
                except asyncio.TimeoutError:
                    heartbeat_count += 1
                    logger.info("[STREAMING] Sending Stage 3 heartbeat #%d", heartbeat_count)
                    yield f"data: {json.dumps({'type': 'heartbeat', 'stage': 'stage3', 'timestamp': time.time()})}\n\n"

            logger.info("[STREAMING] Stage 3 completed after %d heartbeats", heartbeat_count)
            stage3_result = stage3_task.result()
            stage3_end_time = time.time()
            stage3_duration = stage3_end_time - stage3_start_time

            # Get accumulated token stats from TOON encoding
            token_stats = get_token_stats()

            # CRITICAL FIX: Save assistant message IMMEDIATELY after stage3 completes
            # This ensures the message is saved even if client disconnects during streaming
            # Previously, save was at the end of generator which never executed on disconnect
            metadata = {'label_to_model': label_to_model, 'aggregate_rankings': aggregate_rankings, 'tool_outputs': tool_outputs, 'token_stats': token_stats,
                        **usage_if_final(), **_kept_prompt(stage1_prompt)}
            await run_in_threadpool(storage.add_assistant_message,
                conversation_id,
                stage1_results,
                stage2_results,
                stage3_result,
                metadata
            )
            message_saved = True  # Mark as saved to prevent duplicate save in finally

            yield f"data: {json.dumps({'type': 'stage3_complete', 'data': stage3_result, 'timestamp': stage3_end_time, 'duration': stage3_duration})}\n\n"

            # Send token stats event (TOON encoding savings)
            if token_stats.get('total'):
                yield f"data: {json.dumps({'type': 'token_stats', 'data': token_stats})}\n\n"

            # Wait for title generation if it was started
            if title_task:
                title = await title_task
                await save_usage_after_title()
                await run_in_threadpool(storage.update_conversation_title, conversation_id, title, username=ownership)
                yield f"data: {json.dumps({'type': 'title_complete', 'data': {'title': title}})}\n\n"

            # Send completion event
            yield f"data: {json.dumps({'type': 'complete'})}\n\n"

        except asyncio.CancelledError:
            # Client disconnected - re-raise to allow proper generator cleanup
            # The finally block below will save partial results
            logger.info("[STREAMING] Client disconnected (CancelledError) during streaming for conversation %s", conversation_id)
            raise
        except GeneratorExit:
            # Generator closed by consumer (client disconnected)
            # This is the more common case for SSE client disconnection
            logger.info("[STREAMING] Client disconnected (GeneratorExit) during streaming for conversation %s", conversation_id)
            raise
        except Exception:
            logger.exception("[STREAMING] Exception during streaming for conversation %s", conversation_id)
            # Exception text can hold SQL parameters (stored messages, prompts): it stays in the log
            yield f"data: {json.dumps({'type': 'error', 'message': 'The council run failed. Please try again.'})}\n\n"
        except BaseException as e:
            # Catch ALL exceptions including SystemExit, KeyboardInterrupt, etc.
            # to understand what's causing the generator to stop
            logger.error("[STREAMING] BaseException during streaming for conversation %s: %s: %s", conversation_id, type(e).__name__, str(e))
            raise
        finally:
            # Best-effort: cancel any in-flight tasks on disconnect/abort.
            tasks_to_cleanup = [
                t for t in (title_task, stage1_item_task, stage2_task, stage3_task)
                if t is not None and not t.done()
            ]
            for task in tasks_to_cleanup:
                task.cancel()
            # Await cancelled tasks to prevent "task was destroyed but pending" warnings
            # Use shield to protect cleanup from cancellation, and handle CancelledError
            # (which is a BaseException in Python 3.8+, not caught by except Exception)
            if tasks_to_cleanup:
                try:
                    await asyncio.shield(asyncio.gather(*tasks_to_cleanup, return_exceptions=True))
                except asyncio.CancelledError:
                    pass  # Cleanup was interrupted by cancellation, tasks are already cancelled
                except Exception:
                    pass  # Ignore other cleanup errors

            if stage1_stream is not None:
                try:
                    await stage1_stream.aclose()
                except Exception:
                    pass

            # CRITICAL FIX: Save partial results if client disconnected before completion
            # This ensures we don't lose work when client closes connection mid-stream
            if not message_saved and stage1_results:
                logger.info("[STREAMING] Saving partial results for conversation %s (stage1=%d, stage2=%d, stage3=%s)", conversation_id, len(stage1_results), len(stage2_results), 'yes' if stage3_result else 'no')
                partial_metadata = {
                    'label_to_model': label_to_model,
                    'aggregate_rankings': aggregate_rankings,
                    'tool_outputs': tool_outputs,
                    'partial': True,  # Mark as partial results
                    'stages_completed': {
                        'stage1': len(stage1_results) > 0,
                        'stage2': len(stage2_results) > 0,
                        'stage3': stage3_result is not None
                    },
                    **_kept_prompt(stage1_prompt),
                }
                try:
                    # A client disconnect cancels this task: shield the write, or the answers are lost
                    with anyio.CancelScope(shield=True):
                        await run_in_threadpool(storage.add_assistant_message,
                            conversation_id,
                            stage1_results,
                            stage2_results,
                            stage3_result,
                            partial_metadata
                        )
                    logger.info("[STREAMING] Partial results saved successfully for conversation %s", conversation_id)
                except Exception as save_error:
                    logger.error("[STREAMING] Failed to save partial results: %s", save_error)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Content-Type": "text/event-stream; charset=utf-8",
            "X-Accel-Buffering": "no",  # Disable nginx buffering for real-time SSE
        }
    )
