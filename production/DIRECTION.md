# Beyond the Pages — Writing & Directing Instructions

Visual style: stickman-video-director **A4 Cozy Storytelling** look, rendered by our own code on the VPS.
"Cozy" means visual warmth (painted, warm-lit scenes, expressive minimalist characters), not cheerful
stories: the Taranath tales stay suspenseful. Characters: white filled round head, slim white filled torso,
dark stick limbs, small dark rounded hands; each role keeps its fixed identifiers (hat, hair, mustache).
Prefer a new main setting for each new narrative segment; vary wide shots, close-ups and reactions inside it.

These rules apply to every `production/<episode>/story.json`. The adaptation step
(Claude CLI on the VPS, or a human) must follow them, and
`python -m autopipeline.validate production/<episode>` must pass before the
producer will render an episode.

## 1. Story adaptation

- **Open on dread, not chit-chat.** Segment 0 must be the most unsettling moment or image of the story
  (the hook text is overlaid on it for ~3 s). Parlor banter comes after the hook, never before it.
- Match picture to words: if a line says night/dark/storm, that segment's `mood` must be `night`/`storm`
  and threats in darkness use `silhouette`.

- Adapt for performance: favor scenes, not summary. At least **40% of segments
  must be character dialogue** (role other than the narrator), not Eli retelling.
- Keep the writer's flavor: frame-story banter in the parlor, dry humor, slow dread.
- American names and places (1930s Missouri Ozarks) unless the book's setting is changed.
- Spoken English only. Short sentences. Contractions. People interrupt, trail off,
  repeat themselves when scared ("I— I saw it. I *saw* it.").
- One segment = one speaker, one emotional beat, **8–28 words**. Split longer lines.

## 2. Emotion & voice acting

Every segment has `emotion` (from the list below) and `intensity` (0.0–1.0).
The voice engine maps these to its controls; do not invent other emotion names.

| emotion | use for | inline tags allowed |
|---|---|---|
| neutral | plain narration | — |
| warm | fondness, nostalgia | `[chuckle]` |
| happy | joy, relief, welcome | `[laugh]` `[chuckle]` |
| excited | thrill, triumph, urgency-good | `[laugh]` `[gasp]` |
| curious | questions, leaning in, suspicion-light | `[whispering]` |
| amused / smirk | teasing, sarcasm, dry jokes | `[chuckle]` `[sarcastic]` |
| fearful | dread, nervousness | `[fear]` `[gasp]` `[whispering]` |
| terrified | panic, scream-level fear | `[fear]` `[gasp]` |
| angry | rage, threat | `[angry]` `[groan]` |
| sad | grief, regret | `[sigh]` `[sniff]` |
| crying | sobbing, breaking down | `[crying]` `[sniff]` |
| surprised | shock, sudden realization | `[surprised]` `[gasp]` |
| grave | ominous narration, warnings | `[dramatic]` `[whispering]` |

Rules:
- `directed` = the line with tags placed **where the sound happens**, not only at
  the start: `"[gasp] There— [fear] there's someone in the yard."`,
  `"Ghosts? [laugh] Ben, you've been reading dime novels."`
- Max 2 tags per segment. Only the tags in the table above are valid
  (`[warm]`, `[curious]`, `[narration]` are NOT tags and will be rejected).
- Put punctuation to work: `...` for hesitation, `—` for cut-offs, `!` for force,
  `?` for rising questions. The engine follows punctuation.
- Intensity guide: 0.3 subtle, 0.6 clear, 0.9 extreme (screams, sobbing, fury).
- Narration (`role: eli` telling the story) still carries emotion: when the tale
  turns frightening, Eli's narration is `fearful` or `grave`, not `neutral`.

## 3. Staging (animation)

Each segment may include a `stage` block. If omitted, the renderer uses scene defaults.

```json
"stage": {
  "shot": "two" ,            // wide | two | single | closeup
  "focus": "jack",           // who the camera favors
  "actors": [
    {"role": "jack", "pos": "left",  "pose": "recoil", "facing": "right"},
    {"role": "eli",  "pos": "right", "pose": "point",  "facing": "left"}
  ],
  "transition": "cut"        // cut | fade | flash (flash = lightning/impact)
}
```

- Each actor may also carry `"emotion"` (same list as section 2) for their face. If
  omitted, a listener's face follows their pose (recoil = fearful, laugh = happy,
  arms-crossed = smirk, point = angry, lean-in = curious, sob = crying, else neutral).
  Pick listener poses for how *that character* feels: a villain being shouted at
  should be `arms-crossed` or `hands-on-hips`, not `recoil`.
- `seated` only in the `parlor` (the only scene with chairs). Elsewhere use `crouch`.
- `walk` / `run` = the actor travels into their `pos` during the line, then stops.
- `"silhouette": true` on an actor draws them as a dark figure (someone standing in the dark, an unseen
  threat). Use it whenever the text says a figure is in darkness or unrecognisable.
- `pos`: `far-left | left | center | right | far-right` (renderer places feet on the
  scene's floor line — never invent pixel coordinates).
- `pose`: `idle | talk | seated | walk | run | point | warn | recoil | cower |
  crouch | arms-crossed | hands-on-hips | lean-in | laugh | sob | shrug | vanish`.
- Match pose to emotion: fearful → recoil/cower, angry → point/hands-on-hips,
  curious → lean-in, happy/amused → laugh, crying → sob, smirk → arms-crossed.
- Max 3 actors on screen. The speaker must be on screen.
- Use `closeup` for the emotional peak of a scene (1–3 per episode).
- Change `shot` at least every 2–3 segments so the frame never feels static.

## 4. Scenes & art

- `scene` must be one of the backgrounds available to the renderer
  (`parlor, oak, farm, cemetery, bedroom, road`, plus any per-episode `art/*.png`).
- `mood` (`warm | dusk | night | storm | eerie | dawn`) must agree with the art and
  the SFX. No rain effect over a sunny sky: use `mood: storm` only with storm SFX.

## 5. Subtitles

Handled automatically from the voice audio (word timing). Writers only need to
keep `text` identical to what is spoken, minus tags.

## 6. Caption

`caption` keeps the existing structure: hook sentence, title line, attribution to
Taradas Bandyopadhyay's *Taranath Tantrik* with "AI-assisted" disclosure, a question
for comments, channel tagline, 5 hashtags.


## Lessons from audits (added automatically by the Claude supervisor)

## Non-negotiable audit gates

  speaker, a missing threat, a contradictory time-of-day image, or a flat emotional peak must be fixed
  in `story.json` and rebuilt before the episode can be accepted.
  Secondary characters receive the same performance direction as Eli; never leave a frightened,
  grieving, or panicked line as plain text.
  change the profile or synthesis settings and render a new take; do not claim the problem is fixed by
  changing only the picture.
  A figure may disappear only on the segment where the text says it vanished. A line saying “morning,”
  “dawn,” or “gone” gets its own matching visual state.
  sheet. Confirm readable captions, visible limbs in dark scenes, the speaker’s face, the threat’s
  silhouette, and a final hold/end card.
- Break up multi-segment confrontations with 'single' and 'closeup' shots at least every 2-3 segments, reserving 'closeup' for the emotional turning point.
- Keep 3-actor supernatural reveals in shot: 'wide' so camera push-ins do not crop the entity out of frame, and avoid the scolding 'warn' pose on silent monsters or silhouettes.
- Set shot width and camera focus so every character named as performing an action in the line (such as laughing or reacting) stays visible in frame.
- Never put silhouette: true on a visible speaking character, and use mood: "night" (not "eerie") whenever dialogue or audio places a ritual or threat in darkness.
- Keep the full seated cast in actors across consecutive parlor segments and tighten framing with shot/focus rather than dropping seated characters, so nobody swaps chairs between cuts.
- Keep every character present in a conversation inside stage.actors on every turn; isolate a speaker using shot: 'single' or 'closeup' with focus instead of deleting listeners who will vanish on wide cuts.
- Keep all active conversational participants in actors across a continuous scene (especially whenever a wide shot is used) so listeners never vanish mid-dialogue or leave empty chairs.
- Do not use crouch for an adult comforting a standing child or cower for grief; use lean-in for comforting adults and sob or sad idle for heartbroken listeners.
- Keep active conversation partners in the actors array during single or closeup reply segments so listeners never vanish if the camera pulls to a wider framing.
- Keep every character still present in a room listed in stage.actors across consecutive segments so listeners never vanish from their seats while a speaker refers to them.
- Use smirk (intensity 0.4-0.5) instead of amused for sly or manipulative moments in dark scenes, and verify that actors using walk end up positioned facing the character they are addressing.
- Always verify each actor's pos and facing against the person or threat they are addressing or reacting to, and place a closeup on the speaker at the episode's final emotional climax.
- Verify every actor's facing against the addressee's pos whenever three actors share the frame or an actor moves, so no character ever speaks or points with their back to the person they are addressing.
- When narration states a character is looking at or facing a visible threat or silhouette, orient that character toward the threat rather than toward the narrator.
- Keep actors in consistent left-to-right positions across consecutive shots in the same scene and verify that every pointing, warning, or lean-in actor's facing points directly toward the character they address.
- Keep actors in consistent left-to-right room positions across consecutive segments so pointing gestures target the intended character without another actor standing between them, and reserve silhouette figures exclusively for unseen threats or entities rather than ordinary human bystanders.
- Verify every actor's facing against their pos relative to the character or threat they address, point at, or fear, and never let flashback actors face the narrator instead of the in-scene speaker or danger.
- Double-check every speaker's pos and facing against the actor they address—especially center-positioned characters pointing or walk actors crossing past seated characters—so no one talks or points with their back turned to their target.
- Verify every actor's facing direction against the target they address or look at, and keep characters in consistent horizontal slots across consecutive segments of the same scene so sprites never swap through each other.
- Keep continuous multi-segment conversations in the same scene and mood unless the script explicitly changes location, and verify reacting actors face the character acting on them rather than a narrator.
- Keep the same `scene` value across every segment of an unbroken conversation so characters never teleport indoors and outdoors mid-scene.
- Never change scene mid-conversation; keep every consecutive segment of a continuous dialogue in the same setting and maintain consistent left-to-right actor positions across cuts.
- Do not reuse the frame-story parlor's exact night/rain mood for a flashback interior immediately preceding the return to the parlor; use a different room or distinct mood so the time jump reads immediately.
- Keep a continuous conversation in a single consistent scene background and never reuse the frame-story parlor for a separate flashback interior.
- Keep a continuous conversation in the same scene background from start to finish, and never reuse the frame-story parlor background for a flashback scene.
- Keep the same scene background across an entire flashback conversation, and only switch back to parlor on the exact segment where the seated frame-story characters reappear.
- Keep the same scene across an unbroken conversation between the same characters, and verify every actor's facing direction against directional cues in the dialogue (such as 'facing that nightmare').
- Keep scene consistent across every segment of an unbroken conversation and verify each actor's facing points toward the character or threat they are addressing or recoiling from.
- Orient every flashback character's facing toward the person or threat they are addressing or reacting to—never leave a character facing the adult narrator with their back turned to an active speaker or monster.
- Preserve left-to-right actor screen positions across consecutive segments in the same room and keep the character performing a narrated action inside the camera focus.
