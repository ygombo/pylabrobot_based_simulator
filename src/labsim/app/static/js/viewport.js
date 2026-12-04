// 3D workspace. Renders the lab from editor state; user gestures become editor mutations.
// In read-only mode (playback of a recording) it renders a layout model of its own instead (the
// recorded lab, not the editor's), and gestures only select: nothing can be moved or dropped.
// World frame = lab frame: millimetres, Z up, floor at z = 0 (see labsim/twin/models.py).

import * as THREE from 'three';
import { OrbitControls } from 'three/addons/OrbitControls.js';
import { TransformControls } from 'three/addons/TransformControls.js';
import { CSS2DObject, CSS2DRenderer } from 'three/addons/CSS2DRenderer.js';
import { roundPose } from './editor.js';

const DEG = Math.PI / 180;
// Scene colours for the light and dark themes (js/theme.js); setTheme() swaps them in place.
const PALETTES = {
  light: {
    background: 0xeceff2, floor: 0xf7f8f9, gridMinor: 0xdde1e6, gridMajor: 0xc3c9d1,
    boundary: 0x8a939f, edge: 0x3a3a3a, selected: 0x10375c, error: 0xc62828,
    warning: 0xda841f, measure: 0x2274a5, sky: 0xffffff, ground: 0x8a939f, skyIntensity: 1.7,
  },
  dark: {
    background: 0x1b1e22, floor: 0x25292e, gridMinor: 0x2f343b, gridMajor: 0x464d57,
    boundary: 0x7a8592, edge: 0x0b0d10, selected: 0xffffff, error: 0xef5350,
    warning: 0xf0b54a, measure: 0x4ea3d8, sky: 0xdde6f5, ground: 0x202630, skyIntensity: 1.6,
  },
};
const themeNow = () => (document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light');
const COLORS = { ...PALETTES[themeNow()] };

export class Viewport {
  constructor(container, editor, { onDropDefinition, onStatus }) {
    this.container = container;
    this.editor = editor;
    this.onDropDefinition = onDropDefinition;
    this.onStatus = onStatus;
    this.objects = new Map(); // instance id -> { group, mesh, edges, label, key }
    this.issueSeverity = new Map(); // instance id -> 'error' | 'warning'
    this.highlighted = new Set(); // instruments used by the selected operation or role
    this.simBusy = new Map(); // instance id -> operation text, while a simulation frame is shown
    this.simDown = new Map(); // instance id -> fault, while a simulated instrument is down (labsim.failures)
    this.simLabware = new Map(); // labware id -> { group, size }
    this.simFrame = null;
    this.simColor = new Map(); // instance id -> colour of the plate group it is working for
    this.simTrails = new Map(); // labware id -> the arc it is travelling along
    this.readOnly = null; // { model, onPick } while a recording is played back
    this.viewOnly = false; // Experiment mode: the lab is shown, never edited
    this.showLabels = true;
    this.snap = true;
    this.mode = 'translate';

    this.renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    container.appendChild(this.renderer.domElement);
    this.labelRenderer = new CSS2DRenderer();
    this.labelRenderer.domElement.className = 'label-layer';
    container.appendChild(this.labelRenderer.domElement);

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(COLORS.background);
    // Perspective for 3D views; orthographic for the plan (top) view, where sizes must not
    // depend on height.
    this.perspectiveCamera = new THREE.PerspectiveCamera(45, 1, 10, 500000);
    this.perspectiveCamera.up.set(0, 0, 1);
    this.orthoCamera = new THREE.OrthographicCamera(-1, 1, 1, -1, 1, 500000);
    this.orthoCamera.up.set(0, 0, 1);
    this.orthoHalfHeight = 3000;
    this.camera = this.perspectiveCamera;

    this.sky = new THREE.HemisphereLight(COLORS.sky, COLORS.ground, COLORS.skyIntensity);
    this.scene.add(this.sky);
    const sun = new THREE.DirectionalLight(0xffffff, 1.6);
    sun.position.set(-3000, -5000, 9000);
    this.scene.add(sun);

    this.orbit = new OrbitControls(this.camera, this.renderer.domElement);
    this.orbit.enableDamping = true;
    this.orbit.dampingFactor = 0.12;
    this.orbit.maxPolarAngle = 89 * DEG;

    this.gizmo = new TransformControls(this.camera, this.renderer.domElement);
    this.gizmo.setSpace('world');
    this.scene.add(this.gizmo.getHelper());
    this._setupGizmo();

    this.environment = new THREE.Group();
    this.scene.add(this.environment);
    this.instruments = new THREE.Group();
    this.scene.add(this.instruments);
    this.overlay = new THREE.Group();
    this.scene.add(this.overlay);

    this.raycaster = new THREE.Raycaster();
    this.pointer = new THREE.Vector2();
    this.floorPlane = new THREE.Plane(new THREE.Vector3(0, 0, 1), 0);
    this._setupPointer();
    this._setupDrop();

    new ResizeObserver(() => this.resize()).observe(container);
    this.resize();
    this.renderer.setAnimationLoop(() => this.render());
  }

  // The layout shown: the editor's lab, or the read-only model of a recording being played back.
  get model() {
    return this.readOnly?.model || this.editor;
  }

  showReadOnly(model, { onPick } = {}) {
    this.readOnly = { model, onPick };
    this._rebuild();
  }

  exitReadOnly() {
    if (!this.readOnly) return;
    this.readOnly = null;
    this._rebuild();
  }

  _rebuild() {
    this.gizmo.detach();
    for (const entry of this.objects.values()) this._dispose(entry);
    this.objects.clear();
    if (!this.model.lab) return this.environment.clear();
    this.buildEnvironment();
    this.sync();
    this.frame('iso');
  }

  // Scene building.

  buildEnvironment() {
    this.environment.clear();
    const ws = this.model.lab.workspace;
    const { width_mm: W, depth_mm: D, height_mm: H } = ws;

    const floor = new THREE.Mesh(
      new THREE.PlaneGeometry(W, D),
      new THREE.MeshStandardMaterial({ color: COLORS.floor, roughness: 1 }),
    );
    floor.position.set(W / 2, D / 2, -0.5);
    floor.name = 'floor';
    this.environment.add(floor);

    const minor = ws.grid_mm <= 250 ? 250 : ws.grid_mm; // drawn lines; snapping uses grid_mm
    const lines = (step, color) => {
      const points = [];
      for (let x = 0; x <= W + 1e-6; x += step) points.push(x, 0, 0, x, D, 0);
      for (let y = 0; y <= D + 1e-6; y += step) points.push(0, y, 0, W, y, 0);
      const geometry = new THREE.BufferGeometry();
      geometry.setAttribute('position', new THREE.Float32BufferAttribute(points, 3));
      return new THREE.LineSegments(geometry, new THREE.LineBasicMaterial({ color }));
    };
    if (W / minor <= 400 && D / minor <= 400) this.environment.add(lines(minor, COLORS.gridMinor));
    this.environment.add(lines(1000, COLORS.gridMajor));

    const room = new THREE.LineSegments(
      new THREE.EdgesGeometry(new THREE.BoxGeometry(W, D, H)),
      new THREE.LineBasicMaterial({ color: COLORS.boundary, transparent: true, opacity: 0.35 }),
    );
    room.position.set(W / 2, D / 2, H / 2);
    this.environment.add(room);

    const axes = new THREE.AxesHelper(600);
    axes.position.z = 1;
    this.environment.add(axes);
    for (const [text, x, y] of [['x', 700, 0], ['y', 0, 700], [`${W / 1000} m`, W / 2, -250], [`${D / 1000} m`, -300, D / 2]]) {
      const div = document.createElement('div');
      div.className = 'axis-label';
      div.textContent = text;
      const label = new CSS2DObject(div);
      label.position.set(x, y, 0);
      this.environment.add(label);
    }
  }

  // Recolour the scene for the light or dark theme without rebuilding the lab.
  setTheme(theme) {
    Object.assign(COLORS, PALETTES[theme] || PALETTES.light);
    this.scene.background.setHex(COLORS.background);
    this.sky.color.setHex(COLORS.sky);
    this.sky.groundColor.setHex(COLORS.ground);
    this.sky.intensity = COLORS.skyIntensity;
    if (this.model.lab) {
      this.environment.traverse((o) => { o.geometry?.dispose(); o.material?.dispose(); });
      this.buildEnvironment();
    }
    for (const { edges } of this.simLabware.values()) edges?.material.color.setHex(COLORS.edge);
    this.refreshHighlights();
  }

  _instanceKey(instance) {
    const dims = this.model.dimensions(instance);
    const definition = this.model.definition(instance.definition_id);
    return JSON.stringify([dims, this.model.color(instance), instance.name, definition?.ports, instance.state]);
  }

  _buildInstance(instance) {
    const dims = this.model.dimensions(instance);
    const definition = this.model.definition(instance.definition_id);
    const color = new THREE.Color(this.model.color(instance));
    const group = new THREE.Group();
    group.userData.instanceId = instance.id;

    const isFurniture = definition?.category === 'furniture';
    const material = new THREE.MeshStandardMaterial({
      color, roughness: isFurniture ? 0.9 : 0.55, metalness: 0.05,
      transparent: instance.state === 'offline', opacity: instance.state === 'offline' ? 0.45 : 1,
    });
    const mesh = new THREE.Mesh(new THREE.BoxGeometry(dims.width_mm, dims.depth_mm, dims.height_mm), material);
    mesh.position.z = dims.height_mm / 2;
    mesh.userData.instanceId = instance.id;
    group.add(mesh);

    const edges = new THREE.LineSegments(
      new THREE.EdgesGeometry(mesh.geometry),
      new THREE.LineBasicMaterial({ color: COLORS.edge }),
    );
    edges.position.copy(mesh.position);
    group.add(edges);

    if (!isFurniture) {
      // Front marker (local -y face), so orientation is visible.
      const marker = new THREE.Mesh(
        new THREE.BoxGeometry(dims.width_mm * 0.6, 4, Math.min(30, dims.height_mm * 0.1)),
        new THREE.MeshBasicMaterial({ color: color.clone().lerp(new THREE.Color(0xffffff), 0.6) }),
      );
      marker.position.set(0, -dims.depth_mm / 2 - 2, dims.height_mm * 0.85);
      group.add(marker);
      for (const port of definition?.ports || []) {
        const dot = new THREE.Mesh(
          new THREE.SphereGeometry(Math.max(12, Math.min(dims.width_mm, dims.depth_mm) * 0.04), 12, 8),
          new THREE.MeshBasicMaterial({ color: 0xfacc15 }),
        );
        dot.position.set(port.x_mm, port.y_mm, port.z_mm);
        group.add(dot);
      }
    }

    const div = document.createElement('div');
    div.className = `instrument-label state-${instance.state}`;
    div.textContent = instance.name;
    const label = new CSS2DObject(div);
    // At the front top edge: plates sitting on the instrument stay readable.
    label.position.set(0, isFurniture ? 0 : -dims.depth_mm / 2, dims.height_mm + 40);
    label.visible = this.showLabels;
    group.add(label);
    return { group, mesh, edges, label, furniture: isFurniture };
  }

  sync() {
    const lab = this.model.lab;
    if (!lab) return;
    const present = new Set();
    for (const instance of lab.instruments) {
      present.add(instance.id);
      const key = this._instanceKey(instance);
      let entry = this.objects.get(instance.id);
      if (!entry || entry.key !== key) {
        if (entry) this._dispose(entry);
        entry = { ...this._buildInstance(instance), key };
        this.objects.set(instance.id, entry);
        this.instruments.add(entry.group);
      }
      this._applyPose(entry.group, instance.pose);
    }
    for (const [id, entry] of this.objects) {
      if (!present.has(id)) {
        this._dispose(entry);
        this.objects.delete(id);
      }
    }
    this.refreshHighlights();
    this._attachGizmo();
    if (this.simFrame) this.setSimFrame(this.simFrame);
  }

  _dispose(entry) {
    if (this.gizmo.object === entry.group) this.gizmo.detach();
    entry.label.element.remove();
    entry.group.removeFromParent();
    entry.group.traverse((o) => {
      o.geometry?.dispose();
      o.material?.dispose();
    });
  }

  _applyPose(group, pose) {
    group.position.set(pose.x_mm, pose.y_mm, pose.z_mm);
    group.rotation.set(0, 0, pose.rotation_deg * DEG);
  }

  setIssues(issues) {
    this.issueSeverity.clear();
    for (const issue of issues) {
      for (const id of issue.instrument_ids) {
        if (issue.severity === 'error' || !this.issueSeverity.has(id)) this.issueSeverity.set(id, issue.severity);
      }
    }
    this.refreshHighlights();
  }

  refreshHighlights() {
    const selected = new Set(this.model.selection);
    for (const [id, { mesh, edges, label }] of this.objects) {
      const severity = this.readOnly ? undefined : this.issueSeverity.get(id); // layout issues are the editor's
      // Errors stay visible when selected; selection also tints the body.
      const highlighted = this.highlighted.has(id);
      const busy = this.simBusy.has(id);
      const down = this.simDown.has(id);
      const color = severity === 'error' || down ? COLORS.error
        : selected.has(id) ? COLORS.selected
        : highlighted || busy ? COLORS.measure
        : severity === 'warning' ? COLORS.warning : COLORS.edge;
      edges.material.color.setHex(color);
      const busyColor = this.simColor.get(id);
      if (severity === 'error' || down) mesh.material.emissive.setHex(0x550000);
      else if (busy && busyColor) mesh.material.emissive.set(busyColor).multiplyScalar(0.55);
      else mesh.material.emissive.setHex(busy ? 0x0e6a8f : highlighted ? 0x0c4a66 : selected.has(id) ? 0x1d2a3d : 0x000000);
      if (busy && busyColor) edges.material.color.set(busyColor);
      if (!busy) mesh.material.emissiveIntensity = 1;
      label.element.classList.toggle('highlighted', highlighted);
      label.element.classList.toggle('sim-busy', busy);
      label.element.classList.toggle('sim-down', down);
      const name = this.model.instance(id)?.name || id;
      label.element.textContent = down ? `${name} · down${this.simDown.get(id) ? ` (${this.simDown.get(id)})` : ''}`
        : busy ? `${name} · ${this.simBusy.get(id)}` : name;
      label.element.classList.toggle('selected', selected.has(id));
      label.element.classList.toggle('has-error', severity === 'error');
      label.visible = this.showLabels || selected.has(id) || highlighted || busy || down;
      // While a run is shown, furniture is scenery: its label only gets in the way.
      if (this.simFrame && this.objects.get(id)?.furniture && !selected.has(id)) label.visible = false;
      label.element.classList.toggle('sim-idle', !!this.simFrame && !busy && !down);
      if (busy && busyColor) label.element.style.borderColor = busyColor; else label.element.style.removeProperty('border-color');
    }
  }

  setHighlight(ids) {
    this.highlighted = new Set(ids);
    this.refreshHighlights();
  }

  setLabels(show) {
    this.showLabels = show;
    this.refreshHighlights();
  }

  // Camera.

  useCamera(camera) {
    this.camera = camera;
    this.orbit.object = camera;
    this.gizmo.camera = camera;
    this.resize();
  }

  frame(view = 'iso') {
    // Fit the workspace floor and everything standing in it ('fit': only the equipment, closer).
    const ws = this.model.lab.workspace;
    const bounds = new THREE.Box3(new THREE.Vector3(0, 0, 0), new THREE.Vector3(ws.width_mm, ws.depth_mm, 0));
    if (view === 'fit') {
      // The equipment, not the furniture it stands on (a bench is mostly empty top).
      bounds.makeEmpty();
      for (const { mesh, furniture } of this.objects.values()) if (!furniture) bounds.expandByObject(mesh);
      if (bounds.isEmpty()) for (const { mesh } of this.objects.values()) bounds.expandByObject(mesh);
      if (bounds.isEmpty()) return this.frame('iso');
    } else {
      for (const { mesh } of this.objects.values()) bounds.expandByObject(mesh);
    }
    if (view === 'top') {
      this.useCamera(this.orthoCamera);
      const size = bounds.getSize(new THREE.Vector3());
      const aspect = this.container.clientWidth / Math.max(1, this.container.clientHeight);
      this.orthoHalfHeight = Math.max(size.y / 2, size.x / 2 / aspect) * 1.08;
      this.orthoCamera.zoom = 1;
      this.resize();
      const centre = bounds.getCenter(new THREE.Vector3()).setZ(0);
      this.orbit.target.copy(centre);
      this.camera.position.set(centre.x, centre.y - 0.01, bounds.max.z + 10000);
      this.orbit.update();
      return;
    }
    this.useCamera(this.perspectiveCamera);
    const sphere = bounds.getBoundingSphere(new THREE.Sphere());
    const fov = this.camera.fov * DEG;
    const fit = Math.min(fov, 2 * Math.atan(Math.tan(fov / 2) * this.camera.aspect));
    const distance = (sphere.radius / Math.sin(fit / 2)) * (view === 'fit' ? 1.0 : 1.05);
    const target = sphere.center.clone();
    target.z = view === 'fit' ? bounds.min.z + (bounds.max.z - bounds.min.z) * 0.55 : Math.min(target.z, bounds.max.z / 3);
    this.orbit.target.copy(target);
    const direction = view === 'fit' ? new THREE.Vector3(-0.3, -0.9, 1.15) : new THREE.Vector3(-0.3, -1, 0.85);
    this.camera.position.copy(target).add(direction.normalize().multiplyScalar(distance));
    this.orbit.update();
  }

  focus(id) {
    const entry = this.objects.get(id);
    if (!entry) return;
    const box = new THREE.Box3().setFromObject(entry.mesh);
    const centre = box.getCenter(new THREE.Vector3());
    const offset = this.camera.position.clone().sub(this.orbit.target);
    const extent = Math.max(box.getSize(new THREE.Vector3()).length(), 700);
    this.orbit.target.copy(centre);
    if (this.camera.isOrthographicCamera) {
      this.camera.position.copy(centre).add(offset);
      this.camera.zoom = (2 * this.orthoHalfHeight) / (extent * 2.2);
      this.camera.updateProjectionMatrix();
    } else {
      this.camera.position.copy(centre).add(offset.setLength(extent * 2.2));
    }
    this.orbit.update();
  }

  // Gizmo (move / rotate the selected instrument).

  setMode(mode) {
    this.mode = mode;
    this.gizmo.setMode(mode);
    this.gizmo.showX = mode === 'translate';
    this.gizmo.showY = mode === 'translate';
    this.gizmo.showZ = mode === 'rotate'; // height is set in the properties panel or by dropping
    this._applySnap();
  }

  setSnap(snap) {
    this.snap = snap;
    this._applySnap();
  }

  _applySnap() {
    const grid = this.model.lab?.workspace.grid_mm || 50;
    this.gizmo.setTranslationSnap(this.snap ? grid : null);
    this.gizmo.setRotationSnap(this.snap ? 15 * DEG : null);
  }

  setViewOnly(viewOnly) {
    this.viewOnly = viewOnly;
    this._attachGizmo();
  }

  _attachGizmo() {
    if (this.readOnly || this.viewOnly) {
      if (this.gizmo.object) this.gizmo.detach();
      return;
    }
    const id = this.editor.selection.length === 1 ? this.editor.selection[0] : null;
    const entry = id && this.objects.get(id);
    if (entry && this.gizmo.object !== entry.group) this.gizmo.attach(entry.group);
    if (!entry && this.gizmo.object) this.gizmo.detach();
  }

  _setupGizmo() {
    this.setMode('translate');
    let drag = null;
    this.gizmo.addEventListener('dragging-changed', (event) => {
      this.orbit.enabled = !event.value;
      const id = this.gizmo.object?.userData.instanceId;
      if (event.value && id) {
        // Start of a drag: remember where everything was, including what stands on it.
        this.editor.checkpoint();
        const instance = this.editor.instance(id);
        const riders = this.editor.riders(id).map((rid) => {
          const r = this.editor.instance(rid);
          return { instance: r, start: { ...r.pose } };
        });
        drag = { instance, start: { ...instance.pose }, riders };
      } else if (!event.value && drag) {
        drag = null;
        this.editor.commitLive();
      }
    });
    this.gizmo.addEventListener('objectChange', () => {
      if (!drag) return;
      const group = this.gizmo.object;
      group.rotation.x = 0; // instruments only turn about Z
      group.rotation.y = 0;
      const pose = roundPose({
        x_mm: group.position.x, y_mm: group.position.y, z_mm: drag.start.z_mm,
        rotation_deg: group.rotation.z / DEG,
      });
      Object.assign(drag.instance.pose, pose);
      // Move riders rigidly with their support.
      const turn = (pose.rotation_deg - drag.start.rotation_deg) * DEG;
      const c = Math.cos(turn), s = Math.sin(turn);
      for (const { instance, start } of drag.riders) {
        const dx = start.x_mm - drag.start.x_mm, dy = start.y_mm - drag.start.y_mm;
        Object.assign(instance.pose, roundPose({
          x_mm: pose.x_mm + dx * c - dy * s,
          y_mm: pose.y_mm + dx * s + dy * c,
          z_mm: start.z_mm,
          rotation_deg: start.rotation_deg + turn / DEG,
        }));
        const entry = this.objects.get(instance.id);
        if (entry) this._applyPose(entry.group, instance.pose);
      }
      this.editor.emit('pose', { id: drag.instance.id });
    });
  }

  // Pointer: selection and floor coordinates.

  _setPointer(event) {
    const rect = this.renderer.domElement.getBoundingClientRect();
    this.pointer.set(((event.clientX - rect.left) / rect.width) * 2 - 1, -((event.clientY - rect.top) / rect.height) * 2 + 1);
    this.raycaster.setFromCamera(this.pointer, this.camera);
  }

  _pickInstance() {
    const meshes = [...this.objects.values()].map((e) => e.mesh);
    const hit = this.raycaster.intersectObjects(meshes, false)[0];
    return hit ? { id: hit.object.userData.instanceId, hit } : null;
  }

  // Where something dropped at the pointer would stand: on top of the instrument under the
  // pointer if its top face is hit, otherwise on the floor.
  _dropPoint() {
    const picked = this._pickInstance();
    if (picked && picked.hit.face) {
      const normal = picked.hit.face.normal.clone().transformDirection(picked.hit.object.matrixWorld);
      if (normal.z > 0.9) return { point: picked.hit.point, z: picked.hit.point.z };
    }
    const point = new THREE.Vector3();
    return this.raycaster.ray.intersectPlane(this.floorPlane, point) ? { point, z: 0 } : null;
  }

  _setupPointer() {
    const canvas = this.renderer.domElement;
    let down = null;
    canvas.addEventListener('pointerdown', (event) => {
      // A press on a gizmo handle is a transform, not a selection click.
      down = { x: event.clientX, y: event.clientY, onGizmo: this.gizmo.axis !== null };
    });
    canvas.addEventListener('pointerup', (event) => {
      if (!down || down.onGizmo || this.gizmo.dragging) {
        down = null;
        return;
      }
      const moved = Math.hypot(event.clientX - down.x, event.clientY - down.y);
      down = null;
      if (moved > 4 || event.button !== 0) return;
      this._setPointer(event);
      const picked = this._pickInstance();
      if (this.readOnly) {
        this.readOnly.model.selection = picked ? [picked.id] : [];
        this.refreshHighlights();
        this.readOnly.onPick?.(picked?.id || null);
        return;
      }
      if (event.shiftKey && picked) this.editor.toggleSelect(picked.id);
      else this.editor.select(picked ? [picked.id] : []);
    });
    canvas.addEventListener('dblclick', (event) => {
      this._setPointer(event);
      const picked = this._pickInstance();
      if (picked) this.focus(picked.id);
    });
    canvas.addEventListener('pointermove', (event) => {
      this._setPointer(event);
      const point = new THREE.Vector3();
      if (this.raycaster.ray.intersectPlane(this.floorPlane, point)) {
        this.onStatus?.(`x ${point.x.toFixed(0)}  y ${point.y.toFixed(0)} mm`);
      }
    });
  }

  // Drag and drop from the instrument library.

  _setupDrop() {
    const canvas = this.renderer.domElement;
    canvas.addEventListener('dragover', (event) => {
      const definitionId = this.draggingDefinition;
      if (!definitionId || this.readOnly || this.viewOnly) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = 'copy';
      this._setPointer(event);
      const drop = this._dropPoint();
      if (drop) this._showGhost(definitionId, this._snapPose(drop));
    });
    canvas.addEventListener('dragleave', () => this._hideGhost());
    canvas.addEventListener('drop', (event) => {
      const definitionId = event.dataTransfer.getData('application/x-labsim-definition') || this.draggingDefinition;
      this._hideGhost();
      if (!definitionId || this.readOnly || this.viewOnly) return;
      event.preventDefault();
      this._setPointer(event);
      const drop = this._dropPoint();
      if (drop) this.onDropDefinition(definitionId, this._snapPose(drop));
    });
  }

  _snapPose({ point, z }) {
    const grid = this.snap ? this.model.lab.workspace.grid_mm : 1;
    return { x_mm: Math.round(point.x / grid) * grid, y_mm: Math.round(point.y / grid) * grid, z_mm: z, rotation_deg: 0 };
  }

  _showGhost(definitionId, pose) {
    const definition = this.editor.definition(definitionId);
    if (!definition) return;
    const { width_mm: w, depth_mm: d, height_mm: h } = definition.dimensions;
    if (!this.ghost || this.ghost.userData.definitionId !== definitionId) {
      this._hideGhost();
      this.ghost = new THREE.Mesh(
        new THREE.BoxGeometry(w, d, h),
        new THREE.MeshBasicMaterial({ color: definition.color, transparent: true, opacity: 0.35, depthWrite: false }),
      );
      this.ghost.userData.definitionId = definitionId;
      this.overlay.add(this.ghost);
    }
    this.ghost.position.set(pose.x_mm, pose.y_mm, pose.z_mm + h / 2);
  }

  _hideGhost() {
    if (!this.ghost) return;
    this.ghost.removeFromParent();
    this.ghost.geometry.dispose();
    this.ghost.material.dispose();
    this.ghost = null;
  }

  // Measurement between two instruments (closest points come from the server).

  showMeasurement(measurement) {
    this.clearMeasurement();
    if (!measurement) return;
    const a = new THREE.Vector3(...measurement.closest_a);
    const b = new THREE.Vector3(...measurement.closest_b);
    const geometry = new THREE.BufferGeometry().setFromPoints([a, b]);
    const line = new THREE.Line(geometry, new THREE.LineDashedMaterial({ color: COLORS.measure, dashSize: 40, gapSize: 25, depthTest: false }));
    line.computeLineDistances();
    line.renderOrder = 10;
    this.overlay.add(line);
    for (const p of [a, b]) {
      const dot = new THREE.Mesh(new THREE.SphereGeometry(18, 12, 8), new THREE.MeshBasicMaterial({ color: COLORS.measure, depthTest: false }));
      dot.position.copy(p);
      dot.renderOrder = 10;
      this.overlay.add(dot);
    }
    const div = document.createElement('div');
    div.className = 'measure-label';
    div.textContent = `${measurement.clearance_mm.toFixed(0)} mm`;
    const label = new CSS2DObject(div);
    label.position.copy(a).add(b).multiplyScalar(0.5);
    this.overlay.add(label);
  }

  clearMeasurement() {
    for (const child of [...this.overlay.children]) {
      if (child === this.ghost || child.userData.labware) continue;
      if (child.element) child.element.remove();
      child.removeFromParent();
      child.geometry?.dispose();
      child.material?.dispose();
    }
  }

  // Simulation frames (from SimPlayer): labware on instruments and in motion, busy instruments.
  // frame = { state, moves, labware: { id: { kind, color, order } }, describe(opId) }

  static LABWARE_SIZE = { plate: [127.8, 85.5, 14.4], reservoir: [127.8, 85.5, 31], tip_rack: [122.4, 82.6, 60] };

  setSimFrame(frame) {
    this.simFrame = frame;
    const { state, moves } = frame;
    const busy = new Map();
    const down = new Map();
    const colors = new Map();
    for (const [id, inst] of Object.entries(state.instruments)) {
      if (inst.state === 'busy' && this.objects.has(id)) {
        busy.set(id, frame.describe(inst.op));
        const c = frame.colorOf?.(inst.op);
        if (c) colors.set(id, c);
      }
      if (inst.state === 'down' && this.objects.has(id)) down.set(id, inst.fault || '');
    }
    const differs = (a, b) => a.size !== b.size || [...a].some(([k, v]) => b.get(k) !== v);
    const changed = !this.simFrameShown || differs(busy, this.simBusy) || differs(down, this.simDown) || differs(colors, this.simColor);
    this.simFrameShown = true;
    this.simBusy = busy;
    this.simDown = down;
    this.simColor = colors;
    if (changed) this.refreshHighlights();

    const moving = new Map(moves.map((m) => [m.labware, m]));
    const occupants = {};
    for (const [lw, where] of Object.entries(state.labware)) {
      if (where && !moving.has(lw)) (occupants[where] ||= []).push(lw);
    }
    for (const list of Object.values(occupants)) list.sort((a, b) => (frame.labware[a]?.order ?? 0) - (frame.labware[b]?.order ?? 0));
    const seen = new Set();
    for (const [lw, where] of Object.entries(state.labware)) {
      const info = frame.labware[lw] || { kind: 'plate', color: '#9ca3af' };
      const m = moving.get(lw);
      let pose = null;
      if (m) {
        const a = this._slot(m.from, (occupants[m.from] || []).length, (occupants[m.from] || []).length + 1, info.kind);
        const b = this._slot(m.to, (occupants[m.to] || []).length, (occupants[m.to] || []).length + 1, info.kind);
        if (a && b) {
          const p = m.progress;
          const position = a.position.clone().lerp(b.position, p);
          position.z += Math.sin(Math.PI * p) * 250; // lifted on the way
          pose = { position, yaw: a.yaw + (b.yaw - a.yaw) * p, moving: true };
          this._trail(lw, a.position, b.position, info.color);
        } else pose = a || b;
      } else if (where) {
        const list = occupants[where];
        pose = this._slot(where, list.indexOf(lw), list.length, info.kind);
      }
      if (!pose) continue;
      seen.add(lw);
      const visual = this._labwareVisual(lw, info);
      visual.group.position.copy(pose.position);
      visual.group.rotation.set(0, 0, pose.yaw);
      visual.label.element.classList.toggle('moving', !!pose.moving);
    }
    for (const [lw, visual] of this.simLabware) visual.group.visible = seen.has(lw);
    for (const [lw, trail] of this.simTrails) {
      if (!moving.has(lw)) {
        trail.removeFromParent();
        trail.traverse((o) => { o.geometry?.dispose(); o.material?.dispose(); });
        this.simTrails.delete(lw);
      }
    }
  }

  // The arc a moving plate travels along, with a ring where it will land.
  _trail(id, from, to, color) {
    const key = `${from.x.toFixed(0)},${from.y.toFixed(0)},${to.x.toFixed(0)},${to.y.toFixed(0)}`;
    const old = this.simTrails.get(id);
    if (old?.userData.key === key) return;
    if (old) {
      old.removeFromParent();
      old.traverse((o) => { o.geometry?.dispose(); o.material?.dispose(); });
    }
    const points = [];
    for (let i = 0; i <= 32; i += 1) {
      const u = i / 32;
      const p = from.clone().lerp(to, u);
      p.z += Math.sin(Math.PI * u) * 250;
      points.push(p);
    }
    const group = new THREE.Group();
    group.userData.key = key;
    const line = new THREE.Line(new THREE.BufferGeometry().setFromPoints(points),
      new THREE.LineDashedMaterial({ color, dashSize: 30, gapSize: 18, transparent: true, opacity: 0.9 }));
    line.computeLineDistances();
    const ring = new THREE.Mesh(new THREE.RingGeometry(70, 86, 40), new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.8, side: THREE.DoubleSide }));
    ring.position.copy(to).setZ(to.z - 6);
    group.add(line, ring);
    this.overlay.add(group);
    this.simTrails.set(id, group);
  }

  clearSim() {
    this.simFrame = null;
    this.simFrameShown = false;
    for (const trail of this.simTrails.values()) {
      trail.removeFromParent();
      trail.traverse((o) => { o.geometry?.dispose(); o.material?.dispose(); });
    }
    this.simTrails.clear();
    for (const visual of this.simLabware.values()) {
      visual.label.element.remove();
      visual.group.removeFromParent();
      visual.group.traverse((o) => { o.geometry?.dispose(); o.material?.dispose(); });
    }
    this.simLabware.clear();
    if (this.simBusy.size || this.simDown.size || this.simColor.size) {
      this.simBusy = new Map();
      this.simDown = new Map();
      this.simColor = new Map();
    }
    this.refreshHighlights();
  }

  // Where the index-th of n pieces of labware sits on an instrument: a grid over its top face.
  _slot(instanceId, index, n, kind) {
    const entry = instanceId && this.objects.get(instanceId);
    const instance = instanceId && this.model.instance(instanceId);
    if (!entry || !instance) return null;
    const dims = this.model.dimensions(instance);
    const size = Viewport.LABWARE_SIZE[kind] || Viewport.LABWARE_SIZE.plate;
    const cellX = 140, cellY = 98, layerZ = 34;
    const cols = Math.max(1, Math.floor(dims.width_mm / cellX));
    const rows = Math.max(1, Math.floor(dims.depth_mm / cellY));
    const perLayer = cols * rows;
    const layer = Math.floor(index / perLayer);
    const k = index % perLayer;
    const inLayer = Math.min(perLayer, n - layer * perLayer);
    const usedCols = Math.min(cols, inLayer);
    const usedRows = Math.ceil(inLayer / cols);
    const local = new THREE.Vector3(
      ((k % cols) - (usedCols - 1) / 2) * cellX,
      (Math.floor(k / cols) - (usedRows - 1) / 2) * cellY,
      dims.height_mm + layer * layerZ + size[2] / 2 + 1,
    );
    entry.group.updateMatrixWorld();
    return { position: entry.group.localToWorld(local), yaw: entry.group.rotation.z };
  }

  _labwareVisual(id, info) {
    let visual = this.simLabware.get(id);
    if (visual) return visual;
    const size = Viewport.LABWARE_SIZE[info.kind] || Viewport.LABWARE_SIZE.plate;
    const group = new THREE.Group();
    group.userData.labware = id;
    const mesh = new THREE.Mesh(new THREE.BoxGeometry(...size), new THREE.MeshStandardMaterial({ color: info.color, roughness: 0.5 }));
    const edges = new THREE.LineSegments(new THREE.EdgesGeometry(mesh.geometry), new THREE.LineBasicMaterial({ color: COLORS.edge }));
    group.add(mesh, edges);
    const div = document.createElement('div');
    div.className = 'labware-label';
    div.textContent = info.label || id;
    const label = new CSS2DObject(div);
    label.position.set(0, 0, size[2] / 2 + 12);
    label.visible = info.tracked ?? info.kind === 'plate';
    group.add(label);
    this.overlay.add(group);
    visual = { group, mesh, edges, label };
    this.simLabware.set(id, visual);
    return visual;
  }

  // Frame loop.

  resize() {
    const { clientWidth: w, clientHeight: h } = this.container;
    if (!w || !h) return;
    this.renderer.setSize(w, h);
    this.labelRenderer.setSize(w, h);
    this.perspectiveCamera.aspect = w / h;
    this.perspectiveCamera.updateProjectionMatrix();
    const half = this.orthoHalfHeight;
    Object.assign(this.orthoCamera, { left: -half * w / h, right: half * w / h, top: half, bottom: -half });
    this.orthoCamera.updateProjectionMatrix();
  }

  render() {
    if (this.simBusy.size) {
      const pulse = 0.55 + 0.45 * Math.sin(performance.now() / 160);
      for (const id of this.simBusy.keys()) {
        const entry = this.objects.get(id);
        if (entry) entry.mesh.material.emissiveIntensity = pulse;
      }
    }
    this.orbit.update();
    this.renderer.render(this.scene, this.camera);
    this.labelRenderer.render(this.scene, this.camera);
  }

  // Screen position of an instrument's centre (used by tests and tooltips).
  screenPosition(id) {
    const entry = this.objects.get(id);
    if (!entry) return null;
    const p = new THREE.Box3().setFromObject(entry.mesh).getCenter(new THREE.Vector3()).project(this.camera);
    const rect = this.renderer.domElement.getBoundingClientRect();
    return { x: rect.left + (p.x + 1) / 2 * rect.width, y: rect.top + (1 - p.y) / 2 * rect.height };
  }
}
