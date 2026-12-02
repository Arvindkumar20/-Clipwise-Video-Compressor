
import json
import subprocess


def get_video_metadata(video_path: str):

    command = [
        "ffprobe",
        "-v", "error",
        "-show_streams",
        "-show_format",
        "-of", "json",
        video_path
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True
    )

    if result.returncode != 0:
        raise RuntimeError("Unable to read video metadata")

    data = json.loads(result.stdout)

    video_stream = next(
        (
            stream for stream in data["streams"]
            if stream["codec_type"] == "video"
        ),
        None
    )

    if video_stream is None:
        raise ValueError("No video stream found")

    audio_stream = next(
        (
            stream for stream in data["streams"]
            if stream["codec_type"] == "audio"
        ),
        None
    )

    fps_value = video_stream.get("avg_frame_rate", "0/1")

    numerator, denominator = map(int, fps_value.split("/"))

    fps = numerator / denominator if denominator else 0

    return {
        "duration_seconds": float(
            data["format"].get("duration", 0)
        ),
        "size_bytes": int(
            data["format"].get("size", 0)
        ),
        "video_codec": video_stream.get("codec_name"),
        "width": video_stream.get("width"),
        "height": video_stream.get("height"),
        "fps": round(fps, 2),
        "audio_codec": (
            audio_stream.get("codec_name")
            if audio_stream else None
        )
    }
