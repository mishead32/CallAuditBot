import os
import re
import time
import json
import base64
import hashlib
import logging
import asyncio
import tempfile
import requests
from datetime import datetime
from pathlib import Path

import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from telegram import Update, Message
from telegram.ext import Application, MessageHandler, filters, ContextTypes

# ── Load .env ──────────────────────────────────────────────
load_dotenv()

TELEGRAM_TOKEN     = os.getenv("TELEGRAM_TOKEN")
ASSEMBLYAI_API_KEY = os.getenv("ASSEMBLYAI_API_KEY")
GOOGLE_SHEET_ID    = os.getenv("GOOGLE_SHEET_ID")
CREDENTIALS_FILE   = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
AUDIO_SAVE_DIR     = os.getenv("AUDIO_SAVE_DIR", "audio_files")
GROQ_API_KEY       = os.getenv("GROQ_API_KEY")

# On cloud (Railway), credentials.json is stored as a base64 env variable
GOOGLE_CREDENTIALS_BASE64 = os.getenv("GOOGLE_CREDENTIALS_BASE64")

# File that stores MD5 hashes of all processed audio files
HASHES_FILE = "audio_hashes.json"


def get_credentials_file():
    """
    Returns path to credentials.json.
    On cloud (Railway): decodes from GOOGLE_CREDENTIALS_BASE64 env variable.
    On local PC: uses credentials.json file directly.
    """
    if GOOGLE_CREDENTIALS_BASE64:
        # Cloud deployment — decode base64 and write to temp file
        decoded = base64.b64decode(GOOGLE_CREDENTIALS_BASE64).decode("utf-8")
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
        tmp.write(decoded)
        tmp.flush()
        return tmp.name
    else:
        # Local PC — use credentials.json file
        return CREDENTIALS_FILE

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/drive.file",
]

# ── Logging ────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
    handlers=[logging.FileHandler("bot.log"), logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

# ── Calling Script ─────────────────────────────────────────
CALLING_SCRIPT = (
    "BIPS - 2 PHASE CALL SCRIPT FOR OLD DATABASE\n\n"
    "PHASE 1 - INITIAL CONTACT:\n"
    "Greeting: Greet warmly, introduce yourself from BIPS, ask if good time to talk.\n"
    "Purpose: Inform about school admissions opening. Mention CBSE curriculum, experienced teachers.\n"
    "Requirement: Ask child age, current grade, what parent looks for (academics/sports/transport).\n"
    "Pitch: Highlight CBSE board, qualified faculty, smart classrooms, extracurricular, affordable fees.\n\n"
    "PHASE 2 - FOLLOW-UP / CONVERSION:\n"
    "Re-engagement: Reference previous call, ask if they considered admission.\n"
    "Closing: Invite for school visit, provide admission deadline, confirm next step, thank parent.\n\n"
    "KEY POINTS TO COVER:\n"
    "1. School name BIPS and location\n"
    "2. Classes available\n"
    "3. Fee structure overview\n"
    "4. School unique selling points\n"
    "5. Next steps: school visit, form, or callback\n"
)


# ── Duplicate Detection (MD5 hash of audio file) ───────────
def compute_hash(file_path):
    """Compute MD5 hash of an audio file — unique fingerprint."""
    md5 = hashlib.md5()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            md5.update(chunk)
    return md5.hexdigest()

def load_hashes():
    """Load saved hashes from JSON file."""
    if os.path.exists(HASHES_FILE):
        with open(HASHES_FILE, "r") as f:
            return set(json.load(f))
    return set()

def save_hash(file_hash):
    """Save a new hash to the JSON file."""
    hashes = load_hashes()
    hashes.add(file_hash)
    with open(HASHES_FILE, "w") as f:
        json.dump(list(hashes), f)

def is_duplicate(file_hash):
    """Return True if this audio file was already processed before."""
    return file_hash in load_hashes()


# ── Google Drive Upload ────────────────────────────────────
def upload_to_drive(file_path, file_name):
    """
    Uploads an audio file to Google Drive using the service account.
    Makes it publicly accessible (anyone with link can listen).
    Returns a direct shareable link.
    """
    try:
        creds = Credentials.from_service_account_file(get_credentials_file(), scopes=SCOPES)
        service = build("drive", "v3", credentials=creds)

        file_metadata = {"name": file_name}
        media = MediaFileUpload(file_path, resumable=True)

        uploaded = service.files().create(
            body=file_metadata,
            media_body=media,
            fields="id"
        ).execute()

        file_id = uploaded.get("id")

        # Make file accessible to anyone with the link
        service.permissions().create(
            fileId=file_id,
            body={"type": "anyone", "role": "reader"}
        ).execute()

        # Direct link to view/play the file
        link = f"https://drive.google.com/file/d/{file_id}/view"
        logger.info(f"Uploaded to Google Drive: {link}")
        return link

    except Exception as e:
        logger.error(f"Google Drive upload failed: {e}")
        return ""


# ── Helpers ────────────────────────────────────────────────
def extract_phone_number(text):
    if not text:
        return "Not provided"
    matches = re.findall(r"(\+?\d[\d\s\-]{7,14}\d)", text)
    if matches:
        return re.sub(r"[\s\-]", "", matches[0])
    return "Not provided"

def format_file_size(size_bytes):
    if not size_bytes:
        return "Unknown"
    if size_bytes < 1024 ** 2:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 ** 2):.2f} MB"

def get_group_name(message):
    if message.chat.title:
        return message.chat.title
    if message.from_user:
        return message.from_user.full_name
    return "Unknown"


# ── Google Sheets ──────────────────────────────────────────
def get_sheet():
    creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
    client = gspread.authorize(creds)
    return client.open_by_key(GOOGLE_SHEET_ID).sheet1

def ensure_headers(sheet):
    headers = [
        "Timestamp", "Group Name", "Client Number", "Audio URL", "File Size", "Transcription",
        "Script Followed /10", "Greeting /10", "Professionalism /10",
        "Problem Resolution /10", "Requirement Understanding /10", "Closing /10",
        "Status"
    ]
    existing = sheet.row_values(1)
    if existing != headers:
        if existing:
            sheet.delete_rows(1)
        sheet.insert_row(headers, 1)

def write_to_sheet(row_data):
    try:
        sheet = get_sheet()
        ensure_headers(sheet)
        sheet.append_row(row_data, value_input_option="USER_ENTERED")
        logger.info("Row saved to Google Sheet.")
    except Exception as e:
        logger.error(f"Google Sheet error: {e}")


# ── AssemblyAI Transcription ───────────────────────────────
def transcribe_audio(file_path):
    try:
        auth_headers = {"authorization": ASSEMBLYAI_API_KEY}
        json_headers = {
            "authorization": ASSEMBLYAI_API_KEY,
            "content-type": "application/json",
        }

        if not os.path.exists(file_path):
            return "Audio file not found"

        logger.info(f"Uploading: {file_path}")
        with open(file_path, "rb") as f:
            up = requests.post(
                "https://api.assemblyai.com/v2/upload",
                headers=auth_headers,
                data=f
            )

        logger.info(f"Upload status: {up.status_code}")
        if up.status_code != 200:
            return f"Upload failed ({up.status_code})"

        upload_url = up.json().get("upload_url")
        if not upload_url:
            return "No upload URL returned"

        tr = requests.post(
            "https://api.assemblyai.com/v2/transcript",
            headers=json_headers,
            data=json.dumps({"audio_url": upload_url, "speech_models": ["universal-2"]})
        )
        logger.info(f"Transcript request status: {tr.status_code}")
        if tr.status_code != 200:
            return f"Transcript failed ({tr.status_code}): {tr.text[:200]}"

        transcript_id = tr.json().get("id")
        polling_url = f"https://api.assemblyai.com/v2/transcript/{transcript_id}"

        while True:
            result = requests.get(polling_url, headers=auth_headers).json()
            status = result.get("status")
            if status == "completed":
                logger.info("Transcription done!")
                return result.get("text") or "No speech detected"
            elif status == "error":
                return f"Transcription error: {result.get('error')}"
            time.sleep(4)

    except Exception as e:
        logger.error(f"Transcription exception: {e}")
        return f"Error: {e}"


# ── AI Audit via Groq (FREE) ───────────────────────────────
def audit_call(transcription):
    default_scores = {
        "script_followed": 0, "greeting": 0, "professionalism": 0,
        "problem_resolution": 0, "requirement_understanding": 0, "closing": 0
    }

    if not GROQ_API_KEY:
        logger.error("GROQ_API_KEY is missing from .env!")
        return default_scores

    logger.info("Starting AI audit with Groq (free)...")

    if not transcription or len(transcription) < 10:
        logger.warning("Transcription too short to audit")
        return default_scores

    prompt_text = (
        "You are a strict call quality auditor for a school admissions team.\n\n"
        "=== OFFICIAL CALLING SCRIPT ===\n"
        + CALLING_SCRIPT
        + "\n=== ACTUAL CALL TRANSCRIPTION TO EVALUATE ===\n"
        + transcription
        + "\n\n=== YOUR TASK ===\n"
        "Carefully read the transcription above and score the caller HONESTLY based on what they actually said.\n"
        "Do NOT give the same score to every parameter. Each score must reflect the real quality of that specific aspect.\n"
        "Give LOW scores (1-4) if the caller missed or did poorly on that parameter.\n"
        "Give MEDIUM scores (5-7) if the caller partially followed that parameter.\n"
        "Give HIGH scores (8-10) only if the caller did that parameter very well.\n\n"
        "SCORING CRITERIA:\n"
        "1. script_followed (1-10): Did the caller cover all key points from the official script? Missing points = lower score.\n"
        "2. greeting (1-10): Did the caller introduce themselves, mention BIPS, and check if parent has time? Poor opening = low score.\n"
        "3. professionalism (1-10): Was the tone respectful, clear, and professional throughout? Rude or unclear = low score.\n"
        "4. problem_resolution (1-10): Did the caller handle objections or concerns from the parent? No objections handled = lower score.\n"
        "5. requirement_understanding (1-10): Did the caller ask about the child's grade, age, needs? Did not ask = low score.\n"
        "6. closing (1-10): Did the caller clearly close with next steps like a school visit or callback? Abrupt ending = low score.\n\n"
        "Return ONLY a valid JSON object with integer scores. No explanation. No extra text. Just the JSON:\n"
        '{"script_followed": ?, "greeting": ?, "professionalism": ?, "problem_resolution": ?, "requirement_understanding": ?, "closing": ?}'
    )

    try:
        resp = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {GROQ_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": "llama-3.3-70b-versatile",
                "max_tokens": 300,
                "temperature": 0.2,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a strict call quality auditor. "
                            "You carefully analyze each call transcription and give honest, varied scores based on actual performance. "
                            "You never give the same score to all parameters. "
                            "You always reply with ONLY a JSON object — no explanation, no extra text."
                        )
                    },
                    {
                        "role": "user",
                        "content": prompt_text
                    }
                ]
            },
            timeout=30
        )

        logger.info(f"Groq status: {resp.status_code}")
        logger.info(f"Groq response: {resp.text[:500]}")

        if resp.status_code != 200:
            logger.error(f"Groq API error {resp.status_code}: {resp.text}")
            return default_scores

        raw_text = resp.json()["choices"][0]["message"]["content"].strip()
        logger.info(f"Groq output: {raw_text}")

        match = re.search(r'\{.+\}', raw_text, re.DOTALL)
        if not match:
            logger.error(f"No JSON found in Groq output: {raw_text}")
            return default_scores

        scores = json.loads(match.group())
        logger.info(f"Scores parsed: {scores}")
        return scores

    except json.JSONDecodeError as e:
        logger.error(f"JSON parse error: {e}")
        return default_scores
    except Exception as e:
        logger.error(f"Audit exception: {type(e).__name__}: {e}")
        return default_scores


# ── Telegram Handler ───────────────────────────────────────
async def handle_audio_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message:
        return

    audio_obj = message.voice or message.audio or message.document
    if not audio_obj:
        return

    if message.document:
        mime = message.document.mime_type or ""
        if not any(t in mime for t in ["audio", "mpeg", "mp3", "wav", "ogg", "m4a", "aac"]):
            return

    timestamp     = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    group_name    = get_group_name(message)
    caption       = message.caption or message.text or ""
    client_number = extract_phone_number(caption)
    file_size     = format_file_size(getattr(audio_obj, "file_size", 0))

    logger.info(f"Audio received | Group: {group_name} | Client: {client_number}")

    status_msg = await message.reply_text(
        f"Processing...\nCaller: {group_name}\nClient: {client_number}"
    )

    try:
        Path(AUDIO_SAVE_DIR).mkdir(parents=True, exist_ok=True)

        if message.document and message.document.file_name:
            ext = message.document.file_name.rsplit(".", 1)[-1] if "." in message.document.file_name else "mp3"
        elif message.voice:
            ext = "ogg"
        else:
            ext = "mp3"

        safe_name = re.sub(r"[^\w]", "_", group_name)
        file_name = f"{timestamp.replace(':', '-').replace(' ', '_')}_{safe_name}.{ext}"
        file_path = os.path.join(AUDIO_SAVE_DIR, file_name)

        tg_file = await context.bot.get_file(audio_obj.file_id)
        await tg_file.download_to_drive(file_path)

        loop = asyncio.get_running_loop()

        # Upload to Google Drive and get a permanent shareable link
        await status_msg.edit_text(
            f"Uploading audio to Google Drive...\nCaller: {group_name}\nClient: {client_number}"
        )
        audio_url = await loop.run_in_executor(None, upload_to_drive, file_path, file_name)
        logger.info(f"Audio URL: {audio_url}")

        # ── Check for duplicate audio ──────────────────────
        await status_msg.edit_text(
            f"Checking for duplicates...\nCaller: {group_name}\nClient: {client_number}"
        )
        file_hash = await loop.run_in_executor(None, compute_hash, file_path)
        duplicate = await loop.run_in_executor(None, is_duplicate, file_hash)

        if duplicate:
            # ── DUPLICATE: log to sheet but skip transcription & audit ──
            logger.info(f"DUPLICATE audio detected! Hash: {file_hash}")

            row = [
                timestamp, group_name, client_number, audio_url, file_size,
                "",   # Transcription — empty
                "",   # Script Followed
                "",   # Greeting
                "",   # Professionalism
                "",   # Problem Resolution
                "",   # Requirement Understanding
                "",   # Closing
                "Duplicate"  # Status col M
            ]
            await loop.run_in_executor(None, write_to_sheet, row)

            await status_msg.edit_text(
                f"\u26a0\ufe0f *Duplicate Audio Detected!*\n\n"
                f"\U0001f464 *Caller:* {group_name}\n"
                f"\U0001f4f1 *Client:* {client_number}\n"
                f"\U0001f4e6 *Size:* {file_size}\n\n"
                f"\U0001f504 This exact audio file was already processed before.\n"
                f"Logged to sheet with status: *Duplicate*\n"
                f"Transcription and scoring skipped.",
                parse_mode="Markdown",
            )
            return

        # ── NEW audio: transcribe + audit ──────────────────
        # Step 1: Transcribe
        await status_msg.edit_text(
            f"Transcribing call...\nCaller: {group_name}\nClient: {client_number}"
        )
        transcription = await loop.run_in_executor(None, transcribe_audio, file_path)

        # Step 2: Audit
        await status_msg.edit_text(
            f"Auditing call quality...\nCaller: {group_name}\nClient: {client_number}"
        )
        scores = await loop.run_in_executor(None, audit_call, transcription)

        # Step 3: Save hash so future sends of same file = Duplicate
        await loop.run_in_executor(None, save_hash, file_hash)

        # Step 4: Save to Google Sheet (13 columns A-M)
        row = [
            timestamp, group_name, client_number, audio_url, file_size, transcription,
            scores.get("script_followed", 0),
            scores.get("greeting", 0),
            scores.get("professionalism", 0),
            scores.get("problem_resolution", 0),
            scores.get("requirement_understanding", 0),
            scores.get("closing", 0),
            "New"   # Status col M
        ]
        await loop.run_in_executor(None, write_to_sheet, row)

        sc = scores
        preview = transcription[:150] + ("..." if len(transcription) > 150 else "")

        await status_msg.edit_text(
            f"\u2705 *Call Logged & Audited!*\n\n"
            f"\U0001f464 *Caller:* {group_name}\n"
            f"\U0001f4f1 *Client:* {client_number}\n"
            f"\U0001f4e6 *Size:* {file_size}\n\n"
            f"\U0001f4ca *Audit Scores:*\n"
            f"  \U0001f4cb Script Followed: {sc.get('script_followed', 0)}/10\n"
            f"  \U0001f44b Greeting: {sc.get('greeting', 0)}/10\n"
            f"  \U0001f4bc Professionalism: {sc.get('professionalism', 0)}/10\n"
            f"  \U0001f527 Problem Resolution: {sc.get('problem_resolution', 0)}/10\n"
            f"  \U0001f442 Req. Understanding: {sc.get('requirement_understanding', 0)}/10\n"
            f"  \U0001f91d Closing: {sc.get('closing', 0)}/10\n\n"
            f"\U0001f4dd *Transcript:*\n_{preview}_",
            parse_mode="Markdown",
        )

    except Exception as e:
        logger.error(f"Handler error: {e}")
        await status_msg.edit_text(f"Error: {str(e)}")


# ── Start ──────────────────────────────────────────────────
def main():
    logger.info("=" * 50)
    logger.info("CALL AUDIT BOT STARTING")
    logger.info(f"Groq key loaded: {'YES - ' + GROQ_API_KEY[:20] + '...' if GROQ_API_KEY else 'NO - KEY MISSING!'}")
    logger.info(f"Duplicate hash file: {HASHES_FILE}")
    logger.info("=" * 50)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(MessageHandler(
        filters.VOICE | filters.AUDIO | filters.Document.ALL,
        handle_audio_message
    ))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
