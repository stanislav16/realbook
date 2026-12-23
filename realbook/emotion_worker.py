"""Makes emotional samples with IndexTTS2. Runs on its own, in the add-on's own Python (see emotions.py):
    python emotion_worker.py <the add-on's index-tts folder> <jobs.json>
Jobs: [{"voice": clip, "emotion": clip, "text": what to say, "out": file, "strength": 0-1, "steps": n, "seed": n}]

Kept at full precision: half precision gives lines about 1.5 times too long on a Mac. It leaks memory
with every sample, so emotions.py starts it again every few samples.
"""

import gc
import json
import os
import sys
import warnings

warnings.filterwarnings("ignore")
os.environ.setdefault("PYTORCH_MPS_HIGH_WATERMARK_RATIO", "0.65")
os.environ.setdefault("PYTORCH_MPS_LOW_WATERMARK_RATIO", "0.4")
W2V_LAYERS = 17  # only the output of layer 17 is used


def main(home: str, jobs_path: str) -> None:
    with open(jobs_path) as f:
        jobs = json.load(f)
    os.chdir(home)
    sys.path.insert(0, home)
    import torch

    load = torch.load
    torch.load = lambda *a, **k: load(*a, **{"mmap": True, **k})
    import indextts.infer_v2 as iv

    original = iv.Wav2Vec2BertModel.from_pretrained.__func__

    def trimmed(cls, *a, **k):
        model = original(cls, *a, **k)
        model.encoder.layers = model.encoder.layers[:W2V_LAYERS]
        return model

    iv.Wav2Vec2BertModel.from_pretrained = classmethod(trimmed)
    tts = iv.IndexTTS2(cfg_path="checkpoints/config.yaml", model_dir="checkpoints", use_qwen_emo=False)
    cfm = tts.s2mel.models["cfm"]
    render, steps = cfm.inference, [25]
    cfm.inference = lambda mu, lens, prompt, style, f0, n, **kw: render(mu, lens, prompt, style, f0, steps[0], **kw)
    for job in jobs:
        gc.collect()
        torch.mps.empty_cache()
        steps[0] = job["steps"]
        torch.manual_seed(job["seed"])
        part = job["out"] + ".part.wav"
        try:
            tts.infer(spk_audio_prompt=job["voice"], text=job["text"], output_path=part, emo_audio_prompt=job["emotion"],
                      emo_alpha=job["strength"], verbose=False, num_beams=1)
            os.replace(part, job["out"])
        except RuntimeError as e:  # out of memory: the rest are made by a fresh start
            print(f"## failed: {e}", flush=True)
            sys.exit(3)
    print("## done", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:3])
