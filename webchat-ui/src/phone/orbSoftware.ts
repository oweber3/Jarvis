// Low-resolution fallback for the assistant-ui shader (MIT, see THIRD_PARTY_NOTICES.md).
import { margin, type Colours, type Frame } from "@/phone/orbModel"

const perm = Array.from({ length: 578 }, (_, n) => ((34 * n + 1) * n) % 289)
const gradients = Array.from({ length: 289 }, (_, p) => {
  const j = p % 49
  let x = (Math.floor(j / 7) * 2 + 0.5) / 7 - 1
  let y = ((j % 7) * 2 + 0.5) / 7 - 1
  const h = 1 - Math.abs(x) - Math.abs(y)
  if (h <= 0) {
    x -= Math.floor(x) * 2 + 1
    y -= Math.floor(y) * 2 + 1
  }
  const norm = 1.79284291400159 - 0.85373472095314 * (x*x + y*y + h*h)
  return [x * norm, y * norm, h * norm]
})

function noise(x: number, y: number, z: number) {
  const skew = (x + y + z) / 3
  const i = Math.floor(x + skew), j = Math.floor(y + skew), k = Math.floor(z + skew)
  const unskew = (i + j + k) / 6
  const a = x - i + unskew, b = y - j + unskew, c = z - k + unskew
  const gx = a >= b, gy = b >= c, gz = c >= a
  const ix = (i % 289 + 289) % 289, iy = (j % 289 + 289) % 289, iz = (k % 289 + 289) % 289
  function corner(dx: number, dy: number, dz: number, offset: number) {
    const u = a - dx + offset, v = b - dy + offset, w = c - dz + offset
    const m = 0.6 - u*u - v*v - w*w
    if (m <= 0) return 0
    const g = gradients[perm[perm[perm[iz + dz] + iy + dy] + ix + dx]]
    return m*m*m*m * (g[0]*u + g[1]*v + g[2]*w)
  }
  return 42 * (corner(0, 0, 0, 0)
    + corner(+(gx && !gz), +(gy && !gx), +(gz && !gy), 1/6)
    + corner(+(gx || !gz), +(gy || !gx), +(gz || !gy), 1/3)
    + corner(1, 1, 1, 0.5))
}

function falloff(start: number, end: number, d: number) {
  const v = Math.min(1, Math.max(0, (d - start) / (end - start)))
  return 1 - v*v*(3 - 2*v)
}

export function renderSoftware(f: Frame, size: number, [base, light, shade]: Colours, data: Uint8ClampedArray) {
  const step = 2 / (size + 2 * margin(size))
  const t = f.phase, col = [0, 0, 0]
  const intensity = f.brightness * (1 + f.pulse * Math.sin(f.time * 3.5) * 0.35)
  for (let index = 0; index < size * size; index++) {
    const x = (index % size + 0.5 - size / 2) * step
    const y = (size / 2 - Math.floor(index / size) - 0.5) * step
    const d = Math.sqrt(x*x + y*y)
    const circle = falloff(0.432, 0.448, d)
    if (circle < 0.001) {
      const glow = Math.exp((0.44 - d) * 12) * f.glow * 0.4 * falloff(0.48, 0.54, d)
      for (let i = 0; i < 3; i++) data[index * 4 + i] = 255 * (base[i] + light[i]) * 0.5 * glow * glow
      data[index * 4 + 3] = 255 * glow * glow
      continue
    }
    const n1 = noise(x * 2, y * 2, t * 0.6) * 0.5 + 0.5
    const n2 = noise(x * 3.5 + 7, y * 3.5 + 7, t * 0.9) * 0.5 + 0.5
    const n3 = noise(x * 1.5 - 3, y * 1.5 - 3, t * 0.4 + 10) * 0.5 + 0.5
    const dx = noise(x * 2 + 5, y * 2 + 5, t * 0.7) * f.amplitude * 2
    const dy = noise(x * 2 + 15, y * 2 + 15, t * 0.7) * f.amplitude * 2
    const n4 = noise((x + dx) * 3, (y + dy) * 3, t * 0.5) * 0.5 + 0.5
    const r = d / 0.44
    const spec = 0.7 * Math.exp(-30 * ((x + 0.15)**2 + (y + 0.18)**2))
    const spec2 = 0.15 * Math.exp(-8 * Math.hypot(x - 0.2, y - 0.25))
    for (let i = 0; i < 3; i++) {
      let value = base[i] + (light[i] - base[i]) * n1
      value += (shade[i] - value) * n2 * 0.5
      value += (1.3 * light[i] - value) * n4 * 0.4
      value += n3**3 * f.amplitude * 6 * (light[i] * 0.7 + 0.3)
      col[i] = value * (1 - r*r * 0.4) + r**4 * 0.3 * (base[i] + 1) + spec + spec2 * light[i]
    }
    const lum = col[0] * 0.299 + col[1] * 0.587 + col[2] * 0.114
    for (let i = 0; i < 3; i++) col[i] = (lum + (col[i] - lum) * f.saturation) * intensity
    const white = Math.max(0.84, Math.min(...col))
    const scale = (0.84 + 0.09 * (1 - Math.exp(-(white - 0.84) / 0.09))) / white
    for (let i = 0; i < 3; i++) data[index * 4 + i] = 255 * circle * Math.min(1, col[i] * scale)
    data[index * 4 + 3] = 255 * circle * circle
  }
}
