#!/usr/bin/env python3
"""
Plaud MCP Server — Connect your Plaud Note recordings to any MCP-compatible AI client.

Gives Claude (or any LLM) direct access to your Plaud recordings, transcripts,
and AI summaries. Search, retrieve, and work with your meeting notes hands-free.

Setup:
    1. Get your Plaud auth token (see README.md)
    2. Set PLAUD_TOKEN in your .env file
    3. Run: python server.py

Works with: Claude Code, Claude Desktop, Cowork, Cursor, Windsurf, etc.
"""

import os
import json
import hashlib
import uuid
import ssl
from datetime import datetime
from typing import Optional, List, Dict, Any
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from urllib.error import HTTPError

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, ConfigDict
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

PLAUD_API_BASE = "https://api.plaud.ai"
PLAUD_TOKEN = os.getenv("PLAUD_TOKEN", "")

# Initialize MCP server
mcp = FastMCP("plaud_mcp")


# ============================================================================
# API Client
# ============================================================================

def _headers(token: Optional[str] = None) -> dict:
    """Build headers that Plaud API expects."""
    device_id = uuid.uuid4().hex[:16]
    h = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.7",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15",
        "app-language": "en",
        "app-platform": "web",
        "edit-from": "web",
        "Origin": "https://web.plaud.ai",
        "Referer": "https://web.plaud.ai/",
        "x-request-id": uuid.uuid4().hex[:10],
        "x-device-id": device_id,
        "x-pld-tag": device_id,
    }
    t = token or PLAUD_TOKEN
    if t:
        h["Authorization"] = f"Bearer {t}"
    return h


def _api_get(path: str, token: Optional[str] = None) -> dict:
    """Make a GET request to the Plaud API."""
    url = f"{PLAUD_API_BASE}{path}"
    req = Request(url, headers=_headers(token))
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except HTTPError as e:
        error_body = e.read().decode() if hasattr(e, "read") else str(e)
        return {"status": -1, "error": f"HTTP {e.code}: {error_body[:300]}"}


def _api_post(path: str, body: Any, token: Optional[str] = None) -> dict:
    """Make a POST request to the Plaud API."""
    url = f"{PLAUD_API_BASE}{path}"
    headers = _headers(token)
    headers["Content-Type"] = "application/json"
    data = json.dumps(body).encode()
    req = Request(url, data=data, headers=headers)
    try:
        with urlopen(req, timeout=60) as resp:
            return json.loads(resp.read())
    except HTTPError as e:
        error_body = e.read().decode() if hasattr(e, "read") else str(e)
        return {"status": -1, "error": f"HTTP {e.code}: {error_body[:300]}"}


def _format_transcript(recording: dict) -> Optional[str]:
    """Convert trans_result segments into readable text."""
    trans = recording.get("trans_result")
    if not trans:
        return None
    lines = []
    for segment in trans:
        speaker = segment.get("speaker", "Unknown")
        content = segment.get("content", "").strip()
        if content:
            lines.append(f"{speaker}: {content}")
    return "\n\n".join(lines) if lines else None


def _format_summary(recording: dict) -> str:
    """Extract AI summary from recording."""
    ai_content = recording.get("ai_content")
    if not ai_content:
        return ""
    if isinstance(ai_content, str):
        try:
            parsed = json.loads(ai_content)
            if isinstance(parsed, dict):
                if "markdown" in parsed:
                    return parsed["markdown"]
                if "content" in parsed and isinstance(parsed["content"], dict):
                    return parsed["content"].get("markdown", "")
            return ai_content
        except (json.JSONDecodeError, TypeError):
            return ai_content
    return str(ai_content)


def _format_duration(ms: int) -> str:
    """Convert milliseconds to human-readable duration."""
    if not ms:
        return "Unknown"
    seconds = ms // 1000
    minutes = seconds // 60
    hours = minutes // 60
    if hours > 0:
        return f"{hours}h {minutes % 60}m"
    return f"{minutes}m {seconds % 60}s"


# ============================================================================
# MCP Tools
# ============================================================================


class VerifyTokenInput(BaseModel):
    """Input for verifying Plaud authentication."""
    model_config = ConfigDict(extra="forbid")


@mcp.tool(
    name="plaud_verify_token",
    annotations={
        "title": "Verify Plaud Authentication",
        "readOnlyHint": True,
        "destructiveHint": False,
    },
)
async def verify_token(params: VerifyTokenInput) -> str:
    """Verify that the Plaud auth token is valid and return account info."""
    if not PLAUD_TOKEN:
        return json.dumps({
            "error": "PLAUD_TOKEN not set. See README.md for setup instructions."
        })
    data = _api_get("/user/me")
    if data.get("status") != 0:
        return json.dumps({
            "error": f"Token invalid or expired: {data.get('msg', data.get('error', 'Unknown'))}",
            "hint": "Get a fresh token from web.plaud.ai (see README.md)"
        })
    user = data.get("data_user", {})
    return json.dumps({
        "authenticated": True,
        "nickname": user.get("nickname", "Unknown"),
        "email": user.get("email", ""),
        "user_id": user.get("id", ""),
    })


class ListRecordingsInput(BaseModel):
    """Input for listing Plaud recordings."""
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(
        default=50, ge=1, le=500,
        description="Max number of recordings to return (default 50)"
    )
    skip: int = Field(
        default=0, ge=0,
        description="Number of recordings to skip (for pagination)"
    )
    include_trash: bool = Field(
        default=False,
        description="Include trashed recordings"
    )


@mcp.tool(
    name="plaud_list_recordings",
    annotations={
        "title": "List Plaud Recordings",
        "readOnlyHint": True,
        "destructiveHint": False,
    },
)
async def list_recordings(params: ListRecordingsInput) -> str:
    """
    List all Plaud recordings with metadata.

    Returns recording IDs, titles, dates, durations, and whether
    they have transcripts. Use recording IDs with other tools to
    get full transcripts and summaries.
    """
    is_trash = 1 if params.include_trash else 0
    path = (
        f"/file/simple/web?skip={params.skip}&limit={params.limit}"
        f"&is_trash={is_trash}&sort_by=start_time&is_desc=true"
    )
    data = _api_get(path)

    if data.get("status") != 0:
        return json.dumps({"error": data.get("msg", data.get("error", "Failed"))})

    recordings = data.get("data_file_list", [])
    total = data.get("data_file_total", len(recordings))

    results = []
    for rec in recordings:
        start_time = rec.get("start_time", 0)
        date_str = ""
        if start_time:
            dt = datetime.fromtimestamp(start_time / 1000)
            date_str = dt.strftime("%Y-%m-%d %H:%M")

        results.append({
            "id": rec.get("id", ""),
            "title": rec.get("filename", "Untitled"),
            "date": date_str,
            "duration": _format_duration(rec.get("duration", 0)),
            "duration_ms": rec.get("duration", 0),
            "has_transcript": rec.get("is_trans", False),
            "has_ai_summary": rec.get("is_ai", False),
            "recording_type": rec.get("record_type", ""),
        })

    return json.dumps({
        "total": total,
        "returned": len(results),
        "skip": params.skip,
        "recordings": results,
    })


class GetTranscriptInput(BaseModel):
    """Input for getting a recording's transcript."""
    model_config = ConfigDict(extra="forbid")
    recording_id: str = Field(
        ..., description="The recording ID (from plaud_list_recordings)",
        min_length=1,
    )


@mcp.tool(
    name="plaud_get_transcript",
    annotations={
        "title": "Get Recording Transcript",
        "readOnlyHint": True,
        "destructiveHint": False,
    },
)
async def get_transcript(params: GetTranscriptInput) -> str:
    """
    Get the full transcript for a Plaud recording.

    Returns the complete speaker-diarized transcript with timestamps.
    Also includes the AI-generated summary if available.
    """
    data = _api_post("/file/list", [params.recording_id])

    if data.get("status") != 0:
        return json.dumps({"error": data.get("msg", data.get("error", "Failed"))})

    files = data.get("data_file_list", [])
    if not files:
        return json.dumps({"error": "Recording not found"})

    recording = files[0]
    transcript = _format_transcript(recording)
    summary = _format_summary(recording)

    start_time = recording.get("start_time", 0)
    date_str = ""
    if start_time:
        dt = datetime.fromtimestamp(start_time / 1000)
        date_str = dt.strftime("%Y-%m-%d %H:%M")

    return json.dumps({
        "recording_id": params.recording_id,
        "title": recording.get("filename", "Untitled"),
        "date": date_str,
        "duration": _format_duration(recording.get("duration", 0)),
        "transcript": transcript or "No transcript available",
        "summary": summary or "No AI summary available",
        "word_count": len(transcript.split()) if transcript else 0,
    })


class SearchRecordingsInput(BaseModel):
    """Input for searching recordings by keyword."""
    model_config = ConfigDict(extra="forbid")
    query: str = Field(
        ..., description="Search query — matches against recording titles",
        min_length=1, max_length=200,
    )
    limit: int = Field(default=20, ge=1, le=100)


@mcp.tool(
    name="plaud_search_recordings",
    annotations={
        "title": "Search Plaud Recordings",
        "readOnlyHint": True,
        "destructiveHint": False,
    },
)
async def search_recordings(params: SearchRecordingsInput) -> str:
    """
    Search Plaud recordings by title/keyword.

    Returns matching recordings sorted by date. Use the recording IDs
    with plaud_get_transcript to read the full content.
    """
    # Plaud API doesn't have a search endpoint, so we fetch all and filter locally
    path = f"/file/simple/web?skip=0&limit=500&is_trash=0&sort_by=start_time&is_desc=true"
    data = _api_get(path)

    if data.get("status") != 0:
        return json.dumps({"error": data.get("msg", data.get("error", "Failed"))})

    recordings = data.get("data_file_list", [])
    query_lower = params.query.lower()

    matches = []
    for rec in recordings:
        title = rec.get("filename", "").lower()
        if query_lower in title:
            start_time = rec.get("start_time", 0)
            date_str = ""
            if start_time:
                dt = datetime.fromtimestamp(start_time / 1000)
                date_str = dt.strftime("%Y-%m-%d %H:%M")

            matches.append({
                "id": rec.get("id", ""),
                "title": rec.get("filename", "Untitled"),
                "date": date_str,
                "duration": _format_duration(rec.get("duration", 0)),
                "has_transcript": rec.get("is_trans", False),
            })

            if len(matches) >= params.limit:
                break

    return json.dumps({
        "query": params.query,
        "matches": len(matches),
        "recordings": matches,
    })


class GetRecentInput(BaseModel):
    """Input for getting recent recordings."""
    model_config = ConfigDict(extra="forbid")
    count: int = Field(
        default=5, ge=1, le=20,
        description="Number of recent recordings to return (default 5)"
    )
    transcripts_only: bool = Field(
        default=True,
        description="Only return recordings that have transcripts"
    )


@mcp.tool(
    name="plaud_get_recent",
    annotations={
        "title": "Get Recent Recordings",
        "readOnlyHint": True,
        "destructiveHint": False,
    },
)
async def get_recent(params: GetRecentInput) -> str:
    """
    Get the most recent Plaud recordings with full transcripts.

    Convenience tool that fetches both the recording list AND the
    transcripts in one call. Great for "what did I discuss today?"
    or "summarize my last meeting" type queries.
    """
    # Get recent recordings
    path = f"/file/simple/web?skip=0&limit=50&is_trash=0&sort_by=start_time&is_desc=true"
    data = _api_get(path)

    if data.get("status") != 0:
        return json.dumps({"error": data.get("msg", data.get("error", "Failed"))})

    recordings = data.get("data_file_list", [])

    # Filter to ones with transcripts if requested
    if params.transcripts_only:
        recordings = [r for r in recordings if r.get("is_trans", False)]

    # Take the requested count
    recordings = recordings[: params.count]

    if not recordings:
        return json.dumps({"message": "No recent recordings found", "recordings": []})

    # Fetch full transcripts for each
    results = []
    for rec in recordings:
        rec_id = rec.get("id", "")
        full_data = _api_post("/file/list", [rec_id])

        transcript = ""
        summary = ""
        if full_data.get("status") == 0:
            files = full_data.get("data_file_list", [])
            if files:
                transcript = _format_transcript(files[0]) or ""
                summary = _format_summary(files[0]) or ""

        start_time = rec.get("start_time", 0)
        date_str = ""
        if start_time:
            dt = datetime.fromtimestamp(start_time / 1000)
            date_str = dt.strftime("%Y-%m-%d %H:%M")

        results.append({
            "id": rec_id,
            "title": rec.get("filename", "Untitled"),
            "date": date_str,
            "duration": _format_duration(rec.get("duration", 0)),
            "transcript": transcript[:5000] if transcript else "No transcript",
            "summary": summary[:2000] if summary else "No summary",
            "word_count": len(transcript.split()) if transcript else 0,
        })

    return json.dumps({
        "count": len(results),
        "recordings": results,
    })


# ============================================================================
# Entry Point
# ============================================================================

if __name__ == "__main__":
    mcp.run()
