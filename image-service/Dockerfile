FROM python:3.11-slim

WORKDIR /app

# Install ffmpeg for audio/video processing
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# Install the CPU-only torch wheel (no CUDA) first; diffusers needs it.
RUN pip install --no-cache-dir torch==2.5.1 --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir -r requirements.txt

# Bake the distilled (1-2 step) Stable Diffusion Turbo weights into the image
# so generation is a few seconds on CPU, with NO runtime download. Pre-warmed
# at startup — never sleeps.
ENV HF_HOME=/app/.cache/huggingface
RUN python -c "from diffusers import StableDiffusionPipeline, StableDiffusionImg2ImgPipeline; StableDiffusionPipeline.from_pretrained('stabilityai/sd-turbo', safety_checker=None, requires_safety_checker=False); StableDiffusionImg2ImgPipeline.from_pretrained('stabilityai/sd-turbo', safety_checker=None, requires_safety_checker=False); print('SD weights cached')"

# Photorealistic garment inpainting (SD1.5 DreamShaper 8 + LCM LoRA) for CPU edits.
RUN pip install --no-cache-dir peft==0.13.2
RUN python -c "from huggingface_hub import snapshot_download, hf_hub_download; snapshot_download('Lykon/dreamshaper-8-inpainting', allow_patterns=['model_index.json','scheduler/*','tokenizer/*','text_encoder/config.json','text_encoder/model.fp16.safetensors','unet/config.json','unet/diffusion_pytorch_model.fp16.safetensors','vae/config.json','vae/diffusion_pytorch_model.fp16.safetensors','feature_extractor/*']); hf_hub_download('latent-consistency/lcm-lora-sdv1-5', 'pytorch_lora_weights.safetensors'); print('Inpaint + LCM weights cached')"
RUN python -c "from rembg import new_session; new_session('u2net'); new_session('u2net_cloth_seg'); print('rembg models cached')"

COPY . .

EXPOSE 7860

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "7860"]
