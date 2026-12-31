/**
 * PolyVault Radiology — Real-Time 60 FPS WebGL2 Data3DTexture Volumetric Raymarcher.
 *
 * Replaces the CPU 2D-canvas voxel loop with hardware trilinear TEXTURE_3D raymarching,
 * central-difference gradient Blinn-Phong lighting, jittered ray sampling (zero banding),
 * and 5 instant transfer-function presets on Intel Arc / AMD Radeon / NVIDIA GPUs.
 */

const VERT_SRC = `#version 300 es
precision highp float;
const vec2 POS[3] = vec2[3](vec2(-1.0, -1.0), vec2(3.0, -1.0), vec2(-1.0, 3.0));
out vec2 vUv;
void main() {
  vec2 p = POS[gl_VertexID];
  vUv = p * 0.5 + 0.5;
  gl_Position = vec4(p, 0.0, 1.0);
}
`;

const FRAG_SRC = `#version 300 es
precision highp float;
precision highp sampler3D;

in vec2 vUv;
out vec4 fragColor;

uniform sampler3D uVolume;
uniform vec3 uPhysSize;    // physical mm dimensions (physX, physY, physZ)
uniform vec3 uVoxelStep;   // 1.0 / vec3(nx, ny, nz) for central-diff gradient
uniform float uYaw;
uniform float uPitch;
uniform float uZoom;
uniform float uThreshold;  // 0.0 .. 0.95
uniform float uOpacity;    // 0.1 .. 3.0
uniform int uMode;         // 0=cinematic_bone, 1=dental_arch, 2=translucent, 3=mip, 4=xray
uniform vec2 uResolution;

float hash12(vec2 p) {
  vec3 p3 = fract(vec3(p.xyx) * 0.1031);
  p3 += dot(p3, p3.yzx + 33.33);
  return fract((p3.x + p3.y) * p3.z);
}

mat3 rotMatrix(float yaw, float pitch) {
  float cy = cos(yaw), sy = sin(yaw);
  float cp = cos(pitch), sp = sin(pitch);
  mat3 ry = mat3(
    cy, 0.0, sy,
    0.0, 1.0, 0.0,
    -sy, 0.0, cy
  );
  mat3 rx = mat3(
    1.0, 0.0, 0.0,
    0.0, cp, -sp,
    0.0, sp, cp
  );
  return ry * rx;
}

vec2 intersectBox(vec3 ro, vec3 rd, vec3 bMin, vec3 bMax) {
  vec3 invD = 1.0 / (rd + vec3(1e-7));
  vec3 t0 = (bMin - ro) * invD;
  vec3 t1 = (bMax - ro) * invD;
  vec3 tmin = min(t0, t1);
  vec3 tmax = max(t0, t1);
  float tNear = max(max(tmin.x, tmin.y), tmin.z);
  float tFar = min(min(tmax.x, tmax.y), tmax.z);
  return vec2(tNear, tFar);
}

vec3 sampleGradient(vec3 uvw) {
  vec3 s = uVoxelStep;
  float gx = texture(uVolume, uvw + vec3(s.x, 0.0, 0.0)).r - texture(uVolume, uvw - vec3(s.x, 0.0, 0.0)).r;
  float gy = texture(uVolume, uvw + vec3(0.0, s.y, 0.0)).r - texture(uVolume, uvw - vec3(0.0, s.y, 0.0)).r;
  float gz = texture(uVolume, uvw + vec3(0.0, 0.0, s.z)).r - texture(uVolume, uvw - vec3(0.0, 0.0, s.z)).r;
  return vec3(gx, gy, gz);
}

vec4 transferFunc(float val, int mode, float thresh) {
  if (mode == 0) {
    // Cinematic ivory bone + pearl enamel
    float d = smoothstep(thresh, min(0.99, thresh + 0.36), val);
    vec3 col = mix(vec3(0.76, 0.62, 0.48), vec3(0.98, 0.96, 0.91), smoothstep(thresh, min(1.0, thresh + 0.45), val));
    col = mix(col, vec3(1.0, 1.0, 1.0), smoothstep(0.78, 0.97, val));
    return vec4(col, d * d * 0.48);
  }
  if (mode == 1) {
    // Dental arch: alveolar bone warm amber -> dentin cream -> bright enamel pearl
    float d = smoothstep(thresh, min(0.99, thresh + 0.30), val);
    vec3 cBone = vec3(0.82, 0.66, 0.46);
    vec3 cDentin = vec3(0.96, 0.91, 0.78);
    vec3 cEnamel = vec3(0.86, 0.96, 1.00);
    vec3 col = mix(cBone, cDentin, smoothstep(thresh, min(0.95, thresh + 0.28), val));
    col = mix(col, cEnamel, smoothstep(0.70, 0.95, val));
    return vec4(col, d * 0.52);
  }
  // Mode 2: Translucent soft-tissue cyan veil + glowing ivory bone core
  float soft = smoothstep(max(0.04, thresh * 0.45), thresh + 0.14, val) * 0.09;
  float bone = smoothstep(thresh + 0.06, min(0.99, thresh + 0.35), val) * 0.46;
  vec3 col = mix(vec3(0.24, 0.72, 0.94), vec3(0.98, 0.95, 0.88), smoothstep(thresh, min(0.99, thresh + 0.26), val));
  return vec4(col, clamp(soft + bone, 0.0, 0.65));
}

void main() {
  float aspect = uResolution.x / max(uResolution.y, 1.0);
  vec2 ndc = (vUv * 2.0 - 1.0) * vec2(aspect, 1.0);

  vec3 normSize = uPhysSize / max(max(uPhysSize.x, uPhysSize.y), max(uPhysSize.z, 1e-4));
  vec3 halfBox = normSize * 0.5;
  float boundR = length(halfBox);

  mat3 rot = rotMatrix(uYaw, uPitch);
  vec3 viewDir = normalize(rot * vec3(0.0, 0.0, -1.0));
  vec3 rightVec = rot * vec3(1.0, 0.0, 0.0);
  vec3 upVec = rot * vec3(0.0, 1.0, 0.0);

  // Orthographic ray with physical aspect preservation
  float span = (boundR * 1.12) / max(uZoom, 0.35);
  vec3 ro = rightVec * (ndc.x * span) + upVec * (ndc.y * span) - viewDir * (boundR * 2.2);
  vec3 rd = viewDir;

  // Subtle dark slate studio gradient background
  vec3 bg = mix(vec3(0.035, 0.050, 0.085), vec3(0.070, 0.098, 0.150), clamp(1.0 - length(vUv - 0.5) * 1.35, 0.0, 1.0));

  vec2 hit = intersectBox(ro, rd, -halfBox, halfBox);
  if (hit.x > hit.y || hit.y < 0.0) {
    fragColor = vec4(bg, 1.0);
    return;
  }

  float tStart = max(hit.x, 0.0);
  float tEnd = hit.y;
  const int STEPS = 180;
  float dt = (tEnd - tStart) / float(STEPS);
  float jitter = hash12(gl_FragCoord.xy) * dt;

  // Studio 3-point lights anchored to camera frame
  vec3 lightKey = normalize(rightVec * 0.55 + upVec * 0.65 - viewDir * 0.55);
  vec3 lightRim = normalize(-rightVec * 0.60 + upVec * 0.45 + viewDir * 0.50);

  if (uMode == 3) {
    // Hardware-trilinear MIP
    float maxV = 0.0;
    for (int i = 0; i < STEPS; i++) {
      float t = tStart + jitter + float(i) * dt;
      vec3 p = ro + rd * t;
      vec3 uvw = (p / normSize) + 0.5;
      float v = texture(uVolume, uvw).r;
      if (v > maxV) maxV = v;
    }
    float m = smoothstep(uThreshold * 0.5, 1.0, maxV);
    vec3 col = mix(bg, vec3(0.90, 0.96, 1.00) * m, clamp(m * 1.15, 0.0, 1.0));
    fragColor = vec4(col, 1.0);
    return;
  }

  if (uMode == 4) {
    // Attenuated X-Ray projection
    float accum = 0.0;
    for (int i = 0; i < STEPS; i++) {
      float t = tStart + jitter + float(i) * dt;
      vec3 p = ro + rd * t;
      vec3 uvw = (p / normSize) + 0.5;
      float v = texture(uVolume, uvw).r;
      accum += max(0.0, v - uThreshold * 0.35) * dt * 2.2 * uOpacity;
    }
    float att = 1.0 - exp(-accum * 1.8);
    vec3 col = mix(bg, vec3(0.86, 0.93, 1.00), clamp(att, 0.0, 1.0));
    fragColor = vec4(col, 1.0);
    return;
  }

  // Front-to-back compositing with Blinn-Phong gradient shading
  vec3 accCol = vec3(0.0);
  float accAlpha = 0.0;

  for (int i = 0; i < STEPS; i++) {
    float t = tStart + jitter + float(i) * dt;
    vec3 p = ro + rd * t;
    vec3 uvw = (p / normSize) + 0.5;
    float v = texture(uVolume, uvw).r;
    if (v < uThreshold * 0.42) continue;

    vec4 tf = transferFunc(v, uMode, uThreshold);
    float a = clamp(tf.a * uOpacity * (dt * 42.0), 0.0, 0.92);
    if (a < 0.002) continue;

    vec3 g = sampleGradient(uvw);
    float gMag = length(g);
    vec3 shaded = tf.rgb;
    if (gMag > 0.015) {
      vec3 N = normalize(g);
      vec3 V = -viewDir;
      if (dot(N, V) < 0.0) N = -N;
      float diffKey = max(dot(N, lightKey), 0.0);
      float diffRim = max(dot(N, lightRim), 0.0);
      vec3 H = normalize(lightKey + V);
      float spec = pow(max(dot(N, H), 0.0), 28.0) * 0.45;
      float depthCue = mix(0.72, 1.06, 1.0 - float(i) / float(STEPS));
      shaded = (tf.rgb * (0.28 + 0.78 * diffKey + 0.24 * diffRim) + vec3(spec)) * depthCue;
    }

    accCol += (1.0 - accAlpha) * shaded * a;
    accAlpha += (1.0 - accAlpha) * a;
    if (accAlpha >= 0.985) break;
  }

  vec3 finalCol = accCol + (1.0 - accAlpha) * bg;
  // Mild ACES-like highlight rolloff
  finalCol = (finalCol * (2.51 * finalCol + 0.03)) / (finalCol * (2.43 * finalCol + 0.59) + 0.14);
  fragColor = vec4(clamp(finalCol, 0.0, 1.0), 1.0);
}
`;

const MODE_MAP = {
  cinematic_bone: 0,
  dental_arch: 1,
  translucent: 2,
  mip: 3,
  xray: 4,
};

function compileShader(gl, type, src) {
  const sh = gl.createShader(type);
  gl.shaderSource(sh, src);
  gl.compileShader(sh);
  if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
    const info = gl.getShaderInfoLog(sh) || "shader compile error";
    gl.deleteShader(sh);
    throw new Error(info);
  }
  return sh;
}

export class VolumeWebGL2Viewer {
  constructor(canvas) {
    this.canvas = canvas;
    this.gl = canvas.getContext("webgl2", {
      antialias: true,
      alpha: false,
      preserveDrawingBuffer: true,
      powerPreference: "high-performance",
    });
    if (!this.gl) {
      throw new Error("WebGL2 unavailable");
    }

    this.yaw = 0.58;
    this.pitch = 0.30;
    this.zoom = 1.0;
    this.threshold = 0.22;
    this.opacity = 1.25;
    this.mode = "cinematic_bone";
    this.physSize = [1, 1, 1];
    this.voxelStep = [0.01, 0.01, 0.01];
    this._tex3d = null;
    this._disposed = false;

    this._initProgram();
    this._onContextLost = (ev) => {
      ev.preventDefault();
    };
    this.canvas.addEventListener("webglcontextlost", this._onContextLost, false);
  }

  _initProgram() {
    const gl = this.gl;
    const vs = compileShader(gl, gl.VERTEX_SHADER, VERT_SRC);
    const fs = compileShader(gl, gl.FRAGMENT_SHADER, FRAG_SRC);
    const prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      const msg = gl.getProgramInfoLog(prog) || "program link error";
      gl.deleteProgram(prog);
      throw new Error(msg);
    }
    this.program = prog;
    this.vao = gl.createVertexArray();
    this.loc = {
      uVolume: gl.getUniformLocation(prog, "uVolume"),
      uPhysSize: gl.getUniformLocation(prog, "uPhysSize"),
      uVoxelStep: gl.getUniformLocation(prog, "uVoxelStep"),
      uYaw: gl.getUniformLocation(prog, "uYaw"),
      uPitch: gl.getUniformLocation(prog, "uPitch"),
      uZoom: gl.getUniformLocation(prog, "uZoom"),
      uThreshold: gl.getUniformLocation(prog, "uThreshold"),
      uOpacity: gl.getUniformLocation(prog, "uOpacity"),
      uMode: gl.getUniformLocation(prog, "uMode"),
      uResolution: gl.getUniformLocation(prog, "uResolution"),
    };
  }

  getGpuRendererName() {
    try {
      const ext = this.gl.getExtension("WEBGL_debug_renderer_info");
      if (ext) {
        return String(this.gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) || "WebGL2 GPU");
      }
      return String(this.gl.getParameter(this.gl.RENDERER) || "WebGL2 GPU");
    } catch {
      return "WebGL2 GPU";
    }
  }

  loadPV3VBuffer(arrayBuffer) {
    const dv = new DataView(arrayBuffer);
    const magic = String.fromCharCode(dv.getUint8(0), dv.getUint8(1), dv.getUint8(2), dv.getUint8(3));
    if (magic !== "PV3V") {
      throw new Error("Invalid PV3V brick header");
    }
    const nx = dv.getUint32(4, true);
    const ny = dv.getUint32(8, true);
    const nz = dv.getUint32(12, true);
    const sx = Math.max(1e-4, dv.getFloat32(16, true) || 1.0);
    const sy = Math.max(1e-4, dv.getFloat32(20, true) || 1.0);
    const sz = Math.max(1e-4, dv.getFloat32(24, true) || 1.0);
    const voxels = new Uint8Array(arrayBuffer, 28, nx * ny * nz);

    const gl = this.gl;
    if (this._tex3d) {
      gl.deleteTexture(this._tex3d);
      this._tex3d = null;
    }

    const tex = gl.createTexture();
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_3D, tex);
    gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_WRAP_R, gl.CLAMP_TO_EDGE);
    gl.texImage3D(gl.TEXTURE_3D, 0, gl.R8, nx, ny, nz, 0, gl.RED, gl.UNSIGNED_BYTE, voxels);

    this._tex3d = tex;
    this.physSize = [nx * sx, ny * sy, nz * sz];
    this.voxelStep = [1.0 / Math.max(1, nx), 1.0 / Math.max(1, ny), 1.0 / Math.max(1, nz)];
    this.render();
    return { nx, ny, nz, sx, sy, sz, gpu: this.getGpuRendererName() };
  }

  setMode(mode) {
    this.mode = Object.prototype.hasOwnProperty.call(MODE_MAP, mode) ? mode : "cinematic_bone";
    this.render();
  }

  setThreshold(val) {
    this.threshold = Math.max(0.02, Math.min(0.92, Number(val)));
    this.render();
  }

  setOpacity(val) {
    this.opacity = Math.max(0.2, Math.min(3.0, Number(val)));
    this.render();
  }

  rotateBy(dyaw, dpitch) {
    this.yaw += dyaw;
    this.pitch = Math.max(-1.45, Math.min(1.45, this.pitch + dpitch));
    this.render();
  }

  zoomBy(factor) {
    this.zoom = Math.max(0.45, Math.min(3.2, this.zoom * factor));
    this.render();
  }

  resetView() {
    this.yaw = 0.58;
    this.pitch = 0.30;
    this.zoom = 1.0;
    this.render();
  }

  render() {
    if (this._disposed || !this._tex3d) return;
    const gl = this.gl;
    const w = this.canvas.width;
    const h = this.canvas.height;
    gl.viewport(0, 0, w, h);
    gl.useProgram(this.program);
    gl.bindVertexArray(this.vao);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_3D, this._tex3d);
    gl.uniform1i(this.loc.uVolume, 0);
    gl.uniform3fv(this.loc.uPhysSize, this.physSize);
    gl.uniform3fv(this.loc.uVoxelStep, this.voxelStep);
    gl.uniform1f(this.loc.uYaw, this.yaw);
    gl.uniform1f(this.loc.uPitch, this.pitch);
    gl.uniform1f(this.loc.uZoom, this.zoom);
    gl.uniform1f(this.loc.uThreshold, this.threshold);
    gl.uniform1f(this.loc.uOpacity, this.opacity);
    gl.uniform1i(this.loc.uMode, MODE_MAP[this.mode] ?? 0);
    gl.uniform2f(this.loc.uResolution, w, h);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  }

  capturePngDataUrl() {
    this.render();
    return this.canvas.toDataURL("image/png");
  }

  dispose() {
    if (this._disposed) return;
    this._disposed = true;
    this.canvas.removeEventListener("webglcontextlost", this._onContextLost, false);
    const gl = this.gl;
    if (this._tex3d) gl.deleteTexture(this._tex3d);
    if (this.vao) gl.deleteVertexArray(this.vao);
    if (this.program) gl.deleteProgram(this.program);
  }
}
