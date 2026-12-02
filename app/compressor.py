
# import subprocess
# import shutil
# from pathlib import Path
# def compress_video(
#     input_path: str,
#     output_path: str,
#     crf: int = 28
# ):
#     # Check FFmpeg availability
#     if not shutil.which("ffmpeg"):
#         raise RuntimeError("FFmpeg is not installed")

#     # Validate CRF
#     if not 18 <= crf <= 35:
#         raise ValueError("CRF must be between 18 and 35")

#     command = [
#         "ffmpeg",
#         "-y",
#         "-i", input_path,
#         "-c:v", "libx264",
#         "-preset", "medium",
#         "-crf", str(crf),
#         "-c:a", "aac",
#         "-b:a", "128k",
#         "-movflags", "+faststart",
#         output_path
#     ]

#     result = subprocess.run(
#         command,
#         capture_output=True,
#         text=True
#     )

#     if result.returncode != 0:
#         raise RuntimeError(result.stderr[-2000:])

#     return output_path

import subprocess
import shutil
import json
import threading
from collections import deque
def get_duration(input_path):
    command = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "json",
        input_path
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=True
    )

    return float(json.loads(result.stdout)["format"]["duration"])


def compress_video(
    input_path,
    output_path,
    crf=28,
    progress_callback=None
):

    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg is not installed")

    if not 18 <= crf <= 35:
        raise ValueError("CRF must be between 18 and 35")

    duration = get_duration(input_path)

    command = [
        "ffmpeg",
        "-y",
        "-i", input_path,
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", str(crf),
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        output_path
    ]

    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1
    )
    # Drain FFmpeg's diagnostics while reading progress. If stderr is not
    # consumed concurrently, its OS pipe can fill and stall the whole encode.
    stderr_tail = deque(maxlen=80)
    stderr_reader = threading.Thread(
        target=lambda: stderr_tail.extend(process.stderr), daemon=True
    )
    stderr_reader.start()

    try:
        for line in process.stdout:
            line = line.strip()

            if line.startswith("out_time_us="):
                raw_elapsed = line.partition("=")[2]
                try:
                    elapsed = int(raw_elapsed) / 1_000_000
                except (TypeError, ValueError):
                    # FFmpeg can report N/A for timestamps on some inputs.
                    # Progress is optional; an invalid timestamp must not
                    # abort an otherwise healthy encode.
                    continue

                progress = min(
                    99,
                    int((elapsed / duration) * 100)
                ) if duration > 0 else 0

                if progress_callback:
                    progress_callback(progress)

        return_code = process.wait()
        stderr_reader.join()

        if return_code != 0:
            raise RuntimeError("".join(stderr_tail)[-2000:] or "FFmpeg could not encode this video.")

        if progress_callback:
            progress_callback(100)

        return output_path

    except Exception:
        if process.poll() is None:
            process.kill()
            process.wait()
        stderr_reader.join(timeout=1)
        raise

    finally:
        if process.stdout:
            process.stdout.close()

        if process.stderr:
            process.stderr.close()
