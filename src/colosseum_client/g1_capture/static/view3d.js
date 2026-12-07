// Tiny perspective renderer for skeletons on a <canvas>: orbit (drag), zoom (wheel), floor grid, bones and joints.
// Robot frame: x forward, y left, z up, metres, floor at z = 0. Redraws only when something changed.
class View3D {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.yaw = 0.6; this.pitch = 0.25; this.dist = 4.2;      // camera in front of the figures, slightly from the side
    this.target = [0, 0, 0.85];
    this.skeletons = {};
    this.frame = {};
    this.dirty = true;
    this.dpr = 1;
    new ResizeObserver(() => this.resize()).observe(canvas);
    let drag = null;
    canvas.addEventListener('pointerdown', e => { drag = [e.clientX, e.clientY]; canvas.setPointerCapture(e.pointerId); });
    canvas.addEventListener('pointerup', () => { drag = null; });
    canvas.addEventListener('pointermove', e => {
      if (!drag) return;
      this.yaw -= (e.clientX - drag[0]) * 0.008;
      this.pitch = Math.max(-0.2, Math.min(1.45, this.pitch + (e.clientY - drag[1]) * 0.008));
      drag = [e.clientX, e.clientY];
      this.dirty = true;
    });
    canvas.addEventListener('wheel', e => {
      e.preventDefault();
      this.dist = Math.max(1.2, Math.min(15, this.dist * Math.exp(e.deltaY * 0.001)));
      this.dirty = true;
    }, { passive: false });
    const loop = () => { if (this.dirty) this.draw(); requestAnimationFrame(loop); };
    requestAnimationFrame(loop);
  }

  // skeletons: {name: {parents: [...], color: '#rrggbb', offset: [x, y, z], label: 'text'}}
  setSkeletons(skeletons) { this.skeletons = skeletons; this.dirty = true; }
  // frame: {name: [[x, y, z], ...] | null}
  setFrame(frame) { this.frame = frame; this.dirty = true; }

  resize() {
    this.dpr = window.devicePixelRatio || 1;
    const r = this.canvas.getBoundingClientRect();
    this.canvas.width = Math.max(1, Math.round(r.width * this.dpr));
    this.canvas.height = Math.max(1, Math.round(r.height * this.dpr));
    this.dirty = true;
  }

  camera() {
    const [cy, sy, cp, sp] = [Math.cos(this.yaw), Math.sin(this.yaw), Math.cos(this.pitch), Math.sin(this.pitch)];
    const eye = this.target.map((t, i) => t + this.dist * [cp * cy, cp * sy, sp][i]);
    const f = this.target.map((t, i) => t - eye[i]).map(v => v / this.dist);
    const r = [-sy, cy, 0];                                   // f x up, normalised
    const u = [r[1] * f[2] - r[2] * f[1], r[2] * f[0] - r[0] * f[2], r[0] * f[1] - r[1] * f[0]];
    const focal = Math.min(this.canvas.width, this.canvas.height * 1.4) * 0.9;
    return { eye, f, r, u, focal };
  }

  project(cam, p) {
    const v = [p[0] - cam.eye[0], p[1] - cam.eye[1], p[2] - cam.eye[2]];
    const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
    const z = dot(v, cam.f);
    if (z < 0.05) return null;
    return [this.canvas.width / 2 + cam.focal * dot(v, cam.r) / z, this.canvas.height / 2 - cam.focal * dot(v, cam.u) / z];
  }

  line(cam, a, b) {
    const pa = this.project(cam, a), pb = this.project(cam, b);
    if (!pa || !pb) return;
    this.ctx.moveTo(pa[0], pa[1]);
    this.ctx.lineTo(pb[0], pb[1]);
  }

  draw() {
    this.dirty = false;
    const { ctx, dpr } = this, cam = this.camera();
    const css = getComputedStyle(this.canvas);
    ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    ctx.lineWidth = dpr;
    ctx.strokeStyle = css.getPropertyValue('--grid').trim() || '#ccc';
    ctx.beginPath();
    for (let g = -3; g <= 3.001; g += 0.5) {
      this.line(cam, [g, -3, 0], [g, 3, 0]);
      this.line(cam, [-3, g, 0], [3, g, 0]);
    }
    ctx.stroke();
    ctx.font = `${12 * dpr}px sans-serif`;
    for (const [name, sk] of Object.entries(this.skeletons)) {
      const off = sk.offset || [0, 0, 0];
      const pts = (this.frame[name] || null);
      const at = p => [p[0] + off[0], p[1] + off[1], p[2] + off[2]];
      ctx.fillStyle = sk.color;
      const lp = this.project(cam, at([0, 0, 0]));
      if (sk.label && lp) ctx.fillText(sk.label, lp[0] - 12 * dpr, lp[1] + 16 * dpr);
      if (!pts) continue;
      ctx.strokeStyle = sk.color;
      ctx.lineWidth = 2.5 * dpr;
      ctx.beginPath();
      sk.parents.forEach((par, i) => { if (par >= 0 && pts[i] && pts[par]) this.line(cam, at(pts[par]), at(pts[i])); });
      ctx.stroke();
      for (const p of pts) {
        const s = this.project(cam, at(p));
        if (!s) continue;
        ctx.beginPath();
        ctx.arc(s[0], s[1], 3 * dpr, 0, 7);
        ctx.fill();
      }
    }
  }
}
