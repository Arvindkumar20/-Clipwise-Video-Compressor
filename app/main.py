import hashlib
import io
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, HTTPException, Request, Response, Depends, Header
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from PIL import Image, ImageOps, UnidentifiedImageError

from app import auth
from app.compressor import compress_video
from app.metadata import get_video_metadata

app = FastAPI(title="Clipwise Video Compressor", description="Private, multi-user video compression", version="2.0.0")
BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
UPLOAD_DIR = BASE_DIR / "uploads"
COMPRESSED_DIR = BASE_DIR / "compressed"
PROFILE_DIR = BASE_DIR / "profile_pictures"
IMAGE_DIR = BASE_DIR / "image_outputs"
for directory in (UPLOAD_DIR, COMPRESSED_DIR, PROFILE_DIR, IMAGE_DIR):
    directory.mkdir(exist_ok=True)
ALLOWED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
DOWNLOAD_FORMATS = {
    "mp4": ("video/mp4", ["-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart"]),
    "webm": ("video/webm", ["-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0", "-c:a", "libopus"]),
    "mkv": ("video/x-matroska", ["-c:v", "libx264", "-c:a", "aac"]),
    "mov": ("video/quicktime", ["-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart"]),
    "avi": ("video/x-msvideo", ["-c:v", "mpeg4", "-q:v", "5", "-c:a", "libmp3lame", "-q:a", "4"]),
}
IMAGE_OUTPUT_FORMATS = {
    "jpg": ("JPEG", "image/jpeg"),
    "jpeg": ("JPEG", "image/jpeg"),
    "png": ("PNG", "image/png"),
    "webp": ("WEBP", "image/webp"),
    "gif": ("GIF", "image/gif"),
    "bmp": ("BMP", "image/bmp"),
    "tif": ("TIFF", "image/tiff"),
    "tiff": ("TIFF", "image/tiff"),
}
MAX_IMAGE_SIZE = 25 * 1024 * 1024
Image.MAX_IMAGE_PIXELS = 40_000_000
MAX_FILE_SIZE = 500 * 1024 * 1024
COOKIE_NAME = "clipwise_session"
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
FILE_ID_RE = re.compile(r"^[a-f0-9]{32}$")
compression_progress = {}
compression_progress_lock = threading.Lock()
logger = logging.getLogger(__name__)
auth.init_db()


@app.middleware("http")
async def validate_browser_origin(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin:
            from urllib.parse import urlparse
            parsed = urlparse(origin)
            if parsed.netloc.lower() != request.headers.get("host", "").lower():
                return Response("Cross-origin request rejected", status_code=403)
    return await call_next(request)


class Credentials(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    email: str = Field(max_length=254)
    password: str = Field(min_length=10, max_length=128)


class LoginData(BaseModel):
    login: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class OtpData(BaseModel):
    email: str
    code: str = Field(pattern=r"^\d{6}$")


class ProfileData(BaseModel):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")


class EmailRequest(BaseModel):
    email: str = Field(max_length=254)
    current_password: str = Field(min_length=1, max_length=128)


class PasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)


class PasswordConfirm(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")
    new_password: str = Field(min_length=10, max_length=128)


class AccountDelete(BaseModel):
    password: str = Field(min_length=1, max_length=128)


def current_user(request: Request):
    user = auth.get_session_user(request.cookies.get(COOKIE_NAME))
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in to continue.")
    return user


def safe_email(email):
    value = email.strip().lower()
    if len(value) > 254 or not EMAIL_RE.match(value):
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    return value


def send_otp(user_id, purpose, email):
    try:
        auth.create_otp(user_id, purpose, email)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def check_otp(user_id, purpose, code, target=None):
    entry = auth.consume_otp(user_id, purpose, code, target)
    if not entry:
        raise HTTPException(status_code=400, detail="That code is invalid or expired. Request a new code.")
    return entry


def set_session(response, token):
    response.set_cookie(COOKIE_NAME, token, max_age=14 * 24 * 3600, httponly=True,
      secure=os.getenv("COOKIE_SECURE", "0").lower() in {"1", "true", "yes"}, samesite="lax", path="/")


def user_file(user_id, file_id):
    if not FILE_ID_RE.fullmatch(file_id):
        raise HTTPException(status_code=404, detail="Video not found.")
    with auth.db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE file_id=? AND user_id=?", (file_id, user_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Video not found.")
    return dict(row)


def user_image(user_id, image_id):
    if not FILE_ID_RE.fullmatch(image_id):
        raise HTTPException(status_code=404, detail="Image not found.")
    with auth.db() as conn:
        row = conn.execute("SELECT * FROM image_jobs WHERE image_id=? AND user_id=?", (image_id, user_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Image not found.")
    return dict(row)


def set_compression_progress(user_id, task_id, **state):
    with compression_progress_lock:
        compression_progress[(user_id, task_id)] = {**state, "updated_at": time.monotonic()}


def unlink_with_retries(path, attempts=6):
    """Remove a failed conversion artifact without hiding the real error."""
    last_error = None
    for attempt in range(attempts):
        try:
            path.unlink(missing_ok=True)
            return True
        except PermissionError as error:
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(0.1 * (attempt + 1))
        except OSError as error:
            logger.warning("Could not remove conversion artifact %s: %s", path, error)
            return False
    logger.warning("Could not remove locked conversion artifact %s after retries: %s", path, last_error)
    return False


async def cleanup_failed_conversion(file_id, user_id, *paths):
    try:
        with auth.db() as conn:
            conn.execute("DELETE FROM jobs WHERE file_id=? AND user_id=? AND compressed_size=0", (file_id, user_id))
    except Exception:
        logger.exception("Could not remove pending conversion record %s", file_id)
    for path in paths:
        await run_in_threadpool(unlink_with_retries, path)


@app.get("/compress/progress/{task_id}")
def get_compression_progress(task_id: str, user=Depends(current_user)):
    if not FILE_ID_RE.fullmatch(task_id):
        raise HTTPException(status_code=404, detail="Compression task not found.")
    key = (user["id"], task_id)
    now = time.monotonic()
    with compression_progress_lock:
        expired = [k for k, value in compression_progress.items() if now - value["updated_at"] > 900]
        for old_key in expired:
            compression_progress.pop(old_key, None)
        state = compression_progress.get(key)
    if not state:
        raise HTTPException(status_code=404, detail="Compression task not found.")
    return {"stage": state["stage"], "progress": state["progress"], "message": state["message"]}


@app.get("/", include_in_schema=False)
def web_app():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api")
def api_info():
    return {"message": "Clipwise API is running", "version": "2.0.0"}


@app.get("/health")
def health_check():
    return {"status": "healthy"}


@app.post("/auth/register")
async def register(data: Credentials):
    username = data.username.strip()
    email = safe_email(data.email)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
        raise HTTPException(status_code=400, detail="Username must be 3–32 characters: letters, numbers, dot, underscore or hyphen.")
    if len(data.password) < 10 or not any(c.isalpha() for c in data.password) or not any(c.isdigit() for c in data.password):
        raise HTTPException(status_code=400, detail="Password must be at least 10 characters and include a letter and a number.")
    user_id = uuid.uuid4().hex
    try:
        with auth.db() as conn:
            conn.execute("INSERT INTO users(id,username,email,password_hash,created_at,updated_at) VALUES(?,?,?,?,?,?)",
              (user_id, username, email, auth.password_hash(data.password), auth.timestamp(), auth.timestamp()))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="That username or email is already registered.") from exc
    try:
        send_otp(user_id, "verify_email", email)
    except HTTPException:
        # Do not leave an account that cannot receive its verification code.
        with auth.db() as conn:
            conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        raise
    return {"message": "Verification code sent to your email.", "email": email}


@app.post("/auth/resend-verification")
def resend_verification(data: dict):
    email = safe_email(str(data.get("email", "")))
    with auth.db() as conn:
        row = conn.execute("SELECT id FROM users WHERE email=? AND email_verified=0", (email,)).fetchone()
    if row:
        send_otp(row["id"], "verify_email", email)
    return {"message": "If that account needs verification, a code has been sent."}


@app.post("/auth/verify-email")
def verify_email(data: OtpData, response: Response):
    email = safe_email(data.email)
    with auth.db() as conn:
        user = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    if not user:
        raise HTTPException(status_code=400, detail="Invalid or expired verification code.")
    check_otp(user["id"], "verify_email", data.code, email)
    with auth.db() as conn:
        conn.execute("UPDATE users SET email_verified=1,updated_at=? WHERE id=?", (auth.timestamp(), user["id"]))
    token = auth.new_session(user["id"])
    set_session(response, token)
    return {"message": "Email verified.", "user": auth.get_session_user(token)}


@app.post("/auth/login")
def login(data: LoginData, request: Request, response: Response):
    login_value = data.login.strip()
    throttle_key = hashlib.sha256(f"{request.client.host if request.client else 'unknown'}:{login_value.lower()}".encode()).hexdigest()
    if auth.login_throttled(throttle_key):
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Wait 15 minutes and try again.")
    with auth.db() as conn:
        user = conn.execute("SELECT * FROM users WHERE username=? OR email=?", (login_value, login_value.lower())).fetchone()
    if not user or not auth.check_password(data.password, user["password_hash"]):
        auth.record_login_failure(throttle_key)
        raise HTTPException(status_code=401, detail="Email/username or password is incorrect.")
    if not user["email_verified"]:
        raise HTTPException(status_code=403, detail="Verify your email before signing in.")
    auth.clear_login_failures(throttle_key)
    token = auth.new_session(user["id"])
    set_session(response, token)
    return {"user": auth.get_session_user(token)}


@app.post("/auth/logout")
def logout(request: Request, response: Response):
    auth.delete_session(request.cookies.get(COOKIE_NAME))
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, samesite="lax")
    return {"message": "Signed out."}


@app.get("/auth/me")
def me(request: Request):
    user = auth.get_session_user(request.cookies.get(COOKIE_NAME))
    return {"user": user}


@app.get("/history")
def history(user=Depends(current_user)):
    with auth.db() as conn:
        rows = conn.execute("SELECT file_id,original_filename,original_size,compressed_size,crf,created_at FROM jobs WHERE user_id=? AND compressed_size>0 ORDER BY created_at DESC", (user["id"],)).fetchall()
    return [{"file_id": r["file_id"], "filename": r["original_filename"], "original_size_mb": round(r["original_size"]/1048576,2),
      "compressed_size_mb": round(r["compressed_size"]/1048576,2), "size_reduction_percent": round((r["original_size"]-r["compressed_size"])*100/r["original_size"],2),
      "crf": r["crf"], "created_at": r["created_at"], "download_url": f"/download/{r['file_id']}",
      "original_url": f"/videos/{r['file_id']}/original", "compressed_url": f"/videos/{r['file_id']}/compressed",
      "original_available": (UPLOAD_DIR / f"{r['file_id']}{Path(r['original_filename']).suffix.lower()}").is_file()} for r in rows]


@app.put("/profile")
def update_profile(data: ProfileData, user=Depends(current_user)):
    with auth.db() as conn:
        try:
            conn.execute("UPDATE users SET username=?,updated_at=? WHERE id=?", (data.username.strip(), auth.timestamp(), user["id"]))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="That username is already in use.") from exc
    return {"user": public_user(user["id"])}


def public_user(user_id):
    with auth.db() as conn:
        row = conn.execute("SELECT id,username,email,email_verified,profile_picture,created_at,(SELECT COUNT(*) FROM jobs WHERE user_id=users.id) AS job_count FROM users WHERE id=?", (user_id,)).fetchone()
    return dict(row) if row else None


@app.post("/profile/email/request")
def request_email_change(data: EmailRequest, user=Depends(current_user)):
    email = safe_email(data.email)
    with auth.db() as conn:
        row = conn.execute("SELECT password_hash,email FROM users WHERE id=?", (user["id"],)).fetchone()
        existing = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    if not auth.check_password(data.current_password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")
    if email == row["email"].lower():
        raise HTTPException(status_code=400, detail="That is already your email address.")
    if existing:
        raise HTTPException(status_code=409, detail="That email is already in use.")
    send_otp(user["id"], "change_email", email)
    return {"message": "A confirmation code was sent to the new email address."}


@app.post("/profile/email/confirm")
def confirm_email_change(data: OtpData, user=Depends(current_user)):
    email = safe_email(data.email)
    check_otp(user["id"], "change_email", data.code, email)
    try:
        with auth.db() as conn:
            conn.execute("UPDATE users SET email=?,updated_at=? WHERE id=?", (email, auth.timestamp(), user["id"]))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="That email is already in use.") from exc
    return {"user": public_user(user["id"]), "message": "Email address updated."}


@app.post("/profile/password/request")
def request_password_change(data: PasswordRequest, user=Depends(current_user)):
    with auth.db() as conn:
        row = conn.execute("SELECT email,password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
    if not auth.check_password(data.current_password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")
    send_otp(user["id"], "change_password", row["email"])
    return {"message": "A password confirmation code was sent to your registered email."}


@app.post("/profile/password/confirm")
def confirm_password_change(data: PasswordConfirm, user=Depends(current_user)):
    if not any(c.isalpha() for c in data.new_password) or not any(c.isdigit() for c in data.new_password):
        raise HTTPException(status_code=400, detail="Password must include a letter and a number.")
    check_otp(user["id"], "change_password", data.code)
    with auth.db() as conn:
        conn.execute("UPDATE users SET password_hash=?,updated_at=? WHERE id=?", (auth.password_hash(data.new_password), auth.timestamp(), user["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
    return {"message": "Password changed. Please sign in again."}


@app.post("/profile/picture")
async def update_picture(file: UploadFile = File(...), user=Depends(current_user)):
    types = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
    ext = types.get(file.content_type or "")
    if not ext:
        raise HTTPException(status_code=400, detail="Choose a JPG, PNG or WebP image.")
    content = await file.read(2 * 1024 * 1024 + 1)
    await file.close()
    if len(content) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Profile images must be 2 MB or smaller.")
    signatures = {".jpg": content.startswith(b"\xff\xd8\xff"), ".png": content.startswith(b"\x89PNG\r\n\x1a\n"), ".webp": content.startswith(b"RIFF") and content[8:12] == b"WEBP"}
    if not signatures[ext]:
        raise HTTPException(status_code=400, detail="The uploaded file is not a valid image of that type.")
    filename = f"{user['id']}{ext}"
    for old in PROFILE_DIR.glob(f"{user['id']}.*"):
        old.unlink(missing_ok=True)
    (PROFILE_DIR / filename).write_bytes(content)
    with auth.db() as conn:
        conn.execute("UPDATE users SET profile_picture=?,updated_at=? WHERE id=?", (filename, auth.timestamp(), user["id"]))
    return {"user": public_user(user["id"])}


@app.delete("/profile/picture")
def delete_picture(user=Depends(current_user)):
    for old in PROFILE_DIR.glob(f"{user['id']}.*"):
        old.unlink(missing_ok=True)
    with auth.db() as conn:
        conn.execute("UPDATE users SET profile_picture=NULL,updated_at=? WHERE id=?", (auth.timestamp(), user["id"]))
    return {"user": public_user(user["id"])}


@app.get("/profile/pictures/{filename}")
def profile_picture(filename: str, user=Depends(current_user)):
    if not re.fullmatch(r"[a-f0-9]{32}\.(jpg|png|webp)", filename):
        raise HTTPException(status_code=404, detail="Profile image not found.")
    path = PROFILE_DIR / filename
    if not filename.startswith(f"{user['id']}.") or not path.is_file():
        raise HTTPException(status_code=404, detail="Profile image not found.")
    return FileResponse(path)


@app.delete("/profile")
def delete_account(data: AccountDelete, request: Request, response: Response, user=Depends(current_user)):
    with auth.db() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
        jobs = conn.execute("SELECT file_id,original_filename FROM jobs WHERE user_id=?", (user["id"],)).fetchall()
        image_jobs = conn.execute("SELECT image_id,output_filename FROM image_jobs WHERE user_id=?", (user["id"],)).fetchall()
    if not auth.check_password(data.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Password is incorrect.")
    for job in jobs:
        (UPLOAD_DIR / f"{job['file_id']}{Path(job['original_filename']).suffix.lower()}").unlink(missing_ok=True)
        (COMPRESSED_DIR / f"{job['file_id']}.mp4").unlink(missing_ok=True)
    for image_job in image_jobs:
        (IMAGE_DIR / image_job["output_filename"]).unlink(missing_ok=True)
    for pic in PROFILE_DIR.glob(f"{user['id']}.*"):
        pic.unlink(missing_ok=True)
    with auth.db() as conn:
        conn.execute("DELETE FROM users WHERE id=?", (user["id"],))
    auth.delete_session(request.cookies.get(COOKIE_NAME))
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, samesite="lax")
    return {"message": "Your account and stored conversion files have been deleted."}


@app.post("/compress")
async def upload_and_compress(request: Request, file: UploadFile = File(...), crf: int = 28,
                              task_id: str | None = Header(default=None, alias="X-Compression-Id"),
                              user=Depends(current_user)):
    extension = Path(file.filename or "").suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Unsupported video format.")
    if not 18 <= crf <= 35:
        raise HTTPException(status_code=400, detail="CRF must be between 18 and 35.")
    file_id = uuid.uuid4().hex
    task_id = task_id or uuid.uuid4().hex
    if not FILE_ID_RE.fullmatch(task_id):
        raise HTTPException(status_code=400, detail="Invalid compression task ID.")
    set_compression_progress(user["id"], task_id, stage="uploading", progress=0, message="Upload received · preparing video")
    input_path, output_path = UPLOAD_DIR / f"{file_id}{extension}", COMPRESSED_DIR / f"{file_id}.mp4"
    original_size = 0
    try:
        with input_path.open("wb") as video:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                original_size += len(chunk)
                if original_size > MAX_FILE_SIZE:
                    raise HTTPException(status_code=413, detail="Maximum file size is 500 MB.")
                video.write(chunk)
        if not original_size:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        safe_filename = Path(file.filename or "video").name.replace("\x00", "")[:180]
        # Reserve the file ID before encoding so interruptions cannot leave
        # stored video files without an owner or filename in the database.
        with auth.db() as conn:
            conn.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (file_id, user["id"], safe_filename,
              original_size, 0, crf, auth.timestamp()))
        set_compression_progress(user["id"], task_id, stage="compressing", progress=0, message="Starting video compression")
        await run_in_threadpool(
            compress_video, str(input_path), str(output_path), crf,
            lambda value: set_compression_progress(
                user["id"], task_id, stage="compressing", progress=value,
                message="Compressing video · optimizing picture and sound"
            )
        )
        compressed_size = output_path.stat().st_size
        if compressed_size <= 0:
            raise RuntimeError("FFmpeg produced an empty output file.")
        with auth.db() as conn:
            updated = conn.execute("UPDATE jobs SET compressed_size=? WHERE file_id=? AND user_id=?",
              (compressed_size, file_id, user["id"]))
            if updated.rowcount != 1:
                raise RuntimeError("The conversion record could not be saved.")
        reduction = (original_size - compressed_size) * 100 / original_size
        set_compression_progress(user["id"], task_id, stage="complete", progress=100, message="Your compressed video is ready")
        return {"message": "Video compressed successfully", "file_id": file_id,
          "original_size_mb": round(original_size / 1048576, 2), "compressed_size_mb": round(compressed_size / 1048576, 2),
          "size_reduction_percent": round(reduction, 2), "download_url": f"/download/{file_id}",
          "original_url": f"/videos/{file_id}/original", "compressed_url": f"/videos/{file_id}/compressed",
          "filename": safe_filename}
    except HTTPException:
        set_compression_progress(user["id"], task_id, stage="failed", progress=0, message="Compression could not be completed")
        await cleanup_failed_conversion(file_id, user["id"], output_path, input_path)
        raise
    except Exception as error:
        logger.exception("Compression failed for task %s and file %s", task_id, file_id)
        set_compression_progress(user["id"], task_id, stage="failed", progress=0, message="Compression failed · check the error below")
        await cleanup_failed_conversion(file_id, user["id"], output_path, input_path)
        raise HTTPException(status_code=500, detail=f"Compression failed: {error}") from error
    finally:
        await file.close()


@app.get("/videos/{file_id}/{variant}")
def stream_video(file_id: str, variant: str, user=Depends(current_user)):
    job = user_file(user["id"], file_id)
    if variant == "original":
        path = UPLOAD_DIR / f"{file_id}{Path(job['original_filename']).suffix.lower()}"
        media_type = "video/" + Path(job["original_filename"]).suffix.lower().lstrip(".")
        if media_type == "video/mkv":
            media_type = "video/x-matroska"
    elif variant == "compressed":
        path = COMPRESSED_DIR / f"{file_id}.mp4"
        media_type = "video/mp4"
    else:
        raise HTTPException(status_code=404, detail="Video not found.")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="This video file is no longer stored.")
    return FileResponse(path, media_type=media_type)


@app.post("/images/resize")
def resize_image(
    file: UploadFile = File(...),
    width: int = 1920,
    height: int = 1920,
    quality: int = 85,
    format: str = "webp",
    user=Depends(current_user),
):
    if not 1 <= width <= 12000 or not 1 <= height <= 12000:
        raise HTTPException(status_code=400, detail="Width and height must each be between 1 and 12,000 pixels.")
    if not 1 <= quality <= 100:
        raise HTTPException(status_code=400, detail="Quality must be between 1 and 100.")
    output_format = IMAGE_OUTPUT_FORMATS.get(format.lower().lstrip("."))
    if not output_format:
        raise HTTPException(status_code=400, detail="Choose JPG, PNG, WebP, GIF, BMP or TIFF as the output format.")
    image_data = file.file.read(MAX_IMAGE_SIZE + 1)
    original_name = Path(file.filename or "image").name
    file.file.close()
    if len(image_data) > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=413, detail="Images must be 25 MB or smaller.")
    if not image_data:
        raise HTTPException(status_code=400, detail="The uploaded image is empty.")

    try:
        with Image.open(io.BytesIO(image_data)) as source:
            source.seek(0)  # Animated inputs are resized from their first frame.
            image = ImageOps.exif_transpose(source).copy()
            source_width, source_height = image.size
            image.thumbnail((width, height), Image.Resampling.LANCZOS)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise HTTPException(status_code=400, detail="That image is invalid, unsupported or too large to process safely.") from exc

    pil_format, media_type = output_format
    if pil_format == "JPEG":
        if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
            image = image.convert("RGBA")
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.getchannel("A"))
            image = background
        else:
            image = image.convert("RGB")
    elif pil_format == "WEBP" and image.mode not in {"RGB", "RGBA"}:
        image = image.convert("RGBA" if "transparency" in image.info else "RGB")
    elif pil_format == "GIF":
        image = image.convert("RGB").quantize(colors=max(2, round(quality * 2.56)))
    elif pil_format == "BMP" and image.mode not in {"RGB", "RGBA"}:
        image = image.convert("RGB")

    output = io.BytesIO()
    save_options = {"quality": quality}
    if pil_format == "JPEG":
        save_options.update(optimize=True, progressive=True)
    elif pil_format == "WEBP":
        save_options.update(method=5)
    elif pil_format == "PNG":
        save_options.pop("quality")
        save_options.update(optimize=True, compress_level=round((100 - quality) * 9 / 99))
    elif pil_format == "GIF":
        save_options.pop("quality")
        save_options.update(optimize=True)
    elif pil_format == "TIFF":
        save_options.pop("quality")
        save_options.update(compression="tiff_lzw")
    elif pil_format == "BMP":
        save_options.pop("quality")
    try:
        image.save(output, format=pil_format, **save_options)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Could not encode this image in the selected format.") from exc

    extension = "jpg" if pil_format == "JPEG" else "tiff" if pil_format == "TIFF" else format.lower().lstrip(".")
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(original_name).stem).strip("._-")[:120] or "image"
    download_name = f"{safe_stem}_resized.{extension}"
    image_id = uuid.uuid4().hex
    output_filename = f"{image_id}.{extension}"
    output_path = IMAGE_DIR / output_filename
    output_bytes = output.getvalue()
    try:
        output_path.write_bytes(output_bytes)
        with auth.db() as conn:
            conn.execute(
                """INSERT INTO image_jobs
                   (image_id,user_id,original_filename,output_filename,output_format,original_size,output_size,
                    original_width,original_height,output_width,output_height,quality,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (image_id, user["id"], original_name[:180], output_filename, extension, len(image_data), len(output_bytes),
                 source_width, source_height, image.width, image.height, quality, auth.timestamp()),
            )
    except Exception as exc:
        output_path.unlink(missing_ok=True)
        logger.exception("Could not save image conversion %s", image_id)
        raise HTTPException(status_code=500, detail="Image was processed but could not be saved to your history.") from exc
    return {
        "image_id": image_id,
        "filename": download_name,
        "format": extension,
        "original_size_bytes": len(image_data),
        "output_size_bytes": len(output_bytes),
        "original_width": source_width,
        "original_height": source_height,
        "output_width": image.width,
        "output_height": image.height,
        "quality": quality,
        "preview_url": f"/images/{image_id}/preview",
        "download_url": f"/images/{image_id}/download",
    }


@app.get("/image-history")
def image_history(user=Depends(current_user)):
    with auth.db() as conn:
        rows = conn.execute(
            """SELECT image_id,original_filename,output_filename,output_format,original_size,output_size,
                      original_width,original_height,output_width,output_height,quality,created_at
               FROM image_jobs WHERE user_id=? ORDER BY created_at DESC""",
            (user["id"],),
        ).fetchall()
    return [{
        "image_id": row["image_id"], "filename": row["original_filename"],
        "output_filename": row["output_filename"], "format": row["output_format"],
        "original_size_bytes": row["original_size"], "output_size_bytes": row["output_size"],
        "original_width": row["original_width"], "original_height": row["original_height"],
        "output_width": row["output_width"], "output_height": row["output_height"],
        "quality": row["quality"], "created_at": row["created_at"],
        "preview_url": f"/images/{row['image_id']}/preview",
        "download_url": f"/images/{row['image_id']}/download",
    } for row in rows if (IMAGE_DIR / row["output_filename"]).is_file()]


@app.get("/images/{image_id}/preview")
def preview_image(image_id: str, user=Depends(current_user)):
    job = user_image(user["id"], image_id)
    path = IMAGE_DIR / job["output_filename"]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Image file is no longer stored.")
    media_type = IMAGE_OUTPUT_FORMATS.get(job["output_format"], (None, "application/octet-stream"))[1]
    return FileResponse(path, media_type=media_type)


@app.get("/images/{image_id}/download")
def download_image(image_id: str, user=Depends(current_user)):
    job = user_image(user["id"], image_id)
    path = IMAGE_DIR / job["output_filename"]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Image file is no longer stored.")
    media_type = IMAGE_OUTPUT_FORMATS.get(job["output_format"], (None, "application/octet-stream"))[1]
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(job["original_filename"]).stem).strip("._-")[:120] or "image"
    return FileResponse(path, media_type=media_type,
                        filename=f"{safe_stem}_resized.{job['output_format']}")


@app.delete("/images/{image_id}")
def delete_image(image_id: str, user=Depends(current_user)):
    job = user_image(user["id"], image_id)
    with auth.db() as conn:
        conn.execute("DELETE FROM image_jobs WHERE image_id=? AND user_id=?", (image_id, user["id"]))
    (IMAGE_DIR / job["output_filename"]).unlink(missing_ok=True)
    return {"message": "Image conversion deleted."}


@app.get("/download/{file_id}")
def download_video(file_id: str, format: str = "mp4", user=Depends(current_user)):
    job = user_file(user["id"], file_id)
    source_path = COMPRESSED_DIR / f"{file_id}.mp4"
    if not source_path.is_file():
        raise HTTPException(status_code=404, detail="Compressed video not found.")
    format = format.lower().lstrip(".")
    if format not in DOWNLOAD_FORMATS:
        raise HTTPException(status_code=400, detail="Choose MP4, WebM, MKV, MOV or AVI.")
    media_type, codec_args = DOWNLOAD_FORMATS[format]
    download_name = Path(job["original_filename"]).stem + f"_compressed.{format}"
    if format == "mp4":
        return FileResponse(source_path, media_type=media_type, filename=download_name)

    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=503, detail="Video format conversion is unavailable because FFmpeg is not installed.")
    output_path = COMPRESSED_DIR / f"{uuid.uuid4().hex}.{format}"
    try:
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(source_path), *codec_args, str(output_path)],
            capture_output=True, text=True, timeout=1800,
        )
        if result.returncode != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
            raise RuntimeError(result.stderr[-1500:] or "FFmpeg could not convert this video.")
    except subprocess.TimeoutExpired as exc:
        output_path.unlink(missing_ok=True)
        raise HTTPException(status_code=504, detail="Format conversion took too long. Try a shorter video or MP4.") from exc
    except Exception as exc:
        output_path.unlink(missing_ok=True)
        logger.exception("Download conversion failed for %s as %s", file_id, format)
        raise HTTPException(status_code=500, detail=f"Could not convert video to {format.upper()}: {exc}") from exc
    return FileResponse(output_path, media_type=media_type, filename=download_name,
                        background=BackgroundTask(output_path.unlink, missing_ok=True))


@app.delete("/videos/{file_id}")
def delete_video(file_id: str, user=Depends(current_user)):
    job = user_file(user["id"], file_id)
    with auth.db() as conn:
        conn.execute("DELETE FROM jobs WHERE file_id=? AND user_id=?", (file_id, user["id"]))
    (COMPRESSED_DIR / f"{file_id}.mp4").unlink(missing_ok=True)
    (UPLOAD_DIR / f"{file_id}{Path(job['original_filename']).suffix.lower()}").unlink(missing_ok=True)
    return {"message": "Conversion and stored video deleted."}


@app.get("/metadata/{file_id}")
def video_metadata(file_id: str, user=Depends(current_user)):
    user_file(user["id"], file_id)
    path = COMPRESSED_DIR / f"{file_id}.mp4"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Video not found.")
    try:
        return get_video_metadata(str(path))
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Unable to read video metadata.") from exc


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
