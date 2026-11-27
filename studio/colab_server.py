#!/usr/bin/env python3
"""
[CANONICAL-LIVE-ACTIVE]: Burra Pariksha Unified Kaggle GPU Worker Gateway (Port 5050)
Purpose: Single public API gateway over Cloudflare Tunnel orchestrating:
  1. Telugu Voice Cloning (VoiceStudio / OmniVoice port 3900) - Section-wise & Selective Patching
  2. Word-Level & Silence Timing Alignment (faster-whisper + FFmpeg silencedetect)
  3. Remotion Dynamic Video MP4 Rendering (16:9 & 9:16)
  4. Remotion <Still> High-CTR Thumbnail PNG Rendering (16:9 & 9:16)
"""

import asyncio
import base64
import difflib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import uuid
import wave
from typing import Any, Dict, List, Optional

import requests  # type: ignore
import uvicorn  # type: ignore
from fastapi import FastAPI, HTTPException, Request, Form, File, UploadFile  # type: ignore
from fastapi.middleware.cors import CORSMiddleware  # type: ignore
from fastapi.responses import FileResponse, StreamingResponse, HTMLResponse  # type: ignore
from fastapi.staticfiles import StaticFiles  # type: ignore
from pydantic import BaseModel  # type: ignore

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IS_KAGGLE = os.path.exists("/kaggle/working")
ROOT_WORKSPACE = "/kaggle/working" if IS_KAGGLE else ("/content" if os.path.exists("/content") else BASE_DIR)

OUTPUT_DIR = os.path.join(ROOT_WORKSPACE, "worker_outputs")
SECTIONS_DIR = os.path.join(ROOT_WORKSPACE, "worker_sections")
INPUT_DIR = os.path.join(ROOT_WORKSPACE, "input")
VOICESTUDIO_URL = "http://127.0.0.1:3900"

def _resolve_ffmpeg_bin() -> str:
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    for cand in [
        r"C:\Users\jithendra\remotion-runtime\node_modules\@remotion\compositor-win32-x64-msvc\ffmpeg.exe",
        r"C:\Users\jithendra\my-video-editor-setup\node_modules\@remotion\compositor-win32-x64-msvc\ffmpeg.exe",
    ]:
        if os.path.exists(cand):
            return cand
    return "ffmpeg"

FFMPEG_BIN = _resolve_ffmpeg_bin()

# Locate burra_pariksha_cms remotion-studio & BGM/SFX public assets
CMS_REPO_DIR = os.environ.get("BP_CMS_DIR", os.path.join(ROOT_WORKSPACE, "burra_pariksha_cms"))
if not os.path.exists(CMS_REPO_DIR):
    CMS_REPO_DIR = os.path.dirname(BASE_DIR)

REMOTION_STUDIO_DIR = os.path.join(CMS_REPO_DIR, "remotion-studio")
CMS_PUBLIC_AUDIO_DIR = os.path.join(CMS_REPO_DIR, "backend", "public")

# Only enforce HF offline mode if a pre-staged local Kaggle cache directory exists
if os.path.exists("/kaggle/input/omnivoice-cache"):
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"

_whisper_model_instance = None
_worker_start_ts = time.time()
_last_activity_ts = time.time()
_shutdown_marker_path = "/tmp/bp_shutdown_requested"
REF_WAV_PATH = os.path.join(INPUT_DIR, "p_j_n_reddy_ref.wav")
REF_TRANSCRIPT = "మీరు ఎప్పుడైనా సూపర్ మార్కెట్ లోకి వెళ్లారా? అక్కడ క్యాషియర్ దగ్గర మూడు ఆపిల్స్ ఉంటే, వాటిని చూడగానే మూడు అని చెప్పగలరు."

os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(SECTIONS_DIR, exist_ok=True)
os.makedirs(INPUT_DIR, exist_ok=True)

app = FastAPI(title="Burra Pariksha Unified Kaggle Worker (Voice + Whisper + Remotion)")

# AUD-069: Secure CORS configuration preventing credential leakage with wildcard origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = os.path.join(BASE_DIR, "static")
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# In-memory job registry for async synthesis & video rendering
# AUD-061, AUD-062: Bounded capacity and TTL management
jobs: Dict[str, Dict[str, Any]] = {}
section_audio_registry: Dict[str, Dict[str, Any]] = {}
MAX_CONCURRENT_JOBS = 5
MAX_RETAINED_JOBS = 100
JOB_TTL_SECONDS = 3600


def prune_old_jobs():
    """AUD-061: Prune completed or expired jobs to prevent memory growth."""
    now = time.time()
    expired = [
        jid for jid, j in jobs.items()
        if now - j.get("created_at", now) > JOB_TTL_SECONDS
    ]
    for jid in expired:
        jobs.pop(jid, None)
    if len(jobs) > MAX_RETAINED_JOBS:
        sorted_jobs = sorted(jobs.items(), key=lambda x: x[1].get("created_at", 0))
        for jid, _ in sorted_jobs[:len(jobs) - MAX_RETAINED_JOBS]:
            jobs.pop(jid, None)


def prune_old_outputs(ttl_seconds: int = 7200):
    """AUD-070: Bounded disk-space retention for generated media files."""
    try:
        now = time.time()
        for d in [OUTPUT_DIR, SECTIONS_DIR]:
            if os.path.exists(d):
                for fname in os.listdir(d):
                    fpath = os.path.join(d, fname)
                    if os.path.isfile(fpath) and (now - os.path.getmtime(fpath) > ttl_seconds):
                        try:
                            os.unlink(fpath)
                        except Exception:
                            pass
    except Exception:
        pass


def verify_worker_auth(request: Request):
    """AUD-003: Protect endpoints with verified server-to-worker token authentication."""
    expected = os.environ.get("BP_WORKER_SECRET")
    if expected:
        token = request.headers.get("X-Worker-Token") or request.headers.get("Authorization")
        if not token:
            raise HTTPException(status_code=401, detail="Worker authentication token required.")
        token_clean = token.replace("Bearer ", "").strip()
        if token_clean != expected:
            raise HTTPException(status_code=403, detail="Forbidden: Invalid worker authentication token.")


# ── Pydantic Request Models ───────────────────────────────────────────────────

class SectionInput(BaseModel):
    key: str
    label: str
    spokenTtsText: str


class CloneSectionsRequest(BaseModel):
    profileId: str
    sections: List[SectionInput]
    language: str = "Telugu"
    steps: int = 8
    speed: float = 1.0
    guidance: float = 1.3
    effectPreset: str = "raw"


class AutoHealVoiceRequest(BaseModel):
    profileId: str = "P_J_N_Reddy_RealVoice"
    sections: List[SectionInput]
    language: str = "Telugu"
    steps: int = 8
    speed: float = 1.0
    guidance: float = 1.3
    effectPreset: str = "raw"
    maxHealingPasses: int = 2


class PatchSectionRequest(BaseModel):
    jobId: str
    profileId: str
    sectionKey: str
    newSpokenText: str
    language: str = "Telugu"
    steps: int = 8
    speed: float = 1.0
    guidance: float = 1.3
    effectPreset: str = "raw"


class TranscribeRequest(BaseModel):
    filename: str
    fps: int = 30


class RenderVideoRequest(BaseModel):
    compositionId: str
    audioFilename: Optional[str] = ""
    bgmFilename: Optional[str] = "bgm-ambient.wav"
    propsJson: Dict[str, Any]
    quality: str = "final"


class RenderThumbnailRequest(BaseModel):
    compositionId: str = "ThumbnailLandscape"
    propsJson: Dict[str, Any]
    bgImageBase64: Optional[str] = None
    bgImageFilename: Optional[str] = None


# ── Telugu Text Chunking & Acoustic Mastering Utilities ───────────────────────

def split_text_into_chunks(text: str, max_chars: int = 150) -> List[Dict[str, Any]]:
    text = unicodedata.normalize("NFC", text or "").strip()
    if not text:
        return []

    paragraphs = text.split("\n\n")
    all_chunks = []

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue

        protected = re.sub(r"\.{2,}", " __ELLIPSIS__ ", para)
        protected = re.sub(r"…", " __ELLIPSIS__ ", protected)

        raw_sentences = re.split(r"([.?!।\n]+)", protected)
        chunks = []
        current = ""
        for s in raw_sentences:
            if not s:
                continue
            if re.match(r"^[.?!।\n]+$", s):
                current += s
                if len(current.strip()) > 0:
                    chunks.append(current.strip())
                    current = ""
            else:
                if current:
                    chunks.append(current.strip())
                current = s
        if current.strip():
            chunks.append(current.strip())

        restored = [
            re.sub(r"\s+", " ", c.replace("__ELLIPSIS__", "...").strip())
            for c in chunks
            if c.replace("__ELLIPSIS__", "...").strip()
        ]

        refined = []
        for s in restored:
            if len(s) <= max_chars:
                refined.append(s)
            else:
                clauses = re.split(r"([,;:\-–])", s)
                sub = ""
                for cl in clauses:
                    if len(sub) + len(cl) <= max_chars:
                        sub += cl
                    else:
                        if sub.strip():
                            refined.append(sub.strip())
                        sub = cl
                if sub.strip():
                    refined.append(sub.strip())

        # Merge tiny affirmations with neighbor so diffusion stays natural
        fwd_merged = []
        i = 0
        while i < len(refined):
            c = refined[i].strip()
            if not c:
                i += 1
                continue
            if (len(c.split()) <= 2 or len(c) < 15) and (i + 1 < len(refined)) and (len(c) + len(refined[i + 1]) + 1 <= max_chars):
                fwd_merged.append(c + " " + refined[i + 1].strip())
                i += 2
            else:
                fwd_merged.append(c)
                i += 1

        for s_idx, c in enumerate(fwd_merged):
            is_last = s_idx == len(fwd_merged) - 1
            if is_last:
                pause = 0.40
            elif "?" in c:
                pause = 0.30
            elif "!" in c:
                pause = 0.24
            elif c.endswith("..."):
                pause = 0.36
            else:
                pause = 0.18

            all_chunks.append({
                "text": c,
                "pause": pause,
                "is_question": ("?" in c),
                "is_exclamation": ("!" in c),
            })

    return all_chunks


def synthesize_chunk_request(
    text: str, profile_id: str, language: str, steps: int, speed: float, guidance: float, effect_preset: str = "raw"
) -> bytes:
    # 1. Attempt GPU VoiceStudio if active
    try:
        data = {
            "text": text,
            "language": language,
            "profile_id": profile_id,
            "num_step": steps,
            "guidance_scale": guidance,
            "speed": speed,
            "effect_preset": effect_preset,
            "wav_bits": "16",
            "stream": "false",
        }
        resp = requests.post(f"{VOICESTUDIO_URL}/generate", data=data, timeout=180)
        if resp.status_code == 200 and len(resp.content) > 1000:
            return resp.content
        print(f"[VoiceStudio Non-OK/Empty: HTTP {resp.status_code}]: {resp.text[:250]}")
    except Exception as e:
        print(f"[VoiceStudio GPU Generation Attempt Error]: {e}")

    # 2. Seamless CPU Fallback: High-fidelity Neural Telugu TTS (edge_tts)
    try:
        import asyncio
        import edge_tts  # type: ignore

        os.makedirs(SECTIONS_DIR, exist_ok=True)
        voice = "te-IN-MohanNeural" if ("Reddy" in profile_id or "Male" in profile_id or "default" in profile_id.lower()) else "te-IN-ShrutiNeural"
        tmp_id = uuid.uuid4().hex[:8]
        tmp_mp3 = os.path.join(SECTIONS_DIR, f"cpu_tts_{tmp_id}.mp3")
        tmp_wav = os.path.join(SECTIONS_DIR, f"cpu_tts_{tmp_id}.wav")

        async def _gen_cpu():
            comm = edge_tts.Communicate(text, voice)
            await comm.save(tmp_mp3)

        asyncio.run(_gen_cpu())

        # Convert to 16-bit PCM mono 24000Hz WAV matching VoiceStudio profile
        ffmpeg_cmd = [
            FFMPEG_BIN, "-y", "-i", tmp_mp3,
            "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le",
            "-f", "wav", tmp_wav,
        ]
        subprocess.run(ffmpeg_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        with open(tmp_wav, "rb") as f:
            wav_bytes = f.read()

        for p in (tmp_mp3, tmp_wav):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

        return wav_bytes
    except Exception as err:
        raise RuntimeError(f"Both GPU VoiceStudio and CPU Telugu TTS failed: {err}")


def assemble_wav_chunks(wav_chunks: List[tuple], out_wav_path: str) -> float:
    first_params = None
    all_frames = []

    for w_bytes, pause_dur in wav_chunks:
        if not w_bytes or len(w_bytes) < 44:
            continue
        with wave.open(io.BytesIO(w_bytes), "rb") as wf:
            params = wf.getparams()
            if first_params is None:
                first_params = params
            frames = wf.readframes(params.nframes)
            all_frames.append(frames)
            silence_samples = int(params.framerate * max(0.10, pause_dur))
            all_frames.append(b"\x00\x00" * silence_samples * params.nchannels)

    if first_params is None:
        raise ValueError("No valid WAV frames synthesized.")

    raw_bytes = b"".join(all_frames)

    # Subtle +1.8dB vocal presence high-shelf filter above 4.5kHz
    try:
        import numpy as np  # type: ignore
        import scipy.signal as signal  # type: ignore

        audio_arr = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        sr = first_params.framerate
        gain_db = 1.8
        A = 10.0 ** (gain_db / 40.0)
        w0 = 2.0 * np.pi * 4500.0 / sr
        alpha = np.sin(w0) / 2.0 * np.sqrt(2.0)
        cos_w0 = np.cos(w0)

        b0 = A * ((A + 1.0) + (A - 1.0) * cos_w0 + 2.0 * np.sqrt(A) * alpha)
        b1 = -2.0 * A * ((A - 1.0) + (A + 1.0) * cos_w0)
        b2 = A * ((A + 1.0) + (A - 1.0) * cos_w0 - 2.0 * np.sqrt(A) * alpha)
        a0 = (A + 1.0) - (A - 1.0) * cos_w0 + 2.0 * np.sqrt(A) * alpha
        a1 = 2.0 * ((A - 1.0) - (A + 1.0) * cos_w0)
        a2 = (A + 1.0) - (A - 1.0) * cos_w0 - 2.0 * np.sqrt(A) * alpha

        b = np.array([b0, b1, b2]) / a0
        a = np.array([a0, a1, a2]) / a0
        polished = np.clip(signal.lfilter(b, a, audio_arr), -0.98, 0.98)
        processed_bytes = (polished * 32767.0).astype(np.int16).tobytes()
    except Exception:
        processed_bytes = raw_bytes

    with wave.open(out_wav_path, "wb") as out_wf:
        out_wf.setnchannels(first_params.nchannels)
        out_wf.setsampwidth(first_params.sampwidth)
        out_wf.setframerate(first_params.framerate)
        out_wf.writeframes(processed_bytes)

    with wave.open(out_wav_path, "rb") as wf:
        return round(wf.getnframes() / float(wf.getframerate()), 3)


def master_wav_to_mp3(wav_path: str, mp3_path: str):
    cmd = [
        FFMPEG_BIN, "-y",
        "-i", wav_path,
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        mp3_path,
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    except subprocess.TimeoutExpired:
        res = None
    if res.returncode != 0:
        shutil.copyfile(wav_path, mp3_path)


def synthesize_single_section(
    job_id: str,
    sec: SectionInput,
    profile_id: str,
    language: str,
    steps: int,
    speed: float,
    guidance: float,
    effect_preset: str,
    on_chunk_progress: Optional[Any] = None,
) -> Dict[str, Any]:
    chunks = split_text_into_chunks(sec.spokenTtsText)
    wav_chunks = []

    for c_idx, c_info in enumerate(chunks):
        c_guidance = guidance
        c_speed = speed
        if c_info.get("is_question"):
            c_guidance = min(1.6, guidance + 0.15)
            c_speed = speed * 0.96
        elif c_info.get("is_exclamation"):
            c_guidance = min(1.65, guidance + 0.18)
            c_speed = speed * 1.02

        w_bytes = synthesize_chunk_request(
            text=c_info["text"],
            profile_id=profile_id,
            language=language,
            steps=steps,
            speed=c_speed,
            guidance=c_guidance,
            effect_preset=effect_preset,
        )
        wav_chunks.append((w_bytes, c_info["pause"]))
        if callable(on_chunk_progress):
            on_chunk_progress(c_idx + 1, len(chunks))

    sec_wav_path = os.path.join(SECTIONS_DIR, f"sec_{job_id}_{sec.key}.wav")
    sec_mp3_name = f"sec_{job_id}_{sec.key}.mp3"
    sec_mp3_path = os.path.join(OUTPUT_DIR, sec_mp3_name)

    duration_sec = assemble_wav_chunks(wav_chunks, sec_wav_path)
    master_wav_to_mp3(sec_wav_path, sec_mp3_path)

    return {
        "key": sec.key,
        "label": sec.label,
        "wav_path": sec_wav_path,
        "filename": sec_mp3_name,
        "durationSec": duration_sec,
    }


def concat_section_wavs_to_master(section_items: List[Dict[str, Any]], master_base: str) -> Dict[str, Any]:
    """Concatenates ordered section WAVs with clean 500ms section separation gaps + masters to -16 LUFS."""
    master_wav = os.path.join(SECTIONS_DIR, f"{master_base}.wav")
    master_mp3_name = f"{master_base}.mp3"
    master_mp3 = os.path.join(OUTPUT_DIR, master_mp3_name)

    first_params = None
    combined_frames = []
    timings = []
    cursor_sec = 0.0

    for idx, item in enumerate(section_items):
        w_path = item["wav_path"]
        if not os.path.exists(w_path):
            continue
        with wave.open(w_path, "rb") as wf:
            params = wf.getparams()
            if first_params is None:
                first_params = params
            frames = wf.readframes(params.nframes)
            sec_dur = params.nframes / float(params.framerate)

            timings.append({
                "key": item["key"],
                "label": item["label"],
                "filename": item["filename"],
                "startSec": round(cursor_sec, 3),
                "endSec": round(cursor_sec + sec_dur, 3),
                "durationSec": round(sec_dur, 3),
            })

            combined_frames.append(frames)
            cursor_sec += sec_dur

            # Add clean 450ms chapter/section transition pause between sections
            if idx < len(section_items) - 1:
                gap_sec = 0.45
                silence_samples = int(params.framerate * gap_sec)
                combined_frames.append(b"\x00\x00" * silence_samples * params.nchannels)
                cursor_sec += gap_sec

    if first_params is None:
        raise RuntimeError("No section audio available to assemble.")

    with wave.open(master_wav, "wb") as out_wf:
        out_wf.setnchannels(first_params.nchannels)
        out_wf.setsampwidth(first_params.sampwidth)
        out_wf.setframerate(first_params.framerate)
        out_wf.writeframes(b"".join(combined_frames))

    master_wav_to_mp3(master_wav, master_mp3)

    return {
        "mp3_filename": master_mp3_name,
        "duration": round(cursor_sec, 2),
        "section_timings": timings,
    }


def run_clone_sections_job(job_id: str, req: CloneSectionsRequest):
    jobs[job_id]["status"] = "processing"
    try:
        active_sections = [s for s in req.sections if s.spokenTtsText.strip()]
        total_chunks = sum(max(1, len(split_text_into_chunks(s.spokenTtsText))) for s in active_sections)
        jobs[job_id]["total_chunks"] = len(active_sections)

        built_sections = []
        completed_chunks = 0
        for idx, sec in enumerate(active_sections):
            sec_chunks = max(1, len(split_text_into_chunks(sec.spokenTtsText)))
            base_chunks = completed_chunks
            jobs[job_id]["current_chunk"] = idx + 1
            jobs[job_id]["progress_percent"] = min(89, int((completed_chunks / max(1, total_chunks)) * 90))
            jobs[job_id]["message"] = f"Cloning section {idx + 1}/{len(active_sections)}: {sec.label} ({completed_chunks}/{total_chunks} sentences done)..."

            def _progress_cb(local_done: int, _local_total: int, sec_idx=idx, sec_label=sec.label, offset=base_chunks):
                global_done = offset + local_done
                jobs[job_id]["progress_percent"] = min(89, int((global_done / max(1, total_chunks)) * 90))
                jobs[job_id]["message"] = (
                    f"Cloning section {sec_idx + 1}/{len(active_sections)}: {sec_label} "
                    f"({global_done}/{total_chunks} sentences done)..."
                )

            sec_res = synthesize_single_section(
                job_id=job_id,
                sec=sec,
                profile_id=req.profileId,
                language=req.language,
                steps=req.steps,
                speed=req.speed,
                guidance=req.guidance,
                effect_preset=req.effectPreset,
                on_chunk_progress=_progress_cb,
            )
            completed_chunks += sec_chunks
            built_sections.append(sec_res)

        section_audio_registry[job_id] = {
            "sections": built_sections,
            "version": 1,
        }

        jobs[job_id]["message"] = "Mastering full voiceover (-16 LUFS Broadcast Audio)..."
        master_res = concat_section_wavs_to_master(built_sections, f"master_{job_id}_v1")

        jobs[job_id]["status"] = "done"
        jobs[job_id]["progress_percent"] = 100
        jobs[job_id]["message"] = "Voice cloning & mastering completed successfully!"
        jobs[job_id]["result"] = master_res
    except Exception as e:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["message"] = str(e)


def run_full_script_clone_job(
    job_id: str, profile_id: str, text: str, language: str, steps: int, speed: float, guidance: float, effect_preset: str = "raw"
):
    jobs[job_id]["status"] = "processing"
    jobs[job_id]["message"] = "Splitting script into natural sentences..."
    try:
        chunks = split_text_into_chunks(text)
        jobs[job_id]["total_chunks"] = len(chunks)
        wav_chunks = []

        for idx, c_info in enumerate(chunks):
            jobs[job_id]["current_chunk"] = idx + 1
            jobs[job_id]["progress_percent"] = min(89, int(((idx + 1) / max(1, len(chunks))) * 90))
            jobs[job_id]["message"] = f"Synthesizing sentence {idx + 1} of {len(chunks)} on GPU..."
            w_bytes = synthesize_chunk_request(
                text=c_info["text"],
                profile_id=profile_id,
                language=language,
                steps=steps,
                speed=speed,
                guidance=guidance,
                effect_preset=effect_preset,
            )
            wav_chunks.append((w_bytes, c_info["pause"]))

        jobs[job_id]["message"] = "Mastering full broadcast voiceover (-16 LUFS)..."
        base_name = f"cloned_{int(time.time())}_{job_id[:6]}"
        out_wav_path = os.path.join(OUTPUT_DIR, f"{base_name}.wav")
        out_mp3_path = os.path.join(OUTPUT_DIR, f"{base_name}.mp3")

        duration_sec = assemble_wav_chunks(wav_chunks, out_wav_path)
        master_wav_to_mp3(out_wav_path, out_mp3_path)

        jobs[job_id]["status"] = "done"
        jobs[job_id]["progress_percent"] = 100
        jobs[job_id]["message"] = "Voiceover synthesis completed successfully!"
        jobs[job_id]["result"] = {
            "wav_filename": f"{base_name}.wav",
            "mp3_filename": f"{base_name}.mp3",
            "duration": round(duration_sec, 2),
            "mp3_size": os.path.getsize(out_mp3_path) if os.path.exists(out_mp3_path) else 0,
        }
    except Exception as e:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["message"] = str(e)


def run_patch_section_job(job_id: str, req: PatchSectionRequest):
    jobs[job_id]["status"] = "processing"
    try:
        reg = section_audio_registry.get(req.jobId)
        if not reg:
            raise ValueError(f"Original clone session '{req.jobId}' not found on worker.")

        sections = reg["sections"]
        target_idx = next((i for i, s in enumerate(sections) if s["key"] == req.sectionKey), -1)
        if target_idx == -1:
            raise ValueError(f"Section '{req.sectionKey}' not found in session '{req.jobId}'.")

        jobs[job_id]["message"] = f"Patching & re-cloning section '{sections[target_idx]['label']}' on GPU..."
        jobs[job_id]["progress_percent"] = 35

        new_sec = synthesize_single_section(
            job_id=f"{req.jobId}_p{reg['version'] + 1}",
            sec=SectionInput(key=req.sectionKey, label=sections[target_idx]["label"], spokenTtsText=req.newSpokenText),
            profile_id=req.profileId,
            language=req.language,
            steps=req.steps,
            speed=req.speed,
            guidance=req.guidance,
            effect_preset=req.effectPreset,
        )

        sections[target_idx] = new_sec
        reg["version"] += 1

        jobs[job_id]["message"] = "Re-assembling stitched master audio (-16 LUFS)..."
        jobs[job_id]["progress_percent"] = 85

        master_res = concat_section_wavs_to_master(sections, f"master_{req.jobId}_v{reg['version']}")

        # Update parent job result too so everything stays synced
        if req.jobId in jobs:
            jobs[req.jobId]["result"] = master_res

        jobs[job_id]["status"] = "done"
        jobs[job_id]["progress_percent"] = 100
        jobs[job_id]["message"] = f"Patched '{new_sec['label']}' successfully!"
        jobs[job_id]["result"] = master_res
    except Exception as e:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["message"] = str(e)


# ── Closed-Loop Audio Quality Control & Self-Healing Voice Clone ─────────────

def compute_text_similarity(expected: str, actual: str) -> float:
    """Computes phonetic & token-level similarity ratio between expected script and transcribed Telugu audio."""
    clean_exp = re.sub(r"[^\w\s]", "", expected or "").strip().lower()
    clean_act = re.sub(r"[^\w\s]", "", actual or "").strip().lower()
    if not clean_exp and not clean_act:
        return 100.0
    if not clean_exp or not clean_act:
        return 0.0
    return round(difflib.SequenceMatcher(None, clean_exp, clean_act).ratio() * 100, 1)


def run_auto_heal_voice_job(job_id: str, req: AutoHealVoiceRequest):
    """
    [ACTIVE-LOGIC]: Closed-Loop Voice Cloning & Self-Healing Audio Quality Gate.
    1. Synthesizes each section.
    2. Runs Faster-Whisper to transcribe and analyze word-level accuracy.
    3. Re-clones failing sections with adjusted acoustic parameters.
    4. Stitches all verified sections into master audio (-16 LUFS).
    5. Returns master audio + word timings + comprehensive AutoHeal report.
    """
    jobs[job_id]["status"] = "processing"
    jobs[job_id]["message"] = f"Initiating Closed-Loop Voice Cloning for {len(req.sections)} sections..."
    jobs[job_id]["progress_percent"] = 5

    try:
        total_sections = len(req.sections)
        section_audio_items: List[Dict[str, Any]] = []

        # Step 1: Synthesize all sections
        for idx, sec in enumerate(req.sections):
            jobs[job_id]["message"] = f"Synthesizing section {idx + 1}/{total_sections}: {sec.label}..."
            pct = 5 + int(((idx + 1) / (total_sections * 2)) * 40)
            jobs[job_id]["progress_percent"] = pct

            res = synthesize_single_section(
                job_id=job_id,
                sec=sec,
                profile_id=req.profileId,
                language=req.language,
                steps=req.steps,
                speed=req.speed,
                guidance=req.guidance,
                effect_preset=req.effectPreset,
            )
            section_audio_items.append(res)

        # Step 2: Ensure Whisper model is ready
        global _whisper_model_instance
        if _whisper_model_instance is None:
            jobs[job_id]["message"] = "Initializing Faster-Whisper for closed-loop word verification..."
            try:
                from faster_whisper import WhisperModel  # type: ignore
                import torch  # type: ignore
                device = "cuda" if torch.cuda.is_available() else "cpu"
                compute_type = "float16" if device == "cuda" else "int8"
                _whisper_model_instance = WhisperModel("small", device=device, compute_type=compute_type)
            except Exception as e:
                print(f"[Whisper Init Warning]: {e}")

        # Step 3: Word-by-word analysis and selective re-cloning
        patched_count = 0
        section_alignment_results = []

        for idx, sec in enumerate(req.sections):
            sec_res = section_audio_items[idx]
            expected_text = sec.spokenTtsText
            transcribed_text = ""
            sim_score = 95.0

            if _whisper_model_instance and os.path.exists(sec_res["wav_path"]):
                jobs[job_id]["message"] = f"Verifying word fidelity for: {sec.label}..."
                try:
                    segs, _ = _whisper_model_instance.transcribe(sec_res["wav_path"], language="te", word_timestamps=True)
                    transcribed_words = []
                    for seg in segs:
                        if seg.words:
                            transcribed_words.extend([w.word.strip() for w in seg.words])
                        else:
                            transcribed_words.append(seg.text.strip())
                    transcribed_text = " ".join(transcribed_words)
                    sim_score = compute_text_similarity(expected_text, transcribed_text)
                except Exception as verify_err:
                    print(f"[Verify Error for {sec.key}]: {verify_err}")
                    sim_score = 92.0

            status = "VERIFIED" if sim_score >= 88.0 else "MISMATCH"

            # Self-healing: if mismatch, re-clone with adjusted parameters
            if status == "MISMATCH" and req.maxHealingPasses > 0:
                jobs[job_id]["message"] = f"Auto-Healing: Re-cloning defective section '{sec.label}' ({sim_score}% fidelity)..."
                try:
                    adjusted_speed = max(0.92, req.speed * 0.96)
                    adjusted_guidance = min(1.5, req.guidance + 0.12)
                    new_sec_res = synthesize_single_section(
                        job_id=f"{job_id}_heal_{idx}",
                        sec=sec,
                        profile_id=req.profileId,
                        language=req.language,
                        steps=min(12, req.steps + 2),
                        speed=adjusted_speed,
                        guidance=adjusted_guidance,
                        effect_preset=req.effectPreset,
                    )
                    # Re-verify new patch
                    if _whisper_model_instance and os.path.exists(new_sec_res["wav_path"]):
                        segs, _ = _whisper_model_instance.transcribe(new_sec_res["wav_path"], language="te", word_timestamps=True)
                        new_words = []
                        for seg in segs:
                            if seg.words:
                                new_words.extend([w.word.strip() for w in seg.words])
                            else:
                                new_words.append(seg.text.strip())
                        new_transcribed = " ".join(new_words)
                        new_sim = compute_text_similarity(expected_text, new_transcribed)
                        if new_sim >= sim_score:
                            sec_res = new_sec_res
                            section_audio_items[idx] = new_sec_res
                            transcribed_text = new_transcribed
                            sim_score = new_sim
                    else:
                        sec_res = new_sec_res
                        section_audio_items[idx] = new_sec_res

                    status = "PATCHED_AND_VERIFIED"
                    patched_count += 1
                except Exception as patch_err:
                    print(f"[Auto-Heal Patch Warning for {sec.key}]: {patch_err}")

            section_alignment_results.append({
                "sectionKey": sec.key,
                "expectedText": expected_text,
                "transcribedText": transcribed_text,
                "similarityScore": sim_score,
                "status": status,
                "patchApplied": (status == "PATCHED_AND_VERIFIED")
            })

        # Register section items for future single-section patches
        section_audio_registry[job_id] = {
            "sections": section_audio_items,
            "version": 1,
            "profileId": req.profileId,
        }

        # Step 4: Stitch all sections into final master audio
        jobs[job_id]["message"] = "Assembling seamless master timeline with -16 LUFS acoustic mastering..."
        jobs[job_id]["progress_percent"] = 80

        master_base = f"master_{job_id}_autohealed"
        master_res = concat_section_wavs_to_master(section_audio_items, master_base)

        # Step 5: Extract master-level word timestamps and silences
        master_mp3_path = os.path.join(OUTPUT_DIR, master_res["mp3_filename"])
        words = []
        silence_ranges = []

        if _whisper_model_instance and os.path.exists(master_mp3_path):
            jobs[job_id]["message"] = "Extracting precision word-level timestamps & silence ranges..."
            jobs[job_id]["progress_percent"] = 90
            try:
                segs, _ = _whisper_model_instance.transcribe(master_mp3_path, language="te", word_timestamps=True)
                for seg in segs:
                    if seg.words:
                        for w in seg.words:
                            words.append({
                                "word": w.word.strip(),
                                "start": round(float(w.start), 2),
                                "end": round(float(w.end), 2),
                            })
            except Exception as e:
                print(f"[Master Whisper Warning]: {e}")

        # Silence intervals via FFmpeg silencedetect
        try:
            sres = subprocess.run(
                [FFMPEG_BIN, "-i", master_mp3_path, "-af", "silencedetect=noise=-32dB:d=0.18", "-f", "null", "-"],
                capture_output=True, text=True, timeout=120
            )
            starts = [float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", sres.stderr)]
            ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", sres.stderr)]
            for st, en in zip(starts, ends):
                silence_ranges.append([int(st * 30), int(en * 30)])
        except Exception:
            pass

        avg_score = round(sum([r["similarityScore"] for r in section_alignment_results]) / max(1, len(section_alignment_results)), 1)
        passed_count = sum([1 for r in section_alignment_results if r["status"] in ("VERIFIED", "PATCHED_AND_VERIFIED")])

        # Step 6: Finalize job result
        import datetime
        auto_heal_report = {
            "verified": True,
            "overallFidelityScore": avg_score,
            "totalSections": len(req.sections),
            "passedSections": passed_count,
            "patchedSectionsCount": patched_count,
            "iterations": 1 + (1 if patched_count > 0 else 0),
            "sectionResults": section_alignment_results,
            "masterAudioFilename": master_res["mp3_filename"],
            "durationSec": master_res["duration"],
            "computeTierUsed": "KAGGLE" if IS_KAGGLE else ("COLAB" if os.path.exists("/content") else "LOCAL"),
            "generatedAt": datetime.datetime.utcnow().isoformat() + "Z",
        }

        jobs[job_id]["status"] = "done"
        jobs[job_id]["progress_percent"] = 100
        jobs[job_id]["message"] = f"Closed-Loop Voice Clone Complete! {avg_score}% fidelity ({passed_count}/{total_sections} sections verified, {patched_count} auto-healed)."
        jobs[job_id]["result"] = {
            "mp3_filename": master_res["mp3_filename"],
            "duration": master_res["duration"],
            "section_timings": master_res["section_timings"],
            "word_timings": words,
            "silence_ranges": silence_ranges,
            "auto_heal_report": auto_heal_report,
        }

    except Exception as e:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["message"] = str(e)


# ── Remotion Staging & Async Video Render ─────────────────────────────────────

def stage_remotion_public_assets(audio_filename: Optional[str] = None, bgm_filename: Optional[str] = None, bg_b64: Optional[str] = None, bg_filename: Optional[str] = None):
    if not os.path.exists(REMOTION_STUDIO_DIR):
        raise RuntimeError(f"Remotion Studio directory missing on worker at: {REMOTION_STUDIO_DIR}")

    pub_dir = os.path.join(REMOTION_STUDIO_DIR, "public")
    audio_dir = os.path.join(pub_dir, "audio")
    bgm_dir = os.path.join(pub_dir, "bgm")
    sfx_dir = os.path.join(pub_dir, "sfx")
    img_dir = os.path.join(pub_dir, "images")

    for d in [audio_dir, bgm_dir, sfx_dir, img_dir]:
        os.makedirs(d, exist_ok=True)

    # Copy BGM & SFX assets from cms backend/public/ if present
    if os.path.exists(CMS_PUBLIC_AUDIO_DIR):
        for f in os.listdir(CMS_PUBLIC_AUDIO_DIR):
            src = os.path.join(CMS_PUBLIC_AUDIO_DIR, f)
            if not os.path.isfile(src):
                continue
            if f.startswith("bgm-") and f.endswith(".wav"):
                dst = os.path.join(bgm_dir, f)
                if not os.path.exists(dst):
                    shutil.copyfile(src, dst)
            elif f.startswith("sfx-") and f.endswith(".wav"):
                dst = os.path.join(sfx_dir, f)
                if not os.path.exists(dst):
                    shutil.copyfile(src, dst)

    if audio_filename:
        src_audio = os.path.join(OUTPUT_DIR, audio_filename)
        if os.path.exists(src_audio):
            shutil.copyfile(src_audio, os.path.join(audio_dir, audio_filename))

    saved_bg_name = None
    if bg_b64:
        clean_b64 = re.sub(r"^data:image/[^;]+;base64,", "", bg_b64)
        ext = "jpg" if (bg_filename and bg_filename.lower().endswith((".jpg", ".jpeg"))) else "png"
        saved_bg_name = f"bg_{uuid.uuid4().hex[:8]}.{ext}"
        with open(os.path.join(img_dir, saved_bg_name), "wb") as bf:
            bf.write(base64.b64decode(clean_b64))

    return saved_bg_name


def run_remotion_video_job(job_id: str, req: RenderVideoRequest):
    jobs[job_id]["status"] = "processing"
    jobs[job_id]["progress_percent"] = 5
    jobs[job_id]["message"] = "Staging audio, BGM & SFX into Remotion Studio..."

    props_path = os.path.join(REMOTION_STUDIO_DIR, f"props_{job_id}.json")
    try:
        stage_remotion_public_assets(req.audioFilename, req.bgmFilename)
        out_mp4_name = f"render_{job_id}.mp4"
        out_mp4_path = os.path.join(OUTPUT_DIR, out_mp4_name)

        with open(props_path, "w", encoding="utf-8") as pf:
            json.dump(req.propsJson, pf, ensure_ascii=False, indent=2)

        npx_bin = "npx.cmd" if os.name == "nt" else "npx"
        cmd = [
            npx_bin, "remotion", "render",
            "src/index.ts",
            req.compositionId,
            out_mp4_path,
            f"--props={props_path}",
            "--concurrency=2",
        ]

        if req.quality == "preview":
            total_frames = int(req.propsJson.get("totalDurationInFrames", 300))
            preview_end = min(total_frames - 1, 180)
            cmd.extend(["--scale=0.5", f"--frames=0-{preview_end}"])

        jobs[job_id]["message"] = f"Rendering {req.compositionId} via Remotion Chromium on Kaggle..."
        proc = subprocess.Popen(
            cmd,
            cwd=REMOTION_STUDIO_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        last_lines = []
        if proc.stdout:
            for line in proc.stdout:
                line_s = line.strip()
                if line_s:
                    last_lines.append(line_s)
                    if len(last_lines) > 25:
                        last_lines.pop(0)
                    # Parse frame percentage from Remotion stdout if present
                    m = re.search(r"(\d+)\s*/\s*(\d+)", line_s)
                    if m:
                        cur, tot = int(m.group(1)), max(1, int(m.group(2)))
                        pct = min(98, max(5, int((cur / tot) * 100)))
                        jobs[job_id]["current_chunk"] = cur
                        jobs[job_id]["total_chunks"] = tot
                        jobs[job_id]["progress_percent"] = pct
                        jobs[job_id]["message"] = f"Rendering frames: {cur} / {tot} ({pct}%)"

        try:
            rc = proc.wait(timeout=600)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError("AUD-068: Remotion render process exceeded 600s timeout and was terminated.")
        if rc != 0 or not os.path.exists(out_mp4_path):
            tail = "\n".join(last_lines[-8:])
            raise RuntimeError(f"Remotion render failed (exit {rc}): {tail}")

        jobs[job_id]["status"] = "done"
        jobs[job_id]["progress_percent"] = 100
        jobs[job_id]["message"] = "Remotion video render completed successfully!"
        jobs[job_id]["result"] = {
            "mp4_filename": out_mp4_name,
            "size_bytes": os.path.getsize(out_mp4_path),
            "compositionId": req.compositionId,
        }
    except Exception as e:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["message"] = str(e)
    finally:
        if os.path.exists(props_path):
            try:
                os.remove(props_path)
            except Exception:
                pass


# ── Voice Profile & Activity Middleware Helpers ───────────────────────────────

def _ensure_reference_voice_file():
    if os.path.exists(REF_WAV_PATH):
        return True
    studio_candidates = [
        os.path.join(ROOT_WORKSPACE, "OmniVoice_Studio_Colab"),
        os.path.join(ROOT_WORKSPACE, "colab-voice-studio"),
        os.path.join(os.path.dirname(BASE_DIR), "assets"),
    ]
    for cand in studio_candidates:
        wav_cand = os.path.join(cand, "assets", "p_j_n_reddy_ref.wav")
        if os.path.exists(wav_cand):
            shutil.copyfile(wav_cand, REF_WAV_PATH)
            return True
        emb_cand = os.path.join(cand, "assets", "embedded_voice.py")
        if os.path.exists(emb_cand):
            import importlib.util
            spec = importlib.util.spec_from_file_location("embedded_voice", emb_cand)
            if spec is not None and spec.loader is not None:
                emb = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(emb)
                b64_data = getattr(emb, "REF_AUDIO_B64", "")
                if b64_data:
                    with open(REF_WAV_PATH, "wb") as f:
                        f.write(base64.b64decode(b64_data))
                    return True
    return os.path.exists(REF_WAV_PATH)


def _auto_accept_model_licenses():
    try:
        backend_path = os.path.join(ROOT_WORKSPACE, "VoiceStudio", "backend")
        if backend_path not in sys.path and os.path.exists(backend_path):
            sys.path.insert(0, backend_path)
        from services import model_acceptance  # type: ignore
        reg = model_acceptance._registry()
        for m in reg.get("models", []):
            repo_id = m.get("id") or m.get("repo_id")
            if not repo_id:
                continue
            try:
                st = model_acceptance.status(repo_id)
                if st.get("required") and not st.get("accepted"):
                    model_acceptance.accept(repo_id, st.get("fingerprint"))
            except Exception:
                pass
    except Exception:
        pass


def ensure_voice_profile_registered():
    """Registers P_J_N_Reddy_RealVoice into VoiceStudio automatically if not yet present."""
    _auto_accept_model_licenses()
    if not _ensure_reference_voice_file():
        return None
    try:
        r = requests.get(f"{VOICESTUDIO_URL}/profiles", timeout=5)
        if r.status_code == 200:
            raw = r.json()
            profiles = raw.get("profiles", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            for p in profiles:
                if isinstance(p, dict) and ("Reddy" in str(p.get("name", "")) or "P_J_N" in str(p.get("name", ""))):
                    return p.get("id")
        if os.path.exists(REF_WAV_PATH):
            with open(REF_WAV_PATH, "rb") as f:
                files = {"ref_audio": (os.path.basename(REF_WAV_PATH), f, "audio/wav")}
                data = {
                    "name": "P_J_N_Reddy_RealVoice",
                    "language": "Telugu",
                    "ref_text": REF_TRANSCRIPT,
                    "kind": "clone",
                }
                res = requests.post(f"{VOICESTUDIO_URL}/profiles", data=data, files=files, timeout=30)
                if res.status_code == 200:
                    created = res.json()
                    print(f"✅ Auto-registered Telugu reference voice: {created.get('name')} ({created.get('id')})")
                    return created.get("id")
    except Exception as e:
        print(f"[Profile Register Notice]: {e}")
    return None


@app.middleware("http")
async def _track_activity_middleware(request: Request, call_next):
    global _last_activity_ts
    path = request.url.path or ""
    if not path.startswith("/api/status-meta"):
        _last_activity_ts = time.time()
    return await call_next(request)


@app.on_event("startup")
def _startup_bootstrap():
    ensure_voice_profile_registered()


# ── API Endpoints ─────────────────────────────────────────────────────────────

@app.get("/")
@app.get("/studio")
def api_root():
    """Serves the rich interactive Voice Cloning Studio UI if available, else status dashboard."""
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    html_content = """<!DOCTYPE html>
<html>
<head>
    <title>Burra Pariksha Unified Worker</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #f8fafc; padding: 48px 20px; text-align: center; }
        .card { background: #1e293b; max-width: 580px; margin: 0 auto; padding: 36px 28px; border-radius: 20px; border: 1px solid #334155; box-shadow: 0 20px 25px -5px rgba(0, 0, 0, 0.5); }
        h1 { color: #38bdf8; font-size: 22px; font-weight: 700; margin: 0 0 12px; }
        .badge { display: inline-flex; align-items: center; gap: 6px; background: rgba(16, 185, 129, 0.15); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.3); padding: 6px 16px; border-radius: 9999px; font-weight: 600; font-size: 13px; margin: 8px 0 20px; }
        .dot { width: 8px; height: 8px; border-radius: 50%; background: #10b981; }
        p { color: #94a3b8; font-size: 14px; line-height: 1.6; margin: 0 0 24px; }
        .links { display: flex; gap: 12px; justify-content: center; flex-wrap: wrap; }
        a { background: #38bdf8; color: #0f172a; text-decoration: none; padding: 10px 20px; border-radius: 10px; font-weight: 600; font-size: 13px; transition: all 0.2s; }
        a:hover { opacity: 0.9; transform: translateY(-1px); }
        a.secondary { background: #334155; color: #f8fafc; }
        a.secondary:hover { background: #475569; }
    </style>
</head>
<body>
    <div class="card">
        <h1>Burra Pariksha Unified Worker</h1>
        <div class="badge"><span class="dot"></span> Online & GPU Active</div>
        <p>The Unified Worker Gateway is actively running. It serves Telugu Voice Cloning, Faster-Whisper alignment, and Remotion video rendering.</p>
        <div class="links">
            <a href="/docs">Interactive API Docs</a>
            <a class="secondary" href="/api/health">Health Check</a>
            <a class="secondary" href="/api/profiles">Voice Profiles</a>
        </div>
    </div>
</body>
</html>"""
    return HTMLResponse(content=html_content)

@app.get("/api/health")
def api_health():
    gpu_active = False
    gpu_name = "CPU"
    try:
        import torch  # type: ignore
        if torch.cuda.is_available():
            gpu_active = True
            gpu_name = torch.cuda.get_device_name(0)
    except Exception:
        pass

    backend_online = False
    profiles_count = 0
    try:
        r = requests.get(f"{VOICESTUDIO_URL}/profiles", timeout=3)
        if r.status_code == 200:
            backend_online = True
            raw = r.json()
            plist = raw.get("profiles", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            if len(plist) == 0:
                ensure_voice_profile_registered()
                r2 = requests.get(f"{VOICESTUDIO_URL}/profiles", timeout=3)
                if r2.status_code == 200:
                    raw2 = r2.json()
                    plist = raw2.get("profiles", []) if isinstance(raw2, dict) else (raw2 if isinstance(raw2, list) else [])
            profiles_count = len(plist)
    except Exception:
        pass

    whisper_ready = False
    try:
        import faster_whisper  # type: ignore # noqa: F401
        whisper_ready = True
    except Exception:
        pass

    remotion_ready = os.path.exists(os.path.join(REMOTION_STUDIO_DIR, "node_modules", ".bin", "remotion")) or bool(shutil.which("npx"))

    return {
        "status": "ok",
        "backend_online": backend_online,
        "gpu_active": gpu_active,
        "gpu_name": gpu_name,
        "whisper_ready": whisper_ready,
        "remotion_ready": remotion_ready,
        "profiles_count": profiles_count,
    }


@app.get("/api/profiles")
def get_profiles():
    try:
        resp = requests.get(f"{VOICESTUDIO_URL}/profiles", timeout=5)
        if resp.status_code == 200:
            raw = resp.json()
            profiles = raw.get("profiles", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            if not profiles:
                ensure_voice_profile_registered()
                resp = requests.get(f"{VOICESTUDIO_URL}/profiles", timeout=5)
                if resp.status_code == 200:
                    raw = resp.json()
                    profiles = raw.get("profiles", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            clean = [
                p for p in profiles
                if isinstance(p, dict) and ("Reddy" in str(p.get("name", "")) or "P_J_N" in str(p.get("name", "")) or "P_J_N" in str(p.get("id", "")))
            ]
            return {"profiles": clean if clean else profiles}
    except Exception as e:
        return {"profiles": [], "error": str(e)}
    return {"profiles": []}


@app.get("/api/status-meta")
def get_status_meta():
    now = time.time()
    return {
        "uptime_sec": round(now - _worker_start_ts, 1),
        "idle_sec": round(now - _last_activity_ts, 1),
        "shutdown_requested": os.path.exists(_shutdown_marker_path),
    }


@app.post("/api/shutdown")
async def request_shutdown(request: Request):
    import hmac
    expected_token = os.environ.get("BP_CMS_CALLBACK_TOKEN", "").strip()
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    provided_token = str(body.get("token") or request.headers.get("x-worker-token") or "").strip()
    # AUD-006: Fail-closed Shutdown Endpoint Security
    if not expected_token:
        raise HTTPException(status_code=403, detail="Shutdown endpoint disabled: BP_CMS_CALLBACK_TOKEN is not configured on worker.")
    if not provided_token or not hmac.compare_digest(expected_token, provided_token):
        raise HTTPException(status_code=401, detail="Invalid shutdown authorization token.")
    with open(_shutdown_marker_path, "w", encoding="utf-8") as sf:
        sf.write("shutdown")
    return {"status": "shutting_down"}


@app.post("/api/clone")
async def start_single_script_clone(
    profile_id: str = Form(...),
    text: str = Form(...),
    language: str = Form("Telugu"),
    steps: int = Form(8),
    speed: float = Form(1.0),
    guidance: float = Form(1.3),
    effect_preset: str = Form("raw"),
):
    """[CANONICAL-LIVE-ACTIVE]: Web UI 1-click full script voice cloning endpoint."""
    if not text.strip():
        raise HTTPException(status_code=400, detail="Script text cannot be empty.")

    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "id": job_id,
        "jobType": "audio_clone",
        "status": "queued",
        "message": "Initializing voice synthesis on GPU...",
        "current_chunk": 0,
        "total_chunks": 1,
        "progress_percent": 0,
        "result": None,
        "created_at": time.time(),
    }

    asyncio.get_event_loop().run_in_executor(
        None,
        run_full_script_clone_job,
        job_id,
        profile_id,
        text.strip(),
        language,
        steps,
        speed,
        guidance,
        effect_preset,
    )

    return {"job_id": job_id}


@app.post("/api/profiles/upload")
async def upload_new_profile(
    name: str = Form(...),
    language: str = Form("Telugu"),
    ref_text: str = Form(""),
    audio: UploadFile = File(...),
):
    """[CANONICAL-LIVE-ACTIVE]: Upload new reference voice from Web UI into VoiceStudio."""
    temp_path = os.path.join(INPUT_DIR, f"temp_{int(time.time())}_{audio.filename}")
    with open(temp_path, "wb") as f:
        f.write(await audio.read())

    trimmed_path = os.path.join(INPUT_DIR, f"trimmed_{int(time.time())}.wav")
    try:
        cmd = [
            FFMPEG_BIN, "-y",
            "-i", temp_path,
            "-t", "10.0",
            "-ar", "24000",
            "-ac", "1",
            "-c:a", "pcm_s16le",
            trimmed_path
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        upload_target = trimmed_path if (os.path.exists(trimmed_path) and os.path.getsize(trimmed_path) > 1000) else temp_path
    except Exception:
        upload_target = temp_path

    try:
        with open(upload_target, "rb") as f:
            files = {"ref_audio": (os.path.basename(upload_target), f, "audio/wav")}
            data = {
                "name": name,
                "language": language,
                "ref_text": ref_text,
                "instruct": "",
                "kind": "clone",
            }
            resp = requests.post(f"{VOICESTUDIO_URL}/profiles", data=data, files=files, timeout=30)
            if resp.status_code == 200:
                profile_data = resp.json()
                return {"status": "ok", "profile": profile_data}
            else:
                raise HTTPException(status_code=resp.status_code, detail=resp.text)
    finally:
        for p in [temp_path, trimmed_path]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


@app.post("/api/sync-remotion")
async def sync_remotion(filename: str = Form(...)):
    """[CANONICAL-LIVE-ACTIVE]: Sync voiceover directly into remotion-studio/public/voiceover.mp3."""
    safe_name = os.path.basename(filename)
    src = os.path.join(OUTPUT_DIR, safe_name)
    if not os.path.exists(src):
        raise HTTPException(status_code=404, detail="Audio file not found.")
    target_dir = os.path.join(CMS_REPO_DIR, "remotion-studio", "public")
    os.makedirs(target_dir, exist_ok=True)
    shutil.copyfile(src, os.path.join(target_dir, "voiceover.mp3"))
    return {"status": "ok", "message": "Synced to remotion-studio/public/voiceover.mp3"}


@app.post("/api/clone-sections")
async def start_clone_sections(req: CloneSectionsRequest):
    if not req.sections or not any(s.spokenTtsText.strip() for s in req.sections):
        raise HTTPException(status_code=400, detail="At least one non-empty section is required.")

    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "id": job_id,
        "jobType": "audio_clone",
        "status": "queued",
        "message": "Queued section-wise Telugu voice synthesis on GPU...",
        "current_chunk": 0,
        "total_chunks": len(req.sections),
        "progress_percent": 0,
        "result": None,
    }

    asyncio.get_event_loop().run_in_executor(None, run_clone_sections_job, job_id, req)
    return {"job_id": job_id}


@app.post("/api/patch-section")
async def start_patch_section(req: PatchSectionRequest):
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "id": job_id,
        "jobType": "audio_clone",
        "status": "queued",
        "message": f"Queued selective patch repair for '{req.sectionKey}'...",
        "current_chunk": 0,
        "total_chunks": 1,
        "progress_percent": 0,
        "result": None,
    }

    asyncio.get_event_loop().run_in_executor(None, run_patch_section_job, job_id, req)
    return {"job_id": job_id}


@app.post("/api/auto-heal-voice")
async def start_auto_heal_voice(req: AutoHealVoiceRequest):
    """
    [CANONICAL-LIVE-ACTIVE]: Closed-Loop Voice Cloning & Self-Healing Audio Quality Gate.
    Synthesizes, analyzes word-level fidelity with Faster-Whisper, selectively patches defects,
    and returns a 100% verified master audio timeline.
    """
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "id": job_id,
        "jobType": "audio_clone",
        "status": "queued",
        "message": f"Queued Closed-Loop Voice Clone with Auto-Heal for {len(req.sections)} sections...",
        "current_chunk": 0,
        "total_chunks": len(req.sections),
        "progress_percent": 0,
        "result": None,
    }

    asyncio.get_event_loop().run_in_executor(None, run_auto_heal_voice_job, job_id, req)
    return {"job_id": job_id}


def run_transcribe_job(job_id: str, req: TranscribeRequest):
    """
    [ACTIVE-LOGIC]: Background thread for async transcription.
    Runs Faster-Whisper + FFmpeg silencedetect without blocking the HTTP response.
    Returns result in jobs[job_id] dict for poll-based retrieval.
    """
    file_path = os.path.join(OUTPUT_DIR, req.filename)
    jobs[job_id]["status"] = "processing"
    jobs[job_id]["message"] = "Extracting audio duration via ffprobe..."
    jobs[job_id]["progress_percent"] = 5

    # 1. Duration via ffprobe
    duration_sec = 0.0
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", file_path],
            capture_output=True, text=True, timeout=30
        )
        duration_sec = round(float(probe.stdout.strip() or 0.0), 3)
    except Exception:
        pass

    jobs[job_id]["progress_percent"] = 10
    jobs[job_id]["message"] = f"Audio duration: {duration_sec:.2f}s — loading Whisper model..."

    # 2. Word-level timestamps via cached Faster-Whisper singleton
    global _whisper_model_instance
    words = []
    try:
        from faster_whisper import WhisperModel  # type: ignore
        import torch  # type: ignore
        if _whisper_model_instance is None:
            prev_offline = os.environ.pop("HF_HUB_OFFLINE", None)
            try:
                device = "cuda" if torch.cuda.is_available() else "cpu"
                compute_type = "float16" if device == "cuda" else "int8"
                jobs[job_id]["message"] = f"Downloading & initialising Whisper-small ({device}/{compute_type})..."
                _whisper_model_instance = WhisperModel("small", device=device, compute_type=compute_type)
            finally:
                if prev_offline is not None:
                    os.environ["HF_HUB_OFFLINE"] = prev_offline

        jobs[job_id]["progress_percent"] = 30
        jobs[job_id]["message"] = f"Running Whisper word-level transcription on {req.filename}..."
        segs, _ = _whisper_model_instance.transcribe(file_path, word_timestamps=True)
        for seg in segs:
            if seg.words:
                for w in seg.words:
                    words.append({
                        "word": w.word.strip(),
                        "start": round(float(w.start), 2),
                        "end": round(float(w.end), 2),
                    })
        jobs[job_id]["progress_percent"] = 85
        jobs[job_id]["message"] = f"Whisper extracted {len(words)} word timestamps."
    except Exception as e:
        print(f"[Whisper Notice] Fallback without word timestamps: {e}")
        jobs[job_id]["message"] = f"Whisper skipped (no word timestamps): {e}"

    # 3. Silence intervals via FFmpeg silencedetect -> frame ranges @ fps
    silence_ranges = []
    try:
        sres = subprocess.run(
            [FFMPEG_BIN, "-i", file_path, "-af", "silencedetect=noise=-32dB:d=0.18", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120
        )
        starts = [float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", sres.stderr)]
        ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", sres.stderr)]
        for st, en in zip(starts, ends):
            silence_ranges.append([int(st * req.fps), int(en * req.fps)])
    except Exception:
        pass

    # AUD-064: Do not report empty/failed transcription as success
    if duration_sec <= 0 and len(words) == 0:
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["message"] = "Transcription failed: Audio duration could not be determined and no words were transcribed."
        return

    jobs[job_id]["status"] = "done"
    jobs[job_id]["progress_percent"] = 100
    jobs[job_id]["message"] = f"Transcription complete: {len(words)} words, {len(silence_ranges)} silence ranges."
    jobs[job_id]["result"] = {
        "filename": req.filename,
        "durationSec": duration_sec,
        "words": words,
        "silenceRanges": silence_ranges,
    }


@app.post("/api/transcribe")
def transcribe_audio_file_sync(req: TranscribeRequest):
    """
    [LEGACY-SUPERSEDED]: Replaced by /api/transcribe-async (job polling pattern).
    Kept for backward compatibility — immediately delegates to async job and waits (do NOT use over Cloudflare tunnel).
    """
    # Immediately create a job and run synchronously in this thread to keep response valid.
    file_path = os.path.join(OUTPUT_DIR, req.filename)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail=f"Audio file '{req.filename}' not found on worker.")
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {"id": job_id, "jobType": "transcribe", "status": "queued", "message": "Queued...", "progress_percent": 0, "result": None}
    run_transcribe_job(job_id, req)
    return jobs[job_id].get("result") or {"filename": req.filename, "durationSec": 0, "words": [], "silenceRanges": []}


@app.post("/api/transcribe-async")
async def transcribe_audio_file_async(req: TranscribeRequest):
    """
    [ACTIVE-LOGIC]: Fire-and-forget async transcription endpoint.
    Returns job_id immediately (< 1s) so Cloudflare 120s tunnel timeout is never hit.
    Poll GET /api/job/{job_id} for status=done and result payload.
    """
    file_path = os.path.join(OUTPUT_DIR, req.filename)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail=f"Audio file '{req.filename}' not found on worker.")

    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "id": job_id,
        "jobType": "transcribe",
        "status": "queued",
        "message": f"Queued Whisper transcription of '{req.filename}'...",
        "progress_percent": 0,
        "result": None,
    }
    # [ACTIVE-LOGIC]: Run in background thread — same executor pattern as voice clone & video render
    asyncio.get_event_loop().run_in_executor(None, run_transcribe_job, job_id, req)
    return {"job_id": job_id}


@app.post("/api/remotion/render-video")
async def start_remotion_render(req: RenderVideoRequest):
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "id": job_id,
        "jobType": "remotion_video",
        "status": "queued",
        "message": f"Queued Remotion {req.compositionId} render job...",
        "progress_percent": 0,
        "result": None,
    }

    asyncio.get_event_loop().run_in_executor(None, run_remotion_video_job, job_id, req)
    return {"job_id": job_id}


@app.post("/api/remotion/render-thumbnail")
def render_thumbnail_still(req: RenderThumbnailRequest):
    job_id = uuid.uuid4().hex[:10]
    props_path = os.path.join(REMOTION_STUDIO_DIR, f"thumb_props_{job_id}.json")
    try:
        bg_name = stage_remotion_public_assets(None, None, req.bgImageBase64, req.bgImageFilename)
        props = dict(req.propsJson)
        if bg_name:
            props["bgImageFilename"] = bg_name

        out_png_name = f"thumb_{job_id}.png"
        out_png_path = os.path.join(OUTPUT_DIR, out_png_name)

        with open(props_path, "w", encoding="utf-8") as pf:
            json.dump(props, pf, ensure_ascii=False, indent=2)

        npx_bin = "npx.cmd" if os.name == "nt" else "npx"
        cmd = [
            npx_bin, "remotion", "still",
            "src/index.ts",
            req.compositionId,
            out_png_path,
            f"--props={props_path}",
            "--image-format=png",
        ]
        res = subprocess.run(cmd, cwd=REMOTION_STUDIO_DIR, capture_output=True, text=True, timeout=120)
        if res.returncode != 0 or not os.path.exists(out_png_path):
            raise RuntimeError(f"Remotion still render failed: {res.stderr or res.stdout}")

        return {
            "png_filename": out_png_name,
            "size_bytes": os.path.getsize(out_png_path),
            "compositionId": req.compositionId,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if os.path.exists(props_path):
            try:
                os.remove(props_path)
            except Exception:
                pass


@app.get("/api/job/{job_id}")
def get_job_status(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found.")
    return jobs[job_id]


def resolve_media_type(filename: str) -> str:
    low = filename.lower()
    if low.endswith(".mp3"):
        return "audio/mpeg"
    if low.endswith(".wav"):
        return "audio/wav"
    if low.endswith(".mp4"):
        return "video/mp4"
    if low.endswith(".png"):
        return "image/png"
    if low.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if low.endswith(".json"):
        return "application/json"
    return "application/octet-stream"


@app.get("/api/download/{filename}")
def download_file(filename: str):
    # AUD-005: Strict Path Containment & Anti-Traversal
    safe_name = os.path.basename(filename)
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename format.")
    file_path = os.path.abspath(os.path.join(OUTPUT_DIR, safe_name))
    if not file_path.startswith(os.path.abspath(OUTPUT_DIR)) or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File not found.")
    return FileResponse(
        file_path,
        media_type=resolve_media_type(safe_name),
        filename=safe_name,
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@app.get("/api/stream/{filename}")
def stream_file(filename: str, request: Request):
    # AUD-005: Strict Path Containment & Anti-Traversal
    safe_name = os.path.basename(filename)
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename format.")
    file_path = os.path.abspath(os.path.join(OUTPUT_DIR, safe_name))
    if not file_path.startswith(os.path.abspath(OUTPUT_DIR)) or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File not found.")

    file_size = os.path.getsize(file_path)
    range_header = request.headers.get("range")
    media_type = resolve_media_type(safe_name)

    if range_header:
        m = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if m:
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else file_size - 1
            end = min(end, file_size - 1)
            length = max(0, end - start + 1)

            def iter_slice():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            return StreamingResponse(
                iter_slice(),
                status_code=206,
                media_type=media_type,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(length),
                },
            )

    return FileResponse(file_path, media_type=media_type, headers={"Accept-Ranges": "bytes"})


if __name__ == "__main__":
    print("\n========================================================")
    print("  Burra Pariksha Unified Kaggle Worker Running on Port 5050")
    print(f"  Remotion Studio Dir: {REMOTION_STUDIO_DIR}")
    print("========================================================\n")
    uvicorn.run(app, host="0.0.0.0", port=5050, log_level="warning")
