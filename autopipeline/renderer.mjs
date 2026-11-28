// Beyond the Pages renderer v2
// - Staging from story.json `stage` blocks (positions on measured floor lines, chairs)
// - 17 poses, emotion + intensity driven faces (tears, sweat, smirk, flush)
// - Camera shots: wide / two / single / closeup with eased moves between segments
// - Transitions: cut / fade / flash
// - Word-synced subtitles from align.py (speaker label + active-word highlight)
import fs from 'node:fs';
import path from 'node:path';
import {spawn} from 'node:child_process';
import {createRequire} from 'node:module';

const args = process.argv.slice(2);
function argVal(flag, fallback) {
  const i = args.indexOf(flag);
  return i >= 0 && args[i + 1] ? args[i + 1] : fallback;
}

const ROOT = path.resolve(argVal('--root', process.cwd()));
const EP_DIR = path.resolve(argVal('--episode-dir', path.join(ROOT, 'production/chapter-01')));
const SKILL_DIR = path.join(ROOT, 'vendor/stickman-video-director/skills/directing-stickman-videos');
const require = createRequire(path.join(SKILL_DIR, 'package.json'));
const {createCanvas, loadImage, GlobalFonts} = require('@napi-rs/canvas');

const FFMPEG = path.join(ROOT, 'tools/ffmpeg');
const W = Number(argVal('--width', 1280));
const H = Math.round(W * 9 / 16);
const K = W / 1280; // layout authored at 1280x720
const FPS = 24;
const PREVIEW_SECONDS = Number(argVal('--seconds', 0));
const COVER = argVal('--cover', null);          // variant index: render one cover frame instead of the video
const COVER_MODE = COVER !== null;

GlobalFonts.registerFromPath(path.join(SKILL_DIR, 'assets/fonts/ArchivoBlack.ttf'), 'ArchivoBlack');
GlobalFonts.registerFromPath(path.join(SKILL_DIR, 'assets/fonts/Nunito.ttf'), 'Nunito');
GlobalFonts.registerFromPath(path.join(SKILL_DIR, 'assets/fonts/NotoSans.ttf'), 'NotoSans');

const timeline = JSON.parse(fs.readFileSync(path.join(EP_DIR, 'timeline.json'), 'utf8'));
const segments = timeline.segments;
const hook = timeline.hook || {};
// Content ends at CONTENT_END. A full render then appends a black hold (the closing bell rings here, see
// audio_mix.py) and an end card. Previews and cover renders stop at the content end, as before.
const CONTENT_END = PREVIEW_SECONDS > 0 ? Math.min(PREVIEW_SECONDS, Number(timeline.total_duration)) : Number(timeline.total_duration);
// Black hold then end card, as the owner asked: 2 s of black (the closing bell rings at its start) and a
// 7.5 s subscribe / next-story slate. The two must keep summing to 9.5 s: render_chunks.py and audio_mix.py
// (END_TAIL) both pad the audio to exactly that tail.
const END_HOLD = 2.0, END_CARD = 7.5;
const TAIL = PREVIEW_SECONDS > 0 || COVER_MODE ? 0 : END_HOLD + END_CARD;
const totalDuration = CONTENT_END + TAIL;
const totalFrames = Math.ceil(totalDuration * FPS);
const START_FRAME = Math.max(0, Number(argVal('--start-frame', 0)));
const END_FRAME = Math.min(totalFrames, Number(argVal('--end-frame', totalFrames)));
const CHUNK_MODE = args.includes('--video-only');
if (!COVER_MODE && (!Number.isInteger(START_FRAME) || !Number.isInteger(END_FRAME) || END_FRAME <= START_FRAME)) throw new Error('Invalid render frame range');
const FADE_IN = 0.3, FADE_OUT = 0.4;  // seconds: fade-ins start the line, fade-outs live in the pause before the next line

// Story character names (role id -> display name) from the episode's story.json, so captions tag
// "OTIS" rather than the generic role id. Missing file or entry falls back to roleLabel(role).
const STORY = (() => { try { return JSON.parse(fs.readFileSync(path.join(EP_DIR, 'story.json'), 'utf8')); } catch { return {}; } })();
const CHAR_NAME = {...(STORY.characters || {})};
for (const [role, prof] of Object.entries(STORY.voice_profiles || {})) {
  const m = String(prof).match(/^([^:]+):/);
  if (m && !CHAR_NAME[role]) CHAR_NAME[role] = m[1].trim();
}
// Speaker tag: the episode's own display name for the role (story.json `characters`, else the head of its
// voice profile), never a name baked into this file. A hardcoded {youngman: 'Young Eli'} used to live here,
// which labelled the Mill Creek visitor "YOUNG ELI" in an episode where the young man is a stranger to Eli;
// a role the episode does not name is labelled by its own role id instead.
// First given name, honorifics dropped ("Dr. Walter Hayes" -> "WALTER").
function speakerTag(role) {
  const full = CHAR_NAME[role];
  if (!full) return null;
  const bare = full.replace(/^(Dr|Mr|Mrs|Ms|Miss|Prof|Rev)\.?\s+/i, '').trim();
  return bare.split(/\s+/)[0] || null;
}

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const lerp = (a, b, t) => a + (b - a) * clamp(t, 0, 1);
const easeOut = t => 1 - Math.pow(1 - clamp(t, 0, 1), 3);
const easeInOut = t => {
  const x = clamp(t, 0, 1);
  return x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2;
};
function hash(n) {
  const s = Math.sin(n * 127.1 + 311.7) * 43758.5453123;
  return s - Math.floor(s);
}

// Legacy emotion names from older story.json files -> v2 set
const EMO_ALIAS = {
  urgent: 'fearful', uneasy: 'fearful', troubled: 'fearful', afraid: 'fearful', ominous: 'grave',
  thoughtful: 'neutral', reflective: 'neutral', quiet: 'sad', firm: 'angry', bitter: 'angry',
  threatening: 'angry', inviting: 'warm', proud: 'warm', relieved: 'happy',
};
const emo = e => EMO_ALIAS[e] || e || 'neutral';

// ---------- scene layout (measured on the 1672x941 art, authored at 1280x720) ----------
const LAYOUT = {
  // three seats: the two armchairs painted in the art plus a stool the renderer draws on the empty boards
  // by the bookcase (see drawParlorStool), so a third parlor character can sit instead of standing in the corner.
  // The right-hand marks stop short of that stool: the far-right actor stands at 1040, clear of the stool's
  // boards at 1170 (the 'right' mark moved with it), so a standing actor's legs are never drawn through the
  // seat. The two marks are only 140 px apart, so the separation pass in stageFor (MIN_SEP) widens the drawn
  // pair to 180 px by taking the difference off the 'right' actor rather than pushing anyone onto the stool.
  // `furniture` is the horizontal band the painted room occupies (left armchair, tea table, right armchair);
  // `standSlots` are the two clear floor strips outside it. In a shot with a seated actor the standing
  // actors move onto those slots, otherwise the left/centre/right marks leave them drawn through a chair or
  // through the tabletop (see the parlor slot pass in stageFor).
  parlor:   {floor: 655, xs: [170, 330, 640, 900, 1040], chairs: {left: [384, 474], right: [864, 482], stool: [1170, 476]},
             furniture: [222, 1017], standSlots: [170, 1040]},
  bedroom:  {floor: 668, xs: [150, 320, 540, 740, 900]},
  cemetery: {floor: 660, xs: [190, 380, 640, 930, 1100]},
  oak:      {floor: 640, xs: [520, 650, 800, 960, 1110]},
  farm:     {floor: 630, xs: [180, 380, 600, 820, 980], safeX: 330}, // fence posts sit left of x≈235
  road:     {floor: 640, xs: [200, 400, 640, 880, 1080]},
};
const POSN = {'far-left': 0, left: 1, center: 2, right: 3, 'far-right': 4};
const BODY_SCALE = 1.26;
// Per-character rig overrides. The script gives each role its size ("he towered a full head over me"), so a
// role can carry its own height scale instead of one ternary. Crowe is the towering villain; the white-bearded
// stranger/elder and Clara keep the sizes they always had.
const CHAR_RIG = {
  crowe: {tall: 1.24}, stranger: {tall: 1.03}, elder: {tall: 1.03}, clara: {tall: 0.94},
  // A nine-year-old niece must read as a child, not as another adult clone: she is drawn three quarters
  // adult height. Henry is the early-50s patriarch and the travelling hex-doctor is a big strutting man.
  lizzie: {tall: 0.74}, nell: {tall: 0.97}, henry: {tall: 1.06}, hexdoctor: {tall: 1.05},
};
const tallFor = role => (CHAR_RIG[role] && CHAR_RIG[role].tall) || 1.0;
const FAR_PULL = 0.4;     // far-left/far-right move this fraction of the way toward left/right
const STAGE_EDGE = 0.12;  // no actor's feet closer than this to the art's side edges
const CHAIR_CLEAR = 110;  // px: a standing actor keeps this far (x) from an occupied chair so it can't hide the seated one
const MIN_SEP = 180;      // px: least x between two standing actors. Two head circles are ~91 px across at
                          // BODY_SCALE (and ~113 px on a tall rig), and a lean-in slides a head another ~23 px
                          // toward the listener, so anything under this puts one actor's face on the other's.
                          // It also keeps a pointing arm (86 px reach) out of the neighbour's torso.
const SLOT_SETTLE = 0.3;  // s: a small same-scene re-block settles well inside the first coverage shot
                          // (coverage cuts need a word ending at least 1.2 s in), so no framing cut ever
                          // shows an actor still sliding between two world X slots.
const SLOT_SNAP = 2 * MIN_SEP; // px: a bigger mark change is a new blocking, not a step: cut straight to it
                               // instead of dragging the actor across the room between two camera framings.

const ROLE_COLOR = {
  eli: '#F2B35B', jack: '#7FC4FF', ben: '#9BE08C', thomas: '#E9E2D0', crowe: '#FF7A6B',
  stranger: '#C9A7FF', deputy: '#FFD86B', clara: '#FF9FC8', elder: '#C9A7FF', youngman: '#8FE6E0',
  lizzie: '#FFC2E2', ma: '#FFB27A', ruth: '#FFA6C4', henry: '#9FD3FF', nell: '#D6E8A8',
  aunt: '#E3C9FF', hexdoctor: '#8FE3B0', arthur: '#C6B089', lucy: '#F2A7B8',
};
// No global name table: a role with no name in this episode's story.json is labelled by its role id
// ("crowe" -> "Crowe"), so names from other episodes can never leak into captions.
const roleLabel = role => String(role || '').replace(/[_-]+/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
// Mandatory distinct identifier per role (drawn on the figure). Unlisted roles get a console warning.
const ROLE_MARK = {
  eli: 'brown hair + mustard waistcoat', jack: 'dark hair + red neckerchief', ben: 'bow tie', thomas: 'mustache + overalls',
  crowe: 'wild dark beard + hat + crimson-lined dark coat', stranger: 'white beard', elder: 'white beard', deputy: 'badge + hat', clara: 'bun + shawl',
  youngman: 'hair + green vest', caleb: 'flat cap', amos: 'dark beard', pike: 'wide-brim hat', doctor: 'spectacles + bag',
  lizzie: 'child scale + ribboned braids + pinafore', ma: 'dark high bun + apron', ruth: 'long auburn hair + rose shawl',
  henry: 'flat cap + grey moustache + vest', nell: 'kerchief + work apron', aunt: 'silver updo + lace collar + brooch',
  hexdoctor: 'tall banded hat + forked beard + long coat',
  arthur: 'short cropped grey hair + thick moustache + dark work vest', lucy: 'long dark hair + ribbon + calico dress',
};
const DARK_MOODS = new Set(['night', 'storm', 'eerie']);
for (const sg of segments) {
  for (const a of (sg.stage?.actors || [])) {
    if (!ROLE_MARK[a.role] && !COVER_MODE) console.warn(`[look] role "${a.role}" has no distinct identifier in ROLE_MARK`);
  }
}
// Explicit character identity, keyed by role. story.json carries no gender/age field, so looks used to fall
// back to LOOK_KIT in order of first appearance -- which drew the widowed farmer Arthur with a female bob and
// the bride Lucy with a boyish cut. Hair, clothing and props are chosen from these flags instead: a woman
// never gets a man's cut or a walking cane, and the kit fallback only draws a cut that fits the role.
const CHAR_ID = {
  eli: {g: 'm'}, jack: {g: 'm'}, ben: {g: 'm'}, thomas: {g: 'm'}, arthur: {g: 'm'}, henry: {g: 'm'},
  youngman: {g: 'm'}, stranger: {g: 'm'}, elder: {g: 'm'}, crowe: {g: 'm'}, deputy: {g: 'm'},
  caleb: {g: 'm'}, amos: {g: 'm'}, pike: {g: 'm'}, doctor: {g: 'm'}, hexdoctor: {g: 'm'},
  lucy: {g: 'f'}, clara: {g: 'f'}, lizzie: {g: 'f'}, ma: {g: 'f'}, ruth: {g: 'f'}, nell: {g: 'f'},
  aunt: {g: 'f'}, mae: {g: 'f'}, rose: {g: 'f'}, martha: {g: 'f'},
};
const genderOf = role => (CHAR_ID[role] && CHAR_ID[role].g) || null;
const isFemale = role => genderOf(role) === 'f';
// Fallback looks. A role with a bespoke look of its own is drawn by its branch in drawHair / the costume
// accents; any other role (a character an episode introduces by name, e.g. "hollis") is handed the next look
// of its gender from this kit in order of first appearance, so two characters can never share the same blank
// model and a role keeps the same look for the whole episode instead of flickering between variants.
const LOOK_KIT = [
  {hair: 'bob', hat: null, col: '#4A3222', g: 'f'},
  {hair: 'long', hat: null, col: '#3B261C', g: 'f'},
  {hair: 'bun', hat: null, col: '#6B4326', g: 'f'},
  {hair: 'short', hat: 'round', col: '#6E4B2E', g: 'm'},
  {hair: 'short', hat: 'brim', col: '#2F2838', g: 'm'},
  {hair: 'buzz', hat: null, col: '#5A5148', g: 'm'},
  {hair: 'long', hat: 'kerchief', col: '#4A2F3E', g: 'f'},
  {hair: 'bun', hat: 'brim', col: '#4A3B52', g: 'f'},
  {hair: 'bob', hat: 'kerchief', col: '#33513F', g: 'f'},
];
function strHash(str) {
  let n = 0;
  for (let i = 0; i < String(str).length; i++) n = (n * 31 + String(str).charCodeAt(i)) % 99991;
  return n;
}
const KIT_ROLE = new Map();
for (const sg of segments) {
  for (const a of (sg.stage?.actors || [])) {
    if (a.role && !ROLE_MARK[a.role] && !KIT_ROLE.has(a.role)) KIT_ROLE.set(a.role, KIT_ROLE.size);
  }
}
const kitLook = role => {
  const n = LOOK_KIT.length;
  const start = (KIT_ROLE.has(role) ? KIT_ROLE.get(role) : strHash(role)) % n;
  const g = genderOf(role);
  // walk forward to the first kit entry that matches the role's gender (the old entry itself when the role
  // has no identity entry, so unknown roles keep exactly the look they had)
  if (g) for (let k = 0; k < n; k++) { const look = LOOK_KIT[(start + k) % n]; if (look.g === g) return look; }
  return LOOK_KIT[start];
};

// ---------- staging ----------
function legacyStage(seg) {
  const cast = Array.isArray(seg.cast) && seg.cast.length ? seg.cast.slice(0, 3) : [seg.role || 'eli'];
  const scene = seg.scene || 'parlor';
  const spots = cast.length === 1 ? ['center'] : cast.length === 2 ? ['left', 'right'] : ['far-left', 'center', 'right'];
  const e = emo(seg.emotion);
  const actors = cast.map((r, i) => ({
    role: r, pos: spots[i], facing: i < cast.length / 2 ? 'right' : 'left',
    pose: scene === 'parlor' && i < 2 ? 'seated' : r === seg.role ? poseForEmotion(e) : 'idle',
  }));
  return {shot: cast.length === 1 ? 'single' : 'two', focus: seg.role, actors};
}

function poseForEmotion(e) {
  return {
    fearful: 'recoil', terrified: 'cower', angry: 'point', curious: 'lean-in', happy: 'laugh',
    amused: 'laugh', smirk: 'arms-crossed', crying: 'sob', sad: 'idle', surprised: 'recoil',
    excited: 'talk', grave: 'talk',
  }[e] || 'talk';
}

function stageFor(seg) {
  const st = seg.stage && Array.isArray(seg.stage.actors) && seg.stage.actors.length ? seg.stage : legacyStage(seg);
  const scene = seg.scene || 'parlor';
  const lay = LAYOUT[scene] || LAYOUT.road;
  const e = emo(seg.emotion);
  // Parlor seats are places, not a pool. With three actors the old "nearest free chair" pass gave the
  // far-left actor the green armchair, pushed 'left' onto the brown one and 'right' onto the stool for that
  // line only; when the third actor left the two regulars swapped back. Bind the authored marks to the
  // furniture instead: 'left' always sits in the green chair, 'right' in the brown one and 'far-right' on
  // the stool, no matter how many actors share the segment. Marks without a bound seat (center, far-left)
  // take the nearest seat still free, so a third sitter lands on the stool rather than displacing anyone.
  const CHAIR_FOR_POS = {left: 'left', right: 'right', 'far-right': 'stool'};
  const usedChairs = new Set();
  const seatFor = new Map();
  if (lay.chairs) {
    st.actors.forEach((a, i) => {
      const key = CHAIR_FOR_POS[a.pos];
      if (a.pose === 'seated' && key && !usedChairs.has(key)) { usedChairs.add(key); seatFor.set(i, key); }
    });
    // Marks that bind to no chair (center, far-left) take the nearest free one, and they are served left to
    // right by their authored mark rather than in stage.actors order: whichever sits nearest a free chair
    // claims it, so re-ordering the actors can never move a sitter into someone else's armchair.
    const unbound = st.actors
      .map((a, i) => ({i, mx: lay.xs[POSN[a.pos] ?? 2]}))
      .filter(({i}) => st.actors[i].pose === 'seated' && !seatFor.has(i))
      .sort((p, q) => p.mx - q.mx);
    for (const {i, mx} of unbound) {
      const free = Object.keys(lay.chairs).filter(k => !usedChairs.has(k));
      if (!free.length) break;
      const key = free.reduce((best, k) =>
        Math.abs(lay.chairs[k][0] - mx) < Math.abs(lay.chairs[best][0] - mx) ? k : best, free[0]);
      usedChairs.add(key); seatFor.set(i, key);
    }
  }
  const actors = st.actors.map((a, i) => {
    let pose = a.pose || 'idle';
    const facing = a.facing === 'left' ? -1 : 1;
    let x = lay.xs[POSN[a.pos] ?? 2], y = lay.floor, scale = BODY_SCALE;
    const mark = x; // the authored anchor, kept as the outward limit for the separation pass below
    if (pose === 'seated' && lay.chairs) {
      const key = seatFor.get(i); // only when every seat is taken does a seated actor stand at its mark
      if (key) {
        [x, y] = lay.chairs[key];
        scale = BODY_SCALE * 0.86;
        y += 58 * scale; // hip sits on cushion
      } else {
        pose = 'idle';
      }
    } else if (pose === 'seated') {
      pose = 'crouch';
    }
    if (pose !== 'seated') {
      // far-left/far-right marks sit on the frame edge: pull them inward unless the shot is a deliberate wide
      const p = POSN[a.pos];
      if ((p === 0 || p === 4) && ((st.shot || 'two') !== 'wide' || st.actors.length <= 2)) {
        x = lerp(lay.xs[p], lay.xs[p === 0 ? 1 : 3], FAR_PULL);
      }
      x = clamp(x, 1280 * STAGE_EDGE, 1280 * (1 - STAGE_EDGE));
      if (lay.safeX) x = Math.max(x, lay.safeX); // scene foreground (farm fence) hides anyone further left
    }
    const actorEmo = a.emotion ? emo(a.emotion) : a.role === seg.role ? e : emotionForPose(pose);
    return {role: a.role, x, y, scale, mark, facing, pose, emotion: actorEmo, seed: i + 1, silhouette: !!a.silhouette};
  });
  // Adjacent standing actors must not collide. The far-left / far-right marks are pulled inward by FAR_PULL,
  // and the parlor's right-hand pair is only 140 px apart to begin with, so that pull left just 84 px between
  // the two -- less than the two 45 px head circles -- and a leaning actor's head sat on the other's face while
  // a pointing arm crossed his torso. Whenever two standing actors land closer than MIN_SEP, push the pair
  // apart: the one nearer the frame edge gives way first, out to its authored mark (the spacing the scene was
  // laid out with, which already clears the furniture), and any remainder comes off the inner actor. This runs
  // before the chair pass below, so a seated neighbour still has the last word over a standing one.
  const standers = actors.filter(a => a.pose !== 'seated').sort((a, b) => a.x - b.x);
  for (let k = 0; k + 1 < standers.length; k++) {
    const a = standers[k], b = standers[k + 1];
    let need = MIN_SEP - (b.x - a.x);
    if (need <= 0) continue;
    const outer = (a.x + b.x) / 2 < 1280 / 2 ? a : b, inner = outer === a ? b : a;
    // outward is bounded by the actor's own mark and by whatever the scene puts in the way of the frame
    // edge: the stage edge itself, and the farm's fence (lay.safeX), which hides anyone further left
    const edge = outer === a ? Math.max(outer.mark, 1280 * STAGE_EDGE, lay.safeX || 0)
                             : Math.min(outer.mark, 1280 * (1 - STAGE_EDGE));
    const move = Math.min(need, Math.max(0, outer === a ? outer.x - edge : edge - outer.x));
    outer.x += outer === a ? -move : move;
    need -= move;
    if (need > 0) inner.x += inner === a ? -need : need;
  }
  for (const a of standers) {
    a.x = clamp(a.x, 1280 * STAGE_EDGE, 1280 * (1 - STAGE_EDGE));
    if (lay.safeX) a.x = Math.max(a.x, lay.safeX);
  }
  // standing actors must not stand over an occupied chair (that hides the seated actor): move them to the
  // nearest clear x beside that chair
  const seatX = actors.filter(a => a.pose === 'seated').map(a => a.x);
  for (const a of actors) {
    if (a.pose === 'seated') continue;
    for (const cx of seatX) {
      if (Math.abs(a.x - cx) < CHAIR_CLEAR) {
        const left = cx - CHAIR_CLEAR, right = cx + CHAIR_CLEAR;
        a.x = clamp(Math.abs(a.x - left) <= Math.abs(a.x - right) ? left : right, 1280 * STAGE_EDGE, 1280 * (1 - STAGE_EDGE));
      }
    }
  }
  // The parlor's marks name places in the furniture, not clear floor: 'left' is where the left armchair
  // stands, 'center' is the tea table, 'right' is the right armchair. That is fine when everyone is standing
  // and the marks are only blocking, but once a character is seated the room is occupied and a third actor
  // left on a mark is drawn through the seat of the character beside him (seg 5), through an empty armchair
  // (seg 31) or through the tabletop (seg 50). Move every non-seated actor that falls in the furniture band
  // to the clear floor slots beside the armchairs (the hearth boards at 170, the boards before the stool at
  // 1040), taking the nearest free slot; clear standers keep their mark. Only the parlor authors these.
  if (Array.isArray(lay.standSlots) && Array.isArray(lay.furniture) && actors.some(a => a.pose === 'seated')) {
    const [f0, f1] = lay.furniture;
    const seats = actors.filter(a => a.pose === 'seated').map(a => a.x);
    const used = actors.filter(a => a.pose !== 'seated' && (a.x < f0 || a.x > f1)).map(a => a.x);
    const movers = actors.filter(a => a.pose !== 'seated' && a.x >= f0 && a.x <= f1);
    for (const a of movers) {
      const slot = lay.standSlots
        .filter(s => seats.every(cx => Math.abs(s - cx) >= CHAIR_CLEAR))
        .filter(s => used.every(u => Math.abs(s - u) >= MIN_SEP))
        .sort((p, q) => Math.abs(p - a.x) - Math.abs(q - a.x))[0];
      if (slot !== undefined) { a.x = slot; used.push(slot); }
    }
  }
  return {shot: st.shot || 'two', focus: st.focus || seg.role, transition: st.transition, actors};
}

// A listener's face follows the body language the writer chose for them.
function emotionForPose(pose) {
  return {recoil: 'fearful', cower: 'terrified', laugh: 'happy', sob: 'crying', 'lean-in': 'curious',
    point: 'angry', 'hands-on-hips': 'angry', 'arms-crossed': 'smirk', warn: 'fearful', shrug: 'neutral'}[pose] || 'neutral';
}

// ---------- walk-in entrances ----------
// A walker/runner is drawn travelling into its mark over its line instead of stepping in place. A listener may
// take its time in the background, but a line's own speaker must be in shot from the first frame of that line:
// their entrance starts just inside the frame and lands on the mark within ENTRY_SPK seconds, so a "run" line
// never opens with the speaker still off screen (or half-cropped at the edge) while they talk.
const ENTRY_FAR = {run: 420, walk: 240};  // px behind the mark: a listener's entrance
const ENTRY_NEAR = {run: 130, walk: 100}; // px behind the mark: a speaker's entrance
const ENTRY_SPK = 0.4;                    // seconds a speaker's entrance takes to land
function entryDist(a, speaker) {
  return (speaker ? ENTRY_NEAR : ENTRY_FAR)[a.pose] || 0;
}
// Walk-on entrances are a formation, not a set of independent strolls. Two actors walking the same way keep
// the spacing of their marks only while they cover the same ground in the same time: give the group one shared
// distance and one shared duration, or the one with the shorter entrance (the speaker, 100 px in 0.4 s) lands
// on its mark and is walked straight through by the neighbour still on its way in from behind the same mark --
// which is what merged Ben's and Jack's heads a few seconds into seg 1. Returns one {dist, dur} per actor
// (null when still).
function entryPlan(stage, speakerRole, slotDur) {
  const plan = stage.actors.map(() => null);
  const movers = stage.actors.map((a, k) => ({a, k})).filter(({a}) => a.pose === 'walk' || a.pose === 'run');
  if (!movers.length) return plan;
  const still = stage.actors.filter(a => a.pose !== 'walk' && a.pose !== 'run');
  const groups = [];
  for (const dir of [1, -1]) {
    const grp = movers.filter(({a}) => (a.facing || 1) * dir > 0);
    if (!grp.length) continue;
    let dist = Math.min(...grp.map(({a}) => entryDist(a, a.role === speakerRole)));
    // an entrance reaches back behind the mark: it may not reach past somebody standing still, who cannot get
    // out of the way (the marks are MIN_SEP apart, and one clearance of floor is what the entrance needs)
    for (const {a} of grp) {
      for (const s of still) {
        const back = (s.x - a.x) * dir;
        if (back < 0) dist = Math.min(dist, -back - MIN_SEP);
      }
    }
    const spk = grp.some(({a}) => a.role === speakerRole);
    groups.push({dir, grp, dist: Math.max(0, dist), dur: spk ? ENTRY_SPK : Math.max(1.2, slotDur * 0.85)});
  }
  // Two walkers who back away from each other (one leaving to the left, one to the right) start on the boards
  // between their marks: their two entrances may not add up to more than that stretch minus a clearance, or the
  // pair walks through each other. Walkers who face each other enter from their own sides and only converge
  // onto marks that are already MIN_SEP apart, so their paths never meet and they are left alone.
  const geo = groups.find(g => g.dir === -1), pos = groups.find(g => g.dir === 1);
  if (geo && pos) {
    // the deepest entrance from each side is the one that reaches furthest into the other's half: the
    // rightmost marker of the left-goers against the leftmost marker of the right-goers
    const back = geo.grp.reduce((m, x) => x.a.x > m.a.x ? x : m, geo.grp[0]).a;
    const fwd = pos.grp.reduce((m, x) => x.a.x < m.a.x ? x : m, pos.grp[0]).a;
    const budget = Math.max(0, (fwd.x - back.x) - MIN_SEP);
    const total = geo.dist + pos.dist;
    if (total > budget) { const k = total > 0 ? budget / total : 0; geo.dist *= k; pos.dist *= k; }
  }
  for (const g of groups) for (const {k} of g.grp) plan[k] = {dist: g.dist, dur: g.dur};
  return plan;
}
// Where a walker/runner is actually drawn at localT seconds into its line, and whether it has landed.
function entryTravel(a, localT, slotDur, speaker, entry = null) {
  const e = entry || {dist: entryDist(a, speaker), dur: speaker ? ENTRY_SPK : Math.max(1.2, slotDur * 0.85)};
  const prog = clamp(localT / Math.max(1 / FPS, e.dur), 0, 1);
  return {x: a.x - a.facing * e.dist * (1 - easeInOut(prog)), done: prog >= 1 || e.dist <= 0};
}

// ---------- subtitles ----------
const ABBREV = /^(Dr|Mr|Mrs|Ms|Prof|Rev|St|Mt|Jr|Sr|Gen|Capt|Col|Lt|Sgt)\.$/i;
// align.py splits the script on whitespace only, so two words joined by an em dash arrive as a single token
// ("Bone-Priest—one", "few—but"). Drawn as one token they share one gap and one highlight; split them at the
// dash — the dash stays with the word before it — and give the halves times proportional to their length so
// the karaoke highlight stays in step. The half after the dash is flagged `tight` so it still renders closed
// up against the dash, as one word.
const DASH_TOKEN = /^(.+[—–])([^\s—–].*)$/;
function splitDashTokens(words) {
  const out = [];
  for (const w of words) {
    const m = DASH_TOKEN.exec(w.w);
    if (!m) { out.push(w); continue; }
    const cut = w.start + (w.end - w.start) * m[1].length / (m[1].length + m[2].length);
    out.push({...w, w: m[1], end: cut}, {...w, w: m[2], start: cut, tight: true});
  }
  return out;
}
function buildSubtitleChunks(segs) {
  const chunks = [];
  for (let si = 0; si < segs.length; si++) {
    const seg = segs[si];
    // The visual block owns [seg.start, next segment's start): the frame cuts there even while the audio CUT
    // holds a silent pause. Captions must live inside that block, not in the pause after it.
    const slotStart = Number(seg.start) || 0;
    const slotEnd = si + 1 < segs.length ? (Number(segs[si + 1].start) || 0) : Infinity;
    let words = Array.isArray(seg.words) && seg.words.length ? seg.words : null;
    if (!words) {
      // fallback: spread script words by length across the clip
      const ws = seg.text.trim().split(/\s+/);
      const tot = ws.reduce((a, w) => a + Math.max(2, w.length), 0);
      let c = seg.start;
      words = ws.map(w => {
        const d = (seg.end - seg.start) * Math.max(2, w.length) / tot;
        const o = {w, start: c, end: c + d}; c += d; return o;
      });
    }
    words = splitDashTokens(words);
    let cur = [];
    const name = speakerTag(seg.role);
    const flush = () => { if (cur.length) { chunks.push({words: cur, role: seg.role, name, emotion: emo(seg.emotion), start: cur[0].start, end: cur[cur.length - 1].end, slotStart, slotEnd}); cur = []; } };
    // "few—" + "but" counts as one word for the line length, so a dash never forces an early flush
    const textOf = ws => ws.map((x, i) => (i && x.tight ? '' : ' ') + x.w).join('');
    for (const w of words) {
      const text = textOf([...cur, w]);
      // never split inside "Dr. Walter" / "St. Louis": an abbreviation keeps its chunk open
      const afterAbbrev = cur.length && ABBREV.test(cur[cur.length - 1].w);
      if (cur.length && !afterAbbrev && (text.length > 38 || cur.length >= 7)) flush();
      cur.push(w);
      if ((/[.!?…]$/.test(w.w) && !ABBREV.test(w.w)) || (/[,;:—]$/.test(w.w) && cur.length >= 3)) flush();
    }
    flush();
  }
  // hold each chunk a bit after its last word, but never overlap the next one; a pause shorter than 1 s
  // stays covered (no blank subtitle mid-speech), longer pauses get the 0.35 s hold. Everything is then
  // clamped to the chunk's own visual block: the old showEnd could hold a line across the pause/audio CUT
  // after its segment (seg 42's "Who ARE you?!" on seg 43's first frames) and the 0.06 s lead-in could put
  // the next line up before its segment had cut in (seg 49's caption on seg 48's last frames).
  for (let i = 0; i < chunks.length; i++) {
    const c = chunks[i];
    const next = i + 1 < chunks.length ? chunks[i + 1].start : Infinity;
    const hold = next - c.end <= 1 ? next - 0.02 : c.end + 0.35;
    c.showEnd = clamp(Math.max(c.end, Math.min(hold, next - 0.02)), c.slotStart, c.slotEnd);
    c.showStart = clamp(c.start - 0.06, c.slotStart, c.slotEnd);
  }
  return chunks;
}
const subtitleChunks = buildSubtitleChunks(segments);

// Highlight pop: the word being spoken is drawn (1 + POP) times its measured size, easing in and out over
// the word. The layout reserves that growth so a highlighted word never runs into the word beside it.
const POP = 0.08;

// Caption placement. The line sits a fixed clearance above the ground the actors stand on, because the sets
// put their floor line between y 630 (farm) and y 668 (bedroom) and a tall figure's stick feet are drawn
// (foot ellipse) about 5 px either side of it: one fixed bottom margin cannot clear every floor at once. At
// the old flat margin of 62 px the words of the line reached y 677 on a 720 frame, so in the deep sets the
// feet of a tall right-hand figure were drawn across the trailing words (audit: Crowe, segs 49-56, night
// cemetery). SUB_BOTTOM is the lowest the line may sit, SUB_TOP the highest (so a shallow floor can never
// push the words up over the faces), and the line never drops below the ground clearance SUB_CLEAR.
const SUB_BOTTOM = 62, SUB_TOP = 150, SUB_CLEAR = 30;

// `alpha` dims the whole caption with a scene fade-out (see the transition block), so a line is never left
// hanging over a black frame; it is 1 for every ordinary frame. Below a quarter it is gone outright: a ghost
// of grey text on an almost black frame reads worse than no caption at all.
// `groundY` is the screen-space y of the floor the standing actors are on (null when nobody stands).
function drawSubtitle(ctx, t, alpha = 1, groundY = null) {
  const c = subtitleChunks.find(x => t >= x.showStart && t <= x.showEnd);
  if (!c || alpha <= 0.25) return;
  ctx.save();
  ctx.globalAlpha = clamp(alpha, 0, 1);
  const fontSize = 40 * K;
  ctx.font = `800 ${fontSize}px Nunito`;
  ctx.textBaseline = 'middle';
  const space = ctx.measureText(' ').width + 9 * K;  // room for the outline + active-word pop
  const widths = c.words.map(w => ctx.measureText(w.w).width);
  // The active word pops to (1 + POP) about its own centre, so each word also reserves POP/2 * its own width
  // before the gap — without that room the thick outline of a highlighted word swallows the gap to the next
  // word (a highlighted "Bone-Priest—one" used to read "oneof the dark kind?"). A token split off after an em
  // dash stays tight against the dash, so "few—" and "but" still read as one word.
  const adv = widths.map((w, i) => w * (1 + POP / 2) + (c.words[i + 1]?.tight ? 0 : space));
  const total = widths[widths.length - 1] + adv.slice(0, -1).reduce((a, b) => a + b, 0);
  const cy = groundY === null ? H - SUB_BOTTOM * K
                              : clamp(groundY - SUB_CLEAR * K, H - SUB_TOP * K, H - SUB_BOTTOM * K);
  let x = W / 2 - total / 2;

  // speaker label
  const name = c.name || roleLabel(c.role);
  const col = ROLE_COLOR[c.role] || '#FFFFFF';
  ctx.font = `800 ${22 * K}px Nunito`;
  const nw = ctx.measureText(name.toUpperCase()).width + 20 * K;
  ctx.fillStyle = 'rgba(10,10,16,0.78)';
  ctx.beginPath(); ctx.roundRect(W / 2 - total / 2 - 4 * K, cy - fontSize - 22 * K, nw, 28 * K, 7 * K); ctx.fill();
  ctx.fillStyle = col;
  ctx.textAlign = 'left';
  ctx.fillText(name.toUpperCase(), W / 2 - total / 2 + 6 * K, cy - fontSize - 8 * K);

  ctx.font = `800 ${fontSize}px Nunito`;
  ctx.lineJoin = 'round';
  for (let i = 0; i < c.words.length; i++) {
    const w = c.words[i];
    const active = t >= w.start - 0.02 && t <= w.end + 0.05;
    const spoken = t > w.end;
    const pop = active ? 1 + POP * Math.sin(clamp((t - w.start) / Math.max(0.08, w.end - w.start), 0, 1) * Math.PI) : 1;
    ctx.save();
    ctx.translate(x + widths[i] / 2, cy);
    ctx.scale(pop, pop);
    ctx.strokeStyle = 'rgba(8,8,12,0.95)'; ctx.lineWidth = 9 * K;
    ctx.textAlign = 'center';
    ctx.strokeText(w.w, 0, 0);
    ctx.fillStyle = active ? '#FFD84D' : spoken ? '#FFFFFF' : 'rgba(255,255,255,0.82)';
    ctx.fillText(w.w, 0, 0);
    ctx.restore();
    x += adv[i];
  }
  ctx.restore();
}

// ---------- characters ----------
const INK = '#181412';
// Dark moods (night/storm/eerie): non-silhouette figures get a light warm rim so limbs and hands stay readable.
const RIM_COL = '#E9DDC6';
// The firelit oak night gets the fire's own colour on that rim instead of the plain ivory one.
const RIM_FIRE = '#F2B268';
let RIM = null;  // rim colour for the figure being drawn (set per call in drawCharacter)
// Character look. 'a4' = stickman-video-director A4 Cozy Storytelling anchor: white filled round head,
// slim tapered white-filled torso, dark constant-weight stick limbs, small dark rounded hands, short dark feet.
// 'b4' = Survival Thriller white-glove look.
const LOOK = argVal('--look', process.env.BTP_LOOK || 'a4');

// Compact rounded white glove (B4 style lock: "compact rounded white cartoon gloves outlined black,
// simplified fingers and a readable thumb, attached continuously at the wrists"). About 1/5 of head width.
// Local frame: +x runs along the forearm away from the elbow; `side` mirrors the thumb.
function drawHand(ctx, x, y, angle, s, shape = 'relaxed', side = 1) {
  if (shape === 'tucked') return;
  if (LOOK === 'a4') return drawHandA4(ctx, x, y, angle, s, shape, side);
  ctx.save();
  ctx.translate(x, y); ctx.rotate(angle); ctx.scale(s * 0.95, s * 0.95 * side);
  ctx.fillStyle = '#FBF8F1'; ctx.strokeStyle = INK; ctx.lineWidth = 2.2; ctx.lineJoin = 'round'; ctx.lineCap = 'round';
  const blob = (cx, cy, rx, ry, rot = 0) => { ctx.beginPath(); ctx.ellipse(cx, cy, rx, ry, rot, 0, Math.PI * 2); ctx.fill(); ctx.stroke(); };
  if (shape === 'open') {
    // three short rounded finger bumps + thumb, palm drawn over their roots
    for (const a of [-0.55, 0, 0.55]) blob(6 + Math.cos(a) * 7, Math.sin(a) * 7, 2.6, 2.4);
    blob(3.5, -6.2, 2.4, 2.1);
    blob(5.5, 0, 6.2, 5.8);
  } else if (shape === 'point') {
    ctx.beginPath(); ctx.moveTo(8, -2.2); ctx.lineTo(16.5, -2.4);
    ctx.lineWidth = 7.2; ctx.strokeStyle = INK; ctx.stroke();
    ctx.lineWidth = 3.4; ctx.strokeStyle = '#FBF8F1'; ctx.stroke();
    ctx.lineWidth = 2.2; ctx.strokeStyle = INK;
    blob(5.5, 0.6, 5.8, 5.2);
    blob(4, -4.6, 2.4, 1.9, -0.3);
  } else if (shape === 'fist') {
    blob(5.5, 0, 5.6, 5.4);
    blob(4, -4.4, 2.3, 1.8, -0.3);
  } else { // relaxed mitten
    blob(6, 0.4, 6.2, 5.0, 0.1);
    blob(3.8, -4.6, 2.4, 1.9, -0.5);
  }
  ctx.restore();
}

// A4: "hands are small dark rounded shapes". Shape changes stay subtle: a slightly longer oval when open,
// a short finger nub when pointing.
function drawHandA4(ctx, x, y, angle, s, shape, side) {
  ctx.save();
  ctx.translate(x, y); ctx.rotate(angle); ctx.scale(s, s * side);
  ctx.fillStyle = INK;
  ctx.beginPath();
  if (shape === 'open') ctx.ellipse(3.6, 0, 5.4, 4.2, 0, 0, Math.PI * 2);
  else if (shape === 'fist') ctx.arc(3.2, 0, 4.4, 0, Math.PI * 2);
  else ctx.ellipse(3.4, 0.3, 4.6, 3.9, 0.1, 0, Math.PI * 2);
  if (RIM) { // faint separation only: a thick bright ring reads as a hollow circle on a dark coat
    ctx.save(); ctx.globalAlpha = 0.45; ctx.strokeStyle = RIM; ctx.lineWidth = 1.2; ctx.stroke(); ctx.restore();
  }
  ctx.fill();
  if (shape === 'point') { ctx.lineCap = 'round'; ctx.lineWidth = 2.8; ctx.strokeStyle = INK;
    ctx.beginPath(); ctx.moveTo(6, -1.2); ctx.lineTo(12.5, -1.6); ctx.stroke(); }
  ctx.restore();
}

function handShapes(pose, speaking, beatOpen) {
  switch (pose) {
    case 'point': return ['point', 'relaxed'];
    case 'warn': return ['open', 'relaxed'];
    case 'vanish': return ['relaxed', 'relaxed']; // dissolving, not commanding: both hands stay loose
    case 'recoil': case 'cower': case 'shrug': return ['open', 'open'];
    case 'sob': return ['relaxed', 'relaxed'];
    case 'arms-crossed': return ['tucked', 'tucked'];
    case 'hands-on-hips': return ['fist', 'fist'];
    case 'laugh': return ['relaxed', 'open'];
    case 'crouch': return ['relaxed', 'relaxed'];
    default: return [speaking && beatOpen ? 'open' : 'relaxed', 'relaxed'];
  }
}

// Thin warm outline just outside a dark limb (about 1 px per side). Drawn before the dark stroke, so only the
// outside edge shows and the limb keeps its solid dark core.
function limbHalo(ctx, a, b, c) {
  const lw = ctx.lineWidth, ss = ctx.strokeStyle;
  ctx.strokeStyle = RIM; ctx.lineWidth = lw + 2;
  ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.lineTo(c[0], c[1]); ctx.stroke();
  ctx.strokeStyle = ss; ctx.lineWidth = lw;
}
function limb(ctx, a, b, c, halo = true) {
  if (RIM && halo) limbHalo(ctx, a, b, c);
  ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.lineTo(c[0], c[1]); ctx.stroke();
}

// Returns joint layout for a pose. Coordinates relative to feet (0,0), facing +1.
function beatAt(t, beats) {
  let b = 0;
  for (const w of beats || []) {
    const d = t - w;
    if (d > -0.25 && d < 0.6) b = Math.max(b, d < 0 ? 1 - Math.abs(d) / 0.25 : Math.exp(-d / 0.22));
  }
  return b;
}

function poseRig(pose, s, f, t, seed, speaking, rms, inten, beats = null) {
  const legLen = 96 * s, torsoLen = 84 * s, armLen = 74 * s;
  let hipY = -legLen, lean = 0, headTilt = 0, headDrop = 0, bodyBounce = 0, hunch = 0;
  let legs, arms, openF = false, openB = false;
  const breathe = Math.sin(t * 2.4 + seed) * 2.2 * s;
  const beat = speaking ? beatAt(t, beats) : 0;
  const gest = speaking ? (3 + 13 * beat * (0.6 + inten * 0.5)) * s : Math.sin(t * 1.3 + seed) * 1.5 * s;
  const stand = () => [[-12 * s, hipY + legLen * 0.5], [-18 * s, 0], [14 * s, hipY + legLen * 0.5], [20 * s, 0]];

  switch (pose) {
    case 'seated':
      hipY = -58 * s;
      legs = [[30 * f * s, hipY + 4 * s], [32 * f * s, hipY + 58 * s], [18 * f * s, hipY + 8 * s], [18 * f * s, hipY + 60 * s]];
      arms = sh => [[sh[0] + 22 * f * s, sh[1] + 30 * s], [sh[0] + 42 * f * s, sh[1] + 28 * s - gest * 0.9],
                    [sh[0] - 12 * f * s, sh[1] + 34 * s], [sh[0] + 16 * f * s, sh[1] + 46 * s]];
      openF = beat > 0.45;
      break;
    case 'walk': case 'run': {
      const run = pose === 'run';
      const fr = run ? 14 : 7.5, st = (run ? 52 : 28) * s, ph = t * fr + seed;
      hipY = -legLen + Math.abs(Math.sin(ph)) * (run ? 14 : 7) * s - (run ? 8 * s : 0);
      lean = (run ? 30 : 6) * f * s;
      const lift = (run ? 34 : 14) * s;  // runners kick the trailing foot high
      const lf = Math.sin(ph) * st, rf = -lf, lL = Math.max(0, Math.cos(ph)) * lift, lR = Math.max(0, -Math.cos(ph)) * lift;
      const kf = run ? 18 * f * s : 8 * f * s;
      legs = [[lf * 0.55 + kf, hipY + legLen * 0.48 - lL * 0.5], [lf, -lL], [rf * 0.55 + kf, hipY + legLen * 0.48 - lR * 0.5], [rf, -lR]];
      const sw = Math.sin(ph) * (run ? 34 : 20) * s;
      arms = run  // bent elbows pumping opposite to the legs
        ? sh => [[sh[0] - sw * 0.8, sh[1] + 30 * s], [sh[0] - sw * 1.1 + 24 * f * s, sh[1] + 12 * s - Math.abs(sw) * 0.25],
                 [sh[0] + sw * 0.8, sh[1] + 30 * s], [sh[0] + sw * 1.1 + 24 * f * s, sh[1] + 12 * s - Math.abs(sw) * 0.25]]
        : sh => [[sh[0] - sw * 0.6, sh[1] + armLen * 0.45], [sh[0] - sw + 10 * f * s, sh[1] + armLen * 0.78],
                 [sh[0] + sw * 0.6, sh[1] + armLen * 0.45], [sh[0] + sw + 10 * f * s, sh[1] + armLen * 0.78]];
      break;
    }
    case 'point':
      lean = 8 * f * s;
      legs = [[-4 * f * s, hipY + legLen * 0.5], [-24 * f * s, 0], [22 * f * s, hipY + legLen * 0.5], [34 * f * s, 0]];
      arms = sh => [[sh[0] + 44 * f * s, sh[1] + 2 * s], [sh[0] + 86 * f * s, sh[1] - 10 * s + Math.sin(t * 14) * 3 * inten * s],
                    [sh[0] - 18 * f * s, sh[1] + 30 * s], [sh[0] - 6 * f * s, sh[1] + 50 * s]];
      break;
    case 'warn':
      lean = 4 * f * s;
      legs = stand();
      arms = sh => [[sh[0] + 40 * f * s, sh[1] + 4 * s], [sh[0] + 76 * f * s, sh[1] - 16 * s + Math.sin(t * 5) * 4 * s],
                    [sh[0] - 24 * f * s, sh[1] + 26 * s], [sh[0] - 34 * f * s, sh[1] + 54 * s]];
      openF = true;
      break;
    case 'recoil':
      lean = -14 * f * s; headTilt = -0.12 * f;
      legs = [[-20 * f * s, hipY + legLen * 0.5], [-34 * f * s, 0], [10 * f * s, hipY + legLen * 0.52], [16 * f * s, 0]];
      arms = sh => [[sh[0] + 26 * f * s, sh[1] + 10 * s], [sh[0] + 40 * f * s, sh[1] - 22 * s],
                    [sh[0] + 6 * f * s, sh[1] + 24 * s], [sh[0] + 26 * f * s, sh[1] - 8 * s]];
      openF = openB = true;
      break;
    case 'crouch': // grounded, seated on the earth by the fire: the seat rides low over the dirt, both thighs
                   // angle up to knees drawn in front of the hips, and the shins come back down to feet planted
                   // flat on the floor line under them, so the whole figure is weighted onto the ground. The
                   // seat sits at hipY -34 (a real floor sit: well below the parlor chair's -58) instead of
                   // the old -16 pancake, which flattened the actor to half a standing figure in a hovering
                   // Z of knees. The trailing arm props him up behind, where a held cane stands (see drawCharacter).
      hipY = -34 * s; lean = 6 * f * s; headDrop = 2 * s; hunch = 10 * s;
      legs = [[36 * f * s, -54 * s], [22 * f * s, 0],      // front leg: knee drawn up, shin planted forward
              [8 * f * s, -50 * s], [-10 * f * s, 0]];     // back leg: knee drawn up, foot planted behind the hip
      arms = sh => [[sh[0] + 14 * f * s, sh[1] + 28 * s], [sh[0] + 30 * f * s, sh[1] + 52 * s],   // front hand rests on the front knee
                    [sh[0] - 12 * f * s, sh[1] + 28 * s], [sh[0] - 20 * f * s, sh[1] + 62 * s]];  // trailing arm braces behind him
      break;
    case 'cower':
      // Fear folds the body; it does not resize it. The old rig dropped the hips to -50 (from a standing
      // -96), which cut the whole figure to about three quarters height and made Lucy read as child-sized
      // beside Eli and Arthur. Keep the hips near their standing line, bend the knees out from under them
      // and hunch the spine (shoulder down) for the flinch: the head and torso keep their size and the
      // silhouette stays an adult's, not a smaller copy of one.
      hipY = -84 * s; lean = -6 * f * s; headDrop = 8 * s; hunch = 12 * s;
      legs = [[32 * f * s, hipY + legLen * 0.48], [14 * f * s, 0],
              [-12 * f * s, hipY + legLen * 0.44], [-26 * f * s, 0]];
      arms = sh => [[sh[0] + 40 * f * s, sh[1] + 14 * s], [sh[0] + 52 * f * s, sh[1] - 22 * s],
                    [sh[0] - 30 * f * s, sh[1] + 16 * s], [sh[0] - 44 * f * s, sh[1] - 18 * s]];
      openF = openB = true;
      break;
    case 'arms-crossed':
      legs = stand(); headTilt = 0.06 * f;
      arms = sh => [[sh[0] + 26 * f * s, sh[1] + 34 * s], [sh[0] - 10 * f * s, sh[1] + 30 * s],
                    [sh[0] - 22 * f * s, sh[1] + 34 * s], [sh[0] + 14 * f * s, sh[1] + 26 * s]];
      break;
    case 'hands-on-hips':
      legs = [[-18 * s, hipY + legLen * 0.5], [-30 * s, 0], [18 * s, hipY + legLen * 0.5], [30 * s, 0]];
      arms = sh => [[sh[0] + 34 * s, sh[1] + 30 * s], [sh[0] + 14 * s, sh[1] + 70 * s],
                    [sh[0] - 34 * s, sh[1] + 30 * s], [sh[0] - 14 * s, sh[1] + 70 * s]];
      break;
    case 'lean-in':
      lean = 16 * f * s; headTilt = 0.1 * f;
      legs = stand();
      // both arms stay in front of the body: the trailing one hangs down and slightly forward with the lean
      // instead of folding back behind the torso. Every forward offset carries `f`, so on an actor turned
      // to the left the hands still reach out over the listener rather than out of the actor's back.
      arms = sh => [[sh[0] + 14 * f * s, sh[1] + 30 * s], [sh[0] + 4 * f * s, sh[1] + 52 * s],
                    [sh[0] + 6 * f * s, sh[1] + 32 * s], [sh[0] + 2 * f * s, sh[1] + 60 * s]];
      break;
    case 'laugh':
      bodyBounce = Math.abs(Math.sin(t * 11 + seed)) * 6 * s * (0.5 + inten); headTilt = -0.16 * f;
      legs = stand();
      arms = sh => [[sh[0] + 26 * f * s, sh[1] + 30 * s], [sh[0] + 16 * f * s, sh[1] + 58 * s],
                    [sh[0] - 24 * f * s, sh[1] + 22 * s], [sh[0] - 34 * f * s, sh[1] - 4 * s + Math.sin(t * 11) * 6 * s]];
      openB = true;
      break;
    case 'sob':
      lean = 6 * f * s; headDrop = 12 * s; headTilt = 0.22 * f;
      bodyBounce = Math.sin(t * 15 + seed) * 2.5 * s * inten;
      legs = stand();
      arms = sh => [[sh[0] + 34 * f * s, sh[1] + 16 * s], [sh[0] + 36 * f * s, sh[1] - 30 * s],
                    [sh[0] - 6 * f * s, sh[1] + 34 * s], [sh[0] + 14 * f * s, sh[1] + 22 * s]];
      break;
    case 'shrug':
      legs = stand(); headTilt = 0.08 * f;
      arms = sh => [[sh[0] + 30 * f * s, sh[1] + 22 * s], [sh[0] + 48 * f * s, sh[1] - 4 * s],
                    [sh[0] - 30 * f * s, sh[1] + 22 * s], [sh[0] - 48 * f * s, sh[1] - 4 * s]];
      openF = openB = true;
      break;
    case 'vanish':
      // A vanishing figure lets its arms fall to its sides and drift with the fade. The rig used to hold one
      // arm straight out at shoulder height, which reads as an accusation mid-dissolve (a point without the
      // finger) instead of the quiet exit the pose is written for.
      legs = stand();
      arms = sh => {
        const drift = Math.sin(t * 1.1 + seed * 1.7) * 3 * s;
        const fall = Math.sin(t * 0.8 + seed * 2.3) * 2 * s;
        return [[sh[0] + 15 * f * s + fall, sh[1] + 28 * s], [sh[0] + 17 * f * s + drift, sh[1] + 58 * s + fall],
                [sh[0] - 14 * f * s - fall, sh[1] + 28 * s], [sh[0] - 16 * f * s - drift, sh[1] + 58 * s - fall]];
      };
      break;
    default: // idle / talk
      legs = stand();
      if (speaking || pose === 'talk') {
        arms = sh => [[sh[0] + 26 * f * s, sh[1] + 30 * s - gest * 0.3], [sh[0] + (44 + gest * 0.6) * f * s, sh[1] + 34 * s - gest * 1.3],
                      [sh[0] - 18 * f * s, sh[1] + 30 * s], [sh[0] - 22 * f * s, sh[1] + 60 * s]];
        openF = beat > 0.45;
      } else {
        arms = sh => [[sh[0] + 18 * f * s, sh[1] + 30 * s], [sh[0] + 22 * f * s, sh[1] + 60 * s + gest * 0.3],
                      [sh[0] - 16 * f * s, sh[1] + 30 * s], [sh[0] - 20 * f * s, sh[1] + 60 * s - gest * 0.3]];
      }
  }
  hipY -= bodyBounce;
  const shoulder = [lean, hipY - torsoLen + hunch + breathe];
  return {hipY, shoulder, legs, arms: arms(shoulder), headTilt, headDrop, openF, openB};
}

// ---------- parametric face ----------
// tilt: + worried (inner brows up), - angry (inner brows down); raise: brow height; eye: openness;
// squint: happy closed-arc eyes; smile: -1 frown .. +1 grin; wide: mouth width; asym: smirk/one brow.
const FACE_NEUTRAL = {tilt: 0, raise: 0, eye: 1, squint: 0, smile: 0, wide: 0, asym: 0, tears: 0, sweat: 0, flush: 0, lid: 0};
const FACE = {
  neutral: {},
  warm: {raise: 0.1, squint: 0.45, smile: 0.5},
  happy: {raise: 0.35, squint: 0.95, smile: 1, wide: 0.35},
  excited: {raise: 0.9, eye: 1.35, smile: 0.9, wide: 0.45},
  curious: {raise: 0.4, asym: 0.9, eye: 1.12, smile: 0.08},
  amused: {raise: 0.15, squint: 0.75, smile: 0.8, asym: 0.35},
  smirk: {eye: 0.85, lid: 0.55, asym: 1, smile: 0.45, raise: -0.1},
  fearful: {tilt: 0.85, raise: 0.55, eye: 1.35, smile: -0.55, sweat: 0.8},
  terrified: {tilt: 1, raise: 0.95, eye: 1.55, smile: -0.85, wide: 0.5, sweat: 1},
  angry: {tilt: -1, raise: -0.35, eye: 0.82, smile: -0.7, wide: 0.2, flush: 1},
  sad: {tilt: 0.9, raise: 0.15, eye: 0.8, lid: 0.45, smile: -0.75},
  crying: {tilt: 1, raise: 0.25, eye: 0.62, lid: 0.6, smile: -1, tears: 1},
  surprised: {raise: 1, eye: 1.55, smile: 0},
  grave: {tilt: 0.3, raise: -0.25, eye: 0.88, lid: 0.25, smile: -0.3},
};
function faceTarget(emotion, inten) {
  const e = FACE[emotion] || {};
  const k = 0.45 + 0.55 * clamp(inten ?? 0.6, 0, 1);
  const out = {};
  for (const key of Object.keys(FACE_NEUTRAL)) {
    const v = e[key] ?? FACE_NEUTRAL[key];
    out[key] = FACE_NEUTRAL[key] + (v - FACE_NEUTRAL[key]) * k;
  }
  return out;
}

function drawFace(ctx, role, P, speaking, mouthOpen, f, s, t, seed, headR, gaze = [0, 0]) {
  const gx = gaze[0], gy = gaze[1];
  const fx = (9 * f + gx * 5) * s;            // features turn toward where they look
  const eyeY = (-4 + gy * 2.5) * s;
  const eyeL = fx - 10 * s, eyeR = fx + 10 * s;
  const px = gx * 2.2 * s, py = gy * 1.6 * s;  // pupil shift inside the eye
  // nervous characters blink more
  const period = P.sweat > 0.3 ? 2.2 : 4.2;
  const phase = (t + hash(seed) * period) % period;
  const blink = phase > period - 0.13;
  ctx.fillStyle = INK; ctx.strokeStyle = INK; ctx.lineCap = 'round'; ctx.lineJoin = 'round';

  if (P.flush > 0.05) {
    const g = ctx.createRadialGradient(fx, 6 * s, 2, fx, 6 * s, headR);
    g.addColorStop(0, `rgba(230,60,50,${0.42 * P.flush})`); g.addColorStop(1, 'rgba(230,60,50,0)');
    ctx.fillStyle = g; ctx.beginPath(); ctx.arc(0, 0, headR - 2, 0, Math.PI * 2); ctx.fill(); ctx.fillStyle = INK;
  }
  // eyes
  ctx.lineWidth = 2.8 * s;
  for (const [ex, side] of [[eyeL, -1], [eyeR, 1]]) {
    if (blink) { ctx.beginPath(); ctx.moveTo(ex - 4.5 * s, eyeY); ctx.lineTo(ex + 4.5 * s, eyeY); ctx.stroke(); continue; }
    if (P.squint > 0.55) {
      ctx.beginPath(); ctx.arc(ex, eyeY + 2 * s, 4.8 * s, Math.PI * 1.08, Math.PI * 1.92); ctx.stroke(); continue;
    }
    const open = P.eye * (1 - P.squint * 0.5) * (side === 1 ? 1 + P.asym * 0.12 : 1 - P.asym * 0.08);
    const h = Math.max(1.2, 6.3 * open) * s, w = 3.9 * s * (0.9 + 0.1 * open);
    ctx.beginPath(); ctx.ellipse(ex + px, eyeY + py, w, h, 0, 0, Math.PI * 2); ctx.fill();
    if (open > 1.1) {
      ctx.fillStyle = '#FFFFFF';
      ctx.beginPath(); ctx.arc(ex + px + 1.3 * s, eyeY + py - h * 0.4, 1.4 * s, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = INK;
    }
    const lid = P.lid + (P.sweat > 0.5 ? 0 : 0);
    if (lid > 0.1) { // heavy upper lid: flat line across the top of the eye
      const ly = eyeY + py - h + h * 2 * lid * 0.55;
      ctx.beginPath(); ctx.moveTo(ex + px - w - 1.5 * s, ly - side * 0.6 * s * (P.tilt > 0 ? 1 : -1));
      ctx.lineTo(ex + px + w + 1.5 * s, ly + side * 0.6 * s * (P.tilt > 0 ? 1 : -1)); ctx.stroke();
      ctx.save(); ctx.fillStyle = '#FAF7F0';
      ctx.fillRect(ex + px - w - 1, eyeY + py - h - 2, w * 2 + 2, Math.max(0, ly - (eyeY + py - h) - 1.4 * s)); ctx.restore();
    }
  }
  if (role === 'ben') {
    ctx.lineWidth = 2.2 * s;
    for (const ex of [eyeL, eyeR]) { ctx.beginPath(); ctx.arc(ex, eyeY, 8.5 * s, 0, Math.PI * 2); ctx.stroke(); }
    ctx.beginPath(); ctx.moveTo(eyeL + 8.5 * s, eyeY); ctx.lineTo(eyeR - 8.5 * s, eyeY); ctx.stroke();
  }
  if (role === 'doctor') { // round spectacles with a bridge
    ctx.lineWidth = 1.8 * s;
    for (const ex of [eyeL, eyeR]) { ctx.beginPath(); ctx.arc(ex, eyeY, 7.2 * s, 0, Math.PI * 2); ctx.stroke(); }
    ctx.beginPath(); ctx.moveTo(eyeL + 7.2 * s, eyeY); ctx.lineTo(eyeR - 7.2 * s, eyeY); ctx.stroke();
  }
  // brows: inner end moves with tilt, whole brow with raise; asym lifts the far brow
  ctx.lineWidth = 2.9 * s;
  const by = eyeY - 12.5 * s;
  for (const [ex, side] of [[eyeL, -1], [eyeR, 1]]) {
    const lift = (P.raise * 5 + (side === 1 ? P.asym * 4.5 : -P.asym * 0.5)) * s;
    const inner = by - lift - P.tilt * 4.2 * s, outer = by - lift + P.tilt * 2.2 * s;
    const ix = ex - side * 5.5 * s, ox = ex + side * 6.5 * s;
    ctx.beginPath(); ctx.moveTo(ix, inner);
    ctx.quadraticCurveTo(ex, Math.min(inner, outer) - (1 + Math.max(0, P.raise)) * 1.6 * s, ox, outer); ctx.stroke();
  }
  // mustache
  const mouthY = (role === 'thomas' ? 21 : 15) * s;
  if (role === 'thomas') { // compact mustache sits well above the mouth; tips curl up with his smile
    const my = 9 * s, curl = clamp(P.smile, -0.4, 1) * 4 * s;
    ctx.fillStyle = '#C9C9CE'; ctx.lineWidth = 2.2 * s;
    ctx.beginPath(); ctx.moveTo(fx - 15 * s, my + 2 * s - curl);
    ctx.quadraticCurveTo(fx - 7 * s, my - 4 * s, fx, my - 1.5 * s);
    ctx.quadraticCurveTo(fx + 7 * s, my - 4 * s, fx + 15 * s, my + 2 * s - curl);
    ctx.quadraticCurveTo(fx + 7 * s, my + 4 * s, fx, my + 2.5 * s);
    ctx.quadraticCurveTo(fx - 7 * s, my + 4 * s, fx - 15 * s, my + 2 * s - curl);
    ctx.fill(); ctx.stroke(); ctx.fillStyle = INK;
  }
  // mouth
  ctx.lineWidth = 2.6 * s;
  const mw = (6.5 + P.wide * 4 + Math.max(0, P.smile) * 2) * s;
  const lc = mouthY + (P.smile < 0 ? -P.smile * 2 : 0) * s;              // corners
  const rc = lc - P.asym * 3.5 * s;
  if (mouthOpen > 0.1) {
    const h = (2.2 + mouthOpen * 6.5 + Math.max(0, P.eye - 1.2) * 4) * s;
    ctx.fillStyle = '#381B1E';
    ctx.beginPath();
    if (P.smile > 0.35) {          // D-shape grin
      ctx.moveTo(fx - mw, lc - 1.5 * s); ctx.lineTo(fx + mw, rc - 1.5 * s);
      ctx.quadraticCurveTo(fx, mouthY + h * 1.5, fx - mw, lc - 1.5 * s);
    } else if (P.tilt < -0.4) {    // angry: squared shout with teeth
      ctx.roundRect(fx - mw, mouthY - h * 0.45, mw * 2, h * 0.95, 2 * s);
    } else if (P.smile < -0.35) {  // upset: open frown
      ctx.moveTo(fx - mw * 0.9, mouthY + h * 0.4);
      ctx.quadraticCurveTo(fx, mouthY - h * 1.1, fx + mw * 0.9, mouthY + h * 0.4);
      ctx.quadraticCurveTo(fx, mouthY + h * 0.7, fx - mw * 0.9, mouthY + h * 0.4);
    } else {
      ctx.ellipse(fx, mouthY, mw * 0.85, h, 0, 0, Math.PI * 2);
    }
    ctx.fill(); ctx.stroke();
    if (P.tilt < -0.4) { ctx.fillStyle = '#FFFFFF'; ctx.fillRect(fx - mw + 2, mouthY - h * 0.45 + 1, mw * 2 - 4, 2.2 * s); }
  } else if (P.raise > 0.75 && Math.abs(P.smile) < 0.2) { // stunned little "o"
    ctx.beginPath(); ctx.ellipse(fx, mouthY, 3.4 * s, 4.4 * s, 0, 0, Math.PI * 2); ctx.stroke();
  } else {
    // Crowe's mouth lives in the narrow gap between moustache and beard, so its baseline is amplified:
    // it sits level or turns down on neutral / grave / angry lines and only lifts into a real smile
    // (the script's "chilling smile") when his expression actually calls for one.
    const bow = role === 'crowe' ? clamp(P.smile * 1.35, -1, 1) : P.smile;
    ctx.beginPath(); ctx.moveTo(fx - mw, lc);
    ctx.quadraticCurveTo(fx, mouthY + bow * 8 * s, fx + mw, rc); ctx.stroke();
  }
  // tears
  if (P.tears > 0.3) {
    ctx.fillStyle = `rgba(120,190,255,${0.5 + 0.4 * P.tears})`;
    for (const [ex, ph] of [[eyeL, 0], [eyeR, 0.5]]) {
      const life = (t * 0.9 + ph + seed) % 1, ty = eyeY + 6 * s + life * 26 * s;
      ctx.beginPath(); ctx.moveTo(ex, ty - 4 * s); ctx.quadraticCurveTo(ex + 3.2 * s, ty + 2 * s, ex, ty + 3 * s);
      ctx.quadraticCurveTo(ex - 3.2 * s, ty + 2 * s, ex, ty - 4 * s); ctx.fill();
    }
    ctx.strokeStyle = 'rgba(120,190,255,0.55)'; ctx.lineWidth = 2 * s;
    for (const ex of [eyeL, eyeR]) { ctx.beginPath(); ctx.moveTo(ex, eyeY + 5 * s); ctx.lineTo(ex - 1 * s, eyeY + 18 * s); ctx.stroke(); }
  }
  if (P.sweat > 0.45) {
    const sx = -f * (headR - 6 * s), sy = -headR * 0.35 + ((t * 0.6 + seed) % 1) * 10 * s;
    ctx.fillStyle = 'rgba(150,205,255,0.95)'; ctx.strokeStyle = INK; ctx.lineWidth = 1.6 * s;
    ctx.beginPath(); ctx.moveTo(sx, sy - 7 * s); ctx.quadraticCurveTo(sx + 5 * s, sy + 3 * s, sx, sy + 5 * s);
    ctx.quadraticCurveTo(sx - 5 * s, sy + 3 * s, sx, sy - 7 * s); ctx.fill(); ctx.stroke();
  }
}

function drawHair(ctx, role, f, s, headR, P = null, silhouette = false) {
  ctx.strokeStyle = INK;
  if (silhouette) {
    // A staged silhouette is a spirit shadow, not the role's own drawing: a plain crown, and no beard, hat or
    // cane. Borrowing the stranger's head made Aunt Rose's ghost wear his wide brim, white beard and walking
    // cane, so the dead aunt read on screen as a man.
    hairMass(ctx, 'short', f, s, headR, INK);
    return;
  }
  if (role === 'eli' || role === 'youngman') {
    ctx.fillStyle = role === 'eli' ? '#7A4E2D' : '#4E3724'; ctx.lineWidth = 3.2 * s;
    ctx.beginPath(); ctx.moveTo(-22 * f * s, -headR + 5 * s);
    ctx.quadraticCurveTo(-4 * f * s, -headR - 14 * s, 24 * f * s, -headR + 4 * s);
    ctx.quadraticCurveTo(6 * f * s, -headR + 12 * s, -22 * f * s, -headR + 5 * s); ctx.fill(); ctx.stroke();
  } else if (role === 'clara') {
    ctx.fillStyle = '#3B261C'; ctx.lineWidth = 3 * s;
    ctx.beginPath(); ctx.arc(0, -4 * s, headR * 1.02, Math.PI * 1.02, Math.PI * 1.98); ctx.fill(); ctx.stroke();
  } else if (role === 'thomas') {
    ctx.fillStyle = '#D6D4D0'; ctx.lineWidth = 2.8 * s;
    for (const side of [-1, 1]) { ctx.beginPath(); ctx.ellipse(side * (headR - 2 * s), -4 * s, 9 * s, 13 * s, side * 0.25, 0, Math.PI * 2); ctx.fill(); ctx.stroke(); }
  } else if (role === 'stranger' || role === 'elder') {
    ctx.fillStyle = '#E8E6E0'; ctx.lineWidth = 2.6 * s;
    ctx.beginPath(); ctx.moveTo(-headR * 0.78, headR * 0.45); ctx.quadraticCurveTo(-headR * 0.5, headR * 1.15, f * 4 * s, headR * 1.55);
    ctx.quadraticCurveTo(headR * 0.5, headR * 1.15, headR * 0.78, headR * 0.45);
    ctx.quadraticCurveTo(0, headR * 0.82, -headR * 0.78, headR * 0.45); ctx.fill(); ctx.stroke();
  } else if (role === 'crowe') {
    // the wide brim rides high on the crown: at its old height its lower edge sat on the brow line and buried
    // his eyes and brows, leaving the face an unreadable smudge
    ctx.fillStyle = '#2A252C'; ctx.lineWidth = 3.2 * s;
    ctx.beginPath(); ctx.ellipse(0, -headR - 2 * s, headR * 1.38, 9 * s, -0.06 * f, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(-headR * 0.72, -headR + 4 * s); ctx.lineTo(-headR * 0.52, -headR - 26 * s);
    ctx.lineTo(headR * 0.55, -headR - 22 * s); ctx.lineTo(headR * 0.72, -headR + 4 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
    // wild beard: a ragged mass from the jaw to well past the chin plus a moustache band over the upper
    // lip, with the mouth left its own gap between the two (drawFace runs after drawHair, so a smile really
    // does part this beard, as the script's "a faint, chilling smile parted that wild beard" describes).
    // Its inner edge stays low and shallow under the mouth: the old edge swept all the way up to the
    // cheekbones, and the pale wedge it left under the lip curved up at both ends, so it read as a
    // permanent grin laid over every grave line.
    ctx.fillStyle = '#4E4752'; ctx.lineWidth = 2.8 * s;
    ctx.beginPath();
    ctx.moveTo(-headR * 0.94, headR * 0.1);
    ctx.quadraticCurveTo(-headR * 1.06, headR * 0.72, -headR * 0.44, headR * 1.16);
    ctx.quadraticCurveTo(-headR * 0.3, headR * 1.5, -headR * 0.02, headR * 1.6);
    ctx.quadraticCurveTo(headR * 0.28, headR * 1.5, headR * 0.42, headR * 1.18);
    ctx.quadraticCurveTo(headR * 1.04, headR * 0.72, headR * 0.94, headR * 0.1);
    ctx.quadraticCurveTo(headR * 0.8, headR * 0.76, 0, headR * 1.02);
    ctx.quadraticCurveTo(-headR * 0.8, headR * 0.76, -headR * 0.94, headR * 0.1);
    ctx.closePath(); ctx.fill(); ctx.stroke();
    // moustache: its lower edge is the line the eye reads as his mouth line, and it tracks his mood. Flat at
    // rest, tips lifted for a real smile (smirk / amused / happy), tips drooping for grave / angry / sad. The
    // old fixed shape hung its middle below its tips -- a permanent U -- so his face wore the same cheerful
    // smile on his kindest and his most chilling lines alike and the "chilling smile" beat had nowhere to go.
    const curl = clamp(2.2 * (P ? P.smile : 0), -1, 1);
    // a frown sits the whole band a little higher, so it never crowds the mouth curve underneath it
    const botMid = headR * (0.3 + 0.05 * curl);
    const tipY = botMid - headR * 0.14 * curl, topMid = botMid - headR * 0.15;
    ctx.beginPath();
    ctx.moveTo(-headR * 0.46, tipY);
    ctx.quadraticCurveTo(-headR * 0.26, (tipY + topMid) / 2 - headR * 0.02, 0, topMid);
    ctx.quadraticCurveTo(headR * 0.26, (tipY + topMid) / 2 - headR * 0.02, headR * 0.46, tipY);
    ctx.quadraticCurveTo(headR * 0.26, (botMid + tipY) / 2, 0, botMid);
    ctx.quadraticCurveTo(-headR * 0.26, (botMid + tipY) / 2, -headR * 0.46, tipY);
    ctx.closePath(); ctx.fill(); ctx.stroke();
  } else if (role === 'deputy') {
    ctx.fillStyle = '#7E6547'; ctx.lineWidth = 3.0 * s;
    ctx.beginPath(); ctx.ellipse(0, -headR + 5 * s, headR * 1.35, 9 * s, 0, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(-headR * 0.65, -headR + 4 * s); ctx.lineTo(-headR * 0.35, -headR - 22 * s);
    ctx.lineTo(0, -headR - 17 * s); ctx.lineTo(headR * 0.35, -headR - 22 * s); ctx.lineTo(headR * 0.65, -headR + 4 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
  } else if (role === 'jack') {
    ctx.fillStyle = '#3B2D23'; ctx.lineWidth = 2.8 * s;
    ctx.beginPath(); ctx.arc(0, -4 * s, headR * 0.96, Math.PI * 1.08, Math.PI * 1.92);
    ctx.quadraticCurveTo(0, -headR + 12 * s, -headR * 0.9, -10 * s); ctx.fill(); ctx.stroke();
  } else if (role === 'caleb') { // flat cap: crown plus a flat brim pointing forward
    ctx.fillStyle = '#6E4B2E'; ctx.lineWidth = 3 * s;
    ctx.beginPath(); ctx.roundRect(-headR * 0.86, -headR - 9 * s, headR * 1.72, 17 * s, 7 * s); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.ellipse(f * headR * 0.42, -headR + 5 * s, headR * 0.9, 4.6 * s, 0, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  } else if (role === 'amos') { // full dark beard under the mouth
    ctx.fillStyle = '#4A3425'; ctx.lineWidth = 2.6 * s;
    ctx.beginPath(); ctx.moveTo(-headR * 0.7, headR * 0.42);
    ctx.quadraticCurveTo(-headR * 0.66, headR * 0.92, 0, headR * 0.94);
    ctx.quadraticCurveTo(headR * 0.66, headR * 0.92, headR * 0.7, headR * 0.42);
    ctx.quadraticCurveTo(0, headR * 0.6, -headR * 0.7, headR * 0.42); ctx.fill(); ctx.stroke();
  } else if (role === 'pike') { // wide-brim conjurer's hat with a red band
    ctx.fillStyle = '#2F2838'; ctx.lineWidth = 3 * s;
    ctx.beginPath(); ctx.ellipse(0, -headR + 3 * s, headR * 1.52, 8 * s, 0, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.roundRect(-headR * 0.62, -headR - 24 * s, headR * 1.24, 28 * s, 4 * s); ctx.fill(); ctx.stroke();
    ctx.fillStyle = '#B5473A'; ctx.fillRect(-headR * 0.62, -headR - 4 * s, headR * 1.24, 6 * s);
  } else if (role === 'lizzie') { // nine-year-old niece: brown bob with a ribboned braid down each side
    hairMass(ctx, 'bob', f, s, headR, '#6E4527');
    for (const d of [-1, 1]) {
      ctx.lineCap = 'round';
      for (const [col, lw] of [[INK, 7.4 * s], ['#6E4527', 4.4 * s]]) {
        ctx.strokeStyle = col; ctx.lineWidth = lw;
        ctx.beginPath(); ctx.moveTo(d * headR * 1.0, -headR * 0.3);
        ctx.quadraticCurveTo(d * headR * 1.32, headR * 0.5, d * headR * 0.92, headR * 1.15); ctx.stroke();
      }
      ctx.fillStyle = '#E4577A'; ctx.strokeStyle = INK; ctx.lineWidth = 1.8 * s;
      ctx.beginPath(); ctx.ellipse(d * headR * 0.98, headR * 1.2, 4.4 * s, 3.2 * s, 0, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    }
    ctx.strokeStyle = INK;
  } else if (role === 'ma') { // farm mother: dark hair swept back into a high knot
    hairMass(ctx, 'bun', f, s, headR, '#3E2A1C');
  } else if (role === 'ruth') { // young aunt: long auburn hair falling past her jaw
    hairMass(ctx, 'long', f, s, headR, '#8A4B22');
  } else if (role === 'nell') { // middle aunt: a checked kerchief over her hair, knotted at the side
    hairMass(ctx, 'short', f, s, headR, '#5A4433');
    drawKerchiefHat(ctx, f, s, headR, '#B8544B');
  } else if (role === 'aunt') { // matriarch: silver hair in a pinned updo
    hairMass(ctx, 'bun', f, s, headR, '#BFBCB4');
  } else if (role === 'henry') { // patriarch: charcoal flat cap over grey hair, and a thick moustache
    hairMass(ctx, 'short', f, s, headR, '#8A8378');
    ctx.fillStyle = '#3E3A33'; ctx.strokeStyle = INK; ctx.lineWidth = 3 * s;
    ctx.beginPath(); ctx.roundRect(-headR * 0.9, -headR - 11 * s, headR * 1.8, 18 * s, 8 * s); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.ellipse(f * headR * 0.45, -headR + 6 * s, headR * 0.95, 4.8 * s, 0, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    drawMoustache(ctx, 7 * s, s, '#9A9488');
  } else if (role === 'arthur') { // Eli's father: short cropped grey-streaked hair and a thick moustache
    hairMass(ctx, 'short', f, s, headR, '#6E675C');
    drawMoustache(ctx, 8 * s, s, '#8A8378');
  } else if (role === 'lucy') { // the bride: long dark hair gathered at the nape, tied with a ribbon
    hairMass(ctx, 'long', f, s, headR, '#3B261C');
    ctx.fillStyle = '#B8475C'; ctx.strokeStyle = INK; ctx.lineWidth = 1.8 * s;
    ctx.beginPath(); ctx.ellipse(-f * headR * 0.86, headR * 0.5, 6 * s, 4.2 * s, -0.5 * f, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.ellipse(-f * headR * 0.54, headR * 0.44, 5 * s, 3.4 * s, 0.4 * f, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  } else if (role === 'hexdoctor') { // travelling hex-doctor: tall banded hat and a forked dark beard
    ctx.fillStyle = '#2A2436'; ctx.strokeStyle = INK; ctx.lineWidth = 3 * s;
    ctx.beginPath(); ctx.ellipse(0, -headR + 4 * s, headR * 1.5, 8 * s, 0, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(-headR * 0.6, -headR + 2 * s); ctx.lineTo(-headR * 0.34, -headR - 34 * s);
    ctx.lineTo(headR * 0.34, -headR - 34 * s); ctx.lineTo(headR * 0.6, -headR + 2 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
    ctx.fillStyle = '#7FE3C0'; ctx.fillRect(-headR * 0.56, -headR - 6 * s, headR * 1.12, 5 * s);
    // forked beard: it starts below the mouth line, so the smile the hex-doctor talks through stays visible
    ctx.fillStyle = '#3A3040'; ctx.strokeStyle = INK; ctx.lineWidth = 2.6 * s;
    ctx.beginPath(); ctx.moveTo(-headR * 0.62, headR * 0.52);
    ctx.quadraticCurveTo(-headR * 0.5, headR * 1.12, -headR * 0.12, headR * 1.3);
    ctx.lineTo(-headR * 0.18, headR * 1.72); ctx.lineTo(0, headR * 1.4);
    ctx.lineTo(headR * 0.18, headR * 1.72); ctx.lineTo(headR * 0.12, headR * 1.3);
    ctx.quadraticCurveTo(headR * 0.5, headR * 1.12, headR * 0.62, headR * 0.52);
    ctx.quadraticCurveTo(0, headR * 0.84, -headR * 0.62, headR * 0.52); ctx.fill(); ctx.stroke();
  } else { // no bespoke look in this file: the kit look this episode assigned this role
    const k = kitLook(role);
    hairMass(ctx, k.hair, f, s, headR, k.col);
    if (k.hat === 'round') drawRoundHat(ctx, f, s, headR, k.col);
    else if (k.hat === 'brim') drawBrimHat(ctx, f, s, headR, k.col);
    else if (k.hat === 'kerchief') drawKerchiefHat(ctx, f, s, headR, k.col);
  }
}

// ---------- shared hair and hat pieces (per-role looks above, fallback kit above) ----------
// The hairline is kept above the brow line: drawFace runs after drawHair, so a fringe that dropped over the
// brows would be painted with dark brows on dark hair and read as a smudge.
function hairMass(ctx, style, f, s, headR, col) {
  ctx.fillStyle = col; ctx.strokeStyle = INK; ctx.lineWidth = 2.9 * s;
  if (style === 'buzz') {  // cropped close to the skull: a thin band over the crown only
    ctx.beginPath(); ctx.arc(0, -1 * s, headR * 0.99, Math.PI * 1.14, Math.PI * 1.86); ctx.fill(); ctx.stroke();
    return;
  }
  if (style === 'bun') {   // swept back into a knot pinned high on the back of the crown
    ctx.beginPath(); ctx.arc(0, -5 * s, headR * 1.0, Math.PI * 1.1, Math.PI * 1.9); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.arc(-f * headR * 0.7, -headR * 0.78, headR * 0.42, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    return;
  }
  // bob / short / long: a cap of hair from the crown down to the hairline
  const hl = -headR * 0.82;
  ctx.beginPath();
  ctx.moveTo(-headR * 1.02, hl);
  ctx.quadraticCurveTo(-headR * 0.72, -headR * 1.26, 0, -headR * 1.26);
  ctx.quadraticCurveTo(headR * 0.72, -headR * 1.26, headR * 1.02, hl);
  ctx.quadraticCurveTo(headR * 0.5, hl + headR * 0.16, 0, hl + headR * 0.18);
  ctx.quadraticCurveTo(-headR * 0.5, hl + headR * 0.16, -headR * 1.02, hl);
  ctx.closePath(); ctx.fill(); ctx.stroke();
  if (style === 'long') {  // side masses falling past the jaw, kept clear of the eyes and the mouth
    for (const d of [-1, 1]) {
      ctx.beginPath();
      ctx.moveTo(d * headR * 1.0, -headR * 0.4);
      ctx.quadraticCurveTo(d * headR * 1.36, headR * 0.6, d * headR * 0.92, headR * 1.7);
      ctx.quadraticCurveTo(d * headR * 0.9, headR * 0.6, d * headR * 0.88, -headR * 0.2);
      ctx.closePath(); ctx.fill(); ctx.stroke();
    }
  }
}
function drawRoundHat(ctx, f, s, headR, col) {  // rounded crown with a short all-round brim
  ctx.fillStyle = col; ctx.strokeStyle = INK; ctx.lineWidth = 3 * s;
  ctx.beginPath(); ctx.ellipse(0, -headR + 4 * s, headR * 1.22, 6.5 * s, 0, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  ctx.beginPath(); ctx.arc(0, -headR + 3 * s, headR * 0.78, Math.PI, 0); ctx.closePath(); ctx.fill(); ctx.stroke();
}
function drawBrimHat(ctx, f, s, headR, col) {   // wide brim + low crown with a band
  ctx.fillStyle = col; ctx.strokeStyle = INK; ctx.lineWidth = 3 * s;
  ctx.beginPath(); ctx.ellipse(0, -headR + 5 * s, headR * 1.45, 7 * s, 0, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  ctx.beginPath(); ctx.roundRect(-headR * 0.6, -headR - 20 * s, headR * 1.2, 25 * s, 5 * s); ctx.fill(); ctx.stroke();
  ctx.fillStyle = '#B5473A'; ctx.fillRect(-headR * 0.6, -headR - 3 * s, headR * 1.2, 5 * s);
}
function drawKerchiefHat(ctx, f, s, headR, col) {  // scarf over the crown, knotted at the side of the jaw
  ctx.fillStyle = col; ctx.strokeStyle = INK; ctx.lineWidth = 3 * s;
  ctx.beginPath();
  ctx.moveTo(-headR * 1.02, 0);
  ctx.quadraticCurveTo(-headR * 1.1, -headR * 1.24, 0, -headR * 1.3);
  ctx.quadraticCurveTo(headR * 1.1, -headR * 1.24, headR * 1.02, 0);
  ctx.quadraticCurveTo(headR * 0.6, -headR * 0.66, 0, -headR * 0.56);
  ctx.quadraticCurveTo(-headR * 0.6, -headR * 0.66, -headR * 1.02, 0);
  ctx.closePath(); ctx.fill(); ctx.stroke();
  ctx.beginPath(); ctx.arc(-f * headR * 0.98, headR * 0.32, headR * 0.2, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  ctx.beginPath(); ctx.moveTo(-f * headR * 0.98, headR * 0.45);
  ctx.quadraticCurveTo(-f * headR * 1.16, headR * 0.9, -f * headR * 0.96, headR * 1.1); ctx.stroke();
}
function drawMoustache(ctx, y, s, col) {  // thick moustache sitting above the mouth line
  ctx.fillStyle = col; ctx.strokeStyle = INK; ctx.lineWidth = 2.2 * s;
  ctx.beginPath(); ctx.moveTo(-15 * s, y + 3 * s);
  ctx.quadraticCurveTo(-7 * s, y - 3 * s, 0, y - 0.5 * s);
  ctx.quadraticCurveTo(7 * s, y - 3 * s, 15 * s, y + 3 * s);
  ctx.quadraticCurveTo(7 * s, y + 4.5 * s, 0, y + 3 * s);
  ctx.quadraticCurveTo(-7 * s, y + 4.5 * s, -15 * s, y + 3 * s);
  ctx.closePath(); ctx.fill(); ctx.stroke();
}

// A dress/skirt silhouette from the waist to below the hips. At a wide-shot size the face is far too small to
// carry a character, so the women read as women from the shape of the figure alone -- and every woman in the
// episode wears a different colour, so the three farm-women can no longer be mistaken for clones.
function drawSkirt(ctx, sh, hipY, s, col, hem) {
  const waist = sh[1] + (hipY - sh[1]) * 0.6;
  ctx.fillStyle = col; ctx.strokeStyle = INK; ctx.lineWidth = 2.4 * s;
  ctx.beginPath();
  ctx.moveTo(sh[0] - 13 * s, waist);
  ctx.quadraticCurveTo(sh[0] - 20 * s, hipY + hem * 0.4, sh[0] - hem, hipY + hem);
  ctx.quadraticCurveTo(sh[0], hipY + hem + 6 * s, sh[0] + hem, hipY + hem);
  ctx.quadraticCurveTo(sh[0] + 20 * s, hipY + hem * 0.4, sh[0] + 13 * s, waist);
  ctx.closePath(); ctx.fill(); ctx.stroke();
}

// Doctor's black bag, hanging from the back hand.
function drawDoctorBag(ctx, hand, s, f) {
  ctx.save();
  ctx.translate(hand[0] + 2 * f * s, hand[1] + 9 * s);
  ctx.strokeStyle = INK; ctx.lineWidth = 2 * s;
  ctx.beginPath(); ctx.arc(0, -2 * s, 5 * s, Math.PI, 0); ctx.stroke();
  ctx.fillStyle = '#5A3E28';
  ctx.beginPath(); ctx.roundRect(-9 * s, -1 * s, 18 * s, 13 * s, 2.5 * s); ctx.fill(); ctx.stroke();
  ctx.restore();
}

function smoothVal(prev, cur, k) {
  if (typeof cur === 'number') return typeof prev === 'number' ? prev + (cur - prev) * k : cur;
  if (Array.isArray(cur)) return cur.map((c, i) => smoothVal(prev ? prev[i] : undefined, c, k));
  return cur;
}

function drawCharacter(ctx, o) {
  const {role, x, y, scale, facing: f, pose, emotion, inten = 0.6, speaking, mouth = 0, t, alpha = 1, seed, beats = null,
         face = null, gaze = [0, 0], state = null, nod = 0, question = false, emphatic = false, rim = null,
         silhouette = false} = o;
  const prevRim = RIM; RIM = rim;
  ctx.save();
  ctx.globalAlpha = clamp(alpha, 0, 1);
  const tall = tallFor(role);
  const s = scale * tall;
  let jx = 0, jy = 0;
  if (emotion === 'terrified' || pose === 'cower' || (emotion === 'fearful' && inten > 0.6)) {
    const amp = (pose === 'cower' || emotion === 'terrified' ? 2.4 : 1.0) * (0.5 + inten);
    jx = Math.sin(t * 42 + seed) * amp; jy = Math.cos(t * 37 + seed) * amp * 0.5;
  }
  if (emotion === 'angry' && speaking) jx += Math.sin(t * 30 + seed) * 1.2 * inten;
  ctx.translate(x + jx, y + jy);

  const rig = poseRig(pose, s, f, t, seed, speaking, speaking ? mouth : 0, inten, beats);
  const still = !['walk', 'run', 'seated', 'cower', 'crouch'].includes(pose);
  if (still) { // idle weight shift: hips and shoulders sway slowly, never perfectly frozen
    const sway = Math.sin(t * 0.7 + seed * 2.1) * 2.2 * s;
    rig.shoulder = [rig.shoulder[0] + sway * 0.8, rig.shoulder[1]];
    rig.legs = rig.legs.map((p, i) => i % 2 === 0 ? [p[0] + sway * 0.4, p[1]] : p);
  }
  const beatNow = speaking ? beatAt(t, beats) : 0;
  // emphatic lines: the back hand joins the gesture on stressed words. It swings forward, in front of
  // the torso and toward whoever is being spoken to, the way the front hand does -- offsets that ran the
  // other way (behind the body) left the gesturing arm flailing out of the back of the silhouette, worst
  // of all on a left-facing actor leaning in, whose gesture then pointed away from the listener.
  if (speaking && (emphatic || question) && ['talk', 'idle', 'lean-in'].includes(pose)) {
    const lift = (question ? 0.6 + 0.4 * beatNow : beatNow) * 26 * s;
    const shp = rig.shoulder;
    rig.arms[2] = [shp[0] + 16 * f * s, shp[1] + 26 * s - lift * 0.4];
    rig.arms[3] = [shp[0] + (30 + lift * 0.35) * f * s, shp[1] + 28 * s - lift * 1.1];
  }
  if (state) { // ease between poses instead of snapping (about 0.25 s)
    const k = pose === 'walk' || pose === 'run' ? 0.7 : 0.3;
    if (state.rig && !state.snap) {
      for (const key of ['hipY', 'shoulder', 'legs', 'arms', 'headTilt', 'headDrop']) {
        rig[key] = smoothVal(state.rig[key], rig[key], k);
      }
    }
    state.rig = {hipY: rig.hipY, shoulder: rig.shoulder, legs: rig.legs, arms: rig.arms, headTilt: rig.headTilt, headDrop: rig.headDrop};
  }
  if (pose !== 'seated') {
    // a body sitting on the earth touches the ground along its whole seat, not just under the feet
    const seatedOnEarth = pose === 'crouch';
    ctx.fillStyle = 'rgba(15, 12, 18, 0.30)';
    ctx.beginPath();
    ctx.ellipse(seatedOnEarth ? 10 * f * s : 0, 3, (seatedOnEarth ? 48 : 40) * s, (seatedOnEarth ? 8.5 : 10) * s, 0, 0, Math.PI * 2);
    ctx.fill();
  }
  const limbW = LOOK === 'a4' ? Math.max(2.6, 4.2 * s) : Math.max(3, 4.8 * s);
  ctx.strokeStyle = INK; ctx.lineWidth = limbW; ctx.lineCap = 'round'; ctx.lineJoin = 'round';

  const hip = [0, rig.hipY];
  const [lk, lf, rk, rf] = rig.legs;
  for (const [k, ft] of [[lk, lf], [rk, rf]]) {
    limb(ctx, hip, k, ft);
    ctx.fillStyle = INK; ctx.beginPath();
    if (LOOK === 'a4') ctx.ellipse(ft[0] + 4 * f * s, ft[1], 7.5 * s, 3.4 * s, 0, 0, Math.PI * 2);
    else ctx.ellipse(ft[0] + 6 * f * s, ft[1], 11 * s, 4.6 * s, 0, 0, Math.PI * 2);
    if (RIM) { ctx.strokeStyle = RIM; ctx.lineWidth = 2.4 * s; ctx.stroke(); ctx.strokeStyle = INK; ctx.lineWidth = limbW; }
    ctx.fill();
  }
  const sh = rig.shoulder;
  const [fe, fh, be, bh] = rig.arms;
  const shA = [sh[0], sh[1] + 4 * s];
  if (RIM) { // arm rims go under the torso so they never paint stripes across its white fill
    ctx.lineWidth = limbW;
    limbHalo(ctx, shA, be, bh);
    limbHalo(ctx, shA, fe, fh);
  }
  if (LOOK === 'a4') {
    // slim closed tapered torso, solid white fill inside a dark outline (wider at the chest)
    const dx = sh[0] - hip[0], dy = sh[1] - hip[1], len = Math.hypot(dx, dy) || 1;
    const nx = -dy / len, ny = dx / len;
    const wTop = 11.5 * s, wBot = 6.5 * s, neck = [sh[0], sh[1] + 2 * s];
    ctx.save();
    ctx.fillStyle = '#FBF9F4'; ctx.strokeStyle = INK; ctx.lineWidth = Math.max(2, 3.2 * s);
    ctx.beginPath();
    ctx.moveTo(neck[0] + nx * wTop * 0.55, neck[1] + ny * wTop * 0.55);
    ctx.quadraticCurveTo(neck[0] + nx * wTop * 1.05 - dx * 0.12, neck[1] + ny * wTop * 1.05 - dy * 0.12,
                         hip[0] + nx * wBot, hip[1] + ny * wBot);
    ctx.quadraticCurveTo(hip[0], hip[1] + 4 * s, hip[0] - nx * wBot, hip[1] - ny * wBot);
    ctx.quadraticCurveTo(neck[0] - nx * wTop * 1.05 - dx * 0.12, neck[1] - ny * wTop * 1.05 - dy * 0.12,
                         neck[0] - nx * wTop * 0.55, neck[1] - ny * wTop * 0.55);
    ctx.closePath(); ctx.fill(); ctx.stroke();
    ctx.restore();
    ctx.strokeStyle = INK; ctx.lineWidth = limbW;
  } else {
    ctx.beginPath(); ctx.moveTo(hip[0], hip[1]); ctx.quadraticCurveTo((hip[0] + sh[0]) / 2 + 2 * f * s, (hip[1] + sh[1]) / 2, sh[0], sh[1]); ctx.stroke();
  }

  // costume accents
  if (role === 'eli') {
    for (const [col, lw] of [[INK, 7.5 * s], ['#D9A76C', 4.2 * s]]) {
      ctx.strokeStyle = col; ctx.lineWidth = lw;
      for (const off of [-8 * s, 8 * s]) { ctx.beginPath(); ctx.moveTo(sh[0] + off * 0.7, sh[1] + 6 * s); ctx.lineTo(off, rig.hipY - 2 * s); ctx.stroke(); }
    }
  } else if (role === 'jack') { // red neckerchief
    ctx.fillStyle = '#C8413A'; ctx.strokeStyle = INK; ctx.lineWidth = 2 * s;
    ctx.beginPath(); ctx.moveTo(sh[0] - 11 * s, sh[1] + 3 * s); ctx.lineTo(sh[0] + 11 * s, sh[1] + 3 * s);
    ctx.lineTo(sh[0] + 2 * f * s, sh[1] + 19 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
  } else if (role === 'ben') { // blue bow tie
    ctx.fillStyle = '#3D6FB6'; ctx.strokeStyle = INK; ctx.lineWidth = 1.8 * s;
    for (const d of [-1, 1]) { ctx.beginPath(); ctx.moveTo(sh[0], sh[1] + 7 * s);
      ctx.lineTo(sh[0] + d * 10 * s, sh[1] + 1 * s); ctx.lineTo(sh[0] + d * 10 * s, sh[1] + 13 * s); ctx.closePath(); ctx.fill(); ctx.stroke(); }
  } else if (role === 'thomas') { // denim overall bib
    ctx.fillStyle = '#4C6A92'; ctx.strokeStyle = INK; ctx.lineWidth = 2 * s;
    ctx.beginPath(); ctx.roundRect(sh[0] - 9 * s, sh[1] + 22 * s, 18 * s, rig.hipY - sh[1] - 18 * s, 3 * s); ctx.fill(); ctx.stroke();
  } else if (role === 'youngman') { // green vest
    ctx.fillStyle = '#5E8A4E'; ctx.strokeStyle = INK; ctx.lineWidth = 2 * s;
    ctx.beginPath(); ctx.moveTo(sh[0] - 12 * s, sh[1] + 5 * s); ctx.lineTo(sh[0] - 3 * s, sh[1] + 40 * s);
    ctx.lineTo(sh[0] + 3 * s, sh[1] + 40 * s); ctx.lineTo(sh[0] + 12 * s, sh[1] + 5 * s); ctx.stroke();
  } else if (role === 'deputy') {
    ctx.fillStyle = '#E5B84B'; ctx.strokeStyle = INK; ctx.lineWidth = 1.8 * s;
    ctx.beginPath(); ctx.arc(sh[0] + 10 * f * s, sh[1] + 26 * s, 6.5 * s, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  } else if (role === 'crowe') {
    ctx.fillStyle = 'rgba(34, 30, 38, 0.88)'; ctx.strokeStyle = INK; ctx.lineWidth = 2.6 * s;
    ctx.beginPath(); ctx.moveTo(sh[0] - 18 * s, sh[1] + 4 * s); ctx.lineTo(sh[0] + 18 * s, sh[1] + 4 * s);
    ctx.lineTo(26 * s, rig.hipY + 28 * s); ctx.lineTo(-24 * s, rig.hipY + 24 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
    // crimson-lined coat: the lining flashes open along the front edge of the cloak and shows at the collar,
    // so the villain reads as the script's "crimson-lined coat" and not as a plain dark shape
    ctx.fillStyle = '#8E2B2B';
    ctx.beginPath(); ctx.moveTo(sh[0] + 15 * s, sh[1] + 6 * s); ctx.lineTo(24 * s, rig.hipY + 27 * s);
    ctx.lineTo(13 * s, rig.hipY + 25 * s); ctx.lineTo(sh[0] + 6 * s, sh[1] + 7 * s); ctx.closePath(); ctx.fill();
    ctx.beginPath(); ctx.moveTo(sh[0] - 15 * s, sh[1] + 3 * s); ctx.lineTo(sh[0] + 15 * s, sh[1] + 3 * s);
    ctx.lineTo(sh[0] + 2 * f * s, sh[1] + 16 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
  } else if (role === 'clara') {
    ctx.fillStyle = '#8F3E46'; ctx.strokeStyle = INK; ctx.lineWidth = 2.4 * s;
    ctx.beginPath(); ctx.moveTo(sh[0] - 16 * s, sh[1] + 4 * s); ctx.lineTo(sh[0] + 16 * s, sh[1] + 4 * s);
    ctx.lineTo(22 * s + sh[0], sh[1] + 34 * s); ctx.lineTo(-22 * s + sh[0], sh[1] + 34 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
  } else if (role === 'lizzie') { // child's pinafore: a small red dress with a white bib
    drawSkirt(ctx, sh, rig.hipY, s, '#B8515F', 26 * s);
    ctx.fillStyle = '#F3EDE2'; ctx.strokeStyle = INK; ctx.lineWidth = 2 * s;
    ctx.beginPath(); ctx.roundRect(sh[0] - 9 * s, sh[1] + 12 * s, 18 * s, 30 * s, 3 * s); ctx.fill(); ctx.stroke();
  } else if (role === 'ma') { // farm mother: a white work apron over her print dress
    drawSkirt(ctx, sh, rig.hipY, s, '#6E7F52', 30 * s);
    ctx.fillStyle = '#F3EDE2'; ctx.strokeStyle = INK; ctx.lineWidth = 2.2 * s;
    ctx.beginPath(); ctx.roundRect(sh[0] - 15 * s, sh[1] + 24 * s, 30 * s, rig.hipY - sh[1] - 14 * s, 4 * s); ctx.fill(); ctx.stroke();
    ctx.lineWidth = 2 * s;
    for (const d of [-1, 1]) { ctx.beginPath(); ctx.moveTo(sh[0] + d * 9 * s, sh[1] + 5 * s); ctx.lineTo(sh[0] + d * 13 * s, sh[1] + 26 * s); ctx.stroke(); }
  } else if (role === 'ruth') { // young aunt: a rose shawl drawn round her shoulders
    ctx.fillStyle = '#C97C8E'; ctx.strokeStyle = INK; ctx.lineWidth = 2.4 * s;
    ctx.beginPath(); ctx.moveTo(sh[0] - 20 * s, sh[1] + 4 * s);
    ctx.quadraticCurveTo(sh[0], sh[1] + 16 * s, sh[0] + 20 * s, sh[1] + 4 * s);
    ctx.quadraticCurveTo(sh[0] + 22 * s, sh[1] + 30 * s, sh[0] + 8 * s, sh[1] + 38 * s);
    ctx.quadraticCurveTo(sh[0] - 8 * s, sh[1] + 38 * s, sh[0] - 22 * s, sh[1] + 30 * s);
    ctx.closePath(); ctx.fill(); ctx.stroke();
  } else if (role === 'nell') { // middle aunt: a plain work apron (her kerchief is drawn with her hair)
    ctx.fillStyle = '#C8B07A'; ctx.strokeStyle = INK; ctx.lineWidth = 2.2 * s;
    ctx.beginPath(); ctx.roundRect(sh[0] - 13 * s, sh[1] + 20 * s, 26 * s, rig.hipY - sh[1] - 10 * s, 4 * s); ctx.fill(); ctx.stroke();
  } else if (role === 'aunt') { // matriarch: deep-green shawl, white lace collar and an amber brooch
    ctx.fillStyle = '#2F5A46'; ctx.strokeStyle = INK; ctx.lineWidth = 2.4 * s;
    ctx.beginPath(); ctx.moveTo(sh[0] - 20 * s, sh[1] + 3 * s);
    ctx.quadraticCurveTo(sh[0], sh[1] + 18 * s, sh[0] + 20 * s, sh[1] + 3 * s);
    ctx.quadraticCurveTo(sh[0], sh[1] + 44 * s, sh[0] - 20 * s, sh[1] + 3 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
    ctx.fillStyle = '#F3EDE2';
    ctx.beginPath(); ctx.moveTo(sh[0] - 12 * s, sh[1] + 2 * s); ctx.lineTo(sh[0] + 12 * s, sh[1] + 2 * s);
    ctx.lineTo(sh[0] + 5 * s, sh[1] + 13 * s); ctx.lineTo(sh[0] - 5 * s, sh[1] + 13 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
    ctx.fillStyle = '#E0A33C'; ctx.beginPath(); ctx.arc(sh[0], sh[1] + 17 * s, 4.2 * s, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  } else if (role === 'arthur') { // Eli's father: a dark work vest over a white shirt, collar open
    ctx.fillStyle = '#463D34'; ctx.strokeStyle = INK; ctx.lineWidth = 2.2 * s;
    ctx.beginPath(); ctx.roundRect(sh[0] - 13 * s, sh[1] + 12 * s, 26 * s, rig.hipY - sh[1] - 6 * s, 4 * s); ctx.fill(); ctx.stroke();
    ctx.fillStyle = '#EFEADF';
    ctx.beginPath(); ctx.moveTo(sh[0] - 8 * s, sh[1] + 7 * s); ctx.lineTo(sh[0], sh[1] + 21 * s);
    ctx.lineTo(sh[0] + 8 * s, sh[1] + 7 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
  } else if (role === 'lucy') { // the bride: a simple modest calico dress with a white collar
    drawSkirt(ctx, sh, rig.hipY, s, '#8C9C7A', 28 * s);
    ctx.fillStyle = '#F3EDE2'; ctx.strokeStyle = INK; ctx.lineWidth = 1.8 * s;
    ctx.beginPath(); ctx.moveTo(sh[0] - 7 * s, sh[1] + 5 * s); ctx.lineTo(sh[0], sh[1] + 15 * s);
    ctx.lineTo(sh[0] + 7 * s, sh[1] + 5 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
  } else if (role === 'henry') { // patriarch: dark buttoned vest with a watch chain
    ctx.fillStyle = '#3E4A3A'; ctx.strokeStyle = INK; ctx.lineWidth = 2.2 * s;
    ctx.beginPath(); ctx.roundRect(sh[0] - 12 * s, sh[1] + 8 * s, 24 * s, rig.hipY - sh[1] - 2 * s, 4 * s); ctx.fill(); ctx.stroke();
    ctx.fillStyle = '#C9C2AE';
    for (const dy of [0.3, 0.52, 0.74]) { ctx.beginPath(); ctx.arc(sh[0], sh[1] + (rig.hipY - sh[1]) * dy, 1.8 * s, 0, Math.PI * 2); ctx.fill(); }
    ctx.strokeStyle = '#D8B44E'; ctx.lineWidth = 2 * s;
    ctx.beginPath(); ctx.moveTo(sh[0] - 8 * s, sh[1] + (rig.hipY - sh[1]) * 0.55);
    ctx.quadraticCurveTo(sh[0], sh[1] + (rig.hipY - sh[1]) * 0.74, sh[0] + 10 * s, sh[1] + (rig.hipY - sh[1]) * 0.62); ctx.stroke();
  } else if (role === 'hexdoctor') { // hex-doctor: long dark coat, purple lining, a green charm on a cord
    ctx.fillStyle = 'rgba(38, 32, 52, 0.9)'; ctx.strokeStyle = INK; ctx.lineWidth = 2.6 * s;
    ctx.beginPath(); ctx.moveTo(sh[0] - 17 * s, sh[1] + 4 * s); ctx.lineTo(sh[0] + 17 * s, sh[1] + 4 * s);
    ctx.lineTo(24 * s, rig.hipY + 26 * s); ctx.lineTo(-22 * s, rig.hipY + 24 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
    ctx.fillStyle = '#6B4E96';
    ctx.beginPath(); ctx.moveTo(sh[0] + 14 * s, sh[1] + 6 * s); ctx.lineTo(22 * s, rig.hipY + 25 * s);
    ctx.lineTo(12 * s, rig.hipY + 24 * s); ctx.lineTo(sh[0] + 5 * s, sh[1] + 7 * s); ctx.closePath(); ctx.fill();
    ctx.fillStyle = '#7FE3C0'; ctx.strokeStyle = INK; ctx.lineWidth = 2 * s;
    ctx.beginPath(); ctx.arc(sh[0] + 2 * f * s, sh[1] + 32 * s, 5 * s, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  }

  ctx.strokeStyle = INK; ctx.lineWidth = limbW;
  // the staff runs from the back hand down to the floor; it is hidden while the arms are crossed (no hand holds it).
  // Seated low on the earth the hand grips the shaft much nearer the ground, so the cane is carried on up past the
  // hand by as much again: it stays a whole walking cane planted at his side instead of a stub at his knee.
  // It is a male prop and a living character's: a woman never carries it, and a staged silhouette is a spirit
  // shadow (see drawHair) with no cane at its side.
  if ((role === 'stranger' || role === 'elder') && !isFemale(role) && !silhouette && pose !== 'arms-crossed') {
    const footX = bh[0] - 8 * f * s, footY = 2 * s;
    const up = pose === 'crouch' ? 1 : 0;   // how far the shaft continues above the grip, in grip-to-ground lengths
    const top = [bh[0] + (bh[0] - footX) * up, bh[1] + (bh[1] - footY) * up];
    for (const [col, lw] of [[INK, 8 * s], ['#755336', 4.5 * s]]) {
      ctx.strokeStyle = col; ctx.lineWidth = lw;
      ctx.beginPath(); ctx.moveTo(top[0], top[1]); ctx.lineTo(footX, footY); ctx.stroke();
    }
    ctx.strokeStyle = INK; ctx.lineWidth = limbW;
  }
  limb(ctx, shA, be, bh, false);
  let [handF, handB] = handShapes(pose, speaking, rig.openF || (question && speaking));
  if (speaking && (emphatic || question) && handB === 'relaxed' && ['talk', 'idle', 'lean-in'].includes(pose)) handB = 'open';
  drawHand(ctx, bh[0], bh[1], Math.atan2(bh[1] - be[1], bh[0] - be[0]), s, handB, f);
  if (role === 'doctor') drawDoctorBag(ctx, bh, s, f);

  // head
  const headR = 36 * s;
  ctx.save();
  const nodDrop = (beatNow * 3.2 + nod * 4) * s;
  ctx.translate(sh[0] + (sh[0] * 0.15) + gaze[0] * 2 * s, sh[1] - headR - 4 * s + rig.headDrop + nodDrop);
  ctx.rotate(rig.headTilt + gaze[0] * 0.05 + beatNow * 0.04 * f + Math.sin(t * 1.3 + seed) * 0.015);
  if (role === 'clara') {
    ctx.fillStyle = '#3B261C'; ctx.strokeStyle = INK; ctx.lineWidth = 3 * s;
    ctx.beginPath(); ctx.arc(-f * (headR - 2 * s), 4 * s, 14 * s, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  }
  ctx.fillStyle = '#FAF7F0'; ctx.strokeStyle = INK; ctx.lineWidth = Math.max(3, 4.4 * s);
  ctx.beginPath(); ctx.arc(0, 0, headR, 0, Math.PI * 2); ctx.fill();
  ctx.save(); ctx.clip();
  ctx.fillStyle = 'rgba(70, 78, 105, 0.13)';
  ctx.beginPath(); ctx.arc(-8 * f * s, -6 * s, headR, 0, Math.PI * 2); ctx.rect(-headR * 2, -headR * 2, headR * 4, headR * 4); ctx.fill('evenodd');
  ctx.restore();
  ctx.beginPath(); ctx.arc(0, 0, headR, 0, Math.PI * 2); ctx.stroke();
  const P = face || faceTarget(emotion, inten);
  drawHair(ctx, role, f, s, headR, P, silhouette);
  drawFace(ctx, role, P, speaking, speaking ? mouth : 0, f, s * 1.22, t, seed, headR, gaze);
  ctx.restore();

  // front arm over head/body
  ctx.strokeStyle = INK; ctx.lineWidth = limbW;
  limb(ctx, shA, fe, fh, false);
  drawHand(ctx, fh[0], fh[1], Math.atan2(fh[1] - fe[1], fh[0] - fe[0]), s * 1.05, handF, f);
  ctx.restore();
  RIM = prevRim;
  // head position (world) for camera targeting
  return {headX: x + sh[0] * 1.15, headY: y + sh[1] - headR};
}

// ---------- environment ----------
function drawRain(ctx, t, intensity = 0.6, clipRect = null) {
  ctx.save();
  if (clipRect) { ctx.beginPath(); ctx.rect(clipRect.x, clipRect.y, clipRect.w, clipRect.h); ctx.clip(); }
  const count = Math.floor(110 * intensity);
  ctx.strokeStyle = `rgba(195, 220, 245, ${0.24 + 0.24 * intensity})`; ctx.lineWidth = 1.6;
  for (let i = 0; i < count; i++) {
    const rx = ((hash(i * 3.1) * 1280 * 1.3 - t * 340 * (0.7 + hash(i) * 0.5)) % (1280 * 1.2) + 1280 * 1.2) % (1280 * 1.2) - 80;
    const ry = ((hash(i * 7.7) * 720 + t * 920 * (0.8 + hash(i + 2) * 0.4)) % 800) - 40;
    ctx.beginPath(); ctx.moveTo(rx, ry); ctx.lineTo(rx - 10, ry + 26); ctx.stroke();
  }
  ctx.restore();
}

function drawFireGlow(ctx, cx, cy, t, radius = 90, count = 16, inten = 1) {
  ctx.save();
  const flick = 0.85 + 0.15 * Math.sin(t * 17) + 0.08 * Math.sin(t * 31);
  const grad = ctx.createRadialGradient(cx, cy, 5, cx, cy, radius * 2.2 * flick);
  grad.addColorStop(0, `rgba(255, 195, 90, ${0.36 * inten})`); grad.addColorStop(0.5, `rgba(255, 120, 40, ${0.14 * inten})`); grad.addColorStop(1, 'rgba(255, 90, 20, 0)');
  ctx.fillStyle = grad; ctx.beginPath(); ctx.arc(cx, cy, radius * 2.2 * flick, 0, Math.PI * 2); ctx.fill();
  for (let i = 0; i < count; i++) {
    const life = (t * (0.45 + hash(i) * 0.4) + hash(i + 19)) % 1;
    const ex = cx + (hash(i + 5) - 0.5) * radius * 0.8 + Math.sin(t * 3.5 + i) * 14 * life, ey = cy - life * radius * 1.5;
    ctx.fillStyle = `rgba(255, ${Math.floor(170 + 70 * (1 - life))}, 80, ${(1 - life) * 0.85})`;
    ctx.beginPath(); ctx.arc(ex, ey, (1 - life * 0.6) * 3.2, 0, Math.PI * 2); ctx.fill();
  }
  ctx.restore();
}

// The bedroom plate is painted as a night room: dark boards and a moonlit, rain-streaked window. A script can
// play a warm/dawn/dusk scene in the same room, and then the window reads as midnight. This pass lights the
// glass from behind -- a pale sky, slow cloud bands and a little light spilling onto the boards -- and lifts
// the room a touch, so a daytime interior reads as an interior in daylight rather than at night.
function drawDaylightWindow(ctx, t, mood) {
  const wx = 482, wy = 134, ww = 222, wh = 222;
  ctx.save();
  ctx.globalCompositeOperation = 'screen';
  const amb = mood === 'dusk' ? 'rgba(255, 190, 152, 0.10)'
    : mood === 'dawn' ? 'rgba(255, 210, 170, 0.12)' : 'rgba(255, 238, 208, 0.13)';
  ctx.fillStyle = amb; ctx.fillRect(0, 0, 1280, 720);
  ctx.beginPath(); ctx.rect(wx, wy, ww, wh); ctx.clip();
  const sky = ctx.createLinearGradient(0, wy, 0, wy + wh);
  if (mood === 'dusk') {
    sky.addColorStop(0, 'rgba(255, 154, 122, 0.60)'); sky.addColorStop(0.55, 'rgba(255, 190, 136, 0.50)'); sky.addColorStop(1, 'rgba(255, 218, 168, 0.34)');
  } else if (mood === 'dawn') {
    sky.addColorStop(0, 'rgba(255, 202, 164, 0.52)'); sky.addColorStop(0.6, 'rgba(255, 226, 184, 0.46)'); sky.addColorStop(1, 'rgba(246, 240, 210, 0.38)');
  } else {
    sky.addColorStop(0, 'rgba(170, 208, 240, 0.58)'); sky.addColorStop(0.6, 'rgba(204, 228, 244, 0.48)'); sky.addColorStop(1, 'rgba(240, 240, 218, 0.40)');
  }
  ctx.fillStyle = sky; ctx.fillRect(wx, wy, ww, wh);
  ctx.fillStyle = 'rgba(255, 255, 252, 0.15)';
  for (const [cy, len, ph] of [[0.16, 118, 0], [0.33, 88, 1.7], [0.62, 138, 3.1]]) {
    const cx = wx - 50 + ((t * 7 + ph * 43) % (ww + 100));
    ctx.beginPath(); ctx.ellipse(cx, wy + wh * cy, len * 0.5, 9, 0, 0, Math.PI * 2); ctx.fill();
  }
  ctx.restore();
  // the window's own daylight falls on the floor boards, balancing the lamp pool on the right
  ctx.save();
  ctx.globalCompositeOperation = 'screen';
  const spill = ctx.createRadialGradient(wx + ww * 0.5, wy + wh + 26, 8, wx + ww * 0.5, wy + wh + 26, 220);
  spill.addColorStop(0, `rgba(236, 242, 236, ${mood === 'dusk' ? 0.13 : 0.18})`); spill.addColorStop(1, 'rgba(236, 242, 236, 0)');
  ctx.fillStyle = spill; ctx.fillRect(wx - 150, wy + wh, ww + 300, 280);
  ctx.restore();
}

// The cemetery plate paints an open campfire among the graves. In night/storm/eerie it is the brightest thing
// in the shot and reads as a cook-out in a burial ground, so douse it there: a cool moonlight multiply leaves
// the stone ring and charred logs but no leaping flame. Daylight/dusk scenes keep the lit fire.
function drawDousedFire(ctx, cx, cy) {
  ctx.save();
  ctx.globalCompositeOperation = 'multiply';
  const g = ctx.createRadialGradient(cx, cy, 10, cx, cy, 152);
  g.addColorStop(0, 'rgba(52, 64, 96, 0.94)');
  g.addColorStop(0.55, 'rgba(58, 70, 104, 0.74)');
  g.addColorStop(1, 'rgba(68, 80, 112, 0)');
  ctx.fillStyle = g;
  ctx.beginPath(); ctx.ellipse(cx, cy, 158, 94, 0, 0, Math.PI * 2); ctx.fill();
  ctx.restore();
}

// The oak art paints an unlit stone ring at the far left of the plate, yet the whole oak scene happens round
// the hermit's fire ("by his fire"). Light it: an ember bed and crossed logs sit in the ring, live flames tongue
// up out of it, and the warm light it throws pools over the camp, so the night reads as a lit camp rather than a
// dark ring on the grass. `inten` scales the whole fire (dimmer for a dusk/dawn-adjacent scene).
function drawCampfire(ctx, cx, baseY, t, inten = 1) {
  const flick = 0.92 + 0.08 * Math.sin(t * 12.7) + 0.05 * Math.sin(t * 27.3 + 1.1);
  ctx.save();
  ctx.lineCap = 'round';
  // broad soft wash first, then the bright pool lying on the earth round the stones
  const wash = ctx.createRadialGradient(cx, baseY - 20, 20, cx, baseY - 20, 900);
  wash.addColorStop(0, `rgba(255, 172, 76, ${0.20 * inten})`);
  wash.addColorStop(0.35, `rgba(255, 140, 52, ${0.09 * inten})`);
  wash.addColorStop(1, 'rgba(255, 110, 30, 0)');
  ctx.fillStyle = wash; ctx.fillRect(cx - 900, baseY - 920, 1800, 1400);
  const pool = ctx.createRadialGradient(cx, baseY + 4, 8, cx, baseY + 4, 250 * inten * flick);
  pool.addColorStop(0, `rgba(255, 198, 108, ${0.40 * inten})`);
  pool.addColorStop(0.55, `rgba(255, 146, 52, ${0.17 * inten})`);
  pool.addColorStop(1, 'rgba(255, 110, 30, 0)');
  ctx.fillStyle = pool;
  ctx.beginPath(); ctx.ellipse(cx, baseY + 4, 250 * inten * flick, 92 * inten * flick, 0, 0, Math.PI * 2); ctx.fill();
  // glow and rising sparks behind the logs (the helper the other scenes already use)
  drawFireGlow(ctx, cx, baseY - 10, t, 84 * inten, 14, inten);
  // charred logs lying across the pit with the embers glowing along their underside
  for (const [dx, dy, len, ang, col] of [[-16, 0, 96, 0.1, '#241A16'], [20, -4, 82, -0.22, '#2E211A']]) {
    ctx.save(); ctx.translate(cx + dx, baseY + dy); ctx.rotate(ang);
    ctx.strokeStyle = col; ctx.lineWidth = 16;
    ctx.beginPath(); ctx.moveTo(-len / 2, 0); ctx.lineTo(len / 2, 0); ctx.stroke();
    ctx.strokeStyle = `rgba(255, 132, 44, ${0.45 * inten * flick})`; ctx.lineWidth = 4;
    ctx.beginPath(); ctx.moveTo(-len / 2 + 6, 6); ctx.lineTo(len / 2 - 6, 6); ctx.stroke();
    ctx.restore();
  }
  ctx.fillStyle = `rgba(255, 156, 58, ${0.55 * inten})`;
  for (let i = 0; i < 7; i++) {
    const ex = cx + (hash(i * 4.7) - 0.5) * 96, ey = baseY - 2 - hash(i * 9.1) * 10;
    ctx.beginPath(); ctx.arc(ex, ey, 3 + hash(i + 3) * 4, 0, Math.PI * 2); ctx.fill();
  }
  // three nested tongues: deep orange outside, amber, pale yellow core, swaying with the draught
  for (const [k, col, sway, ph] of [[1, 'rgba(248, 104, 22, 0.92)', 1, 0],
                                    [0.64, 'rgba(255, 176, 48, 0.95)', -0.7, 1.3],
                                    [0.34, 'rgba(255, 238, 158, 0.95)', 0.5, 2.6]]) {
    const h = 116 * inten * k * flick * (1 + 0.05 * Math.sin(t * (8.5 + k * 6) + ph));
    const w = 32 * k * (1 + 0.06 * Math.sin(t * 7.3 + ph));
    const sway2 = Math.sin(t * (3.2 + k) + ph) * 8 * sway;
    ctx.fillStyle = col;
    ctx.beginPath();
    ctx.moveTo(cx - w, baseY - 2);
    ctx.quadraticCurveTo(cx - w * 1.2 + sway2, baseY - h * 0.5, cx + sway2, baseY - h);
    ctx.quadraticCurveTo(cx + w * 1.2 + sway2, baseY - h * 0.5, cx + w, baseY - 2);
    ctx.quadraticCurveTo(cx, baseY + 4, cx - w, baseY - 2);
    ctx.closePath(); ctx.fill();
  }
  ctx.restore();
}

function drawMist(ctx, t, alpha = 0.25) {
  ctx.save();
  for (let i = 0; i < 4; i++) {
    const x = ((t * (18 + i * 7) + i * 380) % 1780) - 250, y = 470 + i * 42 + Math.sin(t * 0.8 + i) * 14;
    const g = ctx.createRadialGradient(x, y, 20, x, y, 260);
    g.addColorStop(0, `rgba(185, 205, 230, ${alpha})`); g.addColorStop(1, 'rgba(185, 205, 230, 0)');
    ctx.fillStyle = g; ctx.fillRect(x - 260, y - 260, 520, 520);
  }
  ctx.restore();
}

function drawOpeningHookTitle(ctx, localT, segDur) {
  if (!hook.setup || !hook.payoff) return;
  ctx.save();
  ctx.scale(K, K);
  const HOLD = 3.0;  // seconds on screen, then it gets out of the way of the action
  if (localT > HOLD + 0.4) { ctx.restore(); return; }
  ctx.globalAlpha = 1 - clamp((localT - HOLD) / 0.4, 0, 1);
  const setupAlpha = easeOut(localT / 0.3);
  const payoffStart = Math.min(0.9, segDur * 0.3);
  const payoffProgress = clamp((localT - payoffStart) / 0.32, 0, 1);
  const payoffScale = payoffProgress > 0 ? lerp(1.14, 1.0, easeOut(payoffProgress)) : 0.92;
  ctx.textAlign = 'left'; ctx.textBaseline = 'top';
  if (setupAlpha > 0.01) {
    ctx.save(); ctx.globalAlpha = setupAlpha;
    let sz = 44; ctx.font = `${sz}px ArchivoBlack`;
    while (ctx.measureText(hook.setup).width > 1160 && sz > 28) { sz -= 2; ctx.font = `${sz}px ArchivoBlack`; }
    ctx.strokeStyle = '#141114'; ctx.lineWidth = 10; ctx.lineJoin = 'round'; ctx.strokeText(hook.setup, 60, 50);
    ctx.fillStyle = '#FAF3E3'; ctx.fillText(hook.setup, 60, 50);
    ctx.restore();
  }
  if (payoffProgress > 0.01) {
    ctx.save(); ctx.globalAlpha = easeOut(payoffProgress);
    ctx.translate(60, 108); ctx.scale(payoffScale, payoffScale);
    let sz = 58; ctx.font = `${sz}px ArchivoBlack`;
    while (ctx.measureText(hook.payoff).width > 1160 && sz > 34) { sz -= 2; ctx.font = `${sz}px ArchivoBlack`; }
    ctx.strokeStyle = '#141114'; ctx.lineWidth = 12; ctx.lineJoin = 'round'; ctx.strokeText(hook.payoff, 0, 0);
    ctx.fillStyle = '#F25C4D'; ctx.fillText(hook.payoff, 0, 0);
    ctx.restore();
  }
  ctx.restore();
}

// ---------- cover / title card typography (B4 hook style) ----------
function wrapLines(ctx, text, maxW) {
  const words = text.split(/\s+/); const lines = []; let cur = '';
  for (const w of words) {
    const nxt = cur ? cur + ' ' + w : w;
    if (ctx.measureText(nxt).width > maxW && cur) { lines.push(cur); cur = w; } else cur = nxt;
  }
  if (cur) lines.push(cur);
  return lines;
}
function drawCoverText(ctx, textLeft, variant) {
  const setup = (hook.setup || '').toUpperCase(), payoff = (hook.payoff || timeline.title.split('|')[0]).toUpperCase();
  ctx.save(); ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.scale(K, K);
  const g = ctx.createLinearGradient(textLeft ? 0 : 1280, 0, textLeft ? 760 : 520, 0);
  g.addColorStop(0, 'rgba(6,6,12,0.88)'); g.addColorStop(1, 'rgba(6,6,12,0)');
  ctx.fillStyle = g; ctx.fillRect(0, 0, 1280, 720);
  const x0 = textLeft ? 56 : 1280 - 56, maxW = 600;
  ctx.textAlign = textLeft ? 'left' : 'right'; ctx.textBaseline = 'top'; ctx.lineJoin = 'round';
  let y = 150;
  if (setup) {
    ctx.font = '40px ArchivoBlack';
    for (const line of wrapLines(ctx, setup, maxW)) {
      ctx.strokeStyle = '#0B0A0D'; ctx.lineWidth = 10; ctx.strokeText(line, x0, y);
      ctx.fillStyle = '#F6EFDF'; ctx.fillText(line, x0, y); y += 50;
    }
    y += 14;
  }
  let sz = 86; ctx.font = `${sz}px ArchivoBlack`;
  let lines = wrapLines(ctx, payoff, maxW);
  while (lines.length > 3 && sz > 54) { sz -= 6; ctx.font = `${sz}px ArchivoBlack`; lines = wrapLines(ctx, payoff, maxW); }
  const red = variant % 3 === 2 ? '#FFD23F' : '#F2453D';
  for (const line of lines) {
    ctx.strokeStyle = '#0B0A0D'; ctx.lineWidth = 16; ctx.strokeText(line, x0 + 5, y + 6);
    ctx.fillStyle = red; ctx.fillText(line, x0, y); y += sz * 1.02;
  }
  ctx.font = '22px ArchivoBlack'; ctx.fillStyle = 'rgba(246,239,223,0.85)';
  ctx.fillText('BEYOND THE PAGES', x0, 660);
  ctx.restore();
}

// ---------- story props on the floor line ----------
// Optional explicit seg.props / seg.stage.props: ['ring' | 'water-ring' | 'chalk-ring' | 'skull' | 'bell', or
// {type, pos|x}]. Without them, props are inferred from the line text: a drawn/protective circle persists
// through the scene where it was drawn (and the next scene if the circle is referenced there), a skull
// appears on the line that mentions it.
const RING_RE = /\bcircle\b|\b(chalk|salt|water) ring\b/i, RING_ACT_RE = /\b(draw|drawing|drawn|inside|stay|water|chalk|salt|step)\b/i;
function propsFor(segs, stg) {
  const out = segs.map(() => []);
  const ringAt = k => RING_RE.test(segs[k].text || '') && RING_ACT_RE.test(segs[k].text || '');
  let ring = null;
  segs.forEach((sg, i) => {
    const scene = sg.scene || 'parlor';
    const explicit = (Array.isArray(sg.props) ? sg.props : Array.isArray(sg.stage?.props) ? sg.stage.props : [])
      .map(p => typeof p === 'string' ? {type: p} : p).filter(p => p && p.type);
    if (ringAt(i)) ring = {scene, water: /\bwater\b/i.test(sg.text || '') || !!ring?.water, geo: ring?.scene === scene ? ring.geo : null};
    else if (ring && scene !== ring.scene) {
      // keep the ring into a new scene only if it's referenced there within the next few lines
      let keep = false;
      for (let k = i; k < Math.min(segs.length, i + 4) && (segs[k].scene || 'parlor') === scene; k++) if (ringAt(k)) keep = true;
      ring = keep ? {...ring, scene, geo: null} : null;
    }
    if (['title', 'opening'].includes(scene)) ring = null;
    const list = [...explicit];
    if (ring && !list.some(p => /ring/.test(p.type))) list.push({type: ring.water ? 'water-ring' : 'chalk-ring', auto: true});
    if (/\bskull\b/i.test(sg.text || '') && !list.some(p => p.type === 'skull')) list.push({type: 'skull', auto: true});
    const actors = stg[i].actors;
    out[i] = list.map(p => {
      let x = typeof p.x === 'number' ? p.x : null;
      if (x === null && p.pos && POSN[p.pos] !== undefined) x = (LAYOUT[scene] || LAYOUT.road).xs[POSN[p.pos]];
      if (x === null && /ring/.test(p.type)) x = actors.length ? actors.reduce((m, a) => m + a.x, 0) / actors.length : 640;
      if (x === null) { // small objects: on the floor just in front of a non-speaking actor (else the speaker)
        const a = actors.find(b => b.role !== sg.role) || actors[0];
        x = a ? a.x + a.facing * 70 : 640;
      }
      const span = actors.length ? Math.max(...actors.map(a => a.x)) - Math.min(...actors.map(a => a.x)) : 0;
      let r = /ring/.test(p.type) ? Math.max(170, span / 2 + 120) : 0;
      if (p.auto && ring && /ring/.test(p.type)) { // an inferred ring stays put for the whole scene
        ring.geo = ring.geo || {x, r};
        ({x, r} = ring.geo);
      }
      return {type: p.type, x, r};
    });
  });
  return out;
}
function drawProps(ctx, props, floor, t) {
  for (const p of props) {
    ctx.save();
    if (/ring/.test(p.type)) {
      const water = p.type === 'water-ring' || p.type === 'ring';
      const ry = p.r * 0.16, y = floor + 4;
      ctx.lineCap = 'round';
      ctx.strokeStyle = water ? 'rgba(40, 70, 110, 0.35)' : 'rgba(30, 26, 24, 0.25)'; ctx.lineWidth = 9;  // damp/shadow edge
      ctx.beginPath(); ctx.ellipse(p.x, y + 2, p.r, ry, 0, 0, Math.PI * 2); ctx.stroke();
      ctx.strokeStyle = water ? 'rgba(150, 200, 240, 0.75)' : 'rgba(245, 242, 232, 0.85)'; ctx.lineWidth = 4;
      ctx.setLineDash(water ? [] : [26, 7]);
      ctx.beginPath(); ctx.ellipse(p.x, y, p.r, ry, 0, 0, Math.PI * 2); ctx.stroke();
      if (water) { // a few glints running round the ring
        ctx.setLineDash([]); ctx.fillStyle = 'rgba(235, 248, 255, 0.85)';
        for (let k = 0; k < 6; k++) {
          const ang = k * Math.PI / 3 + t * 0.4;
          ctx.beginPath(); ctx.ellipse(p.x + Math.cos(ang) * p.r, y + Math.sin(ang) * ry, 5, 1.6, 0, 0, Math.PI * 2); ctx.fill();
        }
      }
    } else if (p.type === 'skull') {
      const s = BODY_SCALE, x = p.x, y = floor;
      ctx.fillStyle = 'rgba(15, 12, 18, 0.3)'; ctx.beginPath(); ctx.ellipse(x, y + 2, 20 * s, 4 * s, 0, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#EDE6D6'; ctx.strokeStyle = INK; ctx.lineWidth = 2.4;
      ctx.beginPath(); ctx.arc(x, y - 16 * s, 14 * s, Math.PI * 0.85, Math.PI * 2.15);
      ctx.lineTo(x + 9 * s, y); ctx.lineTo(x - 9 * s, y); ctx.closePath(); ctx.fill(); ctx.stroke();
      ctx.fillStyle = INK;
      for (const d of [-1, 1]) { ctx.beginPath(); ctx.ellipse(x + d * 5.5 * s, y - 15 * s, 3.6 * s, 4.2 * s, 0, 0, Math.PI * 2); ctx.fill(); }
      ctx.beginPath(); ctx.moveTo(x, y - 10 * s); ctx.lineTo(x - 2 * s, y - 6 * s); ctx.lineTo(x + 2 * s, y - 6 * s); ctx.closePath(); ctx.fill();
      ctx.lineWidth = 1.6; for (const d of [-4, 0, 4]) { ctx.beginPath(); ctx.moveTo(x + d * s, y - 3 * s); ctx.lineTo(x + d * s, y); ctx.stroke(); }
    } else if (p.type === 'bell') {
      const s = BODY_SCALE, x = p.x, y = floor;
      ctx.fillStyle = 'rgba(15, 12, 18, 0.3)'; ctx.beginPath(); ctx.ellipse(x, y + 2, 18 * s, 4 * s, 0, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#C9993A'; ctx.strokeStyle = INK; ctx.lineWidth = 2.4;
      ctx.beginPath(); ctx.moveTo(x - 15 * s, y - 2 * s);
      ctx.quadraticCurveTo(x - 12 * s, y - 10 * s, x - 9 * s, y - 22 * s); ctx.quadraticCurveTo(x, y - 32 * s, x + 9 * s, y - 22 * s);
      ctx.quadraticCurveTo(x + 12 * s, y - 10 * s, x + 15 * s, y - 2 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
      ctx.beginPath(); ctx.arc(x, y - 30 * s, 3.5 * s, 0, Math.PI * 2); ctx.stroke();
      ctx.fillStyle = 'rgba(255, 240, 190, 0.6)'; ctx.beginPath(); ctx.ellipse(x - 5 * s, y - 16 * s, 2 * s, 6 * s, 0.2, 0, Math.PI * 2); ctx.fill();
    }
    ctx.restore();
  }
}

// ---------- third parlor seat ----------
// The parlor art only paints two armchairs, which left the third parlor character standing in the far-right
// corner (and cropped out of two-shots). The renderer draws a plain wooden stool on the empty boards between
// the side table and the bookcase, and LAYOUT.parlor.chairs.stool seats an actor on it.
const SEAT_WOOD = '#8A5A33', SEAT_WOOD_DARK = '#3E2716', SEAT_PAD = '#6E8A46';
function drawParlorStool(ctx, x, seatY, floor) {
  const w = 104;
  // The seat surface is the hip height stageFor hands a seated actor (a seated figure's hips sit exactly on
  // its seat mark), so the third actor really sits on this stool. The old surface was drawn at
  // seatY + 58*scale -- the height of his FEET in the seated rig -- so his feet landed on the pad while his
  // hips rode 63 px above it: he read as standing straight-legged on top of the stool.
  const top = seatY;
  ctx.save();
  ctx.lineJoin = 'round'; ctx.lineCap = 'round';
  ctx.fillStyle = 'rgba(30, 18, 10, 0.20)';    // contact shadow on the boards
  ctx.beginPath(); ctx.ellipse(x + 4, floor - 6, w * 0.62, 12, 0, 0, Math.PI * 2); ctx.fill();
  // splayed turned legs: the back pair sits darker and higher so the stool has depth
  for (const [dx, bx, back] of [[-30, -34, 1], [30, 34, 1], [-22, -24, 0.72], [22, 24, 0.72]]) {
    ctx.globalAlpha = back;
    for (const [col, lw] of [[SEAT_WOOD_DARK, 12], [SEAT_WOOD, 7]]) {
      ctx.strokeStyle = col; ctx.lineWidth = lw;
      ctx.beginPath(); ctx.moveTo(x + dx * 0.62, top + 6); ctx.lineTo(x + bx, floor - 4); ctx.stroke();
    }
  }
  ctx.globalAlpha = 1;
  // stretcher bars so the silhouette reads as a stool, not a table
  for (const [col, lw, y] of [[SEAT_WOOD_DARK, 7, top + 66], [SEAT_WOOD, 3.5, top + 65]]) {
    ctx.strokeStyle = col; ctx.lineWidth = lw;
    ctx.beginPath(); ctx.moveTo(x - 27, y); ctx.lineTo(x + 27, y); ctx.stroke();
  }
  // seat: a thick wooden disc with a small pad, echoing the green armchair
  ctx.fillStyle = SEAT_WOOD_DARK;
  ctx.beginPath(); ctx.ellipse(x, top + 4, w / 2, 15, 0, 0, Math.PI * 2); ctx.fill();
  ctx.fillStyle = SEAT_WOOD;
  ctx.beginPath(); ctx.ellipse(x, top, w / 2 - 3, 12, 0, 0, Math.PI * 2); ctx.fill();
  ctx.fillStyle = SEAT_PAD;
  ctx.beginPath(); ctx.ellipse(x, top - 2, w / 2 - 9, 9, 0, 0, Math.PI * 2); ctx.fill();
  ctx.globalAlpha = 0.35; ctx.strokeStyle = SEAT_WOOD_DARK; ctx.lineWidth = 2;
  ctx.beginPath(); ctx.ellipse(x, top - 2, w / 2 - 9, 9, 0, 0, Math.PI * 2); ctx.stroke();
  ctx.restore();
}

// ---------- camera ----------
const SHOT_ZOOM = {wide: 1.0, two: 1.1, single: 1.32, closeup: 1.85};
function shotTarget(stage, heads, reach = []) {  // reach: extra points a two-shot must hold (walkers' start marks)
  if (stage.shot !== 'two') reach = [];
  const zoom = SHOT_ZOOM[stage.shot] || 1.1;
  const focusIdx = Math.max(0, stage.actors.findIndex(a => a.role === stage.focus));
  const fh = heads[focusIdx] || {headX: 640, headY: 360};
  let cx, cy;
  if (stage.shot === 'wide') { cx = 640; cy = 360; }
  else if (stage.shot === 'two') {
    const xs = heads.concat(reach).map(h => h.headX); cx = lerp((Math.min(...xs) + Math.max(...xs)) / 2, fh.headX, 0.25);
    cy = lerp(360, fh.headY + 150, 0.5);
  } else if (stage.shot === 'single') { cx = fh.headX; cy = fh.headY + 150; }
  else { cx = fh.headX; cy = fh.headY + 70; }
  // keep the speaker's whole head + torso inside an 8% safe margin (allowing for the in-shot push-in
  // drift and shake); nobody else may be sliced by the frame edge (each is either safely inside or fully
  // out of shot); if that can't be done at this framing, fall back to progressively wider shots.
  const focusBox = headBox(fh);
  const boxes = heads.map(headBox);
  // the active speaker stays in frame even when the shot is on a listener (reaction shots): their box joins the kept area
  const spkIdx = stage.speaker && stage.speaker !== stage.focus ? stage.actors.findIndex(a => a.role === stage.speaker) : -1;
  const keepBox = spkIdx >= 0 && heads[spkIdx] ? unionBox(focusBox, boxes[spkIdx]) : focusBox;
  const otherBoxes = boxes.filter((b, k) => k !== focusIdx && k !== spkIdx).concat(reach.map(headBox));
  // two-shots fit every listed actor, including the walk start of anyone entering (they are drawn there first)
  const allBox = boxes.concat(reach.map(headBox)).reduce(unionBox, focusBox);
  const ladder = [zoom, ...[...new Set(Object.values(SHOT_ZOOM))].filter(z => z < zoom).sort((a, b) => b - a)];
  for (const z of ladder) {
    if (stage.shot === 'two') { const r = fitCam(z, cx, cy, allBox); if (r) return r; }
    const r = frameClean(z, cx, cy, keepBox, otherBoxes); if (r) return r;
  }
  // A shot that cannot hold the whole group inside the 8% safe margin still must not slice a bystander at
  // the frame edge (the case the two ladders above exist to avoid): three parlor seats span most of the
  // 1280 px stage, so a three-person shot can never keep that margin, and the focus-only fallback below used
  // to cut the far-right actor out of the two-shot entirely. Retry the group framing edge-to-edge first.
  for (const z of ladder) { const r = fitCam(z, cx, cy, allBox, 0); if (r) return r; }
  for (const z of ladder) { const r = fitCam(z, cx, cy, keepBox) || fitCam(z, cx, cy, focusBox); if (r) return r; }  // previous behaviour
  const hw = 640 / zoom, hh = 360 / zoom;
  if (stage.shot === 'wide') return {zoom, cx: clamp(cx, hw, 1280 - hw), cy: clamp(cy, hh, 720 - hh)};
  return {zoom: 1.0, cx: 640, cy: 360};
}
const SAFE_MARGIN = 0.08, DRIFT_MAX = 1.035, SHAKE_PAD = 5;
const unionBox = (a, b) => ({x0: Math.min(a.x0, b.x0), x1: Math.max(a.x1, b.x1), y0: Math.min(a.y0, b.y0), y1: Math.max(a.y1, b.y1)});
function edgeSafe(r, boxes) {
  const ez = r.zoom * DRIFT_MAX, sx = 640 / ez * (1 - 2 * SAFE_MARGIN) - SHAKE_PAD, vw = 640 / r.zoom + SHAKE_PAD;
  return boxes.every(b => (b.x0 >= r.cx - sx && b.x1 <= r.cx + sx) || b.x1 <= r.cx - vw || b.x0 >= r.cx + vw);
}
function frameClean(zoom, cx, cy, focusBox, others) {
  const r = fitCam(zoom, cx, cy, focusBox);
  if (!r || edgeSafe(r, others)) return r;
  const cands = [];
  for (const b of others) {
    const ru = fitCam(zoom, cx, cy, unionBox(focusBox, b)); if (ru) cands.push(ru);  // bring them fully in
    const vw = 640 / zoom + SHAKE_PAD + 2;                                         // or push them fully out
    for (const ncx of [b.x0 - vw, b.x1 + vw]) { const rs = fitCam(zoom, ncx, r.cy, focusBox); if (rs) cands.push(rs); }
  }
  return cands.filter(c => edgeSafe(c, others)).sort((p, q) => Math.abs(p.cx - cx) - Math.abs(q.cx - cx))[0] || null;
}
function headBox(h) {
  const s = h.s || BODY_SCALE;  // head (incl. hats) down through the torso
  return {x0: h.headX - 56 * s, x1: h.headX + 56 * s, y0: h.headY - 72 * s, y1: h.headY + 124 * s};
}
function fitCam(zoom, cx, cy, box, margin = SAFE_MARGIN) {
  const ez = zoom * DRIFT_MAX, hw = 640 / ez, hh = 360 / ez;
  const sx = hw - 2 * hw * margin - SHAKE_PAD, sy = hh - 2 * hh * margin - SHAKE_PAD;
  if (box.x1 - box.x0 > 2 * sx || box.y1 - box.y0 > 2 * sy) return null;
  cx = clamp(cx, box.x1 - sx, box.x0 + sx); cy = clamp(cy, box.y1 - sy, box.y0 + sy);
  cx = clamp(cx, 640 / zoom, 1280 - 640 / zoom); cy = clamp(cy, 360 / zoom, 720 - 360 / zoom);
  const ok = box.x0 >= cx - sx - 0.5 && box.x1 <= cx + sx + 0.5 && box.y0 >= cy - sy - 0.5 && box.y1 <= cy + sy + 0.5;
  return ok ? {zoom, cx, cy} : null;
}
// Keep a box inside the viewport of an already chosen shot: move the camera centre the least distance the box
// needs to fit, never past the frame the shot is cut from, and never more than keeps it centred when the box
// is wider than the viewport at this zoom.
function keepInShot(cam, drift, box) {
  const z = Math.max(0.2, cam.zoom * drift), vw = 640 / z - SHAKE_PAD, vh = 360 / z - SHAKE_PAD;
  const bx = (box.x0 + box.x1) / 2, by = (box.y0 + box.y1) / 2;
  let xlo = box.x1 - vw, xhi = box.x0 + vw;
  if (xlo > xhi) xlo = xhi = bx;
  let ylo = box.y1 - vh, yhi = box.y0 + vh;
  if (ylo > yhi) ylo = yhi = by;
  const cx = clamp(cam.cx, Math.max(xlo, Math.min(vw, 640)), Math.min(xhi, Math.max(1280 - vw, 640)));
  const cy = clamp(cam.cy, Math.max(ylo, Math.min(vh, 360)), Math.min(yhi, Math.max(720 - vh, 360)));
  return cx === cam.cx && cy === cam.cy ? cam : {...cam, cx, cy};
}

// ---------- end card ----------
// lt = seconds since the content ended. 0..END_HOLD is black (the closing bell rings at its start), then an
// END_CARD-second card: episode art dimmed, channel name, next story, and a subscribe button. The card wants
// clean episode art, not the thumbnail: cover.png already has the hook text burnt into it, so it would read
// as ghost lettering under the card's own type.
function drawEndCard(ctx, lt, bg) {
  ctx.save();
  ctx.fillStyle = '#060608'; ctx.fillRect(0, 0, W, H);
  if (lt < END_HOLD) { ctx.restore(); return; }
  const ct = Math.min(END_CARD, lt - END_HOLD);
  ctx.scale(K, K);
  ctx.globalAlpha = easeOut(ct / 0.6);
  if (bg) ctx.drawImage(bg, 0, 0, 1280, 720);
  ctx.fillStyle = 'rgba(6, 6, 12, 0.66)'; ctx.fillRect(0, 0, 1280, 720);
  ctx.textAlign = 'center'; ctx.textBaseline = 'middle'; ctx.lineJoin = 'round';
  ctx.font = '64px ArchivoBlack';
  ctx.strokeStyle = '#0B0A0D'; ctx.lineWidth = 12; ctx.strokeText('BEYOND THE PAGES', 640, 190);
  ctx.fillStyle = '#F6EFDF'; ctx.fillText('BEYOND THE PAGES', 640, 190);
  const next = timeline.next_title ? String(timeline.next_title) : null;
  ctx.font = '24px ArchivoBlack'; ctx.fillStyle = 'rgba(246, 239, 223, 0.85)';
  ctx.fillText('NEXT STORY', 640, 300);
  ctx.font = '40px ArchivoBlack'; ctx.fillStyle = '#FFD23F';
  ctx.fillText(next || 'More stories from the old pages', 640, 350);
  // subscribe button, easing in and gently pulsing
  const pulse = 1 + 0.03 * Math.sin(ct * 4);
  ctx.save(); ctx.translate(640, 500); ctx.scale(pulse, pulse);
  ctx.fillStyle = '#F2453D'; ctx.strokeStyle = '#0B0A0D'; ctx.lineWidth = 6;
  ctx.beginPath(); ctx.roundRect(-160, -40, 320, 80, 40); ctx.fill(); ctx.stroke();
  ctx.font = '36px ArchivoBlack'; ctx.fillStyle = '#FFFFFF'; ctx.fillText('SUBSCRIBE', 0, 2);
  ctx.restore();
  ctx.font = '22px Nunito'; ctx.fillStyle = 'rgba(246, 239, 223, 0.8)';
  ctx.fillText('Ring the bell for the next story', 640, 610);
  ctx.restore();
}

// ---------- main ----------
async function main() {
  const artNames = ['opening', 'parlor', 'oak', 'farm', 'cemetery', 'bedroom', 'road'];
  const extra = fs.existsSync(path.join(EP_DIR, 'art')) ? fs.readdirSync(path.join(EP_DIR, 'art')).filter(n => n.endsWith('.png')).map(n => n.slice(0, -4)) : [];
  const arts = {};
  if (!COVER_MODE && fs.existsSync(path.join(EP_DIR, 'cover.png'))) arts.cover = await loadImage(path.join(EP_DIR, 'cover.png'));
  for (const name of new Set([...artNames, ...extra])) {
    const found = [path.join(EP_DIR, 'art', `${name}.png`), path.join(ROOT, 'production/art', `${name}.png`), path.join(ROOT, 'production/chapter-01/art', `${name}.png`)].find(p => fs.existsSync(p));
    if (found) arts[name] = await loadImage(found);
  }

  const outVideo = path.join(EP_DIR, argVal('--out', 'episode.mp4'));
  const masterAudio = path.join(EP_DIR, 'master_audio.m4a');
  const ffArgs = ['-nostdin', '-y', '-v', 'error',
    '-f', 'rawvideo', '-pix_fmt', 'rgba', '-s', `${W}x${H}`, '-r', String(FPS), '-i', 'pipe:0'];
  if (!CHUNK_MODE) ffArgs.push('-i', masterAudio);
  ffArgs.push('-map', '0:v:0');
  if (!CHUNK_MODE) ffArgs.push('-map', '1:a:0');
  ffArgs.push('-c:v', 'libx264', '-preset', 'medium', '-crf', '19', '-pix_fmt', 'yuv420p', '-threads', '3');
  if (!CHUNK_MODE) ffArgs.push('-c:a', 'copy');
  ffArgs.push('-t', String(CHUNK_MODE ? (END_FRAME - START_FRAME) / FPS : totalDuration), '-movflags', '+faststart', outVideo);
  const ff = COVER_MODE ? null : spawn(FFMPEG, ffArgs, {stdio: ['pipe', 'inherit', 'inherit']});

  const canvas = createCanvas(W, H);
  const ctx = canvas.getContext('2d');
  // Offscreen layer for a staged silhouette that is dissolving (silhouette + vanish). The solid mask is
  // composited here first, then the vanish alpha is applied to that one finished layer (see the actor loop).
  const silLayer = createCanvas(W, H);
  const silCtx = silLayer.getContext('2d');
  const stages = segments.map(stageFor);
  // entrances are planned a segment at a time, so the whole formation of walkers shares one distance and
  // duration and no walker is interpolated through another (see entryPlan)
  const entryPlans = stages.map((st, k) => entryPlan(st, segments[k].role,
    Math.max(0.2, (k + 1 < segments.length ? segments[k + 1].start : Number(timeline.total_duration)) - segments[k].start)));
  const segProps = propsFor(segments, stages);

  for (const seg of segments) {
    const ws = Array.isArray(seg.words) ? seg.words : [];
    seg.beats = [];
    for (const w of ws) {
      const clean = w.w.replace(/[^A-Za-z']/g, '');
      if (clean.length >= 4 && (!seg.beats.length || w.start - seg.beats[seg.beats.length - 1] > 0.6)) seg.beats.push(w.start);
    }
    // last spoken instant of the line: the clip end, or the last aligned word when that runs later. A
    // fade-out may not begin before this, so it can never dim the picture while the actor is still speaking.
    let lastWord = 0;
    for (const w of ws) lastWord = Math.max(lastWord, Number(w.end) || 0);
    seg.speechEnd = Math.max(Number(seg.end) || 0, lastWord);
  }
  // smoothed mouth envelope (attack fast, release slower) per segment
  for (const seg of segments) {
    const env = Array.isArray(seg.rms_24fps) ? seg.rms_24fps : [];
    let v = 0; seg.mouth = env.map(r => { const tgt = clamp(r * 1.25, 0, 1); v += (tgt - v) * (tgt > v ? 0.75 : 0.35); return v; });
  }

  function segAt(t) {
    for (let i = 0; i < segments.length; i++) {
      const nextStart = i + 1 < segments.length ? segments[i + 1].start : Infinity;
      if (t >= segments[i].start && t < nextStart) return i;
    }
    return t < segments[0].start ? 0 : segments.length - 1;
  }

  // ---- B4 coverage: every shot <= 3 s, cut at phrase/word boundaries, varied framing ----
  const MAX_SHOT = 2.9;
  const coverage = [];
  segments.forEach((seg, i) => {
    const st = stages[i];
    const segEnd = i + 1 < segments.length ? segments[i + 1].start : Number(timeline.total_duration);
    const ws = Array.isArray(seg.words) && seg.words.length ? seg.words : [];
    // candidate cut points: ends of words followed by punctuation get priority
    const cuts = [];
    let shotStart = seg.start;
    while (segEnd - shotStart > MAX_SHOT + 0.2) {
      const limit = shotStart + MAX_SHOT;
      let best = null;
      for (const w of ws) {
        if (w.end <= shotStart + 1.2 || w.end > limit) continue;
        const score = (/[.,!?;:—…]$/.test(w.w) ? 2 : 0) + (w.end - shotStart) / MAX_SHOT;
        if (!best || score > best.score) best = {t: w.end + 0.04, score};
      }
      const t = best ? best.t : limit;
      cuts.push(t); shotStart = t;
    }
    const bounds = [seg.start, ...cuts, segEnd];
    const speaker = seg.role;
    const others = st.actors.filter(a => a.role !== speaker).map(a => a.role);
    const base = st.shot || 'two';
    // framing cycle: authored shot -> reaction of a listener -> tighter on speaker -> wider
    const cycle = others.length
      ? [{shot: base, focus: st.focus || speaker}, {shot: 'single', focus: others[0], reaction: true},
         {shot: base === 'closeup' ? 'single' : 'closeup', focus: speaker},
         {shot: others.length > 1 ? 'wide' : 'two', focus: speaker},
         {shot: 'single', focus: others[others.length - 1], reaction: true}]
      : [{shot: base, focus: speaker}, {shot: base === 'closeup' ? 'single' : 'closeup', focus: speaker},
         {shot: 'wide', focus: speaker}, {shot: 'single', focus: speaker}];
    for (let k = 0; k + 1 < bounds.length; k++) {
      coverage.push({seg: i, start: bounds[k], end: bounds[k + 1], ...cycle[k % cycle.length]});
    }
  });
  const shotAt = t => {
    for (const c of coverage) if (t >= c.start && t < c.end) return c;
    return coverage[coverage.length - 1];
  };
  console.log(`[${path.basename(EP_DIR)}] coverage: ${coverage.length} shots, longest ${Math.max(...coverage.map(c => c.end - c.start)).toFixed(2)}s`);

  let cam = null, prevIdx = -1, camFrom = null, camSwitchT = 0, prevShot = null;
  const ANIM = new Map();
  const t0 = Date.now();
  console.log(`[${path.basename(EP_DIR)}] Rendering ${totalFrames} frames (${totalDuration.toFixed(2)}s @ ${FPS}fps, ${W}x${H})...`);

  let coverShot = null, coverFrame = -1;
  if (COVER_MODE) {
    const strong = ['terrified', 'fearful', 'angry', 'crying', 'surprised', 'grave', 'sad'];
    const cands = segments
      .map((sg, k) => ({k, sg, score: Number(sg.intensity ?? 0.6) + (strong.includes(emo(sg.emotion)) ? 0.5 : 0)
                        + (sg.stage && sg.stage.shot === 'closeup' ? 0.3 : 0)}))
      .filter(c => !['title', 'opening'].includes(c.sg.scene || 'parlor'))
      .sort((a, b) => b.score - a.score);
    const v = Number(COVER) || 0;
    const pick = cands[Math.floor(v / 2) % Math.max(1, cands.length)].sg;
    coverFrame = Math.round((pick.start + 0.6 * (pick.end - pick.start)) * FPS);
    coverShot = {shot: v % 2 === 0 ? 'closeup' : 'single', focus: pick.role, start: -1, end: 1e9, reaction: false};
    console.log(`[cover] variant ${v}: seg ${pick.index} ${pick.role} ${pick.emotion} (${coverShot.shot})`);
  }
  for (let fr = COVER_MODE ? Math.max(0, coverFrame - 12) : Math.max(0, START_FRAME - FPS); fr < (COVER_MODE ? coverFrame + 1 : END_FRAME); fr++) {
    const t = fr / FPS;
    if (TAIL > 0 && t >= CONTENT_END) { // black hold, then the end card (no story frames here)
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      drawEndCard(ctx, t - CONTENT_END, arts.opening || arts.parlor || arts.cover);
      if (fr >= START_FRAME && !ff.stdin.write(canvas.data())) await new Promise(r => ff.stdin.once('drain', r));
      continue;
    }
    const i = segAt(t);
    const seg = segments[i], stage = stages[i];
    const nextStart = i + 1 < segments.length ? segments[i + 1].start : Number(timeline.total_duration);
    const localT = t - seg.start, slotDur = Math.max(0.2, nextStart - seg.start), localP = clamp(localT / slotDur, 0, 1);
    const speaking = t >= seg.start && t <= seg.end;
    const mouth = speaking && seg.mouth.length ? seg.mouth[clamp(Math.floor(localT * FPS), 0, seg.mouth.length - 1)] : 0;
    const scene = seg.scene || 'parlor', mood = seg.mood || 'warm', effect = seg.effect || 'none';
    const e = emo(seg.emotion), inten = Number(seg.intensity ?? 0.6);
    const sameScene = i > 0 && (segments[i - 1].scene || 'parlor') === scene;
    const transition = stage.transition || (sameScene ? 'cut' : 'fade');

    // actors first pass for head positions (no drawing). A walker/runner is not at its mark yet while it is
    // entering, so the shot is computed from where the actor is actually drawn -- otherwise the speaker's
    // entrance is framed on the mark and the speaker themself is missing from the shot.
    const heads = stage.actors.map((a, k) => {
      const rig = poseRig(a.pose, a.scale * tallFor(a.role), a.facing, t, a.seed, false, 0, inten);
      const hx = (a.pose === 'walk' || a.pose === 'run')
        ? entryTravel(a, localT, slotDur, speaking && a.role === seg.role, entryPlans[i][k]).x : a.x;
      return {headX: hx + rig.shoulder[0] * 1.15, headY: a.y + rig.shoulder[1] - 36 * a.scale * tallFor(a.role),
              s: a.scale * tallFor(a.role)};
    });
    const cov = COVER_MODE ? coverShot : shotAt(t);
    // walkers/runners are drawn from a start mark behind their destination: frame that point too, using the
    // same formation distances the walk itself uses
    const reach = stage.actors.map((a, k) => ({a, k})).filter(({a}) => a.pose === 'walk' || a.pose === 'run').map(({a, k}) => {
      const en = entryPlans[i][k];
      const sx = a.x - a.facing * (en ? en.dist : entryDist(a, speaking && a.role === seg.role));
      return {headX: sx, headY: a.y - 36 * a.scale * tallFor(a.role), s: a.scale * tallFor(a.role)};
    });
    const target = shotTarget({...stage, shot: cov.shot, focus: cov.focus, speaker: seg.role}, heads, reach);
    if (cov !== prevShot) { camSwitchT = t; prevShot = cov; prevIdx = i; }
    cam = {...target};  // hard cut between coverage shots
    if (COVER_MODE) { // thumbnail composition: subject on the left third, room for the hook on the right
      const fh = heads[Math.max(0, stage.actors.findIndex(a => a.role === cov.focus))];
      if (fh) cam.cx = clamp(fh.headX + 250 / cam.zoom, 640 / cam.zoom, 1280 - 640 / cam.zoom);
    }
    const shotP = clamp((t - cov.start) / Math.max(0.3, cov.end - cov.start), 0, 1);
    // each shot has its own slow move: push in on speaker, slight pull on reactions
    const drift = cov.reaction ? 1.03 - 0.03 * easeInOut(shotP) : 1 + 0.035 * easeInOut(shotP);
    // Final say on framing: a line is never delivered with its speaker clipped by the viewport. The shot is
    // chosen from the staged marks (and the runners' start marks), so a speaker still walking in, or a zoom
    // fitted around a listener, can leave their head and torso outside the frame; nudge the shot onto them
    // until they fit. The shot's own focus target is held in frame with them: the coverage cycle frames a
    // listener while the speaker talks (and the speaker while a listener reacts), and a nudge that rescued
    // one must not push the other off the edge. (Covers compose the subject off-centre, so a cover is left alone.)
    const spkIdx = speaking ? stage.actors.findIndex(a => a.role === seg.role) : -1;
    if (!COVER_MODE && spkIdx >= 0 && heads[spkIdx]) {
      let keep = headBox(heads[spkIdx]);
      const fkIdx = stage.actors.findIndex(a => a.role === cov.focus);
      if (fkIdx >= 0 && fkIdx !== spkIdx && heads[fkIdx]) {
        const both = unionBox(keep, headBox(heads[fkIdx]));
        const z = Math.max(0.2, cam.zoom * drift);  // widen the kept area to both only if this framing holds them
        if (both.x1 - both.x0 <= 2 * (640 / z - SHAKE_PAD) && both.y1 - both.y0 <= 2 * (360 / z - SHAKE_PAD)) keep = both;
      }
      cam = keepInShot(cam, drift, keep);
    }
    let shakeX = 0, shakeY = 0;
    if ((mood === 'storm' && Math.sin(t * 4.7) > 0.93) || effect === 'impact' || (e === 'angry' && inten > 0.8 && speaking)) {
      shakeX = Math.sin(t * 67) * 4.5; shakeY = Math.cos(t * 53) * 3.2;
    }

    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, W, H);
    ctx.save();
    ctx.scale(K, K);
    const z = cam.zoom * drift;
    ctx.translate(640 + shakeX, 360 + shakeY); ctx.scale(z, z); ctx.translate(-cam.cx, -cam.cy);

    const bg = scene === 'title' ? (arts.cover || arts.opening || arts.parlor) : (arts[scene] || arts.parlor);
    if (scene === 'title') {  // title card: the cover, slowly pushing in while the hook is spoken
      ctx.restore(); ctx.save(); ctx.scale(K, K);
      const tz = 1 + 0.06 * easeInOut(localP);
      ctx.translate(640, 360); ctx.scale(tz, tz); ctx.translate(-640, -360);
    }
    ctx.drawImage(bg, 0, 0, 1280, 720);
    if (scene === 'parlor') {
      const seat = LAYOUT.parlor.chairs.stool;  // the third seat is drawn into the set, under the mood tint
      drawParlorStool(ctx, seat[0], seat[1], LAYOUT.parlor.floor);
    }
    if (mood === 'night' && !['cemetery', 'bedroom', 'opening'].includes(scene)) {
      // daylight/sunset art turned to real night: cool multiply, darker sky band, pools of shadow
      ctx.save(); ctx.globalCompositeOperation = 'multiply';
      ctx.fillStyle = 'rgb(58, 70, 112)'; ctx.fillRect(0, 0, 1280, 720);
      ctx.restore();
      const sky = ctx.createLinearGradient(0, 0, 0, 420);
      sky.addColorStop(0, 'rgba(6, 10, 26, 0.72)'); sky.addColorStop(1, 'rgba(6, 10, 26, 0.18)');
      ctx.fillStyle = sky; ctx.fillRect(0, 0, 1280, 420);
      ctx.fillStyle = 'rgba(8, 12, 30, 0.28)'; ctx.fillRect(0, 0, 1280, 720);
    }
    else if (mood === 'storm' && scene !== 'opening') { ctx.fillStyle = 'rgba(10, 16, 38, 0.55)'; ctx.fillRect(0, 0, 1280, 720); }
    else if (mood === 'dusk' && scene !== 'oak') { ctx.fillStyle = 'rgba(46, 26, 52, 0.28)'; ctx.fillRect(0, 0, 1280, 720); }
    else if (mood === 'eerie') { ctx.fillStyle = 'rgba(18, 28, 48, 0.40)'; ctx.fillRect(0, 0, 1280, 720); }
    else if (mood === 'dawn') { ctx.fillStyle = 'rgba(255, 224, 175, 0.12)'; ctx.fillRect(0, 0, 1280, 720); }

    if (scene === 'parlor') { drawRain(ctx, t, 0.5, {x: 360, y: 70, w: 340, h: 300}); drawFireGlow(ctx, 110, 470, t, 110, 10); }
    else if (scene === 'cemetery') {
      // no open campfire in a graveyard at night: douse the plate's painted blaze in dark moods and keep the
      // warm hearth glow only for a daylight/dusk visit
      if (DARK_MOODS.has(mood)) drawDousedFire(ctx, 650, 500);
      else drawFireGlow(ctx, 660, 505, t, 105, 20);
    }
    else if (scene === 'oak' && mood !== 'dawn') {
      // the hermit's camp fire, lit in the stone ring the art paints at the far left (dimmed away from night)
      drawCampfire(ctx, 150, 552, t, DARK_MOODS.has(mood) ? 1 : 0.62);
    }
    else if (scene === 'bedroom') {
      // the plate is a moonlit night room; a warm/dawn/dusk scene gets a daylight window instead of midnight
      const daylit = !DARK_MOODS.has(mood);
      if (daylit) drawDaylightWindow(ctx, t, mood);
      if (!daylit || effect === 'rain') drawRain(ctx, t, mood === 'storm' ? 0.95 : 0.45, {x: 470, y: 130, w: 210, h: 225});
      const lg = ctx.createRadialGradient(845, 320, 12, 845, 320, 230 * (1 + Math.sin(t * 15) * 0.08));
      lg.addColorStop(0, 'rgba(255, 200, 95, 0.32)'); lg.addColorStop(1, 'rgba(255, 140, 45, 0)');
      ctx.fillStyle = lg; ctx.fillRect(550, 80, 620, 500);
    }

    // fog sits behind the actors so it doesn't wash out their white bodies (listeners looked grey)
    if (mood === 'eerie' || effect === 'mist' || effect === 'apparition' || (scene === 'cemetery' && mood === 'storm')) drawMist(ctx, t, 0.13);
    const drawnHeads = {};
    if (scene !== 'opening' && scene !== 'title') {
      drawProps(ctx, segProps[i], (LAYOUT[scene] || LAYOUT.road).floor, t);
      // depth sort: lower feet drawn last
      const order = stage.actors.map((a, k) => k).sort((p, q) => stage.actors[p].y - stage.actors[q].y);
      for (const k of order) {
        const a = stage.actors[k];
        const isSpeaker = a.role === seg.role && speaking;
        const ghost = effect === 'apparition' && a.role === 'crowe';
        // 'vanish' dissolves the actor away across the line. The ramp is keyed to the line's own duration
        // (seg.start..seg.end), not to the whole slot -- which also holds the trailing pause -- so the spirit
        // is gone by the last word instead of only fading inside the pause: the old ramp began at 55% of the
        // slot and still left every sampled frame of the segment a 75-85% opaque ghost.
        const lineDur = Math.max(0.2, (Number(seg.end) || 0) - seg.start);
        const vanishA = a.pose === 'vanish'
          ? 1 - easeInOut(clamp((localT / lineDur - 0.35) / 0.65, 0, 1)) : 1;
        // walkers/runners travel into their mark over the line instead of stepping in place: a listener takes
        // its time, a speaker's entrance is short (see entryTravel) so the speaker is visible from frame one
        let ax = a.x, apose = a.pose, afacing = a.facing;
        if (a.pose === 'walk' || a.pose === 'run') {
          const travel = entryTravel(a, localT, slotDur, isSpeaker, entryPlans[i][k]);
          ax = travel.x;
          if (travel.done) apose = isSpeaker ? 'talk' : 'idle';
        }
        // persistent per-character state: continuity across lines within a scene
        let st = ANIM.get(a.role);
        const snap = !st || st.scene !== scene || st.lastT < t - 0.5;
        if (snap) { st = {scene, x: ax, face: null, gaze: [0, 0], rig: null}; ANIM.set(a.role, st); }
        st.snap = snap; st.lastT = t; st.scene = scene;
        const fixedPose = ['walk', 'run', 'seated', 'vanish'].includes(apose);
        // Same scene, new mark: walk there rather than teleport, but never drag the actor across the room
        // while the camera cuts between coverage shots -- a world X that changes mid-segment is what made Ben
        // stand on Jack in the wide frame and land on the far armchair in the two-shot of the same line. A
        // small shift settles inside SLOT_SETTLE, before the first framing cut can be reached; a big one is
        // not a step but a re-blocking, and belongs on the cut itself.
        if (!snap && !fixedPose && Math.abs(ax - st.x) > 24) {
          const dist = Math.abs(ax - st.x);
          if (dist > SLOT_SNAP) {
            st.x = ax;
          } else {
            const step = Math.max(230 / FPS, dist / (SLOT_SETTLE * FPS));
            const dir = Math.sign(ax - st.x);
            st.x += dir * Math.min(step, dist);
            apose = 'walk'; afacing = dir;
          }
        } else st.x = ax;
        // face whoever is talking (speaker faces the nearest listener)
        const speakerA = stage.actors.find(b => b.role === seg.role);
        const others = stage.actors.filter(b => b.role !== a.role);
        let lookAt = null;
        if (a.role !== seg.role && speakerA) lookAt = speakerA;
        else if (others.length) lookAt = others.reduce((m, b) => Math.abs(b.x - a.x) < Math.abs(m.x - a.x) ? b : m, others[0]);
        if (lookAt && apose !== 'walk' && apose !== 'run' && apose !== 'vanish' && Math.abs(lookAt.x - st.x) > 30) {
          afacing = Math.sign(lookAt.x - st.x);
        }
        // gaze: toward the person they attend to, small saccades; lone speakers glance at camera
        let gx = 0, gy = 0;
        if (lookAt) { gx = clamp((lookAt.x - st.x) / 300, -1, 1); gy = clamp(((lookAt.y - 220) - (a.y - 220)) / 400, -0.6, 0.6); }
        const sac = Math.floor(t / 1.6 + hash(a.seed) * 3);
        gx += (hash(sac * 7.3 + a.seed) - 0.5) * 0.35; gy += (hash(sac * 3.1 + a.seed) - 0.5) * 0.25;
        if (a.emotion === 'fearful' || a.emotion === 'terrified') gx += Math.sin(t * 3.1 + a.seed) * 0.35; // darting eyes
        st.gaze = snap ? [gx, gy] : smoothVal(st.gaze, [gx, gy], 0.25);
        // expressions ease over ~0.2 s; speakers' intensity rises with loudness
        const liveInten = isSpeaker ? clamp(inten + (mouth - 0.4) * 0.25, 0, 1) : inten * 0.8;
        const ft = faceTarget(a.emotion, liveInten);
        if (snap || !st.face) st.face = ft;
        else for (const key of Object.keys(ft)) st.face[key] += (ft[key] - st.face[key]) * 0.22;
        // listeners nod now and then while someone talks calmly
        const calm = !['angry', 'terrified', 'fearful', 'crying'].includes(e);
        const nodWin = hash(Math.floor(t / 2.7) * 5.1 + a.seed) > 0.62;
        const nod = !isSpeaker && speaking && calm && nodWin ? Math.max(0, Math.sin((t % 2.7) * 5.5)) : 0;
        // A staged silhouette that is dissolving must fade as one shape. Draw the figure into an offscreen
        // layer, reduce it to a solid black mask there, and composite that single layer with the vanish alpha.
        // Fading a filtered figure straight into the scene let the dark overlay and the white base drawing
        // lose opacity on different steps, so the stranger's living face surfaced in the middle of the fade.
        const silVanish = a.silhouette && apose === 'vanish';
        if (a.silhouette && !silVanish) { ctx.save(); ctx.filter = 'brightness(0.06) contrast(1.2)'; }
        const charArgs = {...a, x: st.x, pose: apose, facing: afacing, inten, speaking: isSpeaker, mouth, t,
          // in the firelit oak night the readable rim is the fire's own colour rather than the plain ivory one
          rim: DARK_MOODS.has(mood) && !a.silhouette ? (scene === 'oak' ? RIM_FIRE : RIM_COL) : null,
          beats: isSpeaker ? seg.beats : null, face: st.face, gaze: st.gaze, state: st, nod,
          question: isSpeaker && /\?["'”]?$/.test(seg.text.trim()) && localT > (seg.end - seg.start) * 0.55,
          emphatic: isSpeaker && (inten >= 0.75 || ['angry', 'excited', 'terrified'].includes(e)),
          alpha: (ghost ? 0.7 * (1 - 0.4 * localP) : 1) * vanishA * (a.silhouette ? 0.92 : 1)};
        if (apose === 'run') { // motion blur: fading after-images trailing the runner + speed lines
          for (const [k2, ga] of [[2, 0.12], [1, 0.24]]) {
            drawCharacter(ctx, {...charArgs, x: st.x - afacing * 20 * k2 * a.scale, t: t - k2 * 1.5 / FPS,
                                state: null, speaking: false, alpha: charArgs.alpha * ga});
          }
          ctx.save(); ctx.strokeStyle = 'rgba(40, 34, 44, 0.35)'; ctx.lineWidth = 2.2 * a.scale; ctx.lineCap = 'round';
          for (let q = 0; q < 3; q++) {
            const ly = a.y - (70 + q * 52) * a.scale, ph = (t * 6 + q * 0.37) % 1;
            const x0 = st.x - afacing * (58 + q * 10 + ph * 20) * a.scale, len = (40 + q * 14) * a.scale;
            ctx.beginPath(); ctx.moveTo(x0, ly); ctx.lineTo(x0 - afacing * len, ly); ctx.stroke();
          }
          ctx.restore();
        }
        if (silVanish) {
          // draw the figure opaque on its own layer, then keep only its shape in solid black
          silCtx.setTransform(1, 0, 0, 1, 0, 0);
          silCtx.clearRect(0, 0, W, H);
          silCtx.globalAlpha = 1;
          const camM = ctx.getTransform();
          silCtx.setTransform(camM.a, camM.b, camM.c, camM.d, camM.e, camM.f);
          const silHead = drawCharacter(silCtx, {...charArgs, alpha: 1});
          silCtx.setTransform(1, 0, 0, 1, 0, 0);
          silCtx.globalAlpha = 1;
          silCtx.globalCompositeOperation = 'source-in';
          silCtx.fillStyle = '#000';
          silCtx.fillRect(0, 0, W, H);
          silCtx.globalCompositeOperation = 'source-over';
          // one opaque silhouette layer, faded once by the vanish ramp
          ctx.save();
          ctx.setTransform(1, 0, 0, 1, 0, 0);
          ctx.globalAlpha = clamp(charArgs.alpha, 0, 1);
          ctx.drawImage(silLayer, 0, 0);
          ctx.restore();
          drawnHeads[a.role] = silHead;
        } else {
          drawnHeads[a.role] = drawCharacter(ctx, charArgs);
        }
        if (a.silhouette && !silVanish) { ctx.restore(); }
      }
    }
    if ((mood === 'storm' || effect === 'rain') && !['parlor', 'bedroom', 'opening'].includes(scene)) drawRain(ctx, t, mood === 'storm' ? 0.9 : 0.6);
    if (mood === 'storm' && Math.sin(t * 4.7) > 0.93) { ctx.fillStyle = 'rgba(215, 235, 255, 0.26)'; ctx.fillRect(0, 0, 1280, 720); }
    // The pit itself is only in shot in the wide framings, but its light is on the whole camp: a faint warm
    // flicker over the plate keeps the oak night reading as firelit in the tighter shots too.
    if (scene === 'oak' && mood !== 'dawn') {
      const fl = Math.max(0, (DARK_MOODS.has(mood) ? 0.055 : 0.03) + 0.025 * Math.sin(t * 11.3) + 0.015 * Math.sin(t * 23.9));
      const fg = ctx.createRadialGradient(150, 540, 30, 150, 540, 1120);
      fg.addColorStop(0, `rgba(255, 170, 74, ${fl})`);
      fg.addColorStop(0.5, `rgba(255, 140, 52, ${fl * 0.5})`);
      fg.addColorStop(1, 'rgba(255, 118, 34, 0)');
      ctx.fillStyle = fg; ctx.fillRect(0, 0, 1280, 720);
    }
    ctx.restore();

    // vignette (stronger on closeups)
    const vig = ctx.createRadialGradient(W / 2, H / 2, H * 0.38, W / 2, H / 2, W * 0.66);
    vig.addColorStop(0, 'rgba(0,0,0,0)'); vig.addColorStop(1, `rgba(8,10,16,${stage.shot === 'closeup' ? 0.5 : 0.32})`);
    ctx.fillStyle = vig; ctx.fillRect(0, 0, W, H);

    // transitions
    // A fade-in from black covers the composited frame -- set and actors together. Painted under the actors
    // (where it used to sit) it darkened only the room, so a white head and its dark outline floated on a
    // black field for the opening third of a second of a faded-in line.
    if (transition === 'fade' && localT < FADE_IN && i > 0) {
      ctx.fillStyle = `rgba(6,6,10,${1 - easeOut(localT / FADE_IN)})`; ctx.fillRect(0, 0, W, H);
    }
    if (transition === 'flash' && localT < 0.22) { ctx.fillStyle = `rgba(235,242,255,${0.85 * (1 - localT / 0.22)})`; ctx.fillRect(0, 0, W, H); }
    // fade-out ends exactly at the next line's start and lives only in the trailing silence: it may not begin
    // before this line's final spoken word is over (seg.speechEnd, see the pre-pass) and it is capped to the
    // pause before the next line, so the picture is never dimmed mid-speech.
    const tailFade = i + 1 < segments.length && (stages[i + 1].transition || ((segments[i + 1].scene || 'parlor') === scene ? 'cut' : 'fade')) === 'fade';
    const outDur = tailFade ? Math.max(0, Math.min(FADE_OUT, nextStart - seg.speechEnd)) : 0;
    const fadeOutA = outDur > 0.05 ? clamp((t - (nextStart - outDur)) / outDur, 0, 1) : 0;
    if (fadeOutA > 0) { ctx.fillStyle = `rgba(6,6,10,${easeInOut(fadeOutA)})`; ctx.fillRect(0, 0, W, H); }

    if (COVER_MODE) {
      if (fr === coverFrame) {
        const head = drawnHeads[cov.focus] || heads[Math.max(0, stage.actors.findIndex(a => a.role === cov.focus))] || {headX: 640};
        const onScreenX = (head.headX - cam.cx) * cam.zoom * drift + 640;
        drawCoverText(ctx, onScreenX > 640, Number(COVER) || 0);
        const out = path.join(EP_DIR, argVal('--out', `cover_v${COVER}.png`));
        fs.writeFileSync(out, await canvas.encode('png'));
        console.log(`[cover] wrote ${out}`);
      }
      continue;
    }
    if (i === 0 && !(scene === 'title' && arts.cover)) drawOpeningHookTitle(ctx, localT, slotDur);
    // the caption leaves with the picture: a fade-out that has gone dark must not leave the outgoing line
    // floating on a black frame (that reads as the actor still speaking over black). It is placed above the
    // ground the standing actors are on, so a tall figure's feet never cross the words (see drawSubtitle);
    // seated actors sit on their chairs, not on the floor, so they place no constraint. Each scene uses one
    // floor line, so the line stays put for the whole scene instead of drifting between shots.
    const groundY = Math.min(...stage.actors.filter(a => a.pose !== 'seated').map(a => a.y * K));
    drawSubtitle(ctx, t, 1 - easeInOut(fadeOutA), Number.isFinite(groundY) ? groundY : null);
    if (t > CONTENT_END - 0.8) { ctx.fillStyle = `rgba(10, 10, 14, ${clamp((t - (CONTENT_END - 0.8)) / 0.8, 0, 1)})`; ctx.fillRect(0, 0, W, H); }

    if (fr >= START_FRAME && !ff.stdin.write(canvas.data())) await new Promise(r => ff.stdin.once('drain', r));
    if (fr > 0 && fr % (FPS * 30) === 0) {
      const el = (Date.now() - t0) / 1000;
      console.log(`[${path.basename(EP_DIR)}] ${fr}/${totalFrames} (${(fr / totalFrames * 100).toFixed(0)}%, ${(fr / el).toFixed(1)} fps)`);
    }
  }
  if (COVER_MODE) return;
  ff.stdin.end();
  await new Promise((res, rej) => ff.on('close', c => c === 0 ? res() : rej(new Error(`ffmpeg exited ${c}`))));
  const mb = (fs.statSync(outVideo).size / 1048576).toFixed(2);
  console.log(`[${path.basename(EP_DIR)}] DONE ${outVideo} (${mb} MB, ${totalDuration.toFixed(2)}s) in ${((Date.now() - t0) / 1000).toFixed(1)}s`);
}

main().catch(err => { console.error(err); process.exit(1); });
