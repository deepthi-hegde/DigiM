"""
Modal.com Serverless Image-to-Video Worker (Stable Video Diffusion XT on L4 GPU)
---------------------------------------------------------------------------------
Scale-to-zero Image-to-Video generator for DigiM AI Scene Showcase Reels.
- Free tier: uses your existing $30/month Modal free credits ($0 when idle)
- Cost after free tier: ~$0.005 per video clip
- Input: vertical 9:16 image (base64)
- Output: smooth motion .mp4 video clip (base64)

Deploy:
  backend/.modal-venv/bin/modal deploy backend/modal_i2v.py
"""

import modal

app = modal.App("digim-i2v")

hf_vol = modal.Volume.from_name("digim-svd-weights", create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("ffmpeg", "libgl1", "libglib2.0-0")
    .pip_install(
        "torch==2.3.1",
        "torchvision==0.18.1",
        "diffusers>=0.29.0",
        "transformers>=4.41.0",
        "accelerate>=0.30.0",
        "pillow",
        "imageio",
        "imageio-ffmpeg",
        "fastapi[standard]",
    )
    .env({"HF_HOME": "/cache/huggingface"})
)


@app.function(
    image=image,
    gpu="L4",
    timeout=300,
    volumes={"/cache/huggingface": hf_vol},
)
@modal.fastapi_endpoint(method="POST")
def generate_i2v(payload: dict):
    """
    POST JSON:
      {
        "image_base64": "<base64 jpg/png>",
        "motion_bucket_id": 127,
        "fps": 7
      }
    Returns JSON:
      {
        "status": "success",
        "video_base64": "<base64 mp4>"
      }
    """
    import base64
    import io
    import os
    import tempfile
    import torch
    from PIL import Image
    from diffusers import StableVideoDiffusionPipeline
    from diffusers.utils import export_to_video

    image_b64 = payload.get("image_base64", "")
    if not image_b64:
        return {"status": "error", "detail": "image_base64 is required"}

    motion_bucket = int(payload.get("motion_bucket_id", 127))
    fps = int(payload.get("fps", 7))

    raw_img = Image.open(io.BytesIO(base64.b64decode(image_b64))).convert("RGB")
    # 9:16 vertical resolution suited for SVD-XT on 24GB L4 GPU
    target_w, target_h = 576, 1024
    resized = raw_img.resize((target_w, target_h), Image.LANCZOS)

    pipe = StableVideoDiffusionPipeline.from_pretrained(
        "stabilityai/stable-video-diffusion-img2vid-xt",
        torch_dtype=torch.float16,
        variant="fp16",
    )
    pipe.to("cuda")
    pipe.enable_model_cpu_offload() if False else None

    generator = torch.manual_seed(42)
    frames = pipe(
        resized,
        height=target_h,
        width=target_w,
        num_frames=25,
        decode_chunk_size=8,
        motion_bucket_id=motion_bucket,
        noise_aug_strength=0.02,
        generator=generator,
    ).frames[0]

    hf_vol.commit()

    with tempfile.TemporaryDirectory() as tmpdir:
        out_mp4 = os.path.join(tmpdir, "motion.mp4")
        export_to_video(frames, out_mp4, fps=fps)
        with open(out_mp4, "rb") as vf:
            video_b64 = base64.b64encode(vf.read()).decode("utf-8")

    return {"status": "success", "video_base64": video_b64}
