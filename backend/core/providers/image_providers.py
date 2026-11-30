import asyncio
import base64
import httpx
import io
import os
import random
import re
from .base import ImageProvider, ImageProviderError


# Pixel dimensions per ad ratio. Diffusion models expect each side to be a multiple of 16
# (FLUX/SD downsample by 8 then patch by 2); an off-grid size is silently rounded, which is
# how a "9:16" request came back looking square-ish even where the API accepted dimensions.
#
# Previously this logic was one line inside FluxSchnellProvider:
#     height = 576 if aspect_ratio == "16:9" else 1024
# so EVERY non-16:9 ratio produced a 1024x1024 square — including 9:16, which is the format
# Reels/Stories ads actually run in. Centralised here so every provider agrees.
_RATIO_DIMENSIONS = {
    "16:9": (1024, 576),
    "9:16": (576, 1024),
    "1:1":  (1024, 1024),
    "4:5":  (816, 1024),    # 0.797 — closest 16-multiple to 0.8
    "5:4":  (1024, 816),
    "4:3":  (1024, 768),
    "3:4":  (768, 1024),
    "21:9": (1024, 448),
}
_DEFAULT_DIMENSIONS = _RATIO_DIMENSIONS["16:9"]


def dimensions_for(aspect_ratio: str) -> tuple[int, int]:
    """(width, height) for an ad ratio, defaulting to 16:9 for anything unrecognised."""
    return _RATIO_DIMENSIONS.get((aspect_ratio or "").strip(), _DEFAULT_DIMENSIONS)


# Applied as a negative prompt where the provider supports one. These are the artefacts that
# make a generated image unusable as an ad, not stylistic preferences.
DEFAULT_NEGATIVE_PROMPT = (
    "watermark, signature, stock photo watermark, blurry, low resolution, jpeg artifacts, "
    "distorted proportions, extra limbs, deformed hands, malformed text, gibberish text"
)


class NanoBananaProvider(ImageProvider):
    """Gemini 2.5 Flash Image ("Nano Banana") - Google's image-generation model, reachable
    with the same GEMINI_API_KEY already used for text. Returns a data: URL directly (the
    API returns inline base64 bytes, not a hosted link) - same pattern already used for
    user-uploaded creative images elsewhere in this app."""
    async def generate_image(self, prompt: str, aspect_ratio: str = "16:9", **kwargs) -> str:
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise ImageProviderError("GEMINI_API_KEY is not set.")

        url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image:generateContent"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["IMAGE"]},
        }
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(url, params={"key": api_key}, json=payload)
        if r.status_code != 200:
            raise ImageProviderError(f"Nano Banana (Gemini image) API returned {r.status_code}: {r.text[:300]}")
        data = r.json()
        try:
            parts = data["candidates"][0]["content"]["parts"]
        except (KeyError, IndexError):
            raise ImageProviderError(f"Nano Banana returned no image candidates: {str(data)[:300]}")
        for part in parts:
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                mime = inline.get("mimeType") or inline.get("mime_type") or "image/png"
                return f"data:{mime};base64,{inline['data']}"
        raise ImageProviderError("Nano Banana response contained no image data.")

# How long to wait for Pollinations to render before handing the URL over unwarmed.
#
# Measured ~19s for a successful 1024x576 render. This was 45s, which was too generous in
# the case that actually matters: when Pollinations answers 500, the wait is pure loss and
# it pushed media generation from 40s to 105s. 25s covers a normal render with a little
# headroom and bounds the bad case to something a progress indicator can sit through.
#
# Raised to 40: 25s was below Pollinations' own spread. The same prompt measured 15s, 82s
# and a hard timeout within minutes, so a 25s ceiling turned ordinary slowness into a
# reported failure. 40s catches the common case; anything slower is handed to the browser
# unwarmed rather than failed (see generate_image).
_POLLINATIONS_WARM_TIMEOUT = float(os.getenv("POLLINATIONS_WARM_TIMEOUT_SEC", "40"))
# Two attempts, not more: each one costs a full timeout, and a service failing twice in a
# row is not having a momentary blip. Better to surface the error than to keep the user
# waiting a minute for a free endpoint that is currently unwell.
_POLLINATIONS_ATTEMPTS = int(os.getenv("POLLINATIONS_ATTEMPTS", "2"))


# How long Pollinations says to wait, when a 402 is its free per-IP rate limit.
# Returns None when the 402 is anything else, so a genuine refusal is not slept on.
_FREE_LIMIT_MAX_WAIT = float(os.getenv("POLLINATIONS_MAX_WAIT_SEC", "50"))


def _free_limit_wait(resp):
    if resp.status_code != 402:
        return None
    try:
        body = resp.json()
    except Exception:
        return None
    err = (body or {}).get("error") or {}
    if str(err.get("code") or "").upper() != "FREE_LIMIT":
        return None
    # "Retry after 8s" - believe the service rather than guessing, but never sleep
    # longer than the cap, and add a second because the window is measured server-side.
    m = re.search(r"retry after\s+(\d+)\s*s", str(err.get("message") or ""), re.I)
    wait = float(m.group(1)) + 1 if m else 10.0
    return min(wait, _FREE_LIMIT_MAX_WAIT)


class FluxSchnellProvider(ImageProvider):
    async def generate_image(self, prompt: str, aspect_ratio: str = "16:9", **kwargs) -> str:
        # Since the user couldn't log into Flux platforms, we are using Pollinations AI
        # which provides free, high-quality image generation (often powered by Flux) without ANY API key!
        import urllib.parse
        # Pollinations has NO negative_prompt parameter. When the pipeline moved text
        # suppression out of the prompt string and into a separate negative_prompt field,
        # this provider silently dropped it — and the model started baking garbled
        # lettering into ad creative. Inline the critical negatives as plain text, which
        # is the only channel Pollinations actually reads.
        negative = (kwargs.get("negative_prompt") or "").strip()
        if negative:
            # Only the terms that matter visually; the full artefact list would swamp a
            # URL-encoded GET and dilute the subject.
            key_terms = [t.strip() for t in negative.split(",")
                         if t.strip() in ("text", "words", "letters", "captions", "logos",
                                          "watermark", "signature", "blurry",
                                          "gibberish text", "malformed text")]
            if key_terms:
                prompt = f"{prompt}. Without any {', '.join(dict.fromkeys(key_terms))}"

        encoded_prompt = urllib.parse.quote(prompt)
        width, height = dimensions_for(aspect_ratio)

        # Pollinations is deterministic on the URL - the same prompt returns the exact
        # same image every time. A random seed makes each generation visually distinct,
        # even when the user regenerates from an identical prompt.
        # A caller-supplied seed makes a good generation reproducible; without one we still
        # randomise, because Pollinations is deterministic on the URL and a fixed seed would
        # return the identical image every time the user pressed Regenerate.
        seed = int(kwargs.get("seed") or random.randint(1, 1_000_000_000))
        url = f"https://image.pollinations.ai/prompt/{encoded_prompt}?width={width}&height={height}&nologo=true&seed={seed}"

        # Warm the URL before handing it out.
        #
        # Pollinations does not generate when the URL is built - it generates on the FIRST
        # GET. Returning the URL unwarmed made this function look instant (measured: 0ms)
        # while the real ~19 seconds was paid by the user's browser, after the backend had
        # already reported success. The UI therefore showed a finished generation with a
        # broken or endlessly-loading image, which is the "takes so long to reload" report.
        #
        # Fetching it here moves that wait into the generation step, where the progress
        # indicator already lives, and the response is cached so the browser's own request
        # returns immediately. A failure to warm is not fatal: the URL is still valid and
        # the browser will simply trigger generation itself, exactly as before.
        # Pollinations is intermittent: the same prompt measured a 500 in 15s, a 200 in 15s
        # and a 200 in 82s within minutes of each other. A 500 is usually transient and a
        # fresh seed clears it, so retry rather than give up - but NEVER hand back a URL
        # that was just observed serving an error. Returning it regardless is what let a
        # failed generation be saved as a finished creative whose image is an error body.
        # A TIMEOUT and an ERROR mean different things here, and treating them alike was a
        # mistake worth correcting: on a timeout Pollinations is usually still rendering, so
        # the URL frequently works by the time the browser asks for it (measured: the same
        # prompt returned 200 after 82s). Failing the generation in that case throws away an
        # image that was on its way. An explicit non-200, by contrast, is a URL known to
        # serve an error body, and handing that back as a finished creative is what this
        # retry loop exists to prevent.
        last_status = None
        timed_out = False
        rate_limited = False
        for attempt in range(_POLLINATIONS_ATTEMPTS):
            if attempt:
                seed = random.randint(1, 1_000_000_000)
                url = (f"https://image.pollinations.ai/prompt/{encoded_prompt}"
                       f"?width={width}&height={height}&nologo=true&seed={seed}")
            try:
                async with httpx.AsyncClient(timeout=_POLLINATIONS_WARM_TIMEOUT,
                                             follow_redirects=True) as client:
                    r = await client.get(url)
                last_status = r.status_code
                if r.status_code == 200 and (r.headers.get("content-type") or "").startswith("image/"):
                    return url
                # A 402 here is a RATE LIMIT, not a paywall, and a new seed does not help.
                #
                # Pollinations answers 402 with {"error":{"code":"FREE_LIMIT","message":
                # "Free limit reached: 1 image every 45 seconds per IP. Retry after 8s..."}}.
                # Both attempts used to fire inside that window - a fresh seed changes the
                # URL but not the IP - so generation failed with "no availability guarantee"
                # when the real answer was to wait a few seconds. Measured: the identical
                # prompt that failed twice succeeded on the next call once the window had
                # passed.
                retry_after = _free_limit_wait(r)
                if retry_after is not None and attempt + 1 < _POLLINATIONS_ATTEMPTS:
                    print(f"Pollinations attempt {attempt + 1}: free per-IP limit, "
                          f"waiting {retry_after}s for the window to clear.")
                    await asyncio.sleep(retry_after)
                    rate_limited = True
                    continue
                rate_limited = retry_after is not None
                print(f"Pollinations attempt {attempt + 1} returned {r.status_code} "
                      f"({r.headers.get('content-type')}); retrying with a new seed.")
            except httpx.TimeoutException:
                timed_out = True
                last_status = "timeout"
                print(f"Pollinations attempt {attempt + 1} still rendering after "
                      f"{_POLLINATIONS_WARM_TIMEOUT}s.")
                # Keep THIS url: the render it started is the one likely to land.
                break
            except Exception as e:
                last_status = f"{type(e).__name__}"
                print(f"Pollinations attempt {attempt + 1} failed ({type(e).__name__}: {e}).")

        if timed_out:
            # Hand back the URL unwarmed. The browser picks up the render already in flight;
            # worst case it waits, which is the behaviour before warming existed at all.
            print("Pollinations: handing back the URL unwarmed; the browser will wait for it.")
            return url

        if rate_limited:
            # Named precisely, because the old wording ("no availability guarantee") sent
            # people looking for a dead service or a missing key when the service was
            # working and the only problem was how often it was being asked.
            raise ImageProviderError(
                f"Pollinations free tier allows one image every 45 seconds per IP, and "
                f"{_POLLINATIONS_ATTEMPTS} attempts all fell inside that window. Wait a "
                f"minute and generate again - nothing is misconfigured. To remove the "
                f"limit, set a Pollinations API key, or configure another image provider.")
        raise ImageProviderError(
            f"Pollinations did not return an image after {_POLLINATIONS_ATTEMPTS} attempts "
            f"(last: {last_status}). It is a keyless free service with no availability "
            f"guarantee - set HUGGINGFACE_API_KEY to use FLUX.1-schnell instead, which is "
            f"both faster and reliable.")


class HFFluxSchnellProvider(ImageProvider):
    """Real FLUX.1-schnell through Hugging Face Inference Providers.

    This is the free option that actually follows prompts. Unlike Pollinations (a keyless
    proxy with no quality guarantees) it runs the real 12B FLUX.1-schnell weights, and unlike
    Cloudflare's hosted flux-1-schnell — whose API takes only prompt/seed/steps — it accepts
    width/height, so 9:16 Reels creative comes out actually vertical.

    Needs a free HF token with "Inference Providers" permission in HUGGINGFACE_API_KEY.
    Returns a data: URL because the API responds with raw image bytes, matching the pattern
    NanoBananaProvider already uses.
    """

    MODEL = os.getenv("HF_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell")

    async def generate_image(self, prompt: str, aspect_ratio: str = "16:9", **kwargs) -> str:
        api_key = os.getenv("HUGGINGFACE_API_KEY") or os.getenv("HF_TOKEN")
        if not api_key:
            raise ImageProviderError(
                "HUGGINGFACE_API_KEY is not set. Create a free token with 'Inference "
                "Providers' permission at huggingface.co/settings/tokens.")

        width, height = dimensions_for(aspect_ratio)
        # Routed by huggingface_hub rather than by a URL written out here.
        #
        # This used to POST to https://router.huggingface.co/{backend}/v1/images/generations
        # with backend pinned to "nscale". Hugging Face has since delisted nscale and stopped
        # serving provider-prefixed paths, so every call came back
        #   400 "Direct requests to /nscale are no longer supported. Use /v1/chat/completions
        #        for chat models."
        # which reads like a bug in this file rather than a dead provider, and sent whoever
        # hit it looking in the wrong place.
        #
        # Checked against HF's own model API: FLUX.1-schnell is served by fal-ai and
        # wavespeed now, nscale is not in the mapping at all, and the OpenAI-compatible
        # /v1/images/generations path answers "Model not supported by provider" for both of
        # the live ones. The real endpoint is provider-native - for fal-ai that is
        # router.huggingface.co/fal-ai/fal-ai/flux/schnell - and each provider wants its own
        # payload shape.
        #
        # Hand-writing that shape is what rotted the first time, so the client builds it.
        # provider="auto" picks a live provider, which means the next delisting resolves
        # itself instead of turning into another misleading 400.
        #
        # HF_INFERENCE_PROVIDER pins one if auto ever chooses badly. HF_INFERENCE_BACKEND,
        # which named the dead nscale path, is gone: it cannot be made to mean anything now.
        try:
            from huggingface_hub import InferenceClient
        except ImportError:
            raise ImageProviderError(
                "huggingface_hub is not installed, so the Hugging Face image provider "
                "cannot run. It is listed in requirements-deploy.txt - reinstall "
                "dependencies, or configure a different image provider.")

        provider = (os.getenv("HF_INFERENCE_PROVIDER") or "auto").strip() or "auto"
        steps = int(kwargs.get("steps", 4))   # schnell is distilled to 4; more costs time
        negative = kwargs.get("negative_prompt", DEFAULT_NEGATIVE_PROMPT)
        # Only when the caller supplied one: omitting it lets the service randomise, which
        # is what Regenerate needs.
        seed = int(kwargs["seed"]) if kwargs.get("seed") else None

        def _generate():
            client = InferenceClient(api_key=api_key, provider=provider, timeout=120)
            extra = {"seed": seed} if seed is not None else {}
            return client.text_to_image(
                prompt, model=self.MODEL, width=width, height=height,
                num_inference_steps=steps, negative_prompt=negative, **extra)

        try:
            # InferenceClient is synchronous and this runs inside async request handlers.
            image = await asyncio.to_thread(_generate)
        except Exception as e:
            # The provider's own text is passed through on purpose. A depleted account
            # answers 402 "Purchase pre-paid credits", and router.exhausted_reason() matches
            # on "402"/"credit" to stop retrying this provider for a cooldown - which only
            # works if that wording survives.
            raise ImageProviderError(f"Hugging Face image generation failed: {e}") from e

        # text_to_image returns a PIL image; every caller here expects a data URL, the same
        # shape NanoBananaProvider produces.
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

# These providers are not implemented yet. They raise rather than return a fake
# "https://mock.url/..." string, which would otherwise be saved as a real ad image_url.
class FluxProProvider(ImageProvider):
    async def generate_image(self, prompt: str, aspect_ratio: str = "16:9", **kwargs) -> str:
        raise ImageProviderError("FLUX Pro provider is not implemented.")

class IdeogramProvider(ImageProvider):
    async def generate_image(self, prompt: str, aspect_ratio: str = "16:9", **kwargs) -> str:
        raise ImageProviderError("Ideogram provider is not implemented.")

class RecraftProvider(ImageProvider):
    async def generate_image(self, prompt: str, aspect_ratio: str = "16:9", **kwargs) -> str:
        raise ImageProviderError("Recraft provider is not implemented.")

class ImagenProvider(ImageProvider):
    async def generate_image(self, prompt: str, aspect_ratio: str = "16:9", **kwargs) -> str:
        raise ImageProviderError("Google Imagen provider is not implemented.")

class GPTImageProvider(ImageProvider):
    async def generate_image(self, prompt: str, aspect_ratio: str = "16:9", **kwargs) -> str:
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise ImageProviderError("OPENAI_API_KEY is not set.")

        url = "https://api.openai.com/v1/images/generations"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        payload = {
            "model": "dall-e-3",
            "prompt": prompt,
            "n": 1,
            "size": "1024x1024" # DALL-E 3 doesn't support 16:9 standardly in the same way, but 1024x1024 is safe
        }
        
        async with httpx.AsyncClient() as client:
            response = await client.post(url, headers=headers, json=payload, timeout=60.0)
            if response.status_code == 200:
                data = response.json()
                return data["data"][0]["url"]
            else:
                raise ImageProviderError(f"OpenAI API returned status {response.status_code} - {response.text}")
