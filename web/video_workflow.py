"""Single-stage LTX-2.5 distilled text/image-to-video API graph."""

import secrets

DIFFUSION_MODEL = "ltx-2.5-22b-distilled-transformer-comfy-int8-convrot.safetensors"
TEXT_ENCODER = "gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot.safetensors"
VIDEO_VAE = "ltx-2.5-video-vae-bf16.safetensors"
AUDIO_VAE = "ltx-2.5-audio-vae-bf16.safetensors"
DISTILLED_SIGMAS = "1.0, 0.99375, 0.9875, 0.98125, 0.975, 0.909375, 0.725, 0.421875, 0.0"
OUTPUT_NODE = "23"
VIDEO_SIZES = {"landscape": (640, 384), "portrait": (384, 640), "square": (512, 512)}


DETAIL_SIZES = {"landscape": (960, 544), "portrait": (544, 960), "square": (736, 736)}
DURATIONS = (3, 5, 8, 10, 12)


def build_video_workflow(prompt, duration, layout, reference=None, adapters=(), quality="standard"):
    sizes = {"standard": VIDEO_SIZES, "detail": DETAIL_SIZES}[quality]
    width, height = sizes[layout]
    frames = duration * 24 + 1
    graph = {}

    def add(node_id, kind, **inputs):
        graph[node_id] = {"class_type": kind, "inputs": inputs}
        return [node_id, 0]

    model = add("1", "UNETLoader", unet_name=DIFFUSION_MODEL, weight_dtype="default")
    clip = add("2", "CLIPLoader", clip_name=TEXT_ENCODER, type="ltxv", device="default")
    video_vae = add("3", "VAELoader", vae_name=VIDEO_VAE)
    audio_vae = add("4", "VAELoader", vae_name=AUDIO_VAE)
    positive = add("5", "CLIPTextEncode", clip=clip, text=prompt)
    negative = add("6", "CLIPTextEncode", clip=clip, text="")
    conditioning = add("7", "LTXVConditioning", positive=positive, negative=negative, frame_rate=24.0)
    video = add("8", "EmptyLTXVLatentVideo", width=width, height=height, length=frames, batch_size=1)
    if reference:
        image = add("9", "LoadImage", image=reference)
        prepared = add("10", "LTXVPreprocess", image=image, img_compression=18)
        video = add("11", "LTXVImgToVideoInplace", vae=video_vae, image=prepared,
                    latent=video, strength=0.7, bypass=False)
    audio = add("12", "LTXVEmptyLatentAudio", audio_vae=audio_vae, frames_number=frames,
                frame_rate=24, batch_size=1)
    latent = add("13", "LTXVConcatAVLatent", video_latent=video, audio_latent=audio)
    for index, (lora, strength) in enumerate(adapters):
        model = add(str(25 + index), "LoraLoaderModelOnly", model=model, lora_name=lora, strength_model=strength)
    guider = add("15", "LTXVDualCFGGuider", model=model, positive=conditioning,
                 negative=["7", 1], video_cfg=1.0, audio_cfg=1.0)
    noise = add("16", "RandomNoise", noise_seed=secrets.randbits(32))
    sampler = add("17", "KSamplerSelect", sampler_name="euler_ancestral")
    sigmas = add("18", "ManualSigmas", sigmas=DISTILLED_SIGMAS)
    sampled = add("19", "SamplerCustomAdvanced", guider=guider, noise=noise, sampler=sampler,
                  sigmas=sigmas, latent_image=latent)
    video_latent = add("20", "LTXVSeparateAVLatent", av_latent=sampled)
    images = add("21", "VAEDecodeTiled", samples=video_latent, vae=video_vae, tile_size=512,
                 overlap=64, temporal_size=64, temporal_overlap=16)
    sound = add("22", "LTXVAudioVAEDecode", samples=["20", 1], audio_vae=audio_vae)
    movie = add("24", "CreateVideo", images=images, audio=sound, fps=24.0)
    add(OUTPUT_NODE, "SaveVideo", filename_prefix="studio-video/clip", video=movie,
        format="mp4", **{"format.codec": "h264"})
    return graph
