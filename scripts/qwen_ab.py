import sys, time, torch, soundfile as sf
sys.path.insert(0, "scripts")
from emotion_ab import LINES
from qwen_tts import Qwen3TTSModel
torch.set_num_threads(6)
out = "state/emotion_ab"
m = Qwen3TTSModel.from_pretrained("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", device_map="cpu", dtype=torch.float32)
print("speakers", m.get_supported_speakers(), flush=True)
INSTR = {
 "fear": "Terrified, trembling whisper, breathless, voice shaking, gasping between words.",
 "anger": "Furious shouting, harsh and loud, spitting the words out.",
 "happiness": "Overjoyed and warm, laughing as he speaks, bright smile in the voice.",
 "excitement": "Wildly excited, fast and breathless, voice rising with thrill.",
 "curiosity": "Curious and intrigued, leaning in, slow and hushed, rising questioning tone.",
 "laugh": "Laughing out loud, amused and mocking, chuckling through the sentence.",
 "cry": "Sobbing, voice breaking and cracking, crying with grief, sniffling.",
 "smirk": "Smug, sarcastic, slow drawl with a mocking smirk.",
}
SPK = {"jack":"Ryan","thomas":"Ryan","ben":"Aiden","youngman":"Aiden","eli":"Ryan","clara":"Vivian","crowe":"Ryan"}
pieces=[]; t0=time.time(); aud=0
for i,(role,emo,_t,plain,_e,_c) in enumerate(LINES):
    t1=time.time()
    spk = SPK.get(role,"Ryan")
    try:
        wavs, sr = m.generate_custom_voice(text=plain, language="English", speaker=spk, instruct=INSTR[emo])
    except ValueError as e:
        print(e, flush=True); spk=sorted(m.get_supported_speakers())[0]
        wavs, sr = m.generate_custom_voice(text=plain, language="English", speaker=spk, instruct=INSTR[emo])
    w=wavs[0]; sf.write(f"{out}/C_qwen_{i}_{emo}.wav", w, sr); aud+=len(w)/sr
    pieces += [w, torch.zeros(int(sr*0.7)).numpy()]
    print(f"C qwen {emo} ({spk}): {len(w)/sr:.1f}s in {time.time()-t1:.0f}s", flush=True)
import numpy as np
sf.write(f"{out}/C_qwen_all.wav", np.concatenate(pieces), sr)
print(f"C qwen total: {aud:.1f}s audio in {time.time()-t0:.0f}s CPU", flush=True)
