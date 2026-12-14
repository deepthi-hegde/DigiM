"""
Modal.com Serverless Wan 2.1 Multi-Scene Video Worker (L4 GPU)
--------------------------------------------------------------
Generates realistic human-action 9:16 vertical video clips using Wan-AI/Wan2.1-T2V-1.3B-Diffusers
and stitches multiple scenes + voiceover audio into a single .mp4 Reel via FFmpeg.

- Free tier: uses your existing $30/month Modal free credits ($0 when idle)
- Cost after free tier: ~$0.01 - $0.03 per multi-scene Reel
- Scale-to-zero: $0 idle cost

Deploy:
  backend/.modal-venv/bin/modal deploy backend/modal_wan.py
"""

import modal

app = modal.App("digim-wan")

wan_vol = modal.Volume.from_name("digim-wan-weights", create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("ffmpeg", "libgl1", "libglib2.0-0")
    .pip_install(
        "torch==2.3.1",
        "torchvision==0.18.1",
        "diffusers>=0.32.2",
        "transformers>=4.49.0",
        "accelerate>=0.33.0",
        "ftfy",
        "sentencepiece",
        "protobuf",
        "imageio",
        "imageio-ffmpeg",
        "fastapi[standard]",
    )
    .env({"HF_HOME": "/cache/huggingface"})
)


@app.function(
    image=image,
    gpu="L4",
    timeout=600,
    volumes={"/cache/huggingface": wan_vol},
)
@modal.fastapi_endpoint(method="POST")
def generate_wan_reel(payload: dict):
    """
    POST JSON:
      {
        "scenes": ["Scene 1 prompt...", "Scene 2 prompt..."],
        "audio_base64": "<optional base64 mp3>",
        "num_frames": 49,
        "fps": 16
      }
    Returns JSON:
      {
        "status": "success",
        "video_base64": "<base64 mp4>"
      }
    """
    import base64
    import os
    import subprocess
    import tempfile
    import torch
    from diffusers import AutoencoderKLWan, WanPipeline
    from diffusers.utils import export_to_video

    scenes = payload.get("scenes") or []
    if isinstance(scenes, str):
        scenes = [scenes]
    scenes = [s.strip() for s in scenes if isinstance(s, str) and s.strip()]
    if not scenes:
        return {"status": "error", "detail": "scenes list is required"}

    scenes = scenes[:4]
    num_frames = int(payload.get("num_frames", 49))
    fps = int(payload.get("fps", 16))
    audio_b64 = payload.get("audio_base64") or ""

    model_id = "Wan-AI/Wan2.1-T2V-1.3B-Diffusers"
    vae = AutoencoderKLWan.from_pretrained(model_id, subfolder="vae", torch_dtype=torch.float32)
    pipe = WanPipeline.from_pretrained(model_id, vae=vae, torch_dtype=torch.bfloat16)
    pipe.to("cuda")

    neg_prompt = (
        "blurry, distorted faces, extra limbs, deformed hands, low quality, text artifacts, "
        "watermark, static slideshow, ugly, overexposed"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        clip_paths = []
        for idx, scene_prompt in enumerate(scenes):
            generator = torch.Generator(device="cuda").manual_seed(42 + idx)
            output = pipe(
                prompt=scene_prompt,
                negative_prompt=neg_prompt,
                height=832,
                width=480,
                num_frames=num_frames,
                guidance_scale=5.0,
                num_inference_steps=30,
                generator=generator,
            ).frames[0]

            clip_path = os.path.join(tmpdir, f"scene_{idx}.mp4")
            export_to_video(output, clip_path, fps=fps)
            clip_paths.append(clip_path)

        wan_vol.commit()

        # Concatenate scene clips with FFmpeg
        concat_txt = os.path.join(tmpdir, "concat.txt")
        with open(concat_txt, "w") as cf:
            for cp in clip_paths:
                cf.write(f"file '{cp}'\n")

        stitched_path = os.path.join(tmpdir, "stitched.mp4")
        if len(clip_paths) == 1:
            stitched_path = clip_paths[0]
        else:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt,
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                    stitched_path,
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        final_path = stitched_path
        if audio_b64:
            mp3_path = os.path.join(tmpdir, "vo.mp3")
            with open(mp3_path, "wb") as af:
                af.write(base64.b64decode(audio_b64))
            muxed_path = os.path.join(tmpdir, "final_with_audio.mp4")
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", stitched_path, "-i", mp3_path,
                    "-c:v", "copy", "-c:a", "aac", "-shortest", "-movflags", "+faststart",
                    muxed_path,
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            final_path = muxed_path

        with open(final_path, "rb") as vf:
            video_b64 = base64.b64encode(vf.read()).decode("utf-8")

    return {"status": "success", "video_base64": video_b64, "scene_count": len(clip_paths)}
