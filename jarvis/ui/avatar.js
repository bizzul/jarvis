// Il personaggio 3D della flirt mode: modello VRM con idle e gesti da clip VRMA (mocap),
// vestiti staccabili, sguardo verso la camera. Caricato solo quando serve.
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { VRMLoaderPlugin, VRMUtils } from '@pixiv/three-vrm';
import { VRMAnimationLoaderPlugin, createVRMAnimationClip } from '@pixiv/three-vrm-animation';

const VIEWS = {
  full: [[0, 0.95, 3.9], [0, 0.86, 0]],
  bust: [[0, 1.3, 1.75], [0, 1.24, 0]],
  face: [[0, 1.42, 0.95], [0, 1.4, 0]],
  legs: [[0, 0.55, 2.3], [0, 0.5, 0]],
  hips: [[0, 0.82, 1.15], [0, 0.78, 0]],
  feet: [[0, 0.28, 1.25], [0, 0.2, 0.25]],
};

const WEAR = {
  dressed: new Set(['outer', 'choker', 'jewel']),
  underwear: new Set(['underwear', 'choker', 'jewel', 'nipple']),
  nude: new Set(['jewel', 'nipple', 'bare']),
  kink: new Set(['jewel', 'nipple', 'bare', 'kink', 'choker']),
};

function tagOf(...names) {
  for (const raw of names) {
    if (!raw) continue;
    const name = String(raw).replace(/[._\-\s]/g, '').toLowerCase();
    if (/harness|plugtail|pupper/.test(name)) return 'kink';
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

// Clip VRMA (Shapeweld, uso libero): movimento mocap al posto delle pose “di legno”.
const CLIPS = {
  normal: { file: 'Male_Idle.vrma', loop: true },
  wave: { file: 'Wave.vrma', loop: false, expr: { happy: 0.8 } },
  bow: { file: 'Bow.vrma', loop: false },
  nod: { file: 'Nod_Yes.vrma', loop: false },
  shake: { file: 'Shake_No.vrma', loop: false },
  laugh: { file: 'Laugh.vrma', loop: false, expr: { happy: 1 } },
  dance: { file: 'samba_dancing.vrma', loop: true, expr: { happy: 0.7 } },
  shy: { file: 'Bashful.vrma', loop: true, expr: { relaxed: 0.8 } },
  pose: { file: 'Catwalk_Idle.vrma', loop: true, expr: { happy: 0.4 } },
  sit: { file: 'Sitting_Idle.vrma', loop: true },
};

// Solo per gesti che non hanno un clip: le ossa si muovono a mano.
const DOWN = { leftUpperArm: [0, 0, -1.22], rightUpperArm: [0, 0, 1.22], leftLowerArm: [0, 0, -0.12], rightLowerArm: [0, 0, 0.12] };
const POSES = {
  spin: { dur: 2.2, expr: { happy: 0.6 }, pose: { leftUpperArm: [0, 0, -0.6], rightUpperArm: [0, 0, 0.6] },
    anim: (t, p, k) => { p.root = k * Math.PI * 2; } },
  kiss: { dur: 2.6, expr: { blinkLeft: 1, ou: 0.9 }, pose: { rightUpperArm: [-1.0, 0, 0.55], rightLowerArm: [0, 2.1, 0], head: [0.05, 0, -0.08] },
    anim: (t, p, k) => { if (k > 0.5) { const o = (k - 0.5) * 2; p.rightLowerArm[1] -= o * 1.5; p.rightUpperArm[0] -= o * 0.3; } } },
  wink: { dur: 1.6, expr: { blinkLeft: 1, happy: 0.7 }, pose: { head: [0, 0, -0.16] } },
  stretch: { dur: 3.6, expr: { relaxed: 1, blink: 0.9 }, pose: { leftUpperArm: [0, 0, 1.25], rightUpperArm: [0, 0, -1.25], leftLowerArm: [0, 0, 0.3], rightLowerArm: [0, 0, -0.3], spine: [-0.14, 0, 0], head: [-0.2, 0, 0] } },
  jump: { dur: 1.5, expr: { happy: 1 }, pose: { leftUpperArm: [0, 0, 0.9], rightUpperArm: [0, 0, -0.9] },
    anim: (t, p, k) => { p.bob = Math.max(0, Math.sin(k * Math.PI * 2)) * 0.22; p.leftLowerLeg[0] = p.rightLowerLeg[0] = Math.max(0, Math.sin(k * Math.PI * 2)) * 0.5; } },
  back: { pose: { head: [0, 0.75, 0], spine: [0, 0.2, 0] }, anim: (t, p) => { p.root = Math.PI; p.hips[2] = Math.sin(t * 1.4) * 0.05; } },
  feet: { view: 'feet', expr: { happy: 0.5 }, pose: { leftUpperLeg: [-1.5, 0, 0.14], rightUpperLeg: [-1.5, 0, -0.14], leftUpperArm: [0.5, 0, -1.0], rightUpperArm: [0.5, 0, 1.0], spine: [-0.2, 0, 0], head: [0.25, 0, 0] },
    anim: (t, p) => { p.drop = 0.78; p.leftFoot[0] = Math.sin(t * 2.2) * 0.3; p.rightFoot[0] = Math.sin(t * 2.2 + 1.7) * 0.3; p.leftToes[0] = Math.sin(t * 5) * 0.3; p.rightToes[0] = Math.sin(t * 5 + 1) * 0.3; } },
  foot: { view: 'legs', expr: { happy: 0.5 }, pose: { rightUpperLeg: [-1.25, 0, 0], rightLowerLeg: [0.25, 0, 0], leftUpperArm: [0, 0, -0.9], rightUpperArm: [0, 0, 0.9], spine: [-0.1, 0, 0] },
    anim: (t, p) => { p.rightFoot[0] = Math.sin(t * 2.4) * 0.35; p.rightToes[0] = Math.sin(t * 5) * 0.3; p.hips[2] = Math.sin(t * 1.3) * 0.03; } },
  bend: { view: 'bust', expr: { relaxed: 0.5 }, pose: { spine: [0.55, 0, 0], chest: [0.32, 0, 0], head: [0.28, 0, 0], leftUpperArm: [0.35, 0, -0.35], rightUpperArm: [0.35, 0, 0.35] } },
  arch: { view: 'full', expr: { happy: 0.35 }, pose: { spine: [-0.28, 0, 0], chest: [-0.34, 0, 0], hips: [0.14, 0, 0.06], head: [0.18, 0, 0], leftUpperArm: [0.2, 0, -0.95], rightUpperArm: [0.2, 0, 0.95] },
    anim: (t, p) => { p.hips[1] = Math.sin(t * 1.4) * 0.06; } },
};

const BONES = ['hips', 'spine', 'chest', 'neck', 'head', 'leftUpperArm', 'rightUpperArm', 'leftLowerArm', 'rightLowerArm', 'leftHand', 'rightHand',
  'leftUpperLeg', 'rightUpperLeg', 'leftLowerLeg', 'rightLowerLeg', 'leftFoot', 'rightFoot', 'leftToes', 'rightToes'];
const EXPR = ['happy', 'relaxed', 'blinkLeft', 'blinkRight', 'ou', 'aa', 'blink'];

export const actions = [...new Set([...Object.keys(CLIPS), ...Object.keys(POSES), 'normal'])];
export const views = Object.keys(VIEWS);
export const build = 'b5';  // se in pagina non compare «personaggio b5», il browser ha ancora lo script vecchio

const yieldPaint = () => new Promise((r) => (typeof requestAnimationFrame === 'function' ? requestAnimationFrame(() => setTimeout(r, 0)) : setTimeout(r, 0)));

async function cachedBuffer(url, headers) {
  // seconda apertura: dal Cache API, senza riscaricare i ~300 MB
  try {
    const cache = await caches.open('jarvis-avatar');
    const hit = await cache.match(url);
    if (hit) return hit.arrayBuffer();
    const res = await fetch(url, { headers });
    if (!res.ok) throw new Error('modello non scaricato');
    cache.put(url, res.clone()).catch(() => {});
    return res.arrayBuffer();
  } catch {
    const res = await fetch(url, { headers });
    if (!res.ok) throw new Error('modello non scaricato');
    return res.arrayBuffer();
  }
}

export async function start(canvas, { url, headers = {}, face = () => ({}), onSlow = () => {} }) {
  const renderer = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: true, powerPreference: 'high-performance' });
  renderer.setPixelRatio(Math.min(devicePixelRatio || 1, 1.5));
  const scene = new THREE.Scene(), camera = new THREE.PerspectiveCamera(26, 1, 0.1, 30);
  scene.add(new THREE.AmbientLight(0xffffff, 1.5));
  const sun = new THREE.DirectionalLight(0xfff2e6, 2.2); sun.position.set(1, 2, 3); scene.add(sun);

  const loader = new GLTFLoader();
  loader.register((parser) => new VRMLoaderPlugin(parser));
  loader.register((parser) => new VRMAnimationLoaderPlugin(parser));
  const buf = await cachedBuffer(url, headers);
  await yieldPaint();
  const gltf = await loader.parseAsync(buf, '');
  await yieldPaint();
  const vrm = gltf.userData.vrm;
  if (!vrm) throw new Error('il file non è un modello VRM');
  VRMUtils.removeUnnecessaryVertices(gltf.scene);
  VRMUtils.combineSkeletons?.(gltf.scene);
  const old = vrm.meta?.metaVersion === '0';
  if (old) VRMUtils.rotateVRM0(vrm);
  const flip = old ? -1 : 1;
  vrm.scene.traverse((o) => { o.frustumCulled = false; });
  scene.add(vrm.scene);
  const fitted = new THREE.Box3().setFromObject(vrm.scene);
  const tall = Math.max(0.3, fitted.max.y - fitted.min.y);
  vrm.scene.scale.setScalar(1.62 / tall);
  vrm.scene.position.y -= fitted.min.y * (1.62 / tall);
  // seno: spegne le spring (c_breast_…) — dopo lo scale restano “caricate” e ballano da sole
  if (vrm.springBoneManager?.joints) {
    for (const joint of [...vrm.springBoneManager.joints]) {
      let b = joint.bone, hit = false;
      while (b) {
        if (/breast|bust|boob|oppai|tit/i.test(b.name || '')) { hit = true; break; }
        b = b.parent;
      }
      if (!hit) continue;
      try { if (joint.settings) { joint.settings.gravityPower = 0; joint.settings.stiffness = 1; joint.settings.dragForce = 1; } } catch {}
      if (vrm.springBoneManager.deleteJoint) vrm.springBoneManager.deleteJoint(joint);
      else vrm.springBoneManager.joints.delete(joint);
    }
  }
  try { vrm.springBoneManager?.setInitState?.(); } catch {}

  const wardrobe = [], allMeshes = [];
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

  // Prima solo l'idle: le altre clip arrivano in sottofondo, così compare subito.
  const animLoader = new GLTFLoader();
  animLoader.register((parser) => new VRMAnimationLoaderPlugin(parser));
  const mixer = new THREE.AnimationMixer(vrm.scene);
  const clipActs = {}, clipWait = {};
  async function ensureClip(name) {
    if (clipActs[name]) return clipActs[name];
    if (clipWait[name]) return clipWait[name];
    const spec = CLIPS[name];
    if (!spec) return null;
    clipWait[name] = (async () => {
      try {
        const g = await animLoader.loadAsync('/anim/' + spec.file);
        const anim = g.userData.vrmAnimations?.[0];
        if (!anim) return null;
        await yieldPaint();
        const clip = createVRMAnimationClip(anim, vrm);
        const act = mixer.clipAction(clip);
        act.setLoop(spec.loop ? THREE.LoopRepeat : THREE.LoopOnce, Infinity);
        if (!spec.loop) act.clampWhenFinished = true;
        clipActs[name] = act;
        return act;
      } catch (err) {
        console.warn('avatar clip', name, err);
        return null;
      } finally { delete clipWait[name]; }
    })();
    return clipWait[name];
  }
  await ensureClip('normal');

  let mode = 'clip', currentClip = null, pose = null, poseAt = 0, clipExpr = {}, playGen = 0;
  const FADE = 0.7;
  function fadeToClip(name) {
    const act = clipActs[name];
    if (!act) {
      // aspetta il clip senza tornare all'idle (evita il taglio secco)
      if (CLIPS[name]) {
        const gen = ++playGen;
        ensureClip(name).then((a) => { if (a && gen === playGen) fadeToClip(name); });
      }
      return false;
    }
    if (currentClip === act && act.isRunning()) return true;
    act.enabled = true;
    act.setEffectiveWeight(1);
    if (currentClip && currentClip !== act) {
      act.reset().play();
      currentClip.crossFadeTo(act, FADE, false);
    } else {
      act.reset().fadeIn(FADE).play();
    }
    currentClip = act;
    mode = 'clip';
    pose = null;
    clipExpr = CLIPS[name]?.expr || {};
    return true;
  }
  function playPose(name) {
    const p = POSES[name];
    if (!p) return false;
    playGen++;
    if (currentClip) { currentClip.fadeOut(FADE); currentClip = null; }
    mode = 'pose';
    pose = p;
    poseAt = t;
    clipExpr = p.expr || {};
    return true;
  }
  mixer.addEventListener('finished', (e) => {
    if (e.action === currentClip && mode === 'clip') fadeToClip('normal');
  });
  fadeToClip('normal');

  const bones = Object.fromEntries(BONES.map((n) => [n, vrm.humanoid.getNormalizedBoneNode(n)]));
  const hipsY = bones.hips?.position.y || 0;
  // sguardo verso la camera (esempio ufficiale three-vrm lookat)
  const lookAtTarget = new THREE.Object3D();
  camera.add(lookAtTarget);
  if (vrm.lookAt) vrm.lookAt.target = lookAtTarget;
  const has = (name) => !!vrm.expressionManager?.getExpression(name);

  let W = 0, H = 0, running = true, last = performance.now(), t = 0;
  // il resto delle clip: a riposo, una alla volta (dopo che running esiste)
  const rest = Object.keys(CLIPS).filter((n) => n !== 'normal');
  (async () => {
    for (const name of rest) {
      if (!running) break;
      await ensureClip(name);
      await yieldPaint();
    }
  })();
  let view = 'full', viewHold = '';
  const cur = Object.fromEntries(BONES.map((n) => [n, [0, 0, 0]]));
  const camPos = new THREE.Vector3(...VIEWS.full[0]), camAim = new THREE.Vector3(...VIEWS.full[1]);
  let root = 0, drop = 0, bob = 0, blinkAt = 2, blink = 0;
  const exprNow = Object.fromEntries(EXPR.map((n) => [n, 0]));
  const e = new THREE.Euler(), e2 = new THREE.Vector3(), e3 = new THREE.Vector3();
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
    if (++frames > 30 && frames < 330) { if (raw > 0.055) slowN++; if (frames === 329 && slowN > 150 && !slowTold) { slowTold = true; onSlow(); } }
    size();
    const f = face();

    if (mode === 'clip') {
      mixer.update(dt);
      // micro-movimento della testa sopra il clip, legato a ascolto / pensiero / voce
      const head = bones.head;
      if (head) {
        const tip = new THREE.Euler().setFromQuaternion(head.quaternion, 'XYZ');
        if (f.state === 'listening') { tip.z += 0.06; tip.x += 0.03; }
        if (f.state === 'thinking') { tip.x -= 0.05; tip.y += 0.1; }
        if (f.state === 'speaking') tip.x += Math.sin(t * 3.1) * 0.02 * (0.5 + (f.open || 0));
        tip.y += Math.sin(t * 0.43) * 0.02;
        head.quaternion.setFromEuler(tip);
      }
      vrm.scene.rotation.y = old ? Math.PI : 0;
    } else if (pose) {
      const age = t - poseAt;
      const k = pose.dur ? Math.min(1, age / pose.dur) : 0;
      if (pose.dur && k >= 1) { fadeToClip('normal'); }
      else {
        const p = Object.fromEntries(BONES.map((n) => [n, [...(pose.pose[n] || DOWN[n] || [0, 0, 0])]]));
        p.root = 0; p.drop = 0; p.bob = 0;
        pose.anim?.(age, p, k);
        const ease = 1 - Math.exp(-dt * 7);
        for (const n of BONES) {
          const b = bones[n]; if (!b) continue;
          const c = cur[n], w = p[n];
          for (let i = 0; i < 3; i++) c[i] += (w[i] - c[i]) * ease;
          b.quaternion.setFromEuler(e.set(c[0] * flip, c[1], c[2] * flip, 'XYZ'));
        }
        root += (p.root - root) * (pose.dur ? 1 : ease);
        drop += (p.drop - drop) * ease;
        bob += (p.bob - bob) * Math.min(1, dt * 20);
        vrm.scene.rotation.y = (old ? Math.PI : 0) + root;
        if (bones.hips) bones.hips.position.y = hipsY - drop * hipsY + bob;
      }
    }

    if (t > blinkAt) { blink = 1; blinkAt = t + 2.5 + Math.random() * 4; }
    blink = Math.max(0, blink - dt * 7);
    const want = { ...Object.fromEntries(EXPR.map((n) => [n, 0])), ...clipExpr };
    want.happy = Math.max(want.happy || 0, (f.smile || 0) * 0.9, f.state === 'listening' ? 0.25 : 0);
    want.aa = Math.min(1, (f.open || 0) * 1.25);
    want.blink = Math.max(want.blink || 0, blink > 0.5 ? 1 : blink * 2);
    for (const n of EXPR) {
      exprNow[n] += (want[n] - exprNow[n]) * Math.min(1, dt * (n === 'aa' || n === 'blink' ? 26 : 8));
      if (has(n)) vrm.expressionManager.setValue(n, exprNow[n]);
    }

    const [pos, aim] = VIEWS[view] || VIEWS.full, far = Math.max(1, 0.62 / (camera.aspect || 1));
    // camera lenta: niente scatti quando (di rado) cambia inquadratura
    camPos.lerp(e2.set(pos[0], pos[1], aim[2] + (pos[2] - aim[2]) * far), 1 - Math.exp(-dt * 1.6));
    camAim.lerp(e3.set(...aim), 1 - Math.exp(-dt * 1.6));
    camera.position.copy(camPos); camera.lookAt(camAim);
    vrm.update(dt);
    renderer.render(scene, camera);
  }
  requestAnimationFrame(frame);

  const api = {
    do(name, v, wear) {
      // la camera si muove solo se chiede esplicitamente una view: niente zoom a ogni gesto
      if (name) {
        if (CLIPS[name]) fadeToClip(name);
        else if (POSES[name]) playPose(name);
      }
      if (v && VIEWS[v]) { view = v; viewHold = v === 'full' ? '' : v; }
      if (wear) applyWear(wear);
    },
    wear: applyWear,
    wearing: () => wearing,
    pieces: () => wardrobe.map(({ name, tag, obj }) => ({ name, tag, visible: obj.visible })),
    meshes: () => allMeshes.slice(),
    stop() {
      running = false;
      mixer.stopAllAction();
      renderer.dispose();
      VRMUtils.deepDispose(vrm.scene);
      if (window.__jarvisAvatar === api) delete window.__jarvisAvatar;
    },
  };
  window.__jarvisAvatar = api;
  return api;
}
