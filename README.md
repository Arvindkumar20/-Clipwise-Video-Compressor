# Clipwise

**A simple, account-based workspace for compressing videos and resizing images.**

Clipwise has separate video and image tools. Videos can be compressed and compared before downloading; images can be resized, adjusted for quality and downloaded in a chosen format.

> Supported input formats: MP4, MOV, MKV, AVI and WebM · Maximum upload: 500 MB

## Contents

- [What Clipwise does](#what-clipwise-does)
- [How it works](#how-it-works)
- [Technology](#technology)
- [Project layout](#project-layout)
- [Run locally](#run-locally)
- [Configuration](#configuration)
- [Account and file safety](#account-and-file-safety)
- [API overview](#api-overview)
- [Development notes](#development-notes)
- [Troubleshooting](#troubleshooting)
- [Contributing](#contributing)
- [License](#license)

## What Clipwise does

- Compresses video to H.264 MP4 with FFmpeg.
- Lets users download the compressed video as MP4, WebM, MKV, MOV or AVI.
- Resizes JPG, PNG, WebP, GIF, BMP and TIFF images while preserving aspect ratio.
- Lets users set maximum image dimensions, adjust output quality and download as JPG, PNG, WebP, GIF, BMP or TIFF.
- Offers quality presets and a fine-tuning CRF slider.
- Shows upload and encode progress, elapsed time and useful error messages.
- Keeps the original beside the compressed copy so the user can compare them.
- Records filename, original and compressed sizes, CRF setting and conversion time.
- Provides account-protected playback, downloads, conversion deletion and profile settings.
- Accepts JPG, PNG and WebP profile pictures up to 2 MB.

Image uploads are limited to 25 MB and 40 megapixels. Animated image uploads use their first frame. Completed image results are stored in the signed-in user's image history. PNG, BMP and TIFF are lossless, so their quality setting affects file size rather than visual detail.

Compression results depend on the source video and quality setting. Some sources may produce a larger output; Clipwise reports the actual size change instead of promising a fixed reduction.

## How it works

```mermaid
flowchart LR
    B[Browser workspace] -->|Multipart upload| A[FastAPI]
    A -->|Stream in 1 MB chunks| U[Original video storage]
    A -->|Reserve conversion ID| D[(SQLite)]
    U --> P[ffprobe reads duration]
    P --> F[FFmpeg encodes H.264 and AAC]
    F --> C[Compressed MP4 storage]
    F -->|Progress updates| A
    A -->|Save final sizes and status| D
    A --> R[Preview and download URLs]
    R --> B
```

### A conversion, step by step

1. The signed-in user selects a supported video. The browser displays its filename, format and size before upload.
2. The browser sends the file as multipart form data and reports upload progress.
3. FastAPI validates the extension and CRF range, then writes the upload in 1 MB chunks. The server enforces the 500 MB limit while reading.
4. Clipwise creates a unique conversion ID and reserves its owner, original filename and size in SQLite before encoding. This ties stored files to the account even if the process stops during a conversion.
5. `ffprobe` reads the source duration. FFmpeg encodes video with `libx264`, the selected CRF and the `medium` preset; audio is encoded as AAC at 128 kb/s. `+faststart` moves MP4 metadata forward to support faster playback startup.
6. FFmpeg progress is read from its progress output while diagnostic output is drained separately, so a full error pipe cannot stall the encode. Unavailable timestamp samples such as `N/A` are ignored; they do not stop a valid conversion.
7. After FFmpeg exits successfully, the compressed size is saved to SQLite. The response includes protected URLs for previewing the original and compressed files and downloading the MP4.
8. The browser refreshes the history list. Failed conversions show an error and keep the selected local file available for retry.

### Quality settings

Clipwise uses FFmpeg's CRF control for H.264. Lower CRF values favor image quality and usually produce larger files; higher values apply stronger compression. The result also depends on the source codec, resolution, motion and detail.

| Preset | CRF | Intended trade-off |
| --- | ---: | --- |
| Best quality | 22 | Retain more visual detail; output may be larger |
| Balanced | 28 | A general starting point |
| Smaller file | 33 | Stronger compression; more visible quality loss is possible |
| Fine-tune | 18–35 | Choose a value between the presets |

The source video is retained alongside its compressed copy so users can make the final quality decision themselves.

## Technology

| Area | Technology | Role |
| --- | --- | --- |
| User interface | HTML, CSS and vanilla JavaScript | Responsive landing page, authentication screens and workspace; no JavaScript build step |
| Web application | FastAPI, Starlette and Pydantic | HTTP routes, request validation, sessions and file responses |
| Video processing | FFmpeg and ffprobe | H.264/AAC encoding, source duration and media metadata |
| Image processing | Pillow | Image decoding, resizing, orientation correction and output encoding |
| Database | SQLite | Accounts, sessions, email codes and conversion history |
| Background work | Starlette thread pool | Runs the blocking FFmpeg process without blocking the async upload route |
| Email | Python `smtplib` | Delivers verification and account-change codes through SMTP |

## Project layout

```text
.
├── app/
│   ├── main.py           # FastAPI routes, upload flow and account-scoped file access
│   ├── auth.py           # SQLite schema, passwords, sessions, OTP and email delivery
│   ├── compressor.py     # ffprobe duration lookup and FFmpeg process/progress handling
│   ├── metadata.py       # Video metadata extraction with ffprobe
│   └── static/
│       └── index.html    # Landing page, sign-in UI and authenticated workspace
├── uploads/              # Original videos (created automatically)
├── compressed/           # Encoded MP4 videos (created automatically)
├── image_outputs/        # Resized image results (created automatically)
├── profile_pictures/     # Account profile images (created automatically)
├── clipwise.sqlite3      # SQLite database (created automatically)
├── .env.example          # SMTP and cookie configuration template
├── requirements.txt      # Python runtime dependencies
├── .gitignore            # Excludes secrets, databases, media and local environments
├── LICENSE               # MIT License
└── README.md
```

## Run locally

### Requirements

- Python 3.10 or newer
- FFmpeg **and** ffprobe available on `PATH`
- An SMTP account to send registration and account-change verification codes

Check the media tools before starting:

```bash
ffmpeg -version
ffprobe -version
```

### 1. Prepare a local checkout

Clone or download the repository, then open a terminal in its project directory. Create a virtual environment:

```bash
python -m venv .venv
```

Activate it on Windows PowerShell:

```powershell
.\.venv\Scripts\Activate.ps1
```

On macOS or Linux:

```bash
source .venv/bin/activate
```

### 2. Install Python dependencies

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

The runtime dependencies are FastAPI, Uvicorn and `python-multipart` (needed for browser video and profile-picture uploads). FastAPI installs Pydantic and Starlette as dependencies.

### 3. Configure email and cookies

Copy `.env.example` to `.env`, then set the SMTP values for an email account you control. Email is needed for registration verification and account email/password changes.

```powershell
Copy-Item .env.example .env
```

On macOS or Linux:

```bash
cp .env.example .env
```

Generate a private OTP pepper and put the result in `.env` as `OTP_PEPPER`:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Keep `.env` private. For local HTTP development, `COOKIE_SECURE=0` is appropriate. When serving the app over HTTPS, set `COOKIE_SECURE=1` so the session cookie is sent only over HTTPS.

### 4. Start the app

```bash
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. FastAPI's interactive API reference is available at <http://127.0.0.1:8000/docs>.

The database tables are initialized at startup, and storage folders are created automatically. The first account must verify its email before it can sign in.

## Configuration

| Variable | Purpose | Local development |
| --- | --- | --- |
| `SMTP_HOST` | SMTP server hostname | Required to deliver codes |
| `SMTP_PORT` | SMTP server port | Defaults to `587` |
| `SMTP_USERNAME` | SMTP login name | Provider-dependent |
| `SMTP_PASSWORD` | SMTP password or app password | Keep private |
| `SMTP_FROM` | Sender address, for example `Clipwise <no-reply@example.com>` | Required |
| `SMTP_STARTTLS` | Upgrade a plain SMTP connection with STARTTLS | Defaults to `1` |
| `SMTP_USE_SSL` | Use implicit TLS instead of STARTTLS | Defaults to `0` |
| `OTP_PEPPER` | Secret used to HMAC one-time-code hashes | Required for email codes |
| `COOKIE_SECURE` | Mark the session cookie HTTPS-only | `0` for local HTTP; `1` for HTTPS |

## Account and file safety

- Passwords are stored as salted `scrypt` hashes.
- Random session tokens are stored in SQLite as SHA-256 hashes and sent to the browser in an HTTP-only, `SameSite=Lax` cookie.
- Email verification codes expire after 10 minutes, are stored as HMAC hashes, and have a limited number of attempts.
- Login failures are rate-limited by an account/IP-derived key.
- Video, image and profile-picture endpoints check the signed-in user before serving or deleting files.
- Conversion filenames on disk use random IDs rather than the uploaded filename. Uploads are size-limited and accepted only for the supported extensions.
- Account deletion removes the account, sessions, profile picture, conversion rows and associated media files.

Video and profile files are stored on the server's filesystem; this project does not encrypt media at rest or use cloud object storage. Use HTTPS for remote deployments, keep `.env` and the SQLite database private, back up the database and media folders together, and set appropriate upload/time limits on any reverse proxy.

## API overview

All account and video routes require the session cookie unless noted.

| Route | Purpose |
| --- | --- |
| `GET /` | Serve the public landing page and browser app |
| `GET /health` | Basic health check |
| `GET /api` | API version information |
| `POST /auth/register` | Create an account and send an email verification code |
| `POST /auth/verify-email` | Verify the email and sign in |
| `POST /auth/login` / `POST /auth/logout` | Start or end a session |
| `GET /auth/me` | Return the current user, or `null` when signed out |
| `POST /compress?crf=28` | Upload and compress a video; task ID is passed in `X-Compression-Id` |
| `GET /compress/progress/{task_id}` | Read progress for the signed-in user's active conversion |
| `GET /history` | List completed conversions for the signed-in user |
| `GET /image-history` | List resized images saved by the signed-in user |
| `GET /videos/{file_id}/original` | Stream the original video |
| `GET /videos/{file_id}/compressed` | Stream the compressed video |
| `GET /download/{file_id}?format=mp4` | Download the compressed video as MP4, WebM, MKV, MOV or AVI |
| `POST /images/resize?width=1920&height=1920&quality=85&format=webp` | Resize and convert an image; saves it to image history and returns its preview and download URLs |
| `GET /images/{image_id}/preview` / `GET /images/{image_id}/download` | Preview or download a saved image |
| `DELETE /images/{image_id}` | Delete an image history record and its saved file |
| `DELETE /videos/{file_id}` | Delete a conversion and its stored video files |
| `GET /metadata/{file_id}` | Read metadata from the compressed file |
| `/profile/*` | Update profile, picture, email, password or delete the account |

FastAPI provides full request and response schemas at `/docs` and `/openapi.json`.

## Development notes

- The frontend is a single static HTML file with embedded CSS and JavaScript. There is no npm install or frontend build step.
- Video uploads are streamed to disk in chunks; do not configure a reverse proxy with a request-body limit lower than the app's 500 MB limit.
- FFmpeg runs in a worker thread because encoding is blocking work. Progress state is currently kept in process memory, so run a single Uvicorn worker unless progress storage is moved to a shared service.
- Keep the SQLite database and the `uploads/`, `compressed/`, `image_outputs/` and `profile_pictures/` directories on persistent storage. Losing the database also loses the account-to-file ownership records.
- Local smoke checks can use a short sample video and a temporary database/storage directory. Never run destructive checks against a real user's database or media.

## Troubleshooting

**“FFmpeg is not installed.”** Install FFmpeg and make sure both `ffmpeg` and `ffprobe` are discoverable from the same terminal that starts Uvicorn.

**Email code is not sent.** Check SMTP host, port, sender, credentials, STARTTLS/SSL settings and your provider's app-password requirements. Confirm `OTP_PEPPER` is configured too.

**A conversion fails.** Read the error shown below the progress panel and the traceback in the Uvicorn terminal. Keep the source video available so it can be retried. Some unusual or damaged media may not be readable by FFmpeg.

**A new backend change does not take effect.** Restart the Uvicorn process. Browser refreshes reload the page, but do not reload Python code unless the server is running with `--reload`.

## Contributing

Bug reports and focused improvements are welcome. When reporting a media issue, include the input container/codec, approximate duration and the server-side error; do not upload private videos or share account secrets. For code changes, describe the behavior changed and how you checked it.

## License

Clipwise is released under the MIT License. See [LICENSE](LICENSE) for the full text.
