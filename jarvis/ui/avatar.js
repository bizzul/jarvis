// Il personaggio 3D della flirt mode: un modello VRM che respira, guarda chi ha davanti, muove la bocca
// con la voce di Jarvis e fa le pose che Jarvis le chiede (evento «avatar» dal server).
// Caricato solo quando serve: la pagina normale non scarica né questo file né le librerie 3D.
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { VRMLoaderPlugin, VRMUtils } from '@pixiv/three-vrm';

// Inquadrature: [posizione della camera, punto guardato], in metri (il personaggio ha i piedi a quota 0).
const VIEWS = {
  full: [[0, 0.95, 3.9], [0, 0.86, 0]],
  bust: [[0, 1.3, 1.75], [0, 1.24, 0]],
  face: [[0, 1.42, 0.95], [0, 1.4, 0]],
  legs: [[0, 0.55, 2.3], [0, 0.5, 0]],
  hips: [[0, 0.82, 1.15], [0, 0.78, 0]],
  feet: [[0, 0.28, 1.25], [0, 0.2, 0.25]],
};

// Yume (BanchouForte): i vestiti sono mesh a parte. Il corpo, i capelli e le unghie restano sempre.
// alt = l'altro completo (pantaloni, leggings): nascosto, se no sta sopra la gonna.
// Chiavi = nome del nodo O della mesh dopo il carico (Three a volte tiene il nome mesh, es. punk.shirt.002).
const WEAR = {
  dressed: new Set(['outer', 'choker', 'jewel']),
  underwear: new Set(['underwear', 'choker', 'jewel', 'nipple']),
  nude: new Set(['jewel', 'nipple', 'bare']),
  kink: new Set(['jewel', 'nipple', 'bare', 'kink', 'choker']),
};

// Nome del pezzo → cosa è. Three toglie i punti (punk.shirt.flat → punkshirtflat): si confronta la forma “liscia”.
function tagOf(...names) {
  for (const raw of names) {
    if (!raw) continue;
    const name = String(raw).replace(/[._\-\s]/g, '').toLowerCase();
    if (/harness|plugtail|pupper/.test(name)) return 'kink';
    // la mesh dell'harness si chiama punkskirt (senza 001/002): non è la gonna
    if (/^punkskirt\d*$/.test(name) && !/^punkskirt00/.test(name)) return 'kink';
    if (/bikini|punkbottom/.test(name)) return 'underwear';
    if (/choker/.test(name)) return 'choker';
    if (/nipple/.test(name)) return 'nipple';
    if (/pubic|plane017/.test(name)) return 'bare';
    if (/earpiercing|piercingnavel|punkring|circle009|bodygen2001/.test(name)) return 'jewel';
    if (/pants|leggin/.test(name)) return 'alt';
    if (/glassespunk|plane005|headflower|pendant|punk(arm|boot|leg|shirt|netshirt|skirt)|flower|bandaid/.test(name)) return 'outer';
  }
  return '';
}

// Pose: rotazioni (x, y, z in radianti) delle ossa, scritte per un modello che guarda verso la camera.
// `anim(t, p)` aggiunge il movimento nel tempo; `dur` in secondi (0 = resta così finché non le si dice altro).
const DOWN = { leftUpperArm: [0, 0, -1.22], rightUpperArm: [0, 0, 1.22], leftLowerArm: [0, 0, -0.12], rightLowerArm: [0, 0, 0.12] };
const ACTIONS = {
  normal: { pose: {} },
  wave: { dur: 3.2, expr: { happy: 0.8 }, pose: { rightUpperArm: [0, 0, -0.75], rightLowerArm: [0, 0, -1.2] },
    anim: (t, p) => { p.rightLowerArm[2] += Math.sin(t * 9) * 0.35; p.head[2] = 0.12; } },
  spin: { dur: 2.2, expr: { happy: 0.6 }, pose: { leftUpperArm: [0, 0, -0.6], rightUpperArm: [0, 0, 0.6] },
    anim: (t, p, k) => { p.root = k * Math.PI * 2; } },
  dance: { dur: 9, expr: { happy: 0.7 }, pose: { leftUpperArm: [0, 0, -0.5], rightUpperArm: [0, 0, 0.5], leftLowerArm: [0, -1.1, 0], rightLowerArm: [0, 1.1, 0] },
    anim: (t, p) => {
      const s = Math.sin(t * 5.2), c = Math.cos(t * 5.2);
      p.hips[2] = s * 0.16; p.hips[1] = c * 0.22; p.spine[2] = -s * 0.14; p.chest[1] = -c * 0.2; p.head[2] = s * 0.1;
      p.leftUpperArm[2] += s * 0.35; p.rightUpperArm[2] += s * 0.35; p.bob = Math.abs(s) * 0.035;
      p.leftUpperLeg[2] = s * 0.07; p.rightUpperLeg[2] = s * 0.07;
    } },
  kiss: { dur: 2.6, expr: { blinkLeft: 1, ou: 0.9 }, pose: { rightUpperArm: [-1.0, 0, 0.55], rightLowerArm: [0, 2.1, 0], head: [0.05, 0, -0.08] },
    anim: (t, p, k) => { if (k > 0.5) { const o = (k - 0.5) * 2; p.rightLowerArm[1] -= o * 1.5; p.rightUpperArm[0] -= o * 0.3; } } },
  wink: { dur: 1.6, expr: { blinkLeft: 1, happy: 0.7 }, pose: { head: [0, 0, -0.16] } },
  bow: { dur: 2.6, pose: {}, anim: (t, p, k) => { const b = Math.sin(k * Math.PI); p.spine[0] = b * 0.55; p.chest[0] = b * 0.35; p.head[0] = b * 0.25; } },
  nod: { dur: 1.6, pose: {}, anim: (t, p) => { p.head[0] = Math.max(0, Math.sin(t * 8)) * 0.3; } },
  shake: { dur: 1.8, pose: {}, anim: (t, p) => { p.head[1] = Math.sin(t * 8) * 0.35; } },
  laugh: { dur: 2.6, expr: { happy: 1 }, pose: { head: [-0.18, 0, 0], rightUpperArm: [-0.6, 0, 0.9], rightLowerArm: [0, 1.9, 0] },
    anim: (t, p) => { p.chest[0] = Math.sin(t * 16) * 0.04; p.bob = Math.abs(Math.sin(t * 16)) * 0.012; } },
  shy: { expr: { relaxed: 0.8 }, pose: { head: [0.22, 0.3, 0.1], leftUpperArm: [-0.25, 0, -1.05], rightUpperArm: [-0.25, 0, 1.05], leftLowerArm: [0, -1.2, 0], rightLowerArm: [0, 1.2, 0], spine: [0, -0.15, 0] },
    anim: (t, p) => { p.hips[1] = Math.sin(t * 1.6) * 0.1; } },
  pose: { expr: { happy: 0.4 }, pose: { hips: [0, 0, 0.1], spine: [0, 0.12, -0.12], head: [0, -0.1, 0.1], rightUpperArm: [0.3, 0, 0.75], rightLowerArm: [0, 1.9, 0], leftUpperArm: [0, 0, -1.1], leftUpperLeg: [0, 0, 0.06] } },
  stretch: { dur: 3.6, expr: { relaxed: 1, blink: 0.9 }, pose: { leftUpperArm: [0, 0, 1.25], rightUpperArm: [0, 0, -1.25], leftLowerArm: [0, 0, 0.3], rightLowerArm: [0, 0, -0.3], spine: [-0.14, 0, 0], head: [-0.2, 0, 0] } },
  jump: { dur: 1.5, expr: { happy: 1 }, pose: { leftUpperArm: [0, 0, 0.9], rightUpperArm: [0, 0, -0.9] },
    anim: (t, p, k) => { p.bob = Math.max(0, Math.sin(k * Math.PI * 2)) * 0.22; p.leftLowerLeg[0] = p.rightLowerLeg[0] = Math.max(0, Math.sin(k * Math.PI * 2)) * 0.5; } },
  back: { pose: { head: [0, 0.75, 0], spine: [0, 0.2, 0] }, anim: (t, p) => { p.root = Math.PI; p.hips[2] = Math.sin(t * 1.4) * 0.05; } },
  sit: { view: 'full', pose: { leftUpperLeg: [-1.5, 0, 0.1], rightUpperLeg: [-1.5, 0, -0.1], leftLowerLeg: [1.45, 0, 0], rightLowerLeg: [1.45, 0, 0], leftUpperArm: [-0.25, 0, -1.1], rightUpperArm: [-0.25, 0, 1.1], leftLowerArm: [0, -0.5, 0], rightLowerArm: [0, 0.5, 0], spine: [0.06, 0, 0] },
    anim: (t, p) => { p.drop = 0.42; } },
  // seduta a terra, gambe distese verso la camera: i piedi in primo piano
  feet: { view: 'feet', expr: { happy: 0.5 }, pose: { leftUpperLeg: [-1.5, 0, 0.14], rightUpperLeg: [-1.5, 0, -0.14], leftUpperArm: [0.5, 0, -1.0], rightUpperArm: [0.5, 0, 1.0], spine: [-0.2, 0, 0], head: [0.25, 0, 0] },
    anim: (t, p) => { p.drop = 0.78; p.leftFoot[0] = Math.sin(t * 2.2) * 0.3; p.rightFoot[0] = Math.sin(t * 2.2 + 1.7) * 0.3; p.leftToes[0] = Math.sin(t * 5) * 0.3; p.rightToes[0] = Math.sin(t * 5 + 1) * 0.3; } },
  // in piedi, una gamba alzata verso la camera
  foot: { view: 'legs', expr: { happy: 0.5 }, pose: { rightUpperLeg: [-1.25, 0, 0], rightLowerLeg: [0.25, 0, 0], leftUpperArm: [0, 0, -0.9], rightUpperArm: [0, 0, 0.9], spine: [-0.1, 0, 0] },
    anim: (t, p) => { p.rightFoot[0] = Math.sin(t * 2.4) * 0.35; p.rightToes[0] = Math.sin(t * 5) * 0.3; p.hips[2] = Math.sin(t * 1.3) * 0.03; } },
  bend: { view: 'bust', expr: { relaxed: 0.5 }, pose: { spine: [0.55, 0, 0], chest: [0.32, 0, 0], head: [0.28, 0, 0], leftUpperArm: [0.35, 0, -0.35], rightUpperArm: [0.35, 0, 0.35] } },
  arch: { view: 'full', expr: { happy: 0.35 }, pose: { spine: [-0.28, 0, 0], chest: [-0.34, 0, 0], hips: [0.14, 0, 0.06], head: [0.18, 0, 0], leftUpperArm: [0.2, 0, -0.95], rightUpperArm: [0.2, 0, 0.95] },
    anim: (t, p) => { p.hips[1] = Math.sin(t * 1.4) * 0.06; } },
};
const BONES = ['hips', 'spine', 'chest', 'neck', 'head', 'leftUpperArm', 'rightUpperArm', 'leftLowerArm', 'rightLowerArm', 'leftHand', 'rightHand',
  'leftUpperLeg', 'rightUpperLeg', 'leftLowerLeg', 'rightLowerLeg', 'leftFoot', 'rightFoot', 'leftToes', 'rightToes'];
const EXPR = ['happy', 'relaxed', 'blinkLeft', 'blinkRight', 'ou', 'aa', 'blink'];

export const actions = Object.keys(ACTIONS), views = Object.keys(VIEWS);

export async function start(canvas, { url, headers = {}, face = () => ({}), onSlow = () => {} }) {
  const renderer = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: true, powerPreference: 'high-performance' });
  renderer.setPixelRatio(Math.min(devicePixelRatio || 1, 2));
  const scene = new THREE.Scene(), camera = new THREE.PerspectiveCamera(26, 1, 0.1, 30);
  scene.add(new THREE.AmbientLight(0xffffff, 1.5));
  const sun = new THREE.DirectionalLight(0xfff2e6, 2.2); sun.position.set(1, 2, 3); scene.add(sun);

  const loader = new GLTFLoader();
  loader.setRequestHeader(headers);
  loader.register((parser) => new VRMLoaderPlugin(parser));
  const gltf = await loader.loadAsync(url);
  const vrm = gltf.userData.vrm;
  if (!vrm) throw new Error('il file non è un modello VRM');
  VRMUtils.removeUnnecessaryVertices(gltf.scene);
  VRMUtils.combineSkeletons?.(gltf.scene);
  const old = vrm.meta?.metaVersion === '0';  // i modelli VRM 0 guardano dall'altra parte: si girano, e le rotazioni x e z cambiano segno
  if (old) VRMUtils.rotateVRM0(vrm);
  const flip = old ? -1 : 1;
  vrm.scene.traverse((o) => { o.frustumCulled = false; });
  scene.add(vrm.scene);
  const fitted = new THREE.Box3().setFromObject(vrm.scene);
  const tall = Math.max(0.3, fitted.max.y - fitted.min.y);
  vrm.scene.scale.setScalar(1.62 / tall);
  vrm.scene.position.y -= fitted.min.y * (1.62 / tall);
  // Dopo lo scale le spring del seno restano “tese” e ballano da sole: le spegniamo, e ricalcoliamo le altre.
  if (vrm.springBoneManager?.joints) {
    for (const joint of [...vrm.springBoneManager.joints]) {
      const n = `${joint.bone?.name || ''} ${joint.bone?.parent?.name || ''}`;
      if (/breast|bust|boob|oppai|tit/i.test(n)) vrm.springBoneManager.joints.delete(joint);
    }
  }
  vrm.springBoneManager?.setInitState?.();
  const wardrobe = [];  // pezzi di vestito trovati sul modello, con il loro tag
  const allMeshes = [];
  vrm.scene.traverse((o) => {
    if (!o.isMesh && !o.isSkinnedMesh) return;
    allMeshes.push(o.name);
    const tag = tagOf(o.name, o.parent?.name);
    if (tag) wardrobe.push({ obj: o, tag, name: o.name });
  });
  let wearing = 'dressed';
  function applyWear(name) {
    const show = WEAR[name];
    if (!show) return false;
    wearing = name;
    for (const { obj, tag } of wardrobe) obj.visible = show.has(tag);
    return true;
  }
  applyWear('dressed');
  // per controllo da browser: pezzi riconosciuti e nomi grezzi delle mesh
  console.info('jarvis avatar wardrobe', wardrobe.length, '/', allMeshes.length, allMeshes);
  const bones = Object.fromEntries(BONES.map((n) => [n, vrm.humanoid.getNormalizedBoneNode(n)]));
  const hipsY = bones.hips?.position.y || 0;
  const eyeAt = new THREE.Object3D(); scene.add(eyeAt);
  if (vrm.lookAt) vrm.lookAt.target = eyeAt;
  const has = (name) => !!vrm.expressionManager?.getExpression(name);

  let W = 0, H = 0, running = true, last = performance.now(), t = 0;
  let action = ACTIONS.normal, actionAt = 0, view = 'full', viewHold = '';
  const cur = Object.fromEntries(BONES.map((n) => [n, [0, 0, 0]]));
  const camPos = new THREE.Vector3(...VIEWS.full[0]), camAim = new THREE.Vector3(...VIEWS.full[1]);
  let root = 0, drop = 0, bob = 0, blinkAt = 2, blink = 0;
  const exprNow = Object.fromEntries(EXPR.map((n) => [n, 0]));
  const e = new THREE.Euler();
  let slowN = 0, frames = 0, slowTold = false;

  function size() {
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (w === W && h === H || !w || !h) return;
    W = w; H = h; renderer.setSize(w, h, false); camera.aspect = w / h; camera.updateProjectionMatrix();
  }

  function frame(now) {
    if (!running) return;
    requestAnimationFrame(frame);
    if (document.hidden) { last = now; return; }
    const raw = (now - last) / 1000, dt = Math.min(raw, 0.05); last = now; t += dt;
    // uno schermo che non ce la fa: lo si dice una volta sola, e la pagina torna alla costellazione
    if (++frames > 30 && frames < 330) { if (raw > 0.055) slowN++; if (frames === 329 && slowN > 150 && !slowTold) { slowTold = true; onSlow(); } }
    size();
    const f = face();
    const k = action.dur ? Math.min(1, (t - actionAt) / action.dur) : 0;
    if (action.dur && k >= 1) { action = ACTIONS.normal; actionAt = t; if (!viewHold) view = 'full'; }
    // posa voluta: braccia giù, più la posa dell'azione, più il suo movimento, più il respiro
    const p = Object.fromEntries(BONES.map((n) => [n, [...(action.pose[n] || DOWN[n] || [0, 0, 0])]]));
    p.root = 0; p.drop = 0; p.bob = 0;
    action.anim?.(t - actionAt, p, k);
    const breath = Math.sin(t * 1.5);
    // respiro leggero sul torace: se è marcato le spring del seno (anche residue) ripartono
    p.chest[0] += breath * 0.004; p.spine[0] += breath * 0.006;
    p.leftUpperArm[2] += breath * 0.008; p.rightUpperArm[2] -= breath * 0.008;
    p.hips[2] += Math.sin(t * 0.6) * 0.015; p.head[1] += Math.sin(t * 0.43) * 0.04; p.head[2] += Math.sin(t * 0.31) * 0.02;
    if (f.state === 'listening') { p.head[2] += 0.1; p.head[0] += 0.04; }
    if (f.state === 'thinking') { p.head[0] -= 0.08; p.head[1] += 0.18; }
    if (f.state === 'speaking') p.head[0] += Math.sin(t * 3.1) * 0.03 * (0.5 + (f.open || 0));
    const ease = 1 - Math.exp(-dt * 7);
    for (const n of BONES) {
      const b = bones[n]; if (!b) continue;
      const c = cur[n], w = p[n];
      for (let i = 0; i < 3; i++) c[i] += (w[i] - c[i]) * ease;
      b.quaternion.setFromEuler(e.set(c[0] * flip, c[1], c[2] * flip, 'XYZ'));
    }
    root += (p.root - root) * (action.dur ? 1 : ease); drop += (p.drop - drop) * ease; bob += (p.bob - bob) * Math.min(1, dt * 20);
    vrm.scene.rotation.y = (old ? Math.PI : 0) + root;
    bones.hips.position.y = hipsY - drop * hipsY + bob;
    // viso: palpebre, bocca con la voce, espressione dell'azione o del tono
    if (t > blinkAt) { blink = 1; blinkAt = t + 2.5 + Math.random() * 4; }
    blink = Math.max(0, blink - dt * 7);
    const want = { ...Object.fromEntries(EXPR.map((n) => [n, 0])), ...(action.expr || {}) };
    want.happy = Math.max(want.happy, (f.smile || 0) * 0.9, f.state === 'listening' ? 0.25 : 0);
    want.aa = Math.min(1, (f.open || 0) * 1.25);
    want.blink = Math.max(want.blink, blink > 0.5 ? 1 : blink * 2);
    for (const n of EXPR) {
      exprNow[n] += (want[n] - exprNow[n]) * Math.min(1, dt * (n === 'aa' || n === 'blink' ? 26 : 8));
      if (has(n)) vrm.expressionManager.setValue(n, exprNow[n]);
    }
    // camera: scivola verso l'inquadratura scelta; su uno schermo stretto si allontana quanto serve
    const [pos, aim] = VIEWS[view] || VIEWS.full, far = Math.max(1, 0.62 / (camera.aspect || 1));
    camPos.lerp(e2.set(pos[0], pos[1], aim[2] + (pos[2] - aim[2]) * far), 1 - Math.exp(-dt * 3));
    camAim.lerp(e3.set(...aim), 1 - Math.exp(-dt * 3));
    camera.position.copy(camPos); camera.lookAt(camAim);
    eyeAt.position.copy(camera.position);
    vrm.update(dt);
    renderer.render(scene, camera);
  }
  const e2 = new THREE.Vector3(), e3 = new THREE.Vector3();
  requestAnimationFrame(frame);

  const api = {
    // azione e inquadratura chieste da Jarvis; un'inquadratura data a mano resta finché non se ne chiede un'altra
    do(name, v, wear) {
      if (name && ACTIONS[name]) { action = ACTIONS[name]; actionAt = t; if (!v) { viewHold = ''; view = action.view || 'full'; } }
      if (v && VIEWS[v]) { view = v; viewHold = v === 'full' ? '' : v; }
      if (wear) applyWear(wear);
    },
    wear: applyWear,
    wearing: () => wearing,
    pieces: () => wardrobe.map(({ name, tag, obj }) => ({ name, tag, visible: obj.visible })),
    meshes: () => allMeshes.slice(),
    stop() { running = false; renderer.dispose(); VRMUtils.deepDispose(vrm.scene); if (window.__jarvisAvatar === api) delete window.__jarvisAvatar; },
  };
  window.__jarvisAvatar = api;
  return api;
}
